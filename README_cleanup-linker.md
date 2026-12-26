# cleanup-linker

Service Python/Flask qui entretient une médiathèque bâtie sur qBittorrent, Sonarr, Radarr et Jellyfin. Il a deux missions :

1. **Mettre en corbeille les torrents qui ne servent plus.** Quand un fichier de la bibliothèque est supprimé ou remplacé, que ce soit depuis Sonarr, Radarr ou Jellyfin, son torrent et ses cross-seeds passent dans la catégorie qBittorrent `cleanuparr-unlinked`. Ils y continuent de seeder, jusqu'à ce qu'un outil comme cleanuparr libère la place.
2. **Débloquer les imports**, avec l'assistant d'import. Il règle les téléchargements que Sonarr et Radarr laissent en plan dans leur file :
   - déjà importé, mais resté coincé ;
   - torrent mal nommé ;
   - pack de saison incomplet ;
   - saison demandée sous un autre numéro ;
   - téléchargement mort ;
   - téléchargement devenu inutile.

Trois principes valent partout :
- **cleanup-linker ne supprime aucun fichier de lui-même.** Il change des catégories, renomme un torrent, retire une ligne d'une file *arr, lance une recherche ou un import. La seule suppression est celle demandée depuis Jellyfin, quand on choisit de la répercuter dans Sonarr ou Radarr.
- **Tout est tracé.** Chaque mise en corbeille est journalisée et peut être défaite (`/restore`). Chaque verdict de l'assistant l'est aussi (`/assist/history`).
- **Chaque règle de l'assistant démarre en simulation.** Elle journalise ce qu'elle ferait, jusqu'à ce qu'on l'active.

---

## Ce que fait le service

| Fonction | Déclencheur | Automatique |
|---|---|---|
| Index des fichiers par inode | Au démarrage, puis toutes les `SYNC_INTERVAL_HOURS` h, plus tôt après un échec ou un refus. Chaque import est indexé tout de suite | Oui |
| Index Jellyfin | Après chaque sync, ou par `/jellyfin/index` | Oui |
| Sauvegarde de la base | Avant chaque sync | Oui |
| Corbeille après une suppression ou un upgrade dans Sonarr/Radarr | Webhook Sonarr/Radarr | Oui |
| Corbeille après une suppression dans Jellyfin, déléguée à Sonarr/Radarr si l'option est active | Webhook Jellyfin | Oui |
| Assistant d'import (règles 1, 2, 4, 5, 6, 7) | Event « Manual Interaction Required », « On Grab » pour la règle 4, passage de renfort toutes les heures | Oui |
| État du flux (`/etat`), en lecture seule | Toutes les 30 min, ou « recalculer » sur la page | Oui |
| Balayage des orphelins (`/cleanup`) | À la main | Non |
| Restauration, bootstrap, sync forcée | À la main | Non |

---

## Installation

### Prérequis

| Dépendance | Rôle |
|---|---|
| **qBittorrent** | Client torrent, via l'API v2 |
| **Sonarr**, **Radarr** | Webhooks et API. Requis pour l'assistant d'import et `/bootstrap` |
| **cross-seed** | Sa base SQLite relie un torrent à ses cross-seeds |
| **Jellyfin** | Facultatif : suppressions depuis Jellyfin, par le plugin Webhook |
| **Prowlarr** | Facultatif : recherche des packs complets (règle 4) |
| **Seerr** | Facultatif : demandes à accorder avec les saisons Sonarr (règle 5) |
| **cleanuparr** | Facultatif : vide la catégorie `cleanuparr-unlinked`, ce que cleanup-linker ne fait jamais |
| **Docker** et le réseau `mediastack` | Exécution, et dialogue entre conteneurs |

### Image et fichiers

GitHub Actions construit l'image `ghcr.io/sos-pc/cleanup-linker:latest` à chaque push sur `main`. Elle porte le commit dans le label `org.opencontainers.image.revision`. Le conteneur exécute `app.py` sous gunicorn, avec 2 workers et un délai de 120 s par requête. Le module `etat.py`, en lecture seule, calcule la page `/etat`.

Le dossier monté sur `/config` contient :

```
config/cleanup-linker/
├── db.sqlite               ← base locale, créée au premier démarrage
├── db.sqlite.assist.lock   ← verrou : un seul passage de l'assistant à la fois
├── db.sqlite.etat.json     ← dernier instantané de l'état du flux
├── db.sqlite.etat.lock     ← verrou : un seul calcul de l'état à la fois
└── backups/                ← une copie de la base avant chaque sync
```

### docker-compose

```yaml
services:
  cleanup-linker:
    image: ghcr.io/sos-pc/cleanup-linker:latest
    container_name: cleanup-linker
    restart: unless-stopped
    ports:
      - "5001:5000"
    volumes:
      - ./config/cleanup-linker:/config
      - ./config/CrossSeed:/config/crossseed:ro
      - /data/Multimedia:/data/Multimedia:ro
      - /data/Media:/data/Media:ro
    environment:
      - QBIT_URL=http://192.168.1.111:8080
      - QBIT_USER=admin
      - QBIT_PASS=VOTRE_MOT_DE_PASSE
      - WEBHOOK_TOKEN=VOTRE_TOKEN_SECRET
      - TARGET_CATEGORY=cleanuparr-unlinked
      - SONARR_URL=http://sonarr:8989
      - SONARR_API_KEY=VOTRE_CLE_API_SONARR
      - RADARR_URL=http://radarr:7878
      - RADARR_API_KEY=VOTRE_CLE_API_RADARR
      - PROWLARR_URL=http://prowlarr:9696
      - PROWLARR_API_KEY=VOTRE_CLE_API_PROWLARR
      - SEERR_URL=http://seerr:5055
      - SEERR_API_KEY=VOTRE_CLE_API_SEERR
      - JELLYFIN_URL=http://jellyfin:8096
      - JELLYFIN_API_KEY=VOTRE_CLE_API_JELLYFIN
      - JELLYFIN_PATH_MAP=/Multimedia:/data/Multimedia
      - JELLYFIN_DELEGATE_TO_ARR=true
      # Assistant d'import : chaque règle reste en simulation tant qu'on ne la passe pas à false
      - IMPORT_ASSIST_DRY_RUN=false          # règle 1 · débloquer la file
      - IMPORT_ASSIST_NOM_DRY_RUN=false      # règle 2 · torrent mal nommé
      - IMPORT_ASSIST_IDENTITE_DRY_RUN=false # règle 2 · identité confirmée
      - IMPORT_ASSIST_TITRES_DRY_RUN=false   # règle 2 · import par titre d'épisode
      - IMPORT_ASSIST_ILLISIBLE_DRY_RUN=false # règle 2 · téléchargement illisible
      - IMPORT_ASSIST_PACK_DRY_RUN=false     # règle 4 · pack incomplet
      - IMPORT_ASSIST_TROUS_DRY_RUN=false    # règle 4 · saisons trouées
      - IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN=false  # règle 4 · saisons trouées des séries demandées il y a plus de 30 jours
      - IMPORT_ASSIST_VEILLE_DRY_RUN=false   # règle 4 · saisons trouées, dès la fin de la recherche de Sonarr
      - IMPORT_ASSIST_VO_DRY_RUN=false       # règle 4 · saisons trouées, VO de dernier recours
      - IMPORT_ASSIST_SANS_TIRET_DRY_RUN=false  # règle 4 · titres à tiret cherchés aussi sans lui
      - IMPORT_ASSIST_LECTURE_DRY_RUN=false  # règle 4 · lecture propre
      - IMPORT_ASSIST_ACCORD_DRY_RUN=false   # règle 5 · bonne saison
      - IMPORT_ASSIST_MORT_DRY_RUN=false     # règle 6 · téléchargement mort
      - IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN=false  # règle 6 · mort-nés jugés plus tôt
      - IMPORT_ASSIST_INUTILE_DRY_RUN=false  # règle 7 · téléchargement inutile
      - IMPORT_ASSIST_DETROMPEUR_DRY_RUN=false  # règles 2, 4, 6 et 7 · détrompeur
      - IMPORT_ASSIST_PIEGE_DRY_RUN=false    # règle 7 · release piégée
      - IMPORT_ASSIST_PRISES_DRY_RUN=false   # règle 7 · contrôle des prises
      - IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN=false  # règle 7 · contrôle des prises, langue réelle

networks:
  default:
    name: mediastack
    external: true
```

Les montages de `/data` sont en lecture seule : cleanup-linker lit le disque, et ne passe que par les API pour agir.

### Variables d'environnement

Les variables de simulation de l'assistant (`IMPORT_ASSIST_*_DRY_RUN`) ne font agir leur règle que sur `0`, `false` ou `no` : une valeur mal saisie laisse la simulation. Les options Jellyfin `JELLYFIN_DELEGATE_TO_ARR` et `JELLYFIN_ARR_DELETE_CONTAINERS` ne s'activent, elles, que sur `1`, `true` ou `yes`.

**Obligatoires** : le service ne démarre pas sans elles.

| Variable | Description |
|---|---|
| `QBIT_URL` | URL de l'interface Web qBittorrent |
| `QBIT_USER` | Identifiant qBittorrent |
| `QBIT_PASS` | Mot de passe qBittorrent |
| `WEBHOOK_TOKEN` | Token exigé par toutes les routes, sauf `/health` |

**Socle**

| Variable | Défaut | Description |
|---|---|---|
| `TARGET_CATEGORY` | `cleanuparr-unlinked` | Catégorie qBittorrent de la corbeille |
| `DB_PATH` | `/config/db.sqlite` | Base locale |
| `CROSSSEED_DB` | `/config/crossseed/cross-seed.db` | Base de cross-seed |
| `SYNC_INTERVAL_HOURS` | `12` | Intervalle entre deux syncs |
| `SYNC_MAX_DROP_PERCENT` | `50` | Garde-fou de la sync : au-delà de cette perte, en lignes de l'index ou en chemins `/data/Media`, la sync est refusée et l'index gardé tel quel. `0` le désactive |
| `BACKUP_DIR` | `/config/backups` | Dossier des sauvegardes de la base |
| `BACKUP_RETENTION` | `5` | Nombre de sauvegardes gardées |
| `CLEANUP_GRACE_HOURS` | `24` | Délai avant qu'un torrent terminé, ou un fichier dont les liens ont changé, puisse être vu comme orphelin par `/cleanup`, ou comme inutile par le filet de la règle 7. `0` désactive ce délai |
| `CORBEILLE_GLOBALE` | `simulation` | Corbeille globale, voir plus bas. `off` : ancien geste seul. `simulation` : ancien geste, plus le journal de ce que ferait le nouveau, aux suppressions, aux upgrades et à `/cleanup`. `active` : le nouveau geste remplace l'ancien, `/cleanup` compris. Une valeur inconnue vaut `simulation` |
| `VIDEO_EXTENSIONS` | `.mkv,.mp4,.avi,.ts,.m2ts,.mov,.wmv,.flv,.iso,.m4v` | Extensions indexées, séparées par des virgules. Le point initial et la casse sont facultatifs. Un fichier d'une autre extension est invisible pour tout le service |

**Sonarr et Radarr**

| Variable | Défaut | Description |
|---|---|---|
| `SONARR_URL` | — | URL Sonarr, requise pour `/bootstrap` et l'assistant d'import |
| `SONARR_API_KEY` | — | Clé API Sonarr (Settings → General) |
| `RADARR_URL` | — | URL Radarr, requise pour `/bootstrap` et l'assistant d'import |
| `RADARR_API_KEY` | — | Clé API Radarr (Settings → General) |

**Jellyfin**

| Variable | Défaut | Description |
|---|---|---|
| `JELLYFIN_URL` | — | URL Jellyfin. Vide = pas d'index Jellyfin, et la route `/jellyfin` répond 503 |
| `JELLYFIN_API_KEY` | — | Clé API Jellyfin (Tableau de bord → Clés API) |
| `JELLYFIN_PATH_MAP` | `/Multimedia:/data/Multimedia` | Traduction des chemins vus par Jellyfin. Format `préfixe_jf:préfixe_local`, séparés par des virgules ; les plus longs passent d'abord |
| `JELLYFIN_DELEGATE_TO_ARR` | `false` | Traduit une suppression en action Sonarr/Radarr, au lieu de déplacer les torrents directement |
| `JELLYFIN_ARR_DELETE_CONTAINERS` | `false` | La suppression d'une série ou d'un film retire aussi l'entrée de Sonarr/Radarr, au lieu de la dé-monitorer |

**Assistant d'import**

