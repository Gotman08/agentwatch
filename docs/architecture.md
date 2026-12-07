# Architecture

```
 transcripts Claude Code        rollouts Codex (.jsonl, .jsonl.zst)      hooks (optionnels)
 ~/.claude/projects/...         ~/.codex/sessions/...                     stdin JSON
        │ lecture seule                │ lecture seule                        │
        ▼                              ▼                                      ▼
 collector/claude_reader.py     collector/rollouts.py + rollout_io.py   agentwatch/hook_entry.py
 collector/transcripts.py              │                               collector/ingest.py
        │                              │                               (borne, adaptateur,
        └──────────┬───────────────────┘                                masquage, exit 0)
                   │  collector/daemon.py : collecteur unifie                 │
                   │  (`agentwatch start` / `collect`), un seul a la fois     ▼
                   │                                <home>/spool/<client>/<session>/<ns>-<pid>-<rand>.json
                   │  un segment par session            │  (un fichier par evenement, ecriture atomique)
                   │  et par passage                    │  compaction (collecteur, ou a la lecture)
                   ▼                                    ▼
        <home>/segments/<client>/<session>/segment-<...>.jsonl + _index.json
        <home>/index/sessions.json (heures d'evenement par session)
                   │
       ┌───────────┴──────────────────────────────┐
       ▼                                          ▼
 core/session.py + core/correlate.py        console/ingest.py (lecture seule du store)
 (dedoublonnage, tri, appariement)          -> <home>/console/console.sqlite3
       │                                          │  console/worker.py : analyse par session
       ▼                                          │  console/aggregates.py : vues multi-sessions
 detectors/ (A a H) ──▶ reports/                  ▼
 (Markdown, JSON, trends, mcp, proposals)   console/server.py (127.0.0.1:5330) : pages, API JSON, SSE, chat
```

