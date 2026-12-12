# Schema d'evenement (version 1.1)

Chaque evenement est un objet JSON ecrit par le hook. Toute donnee absente vaut `null` ;
un statut absent est `unknown`, jamais `success`. Les evenements 1.0 restent lus (le
champ ajoute en 1.1, `content_fingerprint`, vaut alors `null`).

| Champ | Type | Sens |
|---|---|---|
| `schema_version` | str | `"1.1"` |
| `event_id` | str | 32 hex ; aleatoire pour un hook, derive du contenu pour un rejeu |
| `source` | str | `hook`, `replay`, `import` |
| `client` | str | `claude-code`, `codex` |
| `client_version` | str/null | jamais renseigne par les hooks ; la version relevee a `configure` est dans le rapport |
| `model` | str/null | tel que fourni par le client (Codex : sur chaque evenement ; Claude Code : `SessionStart` seulement) |
| `session_id`, `turn_id`, `agent_id`, `agent_type` | str/null | identifiants du client |
| `call_id` | str/null | `tool_use_id` |
| `phase` | str | `start`, `end`, `failure`, `interrupt`, `observation`, `usage` (usage de session importe : un marqueur, jamais un appel), `session_start`, `session_end`, `turn_start`, `turn_end`, `compact_start`, `compact_end`, `subagent_start`, `subagent_stop`, `context_inventory` (inventaire des definitions d'outils presentes dans le contexte : un marqueur, jamais un appel ; voir plus bas), `message` (import de rollout ou de transcript : role, longueurs, empreintes ; jamais le texte), `activity` (import de rollout : fait de session sans appel ni message, `session_meta.kind` = `settings`, `subagent_activity`, `reasoning`, `compaction_item`, `realtime`, `quota` ; hooks Claude Code : `notification`, `permission_request` ; types, identifiants, tailles), `unknown` |
| `hook_event_name` | str | nom d'origine (`PreToolUse`, ...) |
| `event_time` | str/null | horodatage fourni par le client (aucun des deux clients n'en fournit en V1) |
| `received_time`, `received_time_ns` | str, int | horodatage de reception par le hook (base d'ordre) |
| `tool_name` | str/null | nom d'origine |
| `tool_category` | str | `read`, `search`, `list`, `edit`, `write`, `shell`, `mcp`, `agent`, `web`, `other`, `unknown` |
| `mcp_server`, `mcp_tool` | str/null | pour `mcp__<serveur>__<outil>`. La cle du serveur est toujours le prefixe du nom d'outil (ex. `plugin_data_amplitude`), seul connu des transcripts et de l'inventaire : une seule cle par serveur, quelle que soit la source. Le nom fourni par Claude Code 2.1.274+ (objet `mcp_server` du payload, ex. `plugin:data:amplitude`) est garde en preuve : `evidence.mcp_server_name`, `mcp_server_source`, `mcp_server_basis` = `payload.mcp_server` |
| `project_dir`, `cwd` | str/null | dossier utilisateur remplace par `~` |
| `target`, `target_kind` | str/null | cible normalisee : `path` (relative au projet), `command` (texte normalise, masque), `pattern`, `url` (sans requete), `mcp`, `patch`, `unknown` |
| `params` | objet | parametres autorises (liste par outil) ; autres cles : `_fp` = empreinte courte de la valeur |
| `input_fingerprint`, `result_fingerprint` | {method, value}/null | HMAC-SHA256 du JSON canonique |
| `content_fingerprint` | {method, value, chars}/null | schema 1.1 : HMAC du texte principal normalise (contenu lu, stdout, resultats, blocs MCP) ; identique entre outils pour un meme texte |
| `status` | str/null | `success`, `error`, `denied`, `interrupted`, `timeout`, `unknown` |
| `exit_code` | int/null | seulement si le client l'expose (aucun des deux en V1) |
| `error_signature`, `error_summary` | str/null | signature normalisee (nombres, chemins, hex remplaces) ; resume masque et borne |
| `output_size_bytes`, `output_size_source` | int/null, str | taille du `tool_response` serialise tel que recu |
| `output_truncated` | bool/null | si le client le signale, ou si stdin a ete tronque |
| `duration_ms`, `duration_source` | int/null, str | `client`, `client_mcp_durationMs`, `reconstructed_between_transcript_timestamps` (transcript Claude lu sans hook : ecart entre les horodatages des lignes) ; la reconstruction entre hooks est faite a l'analyse |
| `resource_state` | {revision, source, freshness}/null | pour `Read` (Claude Code) : empreinte du contenu lu |
| `result_paths` | liste/null | chemins retournes par un listage/recherche (borne) |
| `usage` | objet/null | tokens rapportes par le client (Claude Code : reponse de l'outil `Agent`, portee `agent`, observe en 2.1.270), lus dans le transcript (`import-transcripts`, source `claude-code:transcript`, portee `call` ou `session`) ou importes (`import-usage`) ; jamais deduits |
| `session_meta` | objet/null | `start_type`, `end_type`, `compact_type`, `transcript_path` (Claude Code, masque par `~`), `inventory` (marqueur `context_inventory`), ... ; cles ajoutees en 1.0.0 : voir plus bas |
| `warnings` | liste | limites rencontrees pour cet evenement |
| `evidence` | objet | `payload_keys`, `tool_response_keys`, `stdin_bytes`, `hook_ms`, indices (`error_hint`, `status_basis`, ...), `import_source`, `source` (fichier, ligne), `inherited_from_parent` (historique recopie d'une session parente : hors des totaux) ; cles ajoutees en 1.0.0 : voir plus bas |

## Sous-agents (Claude Code)

Le rapport contient une section `agents` : identifiant, type, classification
(`subagent` : demarrage et/ou appels observes ; `stop_only` : seulement un `SubagentStop`,
sans appel, agent interne du client ou demarre avant l'installation des hooks), appels,
debut et fin, appel `Agent` parent et base du lien :

- `exact:tool_response.agentId` : la reponse de l'outil `Agent` porte l'identifiant du
  sous-agent (observe sur 2.1.270, avec `agentType`, `resolvedModel`, `status`,
  `toolStats`, `totalDurationMs`, `totalTokens`, `usage`) ;
- `temporal_containment (heuristique)` : un seul appel `Agent` du fil principal englobe
  la vie du sous-agent ;
- `ambiguous (...)` : plusieurs appels `Agent` candidats, aucun lien retenu.

Les detecteurs ne comparent jamais deux agents entre eux. La cle `duration_ms` du
`PostToolUse` (observee en direct ; la documentation cite `duration`) fournit la duree client.

## Correspondance des evenements

| Client | Evenement de hook | Phase |
|---|---|---|
| Claude Code | PreToolUse / PostToolUse / PostToolUseFailure | start / end / failure |
| Claude Code | SessionStart / SessionEnd | session_start / session_end |
| Claude Code | UserPromptSubmit / Stop | turn_start / turn_end |
| Claude Code | PreCompact / PostCompact | compact_start / compact_end |
| Claude Code | SubagentStart / SubagentStop | subagent_start / subagent_stop |
| Claude Code | Notification / PermissionRequest | activity (`session_meta.kind` = `notification` / `permission_request`) |
| Claude Code | PermissionDenied (2.1.88+) | failure (statut `denied`) |
| Codex | PreToolUse / PostToolUse | start / end |
| Codex | SessionStart / SessionEnd | session_start / session_end |
| Codex | UserPromptSubmit / Stop / Interrupt | turn_start / turn_end / interrupt |
| Codex | PreCompact / PostCompact | compact_start / compact_end |
| Codex | SubagentStart / SubagentStop | subagent_start / subagent_stop |

Le contenu des prompts n'est jamais conserve (seulement `evidence.prompt_chars`). La consigne d'une delegation
(outil Agent/Task) ne laisse qu'une empreinte HMAC et des longueurs (`params.prompt_fp`, voir plus bas).

## Cles ajoutees en 1.0.0

Toutes optionnelles : absentes, elles valent "non observe". Jamais de texte, seulement des nombres, des
identifiants, des categories courtes et des empreintes.

| Ou | Cle | Sens |
|---|---|---|
| `params` (Agent/Task) | `prompt_fp`, `prompt_chars`, `description_chars` | Empreinte HMAC de la consigne transmise au sous-agent et longueurs. |
| `evidence` | `effort` | Niveau d'effort du modele fourni par Claude Code. |
| `evidence` | `mcp_server_name`, `mcp_server_source`, `mcp_server_basis` | Nom et source du serveur MCP donnes par Claude Code 2.1.274+ (la cle `mcp_server` reste le prefixe). |
| `evidence` | `denial_category` | PermissionDenied : categorie du refus du classifieur du mode auto. |
| `evidence` | `stdin_limit`, `stdin_cut_key`, `stdin_cut_key_bytes` | Payload de hook plus gros que `max_stdin_bytes` : evenement reduit (identifiants et tailles lus au debut et a la fin du flux), cle coupee et sa taille. |
| `evidence` | `stop_hook_active` | Claude Code (Stop, SubagentStop) : vrai quand l'agent continue deja a cause d'un hook Stop. |
| `evidence` | `inherited_from_parent` | Ligne recopiee de la session parente (reprise, bifurcation) : hors des totaux. |
| `session_meta` (SessionStart d'une reprise) | `context_tokens`, `seconds_since_last_response`, `estimated_cache_write_usd`, `prompt_cache_likely_expired` | Contexte a renvoyer, silence depuis la derniere reponse, cout de reecriture du cache estime par le client, cache probablement expire (Claude Code 2.1.251+, documente). |
| `session_meta` (PostCompact) | `summary_chars` | Longueur du resume de compaction (jamais le texte). |
| `session_meta` (Stop, SubagentStop) | `background_tasks`, `background_task_types`, `session_crons`, `last_message_chars`, `effort` | Taches de fond encore actives (nombre, types), reveils programmes, longueur du dernier message. |
| `session_meta` (SubagentStop) | `agent_transcript_path` | Chemin du transcript du sous-agent, relatif au dossier des projets Claude. |
| marqueur `activity`, `kind` = `notification` | `notification_type`, `message_chars`, `title_chars` | Notification de Claude Code (permission en attente, inactivite, formulaire MCP). |
| marqueur `activity`, `kind` = `permission_request` | `tool_name`, `tool_category`, `mcp_server`, `mcp_tool`, `input_fp`, `suggestions` | Debut d'une demande de permission ; `input_fp` la rattache a l'appel ouvert du meme agent. |
| marqueur `usage` de session (transcripts) | `agents_part`, `copied_history` | Totaux par sous-agent en paquets de 32 (`agents_part` = [rang, nombre] ; les paquets suivants ont `requests` 0) ; historique recopie, hors total. |

**Marqueurs d'inventaire du contexte** (`phase` = `context_inventory`, `hook_event_name` =
`rollout:context_inventory` ou `transcript:context_inventory`). Un marqueur a chaque changement de l'inventaire.
`session_meta.inventory` :

| Cle | Sens |
|---|---|
| `kind` | `tool_definitions` (definitions envoyees), `deferred_tools` (outils differes), `skill_listing` (liste des skills). |
| `source` | Source de lecture (rollout ou transcript). |
| `by_server` | Par serveur MCP : `tools` (nombre), `bytes` (JSON compact UTF-8), `tool_names_sha` (empreinte des noms). |
| `total_bytes` | Taille totale. |
| `builtin` | Outils integres : `tools`, `bytes`. |

Ces tailles servent au cout des definitions (octets / 4 : estimation), relu par chaque requete du modele.

**Incidents de collecte** (`diagnostics/`, en rotation a `max_diagnostics_files`) : en plus des types existants,
`oversized` (payload au-dela de `max_stdin_bytes`), `hook_watchdog` (hook arrete par son chien de garde apres 60 s),
`transcript_bad_line` et `rollout_bad_line` (ligne illisible, comptee et sautee). Les resultats d'import comptent
aussi `files_opened` et `bad_lines`.

**Sante** : nouveau code d'avertissement `hooks_outdated` (hooks installes par une version precedente, sans
Notification, PermissionRequest et PermissionDenied).

## Parametres conserves par outil (Claude Code)

Read : offset, limit, pages. Grep : pattern, path, glob, type, output_mode, options. Glob :
pattern, path. Bash : commande normalisee et masquee, timeout, run_in_background, classe
`shell_kind` (read/write/run/unknown), tetes de commande, chemins reconnus. Edit/Write :
chemin, longueurs et empreintes des contenus (jamais les contenus). WebFetch : URL sans
requete. Agent/Task : type de sous-agent, modele, `prompt_fp` (empreinte HMAC de la consigne, espaces normalises,
16 hex : reconnait une meme delegation d'une session a l'autre), `prompt_chars`, `description_chars` ; jamais le
texte. MCP : cles de la liste
`mcp_param_allowlist` en clair (bornees), les autres en empreinte.

## Parametres conserves par outil (Codex)

Bash/shell : commande normalisee et masquee, timeout, workdir. apply_patch : chemins
extraits des en-tetes `*** Update/Add/Delete File`, longueur et empreinte du patch. MCP :
comme ci-dessus.

## Format d'import d'usage (`agentwatch import-usage`)

Fichier JSONL, une observation par ligne :

```json
{"client": "claude-code", "session_id": "...", "scope": "call|turn|session", "tool_use_id": "optionnel",
 "model": "optionnel", "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
 "cache_creation_tokens": 0, "source": "otel-collector|manuel", "timestamp": "optionnel"}
```

Les compteurs sont pris tels quels (jamais convertis depuis des octets) et affiches avec
leur source et leur perimetre. Sans import, le rapport affiche « non mesure ». Une ligne
sans `tool_use_id` devient un marqueur `usage` de session, jamais un appel fictif.

## Lecture des transcripts Claude Code (collecteur, `agentwatch import-transcripts`)

Les transcripts sont lus en continu par le collecteur (`agentwatch start` ou `collect`), sans hooks, et par
`import-transcripts --all` (incremental). Avant `sessions`, `report`, `trends` et `compare`, un rattrapage lit les
transcripts nouveaux ou modifies ; un fichier jamais vu n'y est lu que s'il a change dans les `transcripts.days`
(7) derniers jours, alors que le collecteur lit tout. `--session` et `--latest` relisent une session en entier.

Format observe sur Claude Code 2.1.260 a 2.1.334 (957 transcripts, 2,5 Go, releves du 2026-12-07) dans
`~/.claude/projects/<projet>/<session>.jsonl`, ou `<projet>` est le dossier du projet avec tout caractere non
alphanumerique remplace par `-` (`G:\UnrealEngine\Unearthed` -> `G--UnrealEngine-Unearthed`) ; le chemin exact est
aussi transmis par le hook `SessionStart` (`session_meta.transcript_path`, prioritaire). Les sous-agents ont leur
propre fichier `<session>/subagents/**/agent-<id>.jsonl` (`agentId` sur chaque ligne, `isSidechain: true`).

Ce qui est produit : appels (debut, fin ou echec, sans hook), debuts de session, tours, compactions, sous-agents,
marqueurs `message` (role, longueurs, empreintes et signatures MinHash des paragraphes), releves d'usage par requete
et par session, et marqueurs d'inventaire du contexte. Etat de lecture : `<home>/import/claude-transcripts.json`
(index) et `<home>/import/claude-transcripts/<sha>.json` (un fichier par transcript) ; segments
`segment-*-transcript.jsonl`.

- Session aussi suivie par des hooks : rien n'est compte deux fois. Un debut ou une fin d'appel que les hooks n'ont
  pas encore ecrit est retenu `transcripts.hook_grace_s` (30 s), puis ecrit seulement si le hook ne l'a toujours pas
  fourni.
- Reprise ou bifurcation : le nouveau transcript commence par l'historique du parent recopie ligne a ligne. Ces
  lignes sont marquees `evidence.inherited_from_parent` et leurs requetes ne comptent pas dans les totaux
  (`SessionView.counts.inherited_events`, avec un avertissement). Constate le 2026-12-07 : 7 sessions sur 114
  recopient 1 064 requetes d'une autre.
- Duree d'un appel lu sans hook : ecart entre les horodatages des lignes (`duration_source` =
  `reconstructed_between_transcript_timestamps`).
- Ligne au format inattendu : comptee (`bad_lines`, incident `transcript_bad_line`) et sautee. Ligne plus longue
  que `transcripts.max_line_bytes` (64 Mio) : sautee.

- Une reponse API = plusieurs lignes `assistant` (un bloc de contenu par ligne) avec le
  meme `requestId` et le meme `message.usage` (`input_tokens`, `cache_creation_input_tokens`,
  `cache_read_input_tokens`, `output_tokens`) : dedoublonnage par `requestId`.
- Les blocs `tool_use` (`id` = `tool_use_id` des hooks) sont emis par une requete ; les
  blocs `tool_result` (lignes `user`, un par ligne quand les appels sont paralleles) sont
  consommes par la requete `assistant` suivante.
- Attribution par appel : part de l'entree non mise en cache (`input` + `cache_creation`)
  de la requete consommatrice, partagee a parts egales entre les resultats consommes
  ensemble, plus la part de la sortie de la requete emettrice. Cette entree non mise en
  cache contient aussi ce qui s'est ajoute au contexte au meme moment (rappels systeme,
  sortie precedente) : c'est le cout reellement paye, pas le poids exact du seul resultat.
  Un `tool_use_id` sans evenement de hook (appel anterieur a l'installation) est seulement
  compte dans l'usage de session ; aucun appel fictif n'est cree.
- Chaque observation a un identifiant derive de son contenu : reimporter un transcript qui
  a grandi n'ajoute que le nouveau. Les evenements importes ne changent pas les dates de
  debut et de fin de la session.
- Transcript lu par une version precedente des regles de lecture (pas de `reader` dans son entree d'index) : ses
  evenements restent ceux de l'ancienne lecture (reprise lue a l'envers, liens de sous-agents, champs de
  signalement). `agentwatch reimport` relit ensemble tous les transcripts d'un groupe de reprises (meme projet et meme
  premiere requete, ou copie declaree) ; un groupe dont un transcript a disparu est garde tel quel (relu seul, il
  compterait autrement l'historique recopie, et les evenements du fichier disparu seraient perdus). Un transcript
  disparu est repere de trois facons : entree d'index dont le fichier manque ; fichier oublie par l'index (compte dans
  la session, `forgotten`, avec la premiere requete d'un transcript principal, `forgotten_head`, qui garde la session
  dans son groupe), quelle que soit la version du lecteur qui l'avait lu ; store d'une version qui n'en gardait pas
  trace : fichier source (`evidence.source.file`) ou sous-agent d'un evenement des segments qu'aucun transcript
  present ne porte (lecture des segments par le plan de `reimport` seulement, jamais par l'import ni `sessions` ; ce
  qu'il y trouve est garde par segment, `import/reimport-sources.json`). Un transcript efface APRES la marque
  (relecture interrompue) annule la relecture du groupe : chaque session redevient ce qu'elle etait (voir
  [installation.md](installation.md#mise-a-jour-dun-store-reimport)) ; un groupe dont une session a perdu un fichier
  (`forgotten`, `stale_lost`) n'est jamais marque. Dossier des projets absent en entier : rien n'est relu ni garde,
  les sessions restent a relire. Voir la section des rollouts plus bas.
- Version du lecteur d'un transcript : dans son entree d'index et dans son etat de lecture
  (`import/claude-transcripts/<empreinte>.json`), ecrit juste apres les segments ; l'index n'est enregistre que toutes
  les 30 s pendant un rattrapage. Un arret entre les deux (coupure) laisse un etat sans entree : la version est celle
  de l'etat, et une session lue par ce lecteur n'est pas annoncee comme ancienne. Un etat d'une version precedente
  n'en porte pas : la session reste a relire.
- Rien d'autre que des nombres, des identifiants, des empreintes et des signatures MinHash n'est garde : ni
  prompt, ni reponse, ni resultat d'outil en clair.

Les releves incomplets conservent `null` pour les champs et totaux non etablis. Les sommes
des seules valeurs presentes (`observed_totals`, `observed_tokens`) sont partielles et
accompagnees de `usage_coverage` (requetes completes et couverture par champ). Un zero
explicitement fourni reste un zero. Une derniere ligne sans fin de ligne est ignoree jusqu'a
sa completion. Les references des requetes et les types de lignes rencontres sont disponibles
dans le parseur, sans conserver de texte.

L'export explicite `inspect --client claude-code` complete cette collecte de nombres : il
reconstruit les messages, appels, resultats et frontieres de compaction directement depuis
les transcripts, meme sans hooks, avec sources fichier/ligne et masquage. Il n'ajoute pas
ces textes au spool et ne pretend pas fournir la courbe de contexte Codex pour Claude.
L'entree complete d'une requete Claude est la somme des entrees nouvelles, creations de
cache et lectures de cache ; les parts attribuees aux outils restent un calcul. Un historique
recopie dans une autre session n'est pas une nouvelle depense mesuree.

## Lecture des rollouts Codex (collecteur, `agentwatch import-rollouts`)

Sans effet sur Codex : lecture seule de `~/.codex/sessions/AAAA/MM/JJ/rollout-*.jsonl` et `rollout-*.jsonl.zst` (ou
`health.codex_sessions_dir`), incrementale (etat par fichier dans `<home>/import/codex-rollouts.json` : octets deja
lus et contexte en cours ; seules les lignes completes nouvelles sont lues), en priorite d'arriere-plan (processeur
et disque sous Windows). Le collecteur (`agentwatch start`, `collect`) lit en continu, par tranches de
`collector.chunk_bytes` (16 Mio), et lit tout rollout jamais lu, quel que soit son age. Le rattrapage avant
`sessions`, `report`, `trends` et `compare` (`rollouts.auto_import`) ne lit un rollout jamais vu que s'il a change
dans les `rollouts.days` (7) derniers jours : cette fenetre ne borne que la premiere decouverte. Un passage sans
rien de nouveau coute environ 20 ms pour 251 rollouts.

**Rollouts compresses `.jsonl.zst`.** Constate le 2026-12-07 : les 251 rollouts du poste etaient compresses. Ils sont
lus avec `compression.zstd` (Python 3.14+) ou le paquet optionnel `zstandard` (Python 3.11 a 3.13, extra `zstd`).
Sans l'un ni l'autre, le fichier est ignore et compte (`skipped_zstd`), avec une raison lisible dans `doctor`
(remede : `pip install zstandard` ou Python 3.14). Un `.jsonl.zst` endommage garde ses lignes lisibles, est marque
`damaged` dans l'etat et n'est signale qu'une fois.

Pour le rattrapage des commandes : un fil repris ecrit dans le rollout de son jour de creation : la fenetre porte sur l'activite du fichier,
pas sur le dossier. Sous Windows, la date de modification d'un rollout que Codex garde ouvert reste celle de
sa creation (constate le 2026-09-19 : 16:36:20 alors que Codex ecrivait a 17:18:49) : un fichier plus ancien
que la fenetre y entre quand meme s'il a grandi depuis la derniere lecture, si sa derniere ligne lue est
recente ou, jamais lu, si l'heure de sa derniere ligne ecrite l'est (fin du fichier seulement). Une session
touchee dans la fenetre est lue en entier : ses premiers sous-agents, termines, sont souvent dans des
fichiers plus anciens (constate le 2026-09-19 : 41 fils sur 71 d'une session commencee 9 jours plus tot).

Format observe (codex-cli 0.153.4 a 0.155.0-alpha.9.2, rollouts du 2026-09-14 au 2026-09-19) : une
ligne JSON `{timestamp, ordinal, type, payload}`.

**Pages d'un long fil.** Constate le 2026-12-11 (3 fichiers sur 251) : Codex continue un long fil dans un nouveau
fichier `rollout-<date>-<fil>_<page>.jsonl[.zst]`. Son `session_meta` porte `history_mode: paginated` et
`history_base` (`thread_id` : le fil ou la page precedente, `end_ordinal_exclusive`) ; son `id` et son `session_id`
sont ceux du FIL, et ses ordinaux reprennent a `end_ordinal_exclusive` (rien n'est recopie : les lignes de la base
apres ce point restent dans la base). Le fil est le PREMIER identifiant apres la date ; le second ne nomme que le
fichier. La page rejoint la session du fil : ni `session_start` ni `subagent_start` de plus (ni epoque de contexte,
ni reprise), mais un marqueur `activity` de sorte `history_page` (`page_id`, `base_thread_id`, `base_end_ordinal`).
Ses identifiants d'evenement portent l'identifiant de la page (rangs de reponse et octets repartent de zero dans
chaque fichier). Ses releves par reponse continuent les rangs de sa base (`index`, `response_index`) et la fenetre
de contexte en cours (Codex numerote ses fenetres pour le fil entier) : la base est lue d'abord quand les deux sont
a lire ; une base lue en partie fait attendre la page au passage suivant. Une ligne d'ordinal inferieur au debut de
la page viendrait de la base : marquee `inherited_from_parent` (deja lue), hors des appels et des totaux. Le total
du fil (`usage` de portee `thread`) est celui du FICHIER, avec `page_id` : `stats` somme les fichiers d'un fil ;
le rapport des tokens somme les releves par reponse, toutes pages comprises.

Store construit par une version anterieure : chaque page y etait une session a part (session fantome au nom de la
page, avec ses appels et ses tokens, absents de la vraie session). Le passage suivant (`collect`, `import-rollouts`)
reconnait l'etat d'une telle page (son fil y est la page) et la relit en entier sous son fil. Le dossier de segments
de la session fantome est DEPLACE (jamais supprime) dans `<home>/import/retired-sessions/codex/` AVANT la relecture
de la page, et un diagnostic `rollout_page_session_retired` le dit (ligne a part dans `doctor`, pas une perte) : un
passage borne qui ne relit qu'une partie de la page ne compte jamais ses appels deux fois. Si le deplacement est
refuse (dossier ouvert sous Windows), la page garde son ancien etat et attend : le deplacement est retente a chaque
passage, meme sans rollout modifie. Une relecture interrompue apres le deplacement reprend a sa position enregistree
(le dossier deplace reste a part : le restaurer recompterait les appels deja relus). Un dossier qui contient autre
chose que des segments d'import de rollout est laisse en place (diagnostic `outcome: kept`).

Version du lecteur : l'etat de chaque fichier (`import/codex-rollouts.json`, et l'index des transcripts Claude Code)
porte `reader`, la version des regles de lecture qui l'ont lu depuis son debut (2 depuis les echecs d'exec, l'ancien
format Codex, l'heure du total du fil, et pour Claude Code le sens des reprises, les liens de sous-agents et les
champs de signalement). Un fichier sans cette version a ete lu par une version precedente : la lecture incrementale
ne le relit pas (ses evenements gardent leurs identifiants et le premier evenement garde gagne), donc ses erreurs
restent. `sessions` et `doctor` le disent en une ligne, avec la commande qui corrige : `agentwatch reimport` (voir
[installation.md](installation.md#mise-a-jour-dun-store-reimport)). Elle met de cote (deplace) les seuls segments
d'IMPORT de la session (`-rollout`, `-transcript`) sous `<home>/import/retired-sessions/reimport/<client>/`, remet a
zero l'etat de ses fichiers et les relit depuis le debut ; les segments des hooks restent en place. Le deplacement a
lieu avant la lecture du PREMIER fichier de la session, marque ou non (sous-agent ne depuis la marque, base d'une
page jamais lue) : des segments ecrits avant lui partiraient avec les anciens. Un fichier de la session efface apres
la marque annule la relecture (Codex : fil archive ou efface ; l'etat d'avant la marque est garde dans la marque,
`prev` ; la session fantome d'une page deja relue revient avec l'ancien etat de la page), de meme qu'un rollout encore
marque devenu illisible ici (compresse en `.jsonl.zst` sans decompresseur) : saute a chaque passage, il ferait
attendre la relecture pour toujours, ses anciens evenements hors du store actif. Une annulation commencee
est terminee avant toute lecture, meme si le fichier revient. Un import dans un `--home` neuf applique aussi tout.

| Ligne du rollout | Evenement AgentWatch |
|---|---|
| `session_meta` du fil (le premier ; un sous-agent recopie ensuite celui de son parent) | `session_start` (fil principal) ou `subagent_start` (parent, role, surnom, `agent_path`, profondeur) ; page d'un fil (`history_mode: paginated`) : marqueur `activity` de sorte `history_page` (voir plus haut) |
| `turn_context` | modele, dossier et `turn_id` courants |
| `event_msg/task_started`, `task_complete`, `turn_aborted` | `turn_start`, `turn_end` (duree, delai du premier token), `interrupt` (raison). Un `task_complete` qui porte une erreur (`error.codex_error_info` : `usage_limit_exceeded`, `server_overloaded`, `cyber_policy`, `other` ; 19 tours sur 4 386 au 2026-09-21) est un tour COUPE par le client, pas un travail termine : `turn_end` garde la categorie dans `error_kind` (jamais le message) ; `compare` le compte comme une INTERRUPTION par le client, nommee a part de celles de l'utilisateur et gardee au denominateur du taux de taches terminees : ni tache terminee, ni ligne qui disparait du bilan |
| `compacted` | `compact_end` (numero de fenetre, rang de la reponse ou elle tombe `response_index`, entree de la derniere reponse avant elle `input_tokens_before`, `compaction_response_id`, taille de l'historique de remplacement `replacement_items`) : Codex a remplace l'historique ; nouvelle epoque de contexte de CET agent (les epoques sont propres a chaque agent : la compaction d'un sous-agent ne vide pas le contexte du fil principal). Seule cette ligne etablit le remplacement de l'historique |
| `event_msg/item_completed` : `CommandExecution`, `McpToolCall`, `FileChange`, `ImageView`, `Extension`, `WebSearch` | un appel (debut a `started_at_ms`, fin a `completed_at_ms`) : `Bash`, `mcp__<serveur>__<outil>`, `apply_patch`, `view_image`, `web_search` (requete jamais conservee ; `evidence.web_action` : `search`, `open_page`, `find_in_page`, `other` ; resultats : taille et empreinte). Un element `WebSearch` de meme identifiant qu'un appel de fonction `web.run` (210 fois sur 210, avant ou apres sa sortie) ne fait pas un second appel : il le complete (`web_action`, nombre de resultats `web_results`) sans changer son debut, sa fin ni son statut, qui viennent de la fonction |
| `event_msg/item_completed:FunctionCallOutput` | un appel `codex_app.<nom>` (`send_message_to_thread`, `automation_update`, `create_thread` : fonctions de l'application Codex sans ligne `function_call`) : sortie seulement (taille, empreinte, statut par texte d'erreur), pas d'arguments |
| `event_msg/item_completed:CollabAgentToolCall` | meme identifiant qu'un appel de fonction deja lu (818 fois sur 831 au 2026-09-19) : le complete (`evidence.collab_receivers`, `collab_status`, `collab_sender`), pas de second appel ; sinon (appel fait depuis un script `exec`) : un appel `collaboration.<outil>` et, s'il porte une consigne (`prompt`), un marqueur `message` de role `agent_instruction` |
| `response_item/function_call` et `function_call_output` | un appel : `collaboration.send_message`, `collaboration.spawn_agent`, `wait`, ... ; un appel de fonction MCP et son item `McpToolCall` de meme identifiant forment un seul appel. Ancien format (rollouts de 2025, fonction `shell`) : sortie `{output, metadata: {exit_code, duration_seconds}}` ; le code de sortie decide du statut (`evidence.status_basis` = `function output metadata.exit_code`) et `duration_seconds` donne la duree (source `client` : l'appel et sa sortie y portent le meme horodatage). Constate le 2026-12-11 : 145 appels `shell` (23 en echec) et 15 `apply_patch` |
| `response_item/custom_tool_call` et `custom_tool_call_output` | `exec` : conteneur des actions imbriquees (voir plus bas). Autre outil (`apply_patch` des rollouts de 2025, 16 appels) : un appel ordinaire, ferme par sa sortie (meme lecture qu'une fonction, ancien format compris) |
| `response_item/tool_search_call` et `tool_search_output` | un appel `tool_search` (requete jamais conservee ; `evidence.result_count` : groupes d'outils rendus, `result_tools` : outils qu'ils contiennent ; la taille entiere des definitions rendues compte pour la consommation) |
| `response_item/web_search_call`, `image_generation_call` | meme identifiant que l'element `WebSearch` ou `Extension` (`image_gen.generation`) ecrit juste avant (32 fois sur 32 au 2026-09-19) : doublon reconnu, pas un second appel ; sinon un appel `web_search` (`web_action`, adresse et requete en empreinte seulement) ou `image_generation` (taille de l'image `image_chars`) ; outils heberges par le fournisseur du modele : resultat consomme dans la meme reponse, sans part de tokens ; statut `generating` d'une image rendue : pas un echec |
| `token_usage_record` | usage de la reponse (voir ci-dessous) ; plus un releve `usage` de portee `response` par reponse : rang, identifiant, fenetre de contexte, entree (dont cache), sortie (dont raisonnement), sorties consommees et appels emis, `format`, et `reasoning` (voir plus bas). Ce releve n'entre pas dans les totaux (ceux des fils font foi) : il sert au cout de residence en contexte. Le releve designe par `compaction_response_id` d'une ligne `compacted` est une DEMANDE de compaction (requete au modele pour resumer l'historique : des tokens reels, pas une reponse a la conversation), comptee a part par les rapports ; la ligne `compacted`, et elle seule, etablit que l'historique a ete remplace |
| `event_msg/token_count` | fil sans aucun `token_usage_record` (rollouts de juin a aout) : seule mesure, releve `usage` de portee `response` au `format` `token_count` (`last_token_usage`) ; un releve dont le cumul du fil n'a pas bouge (quota seulement : 822 fois) n'est pas une reponse. Fil avec des `token_usage_record` (qui viennent toujours en premier : 189 fichiers sur 189) : meme mesure, doublon reconnu. Les demandes de compaction ne sont pas mesurees dans ce format. Quota du compte (`rate_limits.primary`), lu sur chaque releve, doublon ou non : marqueur `activity` de sorte `quota` (`used_percent`, `window_minutes`, `resets_at`, `limit_id` ; des nombres) quand le pourcentage consomme change d'au moins un point (constate le 2026-09-21 : une session de 12 h 27 a porte le quota hebdomadaire de 19 a 100 %, puis Codex a coupe ses 4 fils) |
| `response_item/reasoning` et `event_msg/item_completed:Reasoning` | pas d'evenement par bloc (100 000 blocs) : tailles rattachees au releve `usage` de la reponse qui suit, `usage.reasoning` = `blocks`, `summary_chars`, `encrypted_chars` (lignes response_item), `item_blocks`, `item_summary_chars`, `item_raw_chars` (elements), `lines` (lignes sources, 20 au plus, puis `lines_more`). Un raisonnement sans releve apres lui dans le tour : marqueur `activity` de sorte `reasoning` a la fin du tour. Jamais le texte |
| `event_msg/thread_settings_applied` | marqueur `activity` de sorte `settings` : modele, fournisseur, niveau de service, effort et resume du raisonnement, politique d'approbation, relecteur, personnalite, mode de collaboration (valeurs courtes, en clair) ; le modele devient le modele courant. Ce marqueur ne DATE pas la session (`schema.dates_activity`) : constate le 2026-12-11, 25 rollouts sur 251 finissent par une telle ligne ecrite plus d'une heure apres leur derniere activite (jusqu'a 1 226 h), sans tour ni appel. Il reste dans la vue et dans `inspect`, a son heure, mais ne deplace ni le debut ni la fin de la session (ligne de `sessions`, tri, `--latest`, fenetre `--days`, retention, couloirs du minutage, tranches) |
| `inter_agent_communication_metadata` | `trigger_turn` (le message suivant entre agents declenche-t-il un tour) sur le marqueur `message` de role `agent` qui suit |
| `realtime_item` | marqueur `activity` de sorte `realtime` (mode vocal) : type (`transcript_segment`, `bem_item_promoted`, ouverture, fermeture), role, issue, identifiants, longueur du texte transcrit (jamais le texte) |
| `response_item/message`, `agent_message`, arguments `message` des fonctions de collaboration | marqueur `message` : role, identifiant du message, tour, longueur, empreintes et longueurs des paragraphes ; pour un message `user`, blocs injectes par Codex (`AGENTS.md`, balises) exclus et comptes (`injected_chars`, `injected_blocks`) ; pour un message `user`, `agent` ou une consigne a un sous-agent, `paragraph_sigs` : une signature de similarite par paragraphe (MinHash, 32 valeurs de 16 bits, sur les mots sans accents tronques a 6 lettres, hachage cle), pour reconnaitre une consigne reformulee ; pour un message `assistant`, `declared` : categories de raison annoncees (`retry`, `wait`, `unavailable`, `in_progress`, `verify`, `after_change`, `fix`, `explore`), reconnues par motifs ; pour un message entre agents, des deux cotes (argument `message`/`task`/`prompt` de l'appel de collaboration a l'envoi, `encrypted_content` ou texte apres « Payload: » de la ligne `agent_message` a la reception) : `payload_fp` (empreinte du contenu transmis, identique a l'envoi et a la reception : c'est elle qui rapproche un envoi de sa reception), `payload_chars`, `encrypted` (jeton chiffre par le fournisseur : ni paragraphes ni `paragraph_sigs`, le texte n'existe pas en clair dans le rollout) ; a la reception, `message_kind` (`MESSAGE`, `NEW_TASK`, `FINAL_ANSWER`, lu dans l'en-tete) ; pour une commande en echec, `error_summary` est la fin de la sortie APRES retrait des lignes de compte rendu qu'un post-traitement y ajoute (`{"resumes_ecrits": ...}`, `Etat courant regenere` ; motifs : `error_trailer_patterns`) : constate le 2026-09-21, ces lignes prenaient la place du diagnostic (`"ExitCode": 6` juste au-dessus). `evidence.error_trailer_lines_removed` compte les lignes retirees ; s'il ne reste rien, `error_summary` est vide et `evidence.error_cause` dit « unknown » : l'echec reste un echec, de cause inconnue. Pour un import anterieur, un resume stocke qui n'est qu'une telle ligne est lu comme cause inconnue (ou partielle), avec un avertissement ; un reimport cible la retrouve ; sur le marqueur `compact_end` d'une ligne `compacted` : `replacement_items` (elements gardes) et `replacement_agent_messages` (parmi eux, messages d'autres agents gardes tels quels : des comptes, jamais leur contenu) |
| `world_state` | marqueur `message` de role `context` : longueur, empreinte et taille d'`AGENTS.md` et des skills injectes |
| `event_msg/item_completed:AgentMessage`, `UserMessage` | le plus souvent le meme message qu'une ligne `response_item` voisine (27 991 fois sur 29 705 au 2026-09-19, 3 lignes d'ecart au plus, avant ou apres ; texte identique ou inclus) : doublon reconnu. Sinon, seule trace du message (1 279 messages d'agent, dont 1 221 de sous-agents) : marqueur `message` (`origin` = `element AgentMessage`) rattache a la ligne de l'element, apres 10 lignes sans ligne de meme texte ou quand le fichier, lu jusqu'au bout, n'a plus ete ecrit depuis 10 min ; en attendant, l'element est "en attente de rapprochement" (empreinte et longueurs seulement dans l'etat) |
| `event_msg/item_completed:SubAgentActivity` (`completed`, `interrupted`) | `subagent_stop` |
| `event_msg/item_completed:SubAgentActivity` (`started`, `interacted`) | marqueur `activity` de sorte `subagent_activity` (fil enfant, activite, `agent_path`) : vue du parent ; pas un `subagent_start` (celui-ci vient du `session_meta` du fil enfant) |
| `event_msg/item_completed:ContextCompaction` | marqueur `activity` de sorte `compaction_item` (identifiant seulement ; sans statut, il n'etablit rien a lui seul) |
| tout autre type de ligne, d'evenement ou d'element | aucun evenement ; compte par type dans l'etat (`uninterpreted`) et affiche par `doctor` : jamais perdu en silence |

Source de chaque evenement : `evidence.source` = `{file, line, offset}` (nom du rollout, numero de ligne a partir
de 1, octet de debut), les memes numeros `L<n>` que l'export `inspect`. Un marqueur la porte dans `meta.source` ;
un appel dans `evidence.source_start` (ligne qui l'ouvre), `source_end` (ligne qui le ferme : resultat, statut,
duree) et `source_observations` (releve de tokens de la reponse qui a consomme sa sortie, element complementaire ;
5 au plus). Seul le total d'un fil (`usage` de portee `thread`) n'a pas de ligne unique. Un etat de lecture
anterieur aux numeros de ligne est complete une fois (comptage des lignes deja lues).

Trois etats distincts, affiches par `doctor` : importe (lu et traduit en evenements), en attente (octets pas
encore lus, avec le retard entre la derniere ligne ecrite par Codex et la derniere lue ; elements de message en
attente de rapprochement) et lu mais non interprete (compte par type). Les doublons reconnus (`duplicates` :
meme fait deja importe sous une autre forme, ou element vide) ne sont pas des pertes.

- Le modele appelle `exec` (du code) ou une fonction ; les actions imbriquees d'un `exec` portent un
  identifiant `exec-<uuid>`, le meme que `tool_use_id` dans les hooks Codex. `exec` lui-meme n'est pas
  un appel AgentWatch : chaque action garde `evidence.exec_call_id`. Exception : un `exec` en echec ou
  interrompu dont aucune action imbriquee ne porte l'echec est un appel `exec` (debut a sa ligne d'appel, fin a
  sa sortie ; entree : empreinte du script seulement). Statut lu en tete de sa sortie : `Script failed` et
  `code-mode host is disabled` : `error` ; `Script aborted`, `aborted by user` : `interrupted`.
  `evidence.status_basis` = `exec_output`, `exec_outcome` (`script_failed`, `code_mode_disabled`, `aborted`),
  `exec_actions` (actions imbriquees), `exec_script_chars`. Constate le 2026-12-11 sur 251 rollouts (17 512
  execs) : 151 `Script failed` (104 sans action), 70 `code-mode host is disabled` (aucune action), 4 `aborted by
  user` ; sans cela ces echecs n'apparaissaient nulle part. Un exec qui aboutit (`Script completed`), ou rendu
  avant sa fin (`Script running with cell ID N`, suivi par `wait`), reste un conteneur : environ 1 500 execs sans
  action ne deviennent pas des appels. Sa part de tokens va a l'appel `exec` lui-meme quand il n'a aucune action.
- Statut : code de sortie de chaque commande (`exit_code`, `status: failed`), `isError` ou
  `status: failed` d'un appel MCP ; fonctions de collaboration : succes sans texte d'erreur, erreur
  sinon (`wait` rend la sortie d'une commande en cours : son texte ne decide pas du statut).
- Duree : `duration` de l'item (source `client`).
- Horodatages non fiables : constate le 2026-09-19, 190 rollouts de juin a aout ont toutes leurs lignes a la
  meme milliseconde (reecrits d'un bloc par Codex, sans releve de tokens). Un fil dont tous les appels et
  marqueurs tiennent en moins de 2 s, avec au moins 3 appels, est signale (`timing_unreliable_agents`,
  avertissement de lecture) : ses durees, intervalles et cadences sont ignores (detecteur G). 117 fils de 8
  sessions sont concernes ; leurs appels, statuts et empreintes restent valables.
- Faits de resultat (detecteur G), pour tout appel sauf les editions : `evidence.result_phase`
  (`unavailable`, `in_progress`, `failed`, `done`, `unknown`) et `evidence.state_fp` (empreinte HMAC de
  l'etat : JSON canonique ou texte, horodatages, durees et compteurs de temps ecoule neutralises ; `empty`
  pour une sortie vide ; absente pour un contenu lu, dont l'empreinte de contenu fait foi). Calcules de la
  meme facon par les hooks Claude Code et Codex. Une attente arrivee a echeance garde `evidence.timed_out`.
- Ce que le modele recoit n'est pas ce que l'outil produit (constate le 2026-09-21, session `01a0bf95`) :
  `output_size_bytes` reste la taille BRUTE de la sortie ; s'y ajoutent `evidence.delivered_chars` (longueur de
  `formatted_output`, ce qu'`exec_command` rend au script), `output_truncated` et `evidence.original_token_count`
  quand Codex a coupe la sortie de la commande (`Warning: truncated output (original token count: N)` : 54
  commandes, jusqu'a 195 820 tokens d'origine), et, sur l'observation d'usage de chaque action d'un exec,
  `evidence.exec_delivered_chars`, `exec_images` et `exec_truncated_tokens` (sortie entiere de l'exec coupee AU
  MILIEU au-dela de 12 000 tokens, `...N tokens truncated...` entre points de suspension typographiques : 252 execs
  sur 3 222 ; la fin d'une sortie et le debut de la suivante sont perdus). Un resultat MCP qui contient une image
  encodee (directe, ou dans le JSON d'un bloc de texte) garde `evidence.image_parts` et `text_chars`. Le partage
  des tokens d'une reponse entre les actions d'un exec se fait au prorata de ce qui est LIVRE (texte rendu ; 6 000
  caracteres nominaux par image, mesuree entre 1 088 et 2 265 tokens), plus au prorata du brut. Effet mesure sur
  cette session : 45 appels dont la part change de plus de moitie, 86 372 tokens deplaces sur 20,8 M (0,4 %), somme
  inchangee ; statuts, tailles brutes et empreintes inchanges (6 049 appels sur 6 049).
- Delais demandes (`timeout_ms`, `yield_time_ms`, `timeout_seconds`, `poll_seconds`...) : un nombre, garde en
  clair meme hors liste blanche, et exclu de la cle de comparaison des appels.
- Commandes : `pwsh.exe -Command <script>` ; seul le script est analyse, comme une commande de hook
  (normalisation, masquage des secrets, traduction en unite de travail). Dossier : URL `file:///` ou
  prefixe `\\?\` convertis.
- Tokens : une reponse du modele porte au plus un appel de haut niveau (observe). Par appel : part de
  l'entree non mise en cache (`input_tokens - cached_input_tokens`) de la reponse qui a consomme sa
  sortie, au prorata de la taille des sorties consommees ensemble, plus la part de la sortie de la
  reponse qui l'a emis ; pour un `exec`, repartition sur ses actions au prorata de leurs sorties
  (parts entieres, somme exacte). `usage.emitter_request_id` sert aussi a C.batchable (appels emis
  dans une meme reponse). `usage.emitter_input_tokens` et `emitter_cached_input_tokens` : entree totale de
  la reponse emettrice (non partagee : a compter une fois par reponse), le contexte relu pour decider
  l'appel. Session : dernier releve de chaque fil (principal et sous-agents ; de chaque page d'un fil), sommes.
  Le total d'un fil est date de sa derniere ligne d'activite (pas d'une ligne de reglages tardive) et, bilan du
  fichier plutot qu'action, ne date pas la session (`schema.dates_activity`).
- Sous-agents : rattaches a la session du fil racine (`session_id` du `session_meta`), avec
  `agent_id` = identifiant de leur fil et `agent_type` = role.
- Identifiants d'evenement derives du contenu (fil + identifiant d'appel + phase) : un reimport ne
  cree pas de doublon. Les lots importes sont ecrits dans des segments ; au-dela de
  `rollouts.max_segments` (30) ils sont fusionnes et dedoublonnes.
