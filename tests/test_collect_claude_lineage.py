"""Reprise ou bifurcation d'une session Claude Code (contrat C7) : le sens de la copie se lit dans le contenu, jamais
dans les dates des fichiers, et chaque requete commune est comptee une fois.

# * Formes relevees le 2026-12-11 sur les transcripts reels (sources copiees : toutes les dates de modification sont
#   celles de la copie) : reprise simple (2cd0fb76 -> 17cbec2b), chaine de reprises (3dfc1aa0 -> 75db8032 -> 36e019a5),
#   origine dont une branche abandonnee n'est pas recopiee (89af983b, 28e requete) et bifurcation dont les deux suites
#   continuent (748cfe7b -> 41c442be). Transcripts SYNTHETIQUES de memes formes.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentwatch.collector import claude_reader as CR
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import schema as S
from tests.test_collect_claude_transcripts import SID, Tx, _Base, _usage

SID2 = "5e55a000-0000-4000-8000-000000000002"
SID3 = "5e55a000-0000-4000-8000-000000000003"
BASE = datetime(2026, 11, 2, 9, 0, 0, tzinfo=timezone.utc)


def _lines(tx: Tx, sid: str, keep: list[int] | None = None) -> list[str]:
    """Lignes de `tx` recopiees dans la session `sid` (memes uuid, requestId et heures ; seul sessionId change)."""
    return [ln.replace(SID, sid) for i, ln in enumerate(tx.lines) if keep is None or i in keep]


def _own(start: datetime, first: int, prompt: str, rid: str, out: int) -> Tx:
    tx = Tx(start=start)
    tx.n = first                                     # * lignes propres : uuid nouveaux
    tx.prompt(prompt, "p-" + rid)
    tx.text(rid, "fait", _usage(1, 10, 100, out), stop="end_turn")
    return tx


class _LineageBase(_Base):
    def put_lines(self, sid: str, lines: list[str], mtime: int | None = None) -> None:
        path = self.put(f"{sid}.jsonl", ("\n".join(lines) + "\n").encode("utf-8"))
        if mtime is not None:
            os.utime(path, ns=(mtime, mtime))

    def fresh_import(self, name: str) -> tuple[Path, dict[str, Any]]:
        """Nouveau store sur le meme dossier de projets : un import complet de zero."""
        home = Path(self.tmp.name) / name
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"transcripts": {"claude_projects_dir": str(self.projects)}}),
                                          encoding="utf-8")
        cfg = load_config(home)
        out = T.import_changed(str(home), cfg)
        self.assertEqual(out["errors"], [])
        return home, cfg

    @staticmethod
    def counted(home: Path, cfg: dict[str, Any], sid: str) -> tuple[list[str], dict[str, Any]]:
        """(requetes comptees dans la session `sid`, total de session C3)."""
        evs = EventStore(home, cfg).read_session_events("claude-code", sid)[0]
        rids = sorted(e["usage"]["response_id"] for e in evs if e["phase"] == S.PHASE_USAGE
                      and e["usage"]["scope"] == "response" and not e["evidence"].get("inherited_from_parent"))
        total = next(e for e in evs if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "session")
        return rids, total


class CopyDirection(_LineageBase):
    """Le resultat ne depend ni des dates des fichiers ni de l'ordre de lecture."""

    def _both_orders(self, write: Any) -> list[dict[str, Any]]:
        results = []
        for i, order in enumerate(("origine d'abord", "copie d'abord")):
            write(order == "origine d'abord")
            home, cfg = self.fresh_import(f"home{i}")
            results.append({sid: self.counted(home, cfg, sid)[0] for sid in (SID, SID2, SID3)
                            if (self.slug / f"{sid}.jsonl").exists()})
        self.assertEqual(results[0], results[1], "les dates des fichiers ne changent rien")
        return results

    def test_resumed_session_is_the_copy_whatever_the_file_dates(self) -> None:
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        own = _own(BASE + timedelta(hours=1), 1000, "C", "r3", 5)
        now = time.time_ns()

        def write(origin_first: bool) -> None:
            self.put_lines(SID, _lines(parent, SID), now - (2 if origin_first else 1) * 10**9)
            self.put_lines(SID2, _lines(parent, SID2) + _lines(own, SID2), now - (1 if origin_first else 2) * 10**9)
        res = self._both_orders(write)
        self.assertEqual(res[0], {SID: ["r1", "r2"], SID2: ["r3"]})

    def test_original_with_a_dropped_branch_is_not_read_as_a_copy(self) -> None:
        # * 89af983b : sa requete r2 (branche abandonnee, message reedite) n'est dans aucune reprise. Lu comme une copie,
        #   r2 arretait la copie et r3, r4 etaient comptes deux fois.
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "branche abandonnee", _usage(1, 10, 100, 7), stop="end_turn")
        parent.prompt("B bis", "p3")
        parent.text("r3", "trois", _usage(1, 10, 100, 30), stop="end_turn")
        parent.prompt("D", "p4")
        parent.text("r4", "quatre", _usage(1, 10, 100, 40), stop="end_turn")
        own = _own(BASE + timedelta(hours=2), 1000, "E", "r5", 5)
        now = time.time_ns()

        def write(origin_first: bool) -> None:
            self.put_lines(SID, _lines(parent, SID), now - (2 if origin_first else 1) * 10**9)
            self.put_lines(SID2, _lines(parent, SID2, keep=[0, 1, 4, 5, 6, 7]) + _lines(own, SID2),
                           now - (1 if origin_first else 2) * 10**9)
        res = self._both_orders(write)
        self.assertEqual(res[0], {SID: ["r1", "r2", "r3", "r4"], SID2: ["r5"]}, "aucune requete comptee deux fois")

    def test_fork_whose_two_branches_continue_counts_the_common_history_once(self) -> None:
        # * 748cfe7b -> 41c442be : la bifurcation recopie l'historique commun ; l'origine a sa premiere requete propre
        #   avant celle de la copie.
        common = Tx(start=BASE)
        common.prompt("A", "p1")
        common.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        common.prompt("B", "p2")
        common.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        mine = _own(BASE + timedelta(hours=1), 1000, "suite", "a1", 3)
        theirs = _own(BASE + timedelta(hours=1, minutes=1), 2000, "autre suite", "b1", 4)
        now = time.time_ns()

        def write(origin_first: bool) -> None:
            self.put_lines(SID, _lines(common, SID) + _lines(mine, SID), now - (2 if origin_first else 1) * 10**9)
            self.put_lines(SID2, _lines(common, SID2) + _lines(theirs, SID2), now - (1 if origin_first else 2) * 10**9)
        res = self._both_orders(write)
        self.assertEqual(res[0], {SID: ["a1", "r1", "r2"], SID2: ["b1"]})

    def test_chain_of_resumes(self) -> None:
        # * 3dfc1aa0 -> 75db8032 -> 36e019a5 : chaque reprise recopie la precedente.
        s1 = _own(BASE, 0, "A", "r1", 10)
        s2 = _own(BASE + timedelta(hours=1), 1000, "B", "r2", 20)
        s3 = _own(BASE + timedelta(hours=2), 2000, "C", "r3", 30)
        now = time.time_ns()

        def write(origin_first: bool) -> None:
            ages = (3, 2, 1) if origin_first else (1, 2, 3)
            self.put_lines(SID, _lines(s1, SID), now - ages[0] * 10**9)
            self.put_lines(SID2, _lines(s1, SID2) + _lines(s2, SID2), now - ages[1] * 10**9)
            self.put_lines(SID3, _lines(s1, SID3) + _lines(s2, SID3) + _lines(s3, SID3), now - ages[2] * 10**9)
        res = self._both_orders(write)
        self.assertEqual(res[0], {SID: ["r1"], SID2: ["r2"], SID3: ["r3"]})
        home, cfg = self.fresh_import("home-final")
        self.assertEqual(self.counted(home, cfg, SID3)[1]["session_meta"]["copied_history"]["from"], sorted([SID, SID2]))

    def test_identical_requests_fall_back_to_the_file_dates(self) -> None:
        # * Aucune requete propre de part et d'autre : le contenu ne tranche pas, la plus ancienne date departage ; la
        #   requete est comptee une fois.
        parent = _own(BASE, 0, "A", "r1", 10)
        now = time.time_ns()
        self.put_lines(SID, _lines(parent, SID), now - 2 * 10**9)
        self.put_lines(SID2, _lines(parent, SID2), now - 10**9)
        home, cfg = self.fresh_import("home-dates")
        self.assertEqual((self.counted(home, cfg, SID)[0], self.counted(home, cfg, SID2)[0]), (["r1"], []))


