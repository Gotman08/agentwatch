"""Sessions a relire par `reimport` : avis dans chaque commande d'analyse, AVANT tout calcul long, champ
`stale_sessions` des sorties JSON, lignes de `sessions --json` marquees `"stale": true` (gardees en cache sans la
marque, recalculees apres `reimport`).

# * Constate le 2026-12-12 sur un store de la version 1.0.0 mis a jour : seuls `sessions` et `doctor` le disaient ;
#   trends, report, proposals et mcp montraient des chiffres perimes sans rien dire (Codex 39 867 appels / 1 500
#   erreurs au lieu de 40 090 / 1 727). `sessions` ne le disait qu'apres avoir construit toutes ses lignes (307 s sur le
#   store complet).
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import session_key
from agentwatch.core import session as SESSION
from agentwatch.reports import mcp_report as MCP
from agentwatch.reports import proposals as PR
from agentwatch.reports import trends as TR
from agentwatch.reports.shared_json import expand_report
from tests.test_codex_rollout_fixes import PAGE, ROOT, page_builder
from tests.test_collect_claude_lineage import SID2
from tests.test_collect_claude_transcripts import SID
from tests.test_reimport import _ClaudeHome, _CodexHome, _CodexOld, _forget_caches, _old_ids
from tests.test_rollouts import RolloutBuilder

NOTICE = "importee(s) par une version precedente d'AgentWatch"
AT = "2026-09-19T10:30:00Z"


def _main(home: Path, tmp: str, *argv: str, watch: tuple[Any, str] | None = None) -> tuple[int, str, str, list[bool]]:
    """(code, sortie, erreurs, avis deja ecrit a chaque appel de `watch`) ; `watch` : (module, fonction) du calcul long."""
    out, err = io.StringIO(), io.StringIO()
    seen: list[bool] = []
    patches = [mock.patch.object(cli, "_client_version", return_value=(None, None)),
               mock.patch("pathlib.Path.home", return_value=Path(tmp) / "userhome")]
    if watch is not None:
        mod, name = watch
        real = getattr(mod, name)

        def spy(*a: Any, **k: Any) -> Any:
            seen.append(NOTICE in err.getvalue())
            return real(*a, **k)
        patches.append(mock.patch.object(mod, name, spy))
    with redirect_stdout(out), redirect_stderr(err):
        for p in patches:
            p.start()
        try:
            code = cli.main(["--home", str(home), *argv])
        finally:
            for p in reversed(patches):
                p.stop()
    return code, out.getvalue(), err.getvalue(), seen


def _rows_cache(home: Path) -> dict[str, Any]:
    try:
        return json.loads((home / "index" / "session-rows.json").read_text(encoding="utf-8"))["rows"]
    except FileNotFoundError:
        return {}


# * Commande, puis le calcul long qu'elle lance (l'avis doit le preceder).
COMMANDS: tuple[tuple[tuple[str, ...], tuple[Any, str]], ...] = (
    (("sessions", "--all"), (SESSION, "list_sessions")),
    (("report", "--session", ROOT, "--format", "json"), (cli, "_analyse")),
    (("report", "--latest", "--format", "json"), (SESSION, "list_sessions")),
    (("trends", "--days", "0", "--format", "json"), (TR, "build_trends")),
    (("mcp", "--format", "json"), (MCP, "mcp_rollup_parts")),
    (("proposals", "--format", "json"), (PR, "build_proposals")),
    (("compare", "--at", AT, "--format", "json"), (SESSION, "list_sessions")),
)


class CodexStaleNoticeTests(_CodexOld):
    def run_cli(self, *argv: str, watch: tuple[Any, str] | None = None) -> tuple[int, str, str, list[bool]]:
        return _main(self.home, self.tmp.name, *argv, watch=watch)

    def test_every_analysis_command_says_it_before_its_long_computation(self) -> None:
        self.old_store()
        for argv, watch in COMMANDS:
            with self.subTest(argv=argv):
                code, out, err, seen = self.run_cli(*argv, watch=watch)
                self.assertEqual(code, 0, out + err)
                lines = [ln for ln in err.splitlines() if NOTICE in ln]
                self.assertEqual(len(lines), 1, err)
                self.assertIn("(codex 1)", lines[0])
                self.assertIn("reimport", lines[0])
                self.assertTrue(seen and all(seen), f"avis ecrit apres le calcul : {seen}")
        self.assertEqual(self.run_cli("reimport")[0], 0)
        _forget_caches()
        for argv, _watch in COMMANDS:
            with self.subTest(argv=argv, apres="reimport"):
                self.assertNotIn(NOTICE, self.run_cli(*argv)[2])

    def test_json_outputs_carry_stale_sessions_only_when_some_remain(self) -> None:
        self.old_store()
        ref = Path(self.tmp.name) / "ref.json"
        jsons = {argv: argv for argv, _w in COMMANDS if argv[0] != "sessions"}
        refs = ("report", "--session", ROOT, "--format", "json-refs")
        save = ("compare", "--save-reference", str(ref), "--since", "2026-09-19T00:00:00Z",
                "--until", "2026-09-20T00:00:00Z")

        def outputs() -> dict[tuple[str, ...], dict[str, Any]]:
            got = {}
            for argv in jsons:
                code, out, err, _ = self.run_cli(*argv)
                self.assertEqual(code, 0, out + err)
                got[argv] = json.loads(out)
            code, out, err, _ = self.run_cli(*refs)
            self.assertEqual(code, 0, out + err)
            got[refs] = expand_report(json.loads(out))
            self.assertEqual(self.run_cli(*save)[0], 0)
            got[save] = json.loads(ref.read_text(encoding="utf-8"))
            return got

        for argv, obj in outputs().items():
            with self.subTest(argv=argv):
                self.assertEqual(obj.get("stale_sessions"), {"codex": 1})
        # * --client : seulement les sessions de ce client
        code, out, _err, _ = self.run_cli("trends", "--days", "0", "--format", "json", "--client", "claude-code")
        self.assertEqual(code, 0)
        self.assertNotIn("stale_sessions", json.loads(out))
        self.assertEqual(self.run_cli("reimport")[0], 0)
        _forget_caches()
        for argv, obj in outputs().items():
            with self.subTest(argv=argv, apres="reimport"):
                self.assertNotIn("stale_sessions", obj, "store a jour : sortie inchangee")

    def test_sessions_marks_rows_of_sessions_to_reread_and_reimport_renews_them(self) -> None:
        self.old_store()
        name = f"codex/{session_key(ROOT)}"
        code, out, err, _ = self.run_cli("sessions", "--json")
        self.assertEqual(code, 0, err)
        rows = {r["session_key"]: r for r in json.loads(out)}
        self.assertIs(rows[session_key(ROOT)].get("stale"), True)
        # * Ligne gardee comme les autres (sinon chaque `sessions` la recalcule d'ici le reimport), sans la marque.
        before = _rows_cache(self.home)[name]
        self.assertNotIn("stale", before["row"])
        self.assertIn(session_key(ROOT), self.run_cli("sessions")[1], "ligne montree en texte")
        self.assertEqual(self.run_cli("reimport")[0], 0)
        _forget_caches()
        code, out, err, _ = self.run_cli("sessions", "--json")
        self.assertEqual(code, 0, err)
        row = {r["session_key"]: r for r in json.loads(out)}[session_key(ROOT)]
        self.assertNotIn("stale", row)
        after = _rows_cache(self.home)[name]
        self.assertEqual(after["row"], row, "ligne relue gardee")
        self.assertNotEqual(after["sig"], before["sig"], "segments relus : ligne recalculee, pas resservie")


class PhantomPageNoticeTests(_CodexHome):
    def test_phantom_session_of_a_page_is_marked_with_its_thread(self) -> None:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        page.exec_("call_p0", [page.cmd("exec-p0", "dir", "liste")])
        page.end_turn("turn-2")
        paths = [self.write(base), self.write(page, PAGE, hour=11)]
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            R.import_rollouts(self.store, self.cfg, paths)
        self.strip_readers()
        # * une session a relire (le fil), deux sessions dans le store : le fil et la session fantome de sa page
        code, out, err, _ = _main(self.home, self.tmp.name, "sessions", "--json")
        self.assertEqual(code, 0, err)
        self.assertIn("(codex 1)", err)
        rows = json.loads(out)
        self.assertEqual({r["session_key"]: r.get("stale") for r in rows},
                         {session_key(ROOT): True, session_key(PAGE): True})
        self.assertTrue(all("stale" not in v["row"] for v in _rows_cache(self.home).values()), "marque hors cache")


class ClaudeStaleNoticeTests(_ClaudeHome):
    def test_claude_sessions_are_counted_and_marked(self) -> None:
        self.resume()
        self.run_import()
        self.strip_readers()
        code, out, err, seen = _main(self.home, self.tmp.name, "trends", "--days", "0", "--format", "json",
                                     watch=(TR, "build_trends"))
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [True])
        self.assertIn("(claude-code 2)", err)
        self.assertEqual(json.loads(out)["stale_sessions"], {"claude-code": 2})
        code, out, err, _ = _main(self.home, self.tmp.name, "sessions", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual({r["session_key"]: r.get("stale") for r in json.loads(out)},
                         {session_key(SID): True, session_key(SID2): True})
        self.assertTrue(all("stale" not in v["row"] for v in _rows_cache(self.home).values()), "marque hors cache")


if __name__ == "__main__":
    unittest.main()
