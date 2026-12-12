# Installation

AgentWatch est un programme Python (3.11 ou plus). Il lit en lecture seule les transcripts de Claude Code et les
rollouts de Codex, et peut aussi recevoir les evenements de leurs hooks. Il analyse ensuite les sessions sur la
machine.

## Prerequis

- Python 3.11+.
- Claude Code et/ou Codex. Versions verifiees : voir [compatibility.md](compatibility.md).
- Aucune dependance obligatoire. Extras optionnels :

| Extra | Contenu | Quand |
|---|---|---|
| `zstd` | `zstandard>=0.22` | Python 3.11 a 3.13 : lire les rollouts Codex `.jsonl.zst`. Python 3.14+ les lit nativement (`compression.zstd`). |
| `rich` | `rich>=13` | Rendu terminal enrichi, exports HTML et SVG du rapport. |
| `all` | les deux | |

- Node.js 20+ seulement pour la page Carte de la console.
- AgentWatch ne fait aucune connexion reseau, sauf le chat de la console quand vous envoyez un message.

## Lancer

Sans installation, depuis le depot :

```bash
python -m agentwatch
```

Avec installation dans l'interpreteur courant :

```bash
python -m pip install -e .            # ou ".[zstd]", ".[rich]", ".[all]"
agentwatch
```

`agentwatch` sans argument = `agentwatch start` : collecteur continu + console sur `http://127.0.0.1:5330`, puis
navigateur. Au premier lancement, le collecteur lit tout l'historique en arriere-plan (environ 4 a 5 min mesurees
pour 251 rollouts et 1 000 transcripts) ; la page Sante montre l'avancement. Ctrl+C, ou `agentwatch stop` depuis un
autre terminal, arrete proprement. Voir
[console.md](console.md).

Collecteur seul, sans console :

```bash
agentwatch collect              # continu, au premier plan (Ctrl+C)
agentwatch collect --once       # un passage
agentwatch collect --backfill   # tout l'historique maintenant, avec progression
```

Un seul collecteur par dossier de donnees : un second sort avec le code 3 sans rien lire.

## Diagnostic

```bash
agentwatch doctor
```

`doctor` ne cree rien. Il affiche :

- Python, dossier de donnees, config et ses avertissements, cle HMAC locale, point d'entree des hooks, Rich ;
- stockage (sessions, fichiers) et incidents supprimes par rotation (`max_diagnostics_files`) ;
- rollouts Codex `.jsonl.zst` : lisibles ou ILLISIBLES, avec la raison et le remede ;
- etat du collecteur (tableau ci-dessous) ;
- incidents de collecte recents par type (pertes comptees), et a part les sessions fantomes retirees (rien de
  perdu) ;
- sessions importees par une version precedente des lecteurs, a relire avec `agentwatch reimport` (une ligne, absente
  sinon ; les commandes d'analyse l'ecrivent aussi), et sessions gardees telles quelles par `reimport` ;