Deux chemins d'entree, une seule forme d'evenement. Le collecteur lit les journaux natifs des
clients (transcripts Claude Code, rollouts Codex) et ecrit directement, par lot, un segment par
session et par passage (`EventStore.write_import_events`, segments suffixes `-transcript` ou
`-rollout`). Les evenements des transcripts passent par le meme adaptateur et le meme masquage
que ceux des hooks. Les hooks sont optionnels : ils ecrivent un fichier par evenement dans le
spool. Une session deja suivie par les hooks n'est pas doublee : le transcript n'ajoute que ce
que les hooks n'ont pas ecrit (usage, inventaire du contexte, messages, appels manquants).
L'analyse, les rapports et la console ne lisent que le store, jamais les dossiers des clients
(sauf relecture explicite d'une sortie, voir [privacy.md](privacy.md)).

## Sous-systemes

### Collecte

| Module | Role | Chemin chaud ? |
|---|---|---|
| `agentwatch/hook_entry.py` | point d'entree autonome des hooks (ajoute la racine a `sys.path`) ; chien de garde de 60 s ; un echec avant l'ingestion (import casse, depot en cours de mise a jour) laisse un incident `hook_crash` au lieu d'une perte silencieuse | oui |
| `collector/ingest.py` | lire stdin (borne), decoder, appeler l'adaptateur, masquer, ecrire | oui |
| `collector/salvage.py` | payload coupe par `max_stdin_bytes` : ce qui reste lisible au debut et a la fin du flux | oui |
| `collector/privacy.py` | masquage en une passe, HMAC-SHA256 local (`_sha2`), bornage | oui |
| `collector/store.py` | spool atomique, segments, diagnostics, quotas, retention | ecriture : oui |
| `adapters/claude_code.py`, `adapters/codex.py` | payload de hook (ou ligne relue) -> evenement du schema commun | oui |
| `adapters/base.py` | parametres autorises, cibles, deduction de statut | oui |
| `collector/daemon.py` | collecteur unifie : rollouts Codex, transcripts Claude Code et compaction du spool, en continu ; battement `<home>/import/collector.json`, journal borne `<home>/logs/collector.log` | non |
| `collector/follow.py` | un seul collecteur a la fois (verrou `follow.lock`, arret par `follow.stop`), etat verifiable par `doctor` ; porte aussi l'ancien suivi Codex seul (`import-rollouts --follow`) | non |
| `collector/rollouts.py` | lecture passive et incrementale des rollouts Codex : appels, tours, compactions, sous-agents, usage, messages (sans texte) | non |
| `collector/rollout_io.py` | fichiers de rollouts texte (`.jsonl`) ou compresses (`.jsonl.zst`), toujours lus en flux ; `compression.zstd` (Python 3.14+) ou `zstandard` | non |
| `collector/claude_reader.py` | lecture incrementale d'un transcript Claude Code (fil principal ou sous-agent) : une session complete, sans hooks | non |
| `collector/transcripts.py` | decouverte et etat de lecture des transcripts (`<home>/import/claude-transcripts*`), lecture de l'usage par requete | non |
| `collector/inventory.py` | inventaire du contexte : definitions d'outils presentes dans le contexte du modele, par serveur MCP | non |
| `collector/session_index.py` | heures d'evenement par session (`_index.json` par session, `<home>/index/sessions.json` pour tout le store) : `prune` et sante sans relire le store | non |
| `collector/health.py` | sante de la collecte par client : interpreteur et point d'entree des hooks, entrees presentes, silence apres une activite du client (dates de modification seulement), sonde de confiance Codex optionnelle | non |
| `installer/*.py` | diff / apply / remove des hooks, sauvegardes ; `codex_trust.py` lit la confiance des hooks aupres de Codex (`codex app-server`, `hooks/list`) | non |

### Analyse

| Module | Role |
|---|---|
| `core/schema.py` | schema versionne (`SCHEMA_VERSION = "1.1"`), constantes |
| `core/normalize.py` | categories d'outils, chemins, commandes shell, signatures d'erreur ; `readonly_invocation` est public (partage par les detecteurs et le rapport MCP) |
| `core/correlate.py` | evenements -> appels (`Call`), marqueurs (`Marker`), agents (`AgentInfo`), vue de session (`SessionView`) |
| `core/intent.py` | appel -> unite de travail (operation normalisee, cible, parametres) independante de l'outil ; liste blanche de formes shell, `cd ... &&` gere, operation `read_multi` pour une commande qui lit plusieurs fichiers, reste `unknown` |
| `core/usage.py` | releves d'usage en tokens ramenes a une seule convention, quel que soit leur format d'origine |
| `core/timeslice.py` | tranche de temps d'une session (rapport ou comparaison entre deux instants) |
| `core/session.py` | chargement des sessions depuis le store, listage, compaction a la lecture au-dela de `auto_compact_threshold` fichiers |
| `detectors/*.py` | huit regles independantes A a H (voir [detectors.md](detectors.md)), seuils configurables ; `detectors/__init__.py` fusionne les relectures A entierement couvertes par un sondage G (`evidence.merged_findings`) |

### Rapports

| Module | Role |
|---|---|
| `reports/markdown.py`, `reports/json_report.py`, `reports/rich_view.py` | rapport d'une session (Markdown, JSON 1.2, rendu terminal Rich optionnel) |
| `reports/shared_json.py`, `reports/token_coverage.py` | export 2.0 a references et reconstruction sans perte du JSON classique ; diagnostic numerique des allocations manquantes |
| `reports/savings.py` | gains ESTIMES d'un signalement, d'un scenario de remplacement ou d'un ensemble (tokens, temps, cout), classement (`--rank`) |
| `reports/tokens.py` | ou partent les tokens d'une session (agents, modeles, familles d'outils, serveurs MCP, sorties relues) |
| `reports/timing.py` | ou part le temps d'une session (modele, outils, attentes, echecs, inactivite), par agent |
| `reports/agents_tree.py` | arbre des agents d'une session : agent principal et sous-agents imbriques |
| `reports/context.py`, `reports/claude_context.py`, `reports/exchanges.py` | contexte : ce que les sorties d'outils y ajoutent et combien de requetes les relisent ; fenetres Claude observees ; echanges entre agents |
| `reports/mcp_report.py` | `agentwatch mcp` : cout de chaque outil MCP (appels, echecs, durees, tokens, definitions) et pistes d'amelioration |
| `reports/proposals.py` | `agentwatch proposals` : taches repetitives d'une session a l'autre, brouillons d'outils |
| `reports/trends.py` | vue multi-sessions : cle de motif stable, comptes par session / projet / client |
| `reports/compare.py` | avant / apres une correction |
| `reports/observed_graph.py`, `reports/replacements.py` | graphe de preuves, contrats de remplacement, preconditions trivalues et sensibilite (voir [replacements.md](replacements.md)) |
| `reports/wait_contracts.py` | audit local d'une attente existante, limite a des appels precis |
| `reports/stats.py`, `reports/overview.py`, `reports/labels.py`, `reports/feedback.py` | statistiques et matrice de couverture, textes de synthese, etiquettes d'affichage, retours locaux |
| `reports/inspect*.py`, `reports/run_*.py` | exports lisibles et explicites d'une session (rollouts ou transcripts relus a la demande, secrets masques) |

