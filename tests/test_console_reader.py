"""Lecteur incremental : curseurs par fichier, passe sans changement quasi gratuite, compaction sans doublon."""
from __future__ import annotations

import json
import os
import shutil
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentwatch.collector.store import session_key as store_key
from agentwatch.console.ingest import Reader
from tests.test_console import Fixture

OLD = 10_000_000_000


class ReaderTests(Fixture):
    def setUp(self):
        super().setUp()
        self.reader.full_rescan_s = 3600
        self.old = time.time_ns() - OLD * 6

    # ------------------------------------------------------------------ outils
    def segment(self, name='segment-1.jsonl', events=(), session='session', raw=b''):
        folder = self.home / 'segments' / 'codex' / store_key(session)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        body = b''.join(json.dumps(e).encode() + b'\n' for e in events) + raw
        with open(path, 'ab') as fh:
            fh.write(body)
        return path

    def age(self, *paths):
        """Dates anciennes : le dossier est stable (curseur de dossier enregistre), la fin de fichier figee."""
        old = self.old
        for base in map(Path, paths or (self.home / 'spool', self.home / 'segments')):
            for p in [base, *base.rglob('*')] if base.is_dir() else [base] if base.exists() else []:
                os.utime(p, ns=(old, old))

    def drain(self, **limits):
        total = {'read': 0, 'inserted': 0, 'duplicates': 0, 'invalid': 0, 'files': 0}
        while True:
            counts = self.reader.step(**limits)
            for k in total:
                total[k] += counts[k]
            if self.reader.snapshot()['state'] == 'watching' and not counts['read']:
                return total

    def session(self, session='session'):
        with self.db.connect() as conn:
            return dict(conn.execute('SELECT * FROM sessions WHERE skey=?', (store_key(session),)).fetchone())

    def count(self, table='events'):
        with self.db.connect() as conn:
            return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    # ------------------------------------------------------------------ cas
    def test_unchanged_store_costs_one_listing_and_no_file_read(self):
        for i in range(3):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        self.put(session_id='other', received_time_ns=self.ns)
        self.drain()
        self.age()
        self.reader.step()       # * dossiers stables : leurs dates sont enregistrees
        with patch.object(Reader, '_read_dir', side_effect=AssertionError('dossier relu')) as read:
            counts = self.reader.step()
        self.assertEqual(counts['files'], 0)
        read.assert_not_called()
        self.assertEqual(self.reader.snapshot()['state'], 'watching')

    def test_recent_folder_is_listed_again_but_its_files_are_not_reread(self):
        self.put()
        self.drain()
        counts = self.reader.step()
        self.assertEqual((counts['files'], counts['read']), (0, 0))

    def test_new_file_in_a_stable_folder_is_seen_without_a_full_rescan(self):
        self.put(call_id='a')
        self.drain()
        self.age()
        self.reader.step()
        self.put(call_id='b', received_time_ns=self.ns + 1)
        self.assertEqual(self.reader.step()['inserted'], 1)

    def test_compaction_into_a_segment_adds_no_duplicate_and_no_revision(self):
        for i in range(4):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        self.sync()
        before = self.session()
        self.assertEqual(self.store.compact_session('codex', store_key('session')), 4)
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['duplicates']), (0, 4))
        after = self.session()
        self.assertEqual((after['revision'], after['event_count']), (before['revision'], 4))
        self.assertEqual(after['analysed_revision'], after['revision'])
        with self.db.connect() as conn:
            sources = [r[0] for r in conn.execute('SELECT path FROM sources')]
        self.assertTrue(sources and all(p.startswith('segments/') for p in sources), sources)
        self.assertEqual(self.count(), 4)

    def test_segment_merge_and_rereads_are_deduplicated_by_event_id(self):
        events = [self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(3)]
        self.segment('segment-1.jsonl', events[:2])
        self.segment('segment-2.jsonl', events[1:])
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['duplicates']), (3, 1))
        self.segment('segment-3-rollout.jsonl', events)
        self.assertEqual(self.drain()['inserted'], 0)
        self.assertEqual(self.session()['revision'], 3)

    def test_appended_segment_is_read_from_its_cursor(self):
        path = self.segment(events=[self.event(call_id='a'), self.event(call_id='b')])
        self.drain()
        self.segment(events=[self.event(call_id='c')])
        self.reader.last_full = -1e18
        counts = self.drain()
        self.assertEqual((counts['read'], counts['inserted']), (1, 1))
        with self.db.connect() as conn:
            offset = conn.execute('SELECT offset FROM sources').fetchone()[0]
        self.assertEqual(offset, path.stat().st_size)

    def test_file_appended_in_place_in_a_stable_folder_waits_for_the_full_rescan(self):
        self.segment(events=[self.event(call_id='a')])
        self.drain()
        self.age()
        self.reader.step()
        self.segment(events=[self.event(call_id='b')])
        self.age(self.home / 'segments')
        self.assertEqual(self.reader.step()['read'], 0)
        self.reader.last_full = -1e18
        self.assertEqual(self.reader.step()['inserted'], 1)

    def test_line_being_written_is_retried_then_accepted_when_finished(self):
        complete, partial = self.event(call_id='a'), self.event(call_id='b')
        path = self.segment(events=[complete], raw=json.dumps(partial).encode()[:-5])
        self.assertEqual(self.drain()['inserted'], 1)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute('SELECT complete FROM sources').fetchone()[0], 0)
        with open(path, 'ab') as fh:
            fh.write(json.dumps(partial).encode()[-5:] + b'\n')
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['invalid']), (1, 0))

    def test_unterminated_last_line_of_a_frozen_file_is_accepted(self):
        path = self.segment(events=[self.event(call_id='a')], raw=json.dumps(self.event(call_id='b')).encode())
        self.age(path)
        self.assertEqual(self.drain()['inserted'], 2)

    def test_replaced_or_truncated_file_is_read_again_from_the_start(self):
        first = [self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(3)]
        path = self.segment(events=first)
        self.drain()
        path.write_bytes(json.dumps(self.event(call_id='new')).encode() + b'\n')       # * plus court
        self.reader.last_full = -1e18
        self.assertEqual(self.drain()['inserted'], 1)
        longer = [self.event(call_id='x' * 40, received_time_ns=self.ns + 9), *first]
        path.write_bytes(b''.join(json.dumps(e).encode() + b'\n' for e in longer))   # * curseur hors fin de ligne
        self.reader.last_full = -1e18
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['duplicates']), (1, 3))
        self.assertEqual(self.count(), 5)

    def test_invalid_lines_are_counted_and_skipped(self):
        bad = self.event(call_id='bad')
        bad.pop('event_id')
        self.segment(events=[self.event(call_id='ok'), bad], raw=b'not json\n\n')
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['invalid']), (1, 2))
        self.assertEqual(self.reader.snapshot()['invalid'], 2)

    def test_budget_exhaustion_resumes_without_loss_or_duplicate(self):
        for i in range(25):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        first = self.reader.step(max_events=10)
        self.assertEqual(first['read'], 10)
        status = self.reader.snapshot()
        self.assertEqual((status['state'], status['pending_dirs']), ('backfill', 1))
        counts = self.drain(max_events=10)
        self.assertEqual((first['inserted'] + counts['inserted'], counts['duplicates']), (25, 0))
        self.assertEqual(self.session()['event_count'], 25)

    def test_most_recently_changed_session_is_read_first(self):
        self.put(session_id='old')
        self.age()
        self.put(session_id='new')
        self.reader.step(max_events=1)
        with self.db.connect() as conn:
            skeys = [r[0] for r in conn.execute('SELECT skey FROM sessions')]
        self.assertEqual(skeys, [store_key('new')])

    def test_removed_folders_lose_their_cursors_but_keep_their_events(self):
        self.put()
        self.drain()
        self.store.compact_session('codex', store_key('session'))
        (self.home / 'spool' / 'codex' / store_key('session')).rmdir()
        self.reader.last_full = -1e18
        self.drain()
        with self.db.connect() as conn:
            dirs = [r[0] for r in conn.execute('SELECT path FROM sources')]
        self.assertTrue(all(d.startswith('segments/') for d in dirs))
        self.assertEqual(self.count(), 1)

    def test_new_revision_clears_an_analysis_error(self):
        self.put()
        self.drain()
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET error='boom',attempts=3,retry_ns=?", (time.time_ns() * 2,))
        self.put(call_id='later', received_time_ns=self.ns + 1)
        self.drain()
        row = self.session()
        self.assertEqual((row['error'], row['attempts'], row['retry_ns']), (None, 0, 0))

    def test_large_segment_is_resumed_from_its_cursor_and_a_live_session_goes_first(self):
        self.segment(events=[self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(7)])
        self.age()
        self.assertEqual(self.reader.step(max_events=2)['inserted'], 2)
        self.put(session_id='live')
        counts = self.reader.step(max_events=1)
        self.assertEqual((counts['inserted'], self.session('live')['event_count']), (1, 1))
        total = self.drain(max_events=2)
        self.assertEqual((total['inserted'], total['duplicates'], self.session()['event_count']), (5, 0, 7))

    def test_unfinished_line_of_one_session_does_not_hold_back_the_others(self):
        self.segment(events=[], session='partial', raw=json.dumps(self.event(session_id='partial')).encode()[:50])
        self.put(session_id='other')
        self.drain()
        self.assertEqual(self.session('other')['event_count'], 1)
        self.assertEqual(self.count('sessions'), 1)

    def test_full_rescan_longer_than_its_budget_resumes_instead_of_restarting(self):
        for i in range(6):
            self.put(session_id=f's{i}')
        self.drain()
        self.age()
        self.reader.step()
        checked = []
        real = Reader._read_dir

        def slow(reader, conn, d, budget, errors):
            checked.append(d.rel)
            until = time.monotonic() + 0.02
            while time.monotonic() < until:
                pass
            return real(reader, conn, d, budget, errors)
        self.reader.last_full = -1e18
        with patch.object(Reader, '_read_dir', slow):
            steps = 0
            while True:
                self.reader.step(max_seconds=0.03)
                steps += 1
                if self.reader.snapshot()['state'] == 'watching':
                    break
                self.assertLess(steps, 20)
        self.assertGreater(steps, 1)
        self.assertEqual(sorted(checked), sorted(set(checked)))       # * chaque dossier verifie une seule fois
        self.assertEqual(len(checked), 6)

    def test_live_folder_is_read_while_a_full_rescan_is_in_progress(self):
        for i in range(4):
            self.put(session_id=f's{i}')
        self.drain()
        self.age()
        self.reader.step()
        self.reader.last_full = -1e18
        self.reader.step(max_seconds=0)     # * relecture complete entamee
        with self.db.connect() as conn:
            self.reader.full_seen.update(r[0] for r in conn.execute('SELECT path FROM dirs'))
        self.put(session_id='s0', call_id='late', received_time_ns=self.ns + 1)
        self.assertEqual(self.reader.step()['inserted'], 1)     # * deja verifie, mais modifie depuis : relu
        self.assertIsNone(self.reader.full_seen)

    def test_pruned_session_leaves_the_console_with_its_results(self):
        self.put(session_id='kept')
        self.put(session_id='pruned')
        self.put(session_id='pruned', phase='end', status='success', received_time_ns=self.ns + 1)
        self.sync()
        pruned = self.session('pruned')['id']
        with self.db.connect() as conn:
            cid = conn.execute('SELECT id FROM calls WHERE session=?', (pruned,)).fetchone()[0]
            conn.execute("INSERT INTO outputs(call,text) VALUES(?,'x')", (cid,))
        generation = self.db.generation()
        shutil.rmtree(self.home / 'spool' / 'codex' / store_key('pruned'))
        self.reader.last_full = -1e18
        self.drain()
        with self.db.connect() as conn:
            left = {t: conn.execute(f'SELECT COUNT(*) FROM {t} WHERE session=?', (pruned,)).fetchone()[0]
                    for t in ('events', 'calls', 'agents', 'requests', 'findings')}
            outputs = conn.execute('SELECT COUNT(*) FROM outputs').fetchone()[0]
            sessions = [r[0] for r in conn.execute('SELECT skey FROM sessions')]
        self.assertEqual((left, outputs), (dict.fromkeys(left, 0), 0))
        self.assertEqual(sessions, [store_key('kept')])
        self.assertEqual(self.reader.snapshot()['removed_sessions'], 1)
        self.assertGreater(self.db.generation(), generation)

    def test_compacted_session_without_spool_folder_is_kept(self):
        self.put()
        self.drain()
        self.store.compact_session('codex', store_key('session'))
        (self.home / 'spool' / 'codex' / store_key('session')).rmdir()
        self.reader.last_full = -1e18
        self.drain()
        self.assertEqual((self.count(), self.count('sessions')), (1, 1))

    def test_unreadable_store_folder_never_removes_sessions(self):
        self.put()
        self.drain()
        real = os.scandir

        def denied(path):
            if Path(path).name == 'codex':
                raise PermissionError('acces refuse')
            return real(path)
        self.reader.last_full = -1e18
        with patch('agentwatch.console.ingest.os.scandir', denied):
            self.reader.step()
        self.assertEqual(self.reader.snapshot()['state'], 'watching')
        self.assertEqual((self.count(), self.count('sessions')), (1, 1))

    def test_spool_file_compacted_between_listing_and_reading_is_skipped_quietly(self):
        self.put(call_id='a')
        self.put(call_id='b', received_time_ns=self.ns + 1)
        real = Reader._read_file
        compacted = []

        def racing(reader, conn, path, *args):
            if not compacted:
                compacted.append(self.store.compact_session('codex', store_key('session')))
            return real(reader, conn, path, *args)
        with patch.object(Reader, '_read_file', racing):
            self.reader.step()
        self.assertEqual(self.reader.snapshot()['errors'], [])
        self.drain()
        self.assertEqual((self.count(), self.session()['event_count']), (2, 2))

    def test_duplicates_are_recognised_before_being_compressed(self):
        for i in range(3):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        self.drain()
        self.store.compact_session('codex', store_key('session'))
        with patch('agentwatch.console.ingest.compress_event', side_effect=AssertionError('compresse')):
            counts = self.drain()
        self.assertEqual(counts['duplicates'], 3)

    def test_spool_files_of_one_folder_share_a_few_transactions(self):
        for i in range(10):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        with patch('agentwatch.console.ingest.BATCH_FILES', 4):
            with patch.object(Reader, '_merge_session', autospec=True, side_effect=Reader._merge_session) as merge:
                self.drain()
        self.assertEqual(merge.call_count, 3)       # * lots de 4 + 4 + 2 fichiers
        self.assertEqual(self.session()['event_count'], 10)

    def test_ten_thousand_events_are_read_in_bounded_passes(self):
        lines = [self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(10_000)]
        for part in range(4):
            self.segment(f'segment-{part}.jsonl', lines[part::4])
        started = time.monotonic()
        counts = self.drain()
        elapsed = time.monotonic() - started
        self.assertEqual((counts['inserted'], self.count()), (10_000, 10_000))
        self.assertLess(elapsed, 30)
        self.reader.last_full = -1e18
        self.assertEqual(self.reader.step()['read'], 0)


    def test_record_sqlite_cannot_bind_is_invalid_and_the_folder_still_advances(self):
        # ! Phase non textuelle (objet) : autrefois ProgrammingError -> lot du dossier annule a chaque passage.
        poison = self.event(call_id='poison', phase={'nested': 1})
        good = [self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(3)]
        self.segment('segment-1.jsonl', [good[0], poison, *good[1:]])
        counts = self.drain()
        self.assertEqual((counts['inserted'], counts['invalid']), (3, 1))
        self.assertEqual((self.count(), self.session()['event_count']), (3, 3))
        self.assertEqual(self.reader.snapshot()['errors'], [])

    def test_unreadable_file_does_not_roll_back_the_other_files_of_its_folder(self):
        self.segment('segment-1.jsonl', [self.event(call_id='a', received_time_ns=self.ns)])
        bad = self.segment('segment-2.jsonl', [self.event(call_id='b', received_time_ns=self.ns + 1)])
        self.segment('segment-3.jsonl', [self.event(call_id='c', received_time_ns=self.ns + 2)])
        real = Reader._read_file

        def locked(reader, conn, path, *args):
            if os.path.basename(path) == bad.name:
                raise PermissionError(13, 'fichier verrouille')
            return real(reader, conn, path, *args)
        with patch.object(Reader, '_read_file', locked):
            counts = self.reader.step()
        self.assertEqual((counts['inserted'], self.count()), (2, 2))
        errors = self.reader.snapshot()['errors']
        self.assertTrue(len(errors) == 1 and bad.name in errors[0], errors)
        # * Fichier lisible de nouveau : lu au passage suivant (aucun curseur ne l'a marque comme lu).
        self.assertEqual(self.drain()['inserted'], 1)
        self.assertEqual(self.session()['event_count'], 3)

    def test_inserted_count_excludes_a_batch_rolled_back_by_the_database(self):
        self.segment('segment-1.jsonl', [self.event(call_id=f'c{i}', received_time_ns=self.ns + i) for i in range(3)])
        with patch.object(Reader, '_merge_session', side_effect=__import__('sqlite3').OperationalError('locked')):
            counts = self.reader.step()
        self.assertEqual((counts['read'], counts['inserted'], self.count()), (3, 0, 0))
        self.assertEqual(self.drain()['inserted'], 3)


if __name__ == '__main__':
    unittest.main()
