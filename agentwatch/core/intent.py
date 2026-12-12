"""Unites de travail : operation normalisee, independante de l'outil et de la forme de commande.

# * Objectif : reconnaitre le meme TRAVAIL fait par des moyens differents (outil Read vs
#   `cat` vs `sed -n`, outil Grep vs `rg`, `pytest` vs `python -m pytest`) pour comparer des
#   taches, pas seulement des appels identiques.
# ! Reste conservateur : seules des formes de commande reconnues (liste blanche) sont
#   traduites. Toute commande hors liste reste `unknown` et n'est comparee qu'a elle-meme
#   (texte normalise). Aucune equivalence semantique generale n'est pretendue.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from typing import Any

from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call

OP_READ = "read"
OP_SEARCH = "search"
OP_LIST = "list"
OP_VCS_READ = "vcs_read"
OP_RUN_TESTS = "run_tests"
OP_BUILD = "build"
OP_RUN_SCRIPT = "run_script"
OP_EDIT = "edit"
OP_WRITE = "write"
OP_MCP = "mcp"
OP_AGENT = "agent"
OP_WEB = "web"
OP_OTHER = "other"
OP_UNKNOWN = "unknown"

OP_MCP_READ = "mcp_read"
# * Plusieurs lectures dans une meme commande shell (`rg ...; Get-Content ...`) : une consultation composee, comparee
#   par l'ensemble de ses parties.
OP_READ_MULTI = "read_multi"
_SHELL_READ_OPS = {OP_READ, OP_SEARCH, OP_LIST, OP_VCS_READ}
READ_LIKE_OPS = {OP_READ, OP_SEARCH, OP_LIST, OP_VCS_READ, OP_MCP_READ, OP_READ_MULTI}
# * Outils MCP dont le nom annonce une lecture : comparables entre eux, avec une confiance
#   plafonnee (un serveur peut renvoyer un etat volatil ou avoir des effets non declares).
_MCP_READ_VERBS = re.compile(r"(?i)(^|_)(get|list|read|search|find|status|show|info|quota|check|selfcheck|self_check|health|ping|"
                             r"version|whoami|query|describe|fetch|lookup|explore|diagnose|forecast|efficiency|output)(_|$)")
_MCP_READ_WORDS = {"get", "list", "read", "search", "find", "status", "show", "info", "quota", "check", "selfcheck", "health",
                   "ping", "version", "whoami", "query", "describe", "fetch", "lookup", "explore", "diagnose", "forecast",
                   "efficiency", "output"}
# ! Constate le 2026-12-11 : `sites.deploy_private_site_version`, `sites.save_site_version` (readOnlyHint false) et
#   `publish_version` etaient des lectures a cause de leur `_version` final ; un second deploiement etait signale comme une
#   lecture repetee. Un verbe qui modifie, place avant tout verbe de lecture, fait de l'outil une action.
_MCP_WRITE_WORDS = {"deploy", "save", "update", "create", "delete", "submit", "run", "cancel", "set", "write", "remove", "send",
                    "post", "put", "patch", "upload", "start", "stop", "launch", "install", "insert", "replace", "move",
                    "rename", "edit", "modify", "apply", "push", "commit", "merge", "publish", "kill", "restart", "reset",
                    "add", "clear", "execute", "exec", "approve", "reject", "archive", "trigger", "schedule", "assign",
                    "invite", "revoke", "grant", "enable", "disable", "register", "toggle", "upsert", "purge", "prune",
                    "spawn", "terminate", "abort", "restore"}
# ! Constate le 2026-12-12 : romeo `mcp_update_check` (readOnlyHint true sur ses 79 fins Codex) et `mcp_update_status`
#   devenaient des actions dans les sessions Claude Code (sans readOnlyHint) : `update` y est le nom d'une mise a jour,
#   pas un verbe. Noms composes de lecture, en fin de nom : `update_check` ; `update_status` seulement apres un
#   qualificatif (`mcp_update_status`), un `update_status` seul (verbe + objet) reste une action comme
#   `update_job_status`.
_MCP_READ_COMPOUNDS = {("update", "check"): False, ("update", "status"): True}     # * -> qualificatif exige
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
RUN_LIKE_OPS = {OP_RUN_TESTS, OP_BUILD, OP_RUN_SCRIPT}

_READ_HEADS = {"cat", "type", "get-content", "gc", "less", "more", "nl", "head", "tail", "sed", "bat"}
_SEARCH_HEADS = {"rg", "grep", "egrep", "fgrep", "ag", "ack", "select-string", "sls", "findstr"}
_LIST_HEADS = {"ls", "dir", "get-childitem", "gci", "tree", "find", "fd"}
# * Lecture des metadonnees d'un chemin (existence, attributs) : une consultation, rangee avec les listages.
_META_HEADS = {"test-path": "test-path", "get-item": "get-item", "gi": "get-item", "stat": "stat"}
# * Filtres admis apres un `|` : ils ne font que trier, couper ou mettre en forme la sortie.
_FILTER_HEADS = _READ_HEADS | _SEARCH_HEADS | {
    "wc", "sort", "uniq", "cut", "tr", "jq", "column", "awk", "select-object", "select", "sort-object",
    "measure-object", "measure", "format-table", "ft", "format-list", "fl", "out-string", "out-host", "where-object",
    "where", "?", "group-object", "convertfrom-json", "convertto-json"}
_TEST_HEADS = {"pytest", "py.test", "jest", "vitest", "mocha", "ctest", "tox", "nox"}
_TEST_SUBS = {"cargo", "go", "dotnet", "make", "bun", "deno", "npm", "pnpm", "yarn"}
_BUILD_HEADS = {"make", "cmake", "ninja", "msbuild", "tsc", "gradle", "mvn"}
_PKG_RUNNERS = {"npm", "pnpm", "yarn"}
_SCRIPT_HEADS = {"python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php"}
_SHELL_HEADS = {"bash", "sh", "zsh", "pwsh", "powershell"}
_SCRIPT_EXTS = (".ps1", ".sh", ".bat", ".cmd", ".py", ".js", ".mjs")
_PYTHON_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py|pythonw)$")
_INLINE_FLAGS = {"python": ("-c",), "node": ("-e", "--eval", "-p", "--print"), "deno": (), "bun": ("-e", "--eval"),
                 "ruby": ("-e",), "perl": ("-e", "-E"), "php": ("-r",), "bash": ("-c", "-lc", "-ic", "-lic"),
                 "sh": ("-c",), "zsh": ("-c",), "pwsh": ("-command", "-c"), "powershell": ("-command", "-c")}
_PY_VALUE_OPTS = {"-X", "-W", "-Q"}
_WRAPPERS = {"sudo", "doas", "time", "nice", "nohup", "rtk"}
_RTK_ALIASES = {"read": "cat"}
_UV_RUN_VALUE_OPTS = {"--with", "--with-requirements", "--project", "--directory", "--python", "-p", "--extra",
                      "--group", "--env-file", "--package", "--index", "--index-url"}
_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_RANGE_RE = re.compile(r"^(\d+)(?:,(\d+))?p$")
_HERE_RE = re.compile(r"^@(['\"])(.*)\1@$", re.S)
_ENV_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NUM_RE = re.compile(r"^-?\d+$")
_REDIRECT_TOKEN_RE = re.compile(r"^(?:\d|\*)?>>?(.*)$")
_NULL_SINKS = {"$null", "/dev/null", "nul", "&1", "&2"}
# * Affectations d'environnement ou de preferences PowerShell en tete d'instruction : elles reglent l'execution
#   sans etre une operation. La valeur est un mot, une chaine, une expression entre parentheses (eventuellement suivie
#   d'un membre : `(Resolve-Path src).Path`) ou un membre statique.
_PS_VALUE = r"""(?:'[^']*'|"[^"]*"|\((?:[^()]|\([^()]*\))*\)(?:\.\w+)*|\[[^\]]*\]::\w+(?:\([^()]*\))?|[^\s;]+)"""
_ASSIGN_RE = re.compile(r"^(?:\$env:[A-Za-z_]\w*|\$(?:ErrorActionPreference|ProgressPreference|OutputEncoding|"
                        r"PSNativeCommandUseErrorActionPreference|InformationPreference|WarningPreference|"
                        r"VerbosePreference|ConfirmPreference)|\[(?:System\.)?Console\]::(?:Output|Input)Encoding)"
                        r"\s*=\s*" + _PS_VALUE + r"\s*", re.I)
