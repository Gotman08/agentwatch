# Confidentialite

## Principes

- La collecte et les analyses passives restent locales. La console propose aussi un chat
  explicite : le contexte choisi est transmis au fournisseur selectionne lors de l'envoi
  (voir la section Console ci-dessous).
- Tout l'etat vit sous le dossier de donnees (`~/.agentwatch` par defaut). Rien n'est jamais
  ecrit dans les projets observes, ni dans `~/.claude` ou `~/.codex`, sauf les entrees de hooks
  quand vous lancez `configure --apply` (avec sauvegarde), et leur retrait par `uninstall --apply`.
- Liste de champs autorises : seuls les parametres enumeres par outil sont conserves en
  clair (voir `docs/events.md`). Les autres cles ne sont gardees que sous forme
  `nom + empreinte de la valeur`.
- Jamais conserves par defaut : prompts (seule la longueur), reponses du modele, contenus
  de fichiers lus ou ecrits (seules longueur et empreinte), sorties de commandes, variables
  d'environnement. `transcript_path` (Claude Code) est conserve masque par `~` : il ne sert
  qu'a retrouver le transcript a lire.
- Consigne d'une delegation a un sous-agent (outil Agent/Task) : seulement une empreinte HMAC
  (`params.prompt_fp`, texte aux espaces normalises) et des longueurs (`prompt_chars`,
  `description_chars`). Elle sert a reconnaitre une meme delegation d'une session a l'autre.
- Notifications et demandes de permission (hooks Claude Code) : type, longueurs, outil et
  empreinte de l'entree ; jamais le message.
- Les extraits de sortie (`detailed_excerpts`) sont bornes (`detailed_excerpt_chars`) et
  desactives par defaut ; ils passent aussi par le masquage.

## Masquage des secrets

Applique avant toute ecriture, y compris dans les diagnostics, en une seule passe (un
remplacement n'est jamais re-analyse). Motifs : cles AWS, jetons GitHub, cles `sk-*`,
jetons Slack, JWT, cles Google, blocs PEM, `user:motdepasse@` dans les URL, valeurs
suivant `api_key`, `token`, `password`, `authorization`, `Bearer`, etc., et signatures
d'URL presignees (`signature`, `credential`, `sig` : GCS `x-goog-*`, S3 `X-Amz-*`, CloudFront,
Azure SAS). Constate le 2026-09-19 : des URL d'envoi GCS presignees avaient ete conservees en
clair depuis un rollout Codex ; masquage corrige et donnees reimportees. Les URL de
WebFetch perdent leur requete et leur fragment.

Une valeur masquee devient `<secret:xxxxxxxxxx>` ou `xxxxxxxxxx` est le debut de son
empreinte HMAC : deux secrets differents donnent deux marqueurs differents, donc les
comparaisons (repetition de commande) restent possibles sans fabriquer de doublons.

Le masquage est heuristique : un secret d'une forme inconnue peut passer. Verifiez les
rapports avant de les partager.

## Empreintes HMAC

- Cle de 32 octets tiree au premier evenement, stockee dans `<home>/keys/hmac.key`
  (droits 0600 sur POSIX ; sous Windows, protection par le dossier utilisateur).
- Utilisee pour : empreintes d'entree et de resultat, contenus d'edition, valeurs de
  parametres non autorises, marqueurs de secrets, etat d'un resultat (`state_fp`, calcule apres avoir
  neutralise horodatages et durees) et paragraphes des messages.
- Faits derives d'un resultat sans en garder le texte : phase (`unavailable`, `in_progress`, `failed`,
  `done`), lue dans des champs d'etat ou en tete de sortie. Les delais demandes a un outil (`timeout_ms`,
  `yield_time_ms`...) sont des nombres gardes en clair.
- Comparaison : deux empreintes egales signifient des contenus identiques au moment des
  appels (pas une equivalence semantique). Deux dossiers de donnees ont des cles
  differentes : leurs empreintes ne sont pas comparables entre elles.
- Limite : quiconque possede la cle et une hypothese de contenu peut verifier si elle
  correspond a une empreinte. La cle ne doit jamais etre exportee avec les rapports.

