"""Lignes de `agentwatch sessions` (`index/session-rows.json`) : signature des fichiers de la session et cle restreinte
aux reglages qu'une ligne lit.

# * Relecture du 2026-12-12 : un `reimport` qui corrige un statut (meme evenement, meme nombre, memes heures) laissait
#   la ligne valable, et `sessions` (comme le filtre `--project`) gardait l'ancien compte d'erreurs pour de bon ; la cle
#   des lignes suivait toute la configuration (`report --rank`, `--home` relatif ou absolu, imports automatiques) et
#   chaque changement reconstruisait toutes les lignes (144 s sur le store complet).
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from typing import Any, Callable
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import EventStore, session_key
from agentwatch.core import session as CS
from agentwatch.reports import derived_cache as DC
from tests.test_collect_claude_transcripts import SID, Tx, _Base as _ClaudeBase, _usage
from tests.test_derived_cache import _Store
from tests.test_reimport import ROOT, RolloutBuilder, _CodexHome


class _Recorder(dict):
    """Configuration qui note le chemin de chaque cle lue (sections comprises) ; un parcours de section est note
    `*` (toute la section lue)."""

    def __init__(self, data: dict[str, Any], path: tuple[str, ...], seen: set[tuple[str, ...]]) -> None:
        super().__init__(data)
        self._path, self._seen = path, seen

    def _wrap(self, key: Any, value: Any) -> Any:
        return _Recorder(value, self._path + (key,), self._seen) if type(value) is dict else value

    def get(self, key: Any, default: Any = None) -> Any:
        self._seen.add(self._path + (key,))
        return self._wrap(key, dict.get(self, key, default))

    def __getitem__(self, key: Any) -> Any:
        self._seen.add(self._path + (key,))
        return self._wrap(key, dict.__getitem__(self, key))

    def __contains__(self, key: Any) -> bool:
        self._seen.add(self._path + (key,))
        return dict.__contains__(self, key)

    def _all(self) -> None:
        self._seen.add(self._path + ("*",))

    def __iter__(self) -> Any:
        self._all()
        return dict.__iter__(self)

    def keys(self) -> Any:
        self._all()
        return dict.keys(self)

    def items(self) -> Any:
        self._all()
        return dict.items(self)

    def values(self) -> Any:
        self._all()
        return dict.values(self)

    def copy(self) -> Any:
        self._all()
        return dict.copy(self)


# * Ce qu'une ligne peut lire en plus de `ROW_SETTINGS` : dossier des rollouts Codex (dans `_outside`), dossier de
#   donnees (`_data_home`), seuil de compaction (fusion de fichiers : signature de la session).
_ALSO_IN_THE_KEY = (("health", "codex_sessions_dir"), ("_config_path",), ("auto_compact_threshold",))


def _row_reads(home: Any, cfg: dict[str, Any], client: str, skey: str) -> set[tuple[str, ...]]:
    """Chemins de configuration lus par le chargement d'une session et par sa ligne."""
    seen: set[tuple[str, ...]] = set()
    rec = _Recorder(copy.deepcopy(cfg), (), seen)
    CS._row(client, skey, CS.load_session(EventStore(home, rec), client, skey, rec))
    return seen


class _RowReadsCheck:
    assertEqual: Callable[..., Any]
    assertIn: Callable[..., Any]

    def check_reads(self, seen: set[tuple[str, ...]], must: tuple[str, ...]) -> None:
        allowed = tuple(DC.ROW_SETTINGS) + _ALSO_IN_THE_KEY
        extra = {p for p in seen if not any(full[:len(p)] == p for full in allowed)}
        self.assertEqual(extra, set(), "reglages lus par une ligne hors de rows_key (ROW_SETTINGS)")
        self.assertIn(must, seen)          # * la relecture de la source a bien eu lieu


# ---------------------------------------------------------------------------------------------- signature des fichiers
class RowsFollowFilesTests(_Store):
    def rows_doc(self) -> dict[str, Any]:
        return json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))

    def test_rows_follow_the_session_files(self) -> None:
        # * Meme resume (nombre d'evenements, heures), autres fichiers : ce que laisse un `reimport` qui corrige un
        #   statut.
        self.store().compact_session("claude-code", "p1s1")
        ref = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        summary = SI.store_summaries(str(self.home))[("claude-code", "p1s1")]
        doc = self.rows_doc()
        stale = doc["rows"]["claude-code/p1s1"]["row"]
        stale.update(errors=99, project_dir=r"C:\ailleurs")
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        seg = next((self.home / "segments" / "claude-code" / "p1s1").glob("segment-*.jsonl"))
        os.replace(seg, seg.with_name(f"segment-{1:020d}-{os.getpid()}.jsonl"))
        same = SI.store_summaries(str(self.home))[("claude-code", "p1s1")]
        self.assertEqual([same[k] for k in ("count", "first_ns", "last_ns", "import_last_ns")],
                         [summary[k] for k in ("count", "first_ns", "last_ns", "import_last_ns")])
        rows = DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)
        self.assertNotIn(("claude-code", "p1s1"), rows)          # * avant : ligne perimee servie au filtre --project
        self.assertEqual(len(rows), 4)
        with self.loads() as seen:
            got = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        self.assertEqual(got, ref)                                # * avant : 99 erreurs, projet C:\ailleurs
        self.assertEqual(set(seen), {("claude-code", "p1s1")})    # * les autres restent servies par le cache
        with self.loads() as seen:
            CS.list_sessions(self.store(), self.cfg)
        self.assertEqual(len(seen), 0)
        self.assertEqual(len(DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)), 5)

    def test_cached_rows_and_list_sessions_share_one_signature(self) -> None:
        CS.list_sessions(self.store(), self.cfg)
        summaries = SI.store_summaries(str(self.home))
        for name, hit in self.rows_doc()["rows"].items():
            client, _, skey = name.partition("/")
            self.assertEqual(hit["sig"], DC.current_row_sig(str(self.home), client, skey, summaries[(client, skey)]))


