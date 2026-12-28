"""Console : projets deduits des sessions, aucune ecriture dans les dossiers observes, analyses et contexte."""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.console import analysis, chat, mcp
from agentwatch.console.ingest import Reader
from agentwatch.console.maps import MapProcess
from agentwatch.console.server import Console, Server
from agentwatch.console.sources import capture
from agentwatch.console.storage import (NO_PROJECT, ConsoleDB, console_lock, encode, normalize_project,
                                        session_key)
from agentwatch.console.worker import AnalysisWorker
from agentwatch.core.schema import empty_event


def tree(path: Path) -> dict[str, str]:
    """Empreinte de tout un dossier : prouve qu'aucun fichier n'y a ete cree ni modifie."""
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(path.rglob("*"))}


class Fixture(unittest.TestCase):
    """Store AgentWatch synthetique + base de console, lus et analyses comme par les boucles de fond."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.a = self.root / 'a'
        self.b = self.root / 'b'
        self.a.mkdir(); self.b.mkdir()
        self.home = self.root / 'home'
        self.store = EventStore(self.home)
        self.db = ConsoleDB(self.home / 'console')
        self.reader = Reader(self.db, self.home)
        self.worker = AnalysisWorker(self.db, self.home, load_config(self.home))
        self.worker.settings['settle_s'] = 0
        self.ns = time.time_ns() - 3600 * 1_000_000_000

    def tearDown(self):
        self.temp.cleanup()

    def event(self, **values):
        e = empty_event()
        e.update(client='codex', session_id='session', phase='start', call_id='call', tool_name='mcp__example__lookup',
                 tool_category='mcp', mcp_server='example', mcp_tool='lookup', cwd=str(self.a), project_dir=str(self.a),
                 params={'id': 'record'}, received_time_ns=self.ns)
        e.update(values)
        e['received_time'] = datetime.fromtimestamp(e['received_time_ns'] / 1e9, timezone.utc).isoformat()
        return e

    def put(self, **values):
        e = self.event(**values)
        self.store.write_event(e)
        return e

    def sync(self):
        """Lecture complete puis analyse de toutes les sessions en attente."""
        while self.reader.step()['read']:
            pass
        for _ in range(50):
            due = self.worker.due()
            if not due:
                return
            for sid in due:
                self.worker.analyse(sid)

    def project(self, path):
        return self.db.project(normalize_project(str(path))[0])

    @property
    def pa(self):
        return self.project(self.a)

    @property
    def pb(self):
        return self.project(self.b)


class StorageTests(Fixture):
    def test_console_owner_lock_is_exclusive_and_released(self):
        state = self.home / 'console'
        with console_lock(state):
            with self.assertRaises(ValueError):
                with console_lock(state): pass
        with console_lock(state): pass

    def test_projects_are_the_working_folders_of_sessions_without_any_registry(self):
        self.put(session_id='one')
        self.put(session_id='two', cwd=str(self.b), project_dir=str(self.b))
        self.put(session_id='loose', cwd=None, project_dir=None)
        self.sync()
        names = sorted(p['name'] for p in self.db.projects())
        self.assertEqual(names, ['Sans projet', 'a', 'b'])
        self.assertEqual((self.pa.info()['sessions'], self.pb.info()['sessions']), (1, 1))
        self.assertEqual(self.db.project(NO_PROJECT).info()['sessions'], 1)
        self.assertIsNone(self.db.project(NO_PROJECT).root)

    def test_nothing_is_written_in_watched_folders(self):
        git = self.a / '.git' / 'info'
        git.mkdir(parents=True)
        (git / 'exclude').write_text('# local\n', 'utf-8')
        before = (tree(self.a), tree(self.b))
        self.put(); self.put(call_id='call', phase='end', status='success', received_time_ns=self.ns + 1_000_000_000)
        self.put(session_id='other', cwd=str(self.b), project_dir=str(self.b))
        self.sync()
        app = Console(self.home)
        chat.prepare_context(self.pa, {'sections': ['summary', 'plan', 'calls']})
        app.stop()
        self.assertEqual((tree(self.a), tree(self.b)), before)
        self.assertTrue((self.home / 'console' / 'console.sqlite3').is_file())

    def test_completion_without_cwd_stays_in_the_session_project(self):
        self.put(call_id='a')
        self.put(session_id='other', call_id='b', cwd=str(self.b), project_dir=str(self.b), received_time_ns=self.ns + 100)
        self.put(call_id='a', phase='end', cwd=None, project_dir=None, status='success', received_time_ns=self.ns + 2_000_000_000)
        self.put(session_id='other', call_id='b', phase='end', cwd=None, project_dir=None, status='failure',
                 received_time_ns=self.ns + 3_000_000_000)
        self.sync()
        ca = analysis.calls_page(self.pa, {})['items'][0]
        cb = analysis.calls_page(self.pb, {})['items'][0]
        self.assertEqual((ca['call_id'], ca['status'], ca['duration_ms']), ('a', 'success', 2000))
        self.assertEqual((cb['call_id'], cb['status']), ('b', 'failure'))
        self.assertEqual((self.pa.info()['events'], self.pb.info()['events']), (2, 2))

    def test_compaction_and_restart_do_not_duplicate_or_mutate_sources(self):
        self.put(); self.sync()
        self.store.compact_session('codex', self.store.session_dir('codex', 'session').name)
        paths = list((self.home / 'segments').rglob('*.jsonl'))
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        restarted = Reader(ConsoleDB(self.home / 'console'), self.home)
        restarted.step(); restarted.step()
        self.assertEqual(self.pa.info()['events'], 1)
        self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})

    def test_concurrent_readers_deduplicate_observations(self):
        for n in range(30):
            self.put(call_id=str(n), received_time_ns=self.ns + n)
        readers = [Reader(ConsoleDB(self.home / 'console'), self.home) for _ in range(4)]

        def drain(reader):
            # * Une passe est bornee dans le temps (ouverture lente de fichiers neufs, verrou attendu) : chaque
            #   lecteur repasse jusqu'a ne plus rien lire.
            while reader.step()['read']:
                pass
        threads = [threading.Thread(target=drain, args=(r,)) for r in readers]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual([r.snapshot()['errors'] for r in readers], [[]] * 4, 'aucun verrou refuse entre ecrivains')
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 30)
            self.assertEqual(tuple(db.execute('SELECT event_count,revision FROM sessions').fetchone()), (30, 30))


class AnalysisTests(Fixture):
    def test_real_error_statuses_are_counted_and_grouped(self):
        for n, status in enumerate(['error', 'timeout', 'denied']):
            self.put(call_id=str(n), phase='end', status=status)
        self.sync()
        self.assertEqual(self.pa.info()['failures'], 3)
        self.assertEqual(analysis.calls_page(self.pa, {'status': 'failure'})['total'], 3)

    def test_stable_pagination_with_equal_timestamps(self):
        for n in range(7): self.put(call_id=str(n))
        self.sync(); seen = []; q = {'limit': '2'}
        while True:
            p = analysis.calls_page(self.pa, q); seen.extend(c['id'] for c in p['items'])
            if not p['cursor']: break
            q['cursor'] = p['cursor']
        self.assertEqual(len(seen), 7); self.assertEqual(len(set(seen)), 7)

    def test_report_keeps_mcp_and_is_stored_in_the_console_base(self):
        self.put(); self.sync(); sid = session_key('codex', 'session')
        call = analysis.calls_page(self.pa, {})['items'][0]
        self.assertEqual((call['mcp_server'], call['mcp_tool']), ('example', 'lookup'))
        report = self.pa.report(sid)['report']
        self.assertIn('observed_dependency_graph', report)
        self.assertEqual(report['console_scope']['project'], self.pa.id)
        with self.assertRaises(KeyError): self.pb.report(sid)


class ContextTests(Fixture):
    def test_call_and_event_context_respects_mcp_result_and_text_filters(self):
        for cid, server, status in [('excluded', 'example', 'success'), ('selected', 'other', 'error')]:
            self.put(call_id=cid, mcp_server=server, target=cid)
            self.put(call_id=cid, mcp_server=server, target=cid, phase='end', status=status, received_time_ns=self.ns + 1_000_000_000)
        self.sync()
        ctx = chat.prepare_context(self.pa, {'sections': ['calls', 'events'], 'mcp': 'other', 'status': 'failure', 'search': 'selected'})
        self.assertEqual([c['call_id'] for c in ctx['bundle']['sections']['calls']['items']], ['selected'])
        self.assertEqual({e['call_id'] for e in ctx['bundle']['sections']['events']['items']}, {'selected'})

    def test_budget_keeps_recent_calls_instead_of_omitting_the_entire_section(self):
        for n in range(20):
            self.put(call_id=str(n), params={'description': 'x' * 1000}, received_time_ns=self.ns + n * 1_000_000)
        self.sync()
        ctx = chat.prepare_context(self.pa, {'sections': ['calls'], 'budget_chars': 8000})
        selected = ctx['bundle']['sections']['calls']['items']
        self.assertGreater(len(selected), 0); self.assertLess(len(selected), 20)
        self.assertEqual(selected[0]['call_id'], '19')
        self.assertTrue(ctx['bundle']['omissions']); self.assertLessEqual(ctx['chars'], 8000)

    def test_native_output_is_verified_masked_and_persisted_without_source_changes(self):
        native = self.root / 'native'; native.mkdir(); self.home.mkdir(exist_ok=True)
        (self.home / 'config.json').write_text(encode({'health': {'codex_sessions_dir': str(native)}}), 'utf-8')
        name = 'rollout-2026-10-11T00-00-00-session.jsonl'; path = native / name
        record = {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'call',
                  'output': 'password=secretvalue123\n{"api_key":"jsonsecret123"}\n' + ('output ' * 500)}}
        path.write_text(encode(record) + '\n', 'utf-8'); before = path.read_bytes()
        source = {'source': {'file': name, 'offset': 0, 'line': 1}, 'source_identity': {'record_type': 'response_item', 'item_id': 'call'}}
        self.put(); self.put(phase='end', status='success', evidence=source, received_time_ns=self.ns + 1_000_000_000)
        self.sync(); cid = analysis.calls_page(self.pa, {})['items'][0]['id']
        output = capture(self.pa, cid, self.home, 1000)
        self.assertFalse(output['complete']); self.assertNotIn('secretvalue123', output['text']); self.assertNotIn('jsonsecret123', output['text'])
        self.assertEqual(before, path.read_bytes())
        path.write_text(encode({'type': 'response_item', 'payload': {'call_id': 'different', 'output': 'WRONG'}}), 'utf-8')
        with self.assertRaises(ValueError): capture(self.pa, cid, self.home)
        context = chat.prepare_context(self.pa, {'sections': ['outputs']})
        self.assertNotIn('WRONG', encode(context)); self.assertIn('output', encode(context))
        self.put(session_id='b', cwd=str(self.b), project_dir=str(self.b)); self.sync()
        with self.assertRaises(KeyError): capture(self.pb, cid, self.home)

    def test_context_has_only_one_project_and_snapshot_is_immutable(self):
        self.put(target='only-A'); self.put(session_id='b', target='SECRET-B', cwd=str(self.b), project_dir=str(self.b))
        self.sync()
        ctx = chat.prepare_context(self.pa, {'sections': ['calls', 'events'], 'call_limit': 1})
        self.assertNotIn('SECRET-B', encode(ctx)); self.assertEqual(ctx['bundle']['project']['id'], self.pa.id)
        self.put(call_id='new', target='after-preview'); self.sync()
        with self.pa.db() as db: stored = db.execute('SELECT data,digest FROM contexts WHERE id=?', (ctx['id'],)).fetchone()
        self.assertNotIn('after-preview', stored[0]); self.assertEqual(stored[1], ctx['digest'])

    def test_budget_marks_omissions_and_redacts_plan_secrets(self):
        self.put(); self.sync()
        (self.a / 'PLAN.md').write_text('# A\npassword=supersecret123\n' + 'x' * 12000, 'utf-8')
        ctx = chat.prepare_context(self.pa, {'sections': ['summary', 'plan'], 'budget_chars': 8000})
        self.assertLessEqual(ctx['chars'], 8000); self.assertTrue(ctx['bundle']['omissions'])
        self.assertNotIn('supersecret123', encode(ctx))
        ctx = chat.prepare_context(self.pa, {'sections': ['plan'], 'budget_chars': 24000})
        self.assertNotIn('supersecret123', encode(ctx)); self.assertIn('<secret:', encode(ctx))

    def test_quoted_json_secret_with_an_escaped_quote_is_fully_masked(self):
        text = chat._redact(r'{"password": "debut\"finvisible", "user": "bob"}', b'k' * 32)
        self.assertNotIn('debut', text); self.assertNotIn('finvisible', text)
        self.assertRegex(text, r'^\{"password": "<secret:[0-9a-f]{10}>", "user": "bob"\}$')
        # Value cut right after a backslash: still masked.
        self.assertNotIn('coupe', chat._redact('"password": "coupe\\"', b'k' * 32))

    def test_cli_adapters_do_not_load_working_project_or_enable_writes(self):
        with patch('agentwatch.console.chat.shutil.which', return_value='provider.exe'):
            c = chat.command('codex', self.root, 'chosen'); a = chat.command('claude', self.root, None)
        self.assertIn('read-only', c); self.assertIn('--ignore-user-config', c); self.assertIn('hooks', c)
        self.assertIn('mcp_servers={}', c); self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', c)
        self.assertIn('--safe-mode', a); self.assertEqual(a[a.index('--tools') + 1], '')

    def test_codex_and_claude_packets_are_real_text_or_errors(self):
        self.assertEqual(chat.parse_reply('codex', {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'answer'}})[0], 'answer')
        self.assertEqual(chat.parse_reply('claude', {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'answer'}]}})[0], 'answer')
        self.assertTrue(chat.parse_reply('claude', {'type': 'result', 'is_error': True, 'result': 'login required'})[2])

    def test_provider_failure_persists_and_cannot_reuse_another_projects_context(self):
        self.put(); self.put(session_id='b', cwd=str(self.b), project_dir=str(self.b)); self.sync()
        manager = chat.ChatManager(self.home / 'console'); ctx = chat.prepare_context(self.pa, {'sections': ['summary']})
        with patch('agentwatch.console.chat.shutil.which', return_value='missing.exe'):
            with self.assertRaises(ValueError):
                manager.start(self.pb, {'context_id': ctx['id'], 'message': 'question'})
            result = manager.start(self.pa, {'context_id': ctx['id'], 'message': 'question'})
            manager.jobs[result['message']]['thread'].join(5)
        messages = self.pa.conversation(result['conversation']); self.assertEqual(messages[-1]['status'], 'failed')
        self.assertIsNotNone(messages[-1]['error']); manager.stop()
        with self.assertRaises(KeyError): self.pb.conversation(result['conversation'])

    def test_result_sections_are_read_from_tables_never_from_the_full_report(self):
        self.put(); self.put(phase='end', status='success', received_time_ns=self.ns + 1_000_000_000); self.sync()
        from agentwatch.console.storage import Project
        with patch.object(Project, 'report', side_effect=AssertionError('rapport complet decompresse')):
            ctx = chat.prepare_context(self.pa, {'sections': ['findings', 'coverage', 'agents'], 'budget_chars': 60000})
        sections = ctx['bundle']['sections']
        coverage = sections['coverage']['items'][0]
        # * Portee de la console (console_scope), plus l'ancienne cle project_scope toujours vide.
        self.assertEqual(coverage['console_scope']['project'], self.pa.id)
        self.assertNotIn('project_scope', encode(ctx['bundle']))
        sid = coverage['session']
        self.assertEqual(sections['findings']['console_scope'][sid]['project'], self.pa.id)
        self.assertIn('main', [a['agent_id'] for a in sections['agents']['items']])

    def test_budget_masks_only_kept_items_and_never_exceeds_the_budget(self):
        for n in range(120):
            self.put(call_id=str(n), params={'description': 'x' * 400}, received_time_ns=self.ns + n * 1_000_000)
        self.reader.step(max_events=100_000, max_seconds=30)
        real, seen = chat.mask_secrets, []

        def counting(text, key):
            seen.append(1)
            return real(text, key)
        for budget in (8000, 240000):
            seen.clear()
            with patch.object(chat, 'mask_secrets', counting):
                ctx = chat.prepare_context(self.pa, {'sections': list(chat.SECTIONS), 'call_limit': 120,
                                                     'budget_chars': budget})
            self.assertLessEqual(ctx['chars'], budget)
            if budget == 8000:
                small, kept = len(seen), len(ctx['bundle']['sections'].get('calls', {}).get('items', []))
                self.assertLess(kept, 120)
                self.assertTrue(any(o['section'] in ('calls', 'events') for o in ctx['bundle']['omissions']))
        # * Petit budget : seuls les elements gardes sont masques (au lieu des 120 appels et 100 observations).
        self.assertLess(small * 3, len(seen))

    def test_prepared_contexts_expire_but_conversations_keep_their_copy(self):
        self.put(); self.sync()
        ids = [chat.prepare_context(self.pa, {'sections': ['summary']})['id'] for _ in range(3)]
        with self.db.connect() as db:
            db.execute('UPDATE contexts SET created_ns=? WHERE id=?', (time.time_ns() - 2 * chat.CONTEXT_TTL_S * 10**9, ids[0]))
        self.assertEqual(chat.prune_contexts(self.db, keep=1), 2)
        with self.db.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM contexts')], [ids[2]])
        self.assertEqual(chat.prune_contexts(self.db), 0)

    def test_chat_job_is_done_even_when_the_database_refuses_the_final_update(self):
        import sqlite3
        self.put(); self.sync(); project = self.pa
        manager = chat.ChatManager(self.home / 'console')
        job = {'project': project.id, 'conversation': 'c', 'message': 'm', 'proc': None, 'cancel': False,
               'done': False, 'thread': None}
        line = encode({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'ok'}})
        args = [sys.executable, '-c', f'import sys; sys.stdin.read(); print({line!r})']
        from agentwatch.console.storage import Project
        with patch.object(Project, 'db', side_effect=sqlite3.OperationalError('database is locked')):
            manager._run(project, job, args, 'prompt', 'codex')
        self.assertTrue(job['done'])
        self.assertIsNotNone(job['proc'].wait(5))   # * fournisseur arrete, pas laisse orphelin


class HttpTests(Fixture):
    def setUp(self):
        super().setUp()
        self.put(); self.put(phase='end', status='success', received_time_ns=self.ns + 500_000_000)
        self.put(session_id='b', cwd=str(self.b), project_dir=str(self.b))
        self.sync()
        self.app = Console(self.home); self.server = Server(self.app, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.open(self.url + '/').read(); self.csrf = json.load(self.opener.open(self.url + '/api/bootstrap'))['csrf']

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.app.stop(); self.thread.join(); super().tearDown()

    def request(self, path, data=None, **headers):
        if data is not None: headers.setdefault('Content-Type', 'application/json')
        request = urllib.request.Request(self.url + path, data=encode(data).encode() if data is not None else None, headers=headers)
        return self.opener.open(request)

    def test_mutations_require_csrf_and_reject_foreign_origin(self):
        body = {'project': self.pa.id, 'sections': []}
        for headers in ({}, {'X-AgentWatch-CSRF': self.csrf, 'Origin': 'http://evil.example'}):
            with self.assertRaises(urllib.error.HTTPError) as exc: self.request('/api/context', body, **headers)
            self.assertEqual(exc.exception.code, 403)
        with self.request('/api/context', body, **{'X-AgentWatch-CSRF': self.csrf}) as response:
            self.assertEqual(json.load(response)['bundle']['project']['id'], self.pa.id)

    def test_read_api_requires_local_session_and_unknown_call_is_scoped(self):
        with self.assertRaises(urllib.error.HTTPError) as exc: urllib.request.urlopen(self.url + '/api/projects')
        self.assertEqual(exc.exception.code, 403)
        cid = analysis.calls_page(self.pa, {})['items'][0]['id']
        sa, sb = session_key('codex', 'session'), session_key('codex', 'b')
        self.assertEqual(json.load(self.request(f'/api/sessions/{sa}/calls/{cid}'))['call']['id'], cid)
        for path in (f'/api/sessions/{sb}/calls/{cid}', f'/api/sessions/{sa}/calls/not-in-this-session',
                     '/api/projects/unknown-project/conversations'):
            with self.assertRaises(urllib.error.HTTPError) as exc: self.request(path)
            self.assertEqual(exc.exception.code, 404)

    def test_static_script_and_derived_projects_are_served(self):
        with self.request('/app.js') as response:
            self.assertIn(b'new Live(', response.read())
            self.assertTrue(response.headers['Content-Type'].startswith('text/javascript'))
        d = json.load(self.request('/api/bootstrap'))
        self.assertEqual(sorted(p['name'] for p in d['projects']), ['a', 'b'])

    def test_old_per_root_routes_are_gone(self):
        # * Projets deduits des sessions : plus de registre de racines, de selecteur de dossier, ni des vues de
        #   l'ancienne interface par racine (resume, chronologie par seaux, tendances, comparaison, observations).
        csrf = {'X-AgentWatch-CSRF': self.csrf}
        for path, data in (('/api/projects', {'root': str(self.a)}), ('/api/folders', None),
                           (f'/api/projects/{self.pa.id}/unfollow', {}), (f'/api/projects/{self.pa.id}/trends', {}),
                           (f'/api/projects/{self.pa.id}/summary', None), (f'/api/projects/{self.pa.id}/timeline', None),
                           (f'/api/projects/{self.pa.id}/history', None), (f'/api/projects/{self.pa.id}/events', None),
                           (f'/api/projects/{self.pa.id}/calls', None), (f'/api/projects/{self.pa.id}/mcp', None)):
            with self.assertRaises(urllib.error.HTTPError, msg=path) as exc:
                self.request(path, data, **(csrf if data is not None else {}))
            self.assertEqual(exc.exception.code, 404, path)

    def test_session_report_downloads_as_json_or_markdown(self):
        sid = session_key('codex', 'session')
        base = f'/api/projects/{self.pa.id}/report/{sid}'
        with self.request(base + '?format=json') as response:
            self.assertIn('attachment', response.headers['Content-Disposition'])
            self.assertEqual(json.load(response)['console_scope']['project'], self.pa.id)
        with self.request(base + '?format=md') as response:
            self.assertTrue(response.headers['Content-Type'].startswith('text/markdown'))
        with self.assertRaises(urllib.error.HTTPError) as exc: self.request(f'/api/projects/{self.pb.id}/report/{sid}')
        self.assertEqual(exc.exception.code, 404)
        # * JSON : exactement le texte stocke, envoye par morceaux (jamais decode), longueur annoncee juste.
        from agentwatch.console import server as SV
        from agentwatch.console.storage import Project, unpack as unpack_blob
        with self.db.connect() as db: blob = db.execute('SELECT report FROM sessions WHERE id=?', (sid,)).fetchone()[0]
        with patch.object(Project, 'report', side_effect=AssertionError('rapport decode')),                 patch('agentwatch.console.storage.unpack', side_effect=AssertionError('rapport decode')),                 self.request(base + '?format=json') as response:
            body = response.read()
            self.assertEqual(int(response.headers['Content-Length']), len(body))
        self.assertEqual(json.loads(body), unpack_blob(blob))
        # * Markdown d'un rapport trop gros : refus explicite (le JSON reste telechargeable).
        with patch.object(SV, 'MARKDOWN_MAX_BYTES', 10):
            with self.assertRaises(urllib.error.HTTPError) as exc: self.request(base + '?format=md')
        self.assertEqual(exc.exception.code, 400)
        self.assertIn('JSON', json.loads(exc.exception.read())['error'])

    def test_mcp_metrics_follow_the_project_and_exact_tool(self):
        result = mcp.overview(self.pa, {'tool': 'mcp__example__lookup'})
        self.assertEqual(result['total']['median_ms'], 500)
        self.assertEqual(result['total']['calls'], 1)
        self.assertEqual(mcp.overview(self.pb, {'tool': 'none'})['total']['calls'], 0)
        for module, kind in (('view-mcp.js', 'text/javascript'), ('gantt.js', 'text/javascript'), ('app.css', 'text/css')):
            with self.request('/' + module) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.headers['Content-Type'].startswith(kind))

    def test_static_files_are_flat_known_names_behind_the_session_cookie(self):
        # * Seuls les fichiers de static/ a un segment (minuscules, .js ou .css) sont servis ; rien d'autre du paquet.
        for path in ('/nope.js', '/vendor/agenttrail/bin/agenttrail.mjs', '/server.py', '/%2e%2e/server.py',
                     '/..%2fserver.py', '/App.js', '/app.js/', '/static/app.js'):
            with self.assertRaises(urllib.error.HTTPError) as exc: self.request(path)
            self.assertEqual(exc.exception.code, 404, path)
        with self.assertRaises(urllib.error.HTTPError) as exc: urllib.request.urlopen(self.url + '/app.js')
        self.assertEqual(exc.exception.code, 403)

    def test_starting_map_does_not_hold_the_console_lock(self):
        # * Demarrage d'une carte (jusqu'a 13 s) : liste des projets et autres cartes ne l'attendent pas.
        entered, release = threading.Event(), threading.Event()

        def slow_start(observer):
            entered.set()
            release.wait(5)
        with patch.object(MapProcess, 'start', slow_start):
            thread = threading.Thread(target=self.app.map_for, args=(self.pa,))
            thread.start()
            self.assertTrue(entered.wait(5))
            try:
                self.assertTrue(self.app.lock.acquire(timeout=1), 'verrou de la console tenu pendant le demarrage')
                self.app.lock.release()
                self.assertIn(self.pa.id, [p['id'] for p in self.app.projects()])
            finally:
                release.set()
                thread.join(5)

    def test_viewed_session_is_analysed_first(self):
        with self.db.connect() as db:
            sid = db.execute('SELECT id FROM sessions WHERE project=?', (self.pa.id,)).fetchone()[0]
        self.request(f'/api/sessions/{sid}/calls').read()
        self.assertIn(sid, self.app.worker.focused)

    def test_aggregates_are_served_and_unknown_aggregate_or_project_is_404(self):
        data = json.load(self.request('/api/overview'))
        self.assertEqual(data['data']['totals']['sessions'], 2)
        self.assertIn('priced_sessions', data['data']['totals'])
        scoped = json.load(self.request(f'/api/overview?project={self.pa.id}'))
        self.assertEqual(scoped['data']['totals']['sessions'], 1)
        # * Route historique retiree, agregat ou projet inconnus : 404, sans ligne de cache creee.
        for path in ('/api/aggregates/overview', '/api/nothing', '/api/overview?project=inconnu'):
            with self.assertRaises(urllib.error.HTTPError) as exc: self.request(path)
            self.assertEqual(exc.exception.code, 404, path)
        with self.db.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM aggregates WHERE scope LIKE 'inconnu%'").fetchone())

    def test_shutdown_requires_local_token_and_returns_before_stopping(self):
        with self.assertRaises(urllib.error.HTTPError) as exc: self.request('/api/shutdown', {})
        self.assertEqual(exc.exception.code, 403)
        response = json.load(self.request('/api/shutdown', {}, **{'X-AgentWatch-CSRF': self.csrf}))
        self.assertTrue(response['stopping'])
        self.thread.join(3); self.assertFalse(self.thread.is_alive())

    def test_feedback_goes_to_the_agentwatch_home_and_requeues_only_concerned_sessions(self):
        from agentwatch.reports.feedback import load_feedback
        with self.db.connect() as db:
            sid = db.execute('SELECT id FROM sessions WHERE project=?', (self.pa.id,)).fetchone()[0]
            db.execute("INSERT INTO findings(session,id) VALUES(?,?)", (sid, 'finding-id'))
        path = f'/api/projects/{self.pa.id}/feedback'
        for mark in ['relevant', 'false-positive', 'clear']:
            self.request(path, {'id': 'finding-id', 'mark': mark}, **{'X-AgentWatch-CSRF': self.csrf}).read()
            self.assertEqual('finding-id' in load_feedback(self.home), mark != 'clear')
        with self.db.connect() as db:
            pending = dict(db.execute('SELECT project,revision!=analysed_revision FROM sessions').fetchall())
        self.assertEqual((pending[self.pa.id], pending[self.pb.id]), (1, 0))
        self.assertFalse((self.a / 'feedback.json').exists())
        self.assertTrue(self.app.read_wake.is_set() and self.app.small_wake.is_set(), 'analyse au repos reveillee')

    def test_requested_reanalysis_runs_now_and_wakes_the_idle_analysis_loops(self):
        # * Bouton Recalculer : analysee tout de suite meme juste apres une analyse (hors debounce de session vivante).
        with self.db.connect() as db:
            sid = db.execute('SELECT id FROM sessions WHERE project=?', (self.pa.id,)).fetchone()[0]
            db.execute('UPDATE sessions SET analysed_revision=revision,analysed_ns=?,last_ns=? WHERE id=?',
                       (time.time_ns(), time.time_ns(), sid))
        self.assertNotIn(sid, self.app.worker.due())
        self.app.read_wake.clear(); self.app.small_wake.clear()
        out = json.load(self.request(f'/api/sessions/{sid}/analyse', {}, **{'X-AgentWatch-CSRF': self.csrf}))
        self.assertTrue(out['queued'])
        self.assertTrue(self.app.read_wake.is_set() and self.app.small_wake.is_set())
        self.assertEqual(self.app.worker.due()[0], sid)

    def test_health_degrades_without_the_collector_api_and_uses_it_when_present(self):
        absent = {'agentwatch.collector.daemon': None, 'agentwatch.collector.health': None}
        with patch.dict(sys.modules, absent):
            d = json.load(self.request('/api/health'))
        self.assertIsNone(d['collection'])
        self.assertIn('running', d['collector'])
        self.assertNotIn('projects', d, 'la liste des projets est servie par /api/projects, pas par la sante')
        self.assertEqual((d['reader']['state'], d['analysis']['analysed']), ('starting', 0))
        rows = [{'client': 'codex', 'state': 'ok'}]
        present = {'agentwatch.collector.daemon': types.SimpleNamespace(collector_status=lambda home: {'alive': True}),
                   'agentwatch.collector.health': types.SimpleNamespace(collection_status=lambda home, cfg: rows)}
        with patch.dict(sys.modules, present):
            cached = json.load(self.request('/api/health'))
            d = json.load(self.request('/api/health?refresh=1'))
        self.assertIsNone(cached['collection'], 'sante en cache quelques secondes')
        self.assertEqual((d['collector'], d['collection']), ({'alive': True, 'running': True}, rows))

    def test_embedded_collector_is_optional_and_runs_when_available(self):
        with patch.dict(sys.modules, {'agentwatch.collector.daemon': None}):
            app = Console(self.home, with_collector=True)
            app.start()
            app.stop()
        self.assertIn('absent', app.collector['error'])
        started = threading.Event()

        class Collector:
            def __init__(self, home, cfg):
                self.home = home

            def run_forever(self, stop, interval_s=2.0):
                started.set()
                stop.wait(10)
        with patch.dict(sys.modules, {'agentwatch.collector.daemon': types.SimpleNamespace(Collector=Collector)}):
            app = Console(self.home, with_collector=True)
            app.start()
            self.assertTrue(started.wait(5))
            self.assertTrue(app.collector['active'])
            # * Etat lu dans le battement : ce processus tient le verrou -> en marche ; un autre -> en attente.
            mine = app.embedded_collector({'alive': True, 'pid': os.getpid()})
            self.assertEqual((mine['state'], mine['running']), ('running', True))
            other = app.embedded_collector({'alive': True, 'pid': os.getpid() + 1})
            self.assertEqual((other['state'], other['running']), ('standby', False))
            self.assertEqual(app.embedded_collector({})['state'], 'starting')
            app.stop()
        self.assertFalse(app.collector['active'])
        self.assertEqual(app.embedded_collector({'alive': True, 'pid': os.getpid()})['state'], 'stopped')

    def test_embedded_collector_restarts_after_an_incident_but_not_after_an_explicit_stop(self):
        runs = []

        class Collector:
            def __init__(self, home, cfg):
                pass

            def run_forever(self, stop, interval_s=2.0):
                runs.append(1)
                if len(runs) == 1:
                    raise RuntimeError('panne')
                if len(runs) == 2:
                    return {'started': True, 'ticks': 3, 'reason': 'OSError: disque plein'}
                return {'started': True, 'ticks': 1, 'reason': 'arret demande : --stop-follow'}
        with patch.dict(sys.modules, {'agentwatch.collector.daemon': types.SimpleNamespace(Collector=Collector)}),                 patch('agentwatch.console.server.COLLECTOR_RETRY_S', 0.01):
            app = Console(self.home, with_collector=True)
            app._collect()
        self.assertEqual((len(runs), app.collector['restarts']), (3, 2))
        self.assertFalse(app.collector['active'])
        self.assertIn('--stop-follow', app.collector['error'])
        self.assertIn('Relancez la console', app.collector['error'])
        self.assertEqual(app.embedded_collector(None)['state'], 'stopped')

    def test_past_message_context_cannot_be_read_from_another_project(self):
        ctx = chat.prepare_context(self.pa, {'sections': ['summary']})
        with self.pa.db() as db:
            db.execute("INSERT INTO conversations VALUES(?,?,?,?)", ('conversation', self.pa.id, 'question', self.ns))
            db.execute("INSERT INTO messages(id,conversation,role,content,status,created_ns,context,digest,provider) VALUES(?,?,?,?,?,?,?,?,?)",
                       ('message', 'conversation', 'user', 'question', 'complete', self.ns, encode(ctx['bundle']), ctx['digest'], 'codex'))
        response = json.load(self.request(f'/api/projects/{self.pa.id}/message-context/message'))
        self.assertEqual(response['digest'], ctx['digest'])
        with self.assertRaises(urllib.error.HTTPError) as exc:
            self.request(f'/api/projects/{self.pb.id}/message-context/message')
        self.assertEqual(exc.exception.code, 404)


@unittest.skipUnless(shutil.which('node'), 'Node.js requis pour verifier le vrai observateur Map')
class NativeMapTests(Fixture):
    def setUp(self):
        super().setUp()
        self.put(); self.put(session_id='b', cwd=str(self.b), project_dir=str(self.b)); self.sync()

    def test_file_change_bursts_are_durable_beyond_the_preview_and_resume(self):
        observer = MapProcess(self.pa); observer.start()
        try:
            self.assertTrue(observer.info()['running'], observer.error)
            for n in range(25): (self.a / f'burst-{n}.txt').write_text(str(n))
            time.sleep(.35)
            observer.capture_changes()
            with self.pa.db() as db:
                paths = {r[0] for r in db.execute('SELECT path FROM changes WHERE project=?', (self.pa.id,))}
            self.assertEqual(paths, {f'burst-{n}.txt' for n in range(25)})
            self.assertEqual(observer.capture_changes(), 0)
            observer.stop(); observer.start()
            (self.a / 'after-restart.txt').write_text('new'); time.sleep(.2)
            observer.capture_changes()
            with self.pa.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(DISTINCT path) FROM changes").fetchone()[0], 26)
        finally: observer.stop()
        self.assertFalse((self.a / '.agentwatch').exists())

    def test_two_real_watchers_follow_different_projects_simultaneously(self):
        a, b = MapProcess(self.pa), MapProcess(self.pb); a.start(); b.start()
        try:
            self.assertNotEqual(a.port, b.port)
            (self.a / 'only-a.txt').write_text('a'); (self.b / 'only-b.txt').write_text('b'); time.sleep(.25)
            a.cache_at = b.cache_at = 0
            self.assertEqual(a.model()['activity']['file'], 'only-a.txt')
            self.assertEqual(b.model()['activity']['file'], 'only-b.txt')
            self.assertEqual(a.project.id, self.pa.id); self.assertEqual(b.project.id, self.pb.id)
        finally: a.stop(); b.stop()

    def test_map_observes_real_files_writes_nothing_there_and_disables_setup(self):
        observer = MapProcess(self.pa); observer.start()
        try:
            self.assertTrue(observer.info()['running'], observer.error)
            (self.a / 'real.txt').write_text('real change'); time.sleep(.2); observer.cache_at = 0
            self.assertEqual(observer.model()['activity']['file'], 'real.txt')
            self.assertFalse((self.a / 'PLAN.md').exists()); self.assertFalse((self.a / 'AGENTS.md').exists())
            self.assertTrue((observer.state / 'file-events.jsonl').is_file())
            req = urllib.request.Request(f'http://127.0.0.1:{observer.port}/setup-board', data=b'{}', headers={'X-AgentWatch-Internal': observer.token})
            with self.assertRaises(urllib.error.HTTPError) as exc: urllib.request.urlopen(req)
            self.assertEqual(exc.exception.code, 403)
        finally: observer.stop()
        self.assertFalse(observer.info()['running'])
        self.assertEqual(sorted(os.listdir(self.a)), ['real.txt'])

    def test_project_without_local_folder_has_no_map(self):
        observer = MapProcess(self.db.project(NO_PROJECT)); observer.start()
        self.assertFalse(observer.info()['running']); self.assertIn('indisponible', observer.error)


if __name__ == '__main__':
    unittest.main()