## Dossier utilisateur

`mask_home_dir` (defaut : vrai) remplace le prefixe du dossier utilisateur par `~` dans
les chemins conserves. Les chemins relatifs au projet sont stockes relatifs.

## Console et chat explicite

La console garde son etat sous `<home>/console/` (base `console.sqlite3`, etat des cartes
sous `projects/<cle>/map`), jamais dans un dossier de projet. Les observations y sont des
copies du store, deja masquees : les empreintes ne sont pas recalculees. Elle n'ecoute que
sur 127.0.0.1 (en-tete Host limite a `127.0.0.1` et `localhost`, cookie de session, CSP).
Les anciens dossiers `<racine>/.agentwatch/` et `~/.agentwatch-console` de la console par
projet ne sont plus lus ; ils peuvent etre supprimes a la main.

Relire la sortie d'un appel (detail d'un appel, "capture output") : la source native est
relue en lecture seule et son identite est verifiee. Un extrait borne, avec ses motifs connus
de secrets masques, est conserve dans la base de la console. Ce stockage explicite est
distinct de la collecte normalisee qui ne conserve pas les sorties par defaut.

Le **Chat** conserve les messages saisis, les reponses et le contexte exact joint, dans la
base de la console, rattaches au projet. Le contexte peut contenir le plan, les observations, les rapports, les appels
et les extraits choisis. Sa previsualisation indique les sections, reductions et omissions.
Il est transmis au fournisseur Codex ou Claude choisi, via sa CLI et son authentification
existantes, uniquement lors de l'envoi. Le prompt n'est pas ecrit dans le journal du serveur.

Les donnees de projet sont traitees comme des preuves, pas comme des instructions.
Les outils d'execution, MCP, hooks et personnalisations du projet sont desactives dans
le chat de consultation ; il ne peut pas modifier les fichiers du projet. Le masquage
reste heuristique et n'est pas une garantie de detection de tout contenu sensible.
Voir [le fonctionnement et les bornes de la console](console.md).

## Journaux natifs des clients

- Transcripts Claude Code : lus en continu par le collecteur (`agentwatch start`), par
  `import-transcripts` et par le rattrapage avant les commandes (`transcripts.auto_import`),
  jamais par le hook, en lecture seule. Toute la session en est tiree (appels, tours,
  compactions, sous-agents, usage par requete), mais chaque appel passe par l'adaptateur et le
  masquage du hook : memes champs conserves qu'un evenement de hook. Messages et invites :
  role, longueurs, empreintes HMAC des paragraphes et signatures MinHash (comme pour les
  rollouts ci-dessous), jamais le texte. Inventaire du contexte (definitions d'outils, outils
  differes, liste des skills) : nombres, tailles et empreinte des noms. L'etat de lecture
  (`<home>/import/claude-transcripts*`) ne garde aucun texte : l'entree d'un appel encore ouvert
  est relue dans le transcript au passage suivant. Le fichier n'est jamais modifie ni copie.