_EXIT_PLUMBING_RE = re.compile(r"^(?:exit(?:\s+\S+)?|\$\w+\s*=\s*\$LASTEXITCODE|"
                               r"if\s*\(\s*(?:-not\s*)?\$(?:LASTEXITCODE|\?)[^)]*\)\s*\{\s*exit(?:\s+\S+)?\s*\})$", re.I)
_LITERAL_RE = re.compile(r"""^(?:'[^']*'|"[^"$`]*")$""")
_ECHO_HEADS = {"echo", "write-output", "write-host", "printf", "write"}
_CWD_QUERY_HEADS = {"pwd", "get-location", "gl"}
_CD_HEADS = {"cd", "set-location", "sl", "pushd", "push-location", "chdir"}
_CD_UNRESOLVED = {"popd", "pop-location"}
# * Commandes aplaties (retours a la ligne perdus a l'ingestion) : ces cmdlets, en debut de mot hors guillemets,
#   ouvrent une nouvelle instruction.
_SPLIT_CMDLETS = {"get-content", "get-childitem", "test-path", "get-item", "set-location", "push-location", "write-output",
                  "write-host", "select-string", "get-location", "remove-item", "copy-item", "move-item", "new-item",
                  "set-content", "add-content", "get-process", "get-ciminstance", "start-process", "stop-process",
                  "invoke-webrequest", "invoke-restmethod", "resolve-path", "get-filehash", "start-sleep"}
_NO_SPLIT_AFTER = {"get-command", "gcm", "get-help", "help", "get-alias", "man", "where", "which", "measure-command",
                   "foreach-object", "%", "where-object", "?"}
_CMDLET_AT_RE = re.compile(r"([A-Za-z]+-[A-Za-z]+)(?=\s|$)")
# * Positions ou le decoupage a quelque chose a decider ; entre deux, le texte est recopie d'un bloc.
_STOP_RE = re.compile(r"[@'\"\\`(){}&|;\n]")
# * + debut de mot en forme de cmdlet : seul endroit ou `_may_split` peut couper une commande aplatie.
_STOP_COLLAPSED_RE = re.compile(r"[@'\"\\`(){}&|;\n]|(?<=\s)(?=[A-Za-z]+-[A-Za-z]+(?:\s|$))")
_QUOTED_STOP_RE = re.compile(r"['\"\\`]")

# * Parametres PowerShell : nom canonique (minuscule) -> "value" | "flag" ; un parametre inconnu rend la forme non
#   reconnue. Les noms abreges sont admis s'ils ne designent qu'un parametre (regle de PowerShell).
_PS_COMMON = {"erroraction": "value", "errorvariable": "value", "outvariable": "value", "warningaction": "value",
              "informationaction": "value", "verbose": "flag", "debug": "flag"}
_PS_COMMON_ALIASES = {"ea": "erroraction", "ev": "errorvariable", "ov": "outvariable", "wa": "warningaction",
                      "infa": "informationaction"}
_GC_SPEC = {"path": "value", "literalpath": "value", "pspath": "value", "totalcount": "value", "tail": "value",
            "encoding": "value", "readcount": "value", "delimiter": "value", "stream": "value", "filter": "value",
            "include": "value", "exclude": "value", "raw": "flag", "wait": "flag", "force": "flag", "asbytestream": "flag"}
_GC_ALIASES = {"lp": "literalpath", "head": "totalcount", "first": "totalcount", "last": "tail"}
_GCI_SPEC = {"path": "value", "literalpath": "value", "filter": "value", "include": "value", "exclude": "value",
             "depth": "value", "attributes": "value", "recurse": "flag", "file": "flag", "directory": "flag",
             "force": "flag", "name": "flag", "hidden": "flag", "readonly": "flag", "system": "flag",
             "followsymlink": "flag"}
_GCI_ALIASES = {"lp": "literalpath", "s": "recurse", "ad": "directory", "af": "file", "ah": "hidden"}
_META_SPEC = {"path": "value", "literalpath": "value", "pathtype": "value", "filter": "value", "include": "value",
              "exclude": "value", "isvalid": "flag", "force": "flag"}
_SLS_SPEC = {"pattern": "value", "path": "value", "literalpath": "value", "context": "value", "encoding": "value",
             "include": "value", "exclude": "value", "simplematch": "flag", "casesensitive": "flag",
             "allmatches": "flag", "list": "flag", "notmatch": "flag", "quiet": "flag", "raw": "flag",
             "noemphasis": "flag"}
_SELECT_SPEC = {"first": "value", "last": "value", "skip": "value", "index": "value", "property": "value",
                "expandproperty": "value", "skiplast": "value", "unique": "flag", "wait": "flag"}
_CD_SPEC = {"path": "value", "literalpath": "value", "passthru": "flag"}
_PATH_KEYS = ("literalpath", "path", "pspath")
_RG_VALUE_OPTS = {"-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not", "-e", "--regexp", "-f", "--file",
                  "-m", "--max-count", "-A", "-B", "-C", "--context", "--after-context", "--before-context", "-M",
                  "--max-columns", "-j", "--threads", "-d", "--max-depth", "--type-add", "--sort", "--sortr", "-r",
                  "--replace", "-E", "--encoding", "--max-filesize", "--ignore-file", "--pre", "--pre-glob",
                  "--color", "--colors", "--path-separator", "--context-separator", "--field-match-separator"}
_GREP_VALUE_OPTS = {"-e", "--regexp", "-f", "--file", "-m", "--max-count", "-A", "-B", "-C", "--context",
                    "--include", "--exclude", "--exclude-dir", "--color", "--colour", "-d", "-D", "--binary-files"}
_FIND_ACTIONS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
_GIT_READ_SUBS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "describe", "cat-file", "ls-tree",
                  "grep", "shortlog", "rev-list", "name-rev", "check-ignore", "merge-base", "show-ref", "for-each-ref",
                  "whatchanged", "count-objects"}