- par client : version, hooks par portee (complets, partiels, d'une version precedente, absents), hooks en
  arriere-plan, groupes de hooks etrangers preserves ;
- sante de la collecte par client (voir plus bas).

Pour Codex, `doctor --codex-trust` demande a Codex (`codex app-server`, methode `hooks/list`, sans appel au modele)
si chaque hook AgentWatch est approuve. Cette sonde lance un processus Codex : jamais par defaut, et jamais si aucun
hook AgentWatch n'est installe. `health.codex_trust_probe: true` l'active en permanence.

**Etats du collecteur**

| Etat | Sens | Que faire |
|---|---|---|
| `running` | Verrou tenu, battement recent. | Rien. |
| `follow` | Ancien suivi des rollouts Codex seul (`import-rollouts --follow`) : les transcripts Claude ne sont pas lus. | `agentwatch import-rollouts --stop-follow`, puis `agentwatch start`. |
| `stalled` | Verrou tenu, mais aucun passage recent. | Lire `<home>/logs/collector.log`, puis relancer. |
| `busy` | Un import ponctuel (avant un rapport) ou un collecteur qui demarre tient le verrou. | Attendre. |
| `stopped` | Arrete ; la raison est consignee. | `agentwatch start`. |
| `never` | Jamais lance avec ce dossier. | `agentwatch start`. |

## Sante de la collecte

Une ligne par client, dans `doctor`, la page Sante et l'en-tete des rapports. Elle compare l'heure du dernier
evenement recu (heure d'evenement, jamais la date des fichiers du store) a l'activite des journaux du client (seules
leurs dates sont lues, jamais leur contenu).

| Etat | Badge console | Codes | Sens |
|---|---|---|---|
| `ok` | Collecte a jour | `ok`, `no_activity` | Les evenements arrivent, ou le client n'a rien ecrit. |
| `stale` | En retard | `never_received`, `silent_since_activity` | Le client a ete actif mais aucun evenement depuis plus de `health.silence_minutes` (30). Collecte probablement cassee. |
| `partial` | Partielle | `outside_hook_scope` | Hooks Claude installes pour un seul projet et transcripts non lus : l'activite des autres projets n'est pas collectee. Ce n'est pas une panne. |
| `off` | Desactivee | `not_collected` | Ni hooks ni lecture des journaux pour ce client. |

Chaque ligne porte aussi `detail_fr`, `fix_fr` (la correction, en general `agentwatch start`), `activity_iso` et
`origins` (dernier evenement par origine : hooks, transcripts, rollouts).

Avertissements supplementaires de `doctor` et des rapports : interpreteur des hooks disparu (`interpreter_missing`),
depot deplace, entrees retirees, `disableAllHooks`, hooks d'une version precedente (`hooks_outdated`).

## Hooks optionnels

La lecture des transcripts et des rollouts suffit. Les hooks ajoutent des evenements absents des journaux :
notifications, demandes et refus de permission (Claude Code).

### Installer

`configure` ne modifie rien par defaut : il affiche le diff du fichier vise.

```bash
agentwatch configure --client claude-code             # dry-run
agentwatch configure --client claude-code --apply     # ecrit, avec sauvegarde <fichier>.bak-agentwatch-<horodatage>
agentwatch configure --client codex --apply
```

| Client | `--scope user` (defaut) | `--scope project` | `--scope local` |
|---|---|---|---|
| claude-code | `~/.claude/settings.json` | `<projet>/.claude/settings.json` | `<projet>/.claude/settings.local.json` |
| codex | `~/.codex/hooks.json` | `<projet>/.codex/hooks.json` | non disponible |

- `--project-dir <chemin>` pour les portees de projet. Chemins avec espaces et accents supportes (forme "exec" cote
  Claude Code, guillemets simples PowerShell cote Codex).
- Idempotent : relancer `--apply` remplace uniquement les entrees AgentWatch (reconnues par le chemin
  `agentwatch/hook_entry.py`), sans toucher aux autres hooks ni aux autres reglages.
- Les hooks appellent directement `agentwatch/hook_entry.py` avec le chemin absolu de l'interpreteur choisi. Deplacer
  le depot ou changer d'interpreteur impose de relancer `configure`.
- Sous Windows, l'interpreteur par defaut est `pythonw.exe` (a cote du `python.exe` courant) : meme cout (~39 ms
  mesures), sans fenetre console a chaque hook. `--python <chemin>` pour en forcer un autre ; `--posix-python`
  (defaut `python3`) pour le champ POSIX de Codex.

Evenements Claude Code installes : PreToolUse, PostToolUse, PostToolUseFailure, SessionStart, SessionEnd,
UserPromptSubmit, Stop, PreCompact, PostCompact, SubagentStart, SubagentStop, Notification, PermissionRequest,
PermissionDenied. PermissionDenied n'est installe que pour Claude Code 2.1.88+. Une installation anterieure sans
Notification, PermissionRequest et PermissionDenied reste complete pour les appels, mais `doctor` la dit "d'une version
precedente" : relancer `configure --apply`.

Evenements Codex installes : PreToolUse, PostToolUse, SessionStart, SessionEnd, UserPromptSubmit, Stop, Interrupt,
PreCompact, PostCompact, SubagentStart, SubagentStop.

### Hooks Claude Code en arriere-plan

Par defaut, les hooks Claude Code sont en arriere-plan (`"async": true`) : Claude Code lance le hook et continue sans
l'attendre. Chaque appel d'outil ne paie plus deux hooks bloquants (environ 0,1 a 0,4 s selon la charge). L'heure
relevee reste celle de l'evenement. La duree d'un appel vient de toute facon du client (`duration_ms`).

**Exception : Stop et SessionEnd restent bloquants.** En mode non interactif (`claude -p`), Claude Code tue a la
fermeture les hooks d'arriere-plan encore actifs (comportement documente). Ces deux evenements terminent une execution
et seraient perdus.

- `timeout` (10 s) n'est pas applique par Claude Code aux hooks d'arriere-plan : `hook_entry.py` arme son propre
  chien de garde, qui termine le processus apres 60 s quoi qu'il arrive.
- `--blocking-hooks` installe tous les hooks en mode bloquant (ancien comportement).
- Hooks et transcripts ensemble : rien n'est compte deux fois. Un debut ou une fin d'appel que les hooks n'ont pas
  encore ecrit est retenu `transcripts.hook_grace_s` (30 s), puis ecrit depuis le transcript seulement si le hook ne
  l'a toujours pas fourni.

### Codex : approbation obligatoire

Codex n'execute un hook non gere qu'apres approbation : ouvrez Codex et utilisez `/hooks` pour approuver l'entree
AgentWatch. Sans cela, le hook est ignore en silence. Un changement de chemin ou de version d'AgentWatch modifie
l'empreinte de la definition et redemande l'approbation.

## Retention (`prune`)

`prune` n'est jamais automatique.

```bash
agentwatch prune --dry-run           # liste ce qui serait supprime, ne supprime rien
agentwatch prune --days 90           # supprime
```

- Une session est supprimee si son dernier evenement (heure d'evenement, jamais la date des fichiers) est plus ancien
  que `--days` (defaut `retention_days` = 30).
- Une session sans aucune heure, ou dont un fichier est illisible, est gardee.
- Ses dossiers `spool/` et `segments/` sont supprimes. Elle quitte la console au rescan suivant.
- Sortie : une ligne de bilan, puis `client/session : dernier evenement <date>`, la plus ancienne d'abord.
- `--dry-run` liste exactement ce qu'un passage reel supprimerait.

Attention : sur un vrai historique, une retention de 30 jours supprime la plupart des sessions. Lancez toujours
`--dry-run` d'abord et augmentez `retention_days` (ou `--days`) si besoin.

## Mise a jour d'un store (`reimport`)

Une mise a jour d'AgentWatch peut corriger la lecture des rollouts Codex et des transcripts Claude Code. La lecture
incrementale ne relit pas un fichier deja lu : ses anciens evenements gardent leurs identifiants et restent faux
(echecs d'exec Codex absents, reprises Claude comptees dans la mauvaise session, liens de sous-agents, champs de
signalement). L'etat de chaque fichier porte la version du lecteur qui l'a lu ; un store qui contient des fichiers
d'une version precedente est signale par une ligne dans `doctor`, et sur la sortie d'erreur de `sessions`, `report`,
`trends`, `mcp`, `proposals` et `compare` avant tout calcul long. Leurs sorties JSON portent alors `stale_sessions`
(`{"codex": 57}` : sessions par client dont les chiffres changeront apres `reimport`) ; dans `sessions --json`, la
ligne de chacune de ces sessions porte `"stale": true` et n'est pas gardee dans `index/session-rows.json`.

```bash
agentwatch stop                      # le collecteur ne doit pas tourner
agentwatch reimport --dry-run        # liste ce qui serait relu, ne change rien
agentwatch reimport                  # relit tout ce qui est a relire
agentwatch reimport --client codex --session 019a0b05   # une partie seulement
```

- Ne sont deplaces que les segments d'IMPORT de chaque session (`-rollout`, `-transcript`), sous
  `<home>/import/retired-sessions/reimport/<client>/<session>-<numero>/` (numero fixe, donne a la marque), avec les
  etats de lecture des transcripts Claude Code (sous-dossier `states`). Rien n'est supprime. Les segments des hooks
  restent en place. L'etat des fichiers de la session est remis a zero (l'etat d'avant est garde jusqu'a la fin de la
  relecture) et ses fichiers sont relus depuis le debut. Le deplacement a lieu avant la lecture du premier fichier de
  la session, marque ou non (un sous-agent ne depuis la marque compris) ; les groupes de reprises Claude Code sont
  deplaces d'un coup.
- Une session n'est relue que si tous ses fichiers sources existent et sont lisibles ; sinon ses donnees actuelles
  sont gardees et elle est comptee (`garde(e)s telle(s) quelle(s)`, et dans `doctor`). Un fichier oublie (efface par
  Claude Code ou Codex apres sa lecture) compte comme absent, meme s'il avait ete lu par une version precedente
  d'AgentWatch qui n'en gardait pas trace (le plan lit alors les sources des segments). Les groupes de reprises Claude
  Code sont relus ensemble.
- Dossier source absent en entier (disque non monte, HOME, CODEX_HOME ou dossier configure errone, store copie depuis
  une autre machine) : rien n'est relu et rien n'est garde, `reimport` le dit (`dossier des rollouts absent`,
  `dossier des transcripts absent`) et les sessions restent annoncees comme a relire. Une fois le dossier revenu,
  relancer `reimport`.
- Fichier efface APRES la marque (relecture interrompue, puis nettoyage du client), ou rollout encore a relire devenu
  illisible ici (Codex l'a compresse en `.jsonl.zst` et ni `compression.zstd` ni le paquet zstandard ne sont
  disponibles) : la relecture est ANNULEE. Les segments deja relus vont sous `<session>-<numero>-relecture` (jamais
  supprimes), les anciens segments et etats reviennent, la session redevient ce qu'elle etait et elle est comptee
  comme gardee. Le collecteur le fait aussi. `reimport` relit l'etat juste avant de marquer les transcripts Claude
  Code (apres la phase Codex, qui peut durer) : un transcript efface entre le plan et la marque garde son groupe tel
  quel, jamais relu sans lui.
- Interruption (Ctrl+C, arret, coupure de courant) a n'importe quelle etape : relancer `reimport`, ou le collecteur,
  reprend la ou elle s'est arretee. Le deplacement est fait une fois par session, dans son dossier fixe, et
  enregistre aussitot : les segments de la relecture ne sont jamais deplaces a leur tour, et un deplacement coupe se
  termine dans le meme dossier. Une annulation coupee reprend a son etape.
- Le plan (`--dry-run` compris) lit une fois les segments d'import Claude Code des sessions a relire (sources des
  evenements, pour reperer un fichier oublie) et garde ce qu'il y a trouve par segment dans
  `import/reimport-sources.json` (simple cache, supprimable) : `reimport` apres `--dry-run` ne les relit pas.