class ResumeReadBeforeItsFirstAnswer(_LineageBase):
    """Reprise lue avant sa premiere reponse, son origine pas encore lue (premier passage, rattrapage, origine hors de
    la fenetre --days) : ses requetes sont toutes recopiees, les lignes donnent le sens de la copie.

    # * Constate le 2026-12-12 sur 75db8032 -> 36e019a5 : la derniere requete de l'origine n'est pas dans la reprise. Lue
    #   avant sa premiere reponse, la reprise passait pour l'origine (91 appels, 13 188 570 tokens) et l'origine pour sa
    #   copie (0 appel) ; une fois une requete lue, la part n'est plus revue : l'erreur restait apres la reponse.
    # * Revue du 2026-12-12 : les lignes sans requete du plus petit ne decident pas. Ecrites dans l'origine apres le
    #   debut de la reprise (commande locale, invite interrompue, ligne systeme), elles faisaient de la reprise l'origine
    #   de tout l'historique."""

    def _scenario(self, parent: Tx, keep: list[int], own_lines: int, expected: dict[str, list[str]],
                  own: Tx | None = None, tag: str = "") -> None:
        """Origine `parent` et reprise (lignes `keep` de l'origine, puis les `own_lines` premieres lignes propres `own`,
        par defaut invite C et reponse r4) lues de zero sous les deux ordres de dates ; puis, si la reprise n'avait pas
        sa reponse, la suite ajoutee et relue en incremental."""
        own = own or _own(BASE + timedelta(hours=1), 1000, "C", "r4", 5)
        now = time.time_ns()
        results = []
        for i, origin_first in enumerate((True, False)):
            self.put_lines(SID, _lines(parent, SID), now - (2 if origin_first else 1) * 10**9)
            self.put_lines(SID2, _lines(parent, SID2, keep) + _lines(own, SID2)[:own_lines],
                           now - (1 if origin_first else 2) * 10**9)
            home, cfg = self.fresh_import(f"home{tag}{i}")
            got = {sid: self.counted(home, cfg, sid)[0] for sid in (SID, SID2)}
            self.assertEqual(got, expected, "origine d'abord" if origin_first else "copie d'abord")
            if own_lines < len(own.lines):
                self.put_lines(SID2, _lines(parent, SID2, keep) + _lines(own, SID2))
                self.assertEqual(T.import_changed(str(home), cfg)["errors"], [])
                got = {sid: self.counted(home, cfg, sid)[0] for sid in (SID, SID2)}
            results.append(got)
        self.assertEqual(results[0], {**expected, SID2: ["r4"]}, "la reponse lue ensuite ne change pas la part de l'origine")
        self.assertEqual(results[1], results[0])
        final, cfg = self.fresh_import(f"home{tag}-final")
        self.assertEqual({sid: self.counted(final, cfg, sid)[0] for sid in (SID, SID2)}, results[0],
                         "meme part qu'un import de zero des fichiers finaux")

    @staticmethod
    def _history() -> Tx:
        tx = Tx(start=BASE)
        tx.prompt("A", "p1")
        tx.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        tx.prompt("B", "p2")
        tx.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        return tx

    @staticmethod
    def _placeholder(start: datetime) -> Tx:
        """Lignes propres d'une bifurcation lancee pendant un tour : reponse `<synthetic>` a l'invite recopiee encore
        sans reponse (748cfe7b -> 41c442be), puis invite C et reponse r4 une heure apres."""
        tx = Tx(start=start)
        tx.n = 1000
        tx._row("assistant", message={"id": "s-1", "role": "assistant", "model": "<synthetic>",
                                      "content": [{"type": "text", "text": "No response requested."}]})
        tx.t = BASE + timedelta(hours=1)
        tx.prompt("C", "p-r4")
        tx.text("r4", "fait", _usage(1, 10, 100, 5), stop="end_turn")
        return tx

    def test_origin_with_a_request_after_the_last_copied_one(self) -> None:
        # * 748cfe7b -> 41c442be : la bifurcation recopie l'invite p3 encore sans reponse et y repond `<synthetic>` ;
        #   l'origine y repond (r3, pas dans la copie). Sa premiere ligne propre de conversation est une reponse du
        #   modele : c'est l'origine, la copie ait-elle ou non deja une ligne propre.
        parent = self._history()
        parent.prompt("B bis", "p3")
        parent.text("r3", "pas dans la reprise", _usage(1, 10, 100, 30), stop="end_turn")
        own = self._placeholder(BASE + timedelta(seconds=40))
        for own_lines in (0, 1):
            with self.subTest(own_lines=own_lines):
                self._scenario(parent, [0, 1, 2, 3, 4], own_lines, {SID: ["r1", "r2", "r3"], SID2: []}, own, f"-{own_lines}-")

    def test_same_requests_whatever_the_file_dates(self) -> None:
        # * Origine sans requete apres la derniere recopiee : memes requetes des deux cotes. Sa ligne de fin de tour non
        #   recopiee precede l'invite de la reprise ; la date des fichiers (recopies : a l'envers) ne decide plus.
        parent = self._history()
        parent._row("system", subtype="stop_hook_summary")
        self._scenario(parent, [0, 1, 2, 3], 1, {SID: ["r1", "r2"], SID2: []})

    def test_resume_without_own_line_that_skipped_a_branch(self) -> None:
        # * 75db8032 : la requete r3 de l'origine est une branche abandonnee, suivie d'une ligne recopiee (message local)
        #   plus recente. Une ligne propre de l'origine anterieure a la derniere ligne commune fait de l'autre la copie,
        #   avec ou sans ligne propre a la reprise (36e019a5 coupe a 376 et 385 lignes).
        parent = self._history()
        parent.prompt("B bis", "p3")
        parent.text("r3", "branche abandonnee", _usage(1, 10, 100, 30), stop="end_turn")
        parent.block("local", {"type": "text", "text": "message local"}, {}, model="<synthetic>")
        for own_lines in (0, 1):
            with self.subTest(own_lines=own_lines):
                self._scenario(parent, [0, 1, 2, 3, 4, 6], own_lines, {SID: ["r1", "r2", "r3"], SID2: []}, tag=f"-{own_lines}-")

    def test_origin_with_an_unanswered_prompt_left_out_of_the_copy(self) -> None:
        # * Invite reeditee avant toute reponse (pX, absente de la copie) au milieu de l'historique, puis r3 non recopiee
        #   en fin de fichier : la premiere ligne propre de l'origine, une invite, est anterieure a la derniere ligne
        #   commune.
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B premiere version", "pX")
        parent.prompt("B", "p2")
        parent.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        parent.prompt("B bis", "p3")
        parent.text("r3", "pas dans la reprise", _usage(1, 10, 100, 30), stop="end_turn")
        self._scenario(parent, [0, 1, 3, 4], 1, {SID: ["r1", "r2", "r3"], SID2: []})

    def _late_lines(self, kind: str) -> Tx:
        """Lignes sans requete ecrites dans l'origine deux heures apres le debut de sa reprise."""
        tx = Tx(start=BASE + timedelta(hours=2))
        tx.n = 2000
        if kind == "commande locale":
            tx._row("system", subtype="local_command", content="<command-name>/cost</command-name>")
        elif kind == "invite interrompue":
            tx.prompt("D", "p-late")
            tx._row("user", message={"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]})
        else:
            tx.prompt("D", "p-late")
            tx._row("assistant", isApiErrorMessage=True,
                    message={"id": "e-1", "role": "assistant", "model": "<synthetic>",
                             "content": [{"type": "text", "text": "API Error: 500"}]})
        return tx

    def test_origin_line_without_request_after_the_copy(self) -> None:
        # * Revue du 2026-12-12 : l'origine a p1..r2 puis, deux heures apres, une ligne sans requete ; la reprise recopie
        #   p1..r2 et ajoute son invite et r3 une heure apres. La premiere ligne propre la plus ancienne (l'invite de la
        #   reprise) faisait de la reprise l'origine : origine [], reprise r1, r2, r3, quel que soit l'ordre des dates.
        parent = self._history()
        own = _own(BASE + timedelta(hours=1), 1000, "C", "r3", 5)
        expected = {SID: ["r1", "r2"], SID2: ["r3"]}
        now = time.time_ns()
        for kind in ("commande locale", "invite interrompue", "erreur d'API"):
            late = self._late_lines(kind)
            for i, origin_first in enumerate((True, False)):
                with self.subTest(kind, origin_first=origin_first):
                    self.put_lines(SID, _lines(parent, SID) + _lines(late, SID), now - (2 if origin_first else 1) * 10**9)
                    self.put_lines(SID2, _lines(parent, SID2) + _lines(own, SID2), now - (1 if origin_first else 2) * 10**9)
                    home, cfg = self.fresh_import(f"late-{kind}-{i}")
                    self.assertEqual({sid: self.counted(home, cfg, sid)[0] for sid in (SID, SID2)}, expected)
                    self.assertEqual(T._copy_direction(T._profile(str(self.slug / f"{SID}.jsonl")),
                                                       T._profile(str(self.slug / f"{SID2}.jsonl"))), True)
            with self.subTest(kind, lecture="incrementale"):
                # * Lue avant la ligne tardive, puis apres : meme part qu'un import de zero des fichiers finaux.
                self.put_lines(SID, _lines(parent, SID), now - 2 * 10**9)
                self.put_lines(SID2, _lines(parent, SID2) + _lines(own, SID2), now - 3 * 10**9)
                home, cfg = self.fresh_import(f"late-{kind}-inc")
                self.put_lines(SID, _lines(parent, SID) + _lines(late, SID))
                self.assertEqual(T.import_changed(str(home), cfg)["errors"], [])
                self.assertEqual({sid: self.counted(home, cfg, sid)[0] for sid in (SID, SID2)}, expected)

    def test_line_rule_reads_both_ways(self) -> None:
        # * Meme verdict quel que soit le transcript lu d'abord (`_copy_direction(b, a)` est l'inverse) : bifurcation
        #   dont la reponse `<synthetic>` precede ou suit celle de l'origine, reprise dont l'origine a une ligne tardive.
        parent = self._history()
        parent.prompt("B bis", "p3")
        parent.text("r3", "pas dans la reprise", _usage(1, 10, 100, 30), stop="end_turn")
        late = self._late_lines("commande locale")
        cases = {"reponse synthetique avant celle de l'origine": (parent.lines, [0, 1, 2, 3, 4],
                                                                  self._placeholder(BASE + timedelta(seconds=2.1)).lines[:1]),
                 "reponse synthetique apres": (parent.lines, [0, 1, 2, 3, 4],
                                               self._placeholder(BASE + timedelta(seconds=40)).lines[:1]),
                 "ligne tardive de l'origine": (parent.lines[:4] + late.lines, [0, 1, 2, 3],
                                                _own(BASE + timedelta(hours=1), 1000, "C", "r4", 5).lines)}
        for name, (origin, keep, mine) in cases.items():
            with self.subTest(name):
                o = self.put(f"{SID}.jsonl", ("\n".join(origin) + "\n").encode("utf-8"))
                copy = [ln for i, ln in enumerate(origin) if i in keep] + mine
                k = self.put(f"{SID2}.jsonl", ("\n".join(ln.replace(SID, SID2) for ln in copy) + "\n").encode("utf-8"))
                po, pk = T._profile(o), T._profile(k)
                self.assertIs(T._copy_direction(po, pk), True, "la reprise recopie l'origine")
                self.assertIs(T._copy_direction(pk, po), False)


class LiveResume(_LineageBase):
    """Reprise lue en direct : l'origine deja lue a fixe sa part, la copie la suit quel que soit son contenu."""

    def test_fresh_copy_without_own_request_follows_the_session_already_read(self) -> None:
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "branche abandonnee", _usage(1, 10, 100, 7), stop="end_turn")
        parent.prompt("B bis", "p3")
        parent.text("r3", "trois", _usage(1, 10, 100, 30), stop="end_turn")
        now = time.time_ns()
        self.put_lines(SID, _lines(parent, SID), now - 10**9)
        self.run_import()
        # * La reprise vient de naitre : l'historique recopie (sans la branche r2) et rien de propre. Son contenu seul la
        #   ferait passer pour l'origine (r2 au milieu de l'historique de l'autre), et sa date est la plus ancienne.
        copy = _lines(parent, SID2, keep=[0, 1, 4, 5])
        self.put_lines(SID2, copy, now - 5 * 10**9)
        self.run_import()
        key = f"{T.project_slug(self._cwd())}/{SID2}.jsonl"
        state = T._load_state(str(self.home), key)
        self.assertEqual(state["copy"]["from"], [SID])
        self.assertFalse(state["copy"]["done"], "fin de la copie pas encore lue")
        # * Lignes propres ecrites apres la decision : la copie est finie, sans relire les origines aux passages suivants.
        live = datetime.fromtimestamp(time.time() + 5, tz=timezone.utc)
        own = _own(live, 1000, "C", "r4", 5)
        own.prompt("D", "p5")
        own.text("r5", "cinq", _usage(1, 10, 100, 6))
        self.put_lines(SID2, copy + _lines(own, SID2))
        self.run_import()
        state = T._load_state(str(self.home), key)
        self.assertTrue(state["copy"]["done"])
        self.assertEqual(state["copy"]["requests"], 2)
        rids, _total = self.counted(self.home, self.cfg, SID2)
        self.assertEqual(rids, ["r4"], "r5 reste ouverte (fichier actif) ; aucune requete recopiee comptee")
        self.assertEqual(self.counted(self.home, self.cfg, SID)[0], ["r1", "r2", "r3"])

    @staticmethod
    def _cwd() -> str:
        from tests.test_collect_claude_transcripts import CWD
        return CWD


class CopyKeepsMatching(_LineageBase):
    """Chaque ligne est cherchee parmi celles des origines, meme apres une requete propre."""

    def test_copied_lines_after_an_own_request_stay_inherited(self) -> None:
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        own = _own(BASE + timedelta(minutes=1), 1000, "propre", "rX", 3)
        tail = _own(BASE + timedelta(hours=1), 2000, "C", "r3", 5)
        lines = _lines(parent, SID2, keep=[0, 1]) + _lines(own, SID2) + _lines(parent, SID2, keep=[2, 3]) + _lines(tail, SID2)
        path = self.put(f"{SID2}.jsonl", ("\n".join(lines) + "\n").encode("utf-8"))
        info = {"session_id": SID2, "agent_id": None, "path": path, "rel": f"x/{SID2}.jsonl", "spawned": {},
                "copied_uuids": {json.loads(ln)["uuid"] for ln in parent.lines}, "copy_from": [SID], "copy_paths": ["p"]}
        reader = CR.TranscriptReader(info, b"k" * 32, self.cfg, None, None, now_ns=time.time_ns())
        reader.read_new_lines()
        reader.finish_pass(time.time_ns())
        summ = reader.summary()
        self.assertEqual(summ["requests"], 2, "rX et r3 ; r2, recopiee apres rX, n'est pas recomptee")
        self.assertEqual(summ["copied"], {"from": [SID], "requests": 2, "lines": 4})
        counted = sorted(e["usage"]["response_id"] for e in reader.events
                         if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "response")
        self.assertEqual(counted, ["r3", "rX"])


class SessionImportUsesTheIndex(_LineageBase):
    def test_siblings_of_a_session_import_have_the_index_keys(self) -> None:
        self.put_lines(SID, _lines(_own(BASE, 0, "A", "r1", 1), SID))
        self.put_lines(SID2, _lines(_own(BASE, 0, "A", "r1", 1), SID2))
        found = T.discover_transcripts(self.cfg)
        main = found[f"{self.slug.name}/{SID2}.jsonl"]
        self.assertEqual(sorted(r["key"] for r in T._main_siblings(main)), sorted(found))