### Console

| Module | Role |
|---|---|
| `console/server.py` | serveur loopback : lecture du store, analyses, agregats, API JSON, flux d'evenements, carte et chat |
| `console/storage.py` | base SQLite unique sous `<home>/console/` (`SCHEMA_VERSION` 3), jamais dans un dossier observe |
| `console/ingest.py` | lecture incrementale du store vers la base, en lecture seule ; rebalayage complet toutes les 60 s |
| `console/worker.py` | analyse des sessions en arriere-plan (`WORKER_VERSION` 5) : resultats par session stockes pour des requetes rapides |
| `console/aggregates.py` | agregats multi-sessions recalcules en arriere-plan (debounce) et mis en cache |
| `console/api.py`, `console/analysis.py`, `console/mcp.py` | API JSON : sessions, appels, Gantt, signalements, brouillons de propositions, mesures MCP |
| `console/stream.py` | Server-Sent Events : sessions mises a jour, sante modifiee, battement regulier |
| `console/sources.py` | relecture explicite d'une sortie native, masquage, conservation dans la base |
| `console/chat.py` | conversations locales, contextes explicites, fournisseurs CLI de consultation |
| `console/maps.py` | renderer de carte : un observateur par projet ouvert, demarre a la demande |

Details des pages et des routes : [console.md](console.md).

### Divers

| Module | Role |
|---|---|
| `cli.py` | commandes (voir [installation.md](installation.md)) |
| `config.py` | valeurs par defaut et fusion de `config.json` |
| `selftest.py` | constructeur de sessions synthetiques + scenarios de reference |
| `connectors/agenttrail.py` | relais local optionnel vers AgentTrail Map, sans nouvelle collecte |

Le chemin chaud n'importe ni `pathlib`, ni `typing`, ni `hashlib` (mesure par
`python -X importtime` : ces trois modules coutaient ~60 ms sur ~120 ms). Le HMAC est
calcule avec le module natif `_sha2` et verifie identique a `hmac`/`hashlib` par les tests.

## Choix de persistance

Un fichier par evenement, ecrit dans un fichier temporaire puis renomme par `os.replace`
(atomique sur un meme volume, y compris NTFS). Motivations :

- plusieurs hooks peuvent s'executer en meme temps (appels paralleles, sous-agents) ;
  un append JSONL concurrent n'est pas atomique sur toutes les plateformes ;
- aucun verrou inter-processus, donc aucune attente ni interblocage dans le hook ;
- un fichier corrompu n'affecte que lui-meme (ignore avec avertissement a la lecture).

Le nom d'un fichier du spool est `<received_ns>-<pid>-<rand>[-<tag>].json` : l'heure et
l'origine se lisent sans ouvrir le fichier. Pas de suffixe pour un hook ; `t` (transcript
Claude Code), `r` (rollout Codex) ou `i` (import date du moment de l'import) pour un evenement
importe passe par le spool. Le collecteur, lui, ecrit ses lots directement en segments.

La compaction fusionne ensuite les fichiers en segments JSONL (lecture plus rapide), toujours
par ecriture atomique, et ne supprime les originaux qu'apres. Le collecteur compacte une
session de hooks inactive depuis `spool_idle_s` (5 min) ou de plus de `spool_max_files`
fichiers : la console relit le spool, il doit rester petit. Sans collecteur, la lecture
(`report`, `sessions`) compacte d'elle-meme au-dela de `auto_compact_threshold` fichiers :
mesure sous Windows, la premiere ouverture d'un petit fichier coute ~13 ms (analyse
antivirus), soit 28 s pour 2 148 evenements, contre 23 ms pour 802 evenements relus depuis un
segment.