- Duree : celle d'un premier import (environ 15 min pour 1 Go de store sur un Raspberry Pi). Espace : les anciens
  segments gardes doublent a peu pres la place des segments d'import, jusqu'a ce que vous supprimiez
  `import/retired-sessions` vous-meme.
- La console relit les sessions relues (marqueur `_reimport.json` dans leur dossier de segments).

## Dossier de donnees

Par defaut `~/.agentwatch` (`C:\Users\<vous>\.agentwatch` sous Windows), ou `AGENTWATCH_HOME`, ou `--home`. Le chemin
est fige dans la commande des hooks au moment de `configure`. Evitez un dossier sous AppData : une application de
bureau empaquetee (MSIX) y redirige ses ecritures (`doctor` le signale).

```
~/.agentwatch/
  config.json                    reglages (voir examples/config/agentwatch.config.example.json)
  keys/hmac.key                  cle locale des empreintes (ne pas partager)
  spool/<client>/<session>/<ns sur 20 chiffres>-<pid>-<alea>[-<origine>].json
                                 un fichier par evenement ; origine : t transcript, r rollout, i import, rien = hook
  segments/<client>/<session>/segment-*.jsonl
                                 evenements compactes ; segments d'import suffixes (-transcript, -rollout...) ;
                                 _index.json par dossier (heures d'evenement)
  index/sessions.json            cache des heures d'evenement par session (supprimable, reconstruit)
  index/session-rows.json        cache des lignes de `agentwatch sessions` (supprimable, reconstruit ; ligne recalculee
                                 si les fichiers de la session changent, `reimport` compris, et toutes apres un
                                 changement du code ou d'un reglage qu'une ligne lit : case_insensitive_paths,
                                 max_error_chars, dossiers des rollouts Codex et des transcripts Claude)
  index/derived/<client>/<session>.json
                                 resultats gardes par session pour proposals, mcp et trends (supprimable, reconstruit ;
                                 recalcules si la session, le code, la configuration, le dossier des rollouts Codex ou
                                 des transcripts Claude change). Ce qui est relu dans un rollout ou un transcript
                                 (statut de sortie d'une commande) reste celui du premier calcul : supprimer
                                 index/derived force la relecture
  segments/<client>/<session>/_reimport.json
                                 session relue par `reimport` (segments deplaces, date) ; lu par la console
  import/codex-rollouts.json     etat de lecture des rollouts (positions, compteurs, version du lecteur, fichiers
                                 endommages)
  import/claude-transcripts.json et import/claude-transcripts/<sha>.json
                                 etat de lecture des transcripts
  import/readers.json            sessions lues par une version precedente des lecteurs, par client (supprimable,
                                 recalcule)
  import/reimport-sources.json   sources des evenements des segments lus par le plan de `reimport` (supprimable,
                                 recalcule)
  import/retired-sessions/       segments mis de cote, jamais supprimes : codex/<session> (sessions fantomes des
                                 pages), reimport/<client>/<session>-<ns> (anciens segments d'import)
  import/collector.json          battement du collecteur (porte aussi les cles de l'ancien follow.json)
  import/follow.lock             verrou du collecteur (un seul a la fois)
  import/follow.holder.json      qui tient le verrou : pid, collecteur / suivi Codex / import ponctuel, depuis quand
  import/history.json            date de la premiere lecture complete de l'historique (avis de premier lancement)
  import/follow.stop             demande d'arret ecrite par `agentwatch stop` ou --stop-follow
  logs/collector.log             journal du collecteur (une meme erreur au plus toutes les 10 min)
  console/console.sqlite3        base de la console
  console/console.json           processus et port de la console en marche (retire a l'arret)
  console/projects/<cle>/map     etat de la carte AgentTrail d'un projet
  exports/                       rapports, exports inspect, brouillons proposals (exports/proposals/)
  diagnostics/*.json             incidents de collecte, en rotation ; _dropped.json compte les supprimes
  install/<client>.json          version du client relevee lors de configure
  feedback.json                  vos marques pertinent / faux positif
```

