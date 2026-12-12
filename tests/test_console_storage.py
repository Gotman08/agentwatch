"""Stockage global de la console : migrations versionnees, projets normalises, rang de la source du projet."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
from contextlib import closing
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from agentwatch.collector.store import EventStore
from agentwatch.console import storage as STORAGE
from agentwatch.console.ingest import Reader, project_basis
from agentwatch.console.storage import (NO_PROJECT, NO_PROJECT_NAME, SCHEMA_VERSION, ConsoleDB, compress_event,
                                        decode_event, drop_sessions, normalize_project, pack, unpack)
from agentwatch.core.correlate import build_session
from agentwatch.core.schema import PHASE_SESSION_START, empty_event
from tests.test_console import Fixture


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name) / 'home' / 'console'

    def tearDown(self):
        self.temp.cleanup()

    def test_fresh_base_is_created_in_wal_with_its_version_recorded(self):
        db = ConsoleDB(self.state)
        self.assertEqual(db.meta('schema_version'), str(SCHEMA_VERSION))
        self.assertEqual(db.home, self.state.parent)
        with db.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('sessions', 'events', 'sources', 'dirs', 'calls', 'agents', 'requests', 'mcp_stats', 'findings',
                      'shapes', 'aggregates'):
            self.assertIn(table, tables)

    def test_reopening_is_idempotent_and_keeps_data(self):
        db = ConsoleDB(self.state)
        with db.connect() as conn:
            conn.execute("INSERT INTO sessions(id,client,skey,revision) VALUES('s','codex','k',1)")
        self.assertEqual(ConsoleDB(self.state).migrate(), SCHEMA_VERSION)
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 1)

    def test_newer_base_is_refused_without_being_modified(self):
        ConsoleDB(self.state)
        path = self.state / 'console.sqlite3'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
        with self.assertRaises(ValueError):
            ConsoleDB(self.state)
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '99')

    def test_interrupted_migration_is_replayed(self):
        # * Schema present mais version absente (arret entre les deux) : la migration est rejouee sans erreur.
        ConsoleDB(self.state)
        with closing(sqlite3.connect(self.state / 'console.sqlite3')) as conn, conn:
            conn.execute("DELETE FROM meta WHERE key='schema_version'")
        self.assertEqual(ConsoleDB(self.state).meta('schema_version'), str(SCHEMA_VERSION))

    def test_writer_waits_for_the_lock_instead_of_failing(self):
        # * Lecteur et analyse ecrivent en meme temps : une transaction qui lit avant d'ecrire attend son tour.
        db = ConsoleDB(self.state)
        holding, release = threading.Event(), threading.Event()

        def hold():
            with db.connect() as conn:
                conn.execute("INSERT INTO meta VALUES('hold','1')")
                holding.set()
                release.wait(5)
        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(holding.wait(5))
        timer = threading.Timer(0.3, release.set)
        timer.start()
        try:
            with db.connect() as conn:
                conn.executemany("DELETE FROM sources WHERE path=?", [])    # * transaction ouverte, rien d'ecrit
                conn.execute("SELECT COUNT(*) FROM meta").fetchone()
                conn.execute("INSERT INTO meta VALUES('after','1')")
        finally:
            release.set()
            holder.join(5)
            timer.cancel()
        self.assertEqual((db.meta('hold'), db.meta('after')), ('1', '1'))

    def test_background_writers_outwait_a_long_publication(self):
        # * Cas reel (store complet, rattrapage) : la premiere publication de 430e9532 (13 000 appels) tenait le verrou
        #   d'ecriture 20 s ; le lecteur et l'autre boucle d'analyse, limites a 15 s, echouaient en « database is
        #   locked ». Une requete de l'interface garde sa limite courte ; le lecteur attend son tour et lit tout.
        db = ConsoleDB(self.state)
        home = self.state.parent
        EventStore(home).write_event({**empty_event(), 'client': 'codex', 'session_id': 's', 'phase': 'start',
                                      'call_id': 'c'})
        holding, release = threading.Event(), threading.Event()

        def hold():
            with db.connect() as conn:
                conn.execute("INSERT INTO meta VALUES('hold','1')")
                holding.set()
                release.wait(5)
        holder = threading.Thread(target=hold)
        with patch.object(STORAGE, 'BUSY_WAIT_S', 0.2), patch.object(STORAGE, 'BACKGROUND_WAIT_S', 10.0):
            holder.start()
            self.assertTrue(holding.wait(5))
            timer = threading.Timer(1.0, release.set)
            timer.start()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    with db.connect() as conn:
                        conn.execute("INSERT INTO meta VALUES('ui','1')")
                reader = Reader(db, home)
                counts = reader.step()
            finally:
                release.set()
                holder.join(5)
                timer.cancel()
        self.assertEqual((counts['inserted'], reader.snapshot()['errors']), (1, []))

    def test_blobs_round_trip_and_absent_blob_is_none(self):
        self.assertEqual(unpack(pack({'a': [1, 'b']})), {'a': [1, 'b']})
        self.assertIsNone(unpack(None))

    def test_compressed_event_round_trips_and_is_smaller(self):
        raw = ('{"event_id":"e","client":"codex","params":{"cmd":"%s"}}' % ('ls -la ' * 300)).encode()
        blob = compress_event(raw)
        self.assertEqual(decode_event(blob)['params']['cmd'], 'ls -la ' * 300)
        self.assertLess(len(blob), len(raw) // 4)

    def test_packing_streams_the_same_json_as_a_single_encoding(self):
        # * Rapport ecrit par morceaux (memoire d'une grosse analyse) : meme texte, memes octets compresses.
        calls = [{'seq': i, 'label': '\u00e9' * (i % 4), 'tags': [1, None, 2.5]} for i in range(STORAGE.SPLIT_ITEMS * 3)]
        value = {'calls': calls,
                 'graph': {str(i): {'n': i} for i in range(STORAGE.SPLIT_ITEMS + 1)}, 'int_keys': {1: 'a', 2: 'b'},
                 'pair': (1, 2), 'flags': [True, False], 'none': None, 'deep': {'a': {'b': {'c': list(range(150))}}}}
        self.assertEqual(''.join(STORAGE.json_parts(value)), STORAGE.encode(value))
        self.assertEqual(pack(value), zlib.compress(STORAGE.encode(value).encode('utf-8'), 6))
        self.assertEqual(unpack(pack(value))['int_keys'], {'1': 'a', '2': 'b'})
        with self.assertRaises(ValueError):
            pack({'calls': [{'x': float('nan')}] * (STORAGE.SPLIT_ITEMS + 1)})

    def test_unpacked_chunks_stream_the_stored_json_with_bounded_pieces(self):
        # * Telechargement d'un rapport : le texte stocke, morceau par morceau, sans le decoder ni le tenir entier.
        value = {'calls': [{'seq': i, 'text': 'abc' * 200} for i in range(400)]}
        blob = pack(value)
        for size in (64, 4096, STORAGE.PACK_CHUNK):
            chunks = list(STORAGE.unpacked_chunks(blob, size))
            self.assertEqual(b''.join(chunks), STORAGE.encode(value).encode('utf-8'))
            self.assertTrue(all(len(c) <= size for c in chunks[:-1]), size)
        self.assertGreater(len(list(STORAGE.unpacked_chunks(blob, 4096))), 10)
        self.assertEqual(list(STORAGE.unpacked_chunks(b'')), [])

    def test_events_of_one_read_share_their_field_names_and_short_values(self):
        raw = lambda i: ('{"client":"codex","cwd":"C:/w/project","n":%d,"long":"%s"}' % (i, 'x' * 300)).encode()
        shared = {}
        a, b = (decode_event(compress_event(raw(i)), shared) for i in (1, 2))
        self.assertEqual((a['n'], b['n'], a['cwd']), (1, 2, 'C:/w/project'))
        self.assertIs(a['cwd'], b['cwd'])
        self.assertIs(next(iter(a)), next(iter(b)))
        self.assertIsNot(a['long'], b['long'], 'valeurs longues non retenues dans le dictionnaire partage')
        self.assertEqual(set(shared), {'codex', 'C:/w/project'})
        self.assertEqual(decode_event(compress_event(b'[1]')), [1])

    def test_dropped_sessions_take_every_derived_row_with_them(self):
        db = ConsoleDB(self.state)
        with db.connect() as conn:
            for sid in ('gone', 'kept'):
                conn.execute("INSERT INTO sessions(id,client,skey) VALUES(?,'codex',?)", (sid, sid))
                conn.execute("INSERT INTO events(session,client,event_id,at_ns,data) VALUES(?,'codex',?,1,x'00')",
                             (sid, sid))
                conn.execute("INSERT INTO calls(id,session,project,at_ms) VALUES(?,?,'p',1)", ('c-' + sid, sid))
                conn.execute("INSERT INTO outputs(call,text) VALUES(?,'x')", ('c-' + sid,))
                conn.execute("INSERT INTO agents(session,agent_id) VALUES(?,'main')", (sid,))
                conn.execute("INSERT INTO requests(session,seq) VALUES(?,0)", (sid,))
                conn.execute("INSERT INTO mcp_stats(session,server,tool) VALUES(?,'s','t')", (sid,))
                conn.execute("INSERT INTO findings(session,id) VALUES(?,'f')", (sid,))
                conn.execute("INSERT INTO shapes VALUES(?,'{}')", (sid,))
            drop_sessions(conn, ['gone'])
            tables = ('sessions', 'events', 'calls', 'outputs', 'agents', 'requests', 'mcp_stats', 'findings', 'shapes')
            counts = {t: conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in tables}
        self.assertEqual(counts, dict.fromkeys(tables, 1))
        self.assertEqual(db.generation(), 1)


class NormalizeTests(unittest.TestCase):
    def test_separators_trailing_slash_and_duplicate_slashes(self):
        self.assertEqual(normalize_project('D:\\work\\app\\', False)[1:], ('D:/work/app', 'app'))
        self.assertEqual(normalize_project('/srv//app/', False)[1:], ('/srv/app', 'app'))
        self.assertEqual(normalize_project('C:/', False)[1], 'C:/')

    def test_home_prefix_is_written_with_a_tilde(self):
        with patch('agentwatch.console.storage.Path.home', return_value=Path('/home/user')):
            masked = normalize_project('~/code/app', False)
            absolute = normalize_project('/home/user/code/app', False)
            self.assertEqual(normalize_project('/home/user', False)[1], '~')
            self.assertEqual(normalize_project('/home/username/x', False)[1], '/home/username/x')
        self.assertEqual(masked, absolute)
        self.assertEqual(masked[1], '~/code/app')

    def test_case_folding_follows_the_platform_flag(self):
        self.assertEqual(normalize_project('C:/Work/App', True)[0], normalize_project('c:\\work\\app', True)[0])
        self.assertNotEqual(normalize_project('/srv/App', False)[0], normalize_project('/srv/app', False)[0])
        self.assertEqual(normalize_project('C:/Work/App', True)[1:], ('C:/Work/App', 'App'))

    def test_values_that_are_not_folders_have_no_project(self):
        for value in (None, '', '   ', 3, 'relative/dir', 'mcp:server', 'https://example.test/x'):
            self.assertIsNone(normalize_project(value, False), value)


class BasisTests(unittest.TestCase):
    def test_session_start_of_the_main_thread_ranks_first_and_project_dir_beats_cwd(self):
        start = {'phase': PHASE_SESSION_START, 'project_dir': '/p', 'cwd': '/c'}
        self.assertEqual(project_basis(start), (5, '/p'))
        self.assertEqual(project_basis({**start, 'project_dir': None}), (4, '/c'))
        self.assertEqual(project_basis({'phase': 'start', 'cwd': '/c'}), (2, '/c'))
        self.assertEqual(project_basis({'phase': 'start', 'cwd': '/c', 'agent_id': 'sub'}), (0, '/c'))
        self.assertEqual(project_basis({'phase': 'start'}), (-1, None))


class ProjectTests(Fixture):
    def sessions(self):
        return {p['name']: p['sessions'] for p in self.db.projects()}

    def test_main_thread_folder_wins_over_an_earlier_sub_agent_folder(self):
        self.put(agent_id='sub', cwd=str(self.b), project_dir=None, received_time_ns=self.ns)
        self.sync()
        self.assertEqual(self.sessions(), {'b': 1})
        self.put(call_id='later', cwd=str(self.a), project_dir=None, received_time_ns=self.ns + 5_000_000_000)
        self.sync()
        self.assertEqual(self.sessions(), {'a': 1})
        with self.db.connect() as conn:
            projects = {r[0] for r in conn.execute('SELECT DISTINCT project FROM calls')}
        self.assertEqual(projects, {self.pa.id})

    def test_session_start_is_not_overridden_by_a_later_folder(self):
        self.put(phase=PHASE_SESSION_START, call_id=None, tool_name=None, tool_category=None, mcp_server=None,
                 mcp_tool=None, params=None)
        self.put(call_id='cd', cwd=str(self.b), project_dir=None, received_time_ns=self.ns + 1_000_000_000)
        self.sync()
        self.assertEqual(self.sessions(), {'a': 1})

    def test_sessions_without_folder_are_grouped_under_sans_projet(self):
        self.put(cwd=None, project_dir=None)
        self.sync()
        rows = self.db.projects()
        self.assertEqual([(r['id'], r['name'], r['path']) for r in rows], [(NO_PROJECT, NO_PROJECT_NAME, None)])
        with self.assertRaises(KeyError):
            self.db.project('unknown')

    def test_session_events_limit_keeps_the_most_recent_in_order(self):
        for i in range(5):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + i)
        self.sync()
        with self.db.connect() as conn:
            sid = conn.execute('SELECT id FROM sessions').fetchone()[0]
        events, revision, client = self.db.session_events(sid, 3)
        self.assertEqual([e['call_id'] for e in events], ['c2', 'c3', 'c4'])
        self.assertEqual((revision, client), (5, 'codex'))

    def test_session_events_limit_keeps_whole_calls_and_totals_the_rest(self):
        # * Cas reel (430e9532) : la coupe par evenement gardait des fins sans leur debut, soit des appels ouverts
        #   fantomes, et perdait les appels et erreurs coupes du resume.
        shell = dict(tool_name='Bash', tool_category='shell', mcp_server=None, mcp_tool=None)
        self.put(call_id='old-fail', received_time_ns=self.ns)
        self.put(call_id='old-fail', phase='end', status='error', received_time_ns=self.ns + 1)
        self.put(call_id='old-open', received_time_ns=self.ns + 2)
        # * Code 1 d'une recherche sans correspondance : requalifie en succes a l'analyse, pas une erreur.
        self.put(call_id='old-rg', params={'command': 'rg absent', 'shell_heads': ['rg']}, exit_code=1, **shell,
                 received_time_ns=self.ns + 3)
        self.put(call_id='old-rg', phase='end', status='error', exit_code=1, error_summary='', **shell,
                 params={'command': 'rg absent', 'shell_heads': ['rg']}, received_time_ns=self.ns + 4)
        self.put(call_id='old-copy', agent_id='child', phase='end', status='error',
                 evidence={'inherited_from_parent': True}, received_time_ns=self.ns + 5)
        for i in range(3):
            # * Debut ancien, fin et releve recents : un decoupage par evenement les separait.
            self.put(call_id=f'c{i}', received_time_ns=self.ns + 10 + i)
            self.put(call_id=f'c{i}', phase='end', status='error' if i == 2 else 'success', received_time_ns=self.ns + 20 + i)
            self.put(call_id=f'c{i}', phase='observation', received_time_ns=self.ns + 30 + i)
        self.sync()
        with self.db.connect() as conn:
            sid = conn.execute('SELECT id FROM sessions').fetchone()[0]
        outside = {}
        events, _, _ = self.db.session_events(sid, 9, outside)
        by_call = {}
        for e in events:
            by_call.setdefault(e['call_id'], []).append(e['phase'])
        self.assertEqual(by_call, {f'c{i}': ['start', 'end', 'observation'] for i in range(3)})
        self.assertEqual(outside, {'calls': 3, 'errors': 1, 'open': 1, 'events': 6})
        self.assertEqual(self.db.session_events(sid, 100, outside)[0][0]['call_id'], 'old-fail')

    def test_session_events_limit_counts_each_agent_copy_of_an_ended_call(self):
        # * Cas reel (01a1606e borne a 1 500 : 1 169 appels et 0 ouvert au lieu de 1 170 et 1) : le rollout d'un
        #   sous-agent Codex fourche rejoue le debut du spawn_agent du parent sous son propre agent_id, sans fin ni
        #   marque d'heritage. L'analyse complete en fait un appel ouvert distinct ; la fin du parent marquait tout le
        #   call_id comme termine et la copie n'etait jamais comptee hors fenetre.
        self.put(call_id='spawn', received_time_ns=self.ns)
        self.put(call_id='spawn', agent_id='child', received_time_ns=self.ns + 1)
        self.put(call_id='spawn', phase='end', status='success', received_time_ns=self.ns + 2)
        # * Seule fin d'un agent heritee du parent (ecartee) : son debut propre reste un appel ouvert.
        self.put(call_id='spawn', agent_id='other', received_time_ns=self.ns + 3)
        self.put(call_id='spawn', agent_id='other', phase='end', status='error',
                 evidence={'inherited_from_parent': True}, received_time_ns=self.ns + 4)
        for i in range(3):
            self.put(call_id=f'c{i}', received_time_ns=self.ns + 10 + i)
            self.put(call_id=f'c{i}', phase='end', status='success', received_time_ns=self.ns + 20 + i)
        while self.reader.step()['read']:
            pass
        with self.db.connect() as conn:
            sid = conn.execute('SELECT id FROM sessions').fetchone()[0]
        full = build_session(self.db.session_events(sid)[0], {})
        outside = {}
        window = build_session(self.db.session_events(sid, 6, outside)[0], {})
        self.assertEqual(sorted(c.key for c in full.calls if c.status == 'open'), ['child|spawn', 'other|spawn'])
        self.assertEqual(outside, {'calls': 3, 'errors': 0, 'open': 2, 'events': 5})
        self.assertEqual((len(window.calls) + outside['calls'], outside['open']),
                         (len(full.calls), sum(c.status == 'open' for c in full.calls)))


if __name__ == '__main__':
    unittest.main()