class ReimportRowsTests(_CodexHome):
    def test_sessions_shows_the_status_fixed_by_reimport(self) -> None:
        # * Lecture de la version 1.0.0 : erreur de fonction lue comme un succes, meme identifiant d'evenement que la
        #   lecture corrigee. `reimport` corrige le statut sans changer ni le nombre d'evenements ni les heures.
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.fn("call_fn", None, "view_image", {"path": "x.png"}, '{"error": "not found"}')
        b.end_turn("turn-1")
        paths = [self.write(b)]
        with mock.patch.object(R, "_function_error", lambda text, tool: (None, None)):
            self.assertEqual(R.import_rollouts(self.store, self.cfg, paths)["errors"], [])
        self.strip_readers()
        skey = session_key(ROOT)

        def rows() -> dict[str, tuple[int, int]]:
            code, out, _err = self.main("sessions", "--json")
            self.assertEqual(code, 0)
            return {r["session_key"]: (r["calls"], r["errors"]) for r in json.loads(out)}
        self.assertEqual(rows(), {skey: (1, 0)})
        before = SI.store_summaries(str(self.home))[("codex", skey)]
        code, _out, _err = self.main("reimport")
        self.assertEqual(code, 0)
        after = SI.store_summaries(str(self.home))[("codex", skey)]
        self.assertEqual([after[k] for k in ("count", "first_ns", "last_ns")],
                         [before[k] for k in ("count", "first_ns", "last_ns")])
        self.assertEqual(rows(), {skey: (1, 1)})                  # * avant : (1, 0) jusqu'a un changement de code
        cached = DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)
        self.assertEqual(cached[("codex", skey)]["errors"], 1)
        (self.home / "index" / "session-rows.json").unlink()
        self.assertEqual(rows(), {skey: (1, 1)})