Chaque dossier de segments porte un `_index.json` (taille, nombre d'evenements, heures) et
`<home>/index/sessions.json` resume tout le store : `prune` et la sante de la collecte n'ont
pas a relire les evenements.

Concurrence de la compaction : les segments portent un nom unique (horodatage + pid) ;
deux compactions simultanees produisent deux segments qui peuvent se chevaucher, et
l'analyse dedoublonne par `event_id`. Un hook qui ecrit pendant la compaction cree un
fichier absent du listage, lu la fois suivante. `os.replace` est retente quelques fois en
cas de `PermissionError` transitoire (antivirus tenant le fichier tout juste ecrit).

Sous Windows, tous les chemins d'ecriture recoivent le prefixe `\\?\` : un dossier de
donnees profond depassait 260 caracteres et faisait echouer les ecritures (constate en
direct avec Claude Code 2.1.270).

La console ne modifie jamais le store : elle en tire une copie dans
`<home>/console/console.sqlite3`. Cette base peut depasser la taille du store (resultats
d'analyse et agregats y sont conserves). L'arborescence complete est decrite dans
[installation.md](installation.md).

## Correlation

- Cle d'appel : `(agent_id ou "main", tool_use_id)`. Un debut, une fin et une
  observation avec la meme cle forment un seul appel ; deux appels identiques avec des
  identifiants differents restent deux appels.
- Sans identifiant : appariement heuristique (meme outil, meme empreinte d'entree, debut
  encore ouvert), appel marque `ambiguous`.
- Doublons d'evenement (`event_id` identique, par exemple rejeu d'un import) : elimines
  et comptes. Les identifiants des evenements rejoues sont derives du contenu. Un appel
  deja ecrit par un hook n'est pas reecrit depuis le transcript ; avec des hooks en
  arriere-plan, un debut ou une fin pas encore ecrit est retenu `transcripts.hook_grace_s`
  (30 s) avant d'etre pris dans le transcript.
- Evenements hors ordre : tri par horodatage de reception ; un evenement de fin avant
  son debut est tolere.
- Sans evenement de fin : statut `open`, jamais `error`.
- Duree : `client` si le client la fournit, sinon reconstruite :
  `reconstructed_between_hooks` (inclut la surcharge du hook de debut et l'ordonnancement),
  `reconstructed_between_rollout_timestamps` ou `reconstructed_between_transcript_timestamps`.
- Horodatage : les evenements de hooks, de rollouts et de transcripts sont dates de
  l'activite elle-meme. Un import qui date du moment de l'import produit des marqueurs
  `timed = false`, exclus des bornes temporelles.
- Historique recopie : une session reprise ou bifurquee recopie parfois des requetes de son
  parent. Ces evenements portent `evidence.inherited_from_parent`, sont comptes dans
  `SessionView.counts.inherited_events` et restent hors des totaux.
- Modele d'un appel : `Call.model_basis` dit d'ou il vient (`observed` sur l'appel, `agent`
  pour le modele connu de l'agent, `session_fallback` pour le modele de la session).
- Agents : `AgentInfo` porte `parent_agent_id` ("main" ou le fil parent), `depth`, et les
  bornes `first_ns` / `last_ns` de son activite.
- Epoques de contexte : incrementees a chaque `PostCompact` et a chaque `SessionStart`
  apres le premier (reprise, clear, compaction).
- Tours : `turn_id` (Codex, `prompt_id` Claude Code >= 2.1.196) ou `UserPromptSubmit`.

## Ce qui n'est volontairement pas fait

- pas de second LLM dans l'analyse, pas d'embeddings ; le seul appel a un modele est le chat
  explicite de la console, vers le fournisseur choisi, a l'envoi ;
- la console n'ecoute que sur 127.0.0.1 : aucune interface exposee sur le reseau ;
- aucune modification des parametres d'appel, aucun blocage, aucun cache substitue ;
- aucune ecriture dans les projets observes ni dans `~/.claude` ou `~/.codex`, sauf les
  entrees de hooks posees par `configure --apply` (avec sauvegarde) et retirees par `uninstall --apply` ;
- aucune generation automatique ni execution des scripts proposes : les brouillons de
  `proposals --draft` sont des fichiers a relire ;
- lecture des journaux natifs toujours en lecture seule et jamais dans le hook : transcripts
  Claude Code et rollouts Codex par le collecteur (formats observes, voir
  [compatibility.md](compatibility.md)), dates de modification pour la sante de la collecte
  (`collector/health.py`).
