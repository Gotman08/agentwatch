# Console AgentWatch

Une seule console locale pour tous les projets et les deux clients (Claude Code, Codex). Elle lit le store du
collecteur, analyse chaque session en arriere-plan et se met a jour en direct. Elle n'ecrit jamais dans un dossier de
projet observe.

## Demarrer

```bash
python -m agentwatch            # ou : agentwatch start
```

Collecteur continu + console sur `http://127.0.0.1:5330/`, puis ouverture du navigateur.

| Option | Effet |
|---|---|
| `--port N` | Port local (defaut 5330, 127.0.0.1 seulement). |
| `--no-browser` | Ne pas ouvrir le navigateur. |
| `--no-collector` | Console seule : lit le store sans lancer le collecteur. |
| `--home D` (option globale) | Dossier de donnees (defaut `$AGENTWATCH_HOME` ou `~/.agentwatch`). |

`agentwatch console` est l'ancien nom de `start`. Ses anciennes options `--state-dir` et `--project-dir` sont
acceptees mais sans effet. `examples/console.ps1` lance la console au premier plan sous Windows.

Codes de sortie :

- `0` : arret propre (Ctrl+C, `agentwatch stop` ou `POST /api/shutdown`), ou console de ce dossier deja lancee (sur
  son port, enregistre dans `<home>/console/console.json`) : elle est simplement
  ouverte dans le navigateur ;
