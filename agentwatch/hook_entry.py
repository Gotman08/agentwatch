"""Point d'entree des hooks (Claude Code et Codex).

Usage (genere par `agentwatch configure`) :
    python -I <chemin>/agentwatch/hook_entry.py ingest --client claude-code --home <dossier>

# * Autonome : ajoute la racine du paquet a sys.path, donc aucune installation pip
#   n'est requise. Ne lit stdin qu'une fois, n'ecrit jamais sur stdout, sort en 0.
# * Lance en arriere-plan (`"async": true`, Claude Code), le hook n'a plus de delai impose par le client : un chien
#   de garde termine le processus apres WATCHDOG_SECONDS, quoi qu'il arrive (stdin jamais ferme, disque bloque).
"""

import os
import sys
import time

_STARTED_NS = time.time_ns()
WATCHDOG_SECONDS = 60
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def main() -> int:
    argv = sys.argv[1:]
    _arm_watchdog(argv, WATCHDOG_SECONDS)
    try:
        if argv and argv[0] == "ingest":
            argv = argv[1:]
        from agentwatch.collector.ingest import run_hook
        return run_hook(argv, started_ns=_STARTED_NS)
    except BaseException as exc:  # noqa: BLE001 - ! ne jamais faire echouer le client
        _crash_note(argv, exc)
        return 0


def _arm_watchdog(argv: list, seconds: float) -> None:
    """Fil leger (`_thread`, module integre : aucun cout d'import) qui note l'incident puis termine le processus."""
    import _thread

    def _expire() -> None:
        time.sleep(seconds)
        _crash_note(argv, TimeoutError(f"hook still running after {seconds} s (watchdog)"), "hook_watchdog")
        os._exit(0)

    try:
        _thread.start_new_thread(_expire, ())
    except Exception:  # noqa: BLE001 - ! sans chien de garde, le hook fonctionne quand meme
        pass


MAX_DIAGNOSTICS = 1000


def _crash_note(argv: list, exc: BaseException, kind: str = "hook_crash") -> None:
    """Incident `hook_crash` pour un echec hors de run_hook (import casse, depot en cours de mise a jour).

    # ! Sans cette trace, une erreur d'import dans le depot coupe la collecte sans aucun message :
    #   le hook sort en 0 (voulu) et rien n'est ecrit. Bibliotheque standard seulement, aucun module
    #   AgentWatch (ils sont peut-etre justement casses), jamais d'exception. Aucun contenu du payload n'est lu.
    # * Meme nommage et meme rotation que store.write_diagnostic : au-dela de 1000 incidents (`*.json` hors
    #   `_dropped.json`), les plus anciens sont supprimes et ajoutes au compteur `_dropped.json`. Le dernier incident,
    #   celui qui explique la panne, est toujours ecrit.
    """
    try:
        import json
        home = None
        for i, a in enumerate(argv[:-1]):
            if a == "--home":
                home = argv[i + 1]
        home = os.path.expanduser(home or os.environ.get("AGENTWATCH_HOME") or os.path.join("~", ".agentwatch"))
        diag = os.path.join(home, "diagnostics")
        os.makedirs(diag, exist_ok=True)
        names = [n for n in os.listdir(diag) if n.endswith(".json") and not n.startswith("_")]
        if len(names) >= MAX_DIAGNOSTICS:
            _rotate(diag, names, MAX_DIAGNOSTICS)
        client = argv[argv.index("--client") + 1] if "--client" in argv[:-1] else None
        error = f"{type(exc).__name__}: {str(exc)[:160]}".replace(os.path.expanduser("~"), "~")
        ns = time.time_ns()
        with open(os.path.join(diag, f"{ns:020d}-{os.getpid()}-{kind}.json"), "x", encoding="utf-8") as fh:
            json.dump({"time_ns": ns, "kind": kind, "client": client, "error": error}, fh)
    except BaseException:  # noqa: BLE001
        pass


def _rotate(diag: str, names: list, limit: int) -> None:
    """Supprime les incidents les plus anciens (un dixieme de la borne en plus) et les compte dans `_dropped.json`
    (store._rotate_diagnostics, ecrit ici sans module AgentWatch)."""
    import json
    dropped = 0
    for name in sorted(names)[:len(names) - limit + 1 + limit // 10]:     # * nom = heure : les plus anciens d'abord
        try:
            os.unlink(os.path.join(diag, name))
            dropped += 1
        except OSError:
            pass
    if not dropped:
        return
    path = os.path.join(diag, "_dropped.json")
    try:
        with open(path, "rb") as fh:
            before = json.loads(fh.read()).get("dropped")
    except (OSError, ValueError, AttributeError):
        before = 0
    before = before if isinstance(before, int) and before > 0 else 0
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"dropped": before + dropped, "last_ns": time.time_ns()}, fh)
    os.replace(tmp, path)


if __name__ == "__main__":
    code = main()
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(code)