Rien n'est jamais ecrit dans les projets observes, ni dans `~/.claude` ou `~/.codex`, sauf les entrees de hooks quand
vous lancez `configure --apply`, et leur retrait par `uninstall --apply`.

## Reglages (config.json)

Les valeurs absentes prennent leur defaut. Seule `AGENTWATCH_HOME` est lue dans l'environnement.

**Collecte et stockage**

| Cle | Defaut | Effet |
|---|---|---|
| `max_stdin_bytes` | 8 Mio | Lecture bornee du payload d'un hook. |
| `max_event_bytes` | 256 Kio | Taille maximale d'un evenement stocke. |
| `max_command_chars` / `max_error_chars` | 2000 / 400 | Bornes des textes conserves (masques). |
| `max_result_paths` | 200 | Chemins retenus d'un resultat de recherche ou de listage. |
| `max_session_events` | 20000 | Quota par session (verifie par echantillonnage). |
| `max_diagnostics_files` | 1000 | Rotation des incidents : les plus anciens sont supprimes et comptes dans `diagnostics/_dropped.json`. |
| `retention_days` | 30 | Defaut de `prune`. |
| `auto_compact_threshold` | 200 | A la lecture, fusion du spool en segment au-dela de N fichiers (0 = jamais). |
| `mask_home_dir` | true | Remplace le dossier utilisateur par `~`. |
| `detailed_excerpts` / `detailed_excerpt_chars` | false / 240 | Extraits bornes de sortie (a activer explicitement). |
| `store_tool_descriptions` | false | Descriptions libres des appels. |
| `mcp_param_allowlist` / `mcp_param_value_max_chars` | liste / 300 | Parametres MCP gardes en clair ; les autres : cle + empreinte. |
| `case_insensitive_paths` | true sous Windows, false ailleurs | Comparaison des chemins (absent de l'exemple : depend de la plateforme). |
| `error_trailer_patterns` | null | Lignes de fin de sortie retirees avant de lire un diagnostic (null = motifs par defaut). |

**`collector`** (`agentwatch start`, `agentwatch collect`)

| Cle | Defaut | Effet |
|---|---|---|
| `sources` | `["codex","claude","spool"]` | Sources lues : rollouts, transcripts, compaction du spool. |
| `idle_interval_s` | 10 | Intervalle maximal entre deux passages quand rien n'arrive. Une veille legere relance un passage des qu'un fichier bouge : le direct reste sous 3 s. |
| `pass_budget_s` | 0.75 | Duree d'un passage : apres elle, aucun nouveau fichier n'est commence. |
| `chunk_bytes` | 16 Mio | Taille des tranches de lecture (memoire bornee). |
| `spool_idle_s` | 300 | Session de hooks inactive depuis 5 min : spool compacte en segment. |
| `spool_max_files` | 2000 | Ou au-dela de ce nombre de fichiers. |
| `spool_check_s` | 60 | Periode de verification du spool. |
| `background_priority` | true | Priorite reduite du collecteur. |

**`transcripts`** (Claude Code)

| Cle | Defaut | Effet |
|---|---|---|
| `auto_import` | true | Rattrapage avant `sessions`, `report`, `trends`, `compare` (sauf si le collecteur tourne). |
| `days` | 7 | Ce rattrapage ne lit un transcript jamais vu que s'il a change dans ces N jours. Le collecteur lit tout. |
| `claude_projects_dir` | null | Defaut `~/.claude/projects`. |
| `max_line_bytes` | 64 Mio | Garde-fou par ligne : une ligne plus longue est sautee. |
| `request_idle_s` | 600 | La derniere requete d'un fichier est close apres cette inactivite. |
| `max_segments` | 30 | Segments d'import par session au-dela desquels ils sont fusionnes. |
| `index_save_s` | 10 | Ecriture de l'index de lecture au plus toutes les N s pendant le suivi. |
| `hook_grace_s` | 30 | Delai laisse a un hook en retard avant d'ecrire l'appel lu dans le transcript. |
| `session_usage_s` | 60 | Total de tokens d'une session active reecrit au plus toutes les N s. |

`transcripts.max_bytes` est retire.

**`rollouts`** (Codex)

| Cle | Defaut | Effet |
|---|---|---|
| `auto_import` | true | Rattrapage avant les commandes (sauf si le collecteur tourne). |
| `days` | 7 | Ce rattrapage ne lit un rollout jamais vu que s'il a change dans ces N jours. Le collecteur lit tout. |
| `background_priority` | true | Priorite reduite. |
| `max_segments` | 30 | Fusion des segments d'import au-dela. |
| `max_bytes_per_run` | 0 | Octets lus par fichier et par passage (0 = sans borne). |

**`health`**

| Cle | Defaut | Effet |
|---|---|---|
| `enabled` | true | Sante de la collecte. |
| `silence_minutes` | 30 | Silence tolere entre l'activite du client et le dernier evenement recu. |
| `codex_sessions_dir` | null | Defaut `~/.codex/sessions`. |
| `codex_days` | 30 | Rollouts regardes pour dater l'activite Codex (un fil repris ecrit dans son rollout d'origine). |
| `codex_trust_probe` | absent | `true` : `doctor` interroge Codex sur l'approbation des hooks. |