- Rollouts Codex (`.jsonl` et `.jsonl.zst`) : lus en continu par le collecteur, par
  `agentwatch import-rollouts` et, par defaut, avant `sessions`, `report`, `trends` et `compare`
  (`rollouts.auto_import`), jamais par le hook, en lecture seule. Chaque
  action passe par l'adaptateur et le masquage du hook : memes champs conserves qu'un evenement
  de hook (commande normalisee et masquee, parametres de la liste blanche, resume d'erreur borne
  et masque, empreintes). Ni prompt, ni reponse, ni raisonnement, ni code `exec`, ni sortie
  reussie ne sont conserves. Messages (utilisateur, developpeur, entre agents, consignes aux
  sous-agents) : role, longueur et empreintes HMAC courtes (16 caracteres) de chaque paragraphe
  d'au moins 40 caracteres, pour reperer une consigne repetee sans la stocker. Messages de l'utilisateur,
  entre agents et consignes aux sous-agents : en plus, une signature de similarite par paragraphe (MinHash de
  ses mots tronques, chaque mot passe par un hachage cle derive de la cle locale), pour reconnaitre une
  consigne reformulee sans garder le texte ; sans la cle elle ne revele rien, avec la cle on ne peut que
  verifier une hypothese de contenu, comme pour les empreintes. Commentaires de l'agent :
  en plus, des categories fixes de raison annoncee (`retry`, `wait`, `unavailable`...), reconnues par motifs
  dans le texte, qui n'est pas conserve. `AGENTS.md` et
  skills injectes : longueur et empreinte. Reglages du fil (modele, effort et resume du raisonnement, politique
  d'approbation, niveau de service, personnalite, mode de collaboration) : valeurs courtes en clair. Raisonnement :
  tailles seulement (resume, contenu chiffre, texte brut), jamais le texte. Recherches web et recherches d'outils :
  ni requete ni adresse en clair (empreinte de l'entree seulement), type d'action et nombres de resultats. Image
  generee : taille seulement. Mode vocal : type, role, identifiants, longueur du texte transcrit. Source de chaque
  evenement : nom du rollout, numero de ligne, octet. L'etat de lecture (`<home>/import/`) ne contient que
  des offsets, des identifiants, des compteurs et, pour reconnaitre un meme message ecrit deux fois par Codex,
  les empreintes HMAC courtes (16 caracteres) des 20 derniers textes de messages de chaque fil et les
  marqueurs deja calcules (longueurs, empreintes) des elements de message en attente de rapprochement ;
  jamais un texte.
- Export detaille (`agentwatch inspect`) : sur demande explicite seulement, relit les rollouts Codex ou les
  transcripts Claude Code (`--client claude-code`) d'une session et
  ecrit un fichier LOCAL lisible (consignes, messages, arguments, scripts, sorties, erreurs), secrets masques par
  les memes motifs que la collecte, textes bornes. Ce detail n'entre jamais dans le stockage d'AgentWatch, n'est
  envoye nulle part, et reste en clair dans le fichier : a relire avant tout partage. Le raisonnement brut que
  le client ecrit en clair n'est inclus qu'avec `--reasoning` ; le raisonnement chiffre reste illisible.
  L'inspection Claude ne declenche pas l'import des rollouts Codex. Les exports detailles sont distincts
  des evenements anonymises ; les chemins et references de lignes permettent de retrouver la preuve locale.
- Sante de la collecte : seules les dates de modification des transcripts Claude Code et
  des rollouts Codex sont lues (jamais leur contenu) pour reperer un client actif sans
  evenement recu.

- Taches repetitives (`agentwatch proposals`, page Repetitions) : les motifs sont reconnus par
  empreintes courtes et signatures MinHash, sans texte. Les commandes y sont libellees
  `<programmes> #<empreinte>`. Les brouillons generes (`--draft`, bouton de la console) sont des
  fichiers locaux sous `<home>/exports/proposals` : a relire avant usage ou partage.

## Hooks en arriere-plan

Par defaut, les hooks Claude Code sont installes en arriere-plan (`"async": true`) : Claude Code
ne les attend pas. Les donnees collectees sont les memes qu'en mode bloquant. Stop et SessionEnd
restent bloquants, parce qu'en mode non interactif (`-p`) Claude Code tue a la fermeture les hooks
d'arriere-plan encore actifs. Un chien de garde termine tout hook apres 60 s. `--blocking-hooks`
rend tous les hooks bloquants. Les hooks sont optionnels : la lecture des transcripts suffit.

## Donnees collectees = donnees non fiables

Tout ce qui vient des hooks (noms d'outils, commandes, erreurs) est traite comme des
donnees : jamais evalue, jamais execute, jamais interprete comme une instruction. Le
rejeu (`replay`) reanalyse des fichiers ; il n'execute aucune commande contenue.

## Installation reversible

`configure` montre un diff avant d'ecrire, cree une sauvegarde, ne modifie que les
entrees AgentWatch et laisse intactes les autres. `uninstall` ne retire que ces entrees.
Les permissions des clients ne sont jamais modifiees ; les hooks ne renvoient jamais de
decision (allow/deny) ni de contexte au modele.
