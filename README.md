# AgentWatch

AgentWatch observe en local vos sessions Claude Code et Codex. Il montre ce que chaque agent et chaque sous-agent a fait, quand, combien de temps cela a pris et ce que cela a coûté. Il cherche ensuite ce qui peut être économisé.

Trois objectifs :

1. **Économiser des tokens** : où partent les tokens, quels appels pourraient être évités ou regroupés, avec un gain estimé en fourchette.
2. **Améliorer vos serveurs MCP** : coût en tokens des sorties et des définitions, échecs, durées, pagination, sorties trop grosses, serveurs chargés mais inutilisés.
3. **Outiller les tâches répétitives** : séquences d'appels, chaînes MCP, commandes et consignes qui reviennent d'une session à l'autre, avec un brouillon de skill, d'outil MCP ou de règle à relire.

AgentWatch est passif : il ne bloque aucun appel, ne parle jamais au modèle et n'applique aucune recommandation. Tout reste sur la machine. Python 3.11+, bibliothèque standard seule par défaut.

[Démarrage](#démarrage-rapide) · [Console](#la-console-page-par-page) · [Commandes](#commandes) · [Estimations](#comment-les-estimations-sont-calculées) · [Confidentialité](#confidentialité) · [Dépannage](#dépannage) · [Documentation](#documentation)

---

## Démarrage rapide

Depuis le dépôt, sans rien installer :

```bash
git clone https://github.com/Gotman08/agentwatch.git
cd agentwatch
python -m agentwatch
```

Cette commande lance le collecteur continu et la console sur http://127.0.0.1:5330, puis ouvre le navigateur. Ctrl+C (ou `agentwatch stop` depuis un autre terminal) arrête proprement. Relancer la commande alors que la console tourne déjà ouvre simplement la console existante.

Pour avoir la commande `agentwatch` :

```bash
python -m pip install -e .            # Python 3.14+ : lit aussi les rollouts .jsonl.zst
python -m pip install -e ".[zstd]"    # Python 3.11 à 3.13 : ajoute zstandard pour les .jsonl.zst
python -m pip install -e ".[all]"     # zstd + rich (rendu terminal, exports HTML et SVG)
```

Codex écrit ses rollouts compressés (`.jsonl.zst`). Sous Python 3.11 à 3.13 sans l'extra `zstd`, ces fichiers sont ignorés et `doctor` l'indique.

**Premier lancement.** Le collecteur lit tout l'historique de Claude Code et de Codex en arrière-plan : environ 4 à 5 minutes mesurées pour 251 rollouts et 1 000 transcripts. La console est utilisable tout de suite ; la page Santé montre l'avancement.

**Rien à configurer.** Les transcripts Claude Code (`~/.claude/projects`) et les rollouts Codex (`~/.codex/sessions`) sont lus en lecture seule. Les hooks sont optionnels : ils ajoutent des événements absents des journaux, comme les notifications et les demandes de permission (voir [l'installation](docs/installation.md#hooks-optionnels)).

Options de `start` : `--port N` (5330 par défaut), `--no-browser`, `--no-collector`. Dossier de données : `~/.agentwatch`, ou `--home` / `AGENTWATCH_HOME`. Les commandes conseillées dans les messages reprennent votre `--home`.

## La console page par page

Une seule console pour tous les projets. Les projets sont déduits du dossier de travail de chaque session. La console se met à jour en direct.

| Page | Ce que vous y voyez |
|---|---|
| **Accueil** | Cartes « Tokens non cachés + sortie », « Coût estimé », « Gain possible estimé », sessions, appels d'outils, erreurs. « Ce qui consomme le plus » par famille d'outils, serveur MCP, agent et modèle. « Gains possibles » (signalements et tâches répétées) et « Sessions en direct ». Sélecteur de période (aujourd'hui, 7 j, 30 j, tout ; 30 j par défaut) et de projet. Bandeau d'alerte si la collecte va mal. |
| **Sessions** | Recherche et filtres (projet, client, période, en direct). Colonnes : session, client, début, durée, appels, tokens, erreurs, gain possible, état. |
| **Détail d'une session** | Voir ci-dessous. |
| **Tokens** | Tokens non cachés + sortie, entrée lue en cache, écriture en cache, taux de lecture du cache, coût estimé, sessions mesurées. Répartitions, « Sorties les plus relues », reconstructions du cache, sessions les plus consommatrices. |
| **MCP** | Tableaux « Serveurs » et « Outils » : appels, p95, erreurs dures et douces, tokens, octets envoyés au modèle, définitions, outils utilisés sur outils chargés, appels lancés depuis un script. « Conseils » avec gain estimé. |
| **Répétitions** | Motifs classés par gain estimé, avec leurs étapes (mécaniques ou de jugement). Bouton « Générer un brouillon » : skill, outil MCP ou extrait de CLAUDE.md / AGENTS.md, écrit sous `<home>/exports/proposals`. Rien n'est installé ni activé. |
| **Santé** | Collecteur, collecte par client, lecture du store, analyse en arrière-plan, stockage, flux en direct, agrégats, versions. Avancement du premier rattrapage. Réglages ignorés signalés ici : `config.json` illisible, valeurs `collector.*` ou `console.*` invalides. |
| **Chat** | Consulter Codex ou Claude sur une session ou un projet. Vous choisissez le contexte (sections, appels récents, budget en caractères) ; « Préparer le contexte » montre le JSON exact avant l'envoi. Consultation seule, sans outil d'exécution. |
| **Carte** | Carte AgentTrail du projet : plan, composants, fichiers touchés. Demande Node.js 20+. Son état vit sous `<home>/console`, jamais dans le projet. |

**Détail d'une session.** En tête : tokens, coût, gain possible, durée, appels, agents, et les boutons « Discuter de cette session », « Recalculer », export JSON et Markdown.

- **Chronologie** : un diagramme de Gantt avec une ligne par agent et sous-agent. Les appels sont colorés par catégorie (lecture, recherche, liste, modification, écriture, shell, MCP, sous-agent, web, autre, inconnu), les échecs sont marqués, les requêtes du modèle forment une bande à part. Zoom jusqu'à 100 ms à la molette, glisser pour se déplacer, double-clic pour revenir.
- **Agents et sous-agents** : l'arbre de délégation.
- **Où part le temps** : par ligne, modèle, outils, attente, échecs, avant exécution, inactif.
- **Tokens** : non cachés, sortie, cache, coût ; par famille, serveur MCP, modèle et agent ; sorties les plus relues.
- **Gains possibles** : un signalement par carte, avec confiance, proposition, contre-indications, preuves et méthode. Boutons « Utile » et « Faux positif ».
- **Appels** : tableau filtrable (texte, agent, outil, MCP, statut, modèle) avec le détail de chaque appel.

Les grosses sessions (2 000 appels ou plus) se rafraîchissent toutes les 10 à 30 s, plus le temps d'analyse. Détails, routes de l'API et limites : [docs/console.md](docs/console.md).

## Ce qui est détecté

Huit détecteurs déterministes. Chaque signalement donne ses preuves, sa confiance, ses contre-indications et un gain estimé quand il est calculable.

| Détecteur | Problème observé | Correction proposée |
|---|---|---|
| A — Travail refait | Même fichier relu (`Read`, `cat`, `Get-Content`), recherche, test ou build relancé sans changement | Réutiliser un résultat encore valide, cibler la vérification |
| B — Boucles d'erreurs | Même échec répété sans correction observable | Diagnostiquer la cause avant de réessayer |
| C — Appels regroupables | Lectures indépendantes émises dans des réponses successives du modèle | Les émettre ensemble, ou un outil multi-cibles |
| D — Automatisation candidate | Séquence récurrente avec des étapes mécaniques | Script, skill ou outil ; garder les étapes de jugement |
| E — Capacité structurée manquante | Service externe piloté par `ssh`, SLURM, `curl`, `gh`, cloud, Docker | Outil MCP adapté, ou contrat de l'outil à créer |
| F — Consignes répétées | Instructions redonnées à la main | Règle dans CLAUDE.md (Claude Code) ou AGENTS.md (Codex), ou skill |
| G — Répétitions et attentes | Sondages, relances, attentes trop courtes, sondage lent | Cadence adaptée, attente bloquante, délai allongé |
| H — Usage MCP | Pages demandées une par une, appels MCP d'une même réponse exécutés en série, sorties trop grosses | Pages plus grandes ou tout en une fois ; appels indépendants lancés ensemble ; sortie paginée, filtrée ou résumée |

Règles, seuils et contre-exemples : [docs/detectors.md](docs/detectors.md).

## Commandes

`agentwatch` sans argument équivaut à `agentwatch start`. Depuis le dépôt sans installation, remplacez `agentwatch` par `python -m agentwatch`.

| Commande | Rôle |
|---|---|
| `start [--port N] [--no-browser] [--no-collector]` | Collecteur continu + console + navigateur. Commande par défaut. |
| `stop [--port N]` | Arrêter la console et le collecteur de ce dossier, où qu'ils aient été lancés. |
| `console` | Ancien nom de `start`. |
| `collect [--once \| --backfill]` | Collecteur seul, au premier plan. `--once` : un passage. `--backfill` : tout l'historique maintenant, avec progression. |
| `doctor` | Diagnostic : zstd, état du collecteur, état de chaque client, hooks, incidents. |
| `sessions [--client C] [--limit N \| --all] [--json]` | Lister les sessions, la plus récente d'abord (30 par défaut en texte, toutes en JSON). |
| `report --latest \| --session S [--format F] [--rank recoverable\|confidence]` | Rapport d'une session : markdown, json (1.2), json-refs (2.0), rich, html, svg. |
| `mcp [--days 30] [--client] [--project] [--session] [--format] [--out]` | Serveurs MCP sur plusieurs sessions : coût, échecs, durées, conseils. |
| `proposals [--days 0] [--min-sessions 3] [--draft RANG\|CLÉ] [--draft-dir D]` | Tâches répétitives à outiller ; `--draft` écrit un brouillon. |
| `trends [--days 7] [--min-sessions 2]` | Gaspillages récurrents par motif, projet, client et session. |
| `compare --at INSTANT` | Avant / après une correction, avec intervalle de confiance. |
| `inspect`, `claude-context` | Exports détaillés d'une session (texte en clair masqué), fenêtres de contexte Claude. |
| `import-transcripts --all \| --session S \| --latest` | Lire les transcripts Claude Code (incrémental avec `--all`). |
| `import-rollouts [--days N \| --all] [--thread T] [--stop-follow]` | Lire les rollouts Codex ; `--stop-follow` arrête le collecteur ou l'ancien suivi. |
| `prune [--days N] [--dry-run]` | Supprimer les sessions anciennes. Toujours manuel. |
| `configure --client C [--scope user\|project\|local] [--apply] [--blocking-hooks]` | Installer les hooks (optionnels). Dry-run par défaut. |
| `uninstall --client C [--apply]` | Retirer uniquement les hooks AgentWatch. |
| `feedback`, `compact`, `replay`, `ingest`, `self-test`, `bench`, `import-usage`, `agenttrail` | Outils annexes, voir [l'installation](docs/installation.md#commandes). |

Avant `sessions`, `report`, `trends` et `compare`, la CLI rattrape les rollouts et transcripts nouveaux ou modifiés, sauf si le collecteur tourne déjà. Un fichier jamais vu n'est lu à ce moment-là que s'il a changé dans les 7 derniers jours (`rollouts.days`, `transcripts.days`) ; le collecteur, lui, lit tout.

Exemples :

```bash
agentwatch report --latest --format markdown --out rapport.md
agentwatch mcp --days 30
agentwatch proposals --draft 1
agentwatch trends --days 7 --client codex
```

## Comment les estimations sont calculées

**Unité principale : « tokens non cachés + sortie »**, c'est-à-dire l'entrée non lue en cache plus la sortie. L'entrée lue en cache est montrée à part : elle coûte environ 10 % du prix d'entrée. Les tokens viennent des relevés des clients (transcripts, rollouts), pas d'une estimation.

**Ce qui est estimé, et marqué comme tel** :

- la taille des définitions d'outils (octets / 4) ;
- le coût en dollars ;
- les gains possibles.

**Fourchettes basse / haute.** Chaque gain est une fourchette :

- supprimer un appel inutile : en bas, ce qu'il a ajouté au contexte, relu par les requêtes suivantes (part non cachée) ; en haut, l'appel entier ;
- regrouper des appels : en bas, 0 token non caché ; en haut, la sortie des réponses intermédiaires évitées.

Le temps gagné compte la durée des appels supprimés plus les allers-retours évités, multipliés par la latence médiane du modèle. Les signalements qui se recouvrent ne sont comptés qu'une fois. Les étapes de jugement (D), les détecteurs E et F ne sont pas chiffrés.

**Prix publics datés.** Le coût utilise les tarifs publics de `PRICING` dans `agentwatch/reports/tokens.py`, datés du 2026-12-07, avec leurs sources (platform.claude.com, developers.openai.com). Un modèle absent du tableau reste sans prix ; il n'est jamais rapproché d'un voisin. Non modélisés : résidence des données, mode rapide, traitement par lots, niveaux priorité / flex. Le tableau est à revoir à chaque changement de tarif.

Détails : [docs/detectors.md](docs/detectors.md#estimations-et-classement) et [docs/replacements.md](docs/replacements.md).

## Confidentialité

- **Local** : collecte, analyse et console restent sur la machine. La console n'écoute que sur 127.0.0.1.
- **Lecture seule** : rien n'est jamais écrit dans les projets observés, ni dans `~/.claude` ou `~/.codex`, sauf les entrées de hooks (et leur sauvegarde `.bak-agentwatch-*`) quand vous lancez vous-même `configure --apply`, et leur retrait par `uninstall --apply`. Tout l'état est sous `~/.agentwatch`.
- **Pas de texte conservé** : des transcripts et rollouts, seuls des nombres, des identifiants et des empreintes HMAC locales sont gardés. Les prompts de délégation (Agent) ne laissent qu'une empreinte et des longueurs. Les motifs répétés sont reconnus par empreintes, sans texte.
- **Chat** : poser une question envoie au fournisseur choisi (Codex ou Claude) le message et le contexte que vous avez prévisualisé.
- **Exports détaillés** : `inspect` et les brouillons peuvent contenir du texte en clair. Relisez-les avant de les partager ; le masquage des secrets est heuristique.

Détails : [docs/privacy.md](docs/privacy.md).

## Dépannage

Commencez toujours par :

```bash
agentwatch doctor
```

| Symptôme | Cause et correction |
|---|---|
| Rollouts Codex `ILLISIBLES` dans `doctor` | Pas de support zstd. `pip install -e ".[zstd]"` (ou `pip install zstandard`), ou Python 3.14+. |
| Collecteur `never` ou `stopped` | Il ne tourne pas : `agentwatch start`. |
| Collecteur `stalled` | Verrou tenu mais aucun passage récent : voir `~/.agentwatch/logs/collector.log`, puis relancer. |
| Collecteur `follow` | L'ancien suivi Codex seul tourne : `agentwatch import-rollouts --stop-follow`, puis `agentwatch start`. |
| Collecteur `busy` | Un import ponctuel (avant un rapport) tient le verrou : attendre la fin. |
| Client `stale` | Le client a été actif mais aucun événement récent : vérifier que le collecteur tourne. |
| Client `partial` | Hooks installés pour un seul projet et transcripts non lus : `agentwatch start`, ou hooks en portée `user`. |
| Client `off` | Ni hooks ni lecture des journaux pour ce client (`transcripts.auto_import` ou `rollouts.auto_import` désactivé, source retirée de `collector.sources`) : réactiver dans `config.json`, puis `agentwatch stop` et `agentwatch start` (la config n'est lue qu'au lancement). |
| « Le port 5330 n'est pas disponible » | Un autre programme l'utilise. Le message propose le port libre suivant : `agentwatch start --port 5331`. |
| Le disque se remplit | `prune` est toujours manuel. Lancez d'abord `agentwatch prune --dry-run` : sur un vrai historique, 30 jours de rétention suppriment souvent la plupart des sessions. Augmentez `retention_days` si besoin. |

Anciennes versions : les dossiers `<projet>/.agentwatch/` et `~/.agentwatch-console` de l'ancienne console par projet ne servent plus. Vous pouvez les supprimer à la main ; leurs marques et conversations ne sont pas reprises.

## Vérification

```bash
python -m unittest discover -s tests -t .
python -m agentwatch self-test
```

Problèmes et contributions : [issues GitHub](https://github.com/Gotman08/agentwatch/issues), avec le client, sa version et un cas reproductible sans secret.

## Documentation

| Guide | Contenu |
|---|---|
| [Console](docs/console.md) | Pages, mises à jour en direct, API locale, état et limites |
| [Installation](docs/installation.md) | Réglages, hooks, santé, rétention, dossier de données, désinstallation |
| [Détecteurs](docs/detectors.md) | Règles A à H, seuils, estimations, classement |
| [Remplacements](docs/replacements.md) | Contrats, préconditions, attentes, exports JSON |
| [Architecture](docs/architecture.md) | Sous-systèmes, collecteur, persistance |
| [Événements](docs/events.md) | Schéma commun, champs conservés, imports |
| [Compatibilité](docs/compatibility.md) | Versions vérifiées, formats lus, surcharge |
| [Confidentialité](docs/privacy.md) | Masquage, empreintes HMAC, champs autorisés |
| [AgentTrail Map](docs/agenttrail.md) | Carte et relais AgentTrail |
| [Contexte Claude](docs/claude-context.md) | Requêtes uniques, reprises et compactions |
| [Inspection des runs](docs/run-inspection.md) | Notifications, champs, frontières historiques |
| [Rapport synthétique](examples/reports/session-synthetique.md) | Exemple complet de signalements et de preuves |