**`console`** (valeur invalide : defaut utilise, avertissement sur la page Sante)

| Cle | Defaut | Effet |
|---|---|---|
| `live_window_s` | 600 | Session "en direct" si un evenement est plus recent. |
| `settle_s` | 2.0 | Session inactive analysee quand sa lecture n'a pas bouge depuis ce delai. |
| `intervals_s` | `[2,10,30]` | Intervalle minimal entre deux analyses d'une session vivante, par taille. |
| `size_thresholds` | `[2000,10000]` | Bornes des tailles (en appels). |
| `retry_base_s` / `retry_max_s` | 5 / 600 | Nouvel essai apres une erreur d'analyse. |
| `focus_s` | 60 | Priorite de la session ouverte dans l'interface. |
| `analysis_event_limit` | 50000 | Derniers evenements d'appel analyses par session (minimum 100 ; marqueurs et releves de tokens tous gardes). L'ancienne cle `console_analysis_event_limit` (premier niveau) est encore lue tant que `console.analysis_event_limit` n'est pas ecrite. |

**`report`**

| Cle | Defaut | Effet |
|---|---|---|
| `ranking` | `"recoverable"` | Ordre des signalements : gain estime (`recoverable`) ou solidite de la preuve (`confidence`). `report --rank` le remplace. |
| `max_top_findings` / `max_listed_per_rule` | 3 / 15 | Signalements detailles en tete ; secondaires listes par regle dans le Markdown (tous sont dans le JSON). |
| `tokens.top_outputs` / `tokens.max_rebuilds` | 15 / 50 | Sorties les plus relues, reconstructions du cache listees. |
| `mcp.slow_p95_ms` / `mcp.slow_min_calls` | 30000 / 5 | Conseil "appels lents" : p95 au-dela, sur au moins N appels. |
| `mcp.min_errors` / `mcp.min_error_share` | 3 / 0.1 | Conseil "contrat d'erreur" : au moins N echecs et cette part des appels. |
| `mcp.heavy_definition_tokens` / `mcp.max_used_share` | 2000 / 0.25 | Conseil "definitions lourdes" : definitions estimees au-dela, et au plus cette part des outils charges utilisee. |
| `mcp.max_advice` / `mcp.top_tools` | 50 / 25 | Bornes des listes. |
| `timing.idle_gap_s` / `timing.max_idle_gaps` | 60 / 20 | Pauses listees au-dela de N s, au plus N pauses. |
| `timing.longest_calls` / `timing.top_tools` | 10 / 10 | Bornes des listes de la section temps. |
| `context.*`, `exchanges.*` | voir config.py | Sections "Contexte" et "Entre agents". |