_GIT_GLOBAL_FLAGS = {"--no-pager", "--paginate", "-P", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"}


@dataclass
class Intent:
    op: str
    target: str | None          # chemin normalise, motif, ou texte de commande (unknown)
    params: dict[str, Any]
    source: str                 # tool | shell
    key: str                    # cle de comparaison


def _norm_path(p: str, call: Call, cwd: str | None = None) -> str | None:
    return N.path_key(N.normalize_path(p, call.project_dir, cwd or call.cwd), os.name == "nt")


def _head(word: str) -> str:
    """Nom de commande : dernier element du chemin (separateurs / et \\), sans `.exe`, en minuscules."""
    return re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe")


def _fp(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


# --------------------------------------------------------------------- decoupage
def split_statements(command: str) -> list[list[str]]:
    """Instructions d'une commande shell et, pour chacune, les etages de son tube.

    # * Separateurs hors guillemets, here-strings PowerShell, parentheses et accolades : `;`, `&&`, `||` et le retour
    #   a la ligne (comme normalize.classify_shell) ; `|` separe les etages.
    # ! Les commandes stockees ont souvent leurs retours a la ligne aplatis (normalize_command) : sans aucun retour a
    #   la ligne, une cmdlet PowerShell connue en debut de mot ouvre aussi une instruction, sauf apres une commande
    #   qui prend un nom de commande en argument (Get-Command, Get-Help...).
    """
    statements: list[list[str]] = []
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    depth = 0
    collapsed = "\n" not in command
    i, n = 0, len(command)

    def cut_stage() -> None:
        text = "".join(buf).strip()
        buf.clear()
        if text:
            stages.append(text)

    def cut_statement() -> None:
        cut_stage()
        if stages:
            statements.append(list(stages))
            stages.clear()

    stop_re = _STOP_COLLAPSED_RE if collapsed else _STOP_RE
    while i < n:
        # * Recopie d'un bloc jusqu'au prochain caractere qui compte (meme resultat, sans boucle par caractere).
        m = (_QUOTED_STOP_RE if quote is not None else stop_re).search(command, i)
        j = m.start() if m else n
        if j > i:
            buf.append(command[i:j])
            i = j
            continue
        ch = command[i]
        if quote is not None:
            if len(quote) == 2 and command.startswith(quote, i):        # * fin de here-string : '@ ou "@
                buf.append(quote)
                i += 2
                quote = None
                continue
            if len(quote) == 1 and ch == quote:
                quote = None
            elif quote == '"' and ch in "\\`" and command[i + 1:i + 2] == '"':
                buf.append(ch + '"')
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue
        pair = command[i:i + 2]
        if pair in ("@'", '@"'):
            quote = pair[1] + "@"
            buf.append(pair)
            i += 2
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "\\`" and command[i + 1:i + 2] == "\n":            # * continuation de ligne
            i += 2
            continue
        elif ch in "({":
            depth += 1
        elif ch in ")}":
            depth = max(0, depth - 1)
        elif depth == 0:
            if pair in ("&&", "||"):
                cut_statement()
                i += 2
                continue
            if ch in ";\n":
                cut_statement()
                i += 1
                continue
            if ch == "|":
                cut_stage()
                i += 1
                continue
            if collapsed and i > 0 and command[i - 1].isspace() and _may_split(command, i, stages, buf):
                cut_statement()
        buf.append(ch)
        i += 1
    cut_statement()
    return statements


def _may_split(command: str, i: int, stages: list[str], buf: list[str]) -> bool:
    m = _CMDLET_AT_RE.match(command, i)
    if not m or m.group(1).lower() not in _SPLIT_CMDLETS:
        return False
    text = "".join(buf).rstrip()
    if not text or text[-1] in "=,":
        return False
    firsts = [(stages[0] if stages else text).split(None, 1)[0], text.split(None, 1)[0]]
    return not any(_head(w.strip("&'\"")) in _NO_SPLIT_AFTER for w in firsts)


# --------------------------------------------------------------------- mots et options
def _words(stage: str) -> tuple[list[str], bool]:
    """(mots sans guillemets ni redirections, la sortie est-elle redirigee vers un fichier ?)"""
    raw = _TOKEN_RE.findall(stage)
    words: list[str] = []
    writes = False
    it = iter(raw)
    for tok in it:
        m = _REDIRECT_TOKEN_RE.match(tok)
        if m:
            target = m.group(1) or next(it, "")
            writes = writes or target.strip("'\"").lower() not in _NULL_SINKS
            continue
        word = tok.strip("\"'")
        if word:
            words.append(word)
    return words, writes


def _unwrap(words: list[str]) -> list[str]:
    """Retire les enveloppes sans effet sur la tache : operateur d'appel `&`, `rtk`, `sudo`, `uv run`, `npx`..."""
    w = list(words)
    while w:
        h = _head(w[0])
        if w[0] in ("&", ".") and len(w) > 1:                # * operateur d'appel PowerShell, dot-source
            w = w[1:]
        elif _ENV_PREFIX_RE.match(w[0]) and len(w) > 1:      # * VAR=valeur commande
            w = w[1:]
        elif h in _WRAPPERS and len(w) > 1:
            w = w[1:]
            while h in ("sudo", "doas", "nice") and len(w) > 1 and w[0].startswith("-"):
                w = w[1:]
            if h == "rtk" and w[0].lower() == "proxy" and len(w) > 1:
                w = w[1:]
            elif h == "rtk" and w[0].lower() in _RTK_ALIASES:
                w = [_RTK_ALIASES[w[0].lower()], *w[1:]]
        elif h == "env" and len(w) > 1:
            w = w[1:]
        elif h == "uv" and len(w) > 2 and w[1] == "run":
            w = _skip_options(w[2:], _UV_RUN_VALUE_OPTS)
        elif h in ("poetry", "pipenv", "pdm", "hatch") and len(w) > 2 and w[1] == "run":
            w = w[2:]
        elif h in ("npx", "pnpx", "bunx") and len(w) > 1:
            w = _skip_options(w[1:], {"-p", "--package"})
        elif h == "pnpm" and len(w) > 2 and w[1] in ("exec", "dlx"):
            w = w[2:]
        else:
            break
    return w


def _skip_options(words: list[str], value_opts: set[str]) -> list[str]:
    i = 0
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in value_opts else 1
    return words[i:]


def _ps_name(raw: str, spec: dict[str, str], aliases: dict[str, str]) -> str | None:
    table = {**_PS_COMMON, **spec}
    every = {**_PS_COMMON_ALIASES, **aliases}
    if raw in table:
        return raw
    if raw in every:
        return every[raw]
    hits = [name for name in table if name.startswith(raw)] if len(raw) >= 2 else []
    return hits[0] if len(hits) == 1 else None


def _ps_parse(args: list[str], spec: dict[str, str], aliases: dict[str, str] | None = None
              ) -> tuple[dict[str, Any], list[str]] | None:
    """Parametres nommes et positionnels d'une cmdlet ; None si un parametre est inconnu (forme non reconnue)."""
    aliases = aliases or {}
    named: dict[str, Any] = {}
    pos: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("-") and len(tok) > 1 and not _NUM_RE.match(tok):
            raw, colon, inline = tok[1:].partition(":")
            name = _ps_name(raw.lower(), spec, aliases)
            if name is None:
                return None
            kind = {**_PS_COMMON, **spec}[name]
            if kind == "value":
                if colon:
                    named[name] = inline
                elif i + 1 < len(args):
                    named[name] = args[i + 1]
                    i += 1
                else:
                    return None
            else:
                named[name] = True
        else:
            pos.append(tok)
        i += 1
    return named, pos


def _looks_ps(args: list[str], spec: dict[str, str], aliases: dict[str, str]) -> bool:
    """Au moins une option au nom de parametre PowerShell (alias `cat`, `ls`, `dir` de PowerShell)."""
    return any(t.startswith("-") and len(t) > 2 and _ps_name(t[1:].partition(":")[0].lower(), spec, aliases)
               for t in args)


def _comma_list(values: list[str]) -> list[str]:
    return [p.strip() for p in ",".join(values).split(",") if p.strip()]


def _ps_paths(named: dict[str, Any], pos: list[str]) -> list[str]:
    paths = [named[k] for k in _PATH_KEYS if isinstance(named.get(k), str)]
    return _comma_list(paths + pos)


def _unix_parse(args: list[str], value_opts: set[str]) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """(options sans valeur, options valuees, positionnels) d'une commande de style Unix."""
    flags: list[str] = []
    values: dict[str, list[str]] = {}
    pos: list[str] = []
    it = iter(args)
    plain = False
    for tok in it:
        if plain or not tok.startswith("-") or tok == "-":
            pos.append(tok)
        elif tok == "--":
            plain = True
        else:
            name, eq, val = tok.partition("=")
            if name in value_opts:
                values.setdefault(name, []).append(val if eq else next(it, ""))
            elif not tok.startswith("--") and len(tok) > 2 and tok[:2] in value_opts:
                values.setdefault(tok[:2], []).append(tok[2:])
            else:
                flags.append(tok)
    return flags, values, pos


def _int(value: Any) -> int | None:
    try:
        return int(str(value).lstrip("+"))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------- tubes et plages
class _Window:
    """Plage de lignes lue : premieres lignes, saut, dernieres lignes, composes dans l'ordre du tube.

    # * `head -n 50 f`, `sed -n 1,50p f`, `Get-Content f -TotalCount 50` et `Get-Content f | Select-Object -First 50`
    #   lisent la meme plage : meme parametre {"range": [1, 50]}. Ce qui ne se compose pas reste dans "pipeline".
    """

    def __init__(self) -> None:
        self.start = 1
        self.end: int | None = None
        self.tail: int | None = None
        self.other: list[str] = []

    def first(self, n: int) -> None:
        if self.tail is not None or self.other:
            self.other.append(f"first:{n}")
        else:
            self.end = self.start + n - 1 if self.end is None else min(self.end, self.start + n - 1)

    def skip(self, n: int) -> None:
        if self.tail is not None or self.other or self.end is not None:
            self.other.append(f"skip:{n}")
        else:
            self.start += n

    def last(self, n: int) -> None:
        if self.other or self.end is not None or self.start != 1:
            self.other.append(f"last:{n}")
        else:
            self.tail = n

    def apply(self, filters: list[tuple[str, Any]]) -> None:
        for kind, value in filters:
            {"first": self.first, "skip": self.skip, "last": self.last}.get(kind, self.other.append)(value)

    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.tail is not None:
            out["tail"] = self.tail
        elif self.end is not None:
            out["range"] = [self.start, self.end]
        elif self.start > 1:
            out["from"] = self.start
        if self.other:
            out["pipeline"] = self.other
        return out


def _pipe_params(filters: list[tuple[str, Any]]) -> dict[str, Any]:
    """Filtres du tube d'une recherche ou d'un listage (pas de plage de fichier) : leur description ordonnee."""
    desc = [f"{k}:{v}" if k in ("first", "skip", "last") else str(v) for k, v in filters]
    return {"pipeline": desc} if desc else {}


def _filters(stages: list[str]) -> list[tuple[str, Any]] | None:
    """Etages apres le premier : liste de filtres, ou None si un etage n'est pas un filtre admis."""
    out: list[tuple[str, Any]] = []
    for stage in stages:
        words, writes = _words(stage)
        words = _unwrap(words)
        if writes or not words or _head(words[0]) not in _FILTER_HEADS:
            return None
        out.extend(_filter_ops(_head(words[0]), words))
    return out


def _filter_ops(head: str, words: list[str]) -> list[tuple[str, Any]]:
    rest = words[1:]
    named: list[tuple[str, Any]] = [("name", " ".join([head, *rest]))]
    if head in ("head", "tail"):
        n = _line_count(rest)
        if n is None:
            return named
        if head == "head":
            return [("first", n[1])]
        return [("skip", max(0, n[1] - 1))] if n[0] == "+" else [("last", n[1])]
    if head in ("select-object", "select"):
        parsed = _ps_parse(rest, _SELECT_SPEC)
        if parsed is None or parsed[1] or set(parsed[0]) - {"first", "skip", "last"}:
            return named
        values = {k: _int(v) for k, v in parsed[0].items()}
        if any(v is None or v < 0 for v in values.values()) or ("last" in values and len(values) > 1):
            return named
        # * Select-Object applique -Skip avant -First.
        return [(k, values[k]) for k in ("skip", "first", "last") if k in values]
    return named


def _line_count(args: list[str]) -> tuple[str, int] | None:
    """Nombre de lignes de `head`/`tail` sans fichier : ("", n) ou ("+", n) pour `tail -n +n` ; None sinon."""
    if not args:
        return ("", 10)
    value = None
    if len(args) == 1 and re.match(r"^-\d+$", args[0]):
        value = args[0][1:]
    elif len(args) == 1 and args[0].startswith("-n") and len(args[0]) > 2:
        value = args[0][2:]
    elif len(args) == 1 and args[0].startswith("--lines="):
        value = args[0][len("--lines="):]
    elif len(args) == 2 and args[0] in ("-n", "--lines"):
        value = args[1]
    if value is None:
        return None
    sign = "+" if value.startswith("+") else ""
    n = _int(value)
    return (sign, n) if n is not None and n >= 0 else None


# --------------------------------------------------------------------- instructions
def _shell_intent(call: Call) -> Intent:
    command = str(call.params.get("command") or call.target or "")
    unknown = Intent(OP_UNKNOWN, command, {}, "shell", f"cmd:{call.cwd or ''}::{command}")
    statements = split_statements(command)
    eff_cwd = call.cwd
    parts: list[Intent] = []
    leading = True
    for index, stages in enumerate(statements):
        stages = _peel_assignments(stages)
        if not stages:
            continue
        words, _ = _words(stages[0])
        if not words:
            continue
        head = _head(words[0])
        if len(stages) == 1 and (head in _CD_HEADS or head in _CD_UNRESOLVED):
            # * `cd <dossier>` fixe le dossier de travail des instructions suivantes, sans etre une operation.
            target = _cd_target(head, words[1:])
            if target is None:
                return unknown
            eff_cwd = target if N._is_abs(target) else os.path.join(eff_cwd or "", target)
            continue
        if len(stages) == 1 and _is_setup(head, words, stages[0]):
            continue
        if leading and eff_cwd != call.cwd:
            # * Commande non traduite apres un prefixe `cd` : comparee a elle-meme dans le dossier effectif.
            residual = " && ".join(" | ".join(st) for st in statements[index:])
            unknown = Intent(OP_UNKNOWN, residual, {}, "shell", f"cmd:{eff_cwd or ''}::{residual}")
        leading = False
        part = _statement(stages, call, eff_cwd)
        if part is None:
            return unknown
        parts.append(part)
    if not parts:
        return unknown
    if len(parts) == 1:
        return parts[0]
    return _compound(parts) or unknown


def _peel_assignments(stages: list[str]) -> list[str]:
    """Retire les affectations d'environnement ou de preferences en tete ; le reste forme l'instruction."""
    first = stages[0]
    while True:
        m = _ASSIGN_RE.match(first)
        if not m:
            break
        first = first[m.end():].strip()
    if first:
        return [first, *stages[1:]]
    return list(stages[1:]) if len(stages) > 1 else []


def _cd_target(head: str, args: list[str]) -> str | None:
    if head in _CD_UNRESOLVED:
        return None
    parsed = _ps_parse(args, _CD_SPEC) if any(a.startswith("-") and len(a) > 2 for a in args) else ({}, args)
    if parsed is None:
        return None
    named, pos = parsed
    paths = [named[k] for k in ("literalpath", "path") if isinstance(named.get(k), str)] + pos
    return paths[0] if len(paths) == 1 and paths[0] not in ("-", "~-") else None


def _is_setup(head: str, words: list[str], text: str) -> bool:
    """Instruction de mise en place ou d'affichage sans operation (export, set -e, activation, echo, exit...)."""
    if head in ("export", "set-strictmode", "chcp", "setlocal"):
        return True
    if head == "set" and len(words) > 1 and words[1][:1] in "-+":
        return True
    if head in ("source", ".", "&") and len(words) == 2 and "activate" in _head(words[1]):
        return True
    if head == "conda" and words[1:2] == ["activate"]:
        return True
    if _EXIT_PLUMBING_RE.match(text.strip()) or _LITERAL_RE.match(text.strip()):
        return True
    # * Affichage d'un texte ou du dossier courant : sans sous-expression, rien n'est lu ni execute.
    return (head in _ECHO_HEADS or head in _CWD_QUERY_HEADS) and "(" not in text and "`" not in text


def _statement(stages: list[str], call: Call, cwd: str | None) -> Intent | None:
    if _HERE_RE.match(stages[0].strip()):
        return _piped_inline(stages, cwd)
    words, writes = _words(stages[0])
    words = _unwrap(words)
    if not words:
        return None
    filters = _filters(stages[1:])
    if filters is None:
        return None  # ? un filtre inconnu dans le tube : pas de traduction
    head = _head(words[0])
    rest = words[1:]
    consult = head in _READ_HEADS or head in _SEARCH_HEADS or head in _LIST_HEADS or head in _META_HEADS or head == "git"
    if consult and writes:
        return None  # * sortie ecrite dans un fichier : ce n'est plus une simple consultation
    if head in _READ_HEADS:
        return _read(head, rest, filters, call, cwd)
    if head in _SEARCH_HEADS:
        return _search(head, rest, filters, call, cwd)
    if head in _LIST_HEADS:
        return _list(head, rest, filters, call, cwd)
    if head in _META_HEADS:
        return _meta(head, rest, filters, call, cwd)
    if head == "git":
        return _git(rest, filters, cwd)
    return _run(head, words, call, cwd, stages[0])


def _read(head: str, rest: list[str], filters: list[tuple[str, Any]], call: Call, cwd: str | None) -> Intent | None:
    params: dict[str, Any] = {}
    win = _Window()
    if head in ("get-content", "gc") or (head in ("cat", "type") and _looks_ps(rest, _GC_SPEC, _GC_ALIASES)):
        parsed = _ps_parse(rest, _GC_SPEC, _GC_ALIASES)
        if parsed is None:
            return None
        named, pos = parsed
        if len(pos) > 1 and not any(p.endswith(",") or "," in p for p in pos):
            return None  # ? plusieurs positionnels sans virgule : instruction mal decoupee
        paths = _ps_paths(named, pos)
        for key, op in (("totalcount", win.first), ("tail", win.last)):
            if key in named:
                n = _int(named[key])
                if n is None or n < 0:
                    return None
                op(n)
        if named.get("wait"):
            params["follow"] = True
    else:
        value_opts = {"-e", "--expression"} if head == "sed" else {"-n", "-c", "--lines", "--bytes"}
        flags, values, paths = _unix_parse(rest, value_opts)
        if head == "sed":
            if not any(f == "-n" or (f.startswith("-n") and "i" not in f) for f in flags) or values or not paths:
                return None  # sed sans -n : potentiellement une transformation
            m = _RANGE_RE.match(paths[0])
            if not m:
                return None
            win.start, win.end = int(m.group(1)), int(m.group(2) or m.group(1))
            paths = paths[1:]
        elif head in ("head", "tail"):
            count = _count_option(flags, values)
            if count is False:
                return None
            sign, n = count or ("", 10)
            if {"-f", "-F", "--follow"} & set(flags):
                params["follow"] = True
            if head == "head":
                win.first(n)
            elif sign == "+":
                win.skip(max(0, n - 1))
            else:
                win.last(n)
        elif values:
            return None
    if not paths:
        return None
    win.apply(filters)
    params.update(win.params())
    target = _norm_path(paths[0], call, cwd)
    if len(paths) > 1:
        params["extra_paths"] = [_norm_path(p, call, cwd) for p in paths[1:6]]
    return Intent(OP_READ, target, params, "shell", f"{OP_READ}:{target}:{N.canonical_json(params)}")


def _count_option(flags: list[str], values: dict[str, list[str]]) -> Any:
    """Nombre de lignes de head/tail avec fichier : (signe, n), None si absent, False si non reconnu (octets...)."""
    if "-c" in values or "--bytes" in values:
        return False
    raw = (values.get("-n") or values.get("--lines") or [None])[-1]
    if raw is None:
        numeric = [f for f in flags if re.match(r"^-\d+$", f)]
        raw = numeric[-1][1:] if numeric else None
    if raw is None:
        return None
    sign = "+" if raw.startswith("+") else ""
    n = _int(raw)
    return (sign, abs(n)) if n is not None else False


def _search(head: str, rest: list[str], filters: list[tuple[str, Any]], call: Call, cwd: str | None) -> Intent | None:
    options: list[str] = []
    if head in ("select-string", "sls"):
        parsed = _ps_parse(rest, _SLS_SPEC)
        if parsed is None:
            return None
        named, pos = parsed
        pattern = named.get("pattern") or (pos.pop(0) if pos else None)
        paths = _ps_paths(named, pos)
        flags = sorted(k for k, v in named.items() if v is True)
        options = sorted(f"{k}={v}" for k, v in named.items() if v is not True and k not in ("pattern", *_PATH_KEYS))
    elif head == "findstr":
        flags = sorted(t.lower() for t in rest if t.startswith("/"))
        pos = [t for t in rest if not t.startswith("/")]
        pattern, paths = (pos[0], pos[1:]) if pos else (None, [])
    else:
        raw_flags, values, pos = _unix_parse(rest, _RG_VALUE_OPTS if head == "rg" else _GREP_VALUE_OPTS)
        if head == "rg" and "--files" in raw_flags:
            return _rg_files(raw_flags, values, pos, filters, call, cwd)
        explicit = values.pop("-e", []) + values.pop("--regexp", [])
        pattern = "|".join(explicit) if explicit else (pos.pop(0) if pos else None)
        paths = pos
        flags = sorted(set(raw_flags))
        options = sorted(f"{k}={v}" for k, vs in values.items() for v in vs)
    if not pattern:
        return None
    target = _norm_path(paths[0] if paths else ".", call, cwd)
    params: dict[str, Any] = {"pattern": pattern, "flags": flags}
    if options:
        params["options"] = options
    if len(paths) > 1:
        params["extra_paths"] = [_norm_path(p, call, cwd) for p in paths[1:6]]
    params.update(_pipe_params(filters))
    return Intent(OP_SEARCH, target, params, "shell", f"{OP_SEARCH}:{target}:{N.canonical_json(params)}")


def _rg_files(flags: list[str], values: dict[str, list[str]], pos: list[str], filters: list[tuple[str, Any]],
              call: Call, cwd: str | None) -> Intent:
    target = _norm_path(pos[0] if pos else ".", call, cwd)
    params: dict[str, Any] = {"files": True, "flags": sorted(set(flags) - {"--files"})}
    options = sorted(f"{k}={v}" for k, vs in values.items() for v in vs)
    if options:
        params["options"] = options
    if len(pos) > 1:
        params["extra_paths"] = [_norm_path(p, call, cwd) for p in pos[1:6]]
    params.update(_pipe_params(filters))
    return Intent(OP_LIST, target, params, "shell", f"{OP_LIST}:{target}:{N.canonical_json(params)}")


def _list(head: str, rest: list[str], filters: list[tuple[str, Any]], call: Call, cwd: str | None) -> Intent | None:
    params: dict[str, Any] = {}
    if head in ("get-childitem", "gci") or (head in ("ls", "dir") and _looks_ps(rest, _GCI_SPEC, _GCI_ALIASES)):
        parsed = _ps_parse(rest, _GCI_SPEC, _GCI_ALIASES)
        if parsed is None:
            return None
        named, pos = parsed
        paths = _ps_paths(named, pos)
        params["flags"] = sorted(k for k, v in named.items() if v is True)
        options = sorted(f"{k}={v}" for k, v in named.items()
                         if v is not True and k not in _PATH_KEYS and k not in _PS_COMMON)
        if options:
            params["options"] = options
    elif head == "find":
        if any(t in _FIND_ACTIONS for t in rest):
            return None  # ! find -delete / -exec : effets possibles
        cut = next((i for i, t in enumerate(rest) if t[:1] in "-(!"), len(rest))
        paths = rest[:cut]
        params["predicates"] = rest[cut:cut + 12]
    elif head == "fd":
        flags, values, pos = _unix_parse(rest, {"-e", "--extension", "-t", "--type", "-d", "--max-depth", "-E",
                                                 "--exclude", "-x", "--exec", "-X", "--exec-batch"})
        if any(k in values for k in ("-x", "--exec", "-X", "--exec-batch")):
            return None
        params["flags"] = sorted(set(flags))
        if pos:
            params["pattern"] = pos[0]
        paths = pos[1:]
        options = sorted(f"{k}={v}" for k, vs in values.items() for v in vs)
        if options:
            params["options"] = options
    else:
        params["flags"] = sorted(t for t in rest if t.startswith("-"))
        paths = [t for t in rest if not t.startswith("-")]
    target = _norm_path(paths[0] if paths else ".", call, cwd)
    if len(paths) > 1:
        params["extra_paths"] = [_norm_path(p, call, cwd) for p in paths[1:6]]
    params.update(_pipe_params(filters))
    return Intent(OP_LIST, target, params, "shell", f"{OP_LIST}:{target}:{N.canonical_json(params)}")


def _meta(head: str, rest: list[str], filters: list[tuple[str, Any]], call: Call, cwd: str | None) -> Intent | None:
    canonical = _META_HEADS[head]
    params: dict[str, Any] = {"meta": canonical}
    if canonical == "stat":
        paths = [t for t in rest if not t.startswith("-")]
        params["flags"] = sorted(t for t in rest if t.startswith("-"))
    else:
        parsed = _ps_parse(rest, _META_SPEC)
        if parsed is None:
            return None
        named, pos = parsed
        paths = _ps_paths(named, pos)
        options = sorted(f"{k}={v}" for k, v in named.items() if k not in _PATH_KEYS and k not in _PS_COMMON)
        if options:
            params["options"] = options
    if not paths:
        return None
    target = _norm_path(paths[0], call, cwd)
    if len(paths) > 1:
        params["extra_paths"] = [_norm_path(p, call, cwd) for p in paths[1:6]]
    params.update(_pipe_params(filters))
    return Intent(OP_LIST, target, params, "shell", f"{OP_LIST}:{target}:{N.canonical_json(params)}")


def _git(rest: list[str], filters: list[tuple[str, Any]], cwd: str | None) -> Intent | None:
    gcwd = cwd
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        tok = rest[i]
        if tok == "-C" and i + 1 < len(rest):
            raw = rest[i + 1]
            gcwd = raw if N._is_abs(raw) else os.path.join(gcwd or "", raw)
            i += 2
        elif tok == "-c" and i + 1 < len(rest):
            i += 2
        elif tok in _GIT_GLOBAL_FLAGS or tok.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            i += 1
        else:
            return None
    if i >= len(rest):
        return None
    sub, args = rest[i].lower(), rest[i + 1:]
    if not _git_read(sub, args):
        return None
    params = {"args": args[:5], "cwd": gcwd, **_pipe_params(filters)}
    return Intent(OP_VCS_READ, f"git {sub}", params, "shell", f"{OP_VCS_READ}:git {sub}:{N.canonical_json(params)}")


def _git_read(sub: str, args: list[str]) -> bool:
    """Sous-commande git en lecture ; branch/tag/remote/config seulement sous leurs formes de consultation."""
    positional = [a for a in args if not a.startswith("-")]
    if sub in _GIT_READ_SUBS:
        return True
    if sub == "reflog":
        return not positional or positional[0] not in ("expire", "delete")
    if sub == "branch":
        risky = {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
                 "--set-upstream-to", "--unset-upstream", "--edit-description"}
        listing = {"--list", "-l", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
        return not (set(args) & risky) and (not positional or bool(set(args) & listing))
    if sub == "tag":
        risky = {"-d", "--delete", "-a", "--annotate", "-s", "--sign", "-u", "-f", "--force", "-m", "-F"}
        return not (set(args) & risky) and (not positional or bool({"-l", "--list"} & set(args)))
    if sub == "remote":
        return not args or args[0] in ("-v", "--verbose", "show", "get-url")
    if sub == "config":
        return bool({"--get", "--get-all", "--get-regexp", "-l", "--list", "--get-urlmatch"} & set(args))
    if sub in ("stash", "worktree"):
        return positional[:1] == ["list"]
    return False


def _test_runner_len(head: str, words: list[str]) -> int:
    """Nombre de mots qui forment le lanceur de tests (`pytest`, `python -m pytest`, `npm run test`...), 0 sinon."""
    low = [w.lower() for w in words[:3]]
    if head in _TEST_HEADS:
        return 1
    if _PYTHON_RE.match(head):
        # * Options de l'interpreteur avant le module (`python -B -X utf8 -m pytest`) : elles ne changent pas la tache.
        i = 1
        while i < len(words) and words[i].startswith("-") and words[i] != "-m":
            i += 2 if words[i] in _PY_VALUE_OPTS else 1
        if [w.lower() for w in words[i:i + 2]] in (["-m", "pytest"], ["-m", "unittest"], ["-m", "py.test"]):
            return i + 2
        return 0
    if head in _TEST_SUBS and low[1:2] == ["test"]:
        return 2
    if head in _PKG_RUNNERS and low[1:2] == ["run"] and len(low) > 2 and re.match(r"^test(?::|$)", low[2]):
        return 3
    return 0


def _run(head: str, words: list[str], call: Call, cwd: str | None, stage: str) -> Intent | None:
    rest = words[1:]
    runner = _test_runner_len(head, words)
    if runner:
        args = words[runner:]
        params: dict[str, Any] = {"args": args[:8], "cwd": cwd}
        if runner == 3 and head in _PKG_RUNNERS:
            params["script"] = words[2]
        target = next((a for a in args if not a.startswith("-")), None) or "(suite)"
        return Intent(OP_RUN_TESTS, target, params, "shell", f"{OP_RUN_TESTS}:{cwd or ''}:{N.canonical_json(params)}")
    low = [w.lower() for w in words[:3]]
    if head in _BUILD_HEADS or (head in ("cargo", "dotnet", "go") and low[1:2] == ["build"]) \
            or (head in _PKG_RUNNERS and (low[1:2] == ["build"] or low[1:3] == ["run", "build"])) \
            or (_PYTHON_RE.match(head) and low[1:3] == ["-m", "build"]):
        params = {"args": rest[:8], "cwd": cwd}
        return Intent(OP_BUILD, head, params, "shell", f"{OP_BUILD}:{cwd or ''}:{N.canonical_json(params)}")
    if head in _PKG_RUNNERS and low[1:2] == ["run"] and len(words) > 2:
        # * Script nomme du paquet (`npm run demo`) : une tache identifiee par son nom.
        name = words[2]
        params = {"args": words[3:11], "cwd": cwd}
        return Intent(OP_RUN_SCRIPT, f"npm:{name}", params, "shell",
                      f"{OP_RUN_SCRIPT}:{cwd or ''}:npm:{name}:{N.canonical_json(params)}")
    if "." in head and head.endswith(_SCRIPT_EXTS):
        script = _norm_path(words[0], call, cwd)
        params = {"args": rest[:8], "cwd": cwd}
        return Intent(OP_RUN_SCRIPT, script, params, "shell", f"{OP_RUN_SCRIPT}:{script}:{N.canonical_json(params)}")
    interp = "python" if _PYTHON_RE.match(head) else head
    if interp in _SCRIPT_HEADS or interp in _SHELL_HEADS:
        return _interpreter(interp, rest, call, cwd, stage)
    return None


def _interpreter(interp: str, rest: list[str], call: Call, cwd: str | None, stage: str) -> Intent | None:
    inline_flags = _INLINE_FLAGS.get(interp, ())
    i = 0
    while i < len(rest) and rest[i].startswith("-") and rest[i] != "-":
        tok = rest[i]
        if tok.lower() in inline_flags or (interp == "python" and tok.startswith("-c") and len(tok) > 2):
            return _inline(interp, stage, cwd)
        if interp == "python" and tok == "-m" and i + 1 < len(rest):
            # * `python -m paquet.module ...` : un module executable est une tache au meme titre qu'un script.
            module = f"module:{rest[i + 1]}"
            params = {"args": rest[i + 2:i + 10], "cwd": cwd}
            return Intent(OP_RUN_SCRIPT, module, params, "shell",
                          f"{OP_RUN_SCRIPT}:{cwd or ''}:{module}:{N.canonical_json(params)}")
        if tok.lower() in ("-file", "-f") and interp in ("pwsh", "powershell") and i + 1 < len(rest):
            i += 1
            break
        i += 2 if (interp == "python" and tok in _PY_VALUE_OPTS) else 1
    if i >= len(rest) or rest[i] == "-":
        # * Code lu sur l'entree standard (`python - <<EOF`) : seul un here-document en ligne est identifiable.
        return _inline(interp, stage, cwd) if "<<" in stage else None
    script_word = rest[i]
    if "." not in re.split(r"[\\/]", script_word)[-1]:
        return None
    script = _norm_path(script_word, call, cwd)
    params = {"args": rest[i + 1:i + 9], "cwd": cwd}         # * options comprises : elles font partie de la tache
    return Intent(OP_RUN_SCRIPT, script, params, "shell", f"{OP_RUN_SCRIPT}:{script}:{N.canonical_json(params)}")


def _inline(interp: str, text: str, cwd: str | None) -> Intent:
    """Code passe en ligne (`python -c`, here-string, `node -e`) : une empreinte du texte, jamais le code."""
    fp = _fp(" ".join(text.split()))
    params = {"inline": True, "code_fp": fp, "cwd": cwd}
    return Intent(OP_RUN_SCRIPT, f"inline:{interp}", params, "shell", f"{OP_RUN_SCRIPT}:{cwd or ''}:inline:{interp}:{fp}")


def _piped_inline(stages: list[str], cwd: str | None) -> Intent | None:
    """`@' ... '@ | python -` : here-string PowerShell envoyee a un interpreteur qui lit l'entree standard."""
    if len(stages) != 2:
        return None
    words, writes = _words(stages[1])
    words = _unwrap(words)
    if writes or not words:
        return None
    head = _head(words[0])
    interp = "python" if _PYTHON_RE.match(head) else head
    if interp not in _SCRIPT_HEADS and interp not in _SHELL_HEADS:
        return None
    # * Seules des options d'execution (-u, -X utf8, --input-type=module...) et le `-` de l'entree standard sont admis.
    rest = iter(words[1:])
    for w in rest:
        if interp == "python" and w in _PY_VALUE_OPTS:
            next(rest, None)
        elif w != "-" and not (w.startswith("-") and w not in ("-c", "-m", "-e")):
            return None
    return _inline(interp, " | ".join(stages), cwd)


def _compound(parts: list[Intent]) -> Intent | None:
    """Plusieurs operations dans une commande : lectures seules -> read_multi ; une execution et des lectures ->
    cette execution, lectures en parametre ; tout autre melange reste non traduit."""
    reads = [p for p in parts if p.op in _SHELL_READ_OPS]
    runs = [p for p in parts if p.op in RUN_LIKE_OPS]
    keys = sorted({p.key for p in reads})
    if len(reads) == len(parts):
        if len(keys) == 1:
            return parts[0]
        params = {"parts": keys}
        return Intent(OP_READ_MULTI, parts[0].target, params, "shell", f"{OP_READ_MULTI}:{N.canonical_json(keys)}")
    if len(runs) == 1 and len(reads) == len(parts) - 1:
        run = runs[0]
        return Intent(run.op, run.target, {**run.params, "reads": keys}, "shell",
                      f"{run.key}|reads:{N.canonical_json(keys)}")
    return None


def mcp_is_read(call: Call) -> bool:
    """Outil MCP range parmi les lectures. readOnlyHint false (rollout Codex) : jamais. Sinon un verbe de lecture dans le nom
    (`_MCP_READ_VERBS`), et, sans readOnlyHint, aucun verbe qui modifie avant le premier verbe de lecture du dernier segment
    du nom : `deploy_private_site_version` est une action, `get_run_status` et `job_efficiency` des lectures. Sauf un nom
    compose de lecture en fin de nom (`_MCP_READ_COMPOUNDS`) : `mcp_update_check` est une lecture.

    # ? readOnlyHint true ne suffit pas : il dit l'absence d'effet, pas un etat relisible (REPL `js`, `wait_for_job`).
    """
    hint = call.evidence.get("read_only_hint")
    if hint is False:
        return False
    tool = call.mcp_tool or ""
    if not _MCP_READ_VERBS.search(tool):
        return False
    if hint is True:
        return True
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", _CAMEL_RE.sub(" ", tool.rsplit(".", 1)[-1])) if w]
    for i, word in enumerate(words):
        if word in _MCP_WRITE_WORDS:
            needs_qualifier = _MCP_READ_COMPOUNDS.get(tuple(words[i:]))      # * nom compose de lecture en fin de nom ?
            return needs_qualifier is not None and (i > 0 or not needs_qualifier)
        if word in _MCP_READ_WORDS:
            return True
    return True


def derive(call: Call) -> Intent:
    """Intention d'un appel. Les outils natifs sont exacts ; le shell est traduit par liste blanche."""
    cat = call.category
    tkey = call.target_key or ""
    # * Meme forme que les chemins traduits du shell : sans le prefixe "path:<projet>::".
    path_key = tkey[len("path:"):].split("::", 1)[-1] if tkey.startswith("path:") else None
    if cat == S.CAT_SHELL:
        return _shell_intent(call)
    if cat == S.CAT_READ:
        params = {k: call.params[k] for k in ("offset", "limit", "pages") if k in call.params}
        return Intent(OP_READ, path_key, params, "tool", f"{OP_READ}:{path_key}:{N.canonical_json(params)}")
    if cat == S.CAT_SEARCH:
        params = {k: v for k, v in call.params.items() if k not in ("_fp",) and not k.startswith("_")}
        return Intent(OP_SEARCH, path_key, params, "tool", f"{OP_SEARCH}:{path_key}:{N.canonical_json(params)}")
    if cat == S.CAT_LIST:
        params = {k: v for k, v in call.params.items() if not k.startswith("_")}
        return Intent(OP_LIST, path_key, params, "tool", f"{OP_LIST}:{path_key}:{N.canonical_json(params)}")
    if cat in (S.CAT_EDIT, S.CAT_WRITE):
        op = OP_EDIT if cat == S.CAT_EDIT else OP_WRITE
        return Intent(op, path_key or call.target, {}, "tool", f"{op}:{path_key or call.target}:{call.params_key}")
    if cat == S.CAT_MCP:
        op = OP_MCP_READ if mcp_is_read(call) else OP_MCP
        return Intent(op, call.target, dict(call.params), "tool", f"{op}:{call.tool_name}:{tkey}:{call.params_key}")
    if cat == S.CAT_AGENT:
        return Intent(OP_AGENT, call.params.get("subagent_type"), {}, "tool", f"{OP_AGENT}:{call.key}")
    if cat == S.CAT_WEB:
        return Intent(OP_WEB, call.target, {}, "tool", f"{OP_WEB}:{call.target}:{call.params_key}")
    if cat == S.CAT_OTHER:
        return Intent(OP_OTHER, call.tool_name, {}, "tool", f"{OP_OTHER}:{call.tool_name}:{call.key}")
    return Intent(OP_UNKNOWN, call.target, {}, "tool", f"{OP_UNKNOWN}:{call.tool_name}:{tkey}:{call.params_key}")


def attach_intents(calls: list[Call], cfg: dict[str, Any] | None = None) -> None:
    for c in calls:
        it = derive(c)
        c.op, c.op_target, c.op_params, c.op_key, c.op_source = it.op, it.target, it.params, it.key, it.source
    reinterpret_exit_status(calls, cfg)


_NO_MATCH_HEADS = {"rg", "grep", "egrep", "fgrep", "ag", "ack", "findstr", "select-string", "sls"}
_REAL_ERROR_RE = re.compile(r"(?i)no such file|cannot find|cannot access|not found|introuvable|\berror\b|erreur|invalid|"
                            r"unrecognized|permission denied|is not recognized|regex parse|syntax")
_DIFF_PROBLEM_RE = re.compile(r"(?i)trailing whitespace|space before tab|conflict marker|new blank line at eof|indent with")
_EXIT_IN_SUMMARY_RE = re.compile(r"^\s*Exit code (\d+)\b")


MAX_SOURCE_LOOKUPS = 200


def source_read_order(src: Any) -> tuple[int, str, int]:
    """Cle de tri des relectures de source (`evidence.source_end`) : par fichier, puis par offset croissant.

    # * Les appels ne se ferment pas dans l'ordre du rollout (appels paralleles) : relus dans l'ordre des appels, un
    #   rollout compresse etait redecompresse depuis l'octet 0 a chaque offset en arriere (le curseur n'avance que vers
    #   l'avant). Constate le 2026-12-11 : 200 relectures dans un rollout de 647 Mo, 17 retours en arriere, 42 s au lieu
    #   de 5 s. Les sources inutilisables (rendues vides par read_call_source) passent a la fin."""
    if isinstance(src, dict) and src.get("file") and isinstance(src.get("offset"), int):
        return 0, str(src["file"]), int(src["offset"])
    return 1, "", 0


def read_source_of(call: Call, cfg: dict[str, Any] | None, key: bytes | None, cache: dict[str, Any] | None = None,
                   max_chars: int | None = None) -> tuple[str | None, bool]:
    """Texte du resultat d'un appel relu dans sa source (`evidence.source_end`), selon le client : bloc tool_result du
    transcript Claude Code (fil ou sous-agent), sinon element du rollout Codex. Rend `(texte, complet)`, ou
    `(None, False)` sans jamais lever. `max_chars` None : borne par defaut de chaque lecteur.

    # ! Constate le 2026-12-12 : seul `reinterpret_exit_status` choisissait le lecteur selon le client ; le detail des
    #   erreurs (`stats._recover_from_source`) cherchait un rollout Codex pour tout appel, et les echecs Claude Code
    #   dont la cause est au debut de la sortie restaient non classes (3cf06b60 : 3 causes relues sur 9).
    """
    src = call.evidence.get("source_end")
    bound = {} if max_chars is None else {"max_chars": max_chars}
    from agentwatch import CLIENT_CLAUDE_CODE
    if call.client == CLIENT_CLAUDE_CODE:
        from agentwatch.collector import transcripts as T
        return T.read_call_source(cfg, src, call.session_id, call.project_dir or call.cwd, call.call_id, key, cache,
                                  **bound)
    from agentwatch.collector import rollouts as R
    return R.read_call_source(cfg, src, key, cache, **bound)


def reinterpret_exit_status(calls: list[Call], cfg: dict[str, Any] | None = None) -> None:
    """Un code de sortie non nul n'est pas toujours un echec (a l'analyse, sur les appels shell).

    # * Constate sur une session Codex reelle (2026-09-19) : 25 des 179 "echecs" shell n'en etaient pas :
    #   `rg` sans correspondance (code 1, aucune sortie) et `git diff --no-index` (code 1 = les fichiers
    #   different, ce que le modele voulait voir). Compter ces cas gonflait les erreurs et pouvait fabriquer
    #   de fausses boucles d'erreurs. Tout autre texte d'erreur laisse l'echec en place.
    # ! Le resume d'erreur ne conserve que la FIN de la sortie : une vraie erreur affichee au debut n'y figure
    #   pas, et l'echec etait alors requalifie en succes a tort (12 fois sur 50 dans la session du 2026-09-20).
    #   Quand la source de l'appel est disponible, son debut est relu avant de requalifier quoi que ce soit.
    # * Trois temps : candidats et relectures choisis dans l'ordre des appels (meme borne), sources relues dans l'ordre
    #   du fichier (source_read_order), decisions appliquees dans l'ordre des appels. Meme resultat qu'appel par appel.
    """
    lookups = 0
    key = None
    cache: dict[str, Any] = {}
    if cfg:
        from agentwatch.collector import rollouts as R
        key = R.source_key(cfg)
    pending: list[tuple[Call, str, bool, bool]] = []      # * (appel, sens du code 1, sortie complete, source a relire)
    for c in calls:
        if c.category != S.CAT_SHELL or c.status != S.STATUS_ERROR:
            continue
        code = c.exit_code
        summary = c.error_summary or ""
        if code is None:
            m = _EXIT_IN_SUMMARY_RE.match(summary)      # * Claude Code : "Exit code 1" dans le message d'echec
            code = int(m.group(1)) if m else None
            summary = summary[m.end():] if m else summary
        if code != 1:
            continue
        heads = [str(h).lower() for h in (c.params.get("shell_heads") or [])]
        command = str(c.params.get("command") or c.target or "").lower()
        meaning = None
        if heads and heads[0] in _NO_MATCH_HEADS and not _REAL_ERROR_RE.search(summary):
            # ? `rg a; rg b` : la derniere recherche seule peut etre vide ; le compte n'est nul que sans aucune sortie.
            meaning = "code 1 d'une recherche = aucune correspondance (pour au moins un motif), pas un echec"
            if not summary.strip():
                c.evidence["result_count"] = 0
        elif heads[:1] == ["git"] and " diff" in f" {command}" and any(o in command for o in ("--no-index", "--exit-code", "--quiet")) \
                and not _DIFF_PROBLEM_RE.search(summary) and not _REAL_ERROR_RE.search(summary.replace("warning:", "")):
            meaning = "code 1 = differences trouvees (git diff), pas un echec"
        if meaning:
            # ! REGLE : l'absence d'erreur dans un EXTRAIT tronque ne requalifie jamais un echec en succes. Il faut
            #   avoir vu toute la sortie. A defaut, le cas reste indetermine : ni echec confirme, ni succes.
            full = c.error_summary or ""
            complete = len(full) < int(cfg.get("max_error_chars", 400)) if cfg else len(full) < 400
            reread = key is not None and not complete and lookups < MAX_SOURCE_LOOKUPS
            lookups += 1 if reread else 0
            pending.append((c, meaning, complete, reread))
    sources: dict[int, tuple[str | None, bool]] = {}
    for i in sorted((i for i, p in enumerate(pending) if p[3]),
                    key=lambda i: source_read_order(pending[i][0].evidence.get("source_end"))):
        # * Texte entier pour un transcript Claude Code (la sortie complete se juge en entier), debut borne d'un rollout.
        sources[i] = read_source_of(pending[i][0], cfg, key, cache)
    for i, (c, meaning, complete, reread) in enumerate(pending):
        head: str | None = None
        if reread:
            head, complete = sources[i]
        # * Formes d'erreur reconnues seulement (`rg:`, bloc PowerShell, exception Python, `fatal:`...). Un simple
        #   mot comme « Error » dans une ligne de code affichee par la recherche n'est pas une erreur : l'appel
        #   #1567 de la session du 2026-09-20 l'a montre.
        found = N.classify_error(head)["kind"] if head else "unclassified"
        if found != "unclassified":
            c.evidence["exit_status_meaning"] = (f"code 1 conserve comme echec : une erreur ({found}) figure au debut de la "
                                                 "sortie, hors du resume (relue dans la source)")
            c.evidence["status_basis"] = "error_found_in_source"
        elif not complete:
            c.status = S.STATUS_UNKNOWN
            c.evidence["exit_status_meaning"] = (
                "indetermine : la sortie est tronquee et aucune erreur n'y est reconnue. " + meaning
                + ", mais l'absence d'erreur dans un extrait ne le demontre pas")
            c.evidence["status_basis"] = "undetermined_truncated_output"
            c.error_signature = None
        else:
            c.status = S.STATUS_SUCCESS
            c.evidence["exit_status_meaning"] = meaning
            c.evidence["status_basis"] = "reinterpreted_exit_code"
            c.error_signature = None