- `2` : port occupe (le message dit qui l'occupe et propose le port libre suivant, a passer avec `--port`), ou une
  autre console tient deja ce dossier de donnees.

Le collecteur integre redemarre 30 s apres un echec. Ses etats, visibles sur la page Sante : running, standby,
starting, stopped, disabled.

## Etat sous `<home>/console`

| Element | Contenu |
|---|---|
| `console/console.sqlite3` | Base unique (WAL, schema version 3) : observations copiees du store et dedoublonnees par `event_id` (compressees), appels, agents, requetes, resultats d'analyse par session, agregats, contextes et conversations du chat, sorties relues. |
| `console/projects/<cle>/map` | Etat, journal et log de la carte AgentTrail d'un projet. |
| `console/console.json` | Processus et port de la console en marche (ecrit au demarrage, retire a l'arret) : `agentwatch start` et `agentwatch stop` la retrouvent sur son port. |
| `exports/proposals/` | Brouillons generes depuis la page Repetitions (un dossier neuf par brouillon). |

Les projets sont deduits du dossier de travail de chaque session (`project_dir`, sinon `cwd`), sans registre de
racines. Une session sans dossier va dans "Sans projet".

Une session supprimee du store (`agentwatch prune`, purge manuelle) disparait de la console au rescan complet suivant
(toutes les 60 s).

**Migration depuis la console par projet.** Les anciens dossiers `<racine>/.agentwatch/` et `~/.agentwatch-console`
ne sont plus lus. Les observations sont relues depuis le store. En revanche, les avis, conversations et changements de
fichiers enregistres par racine ne sont pas repris. Ces dossiers peuvent etre supprimes a la main.

Au premier demarrage d'une nouvelle version de l'analyse (`WORKER_VERSION` 5), toutes les sessions sont recalculees
en arriere-plan.

## Pages

Navigation : Accueil, Sessions, Tokens, MCP, Repetitions, Sante, Chat, Carte. Accueil, Tokens et MCP ont un selecteur
de portee : periode (aujourd'hui, 7 j, 30 j, tout ; 30 j par defaut dans l'interface) et projet.

**Accueil**

- Cartes : "Tokens non caches + sortie", "Cout estime", "Gain possible estime", sessions, appels d'outils, erreurs.
- "Ce qui consomme le plus" : par famille d'outils, serveur MCP, agent et modele.
- "Gains possibles" (signalements et taches repetees) et "Sessions en direct".
- Bandeau de sante quand la collecte d'un client n'est pas a jour.

**Sessions**

- Recherche et filtres : projet, client, periode, en direct. Pagination par curseur.
- Colonnes : Session, Client, Debut, Duree, Appels, Tokens, Erreurs, Gain possible, Etat.

**Detail d'une session**

- Cartes : tokens, cout, gain possible, duree, appels, agents.
- Boutons : "Discuter de cette session", "Recalculer", telechargement JSON et Markdown.
- "Chronologie" : Gantt sur canvas, une ligne par agent. Appels colores par categorie (Lecture, Recherche, Liste,
  Modification, Ecriture, Shell, MCP, Sous-agent, Web, Autre, Inconnu), echecs marques, requetes du modele dans une
  bande. Zoom jusqu'a 100 ms (molette), deplacement par glisser, double-clic pour revenir.
- "Agents et sous-agents" : arbre de delegation.
- "Ou part le temps" : par ligne, budget Modele / Outils / Attente / Echecs / Avant execution / Inactif.
- "Tokens" : non caches, sortie, lecture et ecriture du cache, cout, taux de lecture du cache ; par famille, MCP,
  modele et agent ; "Sorties les plus relues" ; reconstructions du cache.
- "Gains possibles" : une carte par signalement (confiance, proposition, contre-indications, preuves, methode).
  Boutons Utile, Faux positif, Effacer l'avis.
- "Appels" : tableau filtrable (texte, agent, outil, MCP, statut, modele, ordre, fenetre visible du Gantt), detail
  d'un appel, et relecture de sa sortie depuis le journal natif (masquee, gardee sous `<home>/console`).
- Si la session depasse la limite d'analyse, une note l'indique : "Analyse limitee aux N derniers evenements...".

**Tokens**

- Cartes : Tokens non caches + sortie, Entree lue en cache, Ecriture en cache, Lecture du cache, Cout estime,
  Sessions mesurees.
- Repartitions, "Sorties les plus relues", "Cache", "Sessions les plus consommatrices".

**MCP**

- Tableaux "Serveurs" et "Outils" : Appels, p95, Erreurs dures / douces, Tokens, Octets vers le modele, Definitions,
  Utilises / charges, En script.
- "Conseils" avec gain estime : serveur inutilise, definitions lourdes, appels lents, contrat d'erreur, pagination,
  sorties trop grosses.

**Repetitions**

- Cartes : Motifs, Gain possible estime, Etapes mecaniques.
- "Motifs classes par gain estime", avec leurs etapes.
- Bouton "Generer un brouillon" : ecrit SKILL.md, mcp_tool.json et/ou un extrait CLAUDE.md / AGENTS.md dans un dossier
  neuf sous `<home>/exports/proposals`. Brouillons a relire : rien n'est installe ni active.

**Sante**

- Panneaux : Collecteur, Collecte par client, Lecture du store, Analyse en arriere-plan, Stockage, Flux en direct,
  Agregats, Versions.
- Badges de collecte : ok "Collecte a jour", stale "En retard", partial "Partielle", off "Desactivee".
- Avancement du rattrapage de l'historique au premier lancement.
- Reglages `console.*` invalides : remplaces par leur valeur par defaut et signales ici.
- Analyse : la derniere erreur affichee est une erreur en cours ; resolue (tour suivant sans erreur, session analysee
  ou retiree), elle disparait et reste lisible dans `/api/health` (`analysis.past_error`, avec son heure).

**Chat**

- Consulter Codex ou Claude (CLI installees) sur une session ou un projet.
- Choix du contexte : sections, appels recents, budget en caracteres. "Preparer le contexte" montre le JSON exact
  avant l'envoi ; ce contexte est garde avec le message et relisible plus tard.
- Contextes prepares supprimes apres 24 h, ou au-dela de 100.
- Consultation seule : Codex en sandbox read-only avec la configuration utilisateur ignoree ; Claude en safe-mode avec
  une liste d'outils vide. Les traces sont traitees comme des preuves, pas comme des instructions.

**Carte**

- Carte AgentTrail du projet (plan, composants, fichiers touches), lancee a la demande. Node.js 20+ requis.
- Renderer repris sous licence MIT a la revision `e4ba2daa270abd7ecb51565bbfb12386f47ea418`, livre dans
  `agentwatch/console/vendor/agenttrail/`.
- La carte observe le dossier du projet sans y ecrire : son etat vit sous `<home>/console/projects/<cle>/map`. Si ce
  dossier d'etat tombait dans le projet, la carte est refusee avec un message.

## Mises a jour en direct

Le navigateur ouvre un flux Server-Sent Events (`/api/stream`) et se reconnecte seul, avec un delai croissant.

| Evenement | Sens |
|---|---|
| `hello` | Connexion etablie, avec l'etat de sante. |
| `session` | Une session a change (lecture ou analyse). |
| `sessions` | Beaucoup de sessions ont change : une liste d'identifiants (au plus 50). |
| `health` | L'etat de sante a change. Pousse seulement si au moins un client est connecte. |
| `resync` | Des evenements ont ete perdus (client lent, reconnexion) : la page recharge ses donnees. |

Un commentaire de battement part toutes les 15 s. Au plus 16 flux ouverts a la fois.

Rythme des mises a jour :

- Une session est "en direct" si elle a recu un evenement depuis moins de 600 s (`console.live_window_s`). Comme
  pour `sessions`, des reglages de fil appliques apres coup, un total de fil Codex ou un import date du moment de
  l'import ne datent pas la session (ordre de la liste, periode, en direct).
- Une session vivante est reanalysee au plus toutes les 2 s sous 2 000 appels, 10 s de 2 000 a 10 000, 30 s au-dela
  (`console.intervals_s`, `console.size_thresholds`). Une session inactive est analysee une fois, quand sa lecture
  n'a pas bouge depuis 2 s (`console.settle_s`).
- La session ouverte dans l'interface passe en premier pendant 60 s (`console.focus_s`). Une seconde boucle d'analyse
  traite les petites sessions pendant qu'une grosse est en cours.
- Agregats recalcules au plus toutes les 5 s (Accueil), 10 s (Tokens), 15 s (MCP), 60 s (Repetitions). Une portee
  (projet, periode) non consultee depuis 6 h est retiree du cache.
- Une erreur d'analyse ne fige pas une session : nouvel essai avec delai croissant de 5 s a 600 s
  (`console.retry_base_s`, `console.retry_max_s`).

## API locale

Toutes les routes sont sur `127.0.0.1`. Les reponses sont en JSON sauf mention.

Vues multi-sessions :

| Route | Role |
|---|---|
| `GET /api/bootstrap` | Donnees de demarrage de l'interface. |
| `GET /api/projects` | Projets deduits des sessions. |
| `GET /api/health` | Sante (collecteur, clients, store, analyse). `?refresh=1` force le calcul ; sinon cache de 5 s. Ne liste plus les projets. |
| `GET /api/stream` | Flux SSE (voir plus haut). |
| `GET /api/overview`, `/api/tokens`, `/api/mcp` | Agregats. `?period=today\|7d\|30d\|all&project=`. Renvoient `stale`, `generation`, `duration_ms`. Projet inconnu : 404. |
| `GET /api/repetitions` | Taches repetees entre sessions. |
| `POST /api/repetitions/<cle>/draft` | Ecrire un brouillon sous `<home>/exports/proposals`. |

Sessions :

| Route | Role |
|---|---|
| `GET /api/sessions` | Liste. Filtres `project`, `client`, `text`, `period`, `live`, `ids` ; `limit` (200 au plus), `cursor`. |
| `GET /api/sessions/<id>` | Detail d'une session (donne aussi la priorite d'analyse a cette session). |
| `GET /api/sessions/<id>/calls` | Appels. Filtres `agent`, `tool`, `mcp`, `status` (`failure` = tous les echecs), `model`, `text`, `since_ns`, `until_ns`, `ids` (200 au plus) ; `limit` (500 au plus), `order`, `cursor`, `fields=lite`, `facets=1`. |
| `GET /api/sessions/<id>/calls/<ref>` | Detail d'un appel. |
| `GET /api/sessions/<id>/lanes` | Intervalles du Gantt. `since_ns`, `until_ns`, `limit` (20 000 au plus), `cursor`. |
| `GET /api/sessions/<id>/findings/<fid>` | Detail d'un signalement. |
| `POST /api/sessions/<id>/analyse` | Recalcul immediat, hors debounce. |

Carte, chat et projet :

| Route | Role |
|---|---|
| `GET /api/map?project=` | Disponibilite de la carte et sa raison si elle est refusee. |
| `GET /p/<projet>/map` | Page de la carte. |
| `POST /api/context` | Preparer un contexte de chat : `{session}` ou `{project}`. |
| `POST /api/chat` | Envoyer un message avec un contexte prepare. |
| `GET /api/projects/<p>/report/<sid>` | Rapport complet a telecharger. JSON envoye en flux par defaut ; `?format=md` pour le Markdown, refuse au-dela de 32 Mo de JSON. |
| `GET /api/projects/<p>/conversations`, `/conversation/<id>`, `/message-context/<id>` | Conversations du chat et contexte exact d'un message. |
| `POST /api/projects/<p>/source` | Relire la sortie d'un appel depuis le journal natif (20 000 caracteres par defaut, 200 000 au plus). |
| `POST /api/projects/<p>/cancel` | Annuler une reponse de chat en cours. |
| `POST /api/projects/<p>/feedback` | Marquer un signalement : pertinent, faux positif, ou effacer. |
| `POST /api/shutdown` | Arreter la console. |
| `GET /whoami` | Identite de la console (sert a reconnaitre une console deja lancee sur le port). |

Retirees : `/api/aggregates` et l'ancienne API par racine.

Securite : liaison sur 127.0.0.1 seulement, en-tete Host limite a `127.0.0.1` et `localhost`, cookie de session,
politique CSP.

## Limites

- **Grosses sessions.** Au-dela de 2 000 appels, une session vivante se rafraichit toutes les 10 a 30 s, plus le
  temps d'analyse (3,3 s mesurees a 5 300 appels, 9 s a 12 000). Les evenements de hooks et les sessions de moins de
  2 000 appels apparaissent en 2,33 s au plus.
- **Limite d'analyse.** L'analyse d'une session garde les 50 000 derniers evenements d'appel
  (`console.analysis_event_limit`, minimum 100). Les marqueurs de session et les releves de tokens sont tous gardes.
  L'ancienne cle `console_analysis_event_limit` (au premier niveau de config.json) est encore acceptee. Augmenter la
  limite augmente le cout des detecteurs et la memoire.
- **Taille.** La base de la console peut depasser la taille du store. Le detail d'une session de 14 000 appels peut
  peser environ 3,1 Mo ; son rapport JSON complet, 113 Mo (d'ou le refus du Markdown au-dela de 32 Mo).
- **Projets.** Des espaces de travail Codex imbriques (workers) apparaissent comme des projets distincts.
- **Sous-agents.** Les sous-agents des workflows Claude sont souvent sans parent connu : ils apparaissent sans
  rattachement dans l'arbre.
- **Erreurs douces.** Le comptage des erreurs "douces" (sortie qui ressemble a une erreur) est une heuristique ; il
  peut surestimer sur des outils qui lisent des journaux.
- **Analyse partielle.** Une section d'analyse absente de cette version s'affiche "indisponible" ; le reste est
  publie.
- **Tokens.** Les tokens sont des releves du client. Chaque session appartient a un seul projet (son dossier de
  travail) : ses tokens ne sont pas repartis entre plusieurs projets. Les couts et gains sont des estimations (voir
  [detectors.md](detectors.md#estimations-et-classement)).
- **Chat.** Le contexte choisi est envoye au fournisseur uniquement a l'envoi. Le masquage des secrets suit des motifs
  connus et ne garantit pas de tout detecter.