**`trends`** : `days` 7 (0 = tout), `min_sessions` 2, `max_top` 5, `max_examples` 8.

**`proposals`** (`agentwatch proposals`, page Repetitions)

| Cle | Defaut | Effet |
|---|---|---|
| `min_sessions` | 3 | Sessions distinctes minimum par motif. |
| `max_len` | 4 | Longueur maximale d'une suite d'appels. |
| `max_sequences` / `max_chains` / `max_commands` / `max_paragraphs` / `max_delegations` | 80 / 40 / 30 / 30 / 20 | Entrees gardees par session et par type. |
| `min_command_chars` / `guidance_min_chars` | 80 / 80 | Longueur minimale d'une commande ou d'une consigne retenue. |
| `long_text_chars` | 4000 | Au-dela, une consigne redonnee est vue comme un document de reference (skill plutot que regle). |
| `similarity` | 0.6 | Similarite MinHash pour regrouper des consignes proches. |
| `dominance` | 0.8 | Une sous-suite presque aussi frequente que sa suite longue est retiree. |
| `max_patterns` / `top` | 50 / 10 | Motifs gardes, motifs detailles. |

**`detectors`** : seuils de chaque regle, dont `mcp_usage` (regle H) et `repeated_calls.max_cooldown_s` (600,
plancher 1 s). Voir [detectors.md](detectors.md).

