"""Supervise le renderer Map MIT : un observateur natif par projet ouvert, demarre a la demande.

# ! Le dossier du projet est seulement observe. Etat de la carte, journal des changements et log vivent sous
#   <home>/console/projects/<cle>/ (AGENTWATCH_MAP_STATE_DIR), jamais dans le dossier observe.
# * Decision v1 : la carte est gardee parce qu'elle n'ecrit rien dans le projet (serveur interne limite a GET
#   /model, /tree, /whoami ; initialisation, hooks et lancement de processus desactives ; le renderer refuse de
#   demarrer sans dossier d'etat). Si le dossier d'etat tombait dans le projet (dossier AgentWatch place dans le
#   projet), la carte est refusee avec un message au lieu d'y ecrire.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from .storage import Project, within

VENDOR = Path(__file__).parent / "vendor" / "agenttrail"


class MapProcess:
    def __init__(self, project: Project):
        self.project = project
        self.state = project.home / "map"
        self.last_used = time.monotonic()
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.token = secrets.token_urlsafe(32)
        self.error: str | None = None
        self.lock = threading.RLock()
        self.cache: dict[str, Any] = {}
        self.cache_at = 0.0
        self.log = None
        self.next_start = 0.0
        self.attempts = 0

    def start(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            self.stop()
            self.cache_at = 0.0
            self.cache = {}
            self.next_start = time.monotonic() + 30
            self.attempts += 1
            self.error = refusal(self.project)
            if self.error:
                return
            node = shutil.which("node")
            try:
                # Resolve Volta shim so this PID actually owns the child and its lifetime.
                check = subprocess.run([node, "-p", 'JSON.stringify({exe:process.execPath,major:Number(process.versions.node.split(".")[0])})'], capture_output=True, text=True,
                                       timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                runtime = json.loads(check.stdout) if check.returncode == 0 else {}
                if runtime.get("major", 0) < 20:
                    raise RuntimeError("Node.js 20 ou plus est necessaire pour la carte.")
                if Path(runtime.get("exe", "")).is_file():
                    node = runtime["exe"]
                self.state.mkdir(parents=True, exist_ok=True)
                if (self.state / "file-events.jsonl").is_symlink():
                    raise ValueError("Le journal des fichiers doit appartenir a la console.")
                log_path = self.state / "map.log"
                self.log = log_path.open("w", encoding="utf-8")
                env = {**os.environ, "AGENTWATCH_MAP_TOKEN": self.token, "AGENTWATCH_MAP_STATE_DIR": str(self.state)}
                self.proc = subprocess.Popen([node, str(VENDOR / "bin" / "agenttrail.mjs"), str(self.project.root),
                                              "--port", "0", "--no-open"], stdin=subprocess.PIPE,
                                             stdout=self.log, stderr=self.log, env=env,
                                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                for _ in range(100):
                    if self.proc.poll() is not None:
                        raise RuntimeError(f"Le processus Map s'est arrete. Consulter {log_path}.")
                    for line in log_path.read_text("utf-8", errors="replace").splitlines():
                        if line.startswith('{"agentwatchMap"'):
                            self.port = int(json.loads(line)["port"])
                            self.error = None
                            return
                    time.sleep(.05)
                raise RuntimeError("Le processus Map ne repond pas apres 5 secondes.")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                self.error = str(exc)
                self.stop()

    def stop(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.stdin.write(b"stop\n")
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=3)
            if self.log:
                self.log.close()
                self.log = None
            if self.proc and self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            self.port = None

    def info(self) -> dict[str, Any]:
        return {"running": bool(self.proc and self.proc.poll() is None), "pid": self.proc.pid if self.proc else None,
                "error": self.error, "port": self.port, "start_attempts": self.attempts,
                "watch_mode": self.cache.get("watchMode", "starting"), "change_log_error": self.cache.get("changeLogError")}

    def model(self) -> dict[str, Any]:
        with self.lock:
            self.last_used = time.monotonic()
            if not self.port or not self.proc or self.proc.poll() is not None:
                raise RuntimeError(self.error or "Observateur Map arrete.")
            if time.monotonic() - self.cache_at < .8:
                return json.loads(json.dumps(self.cache))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            request = urllib.request.Request(f"http://127.0.0.1:{self.port}/model",
                                             headers={"X-AgentWatch-Internal": self.token})
            with opener.open(request, timeout=3) as response:
                data = json.load(response)
            if not isinstance(data, dict):
                raise RuntimeError("Reponse Map invalide.")
            for node in data.get("plan", []):
                if not str(node.get("url") or "").startswith(("http://", "https://")):
                    node["url"] = ""
            self.cache, self.cache_at = data, time.monotonic()
            return json.loads(json.dumps(data))


    def capture_changes(self) -> int:
        """Persist the complete watcher journal, including bursts larger than Map's 12-row preview."""
        path = self.state / "file-events.jsonl"
        if not path.exists():
            return 0
        if not path.is_file() or path.is_symlink():
            raise ValueError("Journal des changements invalide.")
        stat = path.stat()
        pid = self.project.id
        with self.project.db() as db:
            row = db.execute("SELECT offset,signature FROM change_cursor WHERE project=?", (pid,)).fetchone()
            offset = row[0] if row and row[1] == str(stat.st_ino) and stat.st_size >= row[0] else 0
            count = 0
            with path.open("rb") as stream:
                stream.seek(offset)
                for _ in range(4000):
                    line = stream.readline(65537)
                    if not line or not line.endswith(b"\n"):
                        break
                    if len(line) <= 65536:
                        try:
                            event = json.loads(line)
                            db.execute("INSERT OR IGNORE INTO changes(project,path,at_ns) VALUES(?,?,?)",
                                       (pid, str(event["file"]), int(event["at"]) * 1_000_000))
                            count += 1
                        except (ValueError, KeyError, TypeError):
                            pass
                    offset = stream.tell()
            db.execute("INSERT OR REPLACE INTO change_cursor VALUES(?,?,?)", (pid, offset, str(stat.st_ino)))
        return count