# ---------------------------------------------------------------------------------------------- cle des lignes
class RowsKeyTests(_Store):
    def run_cli(self, *argv: str, home: str | None = None) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--home", home or str(self.home), *argv]), 0)
        return out.getvalue()

    def test_rows_key_holds_only_what_a_row_reads(self) -> None:
        key = DC.rows_key(self.cfg)
        self.assertIsNotNone(key)
        same = copy.deepcopy(self.cfg)
        # * Reglages qu'aucune ligne ne lit (rapport, detecteurs, trends, proposals, imports automatiques, collecte) et
        #   cles d'execution (chemin de la configuration ecrit autrement, avertissements).
        same["report"]["ranking"] = "confidence"
        same["detectors"]["error_loops"]["min_failures"] = 9
        same["trends"]["days"] = 1
        same["proposals"]["top"] = 1
        same["rollouts"]["auto_import"] = not same["rollouts"]["auto_import"]
        same["transcripts"]["auto_import"] = not same["transcripts"]["auto_import"]
        same["transcripts"]["days"] = 1
        same["max_event_bytes"] = 1
        same["mcp_param_value_max_chars"] = 1
        same["auto_compact_threshold"] = 5
        same["_config_warnings"] = ["avertissement"]
        same["_config_path"] = os.path.join(str(self.home), ".", "config.json")
        self.assertEqual(DC.rows_key(same), key)
        for path, value in ((("case_insensitive_paths",), not self.cfg["case_insensitive_paths"]),
                            (("max_error_chars",), 100),
                            (("transcripts", "claude_projects_dir"), str(self.home / "projets")),
                            (("health", "codex_sessions_dir"), str(self.home / "rollouts"))):
            other = copy.deepcopy(self.cfg)
            section = other
            for name in path[:-1]:
                section = section.setdefault(name, {})
            section[path[-1]] = value
            self.assertNotEqual(DC.rows_key(other), key, path)
        other = copy.deepcopy(self.cfg)
        other["_config_path"] = str(self.home / "autre" / "config.json")   # * autre dossier : autre cle de masquage
        self.assertNotEqual(DC.rows_key(other), key)
        with mock.patch.object(DC, "source_digest", return_value="code modifie"):
            self.assertNotEqual(DC.rows_key(self.cfg), key)
        with mock.patch.object(RIO, "zstd_support", return_value=(False, "aucun lecteur")):
            self.assertNotEqual(DC.rows_key(self.cfg), key)

    def test_env_key_ignores_how_the_home_is_written(self) -> None:
        other = copy.deepcopy(self.cfg)
        other["_config_path"] = os.path.join(str(self.home), ".", "config.json")
        other["_config_warnings"] = ["avertissement"]
        self.assertEqual(DC.env_key(other), DC.env_key(self.cfg))
        other["report"]["ranking"] = "confidence"
        self.assertNotEqual(DC.env_key(other), DC.env_key(self.cfg))   # * resultats gardes : tout le reste compte

    def test_report_rank_home_spelling_and_other_settings_keep_the_rows(self) -> None:
        self.run_cli("sessions", "--all", "--json")
        rows = json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))["rows"]
        self.assertEqual(len(rows), 5)
        self.run_cli("report", "--latest", "--rank", "confidence", "--format", "json")
        with self.loads() as seen:
            self.run_cli("sessions", "--all", "--json")
        self.assertEqual(len(seen), 0)                            # * avant : 5 sessions rechargees
        cwd = os.getcwd()
        os.chdir(self.home.parent)
        try:
            with self.loads() as seen:
                self.run_cli("sessions", "--all", "--json", home=self.home.name)
        finally:
            os.chdir(cwd)
        self.assertEqual(len(seen), 0)                            # * avant : `--home` relatif = tout recalcule
        (self.home / "config.json").write_text(json.dumps({"trends": {"days": 3}, "report": {"ranking": "confidence"},
                                                           "detectors": {"error_loops": {"min_failures": 9}}}),
                                               encoding="utf-8")
        with self.loads() as seen:
            self.run_cli("sessions", "--all", "--json")
        self.assertEqual(len(seen), 0)
        (self.home / "config.json").write_text(json.dumps({"max_error_chars": 100}), encoding="utf-8")
        with self.loads() as seen:
            self.run_cli("sessions", "--all", "--json")
        self.assertEqual(len(seen), 5)                            # * reglage lu par une ligne : recalcul
        rows = json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))["rows"]
        self.assertEqual(len(rows), 5)

    def test_report_rank_orders_the_report_only(self) -> None:
        listed: list[Any] = []
        real = CS.list_sessions

        def spy(store: Any, cfg: dict[str, Any], **kw: Any) -> Any:
            listed.append(cfg["report"]["ranking"])
            return real(store, cfg, **kw)
        with mock.patch.object(CS, "list_sessions", spy):
            report = json.loads(self.run_cli("report", "--latest", "--rank", "confidence", "--format", "json"))
        self.assertEqual(report["ranking"], "confidence")
        self.assertEqual(listed, ["recoverable"])                 # * avant : `--rank` ecrit dans la configuration lue
        self.assertEqual(json.loads(self.run_cli("report", "--latest", "--format", "json"))["ranking"], "recoverable")


# ---------------------------------------------------------------------------------------------- reglages lus
class CodexRowReadsTests(_CodexHome, _RowReadsCheck):
    def test_a_row_reads_only_the_row_settings(self) -> None:
        # * Code 1 d'une recherche, sortie tronquee : le statut est relu dans le rollout (dossier des rollouts lu).
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Chercher.")
        filler = "\r\n".join(f"Source/f_{i}.cpp:{i}: resultat de recherche ordinaire" for i in range(90))
        b.exec_("r_err", [b.cmd("i_err", "rg motif Source/b.cpp",
                                "rg: Source/b.cpp: The system cannot find the file specified. (os error 2)\r\n" + filler,
                                code=1)])
        b.end_turn("turn-1")
        self.assertEqual(R.import_rollouts(self.store, self.cfg, [self.write(b)])["errors"], [])
        seen = _row_reads(self.home, self.cfg, "codex", session_key(ROOT))
        self.check_reads(seen, ("health", "codex_sessions_dir"))
        self.assertEqual([r["errors"] for r in CS.list_sessions(self.store, self.cfg)], [1])


class ClaudeRowReadsTests(_ClaudeBase, _RowReadsCheck):
    def test_a_row_reads_only_the_row_settings(self) -> None:
        # * Recherche Bash en code 1 au resume tronque : statut relu dans le transcript (dossier des transcripts).
        tx = Tx()
        tx.prompt("cherche")
        quiet = "Exit code 1\n" + "\n".join(f"src/module_{i}.py-{i}-    return value_{i}" for i in range(150))
        tx.tool("r0", "toolu_G1", "Bash", {"command": "grep -rn absent src | head -50"}, _usage(1, 10, 0, 5))
        tx.result("toolu_G1", quiet, error=True)
        tx.text("r9", "fini", _usage(1, 10, 0, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        seen = _row_reads(self.home, self.cfg, "claude-code", SID)
        self.check_reads(seen, ("transcripts", "claude_projects_dir"))
        self.assertEqual(self.view().calls[0].evidence.get("status_basis"), "reinterpreted_exit_code")