**`replacements`** : catalogue local de capacites. Voir [replacements.md](replacements.md).

## Commandes

`agentwatch` = `python -m agentwatch` depuis le depot. Option globale `--home`.

| Commande | Role |
|---|---|
| `start [--port N] [--no-browser] [--no-collector]` | Collecteur + console + navigateur (commande par defaut). |
| `console` | Ancien nom de `start`. |
| `collect [--once \| --backfill]` | Collecteur seul, au premier plan. |
| `doctor [--codex-trust]` | Diagnostic. |
| `configure --client X [--scope S] [--project-dir D] [--apply] [--blocking-hooks] [--python P]` | Installer les hooks (dry-run par defaut). |
| `uninstall --client X [--scope S] [--apply]` | Retirer les seules entrees AgentWatch. |
| `sessions [--client X] [--json]` | Lister les sessions. |
| `report --session ID \| --latest [--client X] [--format F] [--rank R] [--out F]` | Rapport d'une session. Formats : `auto` (Rich en terminal si installe, sinon Markdown), `markdown`, `json` (1.2), `json-refs` (2.0), `rich`, `html`, `svg`. `--day AAAA-MM-JJ` ou `--since T --until T` pour une tranche. |
| `mcp [--days 30] [--client] [--project] [--session] [--format markdown\|json] [--out]` | Serveurs MCP sur plusieurs sessions (`--days 0` = toutes). |
| `proposals [--days 0] [--client] [--project] [--min-sessions N] [--format] [--out] [--draft RANG\|CLE] [--draft-dir D]` | Taches repetitives a outiller. `--draft` ecrit un brouillon dans un dossier neuf (`-2`, `-3`... jamais d'ecrasement), sous `<home>/exports/proposals` par defaut. |
| `trends [--days N] [--client] [--project] [--min-sessions N] [--import-transcripts] [--format] [--out]` | Motifs recurrents par motif, projet, client et session. |
| `compare --at T \| --at agents-md:<empreinte> \| --list-agents-md` | Comparaison avant / apres autour d'un instant ou d'une version d'`AGENTS.md`. |
| `compare --save-reference F --since T --until T` / `--reference F --since T` | Enregistrer une reference, puis comparer une periode a elle (IC 95 %). |
| `inspect --session ID [--client codex\|claude-code] [...]` | Export detaille relu dans les journaux natifs (texte en clair masque, a relire avant partage). Voir [run-inspection.md](run-inspection.md). |
| `claude-context --session S [--session S2] --out F` | Fenetres de contexte et compactions Claude. Voir [claude-context.md](claude-context.md). |
| `import-transcripts --all \| --session ID \| --latest` | Transcripts Claude Code : `--all` incremental (sessions sans hooks comprises) ; `--session`, `--latest` : relecture complete. |
| `import-rollouts [--days N \| --all] [--thread T]` | Rollouts Codex, incremental. |
| `import-rollouts --stop-follow [--reason TEXTE]` | Demander au collecteur (ou a l'ancien suivi) de s'arreter ; attend qu'il ait rendu le verrou (code 4 s'il tourne encore apres 90 s). |
| `import-rollouts --follow [--interval S]` | Ancien suivi des seuls rollouts Codex. Preferer `start` ou `collect`. |
| `reimport [--client X] [--session ID] [--dry-run]` | Relire les sessions lues par une version precedente des lecteurs (voir plus haut). |
| `prune [--days N] [--dry-run]` | Retention, toujours manuelle. |
| `feedback --finding ID --mark relevant\|false-positive\|clear [--note]` | Marquer un signalement. |
| `compact [--session ID]` | Fusionner le spool en segments. |
| `replay --client X <fichiers>` | Reanalyser des payloads enregistres (rien n'est execute). |
| `self-test [--runs N]` / `bench [--runs N]` | Scenarios synthetiques ; mesure de la surcharge du hook. |
| `import-usage <fichier.jsonl>` | Importer des releves d'usage (format dans [events.md](events.md)). |
| `agenttrail --project-dir D [--follow]` | Relais vers AgentTrail Map. Voir [agenttrail.md](agenttrail.md). |
| `ingest --client X` | Commande interne des hooks. |

Avant `sessions`, `report`, `trends` et `compare`, la CLI rattrape les rollouts et transcripts nouveaux ou modifies
(`rollouts.auto_import`, `transcripts.auto_import`), sauf si le collecteur tourne deja.

**Lancer AgentWatch a l'ouverture de session Windows.** Un raccourci du dossier Demarrage (`shell:startup`) vers
`pythonw.exe -m agentwatch start --no-browser`, dossier de travail = le depot : collecteur et console en arriere-plan,
sans fenetre ni droits d'administrateur, et sans doublon grace au verrou ; la console reste a l'adresse
`http://127.0.0.1:5330`. `pythonw.exe -m agentwatch collect` lance le collecteur seul. Arret : `agentwatch stop`. Le
retirer : supprimer le raccourci.

## Affichage enrichi (optionnel)

```bash
python -m pip install -e ".[rich]"
```

Rich doit etre installe pour l'interpreteur qui lance AgentWatch : utilisez toujours `python -m pip` avec le meme
`python`. `--format rich` sans Rich affiche la commande d'installation exacte. Lancez cette installation depuis votre
terminal, pas depuis un agent : une application de bureau empaquetee (Claude sous Windows) redirige ses ecritures
AppData vers un dossier prive.

Pour ecrire un rapport, preferez `--out rapport.json` a `>` : `--out` ecrit toujours de l'UTF-8, alors que Windows
PowerShell 5.1 reencode `>` en UTF-16. Les fichiers `rapport*` a la racine du depot sont ignores par git.

## Desinstallation

1. Retirer les hooks, s'il y en a (seules les entrees AgentWatch sont retirees ; vos autres modifications restent ;
   les sauvegardes `.bak-agentwatch-*` restent disponibles) :

   ```bash
   agentwatch uninstall --client claude-code --apply
   agentwatch uninstall --client codex --apply
   ```

2. Arreter la console et le collecteur : `agentwatch stop` (ou Ctrl+C dans leur fenetre). Supprimer le
   raccourci du dossier Demarrage s'il existe.
3. Retirer la commande : `python -m pip uninstall agentwatch`.
4. Supprimer les donnees si vous le souhaitez : le dossier `~/.agentwatch` (tout l'historique, la console, les
   exports et la cle HMAC). Les anciens dossiers `<projet>/.agentwatch/` et `~/.agentwatch-console` de la console par
   projet peuvent aussi etre supprimes.

AgentWatch n'ecrit rien d'autre dans `~/.claude` ni `~/.codex`.

## Plateformes

- Windows 11 / PowerShell : verifie (voir [compatibility.md](compatibility.md)).
- WSL / Linux / macOS : le code n'utilise que des API portables, mais n'a pas ete execute sur ces systemes dans cette
  version.