| Variable | Défaut | Description |
|---|---|---|
| `IMPORT_ASSIST_INTERVAL_MINUTES` | `60` | Intervalle du passage de renfort, qui rattrape les events manqués et voit seul les téléchargements morts et les saisons trouées. Entre deux passages, toutes les 5 minutes, les séries tout juste demandées sont examinées dès la fin de la recherche de Sonarr. `0` désactive les deux, et `/assist` reste utilisable |
| `IMPORT_ASSIST_DRY_RUN` | `true` | Simulation de la règle 1 · débloquer la file |
| `IMPORT_ASSIST_NOM_DRY_RUN` | `true` | Simulation de la règle 2 · torrent mal nommé |
| `IMPORT_ASSIST_IDENTITE_DRY_RUN` | `true` | Simulation de l'identité confirmée de la règle 2 : le renommage d'un torrent dont le titre de release ne désigne pas le média à lui seul. Tant qu'elle simule, rien de ce qui en découle n'agit, règle 7 comprise |
| `IMPORT_ASSIST_TITRES_DRY_RUN` | `true` | Simulation de l'import par titre d'épisode de la règle 2 (Sonarr) |
| `IMPORT_ASSIST_ILLISIBLE_DRY_RUN` | `true` | Simulation du téléchargement illisible de la règle 2 : le renommage d'un téléchargement dont l'*arr ne lit pas le nom (« Unable to parse file »). Tant qu'elle simule, rien de ce qui en découle n'agit, règle 7 comprise |
| `IMPORT_ASSIST_PACK_DRY_RUN` | `true` | Simulation de la règle 4 · pack incomplet |
| `IMPORT_ASSIST_TROUS_DRY_RUN` | `true` | Simulation des saisons trouées (règle 4). Elles suivent aussi la simulation de la règle 4 |
| `IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN` | `true` | Simulation des saisons trouées des séries qu'aucune demande Seerr des 30 derniers jours ne nomme. Elle suit aussi celle des saisons trouées |
| `IMPORT_ASSIST_VEILLE_DRY_RUN` | `true` | Simulation de l'examen des saisons trouées dès la fin de la recherche de Sonarr, sans attendre deux heures. Elle suit aussi celle des saisons trouées. En simulation, la règle 5 qu'il fait passer d'abord est simulée aussi |
| `IMPORT_ASSIST_VO_DRY_RUN` | `true` | Simulation de la VO de dernier recours : quand le score minimum du profil exige du français, un trou qu'aucun pack au minimum n'apporte est comblé par un pack sous ce minimum, à défaut par la release à l'unité que Sonarr classe en tête, son seul refus « score sous le minimum » levé. Si elle meurt, sa course (règle 6) lève le même refus. Elle suit aussi celle des saisons trouées. En simulation, ce qu'elle aurait pris est journalisé à part (`pack-hole-fill`, `pack-hole-vo`) |
| `IMPORT_ASSIST_SANS_TIRET_DRY_RUN` | `true` | Simulation de la requête sans tiret de la règle 4 : « Mushi-Shi » est aussi cherché « Mushishi ». En simulation, ce qu'elle aurait trouvé de plus pour une saison trouée est journalisé à part |
| `IMPORT_ASSIST_LECTURE_DRY_RUN` | `true` | Simulation de la lecture propre de la règle 4 : vidéos et releases que Sonarr ne sait pas lire, trous comblés depuis le disque. Elle suit aussi la simulation de la règle 4, et celle des saisons trouées pour celles-ci. En simulation, ce qu'elle aurait fait de plus est journalisé à part |
| `IMPORT_ASSIST_DETROMPEUR_DRY_RUN` | `true` | Simulation du détrompeur des règles 2, 4, 6 et 7 : une release d'une autre œuvre du même titre n'est ni renommée, ni prise pour une course, ni gardée comme pack ou comme prise, et elle est retirée de la file en liste noire, pour ce seul média. Il cherche les autres œuvres dans Seerr ; sans Seerr, seule une publication bien avant la sortie du média condamne une release, et une année qui n'est pas la sienne fait douter. En simulation, les règles décident comme avant, et ce qu'il aurait changé est journalisé à part (`detrompe`). Voir [le détrompeur](#le-détrompeur--une-release-dune-autre-œuvre) |
| `IMPORT_ASSIST_PACK_MIN_SCORE` | `50` | Score de formats minimal d'un pack complet de remplacement, sans le bonus de pack. Il peut être plus bas que celui du pack incomplet : mieux vaut une saison sans trou. En dessous, un pack d'une autre langue ne sert qu'à combler les trous, fichier par fichier. Vaut pour les profils sans format « langue : French » à une seule condition ; ceux qui en ont un, comme le profil Opti, prennent les trois quarts de son score (15000) |
| `PROWLARR_URL` | — | URL Prowlarr, où la règle 4 cherche les packs complets. Vide = elle signale les packs partiels sans rien remplacer |
| `PROWLARR_API_KEY` | — | Clé API Prowlarr (Settings → General) |
| `IMPORT_ASSIST_ACCORD_DRY_RUN` | `true` | Simulation de la règle 5 · bonne saison |
| `SEERR_URL` | — | URL Seerr, d'où la règle 5 lit les demandes, et la règle 2 les titres français et anglais d'un média. Vide = règle 5 désactivée, et la règle 2 se contente des titres de l'*arr |
| `SEERR_API_KEY` | — | Clé API Seerr (Paramètres → Général) |
| `IMPORT_ASSIST_MORT_DRY_RUN` | `true` | Simulation de la règle 6 · téléchargement mort |
| `IMPORT_ASSIST_MORT_JOURS` | `3` | Jours sans rien recevoir, sans source connectée, au bout desquels un téléchargement est jugé mort. C'est aussi l'écart minimal entre deux recherches d'une autre version |
| `IMPORT_ASSIST_MORT_ESSAIS` | `5` | Nombre maximal d'autres versions essayées pour un même téléchargement mort |
| `IMPORT_ASSIST_MORT_JAMAIS_HEURES` | `12` | Heures au bout desquelles un torrent mort-né, qui n'a jamais rien reçu ni jamais vu de copie complète, est jugé mort, sans attendre `IMPORT_ASSIST_MORT_JOURS` |
| `IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN` | `true` | Simulation de ce délai court. Passé `IMPORT_ASSIST_MORT_JOURS`, un mort-né suit la règle 6 comme les autres |
| `IMPORT_ASSIST_INUTILE_DRY_RUN` | `true` | Simulation de la règle 7 · téléchargement inutile |
| `IMPORT_ASSIST_PIEGE_DRY_RUN` | `true` | Simulation de la release piégée de la règle 7 : un torrent sans vidéo, avec un exécutable ou un script |
| `IMPORT_ASSIST_PRISES_DRY_RUN` | `true` | Simulation du contrôle des prises de la règle 7 : chaque prise de Sonarr et de Radarr passe par le détrompeur, puis par la portée de son torrent. Il suit aussi la simulation de la règle 7. Voir [le contrôle des prises](#le-contrôle-des-prises--chaque-prise-de-sonarr-et-de-radarr) |
| `IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN` | `true` | Simulation de la langue réelle du contrôle des prises : une prise qui n'est un upgrade que parce que l'*arr ne voit pas le français des pistes du fichier en place. Il suit aussi la simulation du contrôle des prises. Voir [le contrôle des prises](#le-contrôle-des-prises--chaque-prise-de-sonarr-et-de-radarr) |

### Webhooks Sonarr et Radarr

Dans le réseau Docker, l'URL est `http://cleanup-linker:5000/webhook?token=VOTRE_TOKEN`. Depuis l'hôte, c'est le port publié, `5001`. Le token peut aussi passer dans l'en-tête `X-Token`.

**Sonarr** — Settings → Connect → + → Webhook

```
Name    : cleanup-linker
URL     : http://cleanup-linker:5000/webhook?token=VOTRE_TOKEN
Method  : POST
Triggers: ✅ On Grab              ← règles 4 et 7 : contrôle chaque prise dès son grab
          ✅ On File Import       ← indispensable : indexe chaque import sans attendre la sync
          ✅ On File Upgrade      ← signale le fichier remplacé, une fois le nouveau en place
          ✅ On Series Delete
          ✅ On Episode File Delete
          ❌ On Episode File Delete For Upgrade   ← laisser décoché (voir Limites connues)
          ❌ On Import Complete   ← inutile : doublon de On File Import
          ✅ On Manual Interaction Required   ← déclenche l'assistant d'import
```

Dans Sonarr, « On File Upgrade » n'envoie rien si « On File Import » n'est pas coché, car c'est un filtre de cet event. Et « On Import Complete » ne dit pas quels fichiers un upgrade a remplacés.

**Radarr** — Settings → Connect → + → Webhook

```
Name    : cleanup-linker
URL     : http://cleanup-linker:5000/webhook?token=VOTRE_TOKEN
Method  : POST
Triggers: ✅ On Grab              ← règle 7 : contrôle chaque prise dès son grab
          ✅ On File Import       ← indispensable : indexe chaque import sans attendre la sync
          ✅ On File Upgrade      ← signale le fichier remplacé, une fois le nouveau en place
          ✅ On Movie Delete
          ✅ On Movie File Delete
          ❌ On Movie File Delete For Upgrade   ← laisser décoché (voir Limites connues)
          ❌ On Manual Interaction Required   ← dans un second webhook, voir ci-dessous
```

« On Manual Interaction Required » va dans un **second webhook**, à part : même URL, cet event seul (sur l'installation de référence, « cleanup-linker (blocages) »). Radarr 6.3, puis 7.0.3, plante en préparant cet event pour un téléchargement de Sonarr vu dans une catégorie partagée. Après chaque échec, Radarr coupe toute la notification pendant 30 min à 1 h : imports, upgrades et suppressions ne partent plus. Du 20 au 22 novembre 2026, aucun des 6 imports simples de Radarr n'est arrivé. Un upgrade perdu a même fait supprimer un film par la porte Jellyfin (voir « Fichier remplacé »). Séparé, l'event n'entraîne que lui dans sa coupure. Les blocages restent couverts par l'event de Sonarr et par le passage horaire de l'assistant.

Chaque event qui porte un `downloadId` marque le torrent comme pris par un *arr (table `arr_managed`). C'est ce qui le rend visible pour `/cleanup`.

### Webhook Jellyfin

Tableau de bord → Extensions → Webhook → **Add Generic Destination**

```
Webhook Name  : cleanup-linker
Webhook Url   : http://192.168.1.111:5001/jellyfin?token=VOTRE_TOKEN
Notification Type : ✅ Item Deleted   ✅ Item Added
Item Type     : ✅ Movies   ✅ Episodes   ✅ Series   ✅ Seasons
Send All Properties : ✅ obligatoire
```

`Send All Properties` envoie le JSON brut. Sans cette case, il faut fournir un template Handlebars, et la route ne recevra pas `ItemId`.

`Item Added` fait connaître à l'index un média tout juste arrivé, sans attendre la sync de 12 h. Sans lui, le supprimer depuis Jellyfin avant la sync reste sans effet (voir « Média non indexé »).

Si Jellyfin n'est pas sur le réseau Docker `mediastack`, utilise l'IP de l'hôte (`http://192.168.1.111:5001`) plutôt que le nom du conteneur.

### Premier démarrage

`/cleanup` repose sur la table `arr_managed` pour ne jamais toucher les torrents ajoutés à la main. En régime établi, elle s'entretient seule : chaque webhook enregistre son `downloadId`, et chaque sync marque les torrents hardlinkés dans `/data/Media/`. `/bootstrap` ne sert donc qu'une fois, après une première installation ou une longue absence du service. Il récupère dans l'historique de Sonarr et de Radarr les imports antérieurs, que la base locale ne peut pas reconstituer.

1. **Bootstrap**, en simulation d'abord, puis pour de bon :

   ```bash
   curl -XPOST 'http://192.168.1.111:5001/bootstrap?token=VOTRE_TOKEN&dry_run=true'
   curl -XPOST 'http://192.168.1.111:5001/bootstrap?token=VOTRE_TOKEN'
   ```

   Les logs donnent le compte :

   ```
   Sonarr: 1243 entrées marquées
   Radarr: 587 entrées marquées
   === Bootstrap terminé : 1830 hashes au total ===
   ```

2. **Cleanup en simulation** : les candidats apparaissent dans les logs avec `[DRY RUN]`. Vérifie que seuls des torrents gérés par un *arr y figurent, et pas tes ajouts manuels.

   ```bash
   curl -XPOST 'http://192.168.1.111:5001/cleanup?token=VOTRE_TOKEN&dry_run=true'
   ```

3. **Cleanup réel**, si la simulation est juste :

   ```bash
   curl -XPOST 'http://192.168.1.111:5001/cleanup?token=VOTRE_TOKEN'
   ```

---

## La corbeille des torrents qui ne servent plus

```
Sonarr / Radarr / Jellyfin
     │  suppression ou upgrade d'un fichier de la bibliothèque
     ▼
cleanup-linker
     │  1. chemin → inode, par la base locale
     │  2. inode → torrent d'origine, puis ses cross-seeds
     │  3. garde-fous : fichier toujours là, torrent qui sert encore, dossier partagé
     ▼
qBittorrent : setCategory → « cleanuparr-unlinked »
     │  le torrent continue de seeder
     ▼
cleanuparr (facultatif) : supprime quand la place manque
```

### L'index

**La base locale (`db.sqlite`)**, maintenue par cleanup-linker, relie chaque fichier vidéo du disque à son inode et au hash de son torrent. Elle couvre trois zones :
- `/data/Media/`, les hardlinks créés par Sonarr et Radarr ;
- `/data/Multimedia/<catégories qBit>/`, les fichiers sources des torrents ;
- `/data/Multimedia/cross-seeds/`, les hardlinks créés par cross-seed.

```
inode  │ path                                         │ torrent_hash
───────┼──────────────────────────────────────────────┼──────────────
295671 │ /data/Media/Films/MonFilm/MonFilm.mkv        │ abc123...
295671 │ /data/Multimedia/Films/MonFilm.mkv           │ abc123...
295671 │ /data/Multimedia/cross-seeds/C411/MonFilm.mkv│ def456...
```

La table `arr_managed` liste les torrents pris par un *arr. Sont marqués :
- les `downloadId` des webhooks : grab, import, upgrade… ;
- les torrents hardlinkés dans `/data/Media/`, à chaque sync ;
- l'historique des *arr, par `/bootstrap`.

Un torrent qui n'est plus dans qBittorrent en sort. C'est elle qui distingue un torrent géré par les *arr d'un ajout manuel. Elle ne dit pas tout : sans « On Grab », cas de Radarr dans la configuration conseillée, un torrent pris mais jamais importé n'y figure pas. La file de l'*arr, que lit l'assistant, reste la référence.

**La base de cross-seed (`cross-seed.db`)**, maintenue par cross-seed, liste dans `client_searchee` tous les torrents de qBittorrent, avec leur nom, leur hash et leur catégorie. Elle permet de retrouver les torrents qui portent le même nom, donc le même contenu, que le torrent d'origine.

**La sync** reconstruit entièrement la base locale au démarrage, puis toutes les 12 h (`SYNC_INTERVAL_HOURS`). Elle commence par sauvegarder la base (`BACKUP_DIR`, les `BACKUP_RETENTION` dernières), puis :
1. récupère les catégories qBittorrent et leurs dossiers via l'API ;
2. scanne chaque dossier de catégorie pour indexer les vidéos ;
3. scanne `/data/Multimedia/cross-seeds/` pour les hardlinks de cross-seed ;
4. scanne `/data/Media/` pour les hardlinks de Sonarr et Radarr ;
5. croise les inodes avec la liste des torrents qBittorrent ;
6. marque `arr_managed` tout torrent hardlinké dans `/data/Media/`, et en retire ceux qui ne sont plus dans qBittorrent ;
7. indexe Jellyfin, si configuré.

L'étape 6 est un filet contre les webhooks ratés : service arrêté pendant un import, event non coché, livraison échouée. Un hardlink dans une racine *arr prouve l'import, indépendamment de tout event reçu. Le critère ne porte que sur `/data/Media/` : un torrent présent seulement sous `/data/Multimedia/`, un ajout manuel, n'est jamais marqué, donc jamais candidat au `/cleanup`.

La purge se fonde sur la **liste des torrents qBittorrent**, pas sur la table `files`. Un torrent présent dans le client mais dont les fichiers ont disparu du disque n'a aucune ligne dans `files`, et serait retiré à tort. Sans cette purge, une release re-téléchargée plus tard reprendrait le même hash, et serait d'emblée considérée comme gérée par un *arr, même ajoutée à la main.

**Le garde-fou de la sync.** L'index est remplacé d'un bloc, dans une seule transaction. Avant de la valider, la sync compte l'index tel qu'il serait. S'il perd plus de `SYNC_MAX_DROP_PERCENT` % (50 par défaut) de ses lignes, ou de ses chemins `/data/Media`, elle annule tout et garde l'ancien index. C'est ce qui arrive quand le montage `/data/Media` est perdu, ou quand qBittorrent répond vide. Les étapes 6 et 7 ne passent pas non plus : une liste qBittorrent vide aurait vidé `arr_managed`. Le journal note `refused`, et le log le dit (`⛔ Sync refusée…`). En dessous de 500 lignes, rien n'est refusé : une installation neuve se remplit librement. Si la chute est voulue, après avoir retiré plus de la moitié de la bibliothèque par exemple, `POST /sync?force=true` passe outre, une fois.

Le journal compte l'index réel. Avant, il notait la longueur de la liste lue, doublons compris : environ 23 % de plus sur l'installation de référence (120 091 lignes notées pour 97 343).

Après un échec ou un refus, la sync suivante n'attend pas `SYNC_INTERVAL_HOURS` : elle repasse au bout de 5 min, puis 15 min, 30 min, puis toutes les heures, jusqu'à une réussite.

**L'indexation à l'import.** L'event `Download` (« On File Import ») fait indexer le fichier importé tout de suite. Il est rattaché au torrent dont il est un hardlink, à partir de son inode et du `downloadId`. Une suppression qui suit avant la prochaine sync le retrouve donc.

### Suppression ou upgrade dans Sonarr / Radarr

```
1. Radarr/Sonarr supprime ou remplace un fichier
        │
        ▼
2. Webhook → cleanup-linker reçoit le chemin du fichier
   ex. : /data/Media/Films/MonFilm (2024)/MonFilm.mkv
        │
        ▼
3. Base locale : ce chemin → son inode
   S'il n'est pas trouvé : recherche partielle sur le dossier parent
        │
        ▼
4. Base locale : inode → hash(es) du ou des torrents d'origine
        │
        ▼
5. Base cross-seed : pour chaque hash d'origine, les torrents de même nom
   dans client_searchee → ses cross-seeds
        │
        ▼
6. qBittorrent : écarte tout torrent dont l'emplacement sert aussi
   à un torrent hors du lot
        │
        ▼
7. qBittorrent : setCategory(tous les hashes, « cleanuparr-unlinked »)
        │
        ▼
8. Base locale : DELETE WHERE inode = ?
```

Un torrent dont d'autres fichiers ont encore un hardlink dans la bibliothèque n'est pas déplacé : un pack de saison dont on supprime un seul épisode reste en place. Une suppression de série ou de film entier (`SeriesDelete`, `MovieDelete`) déplace tous les torrents du dossier, sans cette vérification.

**Un fichier toujours sur le disque n'a pas été supprimé.** Un `EpisodeFileDelete` ou un `MovieFileDelete` dont le fichier existe encore est ignoré. C'est le cas d'une réaffectation à un autre épisode, comme celles de la règle 5.

**Les torrents jumeaux** (étape 6). Une même release prise sur deux trackers atterrit au même endroit : le second torrent réutilise les fichiers du premier. Comme la corbeille a son propre dossier, y passer l'un fait déplacer ces fichiers par ATM, et l'autre reste en seed sur du vide. C'est arrivé sur un upgrade Radarr vers la même release : la suppression de l'ancien fichier a envoyé l'ancien torrent en corbeille, avec le fichier que le nouveau allait importer. Le jumeau peut être plus récent que la dernière sync. Le contrôle lit donc la liste qBittorrent au moment du move, et compare les `content_path`. Un torrent écarté reste en place, et le log l'indique (`⏭ … fichiers partagés avec …`). `/cleanup`, `/restore` et l'assistant d'import appliquent le même contrôle.

**Les upgrades.** « On File Upgrade » envoie un event `Download` avec `isUpgrade`. Le nouveau fichier est d'abord indexé, puis chaque fichier remplacé (`deletedFiles`) est traité comme une suppression. Le torrent de l'ancien fichier part en corbeille dès l'import du nouveau.

### Suppression depuis Jellyfin

Supprimer un média depuis Jellyfin déclenche la même mécanique : le hardlink de la bibliothèque disparaît, cleanup-linker retrouve l'inode, puis déplace le torrent d'origine **et** ses cross-seeds.

#### Pourquoi une indexation est nécessaire

Contrairement aux webhooks Sonarr/Radarr, le payload `ItemDeleted` de Jellyfin **ne contient pas le chemin du fichier**, seulement un `ItemId` interne. Et l'event part *après* la suppression : l'API Jellyfin ne peut plus répondre, l'item n'existe plus.

La correspondance doit donc être établie **avant**. À chaque sync, cleanup-linker interroge Jellyfin (`GET /Items?Recursive=true&Fields=Path`, un seul appel paginé, aucun scan disque). Il tague les lignes de `files` avec la colonne `jellyfin_item_id` :

```
files
inode  │ path                                   │ torrent_hash │ jellyfin_item_id │ jellyfin_series_id
───────┼────────────────────────────────────────┼──────────────┼──────────────────┼───────────────────
12345  │ /data/Media/Séries/…/S01E14.mkv        │ 222d582cec   │ a1b2c3d4…        │ e896855b…
12345  │ /data/Media/Séries/…/S01E14.mkv        │ bd4a11bf5b   │ a1b2c3d4…        │ e896855b…
12345  │ /data/Multimedia/Séries/…/S01E14.mkv   │ 222d582cec   │ NULL             │ NULL
12345  │ /data/Multimedia/cross-seeds/…/S01E14  │ 40056fb95f   │ NULL             │ NULL
```

Seul le chemin vu par Jellyfin est tagué : l'inode se charge du reste. À la suppression, la chaîne est la suivante : `jellyfin_item_id` → inode → tous les hashes → cross-seeds → qBittorrent.

La requête passe `CollapseBoxSetItems=false`. Sans ce paramètre, Jellyfin remplace les films rangés dans une collection par la collection elle-même, et ces films échappent à l'index. Sur l'installation de référence, il en manquait 189 sur 1654, et les supprimer depuis Jellyfin restait sans effet.

#### Les trois garde-fous

`ItemDeleted` ne se déclenche pas seulement sur une suppression volontaire. Il part dès qu'un item quitte la base Jellyfin : refresh de métadonnées, réidentification, **retrait d'une bibliothèque**, **changement de bibliothèque**. Dans ces cas, le fichier existe toujours, parfois sous un autre nom.

1. **Le hardlink a-t-il vraiment disparu ?** Un `os.stat()` sur le chemin tagué : s'il répond, l'event est ignoré. C'est ce qui empêche un retrait de bibliothèque d'envoyer toute la collection dans `cleanuparr-unlinked`.
2. **Le fichier a-t-il seulement changé de nom ?**
   - Déplacer un titre vers une autre bibliothèque fait disparaître l'ancien chemin, exactement comme une suppression. C'est vrai qu'on ait changé son dossier racine dans Sonarr/Radarr ou sa catégorie dans qBittorrent. L'index ne connaîtra le nouveau chemin qu'à la sync suivante.
   - C'est le compteur de liens de l'inode qui tranche : une suppression le fait baisser, un déplacement le laisse intact. Si `st_nlink` dépasse le nombre de liens connus encore présents, le fichier vit ailleurs, et le chemin est ignoré.
   - Quand plus aucun lien connu ne subsiste, parce que le torrent et le hardlink ont été déplacés tous les deux, l'inode est cherché à l'emplacement actuel des torrents. Si qBittorrent ne répond pas, rien n'est fait.
   - Sans ce garde-fou, avec la délégation activée, une série changée de bibliothèque était supprimée de Sonarr.
3. **Le torrent sert-il encore ?** C'est le garde-fou partagé avec Sonarr/Radarr : un pack de saison dont d'autres épisodes sont encore hardlinkés n'est pas déplacé.

#### Séries et saisons

Supprimer une série entière depuis Jellyfin **n'émet qu'un seul event**, sur le conteneur, et jamais un event par épisode. C'est vérifié en production : une suppression de 14 épisodes n'a produit qu'un `ItemDeleted` de type `Series`.

Une `Series` ou une `Season` étant un dossier, elle n'a pas de ligne dans `files`. On remonte donc à ses fichiers par les colonnes `jellyfin_series_id` et `jellyfin_season_id`, renseignées sur chaque épisode pendant l'indexation : l'API Jellyfin renvoie nativement `SeriesId` et `SeasonId`.

Les chemins retenus sont ensuite ramenés à leur **dossier commun**, traité en une seule passe. Il ne faut donc qu'une seule session qBittorrent, au lieu d'une par épisode. Si ce dossier commun remonte trop haut, à moins de 5 segments, c'est une bibliothèque entière comme `/data/Media/Séries` : il est rejeté, et chaque chemin est traité séparément. C'est le cas quand Jellyfin réunit deux dossiers d'une même bibliothèque sous une seule série : la passe sur le dossier commun ratisserait alors toute la bibliothèque.

C'est aussi ici que le premier garde-fou compte le plus. Retirer une bibliothèque de Jellyfin émet le même event `Series`, mais les fichiers restent sur le disque : aucun n'est retenu, aucun torrent n'est déplacé.

#### Média non indexé

Un média ajouté *puis* supprimé entre deux syncs n'a jamais été tagué. Le 2026-11-22, Oppenheimer a été importé à 17:37 puis supprimé dans Jellyfin à 17:49, alors que la dernière sync datait de 13:07. L'event est resté « non résolu » : Radarr gardait sa copie de 14 Go, et le torrent, son fichier effacé, ne pouvait plus seeder.

**Les ajouts sont donc indexés dès que Jellyfin les annonce.** Chaque `ItemAdded` de type `Movie`, `Episode` ou `Video` programme une sync une minute plus tard. Les ajouts qui arrivent entre-temps, comme les épisodes d'un pack, s'y regroupent. Un ajout reçu pendant la sync en programme une autre. Cette sync est la sync ordinaire, garde-fous compris, mais sans copie de la base : à raison de plusieurs par jour, elle ferait tourner les sauvegardes en quelques heures.

Une seule sync tourne à la fois, **entre tous les process**. La boucle tourne dans le maître gunicorn, `/sync`, `/cleanup` et les ajouts dans les deux workers. Ils s'attendent par un verrou de fichier, `db.sqlite.sync.lock`, comme les passages de l'assistant. Chaque worker programme sa propre sync, et les ajouts d'un même pack peuvent arriver dans les deux. La sync d'un ajout est donc sautée si une autre, réussie, a commencé après le premier ajout de son lot : elle a déjà tout relu.

**Ce qui reste : la fenêtre, fermée par l'id recalculé.** Le plugin Webhook n'envoie ses ajouts que toutes les ~91 s : sa tâche est réglée sur 30 s, mais Jellyfin impose un délai minimal entre deux passages. Un média supprimé dans les 70 s à 2 min 40 qui suivent son apparition n'est donc pas encore relié à son fichier par une sync.

Mais Jellyfin ne tire pas l'id d'un item au hasard. Il le calcule depuis le type de l'item et son chemin : c'est le MD5 de « type + chemin » en UTF-16LE, lu comme un Guid .NET (`LibraryManager.GetNewItemId`). Sur l'installation de référence, le calcul redonne l'id réel de 13 781 items sur 13 781 : films, épisodes, saisons, séries et vidéos. Un item qu'aucune sync n'a encore relié se retrouve donc par son id, recalculé depuis les chemins que cleanup-linker connaît :

1. **L'index.** L'import inscrit tout de suite le fichier de l'*arr et celui du torrent, avec leur inode commun (`index_import`). Tout le reste y est depuis la dernière sync. Pour un film ou un épisode, on calcule l'id de chaque chemin. Pour une série ou une saison, on calcule celui de chaque dossier parent, puis on prend les fichiers indexés dessous. Les 38 000 chemins de l'index se calculent en 0,3 s.
2. **qBittorrent.** On relit les fichiers des torrents ajoutés depuis la dernière sync. C'est le cas d'un téléchargement fini mais pas encore importé, ou d'un torrent ajouté à la main, dans une bibliothèque posée sur le dossier de téléchargement. Le chemin trouvé est inscrit dans l'index avec son torrent.
3. **La suite habituelle.** Le chemin retrouvé est celui qu'une sync aurait donné : il passe par le même circuit, garde-fous compris (déplacement, autre copie visible, fichier remplacé).

Chaque chemin est calculé tel que Jellyfin le voit : tel quel, et traduit à l'envers par `JELLYFIN_PATH_MAP` (`/data/Multimedia/…` → `/Multimedia/…`). Un item qu'aucun chemin connu ne donne reste `unresolved`. Ce sont pour l'essentiel les 1 357 items de « Conférence Documentaire », hors torrents et hors *arr.

**Contrôle à chaque sync.** L'indexation lit déjà tous les items de Jellyfin. Elle compare leur id à celui qu'on recalcule depuis leur chemin. Si Jellyfin changeait sa façon de faire, ou si `EnableCaseSensitiveItemIds` était désactivé, un avertissement le dirait : sans lui, un item supprimé avant d'être indexé ne serait plus retrouvé, sans aucune erreur.

Cette résolution remplace l'ancien repli par titre et année (`JELLYFIN_FALLBACK_MATCH`, `JELLYFIN_FALLBACK_MAX`, `JELLYFIN_FALLBACK_MAX_CONTAINER`), qui n'est plus lu. Il était désactivé en production : une ligne périmée de l'index lui suffisait pour supprimer un film du même nom.

Pour combler l'écart à la main :

```bash
curl -XPOST 'http://192.168.1.111:5001/jellyfin/index?token=VOTRE_TOKEN'
```

Seules les bibliothèques dont les fichiers sont indexés par cleanup-linker sont résolvables : celles sous `/data/Media/` et sous les dossiers de catégories qBittorrent. Une bibliothèque qui pointe ailleurs (musique, YouTube…) produit un `unresolved` dans les logs, sans effet de bord.

#### Déléguer à Sonarr / Radarr

Supprimer depuis Jellyfin détruit le hardlink, mais **rien n'en informe Sonarr ou Radarr**. Ils continuent de croire qu'ils détiennent le fichier. Comme le média reste *monitored*, ils le **retéléchargent** au prochain rescan. Le torrent a été déplacé, mais l'espace n'est pas récupéré pour autant.

`JELLYFIN_DELEGATE_TO_ARR=true` change l'approche : au lieu d'agir sur qBittorrent, cleanup-linker traduit l'event en action *arr.

```
Jellyfin ItemDeleted
    ↓  résolution ItemId → chemins (identique)
    ↓  identification de la série ou du film par préfixe de chemin
Sonarr/Radarr : dé-monitorer, puis supprimer l'enregistrement du fichier
    ↓  l'*arr émet son propre webhook
/webhook  →  même circuit qu'une suppression dans Sonarr/Radarr
qBittorrent → cleanuparr-unlinked
```

L'identification se fait par **préfixe de chemin**, jamais par titre. Le dossier d'une série Sonarr est toujours un ancêtre du chemin de ses épisodes, ce qui donne une correspondance exacte. Si des racines sont imbriquées, le préfixe le plus long gagne.

**Bibliothèque posée sur le dossier de téléchargement.** Quand une bibliothèque Jellyfin pointe directement sur un dossier de catégorie qBittorrent, `Films` sur `/data/Multimedia/Films` par exemple, Jellyfin et Radarr désignent le même fichier par deux chemins différents :

```
Jellyfin : /data/Multimedia/Films/Cypher.2002.Multi.Bluray.Remux....mkv
Radarr   : /data/Media/Films/Cypher (2002) [tmdbid-10133]/Cypher (2002) ... .mkv
           └─ même inode : le hardlink créé par Radarr à l'import
```

Comparer le seul chemin Jellyfin aux dossiers Radarr ne peut pas aboutir. Avant le correctif, la suppression retombait sur le déplacement direct des torrents, et Radarr gardait sa copie, devenue invisible mais toujours `hasFile=true`. Sur l'installation de référence, 4 films sont restés ainsi, soit 90 Go, et aucune suppression de film depuis Jellyfin n'avait jamais été déléguée.

Les chemins supprimés sont donc d'abord complétés par **tous les autres chemins du même inode** connus de la base. Ils y sont encore au moment de l'event, car la sync ne purge un chemin disparu qu'au passage suivant. L'identification par préfixe trouve alors le film par son chemin `/data/Media`.

Un lien n'est retenu que si **son inode sur le disque est toujours celui de la base**. Un fichier remplacé depuis la dernière sync, par un upgrade par exemple, est un autre fichier : une suppression Jellyfin ne doit pas l'emporter.

**Fichier remplacé : la fiche Radarr est gardée.** Radarr retrouve un film par son dossier, pas par son fichier. Quand une bibliothèque Jellyfin lit `/data/Media`, l'ancien fichier d'un upgrade était dans ce dossier. Jellyfin le voit disparaître et émet `ItemDeleted`. Normalement, l'event d'upgrade de Radarr a déjà mis l'ancien torrent en corbeille : ses données ont changé de dossier, et le garde-fou du déplacement écarte l'event. Mais si l'ancien fichier n'avait pas de torrent, ou si l'event d'upgrade s'est perdu, la disparition ressemble à une suppression. Le 2026-11-22, la porte a ainsi supprimé No Other Land de Radarr, avec la version qu'il venait d'importer.

Avant de supprimer quoi que ce soit, la porte compare donc le **fichier actuel de Radarr** (`movieFile`) aux fichiers disparus, par leur inode dans l'index :

| Fichier actuel de Radarr | Lecture | Action |
|---|---|---|
| Disparu | C'est lui qu'on a supprimé | Délégation |
| Présent, même inode qu'un fichier disparu | Le même fichier, supprimé sous un autre nom (bibliothèque « Films ») | Délégation |
| Présent, autre inode | Un upgrade ou une autre version : la disparition ne le concerne pas | Fiche gardée, chemins disparus envoyés à la corbeille |

Dans le dernier cas, la corbeille traite l'ancien fichier comme l'event d'upgrade l'aurait fait : son torrent part s'il ne sert plus. Sonarr n'a pas besoin de ce garde-fou : un épisode y est retrouvé par le chemin exact de son fichier, et l'ancien fichier d'un upgrade n'y figure plus.

**Un autre nom encore lu par Jellyfin n'est jamais retenu.** C'est une autre copie, toujours visible : un doublon dans une autre bibliothèque, ou le nouveau nom d'un dossier déplacé. Passer par lui ferait retrouver et supprimer la fiche de cette copie, avec ses fichiers. C'est arrivé le 2026-11-12 avec Westworld, visible dans deux bibliothèques sur les mêmes inodes. La copie de `meuhmeuh` a été retirée, et la porte a retrouvé, par l'autre nom, la fiche Sonarr de la copie de `Séries`, puis l'a supprimée. Le même piège existait pour Dragon Ball : retirer la copie « Dragon Ball Kai » faisait supprimer la fiche « Dragon Ball Z » de l'autre copie. Seule restait retenue la fiche dont le dossier est le plus long. Désormais, la délégation ne passe que par les chemins supprimés et par les noms qu'aucune bibliothèque ne lit, comme le hardlink de Radarr derrière la bibliothèque « Films ». Si les bibliothèques Jellyfin sont illisibles, aucun autre nom n'est retenu.

L'ordre compte : on dé-monitore **avant** de supprimer, sinon l'*arr peut relancer une recherche entre les deux appels et retélécharger ce qu'on vient de retirer. Le dé-monitorage passe par les endpoints à charge minimale, `episode/monitor`, `series/editor` et `movie/editor`. Jamais par un `PUT` sur la ressource, qui exigerait de renvoyer l'objet complet, et risquerait d'abîmer une fiche sur un champ mal repris.

| Event Jellyfin | Action *arr |
|---|---|
| `Episode` | Dé-monitore l'épisode, supprime son `episodefile` |
| `Season` | Dé-monitore les épisodes de la saison, supprime leurs fichiers |
| `Series` | Idem, et dé-monitore la série elle-même |
| `Movie` | Dé-monitore le film, supprime son `moviefile` |

L'entrée reste dans Sonarr/Radarr avec son historique et ses réglages : seul le monitoring bascule.

**Supprimer l'entrée plutôt que la dé-monitorer.** Une série vidée mais conservée reste indéfiniment dans Sonarr, à 0 fichier, en affichant ses épisodes manquants. `JELLYFIN_ARR_DELETE_CONTAINERS=true` retire l'entrée, pour les **conteneurs uniquement** :

| Event Jellyfin | Action |
|---|---|
| `Series` | `DELETE /series/{id}?deleteFiles=true` |
| `Movie` | `DELETE /movie/{id}?deleteFiles=true` |
| `Season`, `Episode` | Inchangé : supprimer une saison ne doit pas retirer la série |

Effet secondaire appréciable : Sonarr n'émet plus qu'un seul `SeriesDelete`, résolu par préfixe de dossier, au lieu d'un `EpisodeFileDelete` par épisode qui déplaçait le même torrent autant de fois.

C'est désactivé par défaut, parce que c'est irréversible côté *arr : on perd l'historique, le profil de qualité, les tags et le monitoring. **À vérifier avant d'activer** : avec des listes d'import (Trakt, IMDb…), la série sera ré-ajoutée au prochain sync, sauf à gérer les exclusions.

**Repli** : si le média n'est géré par aucun *arr, typiquement une bibliothèque Jellyfin posée sur un dossier de téléchargement, on retombe sur le déplacement direct des torrents. Idem si l'*arr est injoignable : une erreur d'API n'interrompt jamais le traitement.

**Torrent vidé par Jellyfin.** Quand la bibliothèque lit le dossier de téléchargement, comme « Films », c'est le fichier du torrent que Jellyfin supprime. Le torrent ne peut plus seeder, mais personne ne le voit :
- la corbeille globale part des noms restés sur le disque, et il n'en reste aucun ;
- qBittorrent ne le marque pas « fichiers manquants » de lui-même. Oppenheimer est resté 16 h en seed sur du vide.

Après chaque suppression traitée, délégation comprise, un torrent qui tenait un chemin supprimé et n'a plus aucune vidéo sur le disque part donc en corbeille. C'est le même critère que les torrents perdus de `/cleanup`. Un pack qui garde d'autres épisodes reste en place.

#### Tester sans rien déplacer

```bash
# Ajoute &dry_run=true à l'URL du webhook, ou rejoue un payload à la main
curl -XPOST 'http://192.168.1.111:5001/jellyfin?token=VOTRE_TOKEN&dry_run=true' \
  -H 'Content-Type: application/json' \
  -d '{"NotificationType":"ItemDeleted","ItemType":"Episode","ItemId":"..."}'
```

### `/cleanup` : les orphelins

Un torrent peut rester hors de la corbeille alors que plus rien ne s'en sert : webhook raté, suppression avant indexation, ou téléchargement jamais importé. `/cleanup` le rattrape. Il **n'est lancé par aucune tâche** : on l'appelle à la main, de préférence en simulation d'abord (`&dry_run=true`).

Il commence par refuser de tourner si la dernière sync réussie date de plus de deux intervalles, ou si elle a perdu plus de la moitié des lignes, jusqu'à toutes. Il relance une sync si la dernière a plus de 2 minutes, et s'arrête si elle échoue ou est refusée. Il lit ensuite les files de Sonarr et de Radarr, éléments inconnus compris : si l'une ne répond pas, il s'arrête sans rien déplacer. Puis :
1. il retient les torrents `arr_managed` qui n'ont aucun fichier dans `/data/Media/` et ne sont pas déjà dans la corbeille ;
2. il y ajoute leurs **cross-seeds**, qui partagent leurs inodes. Il fait de même pour les cross-seeds des torrents déjà en corbeille, qu'un move précédent a pu laisser derrière. Un voisin qui garde d'autres fichiers dans `/data/Media` reste en place. Sans cette étape, les cross-seeds ne partiraient jamais : ils ne sont pas dans `arr_managed`, puisque c'est cross-seed qui les ajoute ;
3. il épargne les torrents terminés depuis moins de `CLEANUP_GRACE_HOURS` (24 h), dont l'import est probablement en attente ;
4. il épargne aussi les téléchargements encore dans la file d'un *arr, même bloqués depuis des jours : on attend qu'ils soient importés ou retirés ;
5. il écarte les dossiers partagés avec un torrent hors du lot, comme le webhook ;
6. il passe le reste en corbeille.

Avec la corbeille globale, `/cleanup` juge aussi avec sa règle, au repos : voir [La corbeille globale](#la-corbeille-globale). En simulation, il trace ce qu'elle ferait avant l'ancien balayage, qui agit seul ; active, elle le remplace.

### Historique et restauration

Chaque torrent passé en corbeille est enregistré dans la table `cleanup_log`, avec son hash, son nom, sa catégorie d'origine, sa date et sa source :

| Source | Origine du move |
|---|---|
| `webhook` | Suppression ou upgrade dans Sonarr/Radarr |
| `jellyfin` | Suppression dans Jellyfin, sans délégation |
| `cleanup` | Balayage `/cleanup` |
| `assist` | Assistant d'import : règles 4, 6 et 7 |

Cette table survit aux syncs et à la recréation du conteneur.

```bash
# Les 50 derniers moves (limit : 500 au plus)
curl -s 'http://192.168.1.111:5001/history?token=VOTRE_TOKEN&limit=50' | python3 -m json.tool
```

`/restore` remet les torrents dans leur catégorie d'origine, en s'appuyant sur `cleanup_log`. Il fonctionne donc même après une sync. Par défaut, il ne touche qu'aux torrents du **dernier `/cleanup`** :

```bash
curl -XPOST 'http://192.168.1.111:5001/restore?token=VOTRE_TOKEN'
```

Pour défaire aussi les moves des webhooks, de Jellyfin ou de l'assistant, `since` (timestamp Unix) restaure tout ce qui a été tracé depuis cette date :

```bash
curl -XPOST "http://192.168.1.111:5001/restore?token=VOTRE_TOKEN&since=$(date -d '2 hours ago' +%s)"
```

Sans ce bornage, tout ce qui est dans la corbeille et figure au journal repartirait : des mois de suppressions légitimes, plus les torrents qu'on y laisse seeder pour honorer les trackers.

Un torrent de corbeille se reconnaît à son tag `sans-torrent` : il est retiré sans ses fichiers, ce qui défait son ajout. Un vrai torrent revient dans sa catégorie d'origine, même vide : il retrouve alors « sans catégorie », et n'est jamais retiré de qBittorrent. Avant, une catégorie d'origine vide suffisait à faire retirer le torrent, et un vrai torrent sans catégorie perdait son seed.

### Après la corbeille

cleanup-linker ne vide jamais `cleanuparr-unlinked`. On la vide à la main depuis qBittorrent, en supprimant les torrents avec leurs fichiers, ou un outil comme cleanuparr s'en charge selon sa propre logique, par exemple quand la place manque. Sans l'un ni l'autre, la corbeille ne fait que grossir : ses torrents seedent, et leurs fichiers occupent toujours le disque.

### La corbeille globale

**Le problème.** Le geste habituel ne passe que par les torrents. Or un fichier de la bibliothèque peut avoir gardé, côté téléchargement, un nom que plus aucun torrent ne liste : le torrent a été retiré de qBittorrent, le fichier est resté. Personne ne retire ce nom, ni l'*arr qui ne connaît que celui de `/data/Media`, ni la corbeille. Supprimer le titre ne libère alors rien. Sur l'installation de référence, 2 580 noms sous fiche sont dans ce cas, soit 3,8 To de données.

**Le geste.** À une vraie suppression ou à un upgrade, chaque fichier touché est jugé d'après ses autres noms :

| Ses autres noms | Décision |
|---|---|
| Un nom ailleurs dans `/data/Media` : une autre fiche ou bibliothèque | rien ne part pour ce fichier |
| Un lien que l'index ne connaît pas : collection, dossier non scanné | rien ne part pour ce fichier |
| Sinon, un nom tenu par un torrent | le torrent part, si aucune de ses autres vidéos ne sert encore |
| Sinon, un nom qu'aucun torrent ne tient | il entre dans un torrent de corbeille |

Une autre vidéo d'un torrent sert encore si elle a un nom dans `/data/Media`, un lien inconnu, ou un nom lu par Jellyfin. Un petit fichier lu seulement dans un dossier de téléchargement, de moins d'un quart du plus gros du torrent, est un bonus de la même release : il ne retient pas le torrent. Un torrent sans catégorie n'est jamais touché.

« Tenu par un torrent » se lit dans la liste des fichiers du torrent, jamais dans son dossier : un dossier peut contenir des fichiers qui n'en font pas partie. Les cross-seeds suivent parce qu'ils partagent les mêmes fichiers. Ils ne sont plus cherchés par leur nom, car plusieurs torrents s'appellent `Season 2` sans rien partager.

**Le torrent de corbeille.** Les noms sans torrent d'un même dossier de release entrent dans un torrent ajouté à qBittorrent :
- il s'appelle `[sans torrent] <dossier>`, porte le tag `sans-torrent`, et va dans la catégorie de la corbeille. Si le dossier garde d'autres vidéos, son nom le dit : `[sans torrent] Scissor Seven (24 vidéo(s) sur 58)`. Les 34 autres restent ;
- il liste exactement ces fichiers, plus les petits fichiers du dossier (.nfo, .jpg, .srt) quand le dossier ne garde aucune autre vidéo. Une vidéo qui part avec son torrent, ou qui est déjà en corbeille, ne retient pas le dossier ;
- il y en a un par dossier. Un upgrade arrive épisode par épisode : à chaque fois, le nouveau torrent de corbeille reprend le contenu du précédent, qui est retiré sans ses fichiers. Celui qui ne liste qu'un fichier aussi, bien que qBittorrent lui donne pour racine ce fichier et non le dossier : avant cette correction, chaque épisode d'Orb en a gardé un, le 21 décembre 2026. Au dernier épisode, le dossier part entier. Un fichier qu'un autre torrent liste n'est jamais repris ;
- son infohash dépend du dossier. Deux dossiers jumeaux, la même release sous deux trackers de cross-seeds, donnent donc deux torrents. Avant, ils donnaient le même : qBittorrent 5 refusait le second (409), et le geste s'arrêtait là. Sur l'installation de référence, 469 des 819 dossiers de release de cross-seeds avaient un tel jumeau ;
- un torrent de corbeille déjà présent pour ce dossier n'est ni réajouté ni recompté. Un refus de qBittorrent, ou un fichier disparu depuis la décision, ne vaut que pour ce torrent-là : les suivants sont faits ;
- ses empreintes de pièces sont nulles : il est ajouté sans vérification, donc sans relire les données, même pour un pack de 300 Go. Il est privé, sans tracker, et jamais démarré : il ne parle à personne. Une revérification forcée l'afficherait à 0 %, sans toucher aux fichiers ;
- s'il est dans un dossier lu par Jellyfin, il est déplacé dans le dossier de la corbeille, comme ATM le fait pour un torrent : le titre disparaît de la bibliothèque. Ce n'est pas le cas si un autre torrent a ce dossier, ou si la place dans la corbeille est déjà prise, par un jumeau déplacé juste avant ou par un dossier resté sur le disque : les deux se mêleraient. Le log le dit (`↷ … reste à sa place`), et le titre reste visible jusqu'au vidage.

Il se vide comme les autres, depuis qBittorrent, torrent et fichiers. Le retirer sans ses fichiers annule le geste, et c'est ce que fait `/restore`. Le service ne supprime toujours aucun fichier.

**Une erreur au milieu du geste.** Le journal dit ce qui a déjà changé, par exemple « erreur après 1 torrent(s) mis en corbeille et 1 torrent(s) de corbeille ajouté(s) : … ». Avant, il disait « rien n'a été fait », alors que des torrents avaient déjà changé de catégorie. Chaque déplacement est noté dans `cleanup_log` au moment où il est fait.

**Quand.**

| Geste | Décision |
|---|---|
| Suppression d'une série ou d'un film, case des fichiers cochée | geste complet |
| Même suppression, case décochée (`deletedFiles` à `false`) | rien : les fichiers restent, leurs torrents aussi |
| Suppression d'un épisode ou d'un fichier, fichier disparu signalé par l'*arr | geste sur ce fichier |
| Upgrade | geste sur l'ancien fichier |
| Suppression depuis Jellyfin d'un titre sans fiche | geste sur les chemins disparus |
| Fichier toujours sur le disque (réaffectation) | rien, comme avant |
| `/cleanup` | passage au repos, ci-dessous |

**Au repos, avec `/cleanup`.** Sans geste, le passage cherche ce qu'un geste passé a laissé, par exemple un upgrade fait avant la corbeille globale. Un fichier ne sert plus s'il n'a :
- aucun nom dans `/data/Media` ;
- aucun lien que l'index ne connaît pas, comme une collection ;
- aucun nom lu par Jellyfin ;
- et s'il n'a pas bougé depuis `CLEANUP_GRACE_HOURS`.

Alors :
- un torrent part si aucune de ses vidéos ne le retient, comme au geste. Seuls sont regardés ceux qu'un *arr a pris (`arr_managed`) et les cross-seeds, jamais un ajout à la main ;
- un torrent attend s'il est encore dans la file d'un *arr, s'il a fini depuis moins de 24 h, ou si son téléchargement n'est pas fini (cross-seeds exceptés) ;
- les noms sans torrent d'un fichier qui ne sert plus entrent dans un torrent de corbeille ;
- sauf si un torrent qui reste tient encore ce fichier : rien ne se libérerait. Ces noms attendent que ce torrent parte, comme les OAV d'un pack dont les épisodes servent ;
- un torrent qui listait des vidéos et n'en a plus aucune sur le disque (`missingFiles`) part aussi, même ajouté à la main : il ne peut plus seeder, et il n'y a plus rien à protéger. Il reste si son dossier manque, ce qui signale un disque démonté, ou si plus de 20 torrents sont dans ce cas à la fois. Un torrent qui garde une partie de ses vidéos est jugé comme les autres : une vidéo que Jellyfin lit le retient.

Si Jellyfin ne répond pas, le passage ne jette rien : on ne saurait pas ce qu'il montre. Les moves sont tracés avec la source `cleanup`, et `/restore` les défait comme les autres.

```
INFO   [SIMULATION] 🗑 Corbeille globale (cleanup) : 59 fichier(s) ne servent plus (215.8 Go), 1 torrent(s) en corbeille, 4 torrent(s) de corbeille pour 49 nom(s) sans torrent, 4 en attente ; 215.8 Go libérés au vidage
INFO       → torrent en corbeille : [cross-seed-link] Dark Season 01
INFO       → torrent de corbeille : [sans torrent] Scissor Seven (24 vidéo(s) sur 58), 24 vidéo(s)
INFO       → attend : Ghosts.S06E01.NORDiC.1080p.VIAP.WEB-DL.DDP5.1.H.264-ADDICTION.mkv : encore dans la file d'un *arr
INFO       → attend : 24 nom(s) sans torrent : un torrent qui sert encore tient leurs fichiers : rien ne se libérerait
INFO   [SIMULATION] Corbeille globale (cleanup) : l'ancien /cleanup aurait déplacé 0 torrent(s)
```

**Simulation d'abord.** Par défaut, `CORBEILLE_GLOBALE=simulation` : l'ancien geste agit comme avant, et le nouveau journalise ce qu'il ferait, avant lui, puisque l'ancien geste retire de l'index les fichiers qu'il traite. Chaque décision est tracée dans la table `corbeille_log`, avec le nombre de torrents que l'ancien geste a déplacés, et `/corbeille/history` la relit.

```
INFO   [SIMULATION] 🗑 Corbeille globale (Sonarr SeriesDelete) : 7 fichier(s) touché(s) (4.4 Go), 6 torrent(s) en corbeille, 1 torrent(s) de corbeille pour 3 nom(s) sans torrent ; 4.4 Go libérés au vidage
INFO       → torrent en corbeille : [cross-seed-link] Le College Noir Complainte D'auvergne.S01.TRUEFRENCH.1080p.WEB.x264-FTMVHD
INFO       → torrent de corbeille : [sans torrent] Le College Noir Complainte D'auvergne.S01.TRUEFRENCH.1080p.WEB.x264-FTMVHD, 3 vidéo(s)
INFO   [SIMULATION] Corbeille globale (Sonarr SeriesDelete) : l'ancien geste a déplacé 6 torrent(s)
```

```bash
# Les 20 dernières décisions de la corbeille globale
curl -s 'http://192.168.1.111:5001/corbeille/history?token=VOTRE_TOKEN&limit=20' | python3 -m json.tool
```

Le résumé donne la taille des fichiers touchés, puis ce que le vidage libérera. Le second chiffre peut être plus grand : un torrent qui part emporte aussi ses autres vidéos et ses bonus.

Les règles 4, 6 et 7 de l'assistant, filet de la règle 7 compris, gardent leur propre geste : le torrent qu'elles écartent part en corbeille. Ses cross-seeds le suivent désormais, c'est-à-dire les torrents dont chaque vidéo est un lien d'une des siennes, y compris la même release prise sur un autre tracker. Ils sont trouvés par l'index et par le nom, puis confirmés par leurs listes de fichiers. Un cross-seed fini continue de seeder dans la corbeille.

---

## L'assistant d'import

Un téléchargement terminé que Sonarr ou Radarr n'arrive pas à importer reste dans leur file. L'état dépend du nombre de vidéos : `importBlocked` en général, mais `importPending` avec un avertissement quand une vidéo unique est refusée ou qu'il n'y a rien à importer. L'*arr attend une intervention. Tant que le téléchargement y reste, il refuse les autres releases des mêmes épisodes. Les téléchargements morts et les packs incomplets bloquent aussi des demandes, sans que l'*arr s'en plaigne. L'assistant examine ces téléchargements et règle ceux qui peuvent l'être sans risque.

Il lit les files avec les lignes sans média. Quand le média d'un téléchargement change, après un autre import par exemple, l'*arr relit le seul nom du torrent. S'il ne le reconnaît pas, il le détache de son film ou de sa série. L'assistant reprend ces lignes, à condition que l'historique de cet *arr montre leur grab : le média revient de ce grab. Les lignes sans média de l'autre *arr, qui voit les téléchargements d'une catégorie partagée, n'ont pas de grab ici : elles restent écartées.

### Déclenchement

- **L'event « On Manual Interaction Required »**, à cocher dans le webhook de Sonarr et de Radarr. L'*arr l'émet au moment où il bloque un import, dans trois cas : titre non reconnu, grab rattaché par ID, ou épisodes attendus manquants. L'assistant passe deux minutes plus tard, le temps que la file affiche l'état `importBlocked`. Les events reçus entre-temps se regroupent dans ce passage.
- **Un passage de renfort**, toutes les `IMPORT_ASSIST_INTERVAL_MINUTES` (1 h par défaut, `0` le désactive), et deux minutes après chaque démarrage. L'*arr n'émet l'event qu'une fois par téléchargement, et l'oublie quand il redémarre : ce passage rattrape les events manqués. Un téléchargement mort ne déclenche aucun event, pas plus qu'une vidéo unique refusée : c'est ce passage, ou celui d'un autre event, qui les juge (règles 6 et 7). Avant chaque passage de renfort, l'assistant relance aussi un torrent dont la vérification de la règle 4 a été interrompue.
- **L'event « On Grab »** de Sonarr lance tout de suite la vérification d'un pack de saison (règle 4), en arrière-plan, sans attendre de passage.
- **`POST /assist?token=…`** lance un passage tout de suite et renvoie les verdicts :
  - sans paramètre, chaque règle suit son interrupteur ;
  - `&dry_run=true` est un aperçu : toutes les règles simulent, même actives ;
  - `&dry_run=false` fait agir la règle 1 même si elle est en simulation, et les autres règles suivent toujours leur interrupteur ;
  - seules les valeurs `0`, `false` et `no` font agir : une valeur mal saisie reste un aperçu.

Un seul passage tourne à la fois, quel que soit le process gunicorn qui le lance. Pendant un passage, `/assist` répond `409`. Un passage programmé par un event qui trouve le verrou pris est reprogrammé, au lieu d'être perdu : une recherche de pack complet ou d'autre version peut tenir le verrou plusieurs minutes.

### Les règles

**Chaque règle a son interrupteur**, en simulation par défaut. En simulation, elle journalise ce qu'elle ferait (`[SIMULATION] ✓ …`), sans rien changer. Aucune ne dépend de l'interrupteur d'une autre. Le numéro 3 n'est pas attribué.

| Règle | Interrupteur | Ce qu'elle fait |
|-------|--------------|-----------------|
| 1 · débloquer la file | `IMPORT_ASSIST_DRY_RUN=false` | Sort de la file un téléchargement déjà importé, et cherche ses épisodes manquants |
| 2 · torrent mal nommé | `IMPORT_ASSIST_NOM_DRY_RUN=false`, `IMPORT_ASSIST_IDENTITE_DRY_RUN=false` pour l'identité confirmée, `IMPORT_ASSIST_TITRES_DRY_RUN=false` pour l'import par titre d'épisode, et `IMPORT_ASSIST_ILLISIBLE_DRY_RUN=false` pour un téléchargement illisible | Renomme un torrent que l'*arr ne reconnaît pas, ou ne sait pas lire, avec le titre de sa release, ou avec un nom refait une fois l'identité confirmée sans l'identifiant de l'indexeur, pour qu'il l'importe lui-même. À défaut, importe les épisodes d'après le titre que porte chaque vidéo |
| 4 · pack incomplet | `IMPORT_ASSIST_PACK_DRY_RUN=false`, `IMPORT_ASSIST_TROUS_DRY_RUN=false` pour les saisons trouées (et `IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN`, `IMPORT_ASSIST_VEILLE_DRY_RUN`, `IMPORT_ASSIST_VO_DRY_RUN`), `IMPORT_ASSIST_LECTURE_DRY_RUN=false` pour la lecture propre, et `IMPORT_ASSIST_SANS_TIRET_DRY_RUN=false` pour les titres sans tiret | Remplace un pack de saison partiel par un pack complet, ou comble ses trous. Comble aussi par un pack les trous d'une saison demandée qu'aucune release à l'unité n'apporte, d'abord depuis le disque, et en VO de dernier recours quand le profil exige du français. Lit elle-même les vidéos et les releases que Sonarr ne sait pas lire |
| 5 · bonne saison | `IMPORT_ASSIST_ACCORD_DRY_RUN=false` | Range dans la bonne saison TVDB ce que Seerr a demandé sous un autre numéro |
| 6 · téléchargement mort | `IMPORT_ASSIST_MORT_DRY_RUN=false`, et `IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN=false` pour les mort-nés | Lance une autre version en parallèle d'un téléchargement qui ne reçoit plus rien ; la première finie gagne |
| 7 · téléchargement inutile | `IMPORT_ASSIST_INUTILE_DRY_RUN=false`, `IMPORT_ASSIST_PIEGE_DRY_RUN=false` pour les releases piégées, `IMPORT_ASSIST_PRISES_DRY_RUN=false` pour le contrôle des prises, et `IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN=false` pour sa langue réelle | Sort de la file, sans blacklist, un téléchargement bloqué qui n'apporterait rien, et le met en corbeille, où il continue de seeder. Une release piégée, elle, est blacklistée par l'*arr et arrêtée. Contrôle aussi chaque prise de Sonarr et de Radarr : une prise d'une autre œuvre, dont l'*arr n'importerait rien d'utile, ou qui n'apporte aucune langue meilleure que le fichier en place, sort de la file en liste noire ; d'un torrent trop large, seules les vidéos utiles sont téléchargées |

Principes communs :
- **pas de blacklist sans raison**, car une release écartée à tort ne revient plus. Seules la règle 4, pour le pack partiel qu'elle remplace, la règle 7, pour une release piégée ou une prise qui ne sert pas son média ou n'apporte aucune langue meilleure (contrôle des prises), et les règles 2 et 4, pour la release d'une autre œuvre (détrompeur), blacklistent. Une liste noire de Sonarr ou de Radarr ne vaut que pour le média dont la release est retirée ;
- **une release d'une autre œuvre n'est jamais prise pour ce média** : c'est le rôle du détrompeur, commun aux règles 2, 4, 6 et 7 ;
- **la corbeille continue de seeder**, sauf une release piégée, arrêtée. Un torrent privé déjà entamé n'est jamais arrêté, à cause du hit-and-run ;
- **un dossier partagé avec un autre torrent reste dans sa catégorie** ;
- **un téléchargement en erreur n'empêche pas de traiter les suivants** ;
- **un même verdict n'est journalisé qu'une fois par jour**, et une action réelle n'est jamais rejouée dans ce délai ;
- **une release est notée comme l'*arr la note à la recherche**. `/parse` ne lit que son titre, alors que l'*arr connaît aussi son indexeur et sa taille. Un titre qui dit MULTi reçoit les langues du réglage « Multi Languages » de son indexeur : Original et French sur les trackers français. Les formats de taille, eux, ne s'appliquent qu'avec la taille. L'assistant rejuge donc ces formats comme Sonarr 4.0.19 et Radarr 7.0.3. Sur les 45 prises faites du 24 au 30 novembre 2026, son score égale celui de l'*arr. « Cars.3.2017.Custom.MULTI.VFF… », de C411, vaut 227 au `/parse` et 328 pour Radarr. Quand l'*arr a déjà noté la release, au grab ou dans sa file, sa note fait foi.

**Lire les logs.** Chaque ligne de l'assistant porte le nom de sa règle, et `[SIMULATION]` quand elle n'a rien changé. Au démarrage, une ligne résume ce que fait chaque règle :

```
INFO   Assistant d'import : règle 1 · débloquer la file ACTIVE, règle 2 · torrent mal nommé ACTIVE (identité confirmée en simulation), règle 4 · pack incomplet ACTIVE, règle 5 · bonne saison ACTIVE, règle 6 · téléchargement mort ACTIVE (mort-nés après 12 h en simulation), règle 7 · téléchargement inutile ACTIVE (releases piégées en simulation, contrôle des prises en simulation, langue réelle en simulation)
INFO     ✓ [règle 7 · téléchargement inutile] [sonarr] Veronica.Mars.iNTEGRALE.MULTi.WEBRiP.1080p.x265-SN2P : Sonarr refuse les 72 vidéo(s) : la bibliothèque a déjà mieux pour chacune → retiré de la file sans blacklist, en corbeille, où il continue de seeder
INFO     ⏭ [règle 2 · torrent mal nommé] [sonarr] Ghosts.S06E01.NORDiC.1080p.VIAP.WEB-DL.DDP5.1.H.264-ADDICTION : aucun titre connu de Ghosts (US) dans le nom, à la bonne année : seul l'identifiant de l'indexeur relie ce téléchargement au média
INFO     [SIMULATION] ✓ [règle 4 · pack incomplet] [sonarr] Kengan.Ashura.S01...-SQUEEZE : pack partiel : 12/24 épisodes attendus de la saison 1 → remplacé par Kengan.Ashura.S01...-T3KASHi (C411, 15 sources, score 195)
INFO   === Assistant d'import (passage de renfort) : 3 téléchargement(s) bloqué(s), 0 mort(s), 2 nouveau(x) verdict(s) ===
```

`✓` : la règle agit, ou agirait en simulation. `⏭` : elle n'a rien à faire, et dit pourquoi. `⚠` : une erreur, ou un cas à voir à la main. Un passage sans nouveau verdict n'écrit rien. `/assist/history` relit les verdicts, et `/assist/history?rule=7` ceux d'une seule règle.

### Le détrompeur : une release d'une autre œuvre

L'*arr rattache une release à un média par son titre, ou par l'identifiant que lui donne l'indexeur. Le titre d'un remake, d'un film du même nom, ou d'une série qui l'allonge lui convient aussi. En novembre 2026, un pack de « Monster: The Jeffrey Dahmer Story » a écrasé l'anime Monster. Le 2 décembre, la règle 4 a relancé deux packs du remake de Kenshin (2023), qu'elle avait arrêtés à 0 épisode sur 27 et sur 35 de la série de 1996.

Le détrompeur cherche dans TMDB, par Seerr, les autres œuvres qui portent un titre du média, et lit chaque nom de la release : son titre, celui de son torrent, ses vidéos.
- **Une œuvre dont le titre couvre plus de mots du nom** que tout titre du média est celle que le nom désigne. Une lettre seule compte comme un mot : « Dragon.Ball.Z.S01E05 » est Dragon Ball Z, « Dragon.Ball.S01E05 » ne l'est pas.
- **À titre égal, ce qui les distingue décide** : l'année du nom, la date de publication, des épisodes ou une saison plutôt qu'un film, un numéro ou une saison que l'autre n'atteint pas (« One.Piece.E1063 » ou « One Piece - 1155 » face à la série de 2023 : pour une série, le nombre de quatre chiffres qui suit le titre est un numéro, sauf une année ou « 1080 »), les titres exacts des épisodes dans les vidéos. Face à un film homonyme, l'année exacte du média l'emporte sur la sienne à un an près : « Teddy.2020 » est le Teddy de 2020, pas celui de 2021. L'inverse ne condamne pas : « Teddy.2021 » reste ambiguë.
- **Sinon, la release est ambiguë.** Un homonyme ancien et presque inconnu ne fait pas douter : le « Monster » coréen de 2016 (8 votes TMDB), face à l'anime (886). Sans date et presque inconnu non plus : il n'est pas encore sorti, ou TMDB l'ignore presque. Mais si le nom porte son année, il compte.
- **Une année qui n'est ni celle du média, ni celle d'une autre œuvre connue, fait douter sans condamner** : un nom se trompe parfois d'année (« Interstella 5555 (2001) », l'année de l'album). L'année d'un titre alternatif de Sonarr (« Ghosts 2021 ») est celle du média.
- **Un nom qui ne porte aucun titre du média** ne le désigne pas, sans désigner pour autant une autre œuvre. Il en désigne une autre s'il porte une année qui n'est pas celle du média, ou si la release est publiée plus d'un an avant sa sortie, et que l'*arr ne le lit pas comme ce média à la lecture de ce seul nom (`/parse`). Aucune vidéo ne doit non plus porter un titre du média. Le 10 décembre 2026, la recherche de nuit de Radarr a pris « Ray.2004.German.DL.1080p.BDRip.AV1 » pour Ray Gunn (2026) : l'indexeur lui donnait l'identifiant IMDb de Ray Gunn. Ce jugement suit la simulation du [contrôle des prises](#le-contrôle-des-prises--chaque-prise-de-sonarr-et-de-radarr) : tant qu'il simule, le nom ne condamne rien, et ce qu'il aurait changé est noté à part (`detrompe`).
- **Le nom d'une release de série qui allonge le titre du média est cherché tel quel** : « Monster » ne trouve pas Dahmer en première page, « Monster The Jeffrey Dahmer Story » si.
- **Une fin de saison marquée « FiNAL » désigne la série dont la saison finit là**, si celle du média n'a ce nombre d'épisodes ni dans Sonarr ni dans TMDB. Le pack TFA « Ranma1.-.2.S01 » finit à l'épisode 12 (« S01E12…FiNAL »), comme la saison 1 du remake de 2024 ; celle de la série de 1989 en compte 18. Rien d'autre ne les distinguait.

TVDB, que suit Sonarr, range parfois sous une seule série ce que TMDB sépare : Pokémon Horizons y est une saison de Pokémon, Dahmer et Lizzie Borden des saisons de l'anthologie Monster. Une série de TMDB est une partie du média si un titre alternatif du média dans Sonarr la nomme, et que TMDB ne la rattache à aucune autre série de TVDB. Ses releases sont alors bien du média. Un titre alternatif qui n'est que le titre du média raccourci ne compte pas : « The Office » est aussi le titre de la série anglaise.

| Règle | Ce que change le détrompeur |
|-------|-----------------------------|
| 2 · torrent mal nommé | Une release d'une autre œuvre est arrêtée, retirée de la file en liste noire et mise en corbeille (`wrong-work`). Une release ambiguë n'est pas renommée : elle reste à voir à la main. Si Seerr ne répond pas, la règle attend |
| 4 · pack incomplet | La règle ne prend un pack que si ses vidéos sont de ce média. Un pack pris par Sonarr qui est d'une autre œuvre, ou ambigu sans aucun épisode de la saison lu, est arrêté, retiré de la file en liste noire et mis en corbeille (`pack-wrong`). Un trou n'est comblé depuis le disque que par un torrent de ce média |
| 6 · téléchargement mort | La course prend la première version reconnue comme ce média. S'il n'y en a aucune, ou si Seerr ne répond pas, elle attend |
| 7 · contrôle des prises | Une prise d'une autre œuvre est arrêtée, retirée de la file en liste noire et mise en corbeille (`grab-wrong`). Une prise ambiguë reste, à voir à la main (`grab-doubt`). Si Seerr ne répond pas, le contrôle attend le passage suivant |

Une release finie, ou un torrent privé déjà entamé, n'est pas arrêtée : elle continue de seeder dans la corbeille. Aucune recherche n'est relancée après un retrait : l'*arr cherche comme d'habitude, et la liste noire ne vaut que pour ce média.

Son interrupteur est `IMPORT_ASSIST_DETROMPEUR_DRY_RUN`, en simulation par défaut. En simulation, les règles décident comme avant, et ce que le détrompeur aurait changé est journalisé à part, une fois par jour, sous la décision `detrompe` :

```
INFO     [SIMULATION] ⚠ [règle 6 · téléchargement mort] [sonarr] Rurouni Kenshin S01E05 : détrompeur : Rurouni.Kenshin.2023.S01E05.MULTi.1080p refusée, l'année de « Rurouni.Kenshin.2023.S01E05.MULTi.1080p » est celle de Rurouni Kenshin (2023, série), pas celle de Rurouni Kenshin (1996) → la course aurait pris Rurouni.Kenshin.S01E05.FRENCH.DVDRip
```

Les autres œuvres d'un média, et les fiches TMDB lues, sont gardées 24 h.

### Règle 1 · débloquer la file : déjà importé, mais resté coincé

Chaque vidéo du torrent a déjà un hardlink dans le dossier du média du grab. La comparaison se fait par inode, sans aucun nom de fichier. Les échantillons ne comptent pas : « sample » dans le nom, et moins de 300 Mo. Cas typiques :
- un pack « S01 » qui n'apporte qu'une partie de la saison TVDB, comme une partie Netflix d'un anime. L'*arr a importé ce qu'il contenait, mais attend les épisodes manquants et garde le téléchargement ;
- un import fait à la main, sans rattacher le téléchargement.

L'assistant :
1. passe le torrent dans la catégorie après import de son client, celle que l'*arr aurait posée lui-même. Le torrent sort de la file et continue de seeder ;
2. pour Sonarr, lance la recherche des épisodes que la release devait apporter et qui manquent encore, s'ils sont surveillés et déjà diffusés. Au-delà de 25 épisodes, la recherche est laissée à la main : Sonarr interroge les indexeurs épisode par épisode.

Il ne fait rien si :
- une vidéo au moins manque dans la bibliothèque, ou n'y figure que sous un autre média. Si aucune n'y est, la règle 7 (téléchargement inutile) ou la règle 2 (torrent mal nommé) peuvent prendre le relais ;
- le torrent est incomplet, absent de qBittorrent, ou si ses données sont introuvables sur le disque ;
- le client n'a pas de catégorie après import, ou si c'est déjà la catégorie actuelle, car le torrent ne sortirait pas de la file. De même si cette catégorie a un autre dossier : la règle ne déplace jamais rien sur le disque ;
- il a déjà agi sur ce téléchargement dans les dernières 24 h.

Rien n'est importé ni supprimé. Si Sonarr refuse la recherche après le changement de catégorie, le verdict `search-failed` le signale : la recherche est alors à lancer depuis Sonarr. Verdicts : `seed`, `search-failed` et `ignored:…`.

```
INFO     [SIMULATION] ✓ [règle 1 · débloquer la file] [sonarr] Kengan.Ashura.S01.MULTI.VFF.1080p.WEBRip.EAC3.2.0.x265-SQUEEZE : 12/12 vidéo(s) déjà dans la bibliothèque → [seed] Séries animation, recherche de 12 épisode(s) manquant(s)
INFO     ⏭ [règle 1 · débloquer la file] [radarr] Un.Film.2026.1080p.WEB-DL-GRP.mkv : 0/1 vidéo(s) dans la bibliothèque
```

### Règle 2 · torrent mal nommé : la release est bonne, pas le nom du torrent

Au bout du téléchargement, Sonarr et Radarr reconnaissent le média d'après **le nom du torrent dans qBittorrent**, relu à chaque rafraîchissement, et non d'après le titre de la release. Ce nom est souvent celui du fichier, choisi par l'uploader : `Resident.Evil.2026.2026.1080p.AMZN…-KyoGo.mkv` pour la release `Resident.Evil.2026.VOSTFR.1080p.WEB…-KyoGo`.

Avec l'année en double, Radarr y lit le titre « Resident Evil 2026 », un film qui n'existe pas. Il retrouve le film par l'historique du grab, mais celui-ci l'avait rattaché par l'identifiant de l'indexeur. Radarr bloque alors l'import : « matched to movie by ID. Manual Import required ». Sans ce blocage, un identifiant faux suffirait à importer un autre film.

La règle renomme le torrent avec **le titre de la release**. L'*arr relit ce nom à son rafraîchissement suivant, reconnaît le média et importe lui-même, avec ses contrôles habituels (upgrade, échantillon, place libre). Seul le nom affiché change : aucun fichier ne bouge, et le torrent continue de seeder. Le fichier importé garde le titre de la release comme nom de scène : ses formats, VOSTFR par exemple, sont reconnus.

Elle n'agit que sur un téléchargement bloqué « matched … by ID », complet, dont aucune vidéo n'est dans la bibliothèque, et seulement si :
- **le titre de la release désigne à lui seul le même média** pour l'*arr (`/parse`) : le même film, ou la même série avec au moins les épisodes de la file. C'est la preuve qui manquait à l'*arr ;
- le nom actuel du torrent ne désigne aucun autre média ;
- la saison n'est pas une saison demandée sous un autre numéro (règle 5) ;
- **le torrent ne contient aucun fichier suspect**, coché ou non. Sont suspects :
  - les exécutables (`.exe`, `.bat`, `.msi`…) ;
  - les scripts (`.ps1`, `.vbs`, `.js`…) ;
  - les raccourcis (`.lnk`, `.url`) ;
  - les archives (`.zip`, `.rar`…).

  Une fausse release les glisse à côté d'une vidéo leurre. Or Sonarr et Radarr ne les signalent que si rien d'autre n'est importé : une fois renommé, le leurre serait importé. Un tel torrent reste bloqué, avec un avertissement `rename-suspect`.

**Identité confirmée : quand le titre de la release ne suffit pas.** Souvent, le titre de la release ne désigne pas non plus le média pour l'*arr, alors que l'identifiant de l'indexeur était juste. Sonarr et Radarr exigent que le nom redonne exactement, après leur normalisation, un titre qu'ils connaissent, et le moindre écart bloque :
- *Celles qu'on n'a pas eues* : Radarr connaît le titre français, mais lit « N.A. » comme un sigle et garde son « a », alors qu'il retire celui de « n'a » ;
- `Pokémon.Film.14.Noir…` : « Film 14 » en plus et « le » en moins, face à « Pokémon, le film : Noir » ;
- `Le.College.Noir.Complainte.D.Auvergne.S02E06…` : le titre de l'épisode collé à celui de la série ;
- `L.Attaque.Des.Titans.2013.S03…` : le titre français d'Attack on Titan ;
- `Devil.May.Cry.S01…` : la série est enregistrée sous « Devil May Cry (2025) » ;
- `[PM]Pocket Monsters XY Movie 17 Premiere Special with TV Special - Diancie, Princess of the Ore Country…` : un titre alternatif au milieu d'un long nom.

La règle confirme alors l'identité **sans l'identifiant de l'indexeur** :
1. tous les mots utiles d'un titre connu du média sont, dans l'ordre, dans la partie titre du nom du torrent ou du titre de la release. Les titres connus sont ceux de l'*arr (titre, titre original, titres alternatifs) et ceux de Seerr en français et en anglais. Les accents, la ponctuation, la casse et les articles ne comptent pas, les nombres si : « Partie 2 » n'est pas « Partie 1 ». Les écritures courantes se valent : « ø », « æ », « œ », « ß » et le « ı » turc se lisent « o », « ae », « oe », « ss » et « i » ; « ü », « ö », « ä », « å » se lisent aussi « ue », « oe », « ae », « aa » (`Die.Bruecke`, `Laat.Den.Raette.Komma.In`) ; une apostrophe peut être omise (`Carlitos.Way`) ; un chiffre romain vaut son nombre (`The.NeverEnding.Story.3`). Une résolution (`1920x1080`) n'est pas une année. Un mot du titre qui ressemble à la suite d'un nom de release (« French » de « The French Connection », « 2049 » de « Blade Runner 2049 ») n'est lu que s'il suit le mot précédent du titre ; ailleurs, il termine la partie titre : `Godzilla.Vs.Megaguirus.2000` n'est pas « Godzilla 2000 ». Un titre écrit en partie dans un autre alphabet (thaï, japonais, cyrillique…) ne vaut que par ses mots latins : il en faut au moins deux, pas seulement des nombres, et ils doivent former toute la partie titre du nom (`Kimi.no.Na.wa.2016` pour « Kimi no Na wa. 君の名は。 »). « Pokémon: การผจญภัยของพิคาชูและโคโค », titre thaï de « Les secrets de la jungle », se réduisait au seul mot « pokemon ». Si plusieurs titres conviennent, le plus précis est cité ;
2. si le nom porte une année hors du titre, c'est celle du média, à un an près. Un titre de moins de deux mots distinctifs exige cette année dans le nom : un titre d'un seul mot, comme « Ghosts », qui désigne six séries sur TVDB, ou un titre dont un mot ressemble à la suite d'un nom (« Charlotte's Web » ne serait plus que « Charlotte » dans `Charlotte.WEB.1080p`) ;
3. le torrent a au moins une vidéo, aucun fichier suspect, et ses vidéos pèsent au moins le minimum de leur qualité dans l'*arr, en Mo par minute de la durée attendue.

Le torrent prend alors un **nom refait** : la partie titre, jusqu'au bout du titre reconnu puis jusqu'à l'année, la numérotation ou la qualité, devient le titre de l'*arr ; le reste (numérotation, qualité, langue, groupe) ne bouge pas, par exemple `The Ones That Got Away 1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES`. Pour un film, l'année devient celle de Radarr, la seule qu'il relit. `Pokemon.le film.Les.secrets.de.la.jungle.2021…` porte l'année de la sortie française, et Radarr connaît le film en 2020, l'année de sa sortie au Japon : le nom refait porte 2020. Pour une série enregistrée avec son année, comme « JoJo's Bizarre Adventure (2012) », l'année que le nom porte déjà n'est pas répétée : Sonarr ne relit pas `JoJo's Bizarre Adventure 2012 2012 S06E02`. Avant tout renommage, l'*arr relit ce nom (`/parse`) : il doit y voir le même média, la même qualité et les épisodes de la file. Si seule la qualité lue change, un second essai ajoute la source d'origine (`WEB-DL`, `BluRay`…) juste après l'année ou la numérotation, sauf si le nom la porte déjà. Le reste ne change pas : l'*arr importe lui-même, avec ses contrôles habituels, et la règle 7 retire ce qui n'améliorerait rien.

Elle a son propre interrupteur, `IMPORT_ASSIST_IDENTITE_DRY_RUN`, en simulation par défaut. Tant qu'il simule, rien de ce qui découle d'une identité confirmée n'agit, règle 7 comprise. Sinon, rien ne bouge, et la raison est journalisée : aucun titre connu dans le nom, année différente, vidéos trop petites, nom refait que l'*arr ne relit pas comme ce média.

Si l'*arr bloque toujours le torrent 10 minutes après le renommage, l'avertissement `rename-blocked` le signale, et l'import reste à faire à la main. Le torrent n'est jamais renommé deux fois.

**Si un autre import est passé devant entre-temps**, parce que l'*arr a trouvé et importé mieux pendant que celui-ci restait bloqué, le renommer ne servirait à rien : l'*arr le refuserait. La règle 7 le retire alors de la file, si elle en a la preuve (voir « Pas de preuve, pas de geste »). C'est arrivé à Resident Evil (2026) le 2026-11-02 : une version MULTi est arrivée deux heures après la KyoGo.

**Un téléchargement détaché de son média** (voir plus haut) ne peut plus être réglé par un renommage. L'*arr importe avec le média de son suivi, qu'il a perdu, et partirait donc sans film ni série. L'avertissement `rename-orphan` demande un import manuel, sauf si la règle 7 constate que le téléchargement est inutile. L'import manuel n'est pas automatisé : par l'API, il ne contrôle pas l'upgrade, et pourrait remplacer un meilleur fichier.

**Import par titre d'épisode (Sonarr).** Sonarr range une vidéo d'après le numéro de son nom. Une release qui numérote autrement que TVDB est donc mal rangée. La version Netflix de Pokémon (« Pokemon The Series », saison 1) a retiré trois épisodes interdits : S01E18 « Beauty and the Beach », E35 « The Legend of Dratini », E38 « Electric Soldier Porygon ». Tous les suivants sont décalés de 1, puis 2, puis 3. Importée par numéro, « Tentacool and Tentacruel », 18e chez Netflix, finirait sous « Beauty and the Beach ». Sonarr ne reconnaissait pas ce nom, et l'identité confirmée non plus : aucun titre connu de la série dans le nom.

Quand l'identité n'est pas confirmée par le nom, l'assistant lit le titre que porte chaque vidéo après son « SxxEyy », et le compare aux titres des épisodes de la série :
- sans casse, accents ni ponctuation, « & » lu « and », un mot de scène en tête (« FiNAL ») ignoré ;
- le plus long des titres qui conviennent, s'il désigne un seul épisode (à défaut, un seul de la saison du nom), et de 6 lettres ou chiffres au moins.

Si au moins 80 % des vidéos sont reconnues, sans deux vidéos pour un même épisode, chacune est classée. Seuls comptent les épisodes de la prise, hors saison écartée par la règle 5 :
- **épisode vide** : la vidéo est importée en hardlink sous son épisode ;
- **qualité de rang supérieur** dans le profil (480p → 1080p) : elle remplace le fichier en place, comme un upgrade ;
- **qualité au moins égale en place** : le fichier en place reste ;
- **comparaison impossible** (qualité hors profil, pas de proposition d'import de Sonarr) : le fichier en place reste, et rien n'est jeté.

Le score de formats ne départage pas : celui d'un fichier en place dépend de son nom. Les fichiers YLAMARCH de Pokémon, en français mais renommés sans « VFF », comptent 0, quand la version Netflix MULTi compte 85. Comparer les scores aurait remplacé 50 bons fichiers français.

Le journal dit combien de vidéos sont rangées sous un autre numéro que celui de leur nom, avec un exemple. Les vidéos sans titre reconnu restent à importer à la main.

**Quand il n'apporte rien.** Si toutes ses vidéos sont reconnues, qu'aucune n'améliore un épisode et que la release ne vaut pas mieux que ces fichiers d'après la prise, le téléchargement est confié à la règle 7 : retiré de la file sans blacklist, mis en corbeille, où il continue de seeder. Une vidéo non reconnue, ou impossible à comparer, empêche ce verdict. C'est le cas de la version Netflix de Pokémon après l'arrivée de YLAMARCH : ses 52 épisodes, E01 à E57 sans les 3 interdits ni E52-E53, avaient tous un fichier 1080p. Tant que l'import par titre simule, la règle 7 qui en découle simule aussi.

**Quand il a apporté une partie.** Une fois ses vidéos utiles importées, et rien d'autre à attendre, le téléchargement quitte la file comme un import complet de la règle 1 : catégorie après import, seed.

Elle a son propre interrupteur, `IMPORT_ASSIST_TITRES_DRY_RUN`, en simulation par défaut.

**Téléchargement illisible.** L'*arr ne lit parfois ni le nom de la vidéo, ni celui de son dossier, ni celui du torrent : chacun de ses messages est « Unable to parse file ». Sword for Truth (1990), le 3 décembre 2026 : la release prise s'appelait `Sword for Truth 1990 [480p-AAC-Dual Audio]`, le torrent `[MCR] Sword for Truth [480p-AAC-Dual Audio][9AB34DBD]`, sans année, et Radarr n'y voyait aucun film. Un tel téléchargement est traité comme un blocage « matched by ID », avec les mêmes contrôles : le torrent prend le titre de la release, ou un nom refait une fois l'identité confirmée. Seulement pour un film, ou une vidéo seule : Sonarr ne numérote pas les vidéos d'un pack d'après le nom du torrent. Un message au moins qui dit autre chose, et le téléchargement n'est pas illisible. Elle a son propre interrupteur, `IMPORT_ASSIST_ILLISIBLE_DRY_RUN`, en simulation par défaut. Tant qu'il simule, rien de ce qui en découle n'agit, règle 7 comprise.

Verdicts : `rename` (torrent renommé), `import-titles` (importé par titre d'épisode), `useless` (rien à apporter, voir la règle 7), `rename-suspect`, `rename-blocked`, `rename-orphan` et `rename-failed` (à voir à la main), et `ignored:…` (rien à faire, avec la raison).

```
INFO     ✓ [règle 2 · torrent mal nommé] [radarr] Resident.Evil.2026.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264-KyoGo.mkv : le titre de la release désigne bien Resident Evil (2026) : torrent renommé Resident.Evil.2026.VOSTFR.1080p.WEB.EAC3.5.1.H264-KyoGo → Radarr l'importera seul
INFO     [SIMULATION] ✓ [règle 2 · torrent mal nommé] [radarr] Celles.Qu.On.N.A.Pas.Eues.1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES.mkv : identité confirmée, « Celles qu'on n'a pas eues » dans « Celles.Qu.On.N.A.Pas.Eues.1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES.mkv », année 1981 : torrent renommé The Ones That Got Away 1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES → Radarr l'importera seul
INFO     ⏭ [règle 2 · torrent mal nommé] [sonarr] Ghosts.S06E01.NORDiC.1080p.VIAP.WEB-DL.DDP5.1.H.264-ADDICTION.mkv : aucun titre connu de Ghosts (US) dans le nom, à la bonne année : seul l'identifiant de l'indexeur relie ce téléchargement au média
INFO     [SIMULATION] ✓ [règle 2 · torrent mal nommé] [radarr] [MCR] Sword for Truth [480p-AAC-Dual Audio][9AB34DBD] : Radarr ne lit pas le nom du téléchargement (« Unable to parse file »), le titre de la release désigne bien Sword for Truth (1990) : torrent renommé Sword for Truth 1990 [480p-AAC-Dual Audio] → Radarr l'importera seul
```

### Règle 4 · pack incomplet : pack de saison partiel

Sonarr prend tout pack « S01 » pour la saison entière. Un pack qui n'en contient qu'une partie passe donc pour complet : une moitié de saison TVDB, comme une partie Netflix d'un anime, ou une « Part 1 ». Un vrai pack complet est ensuite refusé à chaque recherche, parce qu'il n'améliore pas les épisodes déjà là.

**Au grab.** Dès que Sonarr prend un pack de saison, l'assistant lit sa liste de fichiers dans qBittorrent, qui a le `.torrent` dès le grab. Chaque vidéo passe par le parseur de Sonarr, celui qui servira à l'import. S'il manque au pack des épisodes diffusés, surveillés et sans fichier, l'assistant :
1. arrête le torrent, avant qu'il ait eu le temps de télécharger ;
2. cherche un pack complet de la saison dans Prowlarr ;
3. s'il en trouve un, l'ajoute dans qBittorrent, dans la catégorie du client Sonarr et sous le titre de sa release : Sonarr le reconnaît par ce titre et l'importe comme les siens ;
4. blackliste ensuite le pack partiel depuis la file de Sonarr, sans le supprimer du client ni relancer de recherche. Il le met ensuite en corbeille, arrêté : à peine entamé, il n'a rien à seeder.

**Sans pack complet en français, les trous sont comblés en VO.** Le seul pack complet peut être dans une autre langue, sous le seuil de 50, mais encore accepté par Sonarr, dont le score minimal du profil est de -20. Le pack partiel est alors gardé, et repart.
- Le pack en VO est ajouté à l'arrêt. Ses fichiers passent en « ne pas télécharger », sauf ceux des épisodes manquants, puis il démarre : seuls ces épisodes sont téléchargés.
- Sonarr importe ce qu'il trouve. Une fois ces épisodes importés, l'assistant lance aussitôt leur recherche en français.
- Les upgrades remplaceront ensuite la VO, dès qu'une version française existera à l'unité.

Sans aucun pack complet, le pack partiel repart : mieux vaut une demi-saison que rien.

Un pack complet doit :
- apporter tous les épisodes manquants, d'après la liste des fichiers de son `.torrent` ;
- être un pack de la même saison, ni multi-saisons, ni « Part » ;
- porter le même titre de série que le pack partiel. Une série d'anthologie rassemble sous une fiche TVDB des histoires que leurs releases nomment chacune « S01 ». Ainsi, « Monster: The Lizzie Borden Story » est la saison 4 de « Monster » pour TVDB, mais Sonarr la range en saison 1, celle de Dahmer, qui a 10 épisodes au lieu de 8. Le « S01 complet » serait une autre histoire que celle demandée. Si Sonarr ne reconnaît pas le titre du pack partiel, comme « Pokemon The Series », la version Netflix, ses propres titres pour la série sont admis aussi : « Pokemon ». Un titre qu'il connaît, comme « Monster The Lizzie Borden Story », reste seul juge. Un titre alternatif propre à une autre saison de scène ne l'est jamais : « Pokemon Horizons » est la saison 25 de Pokémon ;
- avoir une qualité autorisée par le profil de la série, au moins aussi bonne que celle du pack partiel ;
- atteindre le seuil du français de son profil, même s'il est moins bien noté que le pack partiel : mieux vaut une saison sans trou. Si le pack partiel est lui-même sous ce seuil, son propre score sert de seuil. Le bonus que le profil donne aux packs ne compte pas, puisque le partiel et ses remplaçants en ont tous. Chaque profil a son échelle :
  - un profil qui note l'audio français par un format à une seule condition, « langue : French », a pour seuil les trois quarts de ce score. Le profil Opti note ce format +20000 : son seuil est 15000. Un pack français 1080p y fait plus de 17000, un pack VOSTFR au plus 13600, un pack anglais environ 3000. Une MULTi d'un tracker français y compte comme française, même sans VFF dans son titre ;
  - les autres profils prennent `IMPORT_ASSIST_PACK_MIN_SCORE`, 50 par défaut. Avec le profil testtesttest, une release qui porte du français fait au moins 80 : VOSTFR 80, VF 110, MULTi d'un tracker français 225, MULTi VFF 335. Une release sans français part de -20, et gagne 10 par format technique (Atmos, Dolby Vision, HDR…). Une MULTi d'un tracker étranger y perd son bonus MULTi. Un pack anglais reste donc sous le seuil ;
- avoir au moins 3 sources et un lien `.torrent`. Un magnet n'a pas de liste de fichiers à lire avant d'être ajouté.

Les requêtes sont « Titre S01 » : le titre de la série, puis un titre alternatif valable pour cette saison, sans accents, comme les noms de releases. Pour Pokémon S04 : « Pokemon S04 », puis « Pokemon Johto League Champions S04 ». Les mieux classés passent d'abord : score, puis qualité, puis sources. Seuls les `.torrent` des 4 premiers sont lus, car chaque lecture passe par un tracker.

Garde-fous :
- **Hit-and-run :** un torrent privé déjà téléchargé à plus de 2 % n'est jamais arrêté. On le laisse finir, et la règle reprend après l'import.
- **Pas de boucle :** au plus 2 remplacements par saison et par semaine. Au-delà, la saison revient à la main.
- **Dossier partagé :** un pack complet publié sous le même nom de dossier que le partiel en partage les fichiers. Le partiel reste alors arrêté dans sa catégorie, parce que la corbeille a son propre dossier : ATM y emporterait les fichiers de l'autre.
- **Vérification interrompue :** si le service redémarre pendant la recherche, le passage de renfort relance le torrent arrêté, passé 30 minutes.

**Après l'import, en filet.** Un pack partiel peut quand même être importé : pris pendant un arrêt du service, magnet sans liste de fichiers au grab, ou torrent privé trop entamé. La règle 1 le trouve alors bloqué dans la file. Au lieu de lancer la recherche des épisodes manquants un à un, l'assistant ajoute un pack complet, choisi de la même façon.
- Une fois ce pack téléchargé, Sonarr importe seul les épisodes manquants, mais refuse de remplacer ceux du pack partiel, faute de les améliorer.
- L'assistant les importe alors à la main, en hardlink, à la place des fichiers du pack partiel, et de ceux-là seulement. Un épisode remplacé entre-temps par une autre release n'est pas touché.
- Le pack partiel, qui n'a plus de fichier dans la bibliothèque, part en corbeille par l'event d'upgrade.
- Si le pack complet est moins bien noté que le partiel, il ne fait que combler les trous : les épisodes du partiel, meilleurs, restent en place. Un pack en VO ne télécharge que les fichiers de ces trous.

**Fin du remplacement.** Une fois chaque épisode prévu pourvu, le pack complet sort de la file de Sonarr en passant dans la catégorie après import, comme avec la règle 1. Ses éventuelles autres vidéos, pour des épisodes déjà mieux pourvus, restent en seed.

Conditions :
- Seul le filet après import dépend aussi de la règle 1 : il remplace la recherche d'épisodes de celle-ci, et n'agit donc que si elle agit.
- Elle demande « On Grab » coché dans le webhook de Sonarr.
- Sans `PROWLARR_URL` et `PROWLARR_API_KEY`, elle signale les packs partiels sans y toucher.
- La saison 0 (épisodes spéciaux) n'est pas traitée.

Verdicts :
- `pack-ok`, `pack-partial` (pack gardé), `pack-replace` ;
- `pack-fill` (pack gardé, trous comblés en VO) ;
- `pack-reimport` (import à la main des épisodes du partiel) ;
- `pack-done` (remplacement terminé, pack complet sorti de la file) ;
- `pack-skipped` et `pack-error` ;
- `pack-stopped` et `pack-resumed`, qui tracent l'arrêt d'un torrent et sa relance.

Les remplacements sont dans la table `pack_replace`.

**Saisons trouées.** Sonarr cherche les épisodes d'une série à son ajout, puis n'écoute plus que le RSS. Un épisode sans release à l'unité reste donc manquant, même quand un pack de la saison existe : Sonarr refuse ce pack, parce que d'autres épisodes ont déjà mieux ou sont dans la file. StuGo, demandé le 20 novembre 2026, en est l'exemple. Sur 40 épisodes, 2 avaient un fichier, 7 étaient dans la file, et les 31 autres n'avaient aucune release à l'unité. Un pack anglais de la saison existait.

À chaque passage de renfort, l'assistant regarde les séries demandées dans Seerr, les demandes récentes d'abord, saison surveillée par saison surveillée. Une série qu'aucune demande des 30 derniers jours ne nomme suit aussi `IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN` : en simulation, elle est examinée sans que rien ne parte. Une série demandée de nouveau est examinée comme avant l'élargissement, toutes ses saisons surveillées comprises : la recherche de Sonarr qui suit la demande les couvre toutes. Une série dont chaque saison a, d'après les statistiques de Sonarr, un fichier pour chaque épisode surveillé déjà diffusé n'est pas lue plus avant. Un trou est un épisode :
- diffusé depuis plus de 24 h ;
- surveillé, sans fichier ;
- sans téléchargement dans la file de Sonarr. Un téléchargement mort pour lequel la règle 6 n'a trouvé aucune autre version ne compte pas : le pack part en parallèle, le mort reste, et le premier fini gagne. C'est le cas de Pokémon S04, un magnet resté sans liste de fichiers. Une version qu'une course a prise en plus, morte à son tour, ne compte pas non plus : le verdict de la course, noté au nom de l'original, vaut pour elle. Les deux packs morts de Mushi-Shi S02 tenaient ainsi ses dix trous ;
- d'une série ajoutée depuis plus de 2 h, et d'une saison demandée depuis plus de 2 h. La recherche de Sonarr à l'ajout prend une minute : American Dragon, demandée à 23:18:00, avait ses releases à 23:18:57. Pour une série déjà diffusée, ce qui manque ensuite manque pour de bon, car le RSS n'apporte que des nouveautés. Seule la diffusion récente garde 24 h, le temps que la release à l'unité arrive. Chaque saison compte depuis sa propre demande : la saison 1 de Pokémon, demandée un matin, ne retarde pas la saison 4, demandée la veille. Une saison que seule une demande de plus de 30 jours nomme compte depuis la plus récente de la série.

S'il y en a, l'assistant cherche un pack de la saison dans Prowlarr, comme pour un pack partiel, mais :
- sans qualité de référence, et avec pour score de référence le seuil du français du profil : tout pack que Sonarr accepterait vaut mieux que rien, mais les packs français passent d'abord, et les autres sont notés « en VO » ;
- le titre de série du pack doit être celui de la série, un de ses titres alternatifs pour cette saison, ou celui d'une release déjà prise pour elle. C'est le garde-fou des anthologies.

Les requêtes sont « Titre S01 », pour le titre de la série et ses titres alternatifs valables pour la saison, deux au plus. Avec `IMPORT_ASSIST_SANS_TIRET_DRY_RUN=false`, le premier titre qui lie deux mots d'un tiret est aussi cherché sans lui : « Mushi-Shi » donne aussi « Mushishi S02 ». Les releases de la saison 2 portent ce nom, que Sonarr ne rattache qu'à la saison de scène 1. En simulation, ce que cette requête aurait trouvé de plus est journalisé à part, comme pour la lecture propre.

Le pack trouvé ne télécharge que les fichiers des trous, dans la catégorie du client Sonarr de la série. Il est ensuite suivi comme un comblement en VO, jusqu'à l'import, puis la recherche en français.

**Dès la fin de la recherche de Sonarr.** Entre deux passages de renfort, toutes les 5 minutes, l'assistant lit les demandes de séries créées, approuvées ou modifiées dans Seerr ces 3 dernières heures. Une série est examinée, toutes saisons surveillées comme au passage de renfort, dès que Sonarr ne cherche plus pour elle. La saison demandée dans Seerr (TMDB) n'est pas toujours celle de Sonarr (TVDB), que la règle 5, passée juste avant, vient d'accorder. Sonarr ne cherche plus quand il n'a aucune recherche (`SeriesSearch`, `SeasonSearch`, `EpisodeSearch`, une recherche de tous les manquants) ni aucun rafraîchissement de la série en attente ou en cours, ni fini depuis moins de 3 minutes, le temps que ses prises entrent dans la file. Il n'attend pas les deux heures du passage de renfort, qui reste le filet. Une demande n'est examinée qu'une fois par changement (`veille` dans le journal), sauf si la limite de 2 saisons par passage la laisse au regard suivant. Son interrupteur est `IMPORT_ASSIST_VEILLE_DRY_RUN`. En simulation, la règle 5 qu'il fait passer d'abord est simulée aussi : elle n'agit pas plus tôt qu'au passage de renfort.

**VO de dernier recours.** Un profil dont le score minimum exige du français, comme Opti relevé à 10 000, fait refuser toute VO à Sonarr. Un trou ne reste pas vide pour autant :
- au passage de renfort seulement, deux heures au moins après la demande, si aucun pack au minimum n'apporte les trous, un pack sous ce minimum est cherché, pour les seuls trous diffusés depuis plus de 3 jours : la VOSTFR d'une nouveauté arrive souvent dans les jours qui suivent sa diffusion. Son plancher est 0 : ni BR-DISK, ni Extras, notés -100 000 dans Opti. Les autres formats négatifs d'Opti exigent le français ;
- faute de pack, ces trous sont cherchés à l'unité par la recherche interactive de Sonarr, 5 au plus par examen. La release qu'il classe en tête est prise, comme un « télécharger quand même » : seul son refus « score sous le minimum » est levé. Elle n'apporte que des trous, et le détrompeur la veut de cette série ;
- à la fin de la recherche de Sonarr, rien n'est pris en VO : la saison attend le passage de renfort (`pack-hole-wait`) ;
- si la VO prise meurt, la règle 6 lève aussi le refus du minimum pour sa course, et seulement pour elle.

Ces gestes ont leur propre interrupteur, `IMPORT_ASSIST_VO_DRY_RUN`. En simulation, le verdict reste « aucun pack », et ce qu'ils auraient pris est journalisé à part. Un minimum de 0 ou moins, celui de tous les profils aujourd'hui, ne change rien : un pack que Sonarr accepterait comble déjà les trous.

Garde-fous :
- 2 saisons au plus par passage, car chaque recherche interroge tous les indexeurs ;
- une saison déjà examinée ne l'est de nouveau qu'après 3 jours, une erreur après 24 h ;
- rien tant qu'un pack ajouté pour la saison, ou qui en apporte des trous, est encore en route ;
- la même limite que les remplacements : 2 par saison et par semaine ;
- une vieille série incomplète, non demandée, ne se comble pas d'elle-même.

Verdicts :
- `pack-hole-disk` (trous comblés depuis le disque, voir la lecture propre) ;
- `pack-hole-fill` (pack pris pour les trous, « en dernier recours » sous le minimum du profil) ;
- `pack-hole-vo` (VO de dernier recours prise à l'unité) ;
- `pack-hole-none` (aucun pack ne les apporte) ;
- `pack-hole-wait` (rien en français à la fin de la recherche de Sonarr : la VO attend le passage de renfort) ;
- `pack-hole-skip` (limite atteinte, ou aucun client) ;
- `pack-hole-error`.

```
INFO     [SIMULATION] ✓ [règle 4 · pack incomplet] [sonarr] StuGo S01 : 31 épisode(s) diffusé(s) depuis plus de 24 h, sans fichier ni téléchargement → pris en VO dans StuGo.S01.1080p.HULU.WEB-DL.DD5.1.H.264-BTN (seedpool (API), 4 sources, score -10) : 31 fichier(s) téléchargé(s) sur 40, dans Rays_Le _Chat
```

```
INFO     [SIMULATION] ✓ [règle 4 · pack incomplet] [sonarr] Kengan.Ashura.S01.MULTI.VFF.1080p.WEBRip.EAC3.2.0.x265-SQUEEZE : pack partiel : 12/24 épisodes attendus de la saison 1 → remplacé par Kengan.Ashura.S01.MULTi.VFF.1080p.WEBRiP.EAC3.2.0.x265-T3KASHi (C411, 15 sources, score 195)
INFO     [SIMULATION] ⏭ [règle 4 · pack incomplet] [sonarr] Ranma ep 15-21 : pas un pack de saison
```

**Lecture propre.** Le parseur de Sonarr ne lit pas les vieux OAV ni les rips de DVD, et il confond deux séries du même nom. Les demandes du 2 décembre 2026 en ont montré quatre cas :
- `[Fansubber]_Ninja_Resurrection_-_01_[7FEC8F14].mkv`, `Hakkenden 08.avi` : ni « S01E01 », ni numéro qu'il rattache à une série standard ;
- `[1998] Ninja Resurrection_魔界轉生 (魔界転生)_OVA` : la release n'a pas de « S01 », et la recherche « Ninja Resurrection S01 » ne la trouve pas ;
- `[hchcsen] Rurouni Kenshin S01E01 Handsome Swordsman of Legend…` : Sonarr range la série de 1996 sous le remake de 2023, et lisait 0 épisode sur 27 dans le bon pack ;
- Blood Reign, demandé en film et en série : les deux épisodes de l'OAV étaient déjà sur le disque, dans le torrent du film, et la série restait vide.

La règle lit alors elle-même, sans contredire Sonarr : une vidéo qu'il range sous la série garde sa lecture, même dans une autre saison.
- **Une vidéo qu'il range sous une autre série du même nom** est de celle-ci si le titre exact de son épisode, de même numéro, suit son « SxxEyy », et que celui de l'épisode de l'autre série ne le suit pas.
- **Une vidéo dont il ne tire aucun épisode** se lit à son nom, une fois ôtés les titres connus de la série : le nombre d'un titre n'est pas un numéro (« Golgo 13 - 05 » est l'épisode 5, « Golgo 13 - The Professional » n'est rien). Elle se lit à « S01E05 » ou « 1x05 » ; à défaut, à un numéro dit comme tel (« Episode 05 », « E05 », « OAV 1 », « #3 ») ; à défaut, à un nombre seul, ni année, ni résolution, ni codec, ni « 5.1 ». Deux numéros différents, marqués ou non (« Hakkenden OVA 2 - 05 »), un numéro à décimale (« Ep11.5 », un récapitulatif que TVDB range dans les spéciaux), une bande-annonce, un générique, un bonus, une image de disque (`.iso`, `VIDEO_TS`) : rien n'est lu. Un numéro sans saison est le numéro absolu de l'épisode, son rang dans la série. Il n'est lu que là où TVDB le numérote de même. TVDB compte les récapitulatifs de Nana (« 11.5 » est l'absolu 12) : chez une release qui les nomme « Ep11.5 », « Ep20 » se lirait sinon d'un épisode trop tôt. Jusqu'à « Ep11 », les deux numérotations s'accordent et le numéro se lit. Il n'est sûr que si la série n'a qu'une saison, ou si les vidéos vont exactement de 1 au nombre d'épisodes de la série : une saison 2 numérotée de 1 à 7 se lirait sinon comme la saison 1. Pour deux vidéos d'un même épisode, la plus grande seule : le pack de Ninja Resurrection en a trois versions.
- **Les autres vidéos du lot** (le pack, ou le torrent) gardent de deux pièges, cherchés le 4 décembre 2026 :
  - quand l'une d'elles porte un titre connu de la série devant son numéro, en entier ou en partie (« Hakkenden 08 »), celles qui en portent un autre sont d'une autre série, que Sonarr les numérote ou non. « Ninja Scroll - 01 », un film plus gros, passait sinon pour l'OAV 1 de Ninja Resurrection ;
  - un chiffre seul, sans marque, n'est lu que si le lot a aussi le 1 et le 2 ainsi écrits. « Youma 2 » seul, ou la trilogie « Youma », « Youma 2 », « Youma 3 », sont des films, pas les épisodes 2 et 3.
- **Une release qu'il ne range pas sous la saison**, ni sous une autre série, peut encore servir. Il faut que Prowlarr la range en films ou en séries (pas la bande originale), et que son nom porte un titre connu de la série, une fois mis de côté le groupe, la saison, l'année et les langues qui le précèdent. Une année parmi elles doit être celle de la série, à un an près. Un épisode seul (« S01E05 ») n'est jamais un pack. La release prend alors un **nom refait**, que Sonarr doit relire comme la saison complète de la série : le titre de la série, « S01 », puis la suite du nom sans sa numérotation, et enfin les mentions de tête, groupe en premier s'il le faut, comme `Ninja Resurrection S01 魔界轉生 (魔界転生)_OVA`. C'est sous ce nom que le torrent est ajouté, et que Sonarr le suit jusqu'à l'import. Sans source dans son nom, sa qualité est inconnue de Sonarr : le pack ne fait alors que combler les trous, comme un pack d'une autre langue.

Pour les saisons trouées, la lecture propre :
1. **cherche d'abord sur le disque**, dans les torrents hors corbeille et hors de la file de Sonarr dont le nom porte un titre connu de la série. Leurs vidéos entières (cochées, téléchargées, présentes) sont lues ensemble, comme celles d'un pack. Une vidéo n'est prise que si tous ses épisodes sont des trous, et pas si elle a déjà un lien sous une série de Sonarr, d'après l'index : sous une autre, elle est à elle ; sous celle-ci, elle y est déjà. Un torrent dont toutes les vidéos sont ainsi rangées n'est pas lu, et Sonarr ne lit chaque vidéo qu'une fois par passage. Elle est importée en lien dur, sans `downloadId` : rien n'est téléchargé, rien n'est suivi. Sa qualité est celle que Sonarr lit dans son nom, à défaut dans celui de son torrent, inconnue sinon. Le torrent d'un film peut servir : un OAV demandé en film et en série est gardé deux fois, comme Blood Reign ;
2. **cherche ensuite « Titre S01 », puis le titre seul** si la première recherche ne donne rien : les releases d'OAV n'ont pas de « S01 ». Une même requête n'est faite qu'une fois par saison examinée ;
3. **admet un pack de plusieurs saisons**. Il comble aussi les trous des autres saisons, qu'on ne recherche plus tant qu'il est en route.

Au grab et après l'import, un pack partiel est lu de la même façon. Le `.torrent` d'un pack ajouté est lu à l'ajout, et la lecture de chaque vidéo est gardée (`pack_replace.files`). Sonarr importe ce qu'il sait lire ; à la fin du remplacement, les vidéos qu'il ne numérote pas (« Invalid season or episode ») sont importées en lien dur d'après cette lecture.

Elle a son propre interrupteur, `IMPORT_ASSIST_LECTURE_DRY_RUN`, en simulation par défaut. Il suit aussi celui de la règle 4, et celui des saisons trouées pour celles-ci. En simulation, la règle lit comme avant et décide seule. Ce que la lecture propre aurait fait de plus est journalisé à part, en simulation : `pack-hole-disk`, `pack-hole-fill` précédé de « lecture propre : », et « (lecture propre, en simulation : 27/27) » dans le verdict d'un pack partiel.

```
INFO     [SIMULATION] ✓ [règle 4 · pack incomplet] [sonarr] Blood Reign: Curse of the Yoma S01 : 2 épisode(s) diffusé(s) depuis plus de 24 h, sans fichier ni téléchargement → 2 comblé(s) depuis le disque, sans téléchargement : 2 vidéo(s) de « [Kuraze] Blood Reign - Curse of the Yoma (DVD H264 Hi10p AC3) », importée(s) en lien dur
```

### Règle 5 · bonne saison : accorder la demande Seerr et la saison Sonarr

Seerr demande des saisons numérotées comme TMDB, Sonarr les range comme TVDB, et les deux ne s'accordent pas toujours. « Monster: The Lizzie Borden Story » est une mini-série d'une saison pour TMDB, mais la saison 4 de « Monster » pour TVDB. Seerr a demandé la saison 1, et Sonarr y a rangé les 8 épisodes de Lizzie Borden, sous les titres de Dahmer, qui en compte 10.

C'est la demande qui tranche. À chaque passage, avant les autres règles, l'assistant relit les demandes de séries Seerr des 30 derniers jours, approuvées ou terminées. Pour chaque saison demandée, il compare ses épisodes TMDB avec ceux de la saison TVDB de même numéro : nombre, dates de diffusion, titres.
- Si elles collent, rien à faire.
- Sinon, il cherche la seule autre saison TVDB qui colle : toutes les dates identiques, ou au moins 80 % des titres, car les épisodes à venir n'ont pas de date. Pour Lizzie Borden, c'est la S04, avec 8/8 dates et 8/8 titres, alors que la S03 a aussi 8 épisodes mais aucun en commun.
- Si aucune saison ne colle, ou si plusieurs collent, il le signale et ne touche à rien.

Quand une saison est trouvée, l'assistant :
1. surveille la saison TVDB trouvée ;
2. reprend les fichiers de la demande rangés dans la saison demandée, ceux dont la release porte le titre de la fiche demandée :
   - il les réaffecte aux épisodes de même numéro de la bonne saison, par un import manuel sur place, puis les range par un renommage. Rien n'est copié ni supprimé, et le torrent reste lié ;
   - c'est tout ou rien : si un épisode cible a déjà un fichier, aucun fichier ne bouge ;
3. cesse de surveiller la saison demandée, sauf si une autre demande la vise ou si elle garde des fichiers d'une autre release.

La règle 1 ne cherche plus les épisodes manquants de la saison écartée, même en simulation. La règle 4 n'y cherche pas non plus de pack complet, et la règle 2 n'y renomme rien.

Elle demande `SEERR_URL` et `SEERR_API_KEY`. Verdicts : `accord-fix` et `accord-unknown`, journalisés sous `seerr-<demande>-s<saison>`.

Limites :
- Seerr peut repasser la demande en « partiellement disponible » à son prochain scan, une fois la saison demandée vidée.
- Une saison TMDB qui couvre une partie d'une saison TVDB, comme les parties d'un anime, n'est pas encore accordée.
- La règle n'aide pas Sonarr à trouver une release d'anthologie nommée « S01 » pour une saison 4 : elle range ce qu'il a déjà pris.

```
INFO     [SIMULATION] ✓ [règle 5 · bonne saison] [sonarr] Monster (2022) S01 (demande Seerr 912, Hind) : saison 1 demandée = S04 TVDB (8/8 dates et 8/8 titres identiques) → S04 surveillée, S01 plus surveillée, 8 fichier(s) réaffecté(s) de S01 à S04
INFO     [SIMULATION] ✓ [règle 1 · débloquer la file] [sonarr] Monster.The.Lizzie.Borden.Story.S01...-BYOR : 8/8 vidéo(s) déjà dans la bibliothèque → [seed] Rays_Le _Chat (règle 5 : la saison 1 demandée est une autre saison TVDB, ses épisodes manquants ne sont pas cherchés)
```

### Règle 6 · téléchargement mort : plus aucune source

Un torrent sans source reste dans la file de Sonarr ou de Radarr indéfiniment. Aucun des deux ne le remplace, et la demande attend, parfois des mois.

**Quand un téléchargement est-il mort ?** À chaque passage, l'assistant regarde les téléchargements en cours des files. Un téléchargement est mort quand, depuis `IMPORT_ASSIST_MORT_JOURS` jours (3 par défaut), il n'a rien reçu, sans aucune source connectée et sans débit. Ne comptent pas :
- un torrent fini ;
- un torrent qui attend son tour, se vérifie ou se déplace ;
- un torrent dont les fichiers ont disparu, qui est un autre problème ;
- un torrent sans date d'ajout, qu'on ne peut pas juger.

Un torrent mis en pause à la main compte aussi : s'il ne reçoit plus rien, il bloque la demande comme les autres.

**Un mort-né n'attend pas 3 jours.** Un torrent qui n'a jamais rien reçu depuis son ajout, et dont aucune copie complète n'a jamais été vue, est jugé mort au bout de `IMPORT_ASSIST_MORT_JAMAIS_HEURES` (12 h par défaut). C'est le cas d'une release grabbée sans aucun seeder, comme les épisodes FW de StuGo sur TR4KER, ou d'un magnet dont les métadonnées n'arrivent jamais. Ce délai court a sa propre simulation, `IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN`. Tant qu'il simule, rien de ce qui en découle n'agit, règle 7 comprise. Passé `IMPORT_ASSIST_MORT_JOURS`, le torrent suit la règle comme les autres.

**Rien à remplacer.** Si le fichier en place vaut déjà au moins la release morte, aucune recherche n'a lieu : la règle 7 retire le téléchargement (voir plus bas). Cela ne vaut qu'avant le début d'une course.

**Seulement pour une demande qui attend.** Une course sert un film, ou au moins un épisode, surveillé et sans fichier. Sinon, aucune recherche n'a lieu, et le verdict `dead-wait` en donne la raison :
- un épisode non surveillé, comme ceux d'une saison où un alias a rangé les releases d'une autre série ;
- un film ou une série non surveillés ;
- un fichier déjà en place : la release morte n'était qu'un upgrade.

Une course déjà lancée est alors close, et ses téléchargements sont jugés un par un. Le 2026-11-24, des épisodes de Pokémon Horizons, rangés par Sonarr dans la saison 20 non surveillée, avaient lancé 28 courses, et autant de prises mortes.

**La course.** Sinon, le téléchargement mort n'est **ni blacklisté ni retiré**, car un seeder peut revenir, même après des mois. L'assistant lance une course :
1. **Le choix de l'autre version.**
   - Sonarr ou Radarr cherche les autres versions du même film, ou des mêmes épisodes. L'assistant prend la meilleure dans leur propre ordre de préférence : qualité, score de formats, langue.
   - Elle est prise **quel que soit son nombre de sources**.
   - Les seuls refus passés outre sont « la place est prise dans la file », justement par le téléchargement mort, et « pas assez de sources ». Une release morte prise sous le score minimum de son profil, comme la VO de dernier recours de la règle 4, n'a d'autres versions qu'en dessous de lui : pour elle seule, le refus « score sous le minimum » l'est aussi, au plancher de 0 (ni BR-DISK, ni Extras).
   - La release déjà prise est écartée. Le nom du torrent ne permet pas de la reconnaître : `Parking.mkv` dans qBittorrent, `Parking (2008) Chung Mong-Hong DVDRip…` chez l'indexeur. L'assistant lit donc dans l'historique de l'*arr ce qui a été noté à la prise : le guid de la release, et son titre sur cet indexeur. La même release sur un autre tracker reste une vraie alternative : c'est un autre torrent, avec d'autres sources.
   - Une version que qBittorrent a déjà est écartée, quand l'indexeur donne son hash.
   - Le grab se fait comme un « télécharger quand même » dans l'*arr, en un seul appel. S'il est refusé, par exemple par qBittorrent pour un torrent qu'il a déjà, un avertissement le signale et la version compte comme un essai. La suivante attend la période suivante.
2. **Le premier téléchargement fini et importé gagne**, l'original compris si son seeder revient. Les autres versions sortent alors de la file, sans blacklist, et partent en corbeille, arrêtées. Un torrent privé déjà entamé reste en route, et une version finie continue de seeder.
3. Si toutes les versions de la course meurent à leur tour, la suivante est prise, une par période de `IMPORT_ASSIST_MORT_JOURS`, jusqu'à `IMPORT_ASSIST_MORT_ESSAIS` versions (5 par défaut), prises refusées comprises. Ensuite, on attend que l'une reparte.
4. Sans autre version, l'original reste seul et en route. Une nouvelle recherche a lieu au plus une fois par période.

Si une version finie n'est pas importée, parce que l'*arr la bloque dans sa file, un avertissement le signale, et l'import reste à faire à la main. Les autres versions continuent.

Pour une série, une autre version doit couvrir tous les épisodes du téléchargement mort : un pack ou un multi-épisodes. La recherche se fait sur le premier de ces épisodes.

Garde-fous : au plus 5 recherches par passage, les téléchargements les plus anciens d'abord. Une course qui a épuisé ses essais ne cherche plus, et ne prend pas de place. Une erreur, par exemple une recherche qui échoue, est journalisée : le nouvel essai attend 24 h. Rien n'est supprimé.

Verdicts :
- `dead-race` : une autre version est prise en plus ;
- `dead-wait` : aucune autre version, ou aucune demande n'attend ce téléchargement : on attend ;
- `dead-won` : une version a gagné, les autres sont en corbeille ;
- `dead-blocked` : une version est finie mais pas importée ;
- `dead-refused` : la prise a été refusée, elle compte comme un essai ;
- `dead-error` : une erreur, avec un nouvel essai au bout de 24 h.

Les courses sont dans la table `dead_race`.

```
INFO     [SIMULATION] ✓ [règle 6 · téléchargement mort] [radarr] Féroce.2017.FRENCH.1080p.WEB.H264-ViVENDi : plus rien reçu depuis 14 j → autre version prise en plus, Feroce.2017.MUET.VO.1080p.WEB.AAC.2.0.H264-FABZ (C411 (Prowlarr), 18 source(s), score 101) ; la première finie gagnera
INFO     [SIMULATION] ⏭ [règle 6 · téléchargement mort] [radarr] Parking.mkv : rien reçu depuis son ajout il y a 39 j, aucune copie complète jamais vue, aucune autre version trouvée : on attend, le torrent reste en route
```

### Règle 7 · téléchargement inutile : la bibliothèque a déjà mieux

Un téléchargement fini que l'*arr n'importera jamais, parce que la bibliothèque a déjà mieux, reste bloqué dans sa file indéfiniment. Jellyfin, s'il lit les dossiers de téléchargement, le montre en double. La règle le reconnaît de deux façons, quand aucune de ses vidéos n'est dans la bibliothèque :
1. **l'*arr a refusé chacune de ses vidéos** parce qu'elle n'améliore pas le fichier en place (« Not an upgrade », « Not a Custom Format upgrade », « Not a quality revision upgrade »). La file donne une entrée de statut par fichier, ou une seule au nom du téléchargement pour une vidéo unique, alors laissée en `importPending` avec un avertissement. Les échantillons refusés comme tels ne comptent pas. C'est le cas de Veronica Mars SN2P : un pack à 150, contre 160 à 235 pour les 72 épisodes en place. C'est aussi le cas de la SUPPLY de Resident Evil (2026) : une vidéo à 151, contre 231 en place ;
2. **un téléchargement bloqué « matched by ID »** (règle 2), quand l'*arr ne prendrait pas la release pour un upgrade. Il suit sa propre règle, d'après le profil : les qualités d'un groupe partagent son rang. Le fichier en place reste si les upgrades sont désactivés, s'il atteint le seuil du profil (rang et score), si sa qualité est de rang supérieur, ou si, à rang égal, la release n'apporte pas l'écart minimal de score du profil. Pour une série, chaque épisode du téléchargement doit avoir un tel fichier. C'est le cas de la KyoGo de Resident Evil (2026) : WEBDL-1080p à 51, contre la kazui MULTi en place, WEBDL-1080p à 171. La release est notée avec son indexeur et sa taille : une MULTi de tracker français bloquée devant une VOSTFR à 51 vaut 151 pour Radarr, et non 30, et c'est un upgrade.

La règle 6 lui confie aussi **un téléchargement mort**, avant le début d'une course, quand l'*arr ne le prendrait pas pour un upgrade, selon la même règle. C'est le cas de Ranma ½, épisodes 15 à 21 : une release italienne que Sonarr ne sait pas lire (Unknown, -20), contre une VF au seuil du profil, que rien ne remplacera plus.

**Pas de preuve, pas de geste.** L'*arr juge une release sur un nom, et ce nom change en route : le titre du tracker à la prise, avec les langues de son indexeur ; celui du torrent dans la file ; celui que la règle 2 lui referait. Le 14 décembre 2026, la seule VF de « L'autre monde » (Now and Then, Here and There) a été jetée ainsi. Sonarr l'avait notée 1710 à la prise, contre 80 pour les épisodes japonais en place. Mais la règle l'a jugée sur le nom interne du torrent, « L'autre monde S01 intégrale-NoTag », qui ne dit ni la langue ni la qualité : Unknown, -20. Un téléchargement n'est donc retiré que sur preuve :
- **la comparaison part de la prise**, notée dans l'historique de l'*arr. Chaque jugement qu'il a rendu sur la release, à la prise puis dans sa file, et celui du nom refait, doit la donner perdante face à chaque fichier en place. L'un d'eux au moins doit porter sur une qualité connue, sauf si plus rien ne peut remplacer le fichier : seuil du profil atteint, ou upgrades désactivés ;
- **sans prise dans l'historique, ou si les jugements divergent, rien n'est jeté**. Le téléchargement suit son cours : renommé (règle 2), il est importé par l'*arr, ou refusé une fois son audio lu ; mort (règle 6), il attend ;
- **le refus de l'*arr à l'import vaut preuve**, car il lit alors la langue des pistes audio. Dragon Ball Super Beerus, le 24 décembre 2026 : annoncé en français, il avait huit pistes audio, aucune en français. Deux exceptions, quand un fichier en place n'a pas le français que la prise annonçait : les sous-titres, que l'*arr ne lit pas (une VOSTFR dont les fichiers ne portent pas la marque passe pour une VO), et des pistes audio sans langue, pour lesquelles il se rabat sur les noms, puis sur la langue originale. Le téléchargement reste alors dans la file, à voir à la main, avec le verdict `ignored`.

Le téléchargement inutile sort de la file **sans blacklist** : l'*arr ne le reprendra pas, puisqu'il n'est pas un upgrade. Le torrent part en corbeille, où **il continue de seeder**. Un téléchargement mort y est arrêté, puisqu'il n'a rien à seeder, sauf un torrent privé déjà entamé. Rien n'est supprimé. Verdict : `useless`.

Une vidéo unique refusée pour un autre motif, ou un dossier sans rien à importer, n'est jamais touché : l'assistant journalise le motif de l'*arr, une fois par jour, avec le verdict `ignored`. Seule exception, la release piégée, plus bas.

**La release piégée.** Un torrent sans aucune vidéo, mais avec un exécutable, un script ou un raccourci (`.exe`, `.scr`, `.lnk`…), est un piège. Il en arrive sur les indexeurs publics dans les heures qui suivent la diffusion d'un épisode ou la sortie d'un film : `South Park S29E06 1080p WEB H264-MeGusta.scr` sur 1337x, par exemple. Sonarr et Radarr les bloquent, mais leur réglage « Fail Downloads » ne les fait pas échouer. Le hash annoncé par l'indexeur n'est pas celui du torrent reçu, donc l'*arr ne relie pas le téléchargement à son grab : il ignore de quel indexeur il vient. La règle :
1. retrouve le grab : par l'identifiant du téléchargement, sinon au même nom, pour le même média, dans les 14 derniers jours, parmi les grabs dont le hash n'est celui d'aucun torrent de qBittorrent. Une vraie release du même nom, présente dans qBittorrent, n'est jamais visée ;
2. le marque échoué dans l'*arr (`/history/failed`), qui met la release en liste noire et en cherche une autre, selon son réglage « Redownload Failed » ;
3. arrête le torrent et le met en corbeille. Rien n'est supprimé : les fichiers partent au vidage de la corbeille.

Une archive seule (`.rar`, `.zip`…) n'est pas un piège : une release de scène peut être en RAR. Elle a son propre interrupteur, `IMPORT_ASSIST_PIEGE_DRY_RUN`, en simulation par défaut. Verdict : `trap`.

**Le filet hors file.** La corbeille attend un signal : un event sur un fichier de la bibliothèque, ou une ligne de file. Un signal raté n'est jamais rattrapé, et le torrent reste en seed sans plus servir à rien : un import refusé puis sorti de la file, un upgrade passé avant que l'index connaisse le fichier. À chaque passage, la règle regarde donc aussi l'état réel des torrents hors file. L'un d'eux part en corbeille, où il continue de seeder, s'il remplit toutes ces conditions :
- il est fini depuis plus de `CLEANUP_GRACE_HOURS` (24 h) et rangé dans une catégorie après import d'un client Sonarr ou Radarr ;
- un *arr l'a pris : son historique garde le grab. Un ajout manuel n'est jamais touché ;
- aucune de ses vidéos n'est dans le dossier du média. C'est vérifié sur le disque, inode par inode, car l'index ne connaît un import à la main qu'à la sync suivante ;
- la bibliothèque a déjà chaque épisode, ou le film, par un autre fichier présent sur le disque. Sinon, le torrent est peut-être la dernière copie ;
- la preuve est faite que ces fichiers valent la release, comme plus haut. Sans elle, le torrent est peut-être la dernière copie d'une VF qui a cédé sa place à une VO : il reste où il est, et l'assistant le dit une fois, avec le verdict `useless-doubt` ;
- il n'est jamais sorti de la corbeille : si c'est le cas, quelqu'un l'a voulu.

Si le dossier du média est vide, par exemple quand un montage manque, la règle ne conclut rien. Elle traite au plus 10 torrents par passage, les plus anciens d'abord. Le verdict est le même : `useless`.

```
INFO     ✓ [règle 7 · téléchargement inutile] [sonarr] Veronica.Mars.iNTEGRALE.MULTi.WEBRiP.1080p.x265-SN2P : Sonarr refuse les 72 vidéo(s) : la bibliothèque a déjà mieux pour chacune → retiré de la file sans blacklist, en corbeille, où il continue de seeder
INFO     ✓ [règle 7 · téléchargement inutile] [radarr] Resident.Evil.2026.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264-KyoGo.mkv : la bibliothèque a déjà mieux (WEBDL-1080p, score 171) que la release Resident.Evil.2026.VOSTFR.1080p.WEB.EAC3.5.1.H264-KyoGo (WEBDL-1080p, score 51) → retiré de la file sans blacklist, en corbeille, où il continue de seeder
INFO     ✓ [règle 7 · téléchargement inutile] [sonarr] Ranma ep 15-21 : plus rien reçu depuis 157 j, et la bibliothèque a déjà mieux (WEBRip-1080p, score 1935, pour les 4 épisodes, seuil du profil atteint) que cette release (Unknown, score -20) → retiré de la file sans blacklist, en corbeille et arrêté : il n'a rien à seeder
INFO     [SIMULATION] ✓ [règle 7 · téléchargement inutile] [radarr] Resident.Evil.2026.MULTi.CA.1080p.WEB.H265-SUPPLY : Radarr refuse les 1 vidéo(s) : la bibliothèque a déjà mieux pour chacune → retiré de la file sans blacklist, en corbeille, où il continue de seeder
INFO     [SIMULATION] ✓ [règle 7 · téléchargement inutile] [sonarr] Lanterns.2026.S01E02.DV.HDR.2160p.WEB.H265-CAKES : hors de la file, aucune de ses 1 vidéo(s) n'est dans la bibliothèque, qui a déjà tout par d'autres fichiers, au moins aussi bons (WEBDL-1080p, score 1935, seuil du profil atteint) que la release (WEBDL-2160p, score 80) → en corbeille, où il continue de seeder
INFO     [SIMULATION] ⚠ [règle 7 · téléchargement inutile] [sonarr] South Park S29E06 1080p WEB H264-MeGusta : South Park S29E06 1080p WEB H264-MeGusta.scr et aucune vidéo : release piégée → grab (1337x (Prowlarr)) marqué échoué dans Sonarr, qui met la release en liste noire, torrent arrêté et mis en corbeille
```

### Le contrôle des prises : chaque prise de Sonarr et de Radarr

Rien ne contrôlait les prises de Sonarr et de Radarr, hormis les packs d'une saison (règle 4). En moins d'un mois, deux prises automatiques ont mal tourné. Le 23 novembre 2026, la recherche de nuit de Sonarr a pris pour le seul épisode S01E18 de Pokémon une intégrale de 1 149 fichiers (584 Go) : les saisons 1 à 18 et 22 films. Le 10 décembre, celle de Radarr a pris « Ray.2004… » pour Ray Gunn (voir [le détrompeur](#le-détrompeur--une-release-dune-autre-œuvre)).

Le contrôle des prises, une partie de la règle 7, juge chaque prise à son webhook « Grab », en arrière-plan, avant qu'elle ait eu le temps de télécharger. Le passage horaire contrôle aussi celles qu'il n'a pas vues : prises pendant un arrêt du service, par un *arr sans « On Grab », ou magnet resté sans liste de fichiers. Il en contrôle au plus 10 par passage, les plus anciennes d'abord, et seulement celles de plus de 15 min, que leur webhook juge encore.

Chaque prise passe trois contrôles :
1. **le détrompeur** : désigne-t-elle ce média ? Un pack de saison que la règle 4 vient de juger n'y repasse pas ;
2. **la langue réelle** : apporte-t-elle une langue meilleure que le fichier en place ? Sonarr et Radarr jugent ce fichier sur son nom, jamais sur ses pistes. Une VO dont le nom ne dit pas VOSTFR peut porter des sous-titres français, et la première VOSTFR venue la remplace alors sans gain de langue. Début décembre 2026, Cure et The General ont ainsi perdu leur Remux, Batman Knightfall 2 a été repris trois fois de suite, et le 21 décembre les 25 épisodes d'Orb l'ont été.
   - Le fichier en place est rejugé comme l'*arr le jugerait s'il voyait ses pistes (mediaInfo) : l'audio français ajoute la langue French, des sous-titres français sans audio français la marque VOSTFR (une VF sous-titrée n'est pas une VOSTFR). Seuls les formats de langue du profil sont rejugés, ceux dont chaque condition porte sur la langue ou sur la marque VOSTFR du titre.
   - Une prise qui n'est un upgrade, pour chacun des fichiers qu'elle remplacerait, que faute de voir ces pistes n'apporte rien. Le profil décide : dans le profil 4K, la résolution passe avant la langue, et une 2160p reste un upgrade d'une VOSTFR 1080p.
   - Dans le doute, la prise reste : un épisode sans fichier, des pistes non lues, un jugement de l'*arr inconnu, une prise que l'*arr ne tiendrait pas lui-même pour un upgrade, une prise choisie à la main (recherche interactive, release envoyée), un historique introuvable ;
3. **la portée** : ses vidéos apportent-elles ce qu'elle doit apporter, lues comme l'*arr les lira à l'import ? Seules comptent les vidéos à télécharger, échantillons exclus.
   - **Sonarr** lit chaque vidéo par son nom, et n'importe que les épisodes attachés à la prise. Un torrent qui compte jusqu'à 2 vidéos par épisode de la prise, plus 4, est dans sa portée : un pack de saison avec ses bonus passe. Au-delà, chaque vidéo est lue par Sonarr, et par la lecture propre quand elle agit. Restent celles d'un épisode de la prise, ou d'un épisode attendu de la série (surveillé, diffusé, sans fichier), que les saisons trouées prendront sur le disque pour une série demandée dans Seerr.
   - **Radarr** range chaque vidéo sous la prise, quel que soit son nom, puis n'en importe qu'une : la meilleure, puis la plus grande. À qualité égale, comme d'ordinaire dans un même torrent, c'est donc la plus grande. Dès deux vidéos, chacune est lue par Radarr (`/parse`). La prise sert si la plus grande est ce film, ou, quand aucune ne l'est, si Radarr ne la range sous aucun autre : un remux aux vidéos « title_t00.mkv ». Une vidéo de ce film n'est jamais écartée, car Radarr peut préférer la plus petite pour sa qualité. Au-delà de 6 vidéos, les autres ne sont pas téléchargées.

Ce qu'il en fait :
- **la prise sert** : rien ne change (`grab-ok`). Si le détrompeur la juge ambiguë, elle reste, à voir à la main (`grab-doubt`) ;
- **le torrent est trop large** : ses vidéos inutiles passent en « ne pas télécharger » dans qBittorrent, sauf celles déjà téléchargées (`grab-trimmed`). L'*arr importe ce qu'il trouve ;
- **la prise ne sert pas ce média** : elle est d'une autre œuvre, ou c'est une autre vidéo que ce film que Radarr importerait (`grab-wrong`). Ou aucune de ses vidéos n'apporte ce qu'elle doit apporter, ou elle en compte plus de 300 (`grab-oversize`). Ou elle n'apporte aucune langue meilleure que le fichier en place (`grab-lateral`). Elle sort de la file en liste noire, pour ce média seulement, sans nouvelle recherche : l'*arr cherchera comme d'habitude. Son torrent part en corbeille, arrêté, sauf un torrent privé déjà entamé ou un torrent fini, qui continuent de seeder.

Ne sont pas contrôlés (`grab-skip`) : un torrent ajouté par l'outil lui-même (étiquette `cleanup-linker`), qui a déjà choisi ses fichiers ; une image ou un dossier de disque ; un torrent sans vidéo, laissé aux autres règles. Une prise absente de qBittorrent, un magnet sans liste de fichiers, un média introuvable, ou Seerr qui ne répond pas, attendent le passage suivant (`grab-wait`, journalisé une fois par jour). Une erreur est journalisée (`grab-error`), et la prise est reprise un jour plus tard.

Une vidéo écartée qui partage un morceau avec une vidéo gardée est écrite en partie par qBittorrent. Les saisons trouées ne prennent sur le disque que des vidéos entières. Sonarr rejette celles qui ne sont pas des épisodes de la prise. Pour Radarr, une vidéo partielle n'est jamais plus grande que celle qu'il importera.

Il a son propre interrupteur, `IMPORT_ASSIST_PRISES_DRY_RUN`, en simulation par défaut, et suit aussi la simulation de la règle 7. En simulation, il journalise ce qu'il ferait, sans rien changer. Le jugement « sans titre » du détrompeur suit le même interrupteur. La langue réelle a le sien, `IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN`, en simulation par défaut. Elle note alors à part ce qu'elle aurait retiré (`lateral`), et la portée décide comme avant. Elle suit aussi la simulation du contrôle des prises. Ses lignes portent le nom `règle 7 · contrôle des prises` :

```
INFO     [SIMULATION] ⚠ [règle 7 · contrôle des prises] [radarr] Parking.mkv : 1 vidéo pour un film, dans sa portée ; détrompeur : « Parking.mkv » peut aussi désigner Parking (1985, film), Parking (2025, film), Parking (2019, film) : rien ne les distingue, à voir à la main
INFO     [SIMULATION] ⚠ [règle 2 · torrent mal nommé] [radarr] Ray.2004.German.DL.1080p.BDRip.AV1 : détrompeur : « Ray.2004.German.DL.1080p.BDRip.AV1 » ne porte aucun titre de Ray Gunn (2026), mais l'année 2004, qui n'est pas la sienne : Radarr ne la lit pas comme ce film → serait retirée de la file en liste noire, et mise en corbeille (contrôle des prises, en simulation)
INFO     [SIMULATION] ⚠ [règle 7 · contrôle des prises] [sonarr] Orb.S01.VOSTFR.1080p.WEB.AV1-Tsundere-Raws : langue réelle : sans gain de langue : les 25 fichiers en place ont déjà des sous-titres français, que Sonarr ne voit pas à leur nom ; le premier noterait 680 au lieu de 80, la prise (VOSTFR) 680 : elle n'a pas mieux → serait retirée de la file en liste noire, et mise en corbeille
```

La langue réelle juge la prise sur le jugement que l'*arr envoie avec son webhook (qualité, formats, score, langues), ou sur sa ligne de file au passage horaire. Elle ne relit l'historique de l'*arr que pour savoir si la prise a été choisie à la main : jusqu'à trois fois, car l'*arr peut envoyer son webhook avant d'écrire sa prise. Ses limites :
- une VF cachée n'est créditée que de ses formats de langue. VF · 2160p, VFF ou Hors VF · 1080p gardent leur sort : ils mêlent la langue à autre chose ;
- des sous-titres français forcés, seuls, comptent comme une VOSTFR ;
- une condition de titre écrite pour le moteur d'expressions de .NET, que Python ne lit pas, n'est pas une marque VOSTFR.

---

## État du flux

La page `/etat` montre, en lecture seule, ce que devient le flux de bout en bout. On l'ouvre dans un navigateur : `http://192.168.1.111:5001/etat?token=VOTRE_TOKEN`. Rien n'y agit.

Un instantané est calculé deux minutes après le démarrage, puis toutes les 30 minutes, dans le maître gunicorn comme la sync. Il est écrit dans `db.sqlite.etat.json`. Le lien « recalculer » (`?refresh=1`) en lance un tout de suite, et `?format=json` rend l'instantané brut. Un seul calcul tourne à la fois (`db.sqlite.etat.lock`). Un service injoignable n'efface que sa partie, signalée en haut de la page.

**Les demandes Seerr des 60 derniers jours.** Chaque demande reçoit un état. Pour une série, on regarde les épisodes déjà diffusés des saisons demandées.

| Groupe | État | Ce que cela veut dire |
|---|---|---|
| À regarder | bloquée à l'import | un téléchargement fini que l'*arr n'importe pas (même définition que la règle 1) |
| | téléchargement mort | plus rien ne vient (même définition que la règle 6, mort-nés compris) |
| | introuvable | sortie, surveillée, mais rien en file depuis plus de 24 h : aucune release acceptée |
| En attente normale | à approuver | pas encore approuvée dans Seerr |
| | pas encore sortie | pas encore sortie en vidéo, avec les dates connues de Radarr, ou aucun épisode diffusé |
| | en cours | un téléchargement avance, ou la demande a moins de 24 h |
| Sans suite attendue | non suivie | film ou épisodes non surveillés : souvent après une suppression, qui dé-surveille les épisodes |
| | fiche retirée | plus de fiche dans l'*arr, avec une mention si le média avait été disponible |
| Aboutie | disponible | le film, ou tous les épisodes diffusés, ont un fichier |

**Les demandes plus anciennes restent visibles.** Une demande de plus de 60 jours que Seerr tient encore pour ouverte (approuvée sans être terminée, en attente d'approbation, ou en échec) reçoit aussi un état, et paraît dans les tableaux avec son âge. Elle n'entre pas dans les chiffres de la fenêtre : nombre de demandes, disponibles, délais. Les cartes « à regarder », « en attente normale » et « sans suite attendue », comme le résumé suivi jour par jour, la comptent. Ainsi Ranma ½, bloquée depuis 311 jours, ne sort plus de la page parce qu'elle a vieilli.

Les spéciaux (saison 0) ne comptent pas quand une vraie saison est demandée avec eux, car ils ne paraissent souvent jamais en épisode : l'état ne porte que sur les vraies saisons. Une demande de la seule saison 0 est jugée sur celle-ci.

La page donne aussi le délai entre la demande et le premier import qui la suit (médiane, part en moins d'une heure et de 24 h, neuf sur dix). Elle donne enfin le nombre de demandes abouties grâce à une règle de l'assistant : renommage, accord de saison, pack, course gagnée, import par titre. Les demandes refusées ne comptent pas.

**Les files.** Pour Sonarr et Radarr : les téléchargements par état, les médias qui en ont le plus, et ce que sert chaque téléchargement mort. « Attendu » désigne un film ou un épisode surveillé et sans fichier. « Upgrade » veut dire que tout a déjà un fichier. « Non surveillé » veut dire qu'aucune demande ne l'attend. Un média qui reçoit au moins 10 téléchargements en 24 heures est signalé « emballement ? ».

**La fin de vie.** On y trouve :
- ce que rendrait le vidage de la corbeille, lu sur le disque, avec ce qui seede et ce qui est arrêté. Un fichier que plusieurs torrents se partagent n'y compte qu'une fois, et celui qui a un autre nom ailleurs est compté à part. Le 26 décembre 2026, ses 428 torrents annonçaient 2,96 To ; les supprimer en aurait rendu 1,95 ;
- les torrents en erreur ou sans fichiers, hors corbeille ;
- les éléments Jellyfin dont le fichier n'existe plus, par dossier ;
- les gestes de la corbeille globale des 7 derniers jours.

**L'activité.** Elle reprend les modes des règles et les verdicts des 7 derniers jours. Elle donne aussi le nombre de courses de la règle 6 ouvertes, et la dernière sync réussie.

**L'évolution.** Chaque instantané ajoute son résumé à la table `etat_log`. La page montre le dernier résumé de chaque jour, sur 14 jours.

Limites :
- les saisons d'une demande Seerr sont numérotées comme sur TMDB, et celles de Sonarr comme sur TVDB. Pour un anime où les deux diffèrent, l'état peut porter sur la mauvaise saison ;
- une demande « non suivie » ou « fiche retirée » est presque toujours une suppression voulue, mais la page ne le prouve pas.

## Exploitation

```bash
# Forcer une resync
curl -XPOST 'http://192.168.1.111:5001/sync?token=VOTRE_TOKEN'

# Resync qui passe outre le garde-fou, une fois : seulement si la chute est voulue
curl -XPOST 'http://192.168.1.111:5001/sync?token=VOTRE_TOKEN&force=true'

# État du flux, dans un navigateur
#   http://192.168.1.111:5001/etat?token=VOTRE_TOKEN

# État de la base
curl -s 'http://192.168.1.111:5001/stats?token=VOTRE_TOKEN' | python3 -m json.tool

# Aperçu de l'assistant : toutes les règles simulent, rien ne change
curl -XPOST 'http://192.168.1.111:5001/assist?token=VOTRE_TOKEN&dry_run=true'

# Derniers verdicts de l'assistant, d'une seule règle
curl -s 'http://192.168.1.111:5001/assist/history?token=VOTRE_TOKEN&rule=6&limit=20' | python3 -m json.tool

# Suivre les logs
docker logs cleanup-linker -f
```

`/stats` renvoie `total_rows`, `total_paths`, `linked_to_torrent`, `unique_inodes`, `arr_managed_torrents`, `cleanup_log_entries`, `jellyfin_enabled`, `jellyfin_indexed_paths` et `last_sync`.

**Un passage long.** gunicorn interrompt toute requête au bout de 120 s. Or un passage qui cherche une autre version (règle 6) ou un pack complet (règle 4) peut durer plusieurs minutes : une recherche Sonarr d'anime interroge chaque indexeur épisode par épisode. Pour un passage réel unique, on passe alors par le conteneur, en surchargeant au besoin l'interrupteur d'une règle :

```bash
docker exec -e IMPORT_ASSIST_NOM_DRY_RUN=false cleanup-linker \
  python -c "import app; app.run_import_assist(source='passage manuel')"
```

**Les tests.** Le dossier `tests/` vérifie l'identité confirmée (règle 2), la release piégée (règle 7) et les mort-nés (règle 6), avec des noms de releases réels. Il vérifie aussi la porte Jellyfin, avec de vrais fichiers et de vrais hardlinks dans un dossier jetable : doublon retiré (le cas Westworld), copie gérée des deux côtés, film de la bibliothèque « Films », déplacement connu ou non de l'index. Et la sync, de la même façon : montage `/data/Media` perdu, qBittorrent vide, doublons sans torrent, reprise après un échec, garde-fou de `/cleanup`. Et la corbeille, avec un faux qBittorrent qui répond comme la version 5.2 : dossiers jumeaux, torrent de corbeille déjà présent, repris même quand il ne liste qu'un fichier, refus de qBittorrent, place prise dans la corbeille, erreur au milieu du geste. Et `/restore` : torrent de corbeille, vrai torrent sans catégorie d'origine, vrai torrent avec catégorie. Et les saisons trouées, sur le cas StuGo : trous comptés, délais, simulation, garde-fou des anthologies, client de la série. Et le cas Pokémon : version Netflix importée par titre d'épisode, fichier 480p remplacé, rien remplacé à qualité égale, règle 7 quand rien n'est apporté, sortie de file, titres admis par la règle 4 (Monster et Pokémon Horizons toujours écartés), requêtes de pack, saison tenue par un magnet mort, demandes par saison. Et la règle 6 : une course seulement pour un film ou un épisode surveillé et sans fichier, une course close quand plus rien ne l'attend, et la version en plus d'une course morte qui ne tient pas ses épisodes (Mushi-Shi). Et la preuve qu'un téléchargement est inutile : les retraits de novembre et décembre 2026 rejoués (L'autre monde gardé et renommé, une fausse VF écartée), les jugements d'une release qui divergent, le français que l'*arr n'a pas pu lire, une VF remplacée par une VO. Et le contrôle des prises : l'intégrale de Pokémon prise pour un épisode, une saison réduite aux épisodes utiles, une collection où Radarr importerait un autre film, Ray.2004 pris pour Ray Gunn, magnet sans métadonnées, passage horaire. Et sa langue réelle : les épisodes d'Orb et le Remux de Cure, déjà sous-titrés en français, une VF cachée dans les pistes, le profil 4K, une prise choisie à la main, un historique introuvable, la simulation. Et l'état du flux : états des demandes et des téléchargements, instantané complet contre de faux services, service en panne, journal jour par jour, page et route. Et la lecture propre, sur les demandes du 2 décembre 2026 : Sword for Truth renommé, numéros lus dans les noms de vidéos, les deux Rurouni Kenshin départagés par le titre de l'épisode, Ninja Resurrection pris sous un nom refait, Blood Reign comblé depuis le disque, pack de deux saisons, import d'après la lecture gardée, simulation de chacun. Les tests de bout en bout passent par le vrai code, avec de faux Sonarr, Radarr et qBittorrent : aucun appel réseau, une base SQLite jetable. GitHub les lance avant de construire chaque image. Ils se lancent sous Linux, comme sur GitHub : sous Windows, passer par WSL.

```bash
pip install -r requirements.txt pytest
python -m pytest -q tests
```

---

## Référence

### Événements gérés

Chaque event Sonarr/Radarr qui porte un `downloadId` marque d'abord le torrent dans `arr_managed`.

**Sonarr**

| Event | Déclencheur | Action |
|---|---|---|
| `EpisodeFileDelete` | Suppression d'un épisode | Corbeille. Ignoré si le fichier est toujours sur le disque : il a été réaffecté (`manualOverride`, règle 5) |
| `EpisodeFileDelete` deleteReason=upgrade | On Episode File Delete For Upgrade, s'il est coché | Corbeille, avant l'import du nouveau fichier |
| `SeriesDelete` | Suppression d'une série entière | Corbeille de tous les torrents du dossier. Avec `CORBEILLE_GLOBALE=active`, corbeille globale, et rien si `deletedFiles` vaut `false` |
| `Download` isUpgrade=false | Import (On File Import) | Fichier importé indexé tout de suite |
| `Download` isUpgrade=true | Upgrade (On File Upgrade) | Nouveau fichier indexé, puis chaque `deletedFiles` traité comme une suppression |
| `Download` avec `episodeFiles` | On Import Complete, s'il est coché | Fichiers importés indexés |
| `Grab` | Release prise (On Grab) | En arrière-plan : la règle 4 pour un pack de saison, puis le contrôle des prises (règle 7) |
| `ManualInteractionRequired` | Import bloqué (On Manual Interaction Required) | Passage de l'assistant d'import sous deux minutes |
| `Test` | Test du webhook | Répond OK |

**Radarr**

| Event | Déclencheur | Action |
|---|---|---|
| `MovieFileDelete` | Suppression d'un film | Corbeille. Ignoré si le fichier est toujours sur le disque |
| `MovieFileDelete` deleteReason=upgrade | On Movie File Delete For Upgrade, s'il est coché | Corbeille, avant l'import du nouveau fichier |
| `MovieDelete` | Suppression d'un film entier | Corbeille de tous les torrents du dossier. Avec `CORBEILLE_GLOBALE=active`, corbeille globale, et rien si `deletedFiles` vaut `false` |
| `Download` isUpgrade=false | Import (On File Import) | Fichier importé indexé tout de suite |
| `Download` isUpgrade=true | Upgrade (On File Upgrade) | Nouveau fichier indexé, puis chaque `deletedFiles` traité comme une suppression |
| `Grab` | Release prise (On Grab) | Contrôle des prises (règle 7), en arrière-plan |
| `ManualInteractionRequired` | Import bloqué (On Manual Interaction Required) | Passage de l'assistant d'import sous deux minutes |
| `Test` | Test du webhook | Répond OK |

**Jellyfin** (route `/jellyfin`, car son payload n'a pas le format de celui des *arr)

| Event | ItemType | Action |
|---|---|---|
| `ItemDeleted` | `Movie`, `Episode`, `Video` | Résout `ItemId` → chemin → inode, puis corbeille ou délégation à l'*arr |
| `ItemDeleted` | `Series`, `Season` | Résout via `jellyfin_series_id` / `jellyfin_season_id` → dossier commun → une seule passe |
| `ItemAdded` | `Movie`, `Episode`, `Video` | Programme une sync, sans copie de la base, une minute plus tard ; les ajouts suivants s'y regroupent |
| Autre | — | Ignoré |

### API

Toutes les routes, sauf `/health`, demandent le token, en paramètre `token` ou dans l'en-tête `X-Token`. Les routes longues (`/sync`, `/cleanup`, `/restore`, `/bootstrap`, `/jellyfin/index`) répondent tout de suite et travaillent en arrière-plan : le résultat est dans les logs.

| Endpoint | Méthode | Paramètres | Description |
|---|---|---|---|
| `/webhook` | POST | — | Reçoit les events Sonarr/Radarr |
| `/jellyfin` | POST | `dry_run` | Reçoit les events Jellyfin |
| `/sync` | POST | `force` | Force une resync immédiate. `force=true` passe outre son garde-fou, une fois |
| `/jellyfin/index` | POST | — | Force la réindexation Jellyfin |
| `/cleanup` | POST | `dry_run` | Met en corbeille les torrents *arr orphelins ; avec la corbeille globale, ce qui ne sert plus au repos |
| `/restore` | POST | `since` (timestamp Unix) | Restaure les torrents du dernier `/cleanup`, ou tout ce qui a été tracé depuis `since` |
| `/bootstrap` | POST | `dry_run` | Peuple `arr_managed` depuis l'historique des *arr |
| `/assist` | POST | `dry_run` | Lance un passage de l'assistant d'import et renvoie ses verdicts. `409` pendant un autre passage |
| `/assist/history` | GET | `limit` (50, 500 au plus), `rule` | Derniers verdicts de l'assistant, avec la règle qui les a rendus |
| `/history` | GET | `limit` (50, 500 au plus) | Derniers moves vers la corbeille |
| `/corbeille/history` | GET | `limit` (50, 500 au plus) | Dernières décisions de la corbeille globale, simulées ou réelles |
| `/etat` | GET | `refresh`, `format=json` | État du flux, en lecture seule. `refresh=1` relance un calcul, `format=json` rend l'instantané brut |
| `/stats` | GET | — | Statistiques de la base |
| `/health` | GET | — | Healthcheck, sans token |

### Base de données

| Table | Contenu |
|---|---|
| `files` | Chaque chemin vidéo indexé : inode, hash et nom du torrent, catégorie, identifiants Jellyfin |
| `arr_managed` | Les hashes des torrents pris par un *arr |
| `cleanup_log` | Les moves vers la corbeille : hash, nom, catégorie d'origine, source, date |
| `sync_log` | Les syncs : début, fin, statut (`success`, `failed`, `refused`), lignes avant et après, torrents, durée |
| `assist_log` | Les verdicts de l'assistant : téléchargement, *arr, titre, décision, détails, simulation ou non, règle, date |
| `pack_replace` | Les remplacements de packs de la règle 4, avec la lecture de chaque vidéo du pack ajouté (`files` : chemin dans le `.torrent` → épisodes) |
| `dead_race` | Les courses de versions de la règle 6 : original, versions essayées, torrents de la course, dernière tentative |
| `etat_log` | Le résumé de chaque instantané de l'état du flux : demandes à regarder, files, corbeille, fantômes, date |
| `corbeille_log` | Les décisions de la corbeille globale : source, geste, chemins, simulation ou non, résumé, détail, torrents déplacés par l'ancien geste, date |

---

## Limites connues

**Chemin non trouvé en base.** La sync ne passe que toutes les 12 h. Pour qu'un fichier supprimé peu après son import soit retrouvé, l'event `Download` de Sonarr/Radarr l'indexe tout de suite. Le message reste possible dans trois cas :
- **import non signalé :** le webhook ne coche pas « On File Import » ;
- **fichier hors import :** copie manuelle, ou copie au lieu d'un hardlink ;
- **qBittorrent injoignable** au moment de l'import.

La suppression ne déplace alors rien, et le torrent devenu orphelin attend le prochain `/cleanup`. Côté Jellyfin, un média ajouté depuis la dernière sync reste `unresolved` : son `ItemId` n'est connu qu'à l'indexation suivante, que `/jellyfin/index` force.

**Torrents multi-saisons.** Certains torrents regroupent plusieurs saisons sous un même nom de dossier. L'association par inode peut être incomplète dans ces cas.

**Upgrade vers la même release.** Pendant un upgrade, Sonarr et Radarr suppriment l'ancien fichier, puis créent le hardlink du nouveau. « Delete For Upgrade » part entre les deux.
- Une même release prise sur un autre tracker partage les fichiers de l'ancien torrent. Si cross-seed l'a déjà enregistrée, elle porte le même nom : elle entre dans le lot, les deux torrents partent en corbeille avec les fichiers, et l'import échoue.
- « On File Upgrade » part, lui, après le hardlink. Le nouveau fichier est alors indexé d'abord, puis la vérification des hardlinks garde les deux torrents.
- C'est pourquoi la configuration ci-dessus laisse « Delete For Upgrade » décoché. Dans Sonarr, cela suppose « On File Import » coché : sans lui, plus rien ne signalerait les fichiers remplacés, et l'ancien torrent resterait hors de la corbeille.

**Lien apparu depuis la sync.** Un hardlink créé depuis la dernière sync, comme un cross-seed injecté entre-temps, fait passer une vraie suppression Jellyfin pour un déplacement. Elle est ignorée et journalisée comme telle (`⏭ Ignoré : … déplacés`). Il faut alors finir la suppression côté Sonarr/Radarr. C'est le sens prudent : rien n'est supprimé à tort.

**Emplacement d'un torrent.** Le champ `name` de l'API qBittorrent est un nom d'affichage. Il diffère du dossier réel dès que le `.torrent` porte un titre différent de son contenu, ou qu'un torrent a été renommé (règle 2). C'est `content_path` qui fait foi. Sur l'installation de référence, 308 torrents sur 3269 sont dans ce cas : reconstruire le chemin avec `save_path` et `name` les rendait introuvables, donc non indexés.

**L'ancien `/cleanup` ne juge pas l'utilité d'un téléchargement.** Tout torrent pris par un *arr, sans lien vers la bibliothèque depuis 24 h et absent des files des *arr, part en corbeille, même si Jellyfin le lit. La corbeille globale au repos juge, elle, chaque vidéo. Aucune tâche ne lance `/cleanup`.

**Personne d'autre que vous ne vide la corbeille**, sauf un outil comme cleanuparr. Sans vidage, elle grossit indéfiniment.

**Corbeille globale : ce qu'elle ne couvre pas.**
- Un nom caché dans `/data/Media`, sans fiche, comme celui d'un film rangé dans `Media/Films` mais lu par Jellyfin dans `Multimedia/Films` : qBittorrent ne voit que `/data/Multimedia`, et un torrent de corbeille ne peut pas le lister. Le fichier est gardé, et seul un import dans Radarr règle le cas.
- Un fichier qui n'a que son nom dans `/data/Media` n'a rien à mettre en corbeille : l'*arr ou Jellyfin le suppriment directement.
- Un upgrade d'épisode ne libère rien tant que son pack sert encore aux autres épisodes : un torrent ne se vide pas à moitié.
- Si Jellyfin ne répond pas, chaque vidéo d'un dossier de téléchargement compte comme visible. Seul un petit bonus ne retient alors pas son torrent, et un torrent de corbeille n'est pas déplacé.
- Un lien créé depuis la dernière sync, un cross-seed injecté entre-temps par exemple, est inconnu de l'index : son fichier est gardé.

**Passage d'assistant perdu.** Le passage programmé par un event vit dans le worker gunicorn qui a reçu l'event. Si ce worker redémarre dans les deux minutes, le passage est perdu, et le téléchargement attend le passage de renfort suivant.

**`/assist` limité à 120 s.** gunicorn interrompt la requête au-delà, avec le passage qu'elle portait. Pour un passage long, voir [Exploitation](#exploitation).

**Téléchargement détaché de son média.** Quand l'*arr a perdu le média d'un téléchargement bloqué « matched by ID », et que celui-ci serait encore utile, l'assistant le signale (`rename-orphan`). L'import manuel reste à faire.

**Détrompeur : ce qu'il ne voit pas.**
- Il ne lit que la première page de chaque recherche TMDB : un homonyme plus loin n'est trouvé que si le nom de la release allonge le titre du média.
- Une release dans la mauvaise saison du bon média, comme Pokémon Horizons prise pour la saison 1 de Pokémon, n'est pas de son ressort.
- Un épisode ou un film pris par l'*arr n'est jugé qu'une fois bloqué (règle 2) ; seuls les packs le sont à la prise (règle 4).
- Une partie de série que Sonarr ne nomme par aucun titre alternatif reste, pour lui, une autre œuvre : les saisons Menendez et Ed Gein de l'anthologie Monster, que Sonarr ne nomme qu'en allemand. Sonarr ne les rangerait pas mieux : sans titre lié à une saison, leur « S01 » y est la saison 1, celle de Dahmer.
- Sans année ni date, un remake et l'original ne se distinguent que par leurs épisodes : la release reste ambiguë.
- Un homonyme récent à la date de publication compte, même resté presque inconnu : ses releases viennent avant ses votes. Deux séries « What If » de 2021, presque sans vote, rendent ambiguës les saisons de What If…? publiées dans les trois années qui ont suivi.
- Les numéros des vidéos nommées « Titre.07 » ne sont pas lus, comme pour la lecture propre : un nombre après un point ressemble à « DDP5.1 ». L'intégrale de Hikaru no Go (1 à 75) reste ainsi ambiguë face à la série chinoise de 2020 (36 épisodes).

**Lecture propre : ce qu'elle ne lit pas.**
- Un magnet : sa liste de fichiers n'est connue qu'une fois ajouté. RuTracker n'a que des magnets, comme pour Hakkenden.
- Les DVD (`VIDEO_TS`) et les images de disque (`.iso`) : ni Sonarr ni Jellyfin ne les lisent comme des épisodes. Le coffret de Hakkenden sur OldToonsWorld est en DVD9.
- Un pack de plusieurs séries dont aucune vidéo ne porte le titre de la série : rien n'y distingue les vidéos des autres séries.
- Des films numérotés à partir de 1 (« Titre 1 », « Titre 2 ») : rien ne les distingue des épisodes d'un OAV.
- Un nom à deux numéros, comme « Saison 2 - Episode 05 » : la règle ne le lit pas, seul Sonarr peut le faire.
- Une vidéo mal nommée : un torrent de Nana a un « Ep21 » qui est le récapitulatif 21.5, le même fichier sur le disque. Aucune lecture du nom ne peut le voir.
- Une release que Sonarr ne range nulle part n'est reconnue qu'à son titre, et à son année si elle en porte une. Sans année, rien ne la distingue d'un remake du même nom.
- Une vidéo prise sous une qualité inconnue de Sonarr ne fait que combler : les upgrades la remplaceront.