def map_model(map_process: MapProcess) -> dict[str, Any]:
    data = map_process.model()
    # The original hook UI labels stopped sessions "idle" from heuristics. AgentWatch's own operation/session
    # views carry the real status/provenance; do not replay historical hooks into this live filesystem map.
    data.update(runs=[], hooksInstalled=True, boards=[], handoffs=[], cycles=[])
    data["project"] = map_process.project.name
    data["repoPath"] = str(map_process.project.root)
    data["watcher"] = map_process.info()
    return data


NOTE = ("La carte observe le dossier local du projet sans rien y ecrire : son etat et le journal des fichiers vivent "
        "sous <home>/console/projects/<cle>/map. Elle demarre a la demande et s'arrete apres 5 minutes sans "
        "consultation. Les coches du plan (PLAN.md) n'attestent pas la reussite des operations.")


def refusal(project: Project) -> str | None:
    """Raison pour laquelle la carte ne peut pas tourner pour ce projet, None si elle le peut."""
    if project.root is None:
        return "Dossier du projet absent de cette machine : carte indisponible."
    if within(project.home / "map", project.root):
        return ("Le dossier AgentWatch se trouve dans ce projet : la carte y ecrirait son etat. "
                "Carte desactivee pour ce projet (deplacez AGENTWATCH_HOME hors du projet pour l'utiliser).")
    if not shutil.which("node"):
        return "Node.js 20 ou plus est necessaire pour la carte."
    return None


def map_availability(project: Project) -> dict[str, Any]:
    """Carte disponible pour ce projet ? Sinon, la raison a afficher (aucun processus lance ici)."""
    reason = refusal(project)
    return {"project": project.id, "available": reason is None, "reason": reason,
            "url": f"/p/{project.id}/map" if reason is None else None,
            "root": str(project.root) if project.root else None, "state_dir": str(project.home / "map"),
            "writes_into_project": False, "note": NOTE}
