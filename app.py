#!/usr/bin/env python3
"""
cleanup-linker v4
- DB SQLite persistée : inode ↔ paths ↔ torrent_hash (multi-hash par fichier)
- Sync automatique depuis les catégories qBit toutes les 12h
- Webhook Sonarr/Radarr : déplace les torrents liés vers cleanuparr-unlinked

Améliorations v4 :
- Fix faux positifs : UNIQUE(path, torrent_hash) permet plusieurs hash par fichier
- Protection DB : backup rotatif avant chaque sync, table sync_log
- Soft delete : flag stale au lieu de DELETE brutal (rollback possible)
- Garde-fous : refuse le cleanup si sync trop ancienne ou rows en chute
- Fix double-sync : un seul sync_loop même avec plusieurs workers gunicorn
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, jsonify, request

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Config ───────────────────────────────────────────────────────────────────


def _require_env(name: str) -> str:
    """Exige qu'une variable d'environnement soit définie (pas de valeur par défaut sensible)."""
    value = os.getenv(name)
    if not value:
        raise EnvironmentError(
            f"Variable d'environnement requise manquante : {name}"
        )
    return value


# Variables obligatoires (sécurité — pas de valeurs par défaut)
QBIT_URL = _require_env("QBIT_URL")
QBIT_USER = _require_env("QBIT_USER")
QBIT_PASS = _require_env("QBIT_PASS")
WEBHOOK_TOKEN = _require_env("WEBHOOK_TOKEN")

# Variables optionnelles avec valeurs par défaut sûres
TARGET_CAT = os.getenv("TARGET_CATEGORY", "cleanuparr-unlinked")
DB_PATH = os.getenv("DB_PATH", "/config/db.sqlite")
SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL_HOURS", "12")) * 3600
# Garde-fou de la sync : une lecture qui ferait perdre à l'index plus de ce pourcentage de
# ses lignes, ou de ses chemins /data/Media, est refusée, et l'index reste tel quel. Sans
# lui, un montage perdu ou un qBittorrent qui répond vide remplaçait l'index par du vide,
# avec le statut « success ». 0 le désactive. POST /sync?force=true passe outre, une fois.
SYNC_MAX_DROP_PERCENT = float(os.getenv("SYNC_MAX_DROP_PERCENT", "50"))
BACKUP_RETENTION = int(os.getenv("BACKUP_RETENTION", "5"))

# Délai de grâce du /cleanup. Un torrent tout juste terminé est déjà marqué
# arr_managed par le webhook de grab (« On Grab » : Sonarr, et Radarr depuis le 21
# décembre 2026), mais n'a pas encore de hardlink tant que l'*arr ne l'a pas importé :
# il ressemble donc à un orphelin sans en être un. Le délai couvre aussi un *arr sans
# « On Grab ».
# Passé ce délai, un torrent toujours sans hardlink l'est réellement.
# 0 désactive la protection.
CLEANUP_GRACE_HOURS = int(os.getenv("CLEANUP_GRACE_HOURS", "24"))
BACKUP_DIR = os.getenv("BACKUP_DIR", "/config/backups")

SONARR_URL = os.getenv("SONARR_URL", "")
SONARR_API_KEY = os.getenv("SONARR_API_KEY", "")
RADARR_URL = os.getenv("RADARR_URL", "")
RADARR_API_KEY = os.getenv("RADARR_API_KEY", "")

# Assistant d'import : traite les téléchargements bloqués des files Sonarr/Radarr,
# dès l'event « Manual Interaction Required ». Chaque règle a sa propre
# simulation, active par défaut : elle journalise ce qu'elle ferait, sans rien
# changer. Celle-ci est la simulation de la règle 1 (débloquer la file). Le
# passage régulier, toutes les heures, est un renfort : l'*arr n'émet l'event
# qu'une fois par téléchargement, et l'oublie à son redémarrage. Un téléchargement
# mort ou une saison trouée n'émettent aucun event : lui seul les voit. Toutes les
# 6 h, un mort-né attendait jusqu'à 18 h sa course. 0 minute le désactive (/assist
# reste utilisable). Seuls 0/false/no font agir : une valeur mal saisie garde la
# simulation.
IMPORT_ASSIST_DRY_RUN = os.getenv("IMPORT_ASSIST_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
IMPORT_ASSIST_INTERVAL = int(os.getenv("IMPORT_ASSIST_INTERVAL_MINUTES", "60")) * 60

# Règle 2 de l'assistant (torrent mal nommé) : un import bloqué « matched by ID »,
# parce que l'*arr ne reconnaît pas le nom du torrent, alors que le titre de la
# release désigne à lui seul le même média. Le torrent est renommé avec ce titre,
# et l'*arr importe lui-même. Simulation propre, dans les mêmes conditions.
IMPORT_ASSIST_NOM_DRY_RUN = os.getenv("IMPORT_ASSIST_NOM_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 2, identité confirmée : quand le titre de la release ne désigne pas le
# média à lui seul (titre français, mots en plus, titre d'épisode collé, année
# absente), l'assistant confirme l'identité sans l'identifiant de l'indexeur, puis
# donne au torrent un nom que l'*arr relit comme ce média. Simulation propre.
IMPORT_ASSIST_IDENTITE_DRY_RUN = os.getenv("IMPORT_ASSIST_IDENTITE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 2, import par titre d'épisode (Sonarr) : une release que l'*arr ne relie que
# par la prise, dont les vidéos portent les titres exacts d'épisodes de la série.
# Ces titres prouvent l'identité, et rangent chaque vidéo à sa place quand la
# release numérote autrement que TVDB. Sa propre simulation.
IMPORT_ASSIST_TITRES_DRY_RUN = os.getenv("IMPORT_ASSIST_TITRES_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 2, téléchargement illisible : l'*arr ne lit ni le nom de la vidéo, ni celui de
# son dossier, ni celui du torrent (« Unable to parse file »), alors que le titre de la
# release désigne le média. Le torrent prend ce titre, comme pour un blocage « matched
# by ID », avec les mêmes contrôles. Pour un film, ou une vidéo seule : Sonarr ne
# numérote pas les vidéos d'un pack d'après le nom du torrent. Sa propre simulation.
IMPORT_ASSIST_ILLISIBLE_DRY_RUN = os.getenv("IMPORT_ASSIST_ILLISIBLE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")

# Règle 4 de l'assistant (pack incomplet) : un pack de saison partiel est
# remplacé par un pack complet, cherché dans Prowlarr. Sa propre simulation,
# dans les mêmes conditions. Le filet après import remplace la recherche
# d'épisodes de la règle 1 : il n'agit que si la règle 1 agit aussi.
# Sans Prowlarr, la règle se contente de signaler les packs partiels.
IMPORT_ASSIST_PACK_DRY_RUN = os.getenv("IMPORT_ASSIST_PACK_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Mieux vaut une saison sans trou, même moins bien notée : un pack complet est
# pris s'il atteint le seuil du français de son profil, sans le bonus que le
# profil donne aux packs. Si le pack partiel est lui-même plus bas, c'est son
# score qui sert de seuil. Sous le seuil, un pack d'une autre langue ne sert qu'à
# combler les trous : le partiel est gardé, et seuls les fichiers des épisodes
# manquants sont téléchargés.
# Chaque profil a son échelle. Celui qui note l'audio français par un format à
# une seule condition, « langue : French » (le profil Opti : +20000), a pour seuil
# les trois quarts de ce score. Les autres prennent cette valeur : avec le profil
# testtesttest, une release qui porte du français fait au moins 55, une release
# sans français au plus 40 environ.
IMPORT_ASSIST_PACK_MIN_SCORE = int(os.getenv("IMPORT_ASSIST_PACK_MIN_SCORE", "50"))
# Règle 4, saisons trouées : une saison demandée dans Seerr garde des épisodes
# diffusés, sans fichier ni téléchargement, faute de release à l'unité. Un pack de
# la saison, même d'une autre langue, comble alors ces seuls trous, comme après un
# pack partiel. Sa propre simulation, qui suit aussi celle de la règle 4.
IMPORT_ASSIST_TROUS_DRY_RUN = os.getenv("IMPORT_ASSIST_TROUS_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Saisons trouées, élargissement : les séries qu'aucune demande Seerr des 30 derniers jours
# ne nomme sont regardées aussi, après celles demandées récemment. Sa propre simulation, qui
# suit aussi celle des saisons trouées.
IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN = os.getenv("IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN", "true").strip().lower() not in (
    "0", "false", "no")
# Saisons trouées, examen à la fin de la recherche de Sonarr : une série tout juste demandée
# est examinée dès que Sonarr a fini de chercher pour elle, et non deux heures après. Toutes
# les 5 minutes, un regard aux dernières demandes de Seerr et aux commandes de Sonarr. Le
# français seulement : la VO de dernier recours attend le passage de renfort. Sa propre
# simulation, qui suit aussi celle des saisons trouées.
IMPORT_ASSIST_VEILLE_DRY_RUN = os.getenv("IMPORT_ASSIST_VEILLE_DRY_RUN", "true").strip().lower() not in (
    "0", "false", "no")
# Saisons trouées, VO de dernier recours : quand le score minimum du profil exige du
# français (Opti à 10 000 points), Sonarr ne prend plus de VO. Un trou qu'aucun pack au
# minimum n'apporte, diffusé depuis plus de 3 jours, est alors comblé par un pack sous ce
# minimum, à défaut par la release à l'unité que Sonarr classe en tête dans sa recherche
# interactive : seul son refus « score sous le minimum » est levé. Une telle release morte
# court contre d'autres VO (règle 6). Sa propre simulation, qui suit aussi celle des
# saisons trouées.
IMPORT_ASSIST_VO_DRY_RUN = os.getenv("IMPORT_ASSIST_VO_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 4, requêtes : un titre à tiret est aussi cherché sans lui (« Mushi-Shi » → « Mushishi
# S02 », le nom des releases). Sa propre simulation : ce que cette requête aurait trouvé de
# plus pour une saison trouée est journalisé à part.
IMPORT_ASSIST_SANS_TIRET_DRY_RUN = os.getenv("IMPORT_ASSIST_SANS_TIRET_DRY_RUN", "true").strip().lower() not in (
    "0", "false", "no")
# Règle 4, lecture propre : les vieux OAV et les rips de DVD numérotent leurs vidéos
# sans « S01E01 » (« Hakkenden 08.avi »), leurs releases n'ont pas de « S01 », et le
# parseur de Sonarr n'en lit rien ; deux séries du même nom (Rurouni Kenshin, 1996 et
# 2023) se confondent. La règle lit alors elle-même : le titre exact de l'épisode, le
# numéro de la vidéo, le titre de la série dans la release. Les saisons trouées
# cherchent d'abord sur le disque, puis dans Prowlarr, au besoin sans « S01 » et sur
# plusieurs saisons. Sa propre simulation, qui suit aussi celle de la règle 4.
IMPORT_ASSIST_LECTURE_DRY_RUN = os.getenv("IMPORT_ASSIST_LECTURE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Détrompeur des règles 2, 4, 6 et 7 : une release au titre d'une autre œuvre (un remake, un
# film du même nom, « Monster: The Jeffrey Dahmer Story » pour l'anime « Monster ») n'est
# ni renommée, ni prise pour une course, ni gardée comme pack ou comme prise. Sa propre simulation : en
# simulation, les règles décident comme avant, et ce qu'il aurait changé est journalisé à part.
IMPORT_ASSIST_DETROMPEUR_DRY_RUN = os.getenv("IMPORT_ASSIST_DETROMPEUR_DRY_RUN", "true").strip().lower() not in (
    "0", "false", "no")
PROWLARR_URL = os.getenv("PROWLARR_URL", "").rstrip("/")
PROWLARR_API_KEY = os.getenv("PROWLARR_API_KEY", "")

# Règle 5 de l'assistant (bonne saison) : accorde chaque saison demandée dans
# Seerr (numérotée comme TMDB) avec la saison TVDB que Sonarr surveille.
# Simulation propre, dans les mêmes conditions. Sans Seerr, la règle ne fait rien.
IMPORT_ASSIST_ACCORD_DRY_RUN = os.getenv("IMPORT_ASSIST_ACCORD_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
SEERR_URL = os.getenv("SEERR_URL", "").rstrip("/")
SEERR_API_KEY = os.getenv("SEERR_API_KEY", "")

# Règle 6 de l'assistant (téléchargement mort) : un téléchargement de la file
# Sonarr/Radarr qui n'a rien reçu depuis ce nombre de jours, sans aucune source
# connectée, reste en place, et la meilleure autre version est prise en plus. Le
# premier fini gagne. Si l'alternative meurt à son tour, la suivante est prise,
# jusqu'à IMPORT_ASSIST_MORT_ESSAIS versions. Simulation propre, dans les mêmes
# conditions.
IMPORT_ASSIST_MORT_DRY_RUN = os.getenv("IMPORT_ASSIST_MORT_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
IMPORT_ASSIST_MORT_JOURS = float(os.getenv("IMPORT_ASSIST_MORT_JOURS", "3"))
IMPORT_ASSIST_MORT_ESSAIS = int(os.getenv("IMPORT_ASSIST_MORT_ESSAIS", "5"))
# Un torrent qui n'a jamais rien reçu ni jamais vu de copie complète depuis son
# ajout est mort-né : la course commence après ce nombre d'heures, sans attendre
# IMPORT_ASSIST_MORT_JOURS. Simulation propre.
IMPORT_ASSIST_MORT_JAMAIS_HEURES = float(os.getenv("IMPORT_ASSIST_MORT_JAMAIS_HEURES", "12"))
IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN = os.getenv("IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")

# Règle 7 de l'assistant (téléchargement inutile) : un téléchargement bloqué qui
# n'apporterait rien, la bibliothèque ayant déjà mieux, sort de la file sans
# blacklist et part en corbeille, où il continue de seeder. Simulation propre.
IMPORT_ASSIST_INUTILE_DRY_RUN = os.getenv("IMPORT_ASSIST_INUTILE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 7, release piégée : un torrent sans aucune vidéo, avec un exécutable ou un
# script. Le grab du même nom est marqué échoué dans l'*arr (liste noire, nouvelle
# recherche), et le torrent part en corbeille, arrêté. Simulation propre.
IMPORT_ASSIST_PIEGE_DRY_RUN = os.getenv("IMPORT_ASSIST_PIEGE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 7, contrôle des prises : chaque prise de Sonarr et de Radarr passe par le
# détrompeur, puis par la portée de son torrent (check_grab). Une prise d'une autre
# œuvre, ou dont aucune vidéo n'apporte ce qu'elle doit apporter, sort de la file en
# liste noire, pour ce média seulement, et son torrent part en corbeille. Les vidéos
# inutiles d'une prise trop large ne sont pas téléchargées. Le détrompeur y gagne un
# jugement : le nom qui ne porte aucun titre du média (_detrompeur). Sa propre
# simulation, qui suit aussi celle de la règle 7.
IMPORT_ASSIST_PRISES_DRY_RUN = os.getenv("IMPORT_ASSIST_PRISES_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")
# Règle 7, contrôle des prises, la langue réelle : Sonarr et Radarr jugent le fichier en
# place sur son nom, jamais sur ses pistes. Une prise qui ne serait pas un upgrade pour
# eux s'ils voyaient le français de ses pistes (audio, sous-titres) sort de la file en
# liste noire, pour ce média seulement, et son torrent part en corbeille (_grab_sans_gain).
# Sa propre simulation : ce qu'elle aurait retiré est noté à part (« lateral »). Elle suit
# aussi celle du contrôle des prises.
IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN = os.getenv("IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN", "true").strip().lower() not in ("0", "false", "no")

CROSSSEED_DB = os.getenv("CROSSSEED_DB", "/config/crossseed/cross-seed.db")

# Corbeille globale : à une vraie suppression ou à un upgrade, tous les noms du
# fichier côté téléchargement passent en corbeille, y compris ceux qu'aucun
# torrent ne tient, qui y entrent par un torrent de corbeille. « off » garde
# l'ancien geste seul. « simulation », par défaut, le garde aussi, et journalise
# ce que ferait le nouveau. « active » remplace l'ancien geste par le nouveau.
# Une valeur inconnue vaut simulation.
CORBEILLE_GLOBALE = os.getenv("CORBEILLE_GLOBALE", "simulation").strip().lower()
if CORBEILLE_GLOBALE not in ("off", "simulation", "active"):
    CORBEILLE_GLOBALE = "simulation"

# ── Jellyfin ─────────────────────────────────────────────────────────────────
# Optionnel : si JELLYFIN_URL/JELLYFIN_API_KEY sont absents, la route /jellyfin
# répond 503 et l'indexation est simplement sautée à chaque sync.
JELLYFIN_URL = os.getenv("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_API_KEY = os.getenv("JELLYFIN_API_KEY", "")

# Jellyfin voit les fichiers via ses propres montages : le container monte
# /data/Multimedia sur /Multimedia, donc il annonce "/Multimedia/Films/x.mkv"
# là où la DB stocke "/data/Multimedia/Films/x.mkv". Format : "préfixe_jf:préfixe_local"
# séparés par des virgules. Les préfixes les plus longs sont appliqués en premier.
JELLYFIN_PATH_MAP = os.getenv("JELLYFIN_PATH_MAP", "/Multimedia:/data/Multimedia")

# Traduit une suppression Jellyfin en action Sonarr/Radarr (dé-monitorer puis
# supprimer l'enregistrement du fichier) au lieu de déplacer les torrents nous-mêmes.
# L'*arr émet alors son propre webhook, qui repasse par le chemin de code existant.
# Sans ça, l'*arr croit toujours détenir le fichier et le retélécharge.
# Opt-in : déclenche des actions destructrices côté *arr.
JELLYFIN_DELEGATE_TO_ARR = os.getenv("JELLYFIN_DELEGATE_TO_ARR", "false").lower() in (
    "1",
    "true",
    "yes",
)

# Supprimer une série entière ou un film depuis Jellyfin retire aussi l'entrée
# de Sonarr/Radarr, au lieu de seulement la dé-monitorer. Sans ça la fiche reste
# indéfiniment dans la liste, à 0 fichier, en affichant ses épisodes manquants.
# Ne concerne QUE les conteneurs Series et Movie : supprimer une saison ou un
# épisode d'une série qu'on garde ne doit évidemment pas retirer la série.
# Désactivé par défaut — c'est plus fort qu'un dé-monitorage, et irréversible :
# on perd l'historique, le profil de qualité, les tags et le monitoring.
JELLYFIN_ARR_DELETE_CONTAINERS = os.getenv(
    "JELLYFIN_ARR_DELETE_CONTAINERS", "false"
).lower() in ("1", "true", "yes")

# Extensions indexées. Un fichier dont l'extension manque ici est invisible pour
# tout le service : ni webhook ni /cleanup ne pourront déplacer son torrent.
# Configurable pour ne plus dépendre d'un rebuild — la casse et le point initial
# sont normalisés, "mkv" et ".MKV" sont acceptés.
_DEFAULT_VIDEO_EXTENSIONS = ".mkv,.mp4,.avi,.ts,.m2ts,.mov,.wmv,.flv,.iso,.m4v"


def _parse_extensions(raw: str) -> set[str]:
    exts: set[str] = set()
    for entry in raw.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        exts.add(entry if entry.startswith(".") else f".{entry}")
    return exts


VIDEO_EXTENSIONS: set[str] = _parse_extensions(
    os.getenv("VIDEO_EXTENSIONS", _DEFAULT_VIDEO_EXTENSIONS)
)

# ── Verrou global SQLite ─────────────────────────────────────────────────────
_db_lock = threading.Lock()
_sync_started = threading.Event()  # Empêche les doubles sync_loop (multi-workers)


# ── Base de données ──────────────────────────────────────────────────────────


@contextmanager
def get_db():
    """Context manager qui ouvre ET ferme proprement la connexion SQLite sous verrou."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _db_lock:
        with get_db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS files (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    inode        INTEGER NOT NULL,
                    path         TEXT    NOT NULL,
                    torrent_hash TEXT,
                    torrent_name TEXT,
                    category     TEXT,
                    stale        INTEGER DEFAULT 0,
                    updated_at   INTEGER DEFAULT (strftime('%s','now')),
                    UNIQUE(path, torrent_hash)
                );
                CREATE INDEX IF NOT EXISTS idx_inode ON files(inode);
                CREATE INDEX IF NOT EXISTS idx_path  ON files(path);
                CREATE INDEX IF NOT EXISTS idx_hash  ON files(torrent_hash);

                CREATE TABLE IF NOT EXISTS arr_managed (
                    torrent_hash TEXT PRIMARY KEY,
                    marked_at    INTEGER DEFAULT (strftime('%s','now'))
                );

                CREATE TABLE IF NOT EXISTS cleanup_log (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    torrent_hash  TEXT    NOT NULL,
                    torrent_name  TEXT,
                    original_cat  TEXT,
                    source        TEXT,
                    moved_at      INTEGER DEFAULT (strftime('%s','now'))
                );
                CREATE INDEX IF NOT EXISTS idx_log_hash ON cleanup_log(torrent_hash);
                CREATE INDEX IF NOT EXISTS idx_log_moved ON cleanup_log(moved_at);

                CREATE TABLE IF NOT EXISTS sync_log (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at     INTEGER NOT NULL,
                    finished_at    INTEGER,
                    status         TEXT DEFAULT 'running',
                    rows_before    INTEGER,
                    rows_after     INTEGER,
                    torrents_count INTEGER,
                    duration_s     REAL
                );

                CREATE TABLE IF NOT EXISTS assist_log (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    download_id TEXT    NOT NULL,
                    arr         TEXT,
                    title       TEXT,
                    decision    TEXT,
                    details     TEXT,
                    dry_run     INTEGER,
                    at          INTEGER DEFAULT (strftime('%s','now')),
                    rule        INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_assist_dl ON assist_log(download_id);

                -- Remplacements réels d'un pack partiel par un pack complet (règle 4).
                CREATE TABLE IF NOT EXISTS pack_replace (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    series_id  INTEGER NOT NULL,
                    season     INTEGER NOT NULL,
                    old_hash   TEXT    NOT NULL,
                    new_hash   TEXT    NOT NULL,
                    new_title  TEXT,
                    stage      TEXT,
                    episodes   TEXT,
                    at         INTEGER DEFAULT (strftime('%s','now')),
                    files      TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_pack_new ON pack_replace(new_hash);
                CREATE INDEX IF NOT EXISTS idx_pack_old ON pack_replace(old_hash);

                -- Décisions de la corbeille globale, simulées ou réelles.
                CREATE TABLE IF NOT EXISTS corbeille_log (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    source    TEXT,
                    motif     TEXT,
                    chemin    TEXT,
                    dry_run   INTEGER,
                    resume    TEXT,
                    decision  TEXT,
                    ancien    INTEGER,
                    at        INTEGER DEFAULT (strftime('%s','now'))
                );

                -- Courses de versions pour un téléchargement mort (règle 6).
                CREATE TABLE IF NOT EXISTS dead_race (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    arr       TEXT    NOT NULL,
                    media_id  INTEGER NOT NULL,
                    episodes  TEXT,
                    original  TEXT    NOT NULL,
                    hashes    TEXT    NOT NULL,
                    tried     TEXT    NOT NULL,
                    last_try  INTEGER,
                    done      INTEGER DEFAULT 0,
                    at        INTEGER DEFAULT (strftime('%s','now'))
                );
            """)
            # Migration : si l'ancienne table files a UNIQUE(path), on la recrée
            # Détecte si la contrainte unique est sur path seul
            table_info = conn.execute("PRAGMA table_info(files)").fetchall()
            index_info = conn.execute("PRAGMA index_list(files)").fetchall()
            needs_migration = False
            for idx in index_info:
                idx_name = idx[1]
                cols = conn.execute(f"PRAGMA index_info({idx_name})").fetchall()
                # Si un index unique ne porte que sur 'path' (colonne 2 = path)
                if idx[2] == 1 and len(cols) == 1:  # unique=1, single column
                    col_name_row = conn.execute(
                        f"PRAGMA index_info({idx_name})"
                    ).fetchone()
                    if col_name_row and col_name_row[2] == "path":
                        needs_migration = True
                        break
            if needs_migration:
                log.info("Migration DB : UNIQUE(path) → UNIQUE(path, torrent_hash)")
                conn.executescript("""
                    ALTER TABLE files RENAME TO files_old;
                    CREATE TABLE files (
                        id           INTEGER PRIMARY KEY AUTOINCREMENT,
                        inode        INTEGER NOT NULL,
                        path         TEXT    NOT NULL,
                        torrent_hash TEXT,
                        torrent_name TEXT,
                        category     TEXT,
                        stale        INTEGER DEFAULT 0,
                        updated_at   INTEGER DEFAULT (strftime('%s','now')),
                        UNIQUE(path, torrent_hash)
                    );
                    INSERT OR IGNORE INTO files (inode, path, torrent_hash, torrent_name, category, updated_at)
                        SELECT inode, path, torrent_hash, torrent_name, category, updated_at FROM files_old;
                    DROP TABLE files_old;
                    CREATE INDEX IF NOT EXISTS idx_inode ON files(inode);
                    CREATE INDEX IF NOT EXISTS idx_path  ON files(path);
                    CREATE INDEX IF NOT EXISTS idx_hash  ON files(torrent_hash);
                    CREATE INDEX IF NOT EXISTS idx_stale ON files(stale);
                """)
                log.info("Migration terminée")
            else:
                # Ajoute la colonne stale si elle n'existe pas encore
                cols = [row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()]
                if "stale" not in cols:
                    conn.execute("ALTER TABLE files ADD COLUMN stale INTEGER DEFAULT 0")
                    log.info("Colonne 'stale' ajoutée à la table files")
            # Crée l'index stale (après migration si nécessaire)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stale ON files(stale)")
            # Correspondance item Jellyfin → ligne fichier. Un même chemin porte
            # plusieurs lignes (une par torrent_hash) : elles sont toutes taguées,
            # la lecture se fait en DISTINCT.
            cols = [row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()]
            for col in ("jellyfin_item_id", "jellyfin_series_id", "jellyfin_season_id"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE files ADD COLUMN {col} TEXT")
                    log.info("Colonne '%s' ajoutée à la table files", col)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jellyfin_item "
                "ON files(jellyfin_item_id) WHERE jellyfin_item_id IS NOT NULL"
            )
            # Une suppression de série/saison dans Jellyfin n'émet qu'un seul event,
            # sur le conteneur — jamais un par épisode. Ces index permettent de
            # remonter du conteneur à ses fichiers.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jellyfin_series "
                "ON files(jellyfin_series_id) WHERE jellyfin_series_id IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jellyfin_season "
                "ON files(jellyfin_season_id) WHERE jellyfin_season_id IS NOT NULL"
            )
            # Index partiel sur les paths Media — accélère le cleanup
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_hash "
                "ON files(torrent_hash) WHERE path LIKE '/data/Media/%'"
            )
            # Règle de l'assistant qui a rendu chaque verdict. Pour les verdicts
            # d'avant, elle se déduit de la décision.
            cols = [row[1] for row in conn.execute("PRAGMA table_info(assist_log)").fetchall()]
            if "rule" not in cols:
                conn.execute("ALTER TABLE assist_log ADD COLUMN rule INTEGER")
                conn.execute(
                    "UPDATE assist_log SET rule = CASE WHEN decision LIKE 'accord-%' THEN 5 "
                    "WHEN decision LIKE 'pack-%' THEN 4 ELSE 1 END"
                )
                log.info("Colonne 'rule' ajoutée à la table assist_log")
            # Lecture de chaque vidéo d'un pack ajouté par la règle 4 (lecture propre).
            cols = [row[1] for row in conn.execute("PRAGMA table_info(pack_replace)").fetchall()]
            if "files" not in cols:
                conn.execute("ALTER TABLE pack_replace ADD COLUMN files TEXT")
                log.info("Colonne 'files' ajoutée à la table pack_replace")
    log.info("DB initialisée")


def log_move(torrent_hash: str, torrent_name: str, original_cat: str, source: str) -> None:
    """Enregistre un move dans le cleanup_log (persisté même après resync)."""
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO cleanup_log (torrent_hash, torrent_name, original_cat, source) "
                "VALUES (?, ?, ?, ?)",
                (torrent_hash, torrent_name, original_cat, source),
            )


def refresh_arr_managed_from_links() -> int:
    """
    Marque arr_managed tout torrent actuellement hardlinké dans /data/Media.

    Filet contre les webhooks ratés — service arrêté pendant un import, type
    d'event non coché dans un *arr, livraison échouée. Un hardlink dans une
    racine *arr est la preuve de l'import, indépendamment de tout event reçu.

    Le critère ne porte que sur /data/Media : un torrent vivant uniquement sous
    /data/Multimedia (ajout manuel) n'est jamais marqué, donc jamais candidat au
    cleanup. C'est ce qui distingue le contenu géré des ajouts manuels.
    """
    with _db_lock:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO arr_managed (torrent_hash) "
                "SELECT DISTINCT torrent_hash FROM files "
                "WHERE torrent_hash IS NOT NULL AND path LIKE '/data/Media/%' AND stale = 0"
            )
            return cur.rowcount


def purge_arr_managed_absents(qbit_hashes: set[str]) -> int:
    """
    Retire d'arr_managed les hashes dont le torrent n'est plus dans qBittorrent.

    Le critère est la liste qBit, pas la table `files` : un torrent bien présent
    dans le client mais dont les fichiers ont disparu du disque n'a aucune ligne
    dans `files` et serait purgé à tort (209 cas sur l'installation de référence).

    Sans ça, une release re-téléchargée plus tard reprend le même hash et serait
    considérée gérée par un *arr d'emblée, même ajoutée à la main.
    """
    if not qbit_hashes:
        log.warning("arr_managed : purge annulée, liste qBit vide")
        return 0

    with _db_lock:
        with get_db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM arr_managed").fetchone()[0]
            if not total:
                return 0
            connus = set(
                r[0] for r in conn.execute("SELECT torrent_hash FROM arr_managed")
            )
            absents = [h for h in connus if h.lower() not in qbit_hashes]

            # Même garde-fou que ses voisins : une liste qBit tronquée ferait
            # disparaître un marquage encore valide.
            if len(absents) > total * 0.3:
                log.warning(
                    "⚠️ arr_managed : purge de %d/%d lignes (%.0f%%) refusée — "
                    "liste qBittorrent suspecte",
                    len(absents), total, 100 * len(absents) / total,
                )
                return 0

            if absents:
                ph = ",".join("?" * len(absents))
                conn.execute(f"DELETE FROM arr_managed WHERE torrent_hash IN ({ph})", absents)
            return len(absents)


def mark_arr_managed(download_id: str) -> None:
    """Enregistre un hash torrent comme géré par *arr (idempotent)."""
    if not download_id:
        return
    h = download_id.lower().strip()
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO arr_managed (torrent_hash) VALUES (?)", (h,)
            )


# ── Authentification timing-safe ─────────────────────────────────────────────


def verify_token(token: str | None) -> bool:
    """Comparaison timing-safe du token pour éviter les timing attacks."""
    if token is None:
        return False
    return hmac.compare_digest(token.encode(), WEBHOOK_TOKEN.encode())


# ── HTTP avec retry ──────────────────────────────────────────────────────────


def _create_retry_session(retries: int = 3, backoff: float = 0.5) -> requests.Session:
    """
    Crée une session requests avec retry automatique sur erreurs transitoires.
    `retries=0` : un seul essai, et un statut d'erreur reste lisible par raise_for_status.
    """
    session = requests.Session()
    retry_strategy = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504] if retries else [],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


# ── qBittorrent ──────────────────────────────────────────────────────────────


@contextmanager
def qbit_session():
    """Context manager qui ouvre et ferme proprement la session qBittorrent."""
    s = _create_retry_session()
    try:
        r = s.post(
            f"{QBIT_URL}/api/v2/auth/login",
            data={"username": QBIT_USER, "password": QBIT_PASS},
            timeout=10,
        )
        # qBittorrent < 5.x répond 200 "Ok." ; 5.x répond 204 sans corps et
        # ne fournit que le cookie SID. On accepte les deux formes.
        body_ok = r.text.strip() == "Ok."
        has_sid = any(c.startswith("QBT_SID") for c in s.cookies.keys())
        if not (body_ok or (r.ok and has_sid)):
            raise RuntimeError(
                f"qBit login failed: HTTP {r.status_code} body={r.text.strip()!r}"
            )
        yield s
    finally:
        s.close()


def qbit_get_categories(s: requests.Session) -> dict[str, str]:
    """Retourne {category_name: save_path} depuis l'API qBit."""
    r = s.get(f"{QBIT_URL}/api/v2/torrents/categories", timeout=10)
    r.raise_for_status()
    cats = r.json()
    result: dict[str, str] = {}
    for name, info in cats.items():
        path = info.get("savePath", "").rstrip("/")
        if path:
            result[name] = path
    log.info("Catégories qBit trouvées : %s", list(result.keys()))
    return result


def torrent_root(t: dict[str, Any]) -> str:
    """
    Emplacement réel des données d'un torrent.

    `content_path` fait foi : le champ `name` est le nom d'affichage du torrent,
    qui diffère du dossier sur le disque dès que le .torrent porte un titre
    différent de son contenu. Sur l'installation de référence, 308 torrents sur
    3269 (9,4 %) sont dans ce cas — reconstruire le chemin avec save_path + name
    les rendait introuvables, donc non indexés et faussement orphelins.
    """
    cp = (t.get("content_path") or "").rstrip("/")
    if cp:
        return cp
    return f"{t.get('save_path', '').rstrip('/')}/{t.get('name', '')}"


def qbit_get_torrents(s: requests.Session) -> list[dict[str, Any]]:
    """Retourne la liste complète des torrents avec hash, save_path, name, category."""
    r = s.get(f"{QBIT_URL}/api/v2/torrents/info", timeout=30)
    r.raise_for_status()
    return r.json()


def _shared_content(
    hashes: set[str], torrents: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """
    Torrents du lot `hashes` dont les données sont aussi celles d'un torrent hors du
    lot, associés à ce torrent.

    Une même release prise sur deux trackers atterrit au même endroit : le second
    torrent réutilise les fichiers du premier. Changer la catégorie de l'un fait
    déplacer ces fichiers par ATM — la corbeille a son propre dossier — et l'autre
    reste en seed sur du vide. C'est arrivé sur un upgrade Radarr vers la même
    release : l'ancien torrent est parti en corbeille avec le fichier du nouveau.
    Le jumeau peut dater d'après la dernière sync, d'où la lecture de qBit plutôt
    que de l'index.
    """
    lot = {h.lower() for h in hashes}
    par_racine: dict[str, list[dict[str, Any]]] = {}
    for t in torrents:
        par_racine.setdefault(torrent_root(t), []).append(t)

    partages: dict[str, dict[str, Any]] = {}
    for t in torrents:
        h = t.get("hash", "").lower()
        if h not in lot:
            continue
        autre = next(
            (o for o in par_racine[torrent_root(t)] if o.get("hash", "").lower() not in lot),
            None,
        )
        if autre is not None:
            partages[h] = autre
    return partages


# ── Backup DB ─────────────────────────────────────────────────────────────────


def backup_db() -> str | None:
    """Crée un backup SQLite avant chaque sync. Retourne le chemin du backup ou None."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
        backup_path = os.path.join(BACKUP_DIR, f"db_{timestamp}.sqlite")

        # Utilise l'API SQLite backup (safe même pendant des écritures)
        source = sqlite3.connect(DB_PATH, timeout=10)
        dest = sqlite3.connect(backup_path)
        source.backup(dest)
        dest.close()
        source.close()

        log.info("Backup DB créé : %s", backup_path)

        # Rotation : supprime les anciens backups au-delà de BACKUP_RETENTION
        backups = sorted(Path(BACKUP_DIR).glob("db_*.sqlite"))
        while len(backups) > BACKUP_RETENTION:
            old = backups.pop(0)
            old.unlink()
            log.info("Backup supprimé (rotation) : %s", old.name)

        return backup_path
    except Exception as e:
        log.error("Erreur backup DB : %s", e)
        return None


# ── Sync log ─────────────────────────────────────────────────────────────────


def _log_sync_start(rows_before: int) -> int:
    """Enregistre le début d'une sync. Retourne l'ID du sync_log."""
    with _db_lock:
        with get_db() as conn:
            cursor = conn.execute(
                "INSERT INTO sync_log (started_at, rows_before) VALUES (?, ?)",
                (int(time.time()), rows_before),
            )
            return cursor.lastrowid


def _log_sync_end(sync_id: int, status: str, rows_after: int,
                  torrents_count: int, duration: float) -> None:
    """Met à jour le sync_log avec les résultats."""
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "UPDATE sync_log SET finished_at=?, status=?, rows_after=?, "
                "torrents_count=?, duration_s=? WHERE id=?",
                (int(time.time()), status, rows_after, torrents_count, duration, sync_id),
            )


# ── Scan filesystem (refactoré — une seule fonction réutilisable) ─────────────


def scan_video_files(directory: str) -> dict[int, list[str]]:
    """
    Scanne récursivement un dossier.
    Retourne {inode: [path1, path2, ...]} pour les fichiers vidéo uniquement.
    """
    inode_map: dict[int, list[str]] = {}
    try:
        for root, _dirs, files in os.walk(directory):
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in VIDEO_EXTENSIONS:
                    continue
                fpath = os.path.join(root, fname)
                try:
                    st = os.stat(fpath)
                    inode_map.setdefault(st.st_ino, []).append(fpath)
                except OSError:
                    pass
    except OSError as e:
        log.warning("Impossible de scanner %s: %s", directory, e)
    return inode_map


def scan_torrent_files(
    root_path: str, hash_: str, name: str, category: str
) -> tuple[dict[int, list[dict[str, str]]], int]:
    """
    Scanne les fichiers vidéo d'un torrent et retourne les mappings inode → torrent info.
    Retourne (inode_to_torrent_updates, files_count).
    """
    updates: dict[int, list[dict[str, str]]] = {}
    count = 0
    torrent_info = {"hash": hash_, "name": name, "category": category}

    try:
        if os.path.isfile(root_path):
            st = os.stat(root_path)
            updates.setdefault(st.st_ino, []).append(torrent_info)
            count = 1
        elif os.path.isdir(root_path):
            for dirpath, _, filenames in os.walk(root_path):
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in VIDEO_EXTENSIONS:
                        continue
                    fpath = os.path.join(dirpath, fname)
                    try:
                        st = os.stat(fpath)
                        updates.setdefault(st.st_ino, []).append(torrent_info)
                        count += 1
                    except OSError:
                        pass
    except OSError:
        pass

    return updates, count



# ── Sync principale ──────────────────────────────────────────────────────────

# Partagée avec index_import : un fichier indexé à l'import doit porter exactement
# la même ligne que celle que la sync suivante écrira.
_UPSERT_FILES = """
    INSERT INTO files (inode, path, torrent_hash, torrent_name, category, stale, updated_at)
    VALUES (?, ?, ?, ?, ?, 0, strftime('%s','now'))
    ON CONFLICT(path, torrent_hash) DO UPDATE SET
        inode = excluded.inode,
        torrent_name = excluded.torrent_name,
        category = excluded.category,
        stale = 0,
        updated_at = strftime('%s','now')
"""


# Racine de la bibliothèque des *arr, lue par la sync et surveillée par son garde-fou.
_SYNC_MEDIA_ROOT = "/data/Media"
# En dessous de ce nombre de lignes, l'index est trop petit pour juger une chute : une
# installation neuve se remplit sans être bloquée.
_SYNC_MIN_ROWS = 500
# Après une sync ratée ou refusée : nouvel essai au bout de 5 min, 15 min, 30 min, puis
# toutes les heures, jamais plus tard que SYNC_INTERVAL.
_SYNC_RETRY_DELAYS = (300, 900, 1800, 3600)


def _sync_drop(avant: int, apres: int, media_avant: int, media_apres: int) -> str:
    """
    La raison de refuser une sync qui ferait trop maigrir l'index, ou "" : l'index
    entier, ou ses seuls chemins de bibliothèque, perdraient plus de
    SYNC_MAX_DROP_PERCENT %. Un montage /data/Media perdu ne fait perdre que la part
    de la bibliothèque : il est vu par le second compte.
    """
    part = SYNC_MAX_DROP_PERCENT / 100
    if part <= 0:
        return ""

    def chute(a: int, b: int) -> bool:
        return a >= _SYNC_MIN_ROWS and b < a * (1 - part)

    if chute(avant, apres):
        return f"l'index passerait de {avant} à {apres} lignes"
    if chute(media_avant, media_apres):
        return (f"les chemins de {_SYNC_MEDIA_ROOT} passeraient de {media_avant} à {media_apres} "
                "(montage perdu ?)")
    return ""


def _sync_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """Lignes vivantes de l'index, et parmi elles celles de _SYNC_MEDIA_ROOT."""
    # Préfixe exact, pas LIKE : « _ » et « % » y seraient des jokers.
    racine = _SYNC_MEDIA_ROOT + "/"
    total, media = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(substr(path, 1, ?) = ?), 0) FROM files WHERE stale = 0",
        (len(racine), racine),
    ).fetchone()
    return total, media


def _sync_delay(statut: str, echecs: int) -> int:
    """
    Attente avant la sync suivante : SYNC_INTERVAL après une réussite. Après un échec
    ou un refus, `echecs` étant le nombre d'échecs qui le précèdent, de plus en plus
    long (_SYNC_RETRY_DELAYS), jamais plus que SYNC_INTERVAL.
    """
    if statut == "success":
        return SYNC_INTERVAL
    return min(SYNC_INTERVAL, _SYNC_RETRY_DELAYS[min(echecs, len(_SYNC_RETRY_DELAYS) - 1)])


@contextmanager
def _sync_exclusive():
    """
    Le verrou de la sync, partagé par tous les process : la boucle tourne dans le
    maître gunicorn, /sync, /cleanup et les ajouts Jellyfin dans les workers. Même
    principe que _assist_exclusive.
    """
    import fcntl  # POSIX seulement : importé ici pour que le module se charge ailleurs

    fd = os.open(DB_PATH + ".sync.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _sync_reussie_depuis(instant: float) -> bool:
    """Une sync réussie a-t-elle commencé après cet instant ? Elle a alors relu tout ce qui existait à ce moment."""
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                "SELECT 1 FROM sync_log WHERE status = 'success' AND started_at > ? LIMIT 1", (int(instant),)
            ).fetchone() is not None


def sync_db(force: bool = False, sauvegarde: bool = True, motif: str = "", apres: float | None = None) -> str:
    """
    Une sync à la fois, entre tous les process : celle qui arrive pendant qu'une
    autre tourne attend la fin de la première, puis relit tout.

    `apres` : la sync est sautée ("skipped") si une autre, réussie, a commencé
    après cet instant, car elle a déjà tout relu. Les ajouts d'un même pack peuvent
    arriver dans deux workers, qui programment chacun leur sync.

    `sauvegarde=False` saute la copie de la base, pour les syncs déclenchées par un
    ajout dans Jellyfin, qui feraient tourner les sauvegardes en quelques heures.
    `motif` s'affiche dans le journal.
    """
    with _sync_exclusive():
        if apres is not None and _sync_reussie_depuis(apres):
            log.info("Sync sautée (%s) : une autre, commencée depuis, a déjà tout relu", motif or "?")
            return "skipped"
        return _sync_db(force, sauvegarde, motif)


def _sync_db(force: bool, sauvegarde: bool, motif: str) -> str:
    """
    Sync complète (atomique avec soft delete) :
    1. Backup la DB (sauf `sauvegarde=False`)
    2. Récupère les catégories qBit → dossiers à scanner
    3. Récupère tous les torrents qBit
    4. Pour chaque torrent → stat() les fichiers → inode
    5. Scanne /data/Media pour trouver les hardlinks côté *arr
    6. Soft delete (stale=1) + insert nouvelles rows + purge stale

    Dans la même transaction que l'étape 6, le garde-fou (_sync_drop) refuse un index
    qui aurait trop maigri : la transaction est annulée et l'index reste tel quel,
    sauf `force`. Retourne "success", "failed" (qBittorrent injoignable) ou "refused".
    """
    log.info("=== Début sync DB%s ===", f" ({motif})" if motif else "")
    start = time.time()

    # Backup avant modification
    if sauvegarde:
        backup_db()

    # Compte les rows avant
    with _db_lock:
        with get_db() as conn:
            rows_before = conn.execute("SELECT COUNT(*) FROM files WHERE stale = 0").fetchone()[0]

    sync_id = _log_sync_start(rows_before)

    try:
        with qbit_session() as s:
            categories = qbit_get_categories(s)
            torrents = qbit_get_torrents(s)
    except Exception as e:
        log.error("Erreur connexion qBit: %s", e)
        _log_sync_end(sync_id, "failed", rows_before, 0, time.time() - start)
        return "failed"

    # ── Étape 1 : construire inode → torrent depuis qBit ─────────────────────
    inode_to_torrent: dict[int, list[dict[str, str]]] = {}
    files_scanned = 0

    for t in torrents:
        name = t.get("name", "")
        hash_ = t.get("hash", "")
        category = t.get("category", "")
        root_path = torrent_root(t)

        updates, count = scan_torrent_files(root_path, hash_, name, category)
        for inode, infos in updates.items():
            inode_to_torrent.setdefault(inode, []).extend(infos)
        files_scanned += count

    log.info("qBit : %d torrents, %d fichiers indexés", len(torrents), files_scanned)

    # ── Étape 2 : scanner /data/Media pour les hardlinks *arr ─────────────────
    media_inode_map = scan_video_files(_SYNC_MEDIA_ROOT)
    log.info("%s : %d inodes trouvés", _SYNC_MEDIA_ROOT, len(media_inode_map))

    # ── Étape 3 : construire les rows ─────────────────────────────────────────
    rows: list[tuple[int, str, str | None, str | None, str | None]] = []

    def _add_inode_rows(inode: int, paths: list[str]) -> None:
        """Ajoute les rows pour un inode donné."""
        torrents_for_inode = inode_to_torrent.get(inode, [])
        for path in paths:
            if torrents_for_inode:
                for torrent in torrents_for_inode:
                    rows.append((inode, path, torrent["hash"], torrent["name"], torrent["category"]))
            else:
                rows.append((inode, path, None, None, None))

    # Côté Media
    for inode, paths in media_inode_map.items():
        _add_inode_rows(inode, paths)

    # Scan explicite du dossier cross-seeds
    crossseeds_path = "/data/Multimedia/cross-seeds"
    if os.path.isdir(crossseeds_path):
        cs_inode_map = scan_video_files(crossseeds_path)
        for inode, paths in cs_inode_map.items():
            _add_inode_rows(inode, paths)
        log.info("/data/Multimedia/cross-seeds : %d inodes trouvés", len(cs_inode_map))

    # Côté Multimedia — scan les dossiers des catégories qBit
    for cat_name, cat_path in categories.items():
        if not os.path.isdir(cat_path):
            continue
        cat_inode_map = scan_video_files(cat_path)
        for inode, paths in cat_inode_map.items():
            _add_inode_rows(inode, paths)

    # ── Étape 4 : soft delete + insert (atomique) ─────────────────────────────
    with _db_lock:
        with get_db() as conn:
            avant, media_avant = _sync_counts(conn)

            # Marque toutes les rows existantes comme stale
            conn.execute("UPDATE files SET stale = 1")

            # Insère les nouvelles rows (ou met à jour si (path, torrent_hash) existe)
            conn.executemany(_UPSERT_FILES, rows)

            # Purge les rows stale (plus présentes sur le filesystem)
            stale_count = conn.execute("SELECT COUNT(*) FROM files WHERE stale = 1").fetchone()[0]
            conn.execute("DELETE FROM files WHERE stale = 1")
            # Le compte réel de l'index, pas la longueur de la liste lue : les lignes sans
            # torrent ne sont jamais dédoublonnées (UNIQUE ne compare pas NULL).
            rows_after, media_apres = _sync_counts(conn)

            # Garde-fou, jugé sur l'index tel qu'il serait : un refus annule tout.
            refus = _sync_drop(avant, rows_after, media_avant, media_apres)
            bloquee = bool(refus) and not force
            if bloquee:
                conn.rollback()

    if bloquee:
        log.error("⛔ Sync refusée, l'index est gardé tel quel : %s. Si la chute est voulue, "
                  "POST /sync?force=true", refus)
        _log_sync_end(sync_id, "refused", avant, len(torrents), time.time() - start)
        return "refused"
    if refus:
        log.warning("⚠️ Sync forcée malgré le garde-fou : %s", refus)

    elapsed = time.time() - start

    # Vérification d'intégrité : alerte si chute > 30%
    if rows_before > 0 and rows_after < rows_before * 0.7:
        log.warning(
            "⚠️ ALERTE : rows en chute de %d → %d (%.0f%% de perte)",
            rows_before, rows_after, (1 - rows_after / rows_before) * 100
        )

    _log_sync_end(sync_id, "success", rows_after, len(torrents), elapsed)

    # A3 : met à jour les stats pour l'optimiseur SQLite
    with _db_lock:
        with get_db() as conn:
            conn.execute("ANALYZE files")

    log.info(
        "=== Sync terminée : %d entrées (%d stale purgées) en %.1fs ===",
        rows_after, stale_count, elapsed
    )

    # files vient d'être reconstruite : c'est le moment où l'état des hardlinks
    # est le plus fiable. Isolé pour ne jamais faire échouer la sync.
    try:
        n = refresh_arr_managed_from_links()
        if n:
            log.info("arr_managed : +%d torrent(s) via hardlinks /data/Media", n)
        # La liste qBit vient d'être récupérée pour cette sync : c'est la source
        # d'autorité sur ce qui existe encore.
        p = purge_arr_managed_absents({t.get("hash", "").lower() for t in torrents})
        if p:
            log.info("arr_managed : -%d torrent(s) absents de qBittorrent", p)
    except Exception as e:
        log.error("Erreur rafraîchissement arr_managed: %s", e)

    # Les tags Jellyfin portent sur des chemins qui viennent d'être reconstruits :
    # on réindexe dans la foulée. Isolé pour qu'un Jellyfin injoignable ne fasse
    # jamais échouer la sync elle-même.
    if jellyfin_enabled():
        try:
            sync_jellyfin_ids()
        except Exception as e:
            log.error("Erreur indexation Jellyfin: %s", e)
    return "success"


def sync_loop() -> None:
    """Lance la sync au démarrage puis toutes les SYNC_INTERVAL secondes, plus tôt après
    un échec ou un refus (_sync_delay).
    Utilise _sync_started pour éviter les doubles sync_loop (multi-workers gunicorn)."""
    if _sync_started.is_set():
        log.info("sync_loop déjà active dans un autre worker, skip")
        return
    _sync_started.set()

    time.sleep(5)
    echecs = 0
    while True:
        try:
            statut = sync_db()
        except Exception as e:
            log.error("Erreur sync: %s", e)
            statut = "failed"
        delai = _sync_delay(statut, echecs)
        echecs = 0 if statut == "success" else echecs + 1
        log.info("Prochaine sync dans %s", f"{delai // 3600} h" if delai >= 3600 else f"{delai // 60} min")
        time.sleep(delai)


# ── Cross-seed DB ────────────────────────────────────────────────────────────


def find_all_torrents_for_hash(original_hash: str) -> list[dict[str, Any]]:
    """
    Cherche dans client_searchee TOUS les torrents qui partagent
    le même nom que le torrent original (original + tous les cross-seeds).
    """
    try:
        conn = sqlite3.connect(CROSSSEED_DB, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            name_row = conn.execute(
                "SELECT name FROM client_searchee WHERE info_hash = ?", (original_hash,)
            ).fetchone()
            if not name_row:
                return []
            torrent_name = name_row[0]
            rows = conn.execute(
                "SELECT DISTINCT info_hash, name, category FROM client_searchee WHERE name = ?",
                (torrent_name,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception as e:
        log.warning("Erreur lecture DB cross-seed: %s", e)
        return []


def find_crossseeds_for_hash(original_hash: str) -> list[dict[str, Any]]:
    return find_all_torrents_for_hash(original_hash)


# ── Jellyfin ─────────────────────────────────────────────────────────────────


class _IndexDropTooLarge(Exception):
    """Levée pour annuler (rollback) une réindexation qui perdrait trop de tags."""


def jellyfin_enabled() -> bool:
    return bool(JELLYFIN_URL and JELLYFIN_API_KEY)


def _parse_path_map(raw: str) -> list[tuple[str, str]]:
    """Parse "préfixe_jf:préfixe_local,..." → liste triée du plus long au plus court."""
    pairs: list[tuple[str, str]] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        jf, local = entry.split(":", 1)
        jf, local = jf.strip().rstrip("/"), local.strip().rstrip("/")
        if jf and local:
            pairs.append((jf, local))
    # Le préfixe le plus spécifique gagne (/Multimedia/Films avant /Multimedia)
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    return pairs


_PATH_MAP = _parse_path_map(JELLYFIN_PATH_MAP)


def map_jellyfin_path(path: str) -> str:
    """Traduit un chemin vu par Jellyfin en chemin tel que stocké dans la DB."""
    if not path:
        return path
    for jf_prefix, local_prefix in _PATH_MAP:
        if path == jf_prefix or path.startswith(jf_prefix + "/"):
            return local_prefix + path[len(jf_prefix):]
    return path


def jellyfin_fetch_items() -> list[dict[str, Any]]:
    """
    Récupère tous les médias Jellyfin avec leur chemin fichier.
    Un seul type d'appel, paginé — aucun scan disque.
    """
    items: list[dict[str, Any]] = []
    start, page_size = 0, 1000
    session = _create_retry_session()
    try:
        while True:
            r = session.get(
                f"{JELLYFIN_URL}/Items",
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode,Video",
                    # Par défaut, Jellyfin remplace les films rangés dans une collection
                    # par la collection elle-même : 189 films sur 1654 manquaient à l'index
                    # sur l'installation de référence, et leur suppression restait sans effet.
                    "CollapseBoxSetItems": "false",
                    "Fields": "Path",
                    "EnableTotalRecordCount": "false",
                    "StartIndex": start,
                    "Limit": page_size,
                },
                headers={"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'},
                timeout=60,
            )
            r.raise_for_status()
            batch = r.json().get("Items", [])
            if not batch:
                break
            items.extend(batch)
            if len(batch) < page_size:
                break
            start += page_size
    finally:
        session.close()
    return items


def sync_jellyfin_ids() -> int:
    """
    Tague les lignes de `files` avec l'id de l'item Jellyfin correspondant.

    Le payload du webhook ne transporte que l'ItemId, et l'item n'existe plus côté
    Jellyfin au moment où l'event arrive : la correspondance s'établit avant. Un item
    plus récent que cette indexation se retrouve par son id recalculé
    (_jellyfin_paths_by_id), que la même lecture permet de contrôler.
    """
    if not jellyfin_enabled():
        return 0

    log.info("=== Indexation Jellyfin ===")
    start = time.time()
    try:
        items = jellyfin_fetch_items()
    except Exception as e:
        log.error("Erreur API Jellyfin: %s", e)
        return 0
    _check_jellyfin_ids(items)

    updates: list[tuple[str, str | None, str | None, str]] = []
    sans_path = 0
    for item in items:
        item_id, path = item.get("Id"), item.get("Path")
        if not item_id or not path:
            sans_path += 1
            continue
        # SeriesId/SeasonId sont renvoyés nativement pour les épisodes : c'est ce
        # qui permet de traiter une suppression de série ou de saison, Jellyfin
        # n'émettant qu'un seul event sur le conteneur.
        updates.append(
            (item_id, item.get("SeriesId"), item.get("SeasonId"), map_jellyfin_path(path))
        )

    if not updates:
        log.warning("Jellyfin : aucun item exploitable (%d items reçus)", len(items))
        return 0

    try:
        with _db_lock:
            with get_db() as conn:
                avant = conn.execute(
                    "SELECT COUNT(DISTINCT path) FROM files WHERE jellyfin_item_id IS NOT NULL"
                ).fetchone()[0]

                # Repart de zéro : un item réidentifié change d'id, l'ancien tag
                # ne doit pas survivre. Atomique — rollback si l'UPDATE échoue.
                conn.execute(
                    "UPDATE files SET jellyfin_item_id = NULL, jellyfin_series_id = NULL, "
                    "jellyfin_season_id = NULL WHERE jellyfin_item_id IS NOT NULL"
                )
                conn.executemany(
                    "UPDATE files SET jellyfin_item_id = ?, jellyfin_series_id = ?, "
                    "jellyfin_season_id = ? WHERE path = ?",
                    updates,
                )
                tagged = conn.execute(
                    "SELECT COUNT(DISTINCT path) FROM files WHERE jellyfin_item_id IS NOT NULL"
                ).fetchone()[0]

                # Pendant une analyse de médiathèque, Jellyfin peut renvoyer des items
                # sans chemin : le reset les effacerait de l'index. On annule plutôt
                # que de dégrader — l'exception fait rollback via get_db().
                if avant > 0 and tagged < avant * 0.7:
                    raise _IndexDropTooLarge(f"{avant} → {tagged}")
    except _IndexDropTooLarge as e:
        log.warning(
            "⚠️ Indexation Jellyfin annulée : les tags chuteraient de %s "
            "(analyse de médiathèque en cours ?). Index précédent conservé.", e
        )
        return 0

    log.info(
        "=== Indexation Jellyfin terminée : %d/%d items rattachés à un fichier "
        "indexé en %.1fs (%d sans chemin) ===",
        tagged, len(updates), time.time() - start, sans_path,
    )
    if tagged == 0 and updates:
        log.warning(
            "⚠️ Aucun item Jellyfin rattaché : vérifie JELLYFIN_PATH_MAP (actuel: %s)",
            JELLYFIN_PATH_MAP,
        )
    return tagged


def _jellyfin_paths_for_item(item_id: str, item_type: str = "") -> list[str]:
    """
    Chemins DB rattachés à cet item Jellyfin.

    Un Movie/Episode est tagué directement ; une Series/Season est un dossier, on
    passe donc par les épisodes qu'elle contient (colonnes jellyfin_series_id /
    jellyfin_season_id).
    """
    column = {
        "Series": "jellyfin_series_id",
        "Season": "jellyfin_season_id",
    }.get(item_type, "jellyfin_item_id")
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT path FROM files WHERE {column} = ?", (item_id,)
            ).fetchall()
    return [r["path"] for r in rows]


# Profondeur minimale d'un dossier commun exploitable : ['', 'data', 'Media', 'Séries', 'Titre'].
# Au-dessus, le préfixe engloberait une bibliothèque entière — jamais légitime pour
# une seule série, et le LIKE ratisserait des torrents sans rapport. Ça arrive quand
# Jellyfin réunit deux dossiers d'une même bibliothèque sous une seule série.
_MIN_ROOT_DEPTH = 5


def _common_root(paths: list[str]) -> str:
    """
    Ramène une liste de chemins à un point d'entrée unique pour move_torrents_for_path.

    Un seul chemin → lui-même (branche correspondance exacte). Plusieurs → leur
    dossier commun, que la branche préfixe traite en une seule passe qBit au lieu
    d'une session par épisode.

    Découpage sur "/" plutôt que os.path.commonpath : les chemins de la DB sont
    toujours POSIX, et on garantit ainsi une coupure sur une frontière de segment.
    Retourne "" si le dossier commun est trop haut pour être sûr.
    """
    if len(paths) == 1:
        return paths[0]

    common: list[str] = []
    for segments in zip(*(p.split("/") for p in paths)):
        if len(set(segments)) != 1:
            break
        common.append(segments[0])

    if len(common) < _MIN_ROOT_DEPTH:
        return ""
    return "/".join(common)


# ── Id recalculé ─────────────────────────────────────────────────────────────
# L'event ItemDeleted ne donne que l'id de l'item, jamais son fichier. Mais Jellyfin
# ne tire pas cet id au hasard : il le calcule depuis le type de l'item et son
# chemin (LibraryManager.GetNewItemId : MD5 de « type + chemin » en UTF-16LE, lu
# comme un Guid .NET). Vérifié le 2026-11-24 : 13 781 items sur 13 781. Pour un
# item qu'aucune sync n'a encore relié à son fichier, on recalcule donc l'id des
# chemins connus, et le bon se reconnaît. Ni l'*arr ni une sync ne sont attendus.

_JELLYFIN_TYPES = {
    "Movie": "MediaBrowser.Controller.Entities.Movies.Movie",
    "Episode": "MediaBrowser.Controller.Entities.TV.Episode",
    "Video": "MediaBrowser.Controller.Entities.Video",
    "Series": "MediaBrowser.Controller.Entities.TV.Series",
    "Season": "MediaBrowser.Controller.Entities.TV.Season",
}


def jellyfin_id(item_type: str, chemin_jf: str) -> str:
    """L'id que Jellyfin donne à un item de ce type, à ce chemin tel qu'il le voit (32 chiffres hexadécimaux)."""
    cle = _JELLYFIN_TYPES[item_type] + chemin_jf
    return uuid.UUID(bytes_le=hashlib.md5(cle.encode("utf-16-le")).digest()).hex


def _jellyfin_views(chemin: str) -> set[str]:
    """Les chemins sous lesquels Jellyfin peut voir ce chemin local : lui-même, et sa traduction inverse par JELLYFIN_PATH_MAP."""
    vues = {chemin}
    for jf, local in _PATH_MAP:
        if chemin == local or chemin.startswith(local + "/"):
            vues.add(jf + chemin[len(local):])
    return vues


def _ancestors(chemin: str) -> list[str]:
    """Les dossiers qui contiennent ce chemin, du plus proche à la racine exclue."""
    out = []
    dossier = os.path.dirname(chemin)
    while dossier and dossier != "/":
        out.append(dossier)
        dossier = os.path.dirname(dossier)
    return out


def _match_id(cible: str, item_type: str, chemins: Iterable[str]) -> str | None:
    """
    Le chemin local dont l'id recalculé est `cible` : un fichier pour un film ou un
    épisode, un dossier parent pour une série ou une saison. None si aucun.
    """
    conteneur = item_type in ("Series", "Season")
    vus: set[str] = set()
    for c in chemins:
        for x in (_ancestors(c) if conteneur else (c,)):
            if x in vus:
                continue
            vus.add(x)
            if any(jellyfin_id(item_type, v) == cible for v in _jellyfin_views(x)):
                return x
    return None


def _last_successful_sync() -> int:
    """Le début de la dernière sync réussie (timestamp), 0 s'il n'y en a pas."""
    with _db_lock:
        with get_db() as conn:
            r = conn.execute("SELECT MAX(started_at) FROM sync_log WHERE status = 'success'").fetchone()
    return int(r[0] or 0)


def _jellyfin_paths_by_id(item_id: str, item_type: str) -> list[str]:
    """
    Les chemins d'un item qu'aucune sync n'a encore relié à son fichier, par son id
    recalculé. D'abord sur l'index, qui reçoit chaque import dès son event (fichier
    de l'*arr et fichier du torrent) ; puis sur les torrents ajoutés depuis la
    dernière sync, lus dans qBittorrent. Un fichier pour un film ou un épisode ; les
    fichiers indexés sous le dossier pour une série ou une saison. [] si aucun
    chemin connu ne donne cet id : l'item est hors torrents et hors *arr.
    """
    if item_type not in _JELLYFIN_TYPES:
        return []
    cible = item_id.replace("-", "").lower()
    with _db_lock:
        with get_db() as conn:
            chemins = [r[0] for r in conn.execute("SELECT DISTINCT path FROM files WHERE stale = 0")]
    trouve = _match_id(cible, item_type, chemins)
    if trouve is None:
        return _jellyfin_paths_in_qbit(cible, item_type)
    if item_type in ("Series", "Season"):
        return sorted(c for c in chemins if c.startswith(trouve + "/"))
    return [trouve]


def _check_jellyfin_ids(items: list[dict[str, Any]]) -> int:
    """
    Contrôle à chaque sync : l'id que Jellyfin donne à chaque item doit être celui
    qu'on recalcule depuis son chemin. Un écart veut dire que Jellyfin a changé sa
    façon de faire : un item supprimé avant d'être indexé ne serait plus retrouvé,
    sans aucune erreur. Rend le nombre d'écarts.
    """
    ecarts = [it for it in items if it.get("Path") and it.get("Type") in _JELLYFIN_TYPES
              and jellyfin_id(it["Type"], it["Path"]) != (it.get("Id") or "").replace("-", "").lower()]
    if ecarts:
        log.warning("⚠️ %d item(s) Jellyfin sur %d n'ont pas l'id recalculé depuis leur chemin, dont %s : un item "
                    "supprimé avant d'être indexé ne sera plus retrouvé", len(ecarts), len(items), ecarts[0]["Path"])
    return len(ecarts)


def _jellyfin_paths_in_qbit(cible: str, item_type: str) -> list[str]:
    """
    Le même calcul sur les fichiers des torrents ajoutés depuis la dernière sync
    réussie, que l'index ne connaît pas encore : un téléchargement fini mais pas
    encore importé, ou un torrent ajouté à la main, dans une bibliothèque posée sur
    le dossier de téléchargement. Les chemins trouvés sont inscrits dans l'index avec
    leur torrent, pour que la suite les traite comme les autres. Un fichier déjà
    effacé reçoit un inode négatif, propre à son chemin, qui n'existe sur aucun disque.
    """
    depuis = _last_successful_sync()
    fichiers: dict[str, dict[str, Any]] = {}
    with qbit_session() as s:
        for t in qbit_get_torrents(s):
            if (t.get("added_on") or 0) < depuis:
                continue
            rep = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": t["hash"]}, timeout=30)
            rep.raise_for_status()
            base = (t.get("save_path") or "").rstrip("/")
            for f in rep.json() or []:
                chemin = os.path.join(base, f.get("name") or "")
                if os.path.splitext(chemin)[1].lower() in VIDEO_EXTENSIONS:
                    fichiers[chemin] = t
    trouve = _match_id(cible, item_type, fichiers)
    if trouve is None:
        return []
    if item_type in ("Series", "Season"):
        chemins = sorted(c for c in fichiers if c.startswith(trouve + "/"))
    else:
        chemins = [trouve]
    lignes = []
    for c in chemins:
        t = fichiers[c]
        try:
            inode = os.lstat(c).st_ino
        except OSError:
            inode = -(int(hashlib.sha1(c.encode()).hexdigest()[:12], 16) or 1)
        lignes.append((inode, c, t["hash"].lower(), t.get("name"), t.get("category")))
    with _db_lock:
        with get_db() as conn:
            conn.executemany(_UPSERT_FILES, lignes)
    return chemins


# Un ajout dans Jellyfin déclenche une sync, pour que l'item soit connu de l'index
# avant qu'on puisse le supprimer. Les ajouts d'une même minute (un pack de saison,
# une bibliothèque qui se remplit) se regroupent dans une seule sync.
_JELLYFIN_INDEX_DELAY = 60
_jellyfin_index_lock = threading.Lock()
_jellyfin_index_timer: threading.Timer | None = None
_jellyfin_index_items = 0
_jellyfin_index_depuis = 0.0  # le premier ajout de la sync programmée


def schedule_jellyfin_index() -> bool:
    """
    Programme une sync dans _JELLYFIN_INDEX_DELAY secondes, après un ItemAdded.

    La porte ne relie un item Jellyfin à ses fichiers que pendant une sync. Celle
    de 12 h laissait sans effet la suppression d'un média arrivé entre-temps :
    Oppenheimer, supprimé dans Jellyfin 12 min après son import, le 2026-11-22.
    False si une sync était déjà programmée : l'ajout y est compté.
    """
    global _jellyfin_index_timer, _jellyfin_index_items, _jellyfin_index_depuis
    with _jellyfin_index_lock:
        _jellyfin_index_items += 1
        if _jellyfin_index_timer is not None and _jellyfin_index_timer.is_alive():
            return False
        _jellyfin_index_depuis = time.time()
        _jellyfin_index_timer = threading.Timer(_JELLYFIN_INDEX_DELAY, _run_jellyfin_index)
        _jellyfin_index_timer.daemon = True
        _jellyfin_index_timer.start()
        return True


def _run_jellyfin_index() -> str:
    global _jellyfin_index_timer, _jellyfin_index_items
    # Libéré avant la sync : un ajout reçu pendant qu'elle tourne en programme une autre.
    with _jellyfin_index_lock:
        _jellyfin_index_timer = None
        n, _jellyfin_index_items = _jellyfin_index_items, 0
        depuis = _jellyfin_index_depuis
    try:
        # Sautée si l'autre worker a déjà fait une sync depuis le premier de ces ajouts.
        return sync_db(sauvegarde=False, motif=f"{n} ajout(s) dans Jellyfin", apres=depuis)
    except Exception as e:
        log.error("Erreur sync après un ajout Jellyfin : %s", e)
        return "failed"


# ── Délégation à Sonarr / Radarr ─────────────────────────────────────────────


def _arr_request(
    method: str, base_url: str, api_key: str, endpoint: str, timeout: float = 30, retries: int = 3, **kwargs: Any
) -> Any:
    """
    Appel à l'API v3 d'un *arr. Retourne le JSON, ou None si corps vide.
    `retries=0` pour un appel qu'un nouvel essai ne ferait pas réussir.
    """
    session = _create_retry_session(retries)
    try:
        r = session.request(
            method,
            f"{base_url.rstrip('/')}/api/v3/{endpoint}",
            headers={"X-Api-Key": api_key},
            timeout=timeout,
            **kwargs,
        )
        r.raise_for_status()
        return r.json() if r.content else None
    finally:
        session.close()


def _match_by_path(entries: list[dict[str, Any]], paths: list[str]) -> dict[str, Any] | None:
    """
    Retrouve l'entrée *arr dont le dossier contient les chemins supprimés.

    Correspondance par préfixe de chemin, pas par titre : le dossier d'une série
    Sonarr est toujours un ancêtre du chemin de ses épisodes, ce qui donne une
    identification exacte là où un rapprochement de titres serait approximatif.
    Le préfixe le plus long gagne, au cas où des racines seraient imbriquées.
    """
    best: tuple[int, dict[str, Any]] | None = None
    for entry in entries:
        folder = (entry.get("path") or "").rstrip("/")
        if not folder:
            continue
        if any(p == folder or p.startswith(folder + "/") for p in paths):
            if best is None or len(folder) > best[0]:
                best = (len(folder), entry)
    return best[1] if best else None


def _delegate_sonarr(paths: list[str], item_type: str, dry_run: bool) -> dict[str, Any] | None:
    """Dé-monitore puis supprime les fichiers côté Sonarr. None si série inconnue."""
    if not (SONARR_URL and SONARR_API_KEY):
        return None

    series = _match_by_path(_arr_request("GET", SONARR_URL, SONARR_API_KEY, "series") or [], paths)
    if not series:
        return None

    sid, titre = series["id"], series.get("title", "?")

    # Série entière : on retire la fiche plutôt que de la vider. Sonarr émet
    # alors un seul SeriesDelete, que /webhook résout par préfixe de dossier —
    # au lieu d'un EpisodeFileDelete par épisode, tous sur le même torrent.
    if item_type == "Series" and JELLYFIN_ARR_DELETE_CONTAINERS:
        action = f"Sonarr : série '{titre}' supprimée de Sonarr avec ses fichiers"
        if dry_run:
            log.info("  [DRY RUN] %s", action)
            return {"arr": "sonarr", "series": titre, "supprimee": True, "dry_run": True}
        _arr_request("DELETE", SONARR_URL, SONARR_API_KEY,
                     f"series/{sid}", params={"deleteFiles": "true"})
        log.info("  ✓ %s", action)
        return {"arr": "sonarr", "series": titre, "supprimee": True}

    targets = [
        f
        for f in (
            _arr_request("GET", SONARR_URL, SONARR_API_KEY, "episodefile", params={"seriesId": sid})
            or []
        )
        if f.get("path") in set(paths)
    ]
    if not targets:
        log.info("  Sonarr : série '%s' trouvée mais aucun episodefile correspondant", titre)
        return None

    file_ids = {f["id"] for f in targets}
    episodes = _arr_request(
        "GET", SONARR_URL, SONARR_API_KEY, "episode", params={"seriesId": sid}
    ) or []
    episode_ids = [e["id"] for e in episodes if e.get("episodeFileId") in file_ids]

    action = f"Sonarr '{titre}' : {len(episode_ids)} épisode(s) dé-monitoré(s), {len(targets)} fichier(s) supprimé(s)"
    if item_type == "Series":
        action += " + série dé-monitorée"

    if dry_run:
        log.info("  [DRY RUN] %s", action)
        return {"arr": "sonarr", "series": titre, "episodes": len(episode_ids),
                "files": len(targets), "dry_run": True}

    # Dé-monitorer d'abord : sinon Sonarr peut relancer une recherche entre les
    # deux appels et retélécharger ce qu'on vient de retirer.
    if episode_ids:
        _arr_request("PUT", SONARR_URL, SONARR_API_KEY, "episode/monitor",
                     json={"episodeIds": episode_ids, "monitored": False})
    if item_type == "Series":
        # Endpoint "editor" plutôt que PUT series/{id} : il prend une charge
        # minimale au lieu d'exiger le renvoi de l'objet série complet, qu'un
        # champ mal repris suffirait à abîmer.
        _arr_request(
            "PUT", SONARR_URL, SONARR_API_KEY, "series/editor",
            json={"seriesIds": [sid], "monitored": False},
        )

    # La suppression déclenche le webhook EpisodeFileDelete de Sonarr, qui
    # repasse par /webhook et déplace les torrents.
    for f in targets:
        _arr_request("DELETE", SONARR_URL, SONARR_API_KEY, f"episodefile/{f['id']}")

    log.info("  ✓ %s", action)
    return {"arr": "sonarr", "series": titre, "episodes": len(episode_ids), "files": len(targets)}


def _radarr_current_file(movie: dict[str, Any]) -> str:
    """Le chemin du fichier que Radarr tient pour ce film, ou "" s'il n'en a pas."""
    mf = movie.get("movieFile") or {}
    if mf.get("path"):
        return mf["path"]
    if mf.get("relativePath") and movie.get("path"):
        return os.path.join(movie["path"], mf["relativePath"])
    return ""


def _delegate_radarr(paths: list[str], dry_run: bool, inodes: set[int]) -> dict[str, Any] | None:
    """
    Dé-monitore puis supprime le fichier côté Radarr. None si film inconnu.

    Radarr retrouve un film par son dossier, pas par son fichier : l'ancien fichier
    d'un upgrade y était aussi. `inodes` sont ceux des fichiers disparus. Si le
    fichier actuel de Radarr est encore sur le disque et n'en fait pas partie, la
    disparition ne le concerne pas : la fiche est gardée ({"garde": True}), et
    l'appelant passe les chemins disparus à la corbeille, comme l'event d'upgrade
    l'aurait fait. Le 2026-11-22, cet event perdu, la porte a supprimé No Other Land
    de Radarr, avec la version qu'il venait d'importer, sur l'ItemDeleted émis par
    Jellyfin pour l'ancien fichier.
    """
    if not (RADARR_URL and RADARR_API_KEY):
        return None

    movie = _match_by_path(_arr_request("GET", RADARR_URL, RADARR_API_KEY, "movie") or [], paths)
    if not movie:
        return None

    mid, titre = movie["id"], movie.get("title", "?")
    file_id = (movie.get("movieFile") or {}).get("id")

    actuel = _radarr_current_file(movie)
    if actuel:
        try:
            inode_actuel: int | None = os.stat(actuel).st_ino
        except OSError:
            inode_actuel = None  # son fichier a disparu : c'est bien lui qu'on a supprimé
        if inode_actuel is not None and inode_actuel not in inodes:
            log.info("  ⏭ Radarr : '%s' garde son fichier actuel (%s), qui n'est pas celui qui a disparu : "
                     "upgrade ou autre version, la fiche n'est pas touchée", titre, os.path.basename(actuel))
            return {"arr": "radarr", "movie": titre, "garde": True}

    # Un film est un conteneur à lui seul : le supprimer de Jellyfin veut dire
    # qu'on n'en veut plus, pas qu'on attend une meilleure version.
    if JELLYFIN_ARR_DELETE_CONTAINERS:
        action = f"Radarr : film '{titre}' supprimé de Radarr avec ses fichiers"
        if dry_run:
            log.info("  [DRY RUN] %s", action)
            return {"arr": "radarr", "movie": titre, "supprime": True, "dry_run": True}
        _arr_request("DELETE", RADARR_URL, RADARR_API_KEY,
                     f"movie/{mid}", params={"deleteFiles": "true"})
        log.info("  ✓ %s", action)
        return {"arr": "radarr", "movie": titre, "supprime": True}

    action = f"Radarr '{titre}' : dé-monitoré" + (
        f", fichier {file_id} supprimé" if file_id else ", aucun fichier référencé"
    )
    if dry_run:
        log.info("  [DRY RUN] %s", action)
        return {"arr": "radarr", "movie": titre, "file_id": file_id, "dry_run": True}

    # Endpoint "editor" : charge minimale, aucun renvoi de l'objet film complet.
    _arr_request(
        "PUT", RADARR_URL, RADARR_API_KEY, "movie/editor",
        json={"movieIds": [mid], "monitored": False},
    )
    if file_id:
        _arr_request("DELETE", RADARR_URL, RADARR_API_KEY, f"moviefile/{file_id}")

    log.info("  ✓ %s", action)
    return {"arr": "radarr", "movie": titre, "file_id": file_id}


# Taille des lots de paramètres SQL : sous la limite historique de SQLite (999).
_SQL_CHUNK = 500


def _arr_candidate_paths(paths: list[str]) -> list[str]:
    """
    Chemins sous lesquels Sonarr/Radarr peuvent connaître les fichiers supprimés.

    Jellyfin et l'*arr désignent parfois le même fichier par deux chemins. Une
    bibliothèque posée sur le dossier de téléchargement (/data/Multimedia/Films)
    voit la copie seedée ; Radarr, lui, connaît le hardlink qu'il a importé
    (/data/Media/Films/...). Comparer les seuls chemins Jellyfin aux dossiers *arr
    échoue alors à coup sûr, et l'*arr garde un fichier devenu invisible.

    On y ajoute donc les autres chemins du même inode connus de la base. Ils y
    sont encore au moment de l'event : la sync ne purge un chemin disparu qu'au
    passage suivant.

    Un lien n'est retenu que s'il désigne toujours cet inode sur le disque. Un
    fichier remplacé depuis la dernière sync — upgrade *arr — est un autre
    fichier, qu'une suppression Jellyfin ne doit pas entraîner.
    """
    connus = set(paths)
    trouves: dict[str, int] = {}
    with _db_lock:
        with get_db() as conn:
            for i in range(0, len(paths), _SQL_CHUNK):
                lot = paths[i:i + _SQL_CHUNK]
                ph = ",".join("?" * len(lot))
                for r in conn.execute(
                    f"SELECT DISTINCT f2.path, f2.inode FROM files f1 "
                    f"JOIN files f2 ON f2.inode = f1.inode "
                    f"WHERE f1.path IN ({ph}) AND f1.stale = 0 AND f2.stale = 0",
                    lot,
                ):
                    if r["path"] not in connus:
                        trouves[r["path"]] = r["inode"]

    liens = []
    for chemin, inode in trouves.items():
        try:
            if os.stat(chemin).st_ino == inode:
                liens.append(chemin)
        except OSError:
            continue
    return list(paths) + sorted(liens)


def _torrent_names(hashes: set[str], inodes: set[int]) -> dict[int, dict[str, bool]]:
    """
    Les noms de ces inodes dans les torrents qui les portaient, là où ces torrents
    sont maintenant : un changement de catégorie qBittorrent déplace leurs données,
    et l'index ne le saura qu'à la sync suivante. Pour chaque nom : est-il dans la
    corbeille, c'est-à-dire tenu seulement par des torrents en corbeille ?

    Lève une exception si qBittorrent ne répond pas : l'appelant doit pouvoir
    distinguer « introuvable » de « impossible à vérifier ».
    """
    noms: dict[int, dict[str, bool]] = {}
    if not hashes or not inodes:
        return noms
    with qbit_session() as s:
        r = s.get(
            f"{QBIT_URL}/api/v2/torrents/info",
            params={"hashes": "|".join(sorted(hashes))},
            timeout=10,
        )
        r.raise_for_status()
        torrents = r.json()

    for t in torrents:
        en_corbeille = t.get("category") == TARGET_CAT
        racine = torrent_root(t)
        if os.path.isfile(racine):
            fichiers: list[str] = [racine]
        else:
            fichiers = [
                os.path.join(dossier, nom)
                for dossier, _, contenu in os.walk(racine)
                for nom in contenu
                if os.path.splitext(nom)[1].lower() in VIDEO_EXTENSIONS
            ]
        for f in fichiers:
            try:
                inode = os.lstat(f).st_ino
            except OSError:
                continue
            if inode in inodes:
                par_nom = noms.setdefault(inode, {})
                # Un nom que tient aussi un torrent hors corbeille n'est pas dans la corbeille.
                par_nom[f] = par_nom.get(f, True) and en_corbeille
    return noms


def _moved_paths(paths: list[str]) -> set[str]:
    """
    Parmi des chemins disparus du disque, ceux dont le fichier existe encore ailleurs.

    Changer un titre de bibliothèque Jellyfin fait disparaître l'ancien chemin
    exactement comme une suppression, que le dossier ait été déplacé par
    Sonarr/Radarr ou les données par un changement de catégorie qBittorrent.
    Jellyfin émet le même ItemDeleted, et l'index ne connaîtra le nouveau chemin
    qu'à la sync suivante. Traité comme une suppression, l'event retirerait le
    titre de l'*arr ou enverrait ses torrents à la corbeille.

    Seul le compteur de liens de l'inode distingue les deux cas : une suppression
    le fait baisser, un déplacement le laisse intact. Si st_nlink dépasse le nombre
    de liens connus encore présents, un lien est apparu ailleurs depuis la sync :
    le fichier vit sous un autre nom.

    Sauf quand ce nom est dans la corbeille et que le chemin disparu est dans
    /data/Media. Jellyfin envoie un ItemDeleted par épisode, l'un après l'autre :
    le premier met le pack en corbeille, ATM déplace ses données, et chaque
    épisode suivant a un nom de plus, celui de la corbeille. Compté comme une vie
    ailleurs, il faisait ignorer onze épisodes de Fool Night sur douze
    (2026-11-28) : Sonarr gardait leurs fiches, toujours suivies. La corbeille ne
    déplace que des noms de téléchargement, jamais ceux de /data/Media : pour un
    nom de /data/Media disparu, un nom dans la corbeille n'est pas sa nouvelle
    place. Un nom de téléchargement disparu, lu par une bibliothèque posée sur
    son dossier, peut au contraire être celui que la corbeille vient de déplacer :
    il reste ignoré.

    Les noms inconnus de l'index se cherchent à l'emplacement actuel des torrents
    de l'inode, ce qui sert aussi quand aucun lien connu ne subsiste — torrent et
    hardlink *arr déplacés tous les deux. Si qBittorrent ne répond pas, le doute
    profite au fichier : le chemin est rendu comme déplacé et rien n'est fait.
    """
    disparus_par_inode: dict[int, list[str]] = {}
    connus: dict[int, set[str]] = {}
    hashes: dict[int, set[str]] = {}
    with _db_lock:
        with get_db() as conn:
            for i in range(0, len(paths), _SQL_CHUNK):
                lot = paths[i:i + _SQL_CHUNK]
                ph = ",".join("?" * len(lot))
                for r in conn.execute(
                    f"SELECT f1.path AS disparu, f2.inode, f2.path, f2.torrent_hash "
                    f"FROM files f1 JOIN files f2 ON f2.inode = f1.inode "
                    f"WHERE f1.path IN ({ph}) AND f1.stale = 0 AND f2.stale = 0",
                    lot,
                ):
                    inode = r["inode"]
                    disparus = disparus_par_inode.setdefault(inode, [])
                    if r["disparu"] not in disparus:
                        disparus.append(r["disparu"])
                    connus.setdefault(inode, set()).add(r["path"])
                    if r["torrent_hash"]:
                        hashes.setdefault(inode, set()).add(r["torrent_hash"])

    # lstat : on compte des hardlinks, un lien symbolique n'en est pas un.
    presents: dict[int, list[str]] = {}
    liens: dict[int, int] = {}
    for inode, chemins in connus.items():
        presents[inode] = []
        for chemin in chemins:
            try:
                st = os.lstat(chemin)
            except OSError:
                continue
            if st.st_ino == inode:
                presents[inode].append(chemin)
                liens[inode] = st.st_nlink

    # Un nom que l'index ne connaît pas, ou plus aucun nom connu : on cherche dans les torrents.
    a_chercher = {i for i in connus if not presents[i] or liens[i] > len(presents[i])}
    trouves: dict[int, dict[str, bool]] = {}
    erreur: Exception | None = None
    torrents = {h for i in a_chercher for h in hashes.get(i, set())}
    if torrents:
        try:
            trouves = _torrent_names(torrents, a_chercher)
        except Exception as e:
            erreur = e

    media = _SYNC_MEDIA_ROOT.rstrip("/") + "/"
    deplaces: set[str] = set()
    par_la_corbeille = 0
    for inode in a_chercher:
        if erreur is not None and hashes.get(inode):
            log.warning("  qBit injoignable, inode %d présumé déplacé : %s", inode, erreur)
            deplaces.update(disparus_par_inode[inode])
            continue
        ailleurs = {n: corbeille for n, corbeille in trouves.get(inode, {}).items() if n not in presents[inode]}
        n_liens = liens.get(inode)
        if n_liens is None:
            sonde = min(ailleurs, default=None)
            if sonde is None:
                continue  # plus aucun lien nulle part : vraie suppression
            try:
                n_liens = os.lstat(sonde).st_nlink
            except OSError:
                continue
        en_corbeille = 0
        if all(p.startswith(media) for p in disparus_par_inode[inode]):
            en_corbeille = sum(1 for corbeille in ailleurs.values() if corbeille)
        if n_liens - en_corbeille > len(presents[inode]):
            deplaces.update(disparus_par_inode[inode])
        elif n_liens > len(presents[inode]):
            par_la_corbeille += 1
    if par_la_corbeille:
        log.info("  %d fichier(s) dont l'autre nom est dans la corbeille : supprimés, pas déplacés", par_la_corbeille)
    return deplaces


def delegate_to_arr(paths: list[str], item_type: str, dry_run: bool) -> dict[str, Any] | None:
    """
    Traduit une suppression Jellyfin en action Sonarr/Radarr.

    Retourne None si le média n'est géré par aucun *arr — l'appelant retombe
    alors sur le déplacement direct des torrents.

    Les fichiers disparus sont élargis à leurs autres noms (_arr_candidate_paths),
    pour retrouver la copie que l'*arr connaît quand Jellyfin lit le dossier du
    torrent : la bibliothèque « Films » voit le torrent, Radarr son hardlink.
    Un autre nom encore lu par une bibliothèque Jellyfin est écarté de cet
    élargissement. C'est une autre copie, toujours visible : un doublon, ou le
    nouveau nom d'un dossier déplacé. Par lui, l'*arr retrouverait la fiche de
    cette copie et la supprimerait avec ses fichiers (incident Westworld du
    2026-11-12). Si les bibliothèques Jellyfin sont illisibles, aucun autre nom
    n'est retenu : la fiche ne peut venir que des chemins supprimés eux-mêmes.
    """
    try:
        candidats = _arr_candidate_paths(paths)
    except Exception as e:
        log.error("  Résolution des hardlinks impossible, chemins Jellyfin seuls : %s", e)
        candidats = list(paths)
    autres = candidats[len(paths):]
    if autres:
        lues = _jellyfin_libraries()
        if lues is None:
            log.warning("  Bibliothèques Jellyfin illisibles : %d autre(s) nom(s) écarté(s), délégation par les "
                        "seuls chemins supprimés", len(autres))
            autres = []
        else:
            visibles = [p for p in autres if _under(p, lues)]
            if visibles:
                log.warning("  %d autre(s) nom(s) encore lu(s) par Jellyfin écarté(s), dont %s : une autre copie reste "
                            "visible, sa fiche n'est pas touchée", len(visibles), visibles[0])
            autres = [p for p in autres if not _under(p, lues)]
        candidats = list(paths) + autres
    if autres:
        log.info("  %d autre(s) chemin(s) du même fichier, via l'inode : %s", len(autres), autres[0])

    try:
        if item_type in ("Series", "Season", "Episode"):
            return _delegate_sonarr(candidats, item_type, dry_run)
        if item_type in ("Movie", "Video"):
            return _delegate_radarr(candidats, dry_run, _path_inodes(paths))
    except Exception as e:
        log.error("  Erreur délégation *arr : %s", e)
    return None


def _path_inodes(paths: list[str]) -> set[int]:
    """Les inodes que l'index donne à ces chemins : ceux de fichiers disparus, qu'on ne peut plus lire."""
    inodes: set[int] = set()
    with _db_lock:
        with get_db() as conn:
            for i in range(0, len(paths), _SQL_CHUNK):
                lot = paths[i:i + _SQL_CHUNK]
                inodes |= {r[0] for r in conn.execute(
                    f"SELECT DISTINCT inode FROM files WHERE path IN ({','.join('?' * len(lot))})", lot)}
    return inodes


# ── Nettoyage ────────────────────────────────────────────────────────────────


def move_torrents_for_path(
    file_path: str,
    check_links: bool = True,
    source: str = "webhook",
    dry_run: bool = False,
) -> int:
    """
    1. Cherche le path dans la DB locale → inode → hash original
    2. Cherche dans la DB cross-seed tous les cross-seeds liés
    3. Déplace tout (original + cross-seeds) vers cleanuparr-unlinked

    `source` est tracé dans cleanup_log (webhook / jellyfin / cleanup).
    `dry_run` journalise ce qui serait déplacé sans toucher à qBit ni à la DB.
    """
    with _db_lock:
        with get_db() as conn:
            row = conn.execute(
                "SELECT inode FROM files WHERE path = ?", (file_path,)
            ).fetchone()

            if row:
                inodes = [row["inode"]]
            else:
                rows = conn.execute(
                    "SELECT DISTINCT inode FROM files WHERE path LIKE ?",
                    (f"{file_path.rstrip('/')}/%",),
                ).fetchall()
                inodes = [r["inode"] for r in rows]

            if not inodes:
                log.warning("Chemin non trouvé en DB: %s", file_path)
                return 0

            placeholders = ",".join("?" * len(inodes))
            originals = conn.execute(
                f"SELECT DISTINCT torrent_hash, torrent_name, category "
                f"FROM files WHERE inode IN ({placeholders}) AND torrent_hash IS NOT NULL",
                inodes,
            ).fetchall()

    if not originals:
        log.warning("Aucun torrent original trouvé pour %s", file_path)
        return 0

    # Collecte tous les hashes à déplacer (originaux + cross-seeds)
    all_torrents: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for orig in originals:
        h = orig["torrent_hash"]
        if h not in seen_hashes:
            seen_hashes.add(h)
            all_torrents.append({
                "info_hash": h,
                "name": orig["torrent_name"],
                "category": orig["category"],
            })
        crossseeds = find_crossseeds_for_hash(h)
        for cs in crossseeds:
            if cs["info_hash"] not in seen_hashes:
                seen_hashes.add(cs["info_hash"])
                all_torrents.append(cs)

    if not all_torrents:
        log.warning("Aucun torrent trouvé pour %s", file_path)
        return 0

    try:
        with qbit_session() as s:
            qbit_torrents = qbit_get_torrents(s)
            infos = {x["hash"].lower(): x for x in qbit_torrents}
            safe_to_move: list[dict[str, Any]] = []

            for t in all_torrents:
                torrent_info = infos.get(t["info_hash"].lower())
                if not torrent_info:
                    safe_to_move.append(t)
                    continue

                root = torrent_root(torrent_info)
                still_linked = False

                if check_links:
                    still_linked = _check_hardlinks_active(root, inodes)

                if still_linked:
                    log.info("  ⏭ [%s] %s ignoré (hardlinks encore actifs)", t.get("category", "?"), t["name"])
                else:
                    safe_to_move.append(t)

            partages = _shared_content({t["info_hash"] for t in safe_to_move}, qbit_torrents)
            for t in safe_to_move:
                autre = partages.get(t["info_hash"].lower())
                if autre:
                    log.info("  ⏭ [%s] %s ignoré (fichiers partagés avec [%s] %s)",
                             t.get("category", "?"), t["name"], autre.get("category", "?"), autre.get("name", "?"))
            safe_to_move = [t for t in safe_to_move if t["info_hash"].lower() not in partages]

            if not safe_to_move:
                log.info("  → Aucun torrent à déplacer (hardlinks actifs ou fichiers partagés)")
                return 0

            if dry_run:
                for t in safe_to_move:
                    log.info(
                        "  [DRY RUN] [%s] %s → %s", t.get("category", "?"), t["name"], TARGET_CAT
                    )
                log.info(
                    "  → [DRY RUN] %d torrent(s) seraient déplacés (aucune action)",
                    len(safe_to_move),
                )
                return len(safe_to_move)

            hashes = "|".join(t["info_hash"] for t in safe_to_move)
            # Un refus de qBit (catégorie inconnue, session expirée) ne lève rien de
            # lui-même : sans ce contrôle, on tracerait des moves jamais faits et on
            # purgerait leurs lignes de l'index.
            r = s.post(
                f"{QBIT_URL}/api/v2/torrents/setCategory",
                data={"hashes": hashes, "category": TARGET_CAT},
                timeout=10,
            )
            r.raise_for_status()

            for t in safe_to_move:
                log.info("  ✓ [%s] %s → %s", t.get("category", "?"), t["name"], TARGET_CAT)
                log_move(t["info_hash"], t["name"], t.get("category", ""), source)

            # Nettoie la DB locale
            with _db_lock:
                with get_db() as conn:
                    placeholders = ",".join("?" * len(inodes))
                    conn.execute(f"DELETE FROM files WHERE inode IN ({placeholders})", inodes)

            log.info("  → %d torrent(s) déplacés vers '%s'", len(safe_to_move), TARGET_CAT)
            return len(safe_to_move)

    except Exception as e:
        log.error("Erreur qBit lors du move: %s", e)
        return 0


def _check_hardlinks_active(root: str, inodes_to_ignore: list[int]) -> bool:
    """Vérifie si un torrent a encore des hardlinks actifs dans /data/Media."""
    try:
        files_to_check: list[str] = []
        if os.path.isfile(root):
            files_to_check.append(root)
        elif os.path.isdir(root):
            for dirpath, _, filenames in os.walk(root):
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in VIDEO_EXTENSIONS:
                        continue
                    files_to_check.append(os.path.join(dirpath, fname))

        with _db_lock:
            with get_db() as db_conn:
                for fpath in files_to_check:
                    try:
                        inode = os.stat(fpath).st_ino
                        media_links = db_conn.execute(
                            "SELECT path FROM files WHERE inode = ? AND path LIKE '/data/Media/%'",
                            (inode,),
                        ).fetchall()
                        for ml in media_links:
                            try:
                                if os.stat(ml[0]).st_ino == inode:
                                    log.info("    Hardlink Jellyfin trouvé (confirmé): %s", ml[0])
                                    return True
                            except OSError:
                                pass
                    except OSError:
                        pass
    except OSError:
        pass
    return False


# ── Corbeille globale ────────────────────────────────────────────────────────
#
# Un seul geste pour une vraie suppression ou un upgrade. Pour chaque fichier
# touché, ses autres noms décident :
#   - un autre nom dans /data/Media : une autre fiche ou bibliothèque l'utilise,
#     rien de ce fichier ne part ;
#   - un lien que l'index ne connaît pas (collection, dossier non scanné) : pareil ;
#   - sinon, tous ses noms côté téléchargement partent. Un torrent qui en tient un
#     part si aucune de ses autres vidéos ne sert encore. Un nom qu'aucun torrent ne
#     tient entre dans un torrent de corbeille, qui le liste et se vide comme les autres.
# « Tenu par un torrent » se lit dans la liste des fichiers du torrent, jamais dans
# son dossier : un dossier peut contenir des fichiers qui n'en font pas partie. Les
# cross-seeds suivent parce qu'ils partagent les mêmes fichiers, jamais par leur nom :
# plusieurs torrents s'appellent « Season 2 » sans rien partager.
#
# Le torrent de corbeille liste des fichiers sans lire leurs données : ses empreintes
# de pièces sont nulles. Ajouté sans vérification, arrêté, privé et sans tracker, il ne
# parle à personne et ne sert qu'à vider ces fichiers depuis qBittorrent. Le retirer
# sans ses fichiers annule le geste. Rien n'est supprimé par le service.

_CROSSSEEDS_DIR = "/data/Multimedia/cross-seeds"
_CORBEILLE_TAG = "sans-torrent"
_CORBEILLE_PREFIXE = "[sans torrent] "
# Une vidéo d'un torrent lue seulement dans un dossier de téléchargement, et de moins
# d'un quart de la plus grosse, est un bonus de la même release (making-of, clip,
# échantillon) : elle ne retient pas le torrent.
_BONUS_RATIO = 4
_CORBEILLE_PIECE = 1 << 24
# Lignes de détail au plus par sorte, dans le journal.
_CORBEILLE_LOG_MAX = 8
# Au-delà, un passage au repos qui voit autant de torrents sans plus aucune vidéo
# soupçonne un disque démonté, et n'en met aucun en corbeille.
_PERDUS_MAX = 20


def _bencode(x: Any) -> bytes:
    """Encode en bencode : entiers, octets, chaînes UTF-8, listes, dictionnaires à clés triées."""
    if isinstance(x, bool):
        raise TypeError("bool")
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, str):
        return _bencode(x.encode("utf-8"))
    if isinstance(x, list):
        return b"l" + b"".join(_bencode(v) for v in x) + b"e"
    if isinstance(x, dict):
        paires = sorted(((k.encode("utf-8") if isinstance(k, str) else k), v) for k, v in x.items())
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in paires) + b"e"
    raise TypeError(type(x).__name__)


def _trash_torrent(racine: str, fichiers: list[str]) -> tuple[bytes, str]:
    """
    Le .torrent d'un torrent de corbeille : ces fichiers, sous `racine`, sans lire
    leurs données. Retourne (contenu du .torrent, infohash v1).

    Le dossier entre dans l'infohash (champ `source`). Deux dossiers jumeaux, la
    même release sous deux trackers de cross-seeds, ont le même nom et les mêmes
    fichiers : sans lui, ils donneraient le même torrent, et qBittorrent refuserait
    le second.
    """
    nom = os.path.basename(racine)
    if fichiers == [racine] and not os.path.isdir(racine):
        total = os.path.getsize(racine)
        info: dict[str, Any] = {"name": nom, "length": total}
    else:
        liste = [{"length": os.path.getsize(f), "path": os.path.relpath(f, racine).split(os.sep)}
                 for f in sorted(fichiers)]
        total = sum(e["length"] for e in liste)
        info = {"name": nom, "files": liste}
    pieces = max(1, -(-total // _CORBEILLE_PIECE))
    dossier = hashlib.sha1(os.fsencode(racine)).hexdigest()[:16]
    info.update({"piece length": _CORBEILLE_PIECE, "pieces": b"\0" * 20 * pieces,
                 "private": 1, "source": f"cleanup-linker {dossier}"})
    return _bencode({"info": info, "created by": "cleanup-linker"}), hashlib.sha1(_bencode(info)).hexdigest()


def _same_inode(chemin: str, inode: int) -> bool:
    try:
        return os.lstat(chemin).st_ino == inode
    except OSError:
        return False


def _under(chemin: str, dossiers: set[str]) -> bool:
    return any(chemin == d or chemin.startswith(d + "/") for d in dossiers)


def _index_names(conn: sqlite3.Connection, inodes: set[int]) -> dict[int, set[str]]:
    """Tous les noms que l'index connaît pour ces inodes."""
    noms: dict[int, set[str]] = {}
    liste = sorted(inodes)
    for i in range(0, len(liste), _SQL_CHUNK):
        lot = liste[i:i + _SQL_CHUNK]
        for r in conn.execute(f"SELECT DISTINCT inode, path FROM files WHERE stale = 0 AND inode IN "
                              f"({','.join('?' * len(lot))})", lot):
            noms.setdefault(r["inode"], set()).add(r["path"])
    return noms


def _jellyfin_libraries() -> set[str] | None:
    """Dossiers que lisent les bibliothèques Jellyfin, en chemins locaux. None si Jellyfin ne répond pas."""
    if not jellyfin_enabled():
        return set()
    try:
        r = requests.get(f"{JELLYFIN_URL}/Library/VirtualFolders", timeout=30,
                         headers={"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'})
        r.raise_for_status()
        return {map_jellyfin_path(p).rstrip("/") for b in r.json() or [] for p in b.get("Locations") or []}
    except Exception as e:
        log.warning("  Corbeille globale : bibliothèques Jellyfin illisibles (%s)", e)
        return None


def _trash_group(nom: str, dossiers: set[str]) -> str | None:
    """
    Le dossier de release d'un nom : le premier niveau sous son dossier de
    téléchargement, ou sous le tracker dans cross-seeds. Le fichier lui-même s'il
    est posé directement dans ce dossier. None hors des dossiers de téléchargement.
    """
    base = max((d for d in dossiers if nom.startswith(d + "/")), key=len, default=None)
    if base is None:
        return None
    morceaux = os.path.relpath(nom, base).split(os.sep)
    niveaux = 2 if base == _CROSSSEEDS_DIR else 1
    if len(morceaux) <= niveaux:
        return nom
    return os.path.join(base, *morceaux[:niveaux])


def _tags(t: dict[str, Any]) -> set[str]:
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


class _QbitVue:
    """
    qBittorrent lu une fois pour une décision : torrents, dossiers de téléchargement,
    et listes de fichiers, demandées au besoin.
    """

    def __init__(self, s: requests.Session) -> None:
        self.s = s
        self.torrents = {t["hash"].lower(): t for t in qbit_get_torrents(s)}
        r = s.get(f"{QBIT_URL}/api/v2/torrents/categories", timeout=10)
        r.raise_for_status()
        categories = {n: (i.get("savePath") or "").rstrip("/") for n, i in (r.json() or {}).items()}
        r = s.get(f"{QBIT_URL}/api/v2/app/defaultSavePath", timeout=10)
        r.raise_for_status()
        defaut = r.text.strip().rstrip("/")
        self.dossiers = {d for d in categories.values() if d} | {defaut, _CROSSSEEDS_DIR}
        self.dossier_corbeille = categories.get(TARGET_CAT) or f"{defaut}/{TARGET_CAT}"
        self.racines: dict[str, list[str]] = {}
        for h, t in self.torrents.items():
            self.racines.setdefault(torrent_root(t), []).append(h)
        self._listes: dict[str, set[str]] = {}
        self._tenants: dict[str, set[str]] = {}

    def categorie(self, h: str) -> str:
        return self.torrents[h].get("category") or ""

    def fichiers_de(self, h: str) -> set[str]:
        if h not in self._listes:
            rep = self.s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": h}, timeout=30)
            rep.raise_for_status()
            base = (self.torrents[h].get("save_path") or "").rstrip("/")
            self._listes[h] = {os.path.join(base, f.get("name") or "") for f in rep.json() or []}
        return self._listes[h]

    def tenu_par(self, nom: str) -> set[str]:
        """Les torrents qui listent ce fichier, d'après leur liste de fichiers."""
        if nom not in self._tenants:
            out: set[str] = set()
            cur = nom
            while True:
                for h in self.racines.get(cur, []):
                    if nom in self.fichiers_de(h):
                        out.add(h)
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
            self._tenants[nom] = out
        return self._tenants[nom]

    def corbeilles_de(self, racine: str) -> list[str]:
        """
        Les torrents de corbeille déjà faits pour ce dossier, restés sur place. Celui qui ne
        liste qu'un fichier en est aussi : qBittorrent lui donne pour racine ce fichier, pas
        le dossier (content_path). Sans lui, un upgrade épisode par épisode laissait un
        torrent de corbeille par épisode (Orb : 25 pour un dossier, le 21 décembre 2026).
        """
        return sorted(h for r, hs in self.racines.items() if _under(r, {racine}) for h in hs
                      if self.categorie(h) == TARGET_CAT and _CORBEILLE_TAG in _tags(self.torrents[h]))


def _plan_vide(chemins: list[str]) -> dict[str, Any]:
    return {"chemins": chemins, "touches": 0, "octets": 0, "torrents": [], "corbeilles": [],
            "restent": [], "gardes": {}, "deja": 0, "liberes": 0, "refus": ""}


def _video_retient(st: os.stat_result, presents: set[str], lues: set[str] | None, plus_gros: int) -> bool:
    """
    Une vidéo retient son torrent si elle a un lien que l'index ne connaît pas, un nom
    dans /data/Media, ou un nom lu par Jellyfin qui n'est pas un petit bonus.
    """
    # Sans réponse de Jellyfin, chaque nom d'un dossier de téléchargement compte
    # comme visible : seul un petit bonus ne retient alors pas le torrent.
    visible = any(_under(n, lues) for n in presents) if lues is not None else bool(presents)
    return (st.st_nlink > len(presents) or any(n.startswith("/data/Media/") for n in presents)
            or (visible and st.st_size * _BONUS_RATIO >= plus_gros))


def _trash_plan(chemins: list[str], s: requests.Session, lues: set[str] | None) -> dict[str, Any]:
    """
    Ce que la corbeille globale ferait pour ces chemins supprimés. Ne change rien.
    `lues` : dossiers lus par Jellyfin, None s'il n'a pas répondu (on garde alors
    tout torrent dont une autre vidéo pourrait être visible).
    """
    plan = _plan_vide(chemins)
    for c in chemins:
        if len(c.rstrip("/").split("/")) < _MIN_ROOT_DEPTH:
            plan["refus"] = f"chemin trop haut pour un seul titre : {c}"
            return plan

    # 1. Les fichiers touchés, et tous les noms que l'index leur connaît.
    ici: dict[int, set[str]] = {}
    with _db_lock:
        with get_db() as conn:
            for c in chemins:
                c = c.rstrip("/")
                for r in conn.execute("SELECT DISTINCT inode, path FROM files WHERE stale = 0 AND (path = ? OR path LIKE ?)",
                                      (c, c + "/%")):
                    if r["path"] == c or r["path"].startswith(c + "/"):
                        ici.setdefault(r["inode"], set()).add(r["path"])
            connus = _index_names(conn, set(ici))
    plan["touches"] = len(ici)
    if not ici:
        plan["refus"] = "aucun fichier connu de l'index sous ce chemin"
        return plan

    # 2. qBittorrent, lu maintenant : torrents, dossiers de téléchargement, listes de fichiers.
    vue = _QbitVue(s)
    plan["dossier_corbeille"] = vue.dossier_corbeille

    # 3. Le verdict de chaque fichier touché.
    jetes: set[int] = set()
    gardes: dict[int, str] = {}
    presents_de: dict[int, set[str]] = {}
    orphelins: set[str] = set()
    candidats: set[str] = set()
    for i, noms_ici in ici.items():
        presents = {n for n in connus.get(i, set()) | noms_ici if _same_inode(n, i)}
        if not presents:
            continue  # plus aucun nom sur le disque : il n'y a plus rien à jeter
        st = os.lstat(next(iter(presents)))
        plan["octets"] += st.st_size
        presents_de[i] = presents
        reste = presents - noms_ici
        if st.st_nlink > len(presents):
            gardes[i] = "un nom que l'index ne connaît pas (collection, autre dossier)"
        elif any(n.startswith("/data/Media/") for n in reste):
            gardes[i] = "un autre nom dans /data/Media"
        else:
            jetes.add(i)
            for n in reste:
                tenants = vue.tenu_par(n)
                if tenants:
                    candidats |= tenants
                else:
                    orphelins.add(n)
    for raison in gardes.values():
        plan["gardes"][raison] = plan["gardes"].get(raison, 0) + 1

    # 4. Un torrent part si aucune de ses autres vidéos ne sert encore.
    partent: set[str] = set()
    a_juger: dict[str, list[tuple[str, os.stat_result]]] = {}
    for h in sorted(candidats):
        t = vue.torrents[h]
        categorie = vue.categorie(h)
        if categorie == TARGET_CAT:
            plan["deja"] += 1
            continue
        if not categorie:
            plan["restent"].append({"hash": h, "name": t.get("name"), "raison": "sans catégorie : jamais touché"})
            continue
        a_juger[h] = _videos_de(vue, h)
    autres = {st.st_ino for fs in a_juger.values() for _, st in fs} - set(ici)
    if autres:
        with _db_lock:
            with get_db() as conn:
                noms_autres = _index_names(conn, autres)
    else:
        noms_autres = {}
    for h, fichiers in a_juger.items():
        plus_gros = max((st.st_size for _, st in fichiers), default=0)
        encore = ""
        for p, st in fichiers:
            j = st.st_ino
            if j in jetes:
                continue
            if j in gardes:
                encore = p
                break
            presents = {n for n in noms_autres.get(j, set()) if _same_inode(n, j)}
            if _video_retient(st, presents, lues, plus_gros):
                encore = p
                break
        t = vue.torrents[h]
        if encore:
            plan["restent"].append({"hash": h, "name": t.get("name"),
                                    "raison": f"une autre de ses vidéos sert encore : {encore}"})
        else:
            partent.add(h)
            plan["torrents"].append({"hash": h, "name": t.get("name"), "category": t.get("category")})

    _trash_finish(plan, vue, lues, orphelins, jetes, presents_de, ici, partent, a_juger, noms_autres)
    return plan


def _videos_de(vue: _QbitVue, h: str) -> list[tuple[str, os.stat_result]]:
    """Les vidéos qu'un torrent liste et qui sont sur le disque."""
    out = []
    for p in sorted(vue.fichiers_de(h)):
        if os.path.splitext(p)[1].lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            out.append((p, os.lstat(p)))
        except OSError:
            continue
    return out


def _trash_finish(plan: dict[str, Any], vue: _QbitVue, lues: set[str] | None, orphelins: set[str],
                  jetes: set[int], presents_de: dict[int, set[str]], supprimes: dict[int, set[str]],
                  partent: set[str], a_juger: dict[str, list[tuple[str, os.stat_result]]],
                  noms_autres: dict[int, set[str]]) -> None:
    """
    Fin commune du geste et du passage au repos : les noms sans torrent réunis par
    dossier, puis ce que vider la corbeille libérerait. `supprimes` : les noms que le
    geste vient de retirer, par fichier (aucun au repos).
    """
    partiront = partent | {h for h in vue.torrents if vue.categorie(h) == TARGET_CAT}

    # 5. Les noms sans torrent, réunis par dossier de release dans un torrent de corbeille.
    groupes: dict[str, list[str]] = {}
    hors: list[str] = []
    corbeille = vue.dossier_corbeille
    for n in orphelins:
        g = _trash_group(n, vue.dossiers)
        # Jamais un dossier de téléchargement entier, ni le dossier de la corbeille.
        if g is None or g in vue.dossiers or _under(n, {corbeille}) or _under(corbeille, {g}):
            hors.append(n)
        else:
            groupes.setdefault(g, []).append(n)
    listes_corbeille: set[str] = set()
    for g, noms in sorted(groupes.items()):
        # Un upgrade arrive épisode par épisode : le torrent de corbeille déjà fait pour ce
        # dossier est repris dans le nouveau, qui le remplace. Un seul par dossier.
        anciens = vue.corbeilles_de(g)
        # Même règle que pour les nouveaux : un fichier qu'un autre torrent liste n'est pas repris.
        deja = {p for h in anciens for p in vue.fichiers_de(h)
                if os.path.isfile(p) and not os.path.islink(p) and vue.tenu_par(p) <= set(anciens)}
        autres_videos: list[str] = []
        if os.path.isdir(g):
            tous = sorted(os.path.join(d, f) for d, _, fs in os.walk(g) for f in fs)
            # Une vidéo qui part avec son torrent, ou déjà en corbeille, ne retient pas le dossier.
            autres_videos = [p for p in tous if os.path.splitext(p)[1].lower() in VIDEO_EXTENSIONS
                             and p not in noms and not (vue.tenu_par(p) and vue.tenu_par(p) <= partiront)]
            # Un dossier qui ne garde aucune autre vidéo part entier, petits fichiers compris.
            fichiers = sorted(noms) if autres_videos else [p for p in tous if os.path.isfile(p) and not os.path.islink(p)]
            # Un fichier qu'un torrent liste n'entre jamais dans un torrent de corbeille.
            fichiers = [p for p in fichiers if p in noms or not vue.tenu_par(p)]
        else:
            fichiers = [g]
        fichiers = sorted(set(fichiers) | deja)
        # Le nom dit quand le dossier garde d'autres vidéos : elles ne partent pas.
        nom = _CORBEILLE_PREFIXE + os.path.basename(g)
        if autres_videos:
            dedans = sum(1 for p in fichiers if os.path.splitext(p)[1].lower() in VIDEO_EXTENSIONS)
            nom += f" ({dedans} vidéo(s) sur {dedans + len(autres_videos)})"
        listes_corbeille.update(fichiers)
        plan["corbeilles"].append({
            "racine": g, "nom": nom, "fichiers": fichiers, "videos": len(noms), "fusion": len(deja),
            "autres": len(fichiers) - len(noms) - len(deja), "remplace": anciens,
            "visible": lues is not None and _under(g, lues),
        })
    if hors:
        plan["restent"].append({"hash": "", "name": f"{len(hors)} nom(s) sans torrent",
                                "raison": f"hors des dossiers de téléchargement, ex. {sorted(hors)[0]}"})

    # 6. Ce que vider la corbeille libérerait : chaque fichier jeté dont plus aucun nom ne reste.
    for i in jetes:
        presents = presents_de[i]
        st = os.lstat(next(iter(presents)))
        if st.st_nlink == len(presents) and all(
                n in supprimes.get(i, ()) or n in listes_corbeille or vue.tenu_par(n) & partiront for n in presents):
            plan["liberes"] += st.st_size
    # Les bonus d'un torrent qui part : libérés aussi, s'ils n'ont pas d'autre nom.
    bonus_vus: set[int] = set()
    for h in partent:
        for _, st in a_juger.get(h, []):
            j = st.st_ino
            if j in jetes or j in supprimes or j in bonus_vus:
                continue
            presents = {n for n in noms_autres.get(j, set()) if _same_inode(n, j)}
            if presents and st.st_nlink == len(presents) and all(vue.tenu_par(n) & partiront for n in presents):
                plan["liberes"] += st.st_size
                bonus_vus.add(j)
    if lues is None:
        plan["jellyfin"] = "injoignable : toute vidéo d'un dossier de téléchargement a compté comme visible"


def _rest_plan(s: requests.Session, lues: set[str], en_file: set[str], geres: set[str]) -> dict[str, Any]:
    """
    La corbeille globale au repos, sans geste : ce que /cleanup mettrait en corbeille.
    Ne change rien.

    Un fichier ne sert plus s'il n'a ni nom dans /data/Media, ni lien que l'index ne
    connaît pas, ni nom lu par Jellyfin, et n'a pas bougé depuis CLEANUP_GRACE_HOURS.
    Un torrent part si aucune de ses vidéos ne le retient, comme au geste. Seuls ceux
    qu'un *arr a pris (`geres`) et les cross-seeds sont regardés, jamais un ajout à la
    main, et un téléchargement encore dans la file d'un *arr (`en_file`) attend.
    Les noms sans torrent d'un fichier qui ne sert plus vont dans un torrent de
    corbeille, sauf si un torrent qui reste tient encore ce fichier : rien ne se
    libérerait, ils attendent que ce torrent parte.
    Un torrent qui listait des vidéos et n'en a plus aucune sur le disque
    (`missingFiles`) part aussi, même ajouté à la main : il ne peut plus seeder et il
    n'y a plus rien à protéger. Pas si son dossier manque (disque démonté), ni si
    plus de _PERDUS_MAX sont dans ce cas à la fois.
    """
    plan = _plan_vide([])
    plan["repos"] = True
    limite = time.time() - CLEANUP_GRACE_HOURS * 3600

    # 1. Les noms de l'index qui existent encore, par fichier.
    with _db_lock:
        with get_db() as conn:
            lignes = conn.execute("SELECT DISTINCT inode, path FROM files WHERE stale = 0").fetchall()
    connus: dict[int, set[str]] = {}
    for r in lignes:
        connus.setdefault(r["inode"], set()).add(r["path"])
    presents_de: dict[int, set[str]] = {}
    etat: dict[int, os.stat_result] = {}
    for i, noms in connus.items():
        for n in noms:
            try:
                st = os.lstat(n)
            except OSError:
                continue
            if st.st_ino == i:
                presents_de.setdefault(i, set()).add(n)
                etat[i] = st

    def sert(i: int) -> bool:
        p, st = presents_de[i], etat[i]
        return (st.st_nlink > len(p) or any(n.startswith("/data/Media/") for n in p)
                or any(_under(n, lues) for n in p) or st.st_ctime > limite)

    vue = _QbitVue(s)
    plan["dossier_corbeille"] = vue.dossier_corbeille

    # 2. Les torrents qu'aucune vidéo ne retient plus.
    partent: set[str] = set()
    a_juger: dict[str, list[tuple[str, os.stat_result]]] = {}
    perdus: list[str] = []
    for h in sorted(vue.torrents):
        t = vue.torrents[h]
        categorie = vue.categorie(h)
        if not categorie or categorie == TARGET_CAT:
            continue
        cross = _under(torrent_root(t), {_CROSSSEEDS_DIR})
        disparu = t.get("state") == "missingFiles"
        # Un ajout à la main n'est jamais touché au repos, sauf s'il n'a plus rien : la garde
        # est plus bas, une fois ses vidéos lues. Celle-ci évite seulement de lire sa liste.
        if h not in geres and not cross and not disparu:
            continue
        fichiers = _videos_de(vue, h)
        if not fichiers:
            # Plus aucune de ses vidéos sur le disque : rien ne le retient, il ne peut plus
            # seeder. Un torrent sans vidéo (musique, livres) n'est pas regardé.
            if (disparu and h not in en_file and os.path.isdir(t.get("save_path") or "")
                    and any(os.path.splitext(p)[1].lower() in VIDEO_EXTENSIONS for p in vue.fichiers_de(h))):
                perdus.append(h)
            continue
        if h not in geres and not cross:
            continue  # il garde des vidéos : un ajout à la main reste hors de portée
        plus_gros = max(st.st_size for _, st in fichiers)
        if any(_video_retient(st, presents_de.get(st.st_ino, set()), lues, plus_gros) for _, st in fichiers):
            continue
        quand = t.get("completion_on") or 0
        if quand <= 0:
            quand = t.get("added_on") or 0
        attente = ""
        if h in en_file:
            attente = "encore dans la file d'un *arr"
        elif quand > limite:
            attente = f"fini depuis moins de {CLEANUP_GRACE_HOURS} h"
        elif (t.get("progress") or 0) < 1 and not cross:
            attente = "téléchargement pas fini"
        elif any(st.st_ctime > limite for _, st in fichiers):
            attente = f"liens changés depuis moins de {CLEANUP_GRACE_HOURS} h"
        if attente:
            plan["restent"].append({"hash": h, "name": t.get("name"), "raison": attente})
            continue
        partent.add(h)
        a_juger[h] = fichiers
        plan["torrents"].append({"hash": h, "name": t.get("name"), "category": categorie})
    if len(perdus) > _PERDUS_MAX:
        plan["restent"].append({"hash": "", "name": f"{len(perdus)} torrent(s) sans plus aucune vidéo",
                                "raison": f"plus de {_PERDUS_MAX} à la fois : un disque démonté ? aucun ne part"})
    else:
        for h in perdus:
            partent.add(h)
            plan["torrents"].append({"hash": h, "name": vue.torrents[h].get("name"), "category": vue.categorie(h),
                                     "note": "ses vidéos ont disparu du disque"})

    # 3. Les fichiers qui ne servent plus et que ce passage libère : leurs noms sans
    #    torrent partent si chaque nom tenu l'est par un torrent qui part ou déjà en corbeille.
    partiront = partent | {h for h in vue.torrents if vue.categorie(h) == TARGET_CAT}
    jetes: set[int] = set()
    orphelins: set[str] = set()
    attendent = 0
    for i in sorted(presents_de):
        if sert(i):
            continue
        presents = presents_de[i]
        tenants = {h for n in presents for h in vue.tenu_par(n)}
        libres = {n for n in presents if not vue.tenu_par(n)}
        if not libres and not tenants & partent:
            continue  # rien de neuf : déjà en corbeille
        if tenants - partiront:
            attendent += len(libres)
            continue
        jetes.add(i)
        orphelins |= libres
        plan["octets"] += etat[i].st_size
    plan["touches"] = len(jetes)
    if attendent:
        plan["restent"].append({"hash": "", "name": f"{attendent} nom(s) sans torrent",
                                "raison": "un torrent qui sert encore tient leurs fichiers : rien ne se libérerait"})

    autres = {st.st_ino for fs in a_juger.values() for _, st in fs} - jetes
    noms_autres = {j: connus.get(j, set()) for j in autres}
    _trash_finish(plan, vue, lues, orphelins, jetes, presents_de, {}, partent, a_juger, noms_autres)
    return plan


def _qbit_has(s: requests.Session, h: str) -> bool:
    """qBittorrent a-t-il ce torrent ?"""
    rep = s.get(f"{QBIT_URL}/api/v2/torrents/info", params={"hashes": h}, timeout=10)
    rep.raise_for_status()
    return bool(rep.json())


def _trash_apply(plan: dict[str, Any], s: requests.Session, source: str) -> dict[str, int]:
    """
    Exécute le plan : torrents en corbeille, torrents de corbeille ajoutés. Rien n'est
    supprimé. Ce qui est fait est compté au fur et à mesure dans plan["faits"] : après
    une erreur, l'appelant sait ce qui a déjà changé.
    """
    faits = plan["faits"] = {"torrents": 0, "corbeilles": 0}
    lot = {t["hash"] for t in plan["torrents"]}
    if lot:
        # Comme ailleurs : un torrent dont le dossier est aussi celui d'un torrent hors du
        # lot reste en place, sinon ATM emporterait les fichiers de l'autre.
        partages = _shared_content(lot, qbit_get_torrents(s))
        bouger = [t for t in plan["torrents"] if t["hash"] not in partages]
        for t in plan["torrents"]:
            if t["hash"] in partages:
                t["garde"] = "dossier partagé avec un autre torrent"
        if bouger:
            r = s.post(f"{QBIT_URL}/api/v2/torrents/setCategory", timeout=10,
                       data={"hashes": "|".join(t["hash"] for t in bouger), "category": TARGET_CAT})
            r.raise_for_status()
            for t in bouger:
                log_move(t["hash"], t.get("name") or "", t.get("category") or "", source)
            faits["torrents"] = len(bouger)
    # Les places déjà prises par un torrent : un torrent de corbeille n'y est jamais déplacé.
    occupees = {torrent_root(t) for t in qbit_get_torrents(s)} if plan["corbeilles"] else set()
    for c in plan["corbeilles"]:
        nom = c["nom"]
        try:
            contenu, h = _trash_torrent(c["racine"], c["fichiers"])
        except OSError as e:
            # Un fichier disparu depuis le plan : ce torrent-là n'est pas fait, les autres si.
            log.error("  ⚠ Corbeille globale : torrent de corbeille %s impossible à faire (%s)", nom, e)
            continue
        # Le dossier est dans l'infohash : un torrent déjà là sous ce hash est celui de ce
        # dossier, avec ces fichiers, fait par un passage précédent. Il n'est pas recompté.
        if _qbit_has(s, h):
            log.info("      = torrent de corbeille %s déjà dans qBittorrent", nom)
            continue
        data = {"category": TARGET_CAT, "tags": _CORBEILLE_TAG, "rename": nom, "savepath": os.path.dirname(c["racine"]),
                "autoTMM": "false", "skip_checking": "true", "stopped": "true", "paused": "true", "contentLayout": "Original"}
        r = s.post(f"{QBIT_URL}/api/v2/torrents/add", data=data, timeout=30,
                   files={"torrents": (f"{h}.torrent", contenu, "application/x-bittorrent")})
        # qBittorrent 5 répond 409 quand il n'ajoute rien, 415 à un .torrent invalide :
        # ce torrent-là n'est pas fait, les suivants le sont quand même.
        if 400 <= r.status_code < 500:
            log.error("  ⚠ Corbeille globale : qBittorrent refuse le torrent de corbeille %s (HTTP %d : %s)",
                      nom, r.status_code, (r.text or "").strip()[:200])
            continue
        r.raise_for_status()
        present = False
        for _ in range(10):
            if _qbit_has(s, h):
                present = True
                break
            time.sleep(1)
        if not present:
            log.error("  ⚠ Corbeille globale : qBittorrent n'a pas ajouté le torrent de corbeille %s", nom)
            continue
        c["hash"] = h
        log_move(h, nom, "", source)
        faits["corbeilles"] += 1
        # Le torrent de corbeille qu'il reprend est retiré, sans ses fichiers : ils sont
        # tous listés par le nouveau, qui est déjà là.
        anciens = [x for x in c.get("remplace") or [] if x != h]
        if anciens:
            r = s.post(f"{QBIT_URL}/api/v2/torrents/delete", timeout=10,
                       data={"hashes": "|".join(anciens), "deleteFiles": "false"})
            r.raise_for_status()
            for x in anciens:
                log.info("      ↻ torrent de corbeille %s repris dans %s, retiré sans ses fichiers", x[:8], nom)
        # Un nom lu par Jellyfin sort du dossier lu, comme le ferait ATM pour un torrent :
        # le titre disparaît de la bibliothèque. Pas si un autre torrent occupe la même place,
        # ni si la place dans la corbeille est déjà prise, par un jumeau déplacé juste avant
        # ou par un dossier resté sur le disque : les deux se mêleraient.
        if c["visible"]:
            cible = os.path.join(plan["dossier_corbeille"], os.path.basename(c["racine"]))
            if c["racine"] in occupees:
                log.info("      ↷ %s reste à sa place, encore lu par Jellyfin : un autre torrent a ce dossier", nom)
            elif cible in occupees or os.path.lexists(cible):
                log.info("      ↷ %s reste à sa place, encore lu par Jellyfin : %s est déjà pris", nom, cible)
            else:
                r = s.post(f"{QBIT_URL}/api/v2/torrents/setLocation", timeout=30,
                           data={"hashes": h, "location": plan["dossier_corbeille"]})
                r.raise_for_status()
                occupees.add(cible)
    return faits


def _trash_summary(plan: dict[str, Any]) -> str:
    if plan["refus"]:
        return f"rien à faire : {plan['refus']}"
    noms = sum(c["videos"] for c in plan["corbeilles"])
    repos = plan.get("repos")
    morceaux = [f"{plan['touches']} fichier(s) " + ("ne servent plus" if repos else "touché(s)")
                + f" ({plan['octets'] / 1e9:.1f} Go)",
                f"{len(plan['torrents'])} torrent(s) en corbeille"]
    if plan["corbeilles"]:
        morceaux.append(f"{len(plan['corbeilles'])} torrent(s) de corbeille pour {noms} nom(s) sans torrent")
    if plan["deja"]:
        morceaux.append(f"{plan['deja']} déjà en corbeille")
    if plan["restent"]:
        morceaux.append(f"{len(plan['restent'])} " + ("en attente" if repos else "torrent(s) restent"))
    if plan["gardes"]:
        morceaux.append(f"{sum(plan['gardes'].values())} fichier(s) gardés")
    # Ce que le vidage libère peut dépasser les fichiers touchés : un torrent qui part
    # emporte aussi ses autres vidéos et ses bonus.
    resume = ", ".join(morceaux) + f" ; {plan['liberes'] / 1e9:.1f} Go libérés au vidage"
    if plan.get("jellyfin"):
        resume += f" (Jellyfin {plan['jellyfin']})"
    return resume


def _corbeille_record(source: str, motif: str, chemins: list[str], dry_run: bool,
                      resume: str, plan: dict[str, Any] | None) -> int:
    decision = None
    if plan is not None:
        decision = json.dumps({
            "torrents": [{"name": t.get("name"), "category": t.get("category"), "garde": t.get("garde"),
                          "note": t.get("note")} for t in plan.get("torrents", [])],
            "corbeilles": [{"racine": c["racine"], "nom": c.get("nom"), "videos": c["videos"], "autres": c["autres"],
                            "fusion": c.get("fusion", 0),
                            "fichiers": [os.path.relpath(f, c["racine"]) if f != c["racine"] else os.path.basename(f)
                                         for f in c["fichiers"]][:200]} for c in plan.get("corbeilles", [])],
            "restent": [{"name": t.get("name"), "raison": t.get("raison")} for t in plan.get("restent", [])],
            "gardes": plan.get("gardes", {}),
            "liberes": plan.get("liberes", 0),
            "octets": plan.get("octets", 0),
        }, ensure_ascii=False)
    with _db_lock:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO corbeille_log (source, motif, chemin, dry_run, resume, decision) VALUES (?, ?, ?, ?, ?, ?)",
                (source, motif, " | ".join(chemins)[:1000], int(dry_run), resume, decision),
            )
            return int(cur.lastrowid)


def global_trash(chemins: list[str], source: str, motif: str, dry_run: bool,
                 fichiers_gardes: bool = False) -> dict[str, Any]:
    """
    La corbeille globale pour des chemins de la bibliothèque qui viennent d'être
    supprimés ou remplacés. `fichiers_gardes` : l'*arr a retiré sa fiche sans
    supprimer les fichiers (case décochée), rien ne part. En simulation, rien ne
    change : la décision est journalisée et tracée dans corbeille_log.
    """
    etiquette = "[SIMULATION] " if dry_run else ""
    if fichiers_gardes:
        resume = "fichiers gardés (case décochée) : rien ne part en corbeille"
        log.info("  %s🗑 Corbeille globale (%s) : %s", etiquette, motif, resume)
        return {"id": _corbeille_record(source, motif, chemins, dry_run, resume, None), "resume": resume}
    plan = None
    try:
        lues = _jellyfin_libraries()
        with qbit_session() as s:
            plan = _trash_plan(chemins, s, lues)
            faits = _trash_apply(plan, s, source) if not dry_run and not plan["refus"] else {}
    except Exception as e:
        return _trash_failure(e, plan, source, motif, chemins, dry_run)
    return _trash_report(plan, source, motif, chemins, dry_run, faits)


def _trash_failure(e: Exception, plan: dict[str, Any] | None, source: str, motif: str,
                   chemins: list[str], dry_run: bool) -> dict[str, Any]:
    """
    Une erreur de la corbeille globale, journalisée avec ce qui a déjà changé : une
    erreur au milieu du geste laisse des torrents en corbeille, qu'il faut savoir.
    """
    etiquette = "[SIMULATION] " if dry_run else ""
    faits = (plan or {}).get("faits") or {}
    fait = []
    if faits.get("torrents"):
        fait.append(f"{faits['torrents']} torrent(s) mis en corbeille")
    if faits.get("corbeilles"):
        fait.append(f"{faits['corbeilles']} torrent(s) de corbeille ajouté(s)")
    resume = f"erreur après {' et '.join(fait)} : {e}" if fait else f"erreur, rien n'a été fait : {e}"
    log.error("  ⚠ %sCorbeille globale (%s) : %s", etiquette, motif, resume)
    rid = _corbeille_record(source, motif, chemins, dry_run, resume, plan)
    return {"id": rid, "resume": resume, "error": str(e), "moved": sum(faits.values())}


def _trash_report(plan: dict[str, Any], source: str, motif: str, chemins: list[str], dry_run: bool,
                  faits: dict[str, int]) -> dict[str, Any]:
    """Journalise une décision de la corbeille globale et la trace dans corbeille_log."""
    etiquette = "[SIMULATION] " if dry_run else ""
    resume = _trash_summary(plan)
    log.info("  %s🗑 Corbeille globale (%s) : %s", etiquette, motif, resume)
    for t in plan["torrents"][:_CORBEILLE_LOG_MAX]:
        log.info("      → torrent en corbeille : [%s] %s%s%s", t.get("category"), t.get("name"),
                 f" ({t['note']})" if t.get("note") else "",
                 f" (laissé en place : {t['garde']})" if t.get("garde") else "")
    for c in plan["corbeilles"][:_CORBEILLE_LOG_MAX]:
        log.info("      → torrent de corbeille : %s, %d vidéo(s)%s%s", c["nom"], c["videos"],
                 f" et {c['autres']} autre(s) fichier(s)" if c["autres"] else "",
                 f", plus les {c['fusion']} fichier(s) du torrent de corbeille qu'il remplace" if c.get("fusion") else "")
    for t in plan["restent"][:_CORBEILLE_LOG_MAX]:
        log.info("      → %s : %s : %s", "attend" if plan.get("repos") else "reste", t.get("name"), t.get("raison"))
    for raison, n in plan["gardes"].items():
        log.info("      → gardé : %d fichier(s), %s", n, raison)
    rid = _corbeille_record(source, motif, chemins, dry_run, resume, plan)
    return {"id": rid, "resume": resume, "plan": plan,
            "moved": (faits.get("torrents", 0) + faits.get("corbeilles", 0)) if faits else 0}


def rest_trash(dry_run: bool, en_file: set[str]) -> dict[str, Any]:
    """
    La corbeille globale au repos, pour /cleanup. Sans réponse de Jellyfin, rien :
    on ne saurait pas ce qu'il montre. En simulation, rien ne change.
    """
    etiquette = "[SIMULATION] " if dry_run else ""
    motif = "cleanup"
    plan = None
    try:
        lues = _jellyfin_libraries()
        if lues is None:
            resume = "rien à faire : Jellyfin ne répond pas, on ne sait pas ce qu'il montre"
            log.info("  %s🗑 Corbeille globale (%s) : %s", etiquette, motif, resume)
            return {"id": _corbeille_record("cleanup", motif, [], dry_run, resume, None), "resume": resume}
        with _db_lock:
            with get_db() as conn:
                geres = {r[0].lower() for r in conn.execute("SELECT torrent_hash FROM arr_managed") if r[0]}
        with qbit_session() as s:
            plan = _rest_plan(s, lues, en_file, geres)
            faits = _trash_apply(plan, s, "cleanup") if not dry_run else {}
    except Exception as e:
        return _trash_failure(e, plan, "cleanup", motif, [], dry_run)
    return _trash_report(plan, "cleanup", motif, [], dry_run, faits)


def _delete_gesture(chemins: list[str], source: str, motif: str, check_links: bool,
                    deleted_files: bool | None = None, dry_run: bool = False,
                    anciens: list[str] | None = None) -> int:
    """
    Le geste d'une suppression ou d'un upgrade, selon CORBEILLE_GLOBALE. Retourne le
    nombre de torrents déplacés ou ajoutés.

    `chemins` : les chemins réellement supprimés, et eux seuls — la corbeille globale
    traite tout ce qu'ils contiennent comme parti. `anciens` : les chemins que
    l'ancien geste reçoit, s'ils diffèrent (le dossier commun d'une suppression
    Jellyfin). En simulation, la corbeille globale lit l'index avant l'ancien geste,
    qui en retire les fichiers qu'il traite.
    """
    if CORBEILLE_GLOBALE == "active" and not dry_run:
        return int(global_trash(chemins, source, motif, False, deleted_files is False).get("moved") or 0)
    sim = global_trash(chemins, source, motif, True, deleted_files is False) if CORBEILLE_GLOBALE != "off" else None
    n = sum(move_torrents_for_path(c, check_links=check_links, source=source, dry_run=dry_run)
            for c in (anciens or chemins))
    if sim and sim.get("id"):
        with _db_lock:
            with get_db() as conn:
                conn.execute("UPDATE corbeille_log SET ancien = ? WHERE id = ?", (n, sim["id"]))
        log.info("  [SIMULATION] Corbeille globale (%s) : l'ancien geste a déplacé %d torrent(s)", motif, n)
    return n


# ── Validation des payloads webhook ──────────────────────────────────────────


# ── Indexation à l'import ────────────────────────────────────────────────────


def _imported_paths(data: dict[str, Any]) -> list[str]:
    """Chemins des fichiers qu'un event Download de Sonarr/Radarr vient d'importer."""
    files = [data[k] for k in ("episodeFile", "movieFile") if isinstance(data.get(k), dict)]
    files += [f for f in data.get("episodeFiles") or [] if isinstance(f, dict)]
    folder = ((data.get("movie") or {}).get("folderPath") or "").rstrip("/")

    paths: list[str] = []
    for f in files:
        path = f.get("path")
        if not path and folder and f.get("relativePath"):
            path = f"{folder}/{f['relativePath']}"
        if path and path not in paths:
            paths.append(path)
    return paths


def index_import(data: dict[str, Any]) -> int:
    """
    Indexe tout de suite les fichiers d'un import *arr, sans attendre la sync.

    Un fichier importé puis supprimé avant la sync suivante n'avait aucune ligne
    dans `files` : la suppression tombait sur « Chemin non trouvé en DB » et le
    torrent restait dans sa catégorie (5 cas en trois jours sur l'installation de
    référence). L'event donne le chemin importé et le hash du torrent ; l'inode
    relie l'un à l'autre.

    On ne retient que ce que la sync aurait trouvé : un hardlink sous /data/Media
    d'un fichier du torrent. Une copie, qui a son propre inode, n'est pas rattachée.

    Retourne le nombre de lignes écrites. Ne lève jamais : un échec ici ne doit pas
    faire échouer le webhook, et la sync suivante rattrapera.
    """
    download_id = (data.get("downloadId") or "").lower().strip()
    paths = [p for p in _imported_paths(data) if p.startswith("/data/Media/")]
    if not download_id or not paths:
        return 0

    try:
        with qbit_session() as s:
            r = s.get(
                f"{QBIT_URL}/api/v2/torrents/info",
                params={"hashes": download_id},
                timeout=10,
            )
            r.raise_for_status()
            infos = r.json()
        if not infos:
            log.info("  Import non indexé : torrent %s absent de qBittorrent", download_id[:8])
            return 0
        t = infos[0]

        racine = torrent_root(t)
        if os.path.isfile(racine):
            fichiers = [racine]
        else:
            fichiers = [
                os.path.join(dossier, nom)
                for dossier, _, noms in os.walk(racine)
                for nom in noms
                if os.path.splitext(nom)[1].lower() in VIDEO_EXTENSIONS
            ]
        seed_par_inode: dict[int, str] = {}
        for f in fichiers:
            try:
                seed_par_inode.setdefault(os.lstat(f).st_ino, f)
            except OSError:
                continue

        rows: list[tuple[int, str, str, str, str]] = []
        for path in paths:
            try:
                inode = os.lstat(path).st_ino
            except OSError:
                continue
            seed = seed_par_inode.get(inode)
            if not seed:
                log.info("  Import non indexé : %s n'est pas un hardlink du torrent", path)
                continue
            for p in (path, seed):
                rows.append((inode, p, t["hash"], t.get("name", ""), t.get("category", "")))

        if rows:
            with _db_lock:
                with get_db() as conn:
                    conn.executemany(_UPSERT_FILES, rows)
        return len(rows)
    except Exception as e:
        log.error("  Indexation de l'import impossible, la sync rattrapera : %s", e)
        return 0


# ── Assistant d'import ───────────────────────────────────────────────────────

# Un téléchargement dans cet état n'avancera plus seul : l'*arr a tenté l'import
# et attend une intervention. Ceux en cours de téléchargement ou d'import ne
# sont jamais touchés.
_ASSIST_STATES = {"importBlocked"}
# Un même verdict n'est journalisé qu'une fois par jour, et une action réelle
# n'est jamais rejouée dans ce délai.
_ASSIST_REPEAT = 24 * 3600
# L'*arr émet l'event juste avant de rafraîchir sa file : le passage attend
# qu'elle affiche l'état « importBlocked ». Les events reçus entre-temps se
# regroupent dans ce même passage.
_ASSIST_EVENT_DELAY = 120
# Attente maximale du verrou quand un autre passage tourne déjà.
_ASSIST_LOCK_WAIT = 30
# Sonarr lance une recherche d'indexeur par épisode (EpisodeSearchCommand) :
# au-delà de ce nombre, la recherche est laissée à la main pour ne pas inonder
# les trackers — une saison d'anime TVDB peut compter des centaines d'épisodes.
_ASSIST_MAX_SEARCH = 25
# Sonarr renvoie une ligne de file par épisode : la file est lue par pages.
_ASSIST_QUEUE_PAGE = 1000
# Un échantillon porte « sample » dans son nom ET reste petit : un épisode
# intitulé « Free Sample » compte bien parmi les vidéos à retrouver.
_SAMPLE_RE = re.compile(r"(^|[\W_])samples?([\W_]|$)", re.IGNORECASE)
_SAMPLE_MAX_BYTES = 300 * 1024 * 1024
_assist_started = threading.Event()
_assist_timer_lock = threading.Lock()
_assist_timer: threading.Timer | None = None
# Nom de chaque règle, dans les logs et dans /assist/history : on y lit quelle
# règle a fait quoi.
_REGLES = {1: "débloquer la file", 2: "torrent mal nommé", 4: "pack incomplet", 5: "bonne saison",
           6: "téléchargement mort", 7: "téléchargement inutile"}


# Le contrôle des prises est une partie de la règle 7 : ses lignes de log portent son nom.
_REGLE_PRISES = "règle 7 · contrôle des prises"


def _regle(n: int | str) -> str:
    """Le nom d'une règle dans les logs ; une chaîne est déjà ce nom (_REGLE_PRISES)."""
    return n if isinstance(n, str) else f"règle {n} · {_REGLES[n]}"


def _assist_log(regle: int | str, signe: str, arr: str, titre: str, details: str, dry_run: bool) -> None:
    """Une ligne de log de l'assistant, au nom de la règle qui l'écrit."""
    log.info("  %s%s [%s] [%s] %s : %s", "[SIMULATION] " if dry_run else "", signe, _regle(regle), arr, titre, details)


def _assist_modes() -> str:
    """
    Ce que fait chaque règle avec la configuration actuelle : agir, simuler, ou
    rien. Un réglage secondaire ne vaut que si sa règle agit : la simulation de la
    règle s'étend à lui (mort-nés, identité confirmée, import par titre).
    """
    def mode(simulation: bool) -> str:
        return "en simulation" if simulation else "ACTIVE"
    sonarr = bool(SONARR_URL and SONARR_API_KEY)
    trous_dry = IMPORT_ASSIST_PACK_DRY_RUN or IMPORT_ASSIST_TROUS_DRY_RUN
    trous = (f"{mode(trous_dry)} (séries demandées il y a plus de {_ACCORD_WINDOW_DAYS} jours "
             f"{mode(trous_dry or IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN)}, examen à la fin de la recherche de Sonarr "
             f"{mode(trous_dry or IMPORT_ASSIST_VEILLE_DRY_RUN)}, VO de dernier recours "
             f"{mode(trous_dry or IMPORT_ASSIST_VO_DRY_RUN)})" if SEERR_URL and SEERR_API_KEY
             else "inactives (pas de Seerr)")
    lecture = mode(IMPORT_ASSIST_PACK_DRY_RUN or IMPORT_ASSIST_LECTURE_DRY_RUN)
    sans_tiret = mode(IMPORT_ASSIST_PACK_DRY_RUN or IMPORT_ASSIST_SANS_TIRET_DRY_RUN)
    r4 = (f"{mode(IMPORT_ASSIST_PACK_DRY_RUN)} (saisons trouées {trous}, lecture propre {lecture}, "
          f"titres sans tiret {sans_tiret})"
          if sonarr and PROWLARR_URL and PROWLARR_API_KEY
          else "signale seulement (pas de Prowlarr)" if sonarr else "inactive (pas de Sonarr)")
    r5 = mode(IMPORT_ASSIST_ACCORD_DRY_RUN) if sonarr and SEERR_URL and SEERR_API_KEY else "inactive (Seerr ou Sonarr non configuré)"
    return (f"{_regle(1)} {mode(IMPORT_ASSIST_DRY_RUN)}, {_regle(2)} {mode(IMPORT_ASSIST_NOM_DRY_RUN)} "
            f"(identité confirmée {mode(IMPORT_ASSIST_NOM_DRY_RUN or IMPORT_ASSIST_IDENTITE_DRY_RUN)}, import par titre d'épisode "
            f"{mode(IMPORT_ASSIST_NOM_DRY_RUN or IMPORT_ASSIST_TITRES_DRY_RUN) if sonarr else 'inactif (pas de Sonarr)'}, "
            f"téléchargement illisible {mode(IMPORT_ASSIST_NOM_DRY_RUN or IMPORT_ASSIST_ILLISIBLE_DRY_RUN)}), "
            f"{_regle(4)} {r4}, {_regle(5)} {r5}, {_regle(6)} {mode(IMPORT_ASSIST_MORT_DRY_RUN)} "
            f"(mort-nés après {IMPORT_ASSIST_MORT_JAMAIS_HEURES:g} h {mode(IMPORT_ASSIST_MORT_DRY_RUN or IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN)}), "
            f"{_regle(7)} {mode(IMPORT_ASSIST_INUTILE_DRY_RUN)} (releases piégées {mode(IMPORT_ASSIST_PIEGE_DRY_RUN)}, "
            f"contrôle des prises {mode(_prises_simulees())}, "
            f"langue réelle {mode(_prises_simulees() or IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN)}), "
            f"détrompeur des règles 2, 4, 6 et 7 {mode(IMPORT_ASSIST_DETROMPEUR_DRY_RUN)}"
            + ("" if SEERR_URL and SEERR_API_KEY else " (sans Seerr : année et date de la release seulement)"))


@contextmanager
def _assist_exclusive(attente: float):
    """
    Un seul passage à la fois, entre tous les process : le passage régulier
    tourne dans le maître gunicorn, les events et /assist dans les workers.
    Rend False si le verrou n'est pas libéré dans le délai.
    """
    import fcntl  # POSIX seulement : importé ici pour que le module se charge ailleurs

    fd = os.open(DB_PATH + ".assist.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fin = time.time() + attente
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= fin:
                    yield False
                    return
                time.sleep(1)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _assist_arrs() -> list[tuple[str, str, str]]:
    """(nom, URL, clé) des *arr configurés."""
    return [
        (nom, url, cle)
        for nom, url, cle in (
            ("sonarr", SONARR_URL, SONARR_API_KEY),
            ("radarr", RADARR_URL, RADARR_API_KEY),
        )
        if url and cle
    ]


def _torrent_videos(t: dict[str, Any]) -> list[str] | None:
    """
    Vidéos d'un torrent, échantillons exclus : aucun *arr ne les importe.
    None si ses données sont introuvables sur le disque.
    """
    racine = torrent_root(t)
    if os.path.isfile(racine):
        fichiers = [racine]
    elif os.path.isdir(racine):
        fichiers = [os.path.join(d, n) for d, _, noms in os.walk(racine) for n in noms]
    else:
        return None
    videos: list[str] = []
    for f in fichiers:
        if os.path.splitext(f)[1].lower() not in VIDEO_EXTENSIONS:
            continue
        nom = os.path.basename(f) if f == racine else os.path.relpath(f, racine)
        try:
            petit = os.path.getsize(f) < _SAMPLE_MAX_BYTES
        except OSError:
            petit = False
        if petit and _SAMPLE_RE.search(nom):
            continue
        videos.append(f)
    return videos


def _client_field(clients: list[dict[str, Any]], nom: str, champs: tuple[str, ...]) -> str:
    """Valeur du premier de ces champs renseigné sur le client *arr nommé."""
    for c in clients:
        if c.get("name") != nom:
            continue
        for f in c.get("fields") or []:
            if f.get("name") in champs and f.get("value"):
                return f["value"]
    return ""


def _imported_category(clients: list[dict[str, Any]], nom: str) -> str:
    """Catégorie après import du client *arr : celle qu'il aurait posée lui-même."""
    return _client_field(clients, nom, ("tvImportedCategory", "movieImportedCategory"))


def _assist_seen(download_id: str, decision: str, dry_run: bool) -> bool:
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                "SELECT 1 FROM assist_log WHERE download_id = ? AND decision = ? "
                "AND dry_run = ? AND at > ?",
                (download_id, decision, int(dry_run), int(time.time()) - _ASSIST_REPEAT),
            ).fetchone() is not None


def _assist_recent(download_id: str, decisions: tuple[str, ...], dry_run: bool, duree: float) -> bool:
    """Un de ces verdicts a-t-il été rendu pour ce téléchargement depuis `duree` secondes ?"""
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                f"SELECT 1 FROM assist_log WHERE download_id = ? AND decision IN ({','.join('?' * len(decisions))}) "
                "AND dry_run = ? AND at > ?",
                (download_id, *decisions, int(dry_run), int(time.time() - duree)),
            ).fetchone() is not None


def _assist_last(download_id: str, decision: str, dry_run: bool) -> int | None:
    """Date du dernier verdict de ce type pour ce téléchargement, ou None."""
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                "SELECT MAX(at) FROM assist_log WHERE download_id = ? AND decision = ? AND dry_run = ?",
                (download_id, decision, int(dry_run)),
            ).fetchone()[0]


def _assist_record(download_id: str, arr: str, title: str, decision: str,
                   details: str, dry_run: bool, regle: int) -> None:
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO assist_log (download_id, arr, title, decision, details, dry_run, rule) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (download_id, arr, title, decision, details, int(dry_run), regle),
            )


def run_import_assist(dry_run: bool | None = None, source: str = "manuel") -> list[dict[str, Any]] | None:
    """
    Un passage de l'assistant d'import sur les files Sonarr/Radarr.

    Règle 1 — déjà importé mais coincé : chaque vidéo du torrent a déjà un hardlink
    dans le dossier du média. C'est le cas d'un pack « S01 » qui n'apporte qu'une
    partie d'une saison TVDB (l'*arr attend les épisodes manquants et garde le
    téléchargement), ou d'un import fait à la main sans son téléchargement.
    Le torrent passe dans la catégorie après import de son client, ce qui le sort
    de la file : tant qu'il y restait, l'*arr refusait les releases des épisodes
    manquants, que Sonarr cherche alors.

    La correspondance se fait par inode, sans aucun nom de fichier. Rien n'est
    importé, rien n'est supprimé, rien ne bouge sur le disque.

    La règle 5 passe d'abord, sur les demandes Seerr récentes : une saison
    demandée qui correspond à une autre saison TVDB n'a plus d'épisodes à chercher.
    Retourne un verdict par téléchargement bloqué et par désaccord de saison, ou
    None si un autre passage tournait déjà.

    `dry_run` : None, chaque règle suit son interrupteur ; True simule toutes les
    règles (aperçu) ; False fait agir la règle 1, les autres suivant le leur.
    """
    apercu = dry_run is True
    dry_run = IMPORT_ASSIST_DRY_RUN if dry_run is None else dry_run
    with _assist_exclusive(_ASSIST_LOCK_WAIT) as libre:
        if not libre:
            log.info("Assistant d'import déjà en cours, passage %s ignoré", source)
            return None

        verdicts_accord, ecartees = run_accord(apercu)

        # Les files d'abord. Une seule lecture par *arr : bloqués pour la règle 1, en
        # cours pour la règle 6.
        bloques: list[tuple[str, str, str, dict[str, list[dict[str, Any]]]]] = []
        en_cours: list[tuple[str, str, str, dict[str, list[dict[str, Any]]]]] = []
        for arr, url, cle in _assist_arrs():
            try:
                par_dl = _assist_queue(arr, url, cle, _ASSIST_STATES | _MORT_ETATS_FILE)
            except Exception as e:
                log.error("Assistant d'import : %s injoignable ou réponse inattendue (%s)", arr, e)
                continue
            bloque = {dl: r for dl, r in par_dl.items() if _assist_stuck(r[0])}
            cours = {dl: r for dl, r in par_dl.items() if dl not in bloque}
            if bloque:
                bloques.append((arr, url, cle, bloque))
            if cours:
                en_cours.append((arr, url, cle, cours))

        try:
            with qbit_session() as s:
                torrents = {t["hash"].lower(): t for t in qbit_get_torrents(s)}
                r = s.get(f"{QBIT_URL}/api/v2/torrents/categories", timeout=10)
                r.raise_for_status()
                categories = {
                    nom: (info.get("savePath") or "").rstrip("/") for nom, info in r.json().items()
                }
        except Exception as e:
            log.error("Assistant d'import : qBittorrent injoignable (%s)", e)
            return verdicts_accord

        ctx = {"torrents": torrents, "categories": categories, "dry_run": dry_run, "apercu": apercu,
               "ecartees": ecartees}
        verdicts: list[dict[str, Any]] = list(verdicts_accord)
        nouveaux = 0
        for arr, url, cle, par_dl in bloques:
            try:
                clients = _arr_request("GET", url, cle, "downloadclient") or []
            except Exception as e:
                log.error("Assistant d'import : %s injoignable ou réponse inattendue (%s)", arr, e)
                continue
            inodes_par_media: dict[int, set[int]] = {}
            for dl, records in par_dl.items():
                try:
                    verdict, nouveau = _assist_download(arr, url, cle, dl, records, clients, inodes_par_media, ctx)
                except Exception as e:
                    # Un téléchargement en erreur n'empêche pas de traiter les suivants.
                    titre = records[0].get("title") or dl
                    log.error("  ⚠ [%s] [%s] %s en erreur (%s)", _regle(1), arr, titre, e)
                    verdict = {"arr": arr, "download_id": dl, "title": titre, "decision": "error", "reason": str(e)}
                    nouveau = False
                verdicts.append(verdict)
                nouveaux += nouveau

        en_file = {dl for *_, p in bloques + en_cours for dl in p}
        verdicts_prises, nouveaux_prises, sortis = run_grab_sweep(en_cours, ctx)
        verdicts += verdicts_prises
        nouveaux += nouveaux_prises
        # Une prise sortie de la file à l'instant n'est plus un téléchargement mort à remplacer.
        en_cours = [(arr, url, cle, {dl: r for dl, r in p.items() if dl not in sortis}) for arr, url, cle, p in en_cours]
        verdicts_morts, nouveaux_morts = run_dead_downloads(en_cours, ctx)
        verdicts += verdicts_morts
        nouveaux += nouveaux_morts
        verdicts_oublies, nouveaux_oublies = run_forgotten(en_file, ctx)
        verdicts += verdicts_oublies
        nouveaux += nouveaux_oublies
        verdicts_trous, nouveaux_trous = run_season_holes(ctx)
        verdicts += verdicts_trous
        nouveaux += nouveaux_trous
        if nouveaux:
            # Chaque ligne au-dessus dit sa règle, et si elle n'est qu'une simulation.
            log.info(
                "=== Assistant d'import (%s) : %d téléchargement(s) bloqué(s), %d mort(s), %d nouveau(x) verdict(s) ===",
                source, sum(len(p) for *_, p in bloques), len(verdicts_morts), nouveaux,
            )
        return verdicts


def schedule_import_assist(source: str = "webhook") -> bool:
    """
    Programme un passage dans _ASSIST_EVENT_DELAY secondes. Les events suivants
    se regroupent dans ce passage : False s'il était déjà programmé.
    """
    global _assist_timer
    with _assist_timer_lock:
        if _assist_timer is not None and _assist_timer.is_alive():
            return False
        _assist_timer = threading.Timer(_ASSIST_EVENT_DELAY, _run_scheduled_assist, kwargs={"source": source})
        _assist_timer.daemon = True
        _assist_timer.start()
        return True


def _run_scheduled_assist(source: str) -> None:
    global _assist_timer
    # Libéré avant le passage : un event reçu pendant qu'il tourne en programme un autre.
    with _assist_timer_lock:
        _assist_timer = None
    try:
        if run_import_assist(source=source) is None:
            # Un autre passage tenait le verrou — une recherche de pack peut durer
            # plusieurs minutes. Il a pu lire la file avant ce blocage : on repasse.
            schedule_import_assist(source)
    except Exception as e:
        log.error("Erreur assistant d'import : %s", e)


def _queue_pages(url: str, cle: str, params: dict[str, str] | None = None) -> Iterator[dict[str, Any]]:
    """Toutes les lignes de la file d'un *arr, page par page."""
    page, lues = 1, 0
    while True:
        rep = _arr_request("GET", url, cle, "queue",
                           params={"page": page, "pageSize": _ASSIST_QUEUE_PAGE, **(params or {})}) or {}
        lot = rep.get("records") or []
        yield from lot
        lues += len(lot)
        if not lot or lues >= (rep.get("totalRecords") or 0):
            return
        page += 1


def _assist_blocked(url: str, cle: str, etats: set[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Lignes de file d'un *arr dans ces états (les bloqués par défaut), regroupées par téléchargement."""
    etats = _ASSIST_STATES if etats is None else etats
    bloques: dict[str, list[dict[str, Any]]] = {}
    # Sans les éléments « inconnus » : quand Sonarr et Radarr partagent une
    # catégorie, chacun liste les téléchargements de l'autre, sans média.
    for r in _queue_pages(url, cle):
        if r.get("downloadId") and r.get("trackedDownloadState") in etats:
            bloques.setdefault(r["downloadId"].lower(), []).append(r)
    return bloques


def _assist_stuck(r: dict[str, Any]) -> bool:
    """
    L'*arr a tenté l'import et attend une intervention : `importBlocked`, ou
    `importPending` avec un avertissement. Il laisse dans ce second état une vidéo
    unique refusée (RejectedImportService) ou un dossier sans rien à importer, sans
    émettre aucun event. Sans avertissement, `importPending` n'est que l'attente de l'import.
    """
    etat = r.get("trackedDownloadState")
    return etat in _ASSIST_STATES or (etat == "importPending" and r.get("trackedDownloadStatus") == "warning")


def _assist_queue(arr: str, url: str, cle: str, etats: set[str]) -> dict[str, list[dict[str, Any]]]:
    """
    Comme _assist_blocked, en une seule lecture, avec tout téléchargement coincé
    (_assist_stuck), plus les téléchargements bloqués que la file montre sans média
    alors que cet *arr les a pris lui-même. Il a perdu leur média en relisant le
    seul nom du torrent, après un autre import du même film par exemple. Le média
    revient de l'historique du grab, et la ligne est marquée « orphelin ». Les
    lignes inconnues de l'autre *arr, dans une catégorie partagée, n'ont pas de
    grab ici : elles restent écartées.
    """
    cle_media = "movieId" if arr == "radarr" else "seriesId"
    inconnus = "includeUnknownMovieItems" if arr == "radarr" else "includeUnknownSeriesItems"
    par_dl: dict[str, list[dict[str, Any]]] = {}
    sans_media: dict[str, dict[str, Any]] = {}
    for r in _queue_pages(url, cle, {inconnus: "true"}):
        if not r.get("downloadId") or not (r.get("trackedDownloadState") in etats or _assist_stuck(r)):
            continue
        if r.get(cle_media):
            par_dl.setdefault(r["downloadId"].lower(), []).append(r)
        elif r.get("trackedDownloadState") in _ASSIST_STATES:
            sans_media.setdefault(r["downloadId"].lower(), r)
    for dl, r in sans_media.items():
        if dl in par_dl:
            continue
        try:
            grabs = [g for g in (_arr_request("GET", url, cle, "history",
                                              params={"downloadId": r["downloadId"], "pageSize": 200})
                                 or {}).get("records") or []
                     if g.get("eventType") == "grabbed" and g.get(cle_media)]
        except Exception as e:
            log.error("Assistant d'import : historique de %s illisible (%s)", r.get("title") or dl, e)
            continue
        if arr == "radarr" and grabs:
            par_dl[dl] = [dict(r, movieId=grabs[0]["movieId"], orphelin=True)]
        elif grabs:
            episodes = sorted({g["episodeId"] for g in grabs if g.get("episodeId")})
            if episodes:
                par_dl[dl] = [dict(r, seriesId=grabs[0]["seriesId"], episodeId=e, orphelin=True) for e in episodes]
    return par_dl


def _seed_obstacle(categorie: str, t: dict[str, Any], ctx: dict[str, Any]) -> str:
    """
    Ce qui empêche de sortir un torrent de la file en le passant dans la catégorie
    après import de son client, ou "" si rien ne l'empêche.
    """
    if not categorie:
        return "pas de catégorie après import sur le client"
    if categorie == t.get("category"):
        # Changer de catégorie ne sortirait pas le torrent de la file : l'action
        # serait rejouée chaque jour, recherche comprise.
        return f"déjà dans la catégorie après import {categorie}"
    if categorie not in ctx["categories"]:
        return f"catégorie {categorie} absente de qBittorrent"
    if t.get("auto_tmm") and ctx["categories"][categorie] != (t.get("save_path") or "").rstrip("/"):
        # Garde-fou : l'assistant ne doit rien déplacer sur le disque.
        return f"la catégorie {categorie} a un autre dossier"
    return ""


def _assist_download(
    arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]],
    clients: list[dict[str, Any]], inodes_par_media: dict[int, set[int]],
    ctx: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Applique la règle 1 à un téléchargement. Retourne (verdict, journalisé maintenant)."""
    dry_run = ctx["dry_run"]
    titre = records[0].get("title") or dl
    verdict: dict[str, Any] = {"arr": arr, "download_id": dl, "title": titre}

    def ecarte(raison: str, regle: int = 1, simulation: bool | None = None) -> tuple[dict[str, Any], bool]:
        # La règle 4 finit ses remplacements ici, avec sa propre simulation.
        simulation = dry_run if simulation is None else simulation
        # Ces lignes-là n'ont déclenché aucun event : le motif de l'*arr dit pourquoi elles restent.
        if records[0].get("trackedDownloadState") == "importPending":
            motif = next((m for s in records[0].get("statusMessages") or [] for m in s.get("messages") or []), "")
            raison = f"{raison} : {motif[:150]}" if motif else raison
        verdict.update(decision="ignored", reason=raison)
        decision = f"ignored:{raison}"
        if _assist_seen(dl, decision, simulation):
            return verdict, False
        _assist_record(dl, arr, titre, decision, raison, simulation, regle)
        _assist_log(regle, "⏭", arr, titre, raison, simulation)
        return verdict, True

    t = ctx["torrents"].get(dl)
    if not t:
        return ecarte("absent de qBittorrent")
    if (t.get("progress") or 0) < 1:
        return ecarte("téléchargement incomplet")

    cle_media, route = ("seriesId", "series") if arr == "sonarr" else ("movieId", "movie")
    medias = {r.get(cle_media) for r in records}
    if len(medias) != 1 or None in medias:
        return ecarte("média inconnu ou multiple")
    media_id = medias.pop()
    if media_id not in inodes_par_media:
        dossier = (_arr_request("GET", url, cle, f"{route}/{media_id}") or {}).get("path") or ""
        inodes_par_media[media_id] = set(scan_video_files(dossier)) if dossier else set()
    inodes = inodes_par_media[media_id]

    # Chaque vidéo doit avoir un hardlink dans le dossier du média du grab — pas
    # ailleurs dans la bibliothèque : un torrent rangé sous une autre série
    # n'est pas « importé » pour celle-ci.
    videos = _torrent_videos(t)
    if videos is None:
        return ecarte("données du torrent introuvables sur le disque")
    if not videos:
        # Règle 7 : sans vidéo, un exécutable ou un script fait une release piégée.
        pieges = [n for n in _suspects(dl) if os.path.splitext(n)[1].lower() in _PIEGE_EXTENSIONS]
        if pieges:
            return _trapped(arr, url, cle, dl, records, t, ctx, verdict, pieges)
        return ecarte("aucune vidéo dans le torrent")
    lies = 0
    for v in videos:
        try:
            lies += os.stat(v).st_ino in inodes
        except OSError:
            continue
    categorie = _imported_category(clients, records[0].get("downloadClient") or "")
    if lies < len(videos):
        # Règle 4 : le pack complet ajouté à la place d'un pack partiel n'importe
        # seul que les épisodes manquants. Le remplacement se termine ici.
        remplacement = _pack_replacement(dl) if arr == "sonarr" else None
        if remplacement:
            return _pack_finish(url, cle, dl, titre, inodes, remplacement, ctx, verdict, ecarte, t, categorie)
        # Rien n'est importé. Règle 7 : l'*arr refuse chaque vidéo parce que la
        # bibliothèque a déjà mieux. Règle 2 : il ne reconnaît pas le nom du torrent.
        if not lies:
            refusees = _rejected_as_no_upgrade(records)
            if refusees:
                doute = _refusal_doubt(arr, url, cle, dl, media_id, records)
                if doute:
                    return ecarte(doute, 7, ctx["apercu"] or IMPORT_ASSIST_INUTILE_DRY_RUN)
                return _useless(arr, url, cle, dl, records, t, ctx, verdict,
                                f"{arr.capitalize()} refuse les {refusees} vidéo(s) : la bibliothèque a déjà mieux pour chacune")
            if _matched_by_id(records):
                return _misnamed(arr, url, cle, dl, records, t, media_id, ctx, verdict, ecarte)
            # Règle 2, téléchargement illisible : le nom du torrent ne numérote pas les
            # vidéos d'un pack de Sonarr ; il suffit pour un film, ou une vidéo seule.
            if _unparsable(records) and (arr == "radarr" or len(videos) == 1):
                return _misnamed(arr, url, cle, dl, records, t, media_id, ctx, verdict, ecarte, illisible=True)
        # Règle 2, import par titre d'épisode : ses vidéos utiles sont importées, les autres
        # n'apportent rien. Il quitte alors la file comme un import complet, et seede.
        if not _titles_done(arr, url, cle, dl, records, t, media_id, ctx, lies):
            return ecarte(f"{lies}/{len(videos)} vidéo(s) dans la bibliothèque")

    obstacle = _seed_obstacle(categorie, t, ctx)
    if obstacle:
        return ecarte(obstacle)
    if not dry_run and _assist_seen(dl, "seed", False):
        return ecarte("déjà traité dans les dernières 24 h, toujours dans la file")
    # Simulation déjà journalisée : la recherche d'un pack complet n'est pas refaite.
    deja_vu = dry_run and _assist_seen(dl, "seed", True)

    # Épisodes que la release devait apporter et qui manquent encore.
    manquants: list[int] = []
    episodes: list[dict[str, Any]] = []
    attendus = {r.get("episodeId") for r in records if r.get("episodeId")}
    note_accord = ""
    if arr == "sonarr" and attendus:
        episodes = _arr_request("GET", url, cle, "episode", params={"seriesId": media_id}) or []
        voulus = _episodes_wanted(episodes)
        # Règle 5 : une saison demandée qui est en réalité une autre saison TVDB n'a
        # plus d'épisodes attendus — chercher ceux de Dahmer pour Lizzie Borden.
        ecartees = (ctx.get("ecartees") or {}).get(media_id) or set()
        hors_demande = {e["id"] for e in episodes if e.get("seasonNumber") in ecartees}
        manquants = [e["id"] for e in episodes if e["id"] in attendus and e["id"] in voulus]
        if hors_demande & set(manquants):
            note_accord = ("règle 5 : la saison " + ", ".join(str(s) for s in sorted(ecartees))
                           + " demandée est une autre saison TVDB, ses épisodes manquants ne sont pas cherchés")
            manquants = [i for i in manquants if i not in hors_demande]

    # Règle 4 : ce téléchargement est-il lui-même un pack ajouté par la règle ? On
    # ne lui cherche jamais de remplaçant. Un pack en VO n'apportait que des trous :
    # les autres épisodes viennent du partiel, et ceux qu'il a comblés sont
    # aussitôt cherchés en français, pour remplacer la VO.
    ajoute = _pack_replacement(dl) if arr == "sonarr" else None
    recherche_vo: list[int] = []
    if ajoute is not None and ajoute["stage"] == "vo":
        manquants = []
        recherche_vo = sorted(json.loads(ajoute["episodes"] or "[]"))[:_ASSIST_MAX_SEARCH]

    # Règle 4, filet après import : un pack de saison qui n'a pas tout apporté est
    # remplacé par un pack complet, plutôt que de chercher ses épisodes un à un.
    pack: dict[str, Any] | None = None
    note = ""
    if manquants and not deja_vu and ajoute is None:
        try:
            pack, note = _pack_after_import(url, cle, media_id, dl, titre, records, episodes,
                                            manquants, videos, clients)
        except Exception as e:
            note = f"règle 4 : recherche d'un pack complet impossible : {e}"
            log.error("  ⚠ [%s] [%s] %s : %s", _regle(4), arr, titre, note)
    # Un remplacement déjà lancé compte, même si la règle 4 est repassée en simulation.
    remplace = pack is not None and (bool(pack.get("deja")) or not IMPORT_ASSIST_PACK_DRY_RUN)
    if remplace and not dry_run and not pack.get("deja"):
        try:
            seulement = _pack_files_for(pack, set(manquants)) if pack.get("vo") else None
            _qbit_add(pack, pack["category"], t, seulement=seulement)
            _pack_register(media_id, pack["season"], dl, pack, "vo" if pack.get("vo") else "import", pack["episodes"])
        except Exception as e:
            remplace, note = False, f"règle 4 : ajout du pack complet {pack['title']} impossible : {e}"
            log.error("  ⚠ [%s] [%s] %s : %s", _regle(4), arr, titre, note)

    recherche = manquants if len(manquants) <= _ASSIST_MAX_SEARCH and not remplace else []
    resume = (f"{lies}/{len(videos)} vidéo(s) déjà dans la bibliothèque"
              + (", les autres n'apportent rien (import par titre d'épisode)" if lies < len(videos) else "")
              + f" → {categorie}")
    if remplace and pack.get("vo"):
        resume += (f", règle 4 : les {len(manquants)} épisode(s) manquant(s) pris en VO dans {pack['title']}, "
                   "seuls leurs fichiers téléchargés")
    elif remplace and pack.get("combler"):
        resume += (f", règle 4 : pack complet {pack['title']} pour combler les {len(manquants)} épisode(s) "
                   "manquant(s), moins bien noté : les épisodes déjà là restent")
    elif remplace:
        resume += f", règle 4 : pack complet {pack['title']} à la place des {len(manquants)} épisode(s) manquant(s)"
    elif recherche:
        resume += f", recherche de {len(recherche)} épisode(s) manquant(s)"
    elif manquants:
        resume += (f", {len(manquants)} épisodes manquants : trop pour une recherche "
                   "automatique, à lancer depuis Sonarr")
    if recherche_vo:
        resume += f", règle 4 : recherche en français des {len(recherche_vo)} épisode(s) pris en VO"
    if note:
        resume += f" ({note})"
    elif pack is not None and not remplace and pack.get("vo"):
        resume += f" (règle 4 en simulation : prendrait les épisodes manquants en VO dans {pack['title']})"
    elif pack is not None and not remplace:
        resume += f" (règle 4 en simulation : remplacerait par le pack complet {pack['title']})"
    if note_accord:
        resume += f" ({note_accord})"
    recherche = recherche + [i for i in recherche_vo if i not in recherche]
    verdict.update(decision="seed", category=categorie, missing_episodes=len(manquants),
                   search=bool(recherche), pack=pack["title"] if remplace else None)

    if dry_run:
        if deja_vu:
            return verdict, False
        _assist_record(dl, arr, titre, "seed", resume, True, 1)
        _assist_log(1, "✓", arr, titre, resume, True)
        return verdict, True

    with qbit_session() as s:
        r = s.post(f"{QBIT_URL}/api/v2/torrents/setCategory",
                   data={"hashes": dl, "category": categorie}, timeout=10)
        r.raise_for_status()
    # Tracé dès que le torrent a changé de catégorie : il a quitté la file, le
    # prochain passage ne le reverra pas.
    _assist_record(dl, arr, titre, "seed", resume, False, 1)
    _assist_log(1, "✓", arr, titre, resume, False)
    if recherche:
        try:
            _arr_request("POST", url, cle, "command", json={"name": "EpisodeSearch", "episodeIds": recherche})
        except Exception as e:
            verdict["search"] = False
            _assist_record(dl, arr, titre, "search-failed",
                           f"recherche de {len(recherche)} épisode(s) non lancée : {e}", False, 1)
            log.error("  ⚠ [%s] [%s] %s : recherche des épisodes non lancée (%s), "
                      "à lancer depuis Sonarr", _regle(1), arr, titre, e)
    return verdict, True


def import_assist_loop() -> None:
    """
    Passage de renfort de l'assistant d'import, pour les events manqués : service
    arrêté, webhook non coché, *arr redémarré. Un seul par process (cf. sync_loop).
    Le premier passage, deux minutes après le démarrage, rattrape les blocages
    survenus pendant un arrêt. Entre deux passages, toutes les _VEILLE_INTERVALLE
    secondes, l'examen à la fin de la recherche de Sonarr (run_veille).
    """
    if IMPORT_ASSIST_INTERVAL <= 0 or not _assist_arrs() or _assist_started.is_set():
        return
    _assist_started.set()
    log.info("Assistant d'import : %s", _assist_modes())
    # Laisse la première sync démarrer avant de solliciter qBit et les *arr.
    time.sleep(120)
    while True:
        try:
            if SONARR_URL and SONARR_API_KEY:
                _pack_recover()
            run_import_assist(source="passage de renfort")
        except Exception as e:
            log.error("Erreur assistant d'import : %s", e)
        prochain = time.time() + IMPORT_ASSIST_INTERVAL
        while (reste := prochain - time.time()) > 0:
            time.sleep(min(_VEILLE_INTERVALLE, reste))
            if prochain - time.time() <= 0:
                break
            try:
                run_veille()
            except Exception as e:
                log.error("Erreur de l'examen à la fin de la recherche de Sonarr : %s", e)


# ── Assistant d'import, règle 2 : torrent mal nommé ─────────────────────────
#
# Au bout du téléchargement, Sonarr et Radarr reconnaissent le média d'après le
# nom du torrent dans qBittorrent, relu à chaque rafraîchissement, et non
# d'après le titre de la release. Un nom qui ne dit rien
# (« Resident.Evil.2026.2026.1080p… ») est rattaché par l'historique du grab.
# Si ce grab l'avait été par l'identifiant de l'indexeur, l'import est bloqué
# (« matched to movie by ID ») : un identifiant faux ferait sinon importer un
# autre média. La règle renomme le torrent avec le titre de la release, à
# condition que ce titre désigne à lui seul le même média. L'*arr importe alors
# lui-même, avec ses contrôles habituels. Seul le nom affiché change : aucun
# fichier ne bouge.

_NOM_BLOCAGE = re.compile(r"matched to (movie|series) by id", re.IGNORECASE)
# Exécutables, scripts, raccourcis et archives : une fausse release les glisse à
# côté d'une vidéo leurre. Sonarr et Radarr ne les signalent que si rien d'autre
# n'est importé ; renommer un tel torrent ferait importer le leurre. Sans aucune
# vidéo, un exécutable fait une release piégée (règle 7) ; une archive seule non :
# une release de scène peut être en RAR.
_PIEGE_EXTENSIONS = frozenset({
    ".exe", ".msi", ".bat", ".cmd", ".com", ".sh", ".ps1", ".scr", ".pif", ".lnk", ".url", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".hta", ".jar", ".dll", ".cpl", ".reg", ".apk",
})
_ARCHIVE_EXTENSIONS = frozenset({".zip", ".zipx", ".rar", ".r00", ".7z", ".arj", ".lzh", ".gz", ".bz2", ".tar", ".tgz"})
_NOM_SUSPECTS = _PIEGE_EXTENSIONS | _ARCHIVE_EXTENSIONS
# L'*arr relit le nom du torrent à son rafraîchissement suivant, chaque minute :
# passé ce délai, le renommage n'a pas suffi.
_NOM_DELAI = 600


def _matched_by_id(records: list[dict[str, Any]]) -> bool:
    return any(_NOM_BLOCAGE.search(m) for r in records for s in r.get("statusMessages") or []
               for m in s.get("messages") or [])


_ILLISIBLE = re.compile(r"unable to parse", re.IGNORECASE)


def _unparsable(records: list[dict[str, Any]]) -> bool:
    """
    L'*arr ne lit rien de ce téléchargement : chacun de ses messages est « Unable to parse file ».
    Il ne l'émet que si ni la vidéo, ni son dossier, ni le torrent ne lui disent quel média
    c'est. Sword for Truth (1990), le 3 décembre 2026 : « Sword for Truth [480p-AAC-Dual Audio] »,
    alors que la release prise s'appelait « Sword for Truth 1990 [480p-AAC-Dual Audio] ».
    """
    messages = [m for s in records[0].get("statusMessages") or [] for m in s.get("messages") or []]
    return bool(messages) and all(_ILLISIBLE.search(m) for m in messages)


def _sans_extension(nom: str) -> str:
    base, ext = os.path.splitext(nom)
    return (base if ext.lower() in VIDEO_EXTENSIONS else nom).lower()


def _suspects(dl: str) -> list[str]:
    """Fichiers suspects du torrent, d'après sa liste dans qBittorrent, cochés ou non."""
    with qbit_session() as s:
        r = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": dl}, timeout=10)
        r.raise_for_status()
        noms = [f.get("name") or "" for f in r.json()]
    return [os.path.basename(n) for n in noms if os.path.splitext(n)[1].lower() in _NOM_SUSPECTS]


# ── Assistant d'import, règle 2 : identité confirmée ────────────────────────
#
# Sonarr et Radarr n'importent seuls un téléchargement rattaché à son média par
# l'identifiant de l'indexeur que si son nom redonne, après leur normalisation,
# exactement un titre qu'ils connaissent. Le moindre écart bloque : « N.A » lu
# comme un sigle quand le titre dit « n'a », « Film 14 » en plus, le titre de
# l'épisode collé à celui de la série, une série enregistrée avec son année. Dans
# tous les cas relevés, l'identifiant était juste. L'assistant confirme alors
# l'identité sans lui : tous les mots utiles d'un titre connu du média (de l'*arr,
# ou de Seerr en français et en anglais), dans l'ordre, dans la partie titre du
# nom ; l'année du nom, s'il en porte une, à un an près ; des vidéos d'une taille
# plausible pour leur qualité. Le nom est refait : sa partie titre devient le
# titre de l'*arr, le reste (année, numérotation, qualité, langue, groupe) ne
# bouge pas. L'*arr relit ce nom avant tout renommage : il doit y voir le même
# média, la même qualité et les épisodes de la file. Il importe ensuite lui-même,
# avec tous ses contrôles.

# Articles et liaisons : ils varient d'une langue ou d'une release à l'autre.
_ID_VIDES = frozenset({"le", "la", "les", "un", "une", "des", "de", "du", "et", "au", "aux", "en",
                       "the", "an", "of", "and", "or", "on", "to", "in"})
# Ce qui suit la partie titre d'un nom de release : année, numérotation, qualité, source, langue.
_ID_SUITE = re.compile(
    r"^(19\d\d|20\d\d|s\d{1,2}(e\d{1,3})*|e\d{1,3}|saison|season|integrale|complete|\d{3,4}p|web|webrip|webdl|"
    r"bluray|bdrip|brrip|hdtv|dvdrip|remux|x264|x265|h264|h265|hevc|avc|multi|french|truefrench|vff|vfq|vf2|"
    r"vostfr|subfrench|vo|dual|amzn|nf|dsnp|hmax|cr)$")
_ID_NUMERO = re.compile(r"(?<![a-z0-9])(s\d{1,2}(e\d{1,3})*|\d{1,2}x\d{2,3})(?![a-z0-9])", re.IGNORECASE)
_ID_ANNEE_OU_NUMERO = re.compile(r"(?<![a-z0-9])((19|20)\d\d|s\d{1,2}(e\d{1,3})*)(?![a-z0-9])", re.IGNORECASE)
# Source de chaque qualité *arr, ajoutée au nom refait si l'*arr y lisait une autre qualité.
_ID_SOURCES = (("remux", "BluRay Remux"), ("bluray", "BluRay"), ("webdl", "WEB-DL"), ("webrip", "WEBRip"),
               ("hdtv", "HDTV"), ("dvd", "DVDRip"))


# Lettres latines que la décomposition Unicode ne ramène pas à l'ASCII : sans elles,
# « Smørrebrød » perdrait ses « ø » et ne serait plus « Smorrebrod », « Kış » deviendrait « Ks ».
_ID_TRANSLITTERATION = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ß": "ss",
                                      "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th",
                                      "ı": "i", "ħ": "h", "Ħ": "H", "ŋ": "ng", "Ŋ": "Ng", "ə": "e", "Ə": "E"})
# Autre écriture courante, sans accent, de lettres accentuées : « Brücke » s'écrit aussi « Bruecke », « Låt » « Laat ».
_ID_VARIANTES = str.maketrans({"ü": "ue", "Ü": "Ue", "ö": "oe", "Ö": "Oe", "ä": "ae", "Ä": "Ae",
                               "å": "aa", "Å": "Aa", "ø": "oe", "Ø": "Oe"})
# Apostrophes, et le point de « WALL·E » : un nom de release les remplace par un séparateur, ou les omet.
_ID_APOSTROPHES = re.compile(r"['’‘`´ʼ·]")
# Chiffres romains : « Rocky III » s'écrit aussi « Rocky 3 ».
_ID_ROMAINS = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9",
               "x": "10", "xi": "11", "xii": "12", "xiii": "13", "xiv": "14", "xv": "15"}
# Une résolution : le « 1920 » de « 1920×1080 » n'est pas une année. Sans espace : « 2019 x264 » garde son année.
_ID_RESOLUTION = re.compile(r"(?<!\d)\d{3,4}[x×]\d{3,4}(?!\d)", re.IGNORECASE)
_ID_ANNEE = re.compile(r"(19|20)\d\d")


def _id_ascii(texte: str) -> list[str]:
    """Les suites de lettres et de chiffres d'un texte ramené à l'ASCII, en minuscules."""
    s = unicodedata.normalize("NFKD", (texte or "").translate(_ID_TRANSLITTERATION))
    return re.findall(r"[a-z0-9]+", s.encode("ascii", "ignore").decode().lower())


def _id_jetons(texte: str) -> list[tuple[str, int]]:
    """
    Mots d'un texte, en minuscules, sans accents, chacun avec sa position dans le texte
    mis en forme NFC. Toute ponctuation sépare deux mots, apostrophe typographique
    comprise (« Wasn’t » : « wasn », « t »).
    """
    s = unicodedata.normalize("NFC", texte or "")
    return [(w, m.start()) for m in re.finditer(r"[^\W_]+", s) for w in _id_ascii(m.group())]


def _id_mots(texte: str) -> list[str]:
    """Mots d'un texte, en minuscules, sans accents ni ponctuation."""
    return [w for w, _ in _id_jetons(texte)]


def _id_sans_resolution(nom: str) -> str:
    """Le nom, sa résolution (« 1920x1080 ») remplacée par autant d'espaces : les positions ne bougent pas."""
    return _ID_RESOLUTION.sub(lambda m: " " * len(m.group()), nom or "")


def _id_utiles(mots: list[str]) -> list[str]:
    """Les mots qui distinguent un titre : les nombres, et les mots de deux lettres ou plus hors articles."""
    return [m for m in mots if m.isdigit() or (len(m) > 1 and m not in _ID_VIDES)]


def _id_forme(mot: str) -> str:
    """Le mot tel qu'il est comparé : un chiffre romain devient son nombre."""
    return _ID_ROMAINS.get(mot, mot)


def _id_annees(nom: str) -> list[int]:
    return [int(m) for m in _id_mots(_id_sans_resolution(nom)) if _ID_ANNEE.fullmatch(m)]


def _id_ecriture_latine(titre: str) -> bool:
    """
    Toutes les lettres du titre sont latines, accentuées ou non : les mots qu'en
    garde _id_mots le désignent en entier. Un titre en partie thaï, japonais ou
    cyrillique ne garde que ses mots latins, souvent un seul mot générique.
    """
    return all("LATIN" in unicodedata.name(c, "") or unicodedata.normalize("NFKD", c).isascii()  # « 2ᵉ »
               for c in titre or "" if c.isalpha())


def _id_cherches(titre: str) -> list[list[frozenset[str]]]:
    """
    Les mots utiles d'un titre, chacun avec ses écritures admises (« rätte » : ratte ou
    raette ; « III » : 3), pour chaque façon d'écrire ses apostrophes : un séparateur
    (« Carlito s Way ») ou rien (« Carlitos Way »).
    """
    sans_annee = re.sub(r"\(\d{4}\)", " ", titre or "")
    facons: list[list[frozenset[str]]] = []
    for ecrit in (_ID_APOSTROPHES.sub(" ", sans_annee), _ID_APOSTROPHES.sub("", sans_annee)):
        mots, autres = _id_mots(ecrit), _id_mots(ecrit.translate(_ID_VARIANTES))
        if len(autres) != len(mots):
            autres = mots
        cherches = [frozenset({_id_forme(m), _id_forme(a)}) for m, a in zip(mots, autres) if _id_utiles([m])]
        if cherches and cherches not in facons:
            facons.append(cherches)
    return facons


def _id_lecture(cherches: list[frozenset[str]], mots: list[str]) -> tuple[list[int], int] | None:
    """
    Le titre `cherches` lu dans les mots d'un nom : tous ses mots, dans l'ordre,
    d'autres mots pouvant s'intercaler, avant la suite du nom (année, numérotation,
    qualité, langue : _ID_SUITE). Rend la position de chaque mot lu, et combien
    ressemblaient à cette suite ; None si le titre n'y est pas en entier.

    Un mot du titre qui ressemble à la suite d'un nom (« French » de « The French
    Connection », « 2049 » de « Blade Runner 2049 ») n'est lu que dans un titre de deux
    mots ou plus, juste après le mot du titre qui le précède, sans autre mot utile
    entre eux : « Godzilla vs Megaguirus 2000 » n'est pas « Godzilla 2000 ». Ailleurs, il
    termine la partie titre.
    """
    pris: list[int] = []
    semblables = 0
    for i, mot in enumerate(mots):
        if len(pris) == len(cherches):
            break
        suite = bool(i and _ID_SUITE.match(mot))
        if _id_forme(mot) in cherches[len(pris)] and not (
                suite and (len(cherches) < 2 or _id_utiles(mots[(pris[-1] + 1 if pris else 0):i]))):
            pris.append(i)
            semblables += int(suite)
        elif suite:
            break
    return (pris, semblables) if len(pris) == len(cherches) else None


def _id_titre_seul(mots: list[str], pris: list[int]) -> bool:
    """La partie titre du nom, jusqu'à sa suite, n'a pas d'autre mot utile que ceux du titre lu (positions `pris`)."""
    fin = next((i for i in range(pris[-1] + 1, len(mots)) if _ID_SUITE.match(mots[i])), len(mots))
    return not any(_id_utiles([mots[i]]) for i in range(fin) if i not in pris)


def _id_titre_reconnu(nom: str, titres: list[str], annee: int | None) -> str | None:
    """
    Le titre connu lu dans le nom (_id_lecture) ; le plus précis (le plus de mots
    utiles) si plusieurs le sont ; None sinon. L'année du nom, s'il en porte une hors
    du titre, doit être celle du média à un an près. Un titre de moins de deux mots
    distinctifs exige cette année : un mot qui ressemble à la suite d'un nom ne compte
    pas (« Charlotte's Web » ne serait plus que « Charlotte » dans « Charlotte.WEB »).

    Un titre écrit en partie dans un autre alphabet ne vaut que par ses mots latins :
    il en faut deux distinctifs, pas seulement des nombres, et toute la partie titre
    du nom (« Kimi no Na wa. 君の名は。 » dans « Kimi.no.Na.wa.2016 »). « Pokémon:
    การผจญภัยของพิคาชูและโคโค », titre thaï de « Les secrets de la jungle », se
    réduisait au seul mot « pokemon » : avec l'année à un an près, il aurait confirmé
    n'importe quel film Pokémon de 2019 à 2021 (le 2 décembre 2026, le titre français
    correspondait aussi, et la release était la bonne).
    """
    base, ext = os.path.splitext(nom or "")
    mots = _id_mots(_id_sans_resolution(base if ext.lower() in VIDEO_EXTENSIONS else nom))
    retenu, precision = None, 0
    for t in titres:
        latin = _id_ecriture_latine(t)
        for cherches in _id_cherches(t):
            lu = _id_lecture(cherches, mots) if len(cherches) > precision else None
            if not lu:
                continue
            pris, semblables = lu
            annees = [int(m) for i, m in enumerate(mots) if i not in pris and _ID_ANNEE.fullmatch(m)]
            if annees and annee and not any(abs(a - annee) <= 1 for a in annees):
                continue
            distinctifs = len(cherches) - semblables
            if latin and distinctifs < 2 and not annees:
                continue
            if not latin and (distinctifs < 2 or all(any(f.isdigit() for f in c) for c in cherches)
                              or not _id_titre_seul(mots, pris)):
                continue
            retenu, precision = t, len(cherches)
    return retenu


def _id_nom_refait(nom: str, titre_arr: str, annee: int | None = None, code: str = "", titre_lu: str = "") -> str:
    """
    Le nom de release dont la partie titre devient le titre de l'*arr ; le reste est
    gardé tel quel. La partie titre va au-delà du titre lu dans le nom (`titre_lu`,
    celui de l'*arr par défaut), jusqu'à la suite du nom : année, numérotation,
    qualité. Si aucun titre n'y est lu, elle s'arrête au premier mot de cette suite.

    Pour un film, le reste porte l'année de l'*arr (`annee`) : ajoutée s'il ne commence
    pas par une année, à la place de celle de la release sinon. Radarr ne relit un nom
    qu'à l'année qu'il connaît, quand l'identité, elle, a été confirmée à un an près :
    « Pokemon.le film.Les.secrets.de.la.jungle.2021… » porte l'année de sa sortie
    française, Radarr connaît le film en 2020 (Japon). Pour une série, `code` (S01,
    S01E02) est ajouté si le nom n'a pas de numérotation.
    """
    base, ext = os.path.splitext(nom or "")
    origine = unicodedata.normalize("NFC", base if ext.lower() in VIDEO_EXTENSIONS else (nom or ""))
    jetons = _id_jetons(_id_sans_resolution(origine))
    mots = [m for m, _ in jetons]
    dernier = max((lu[0][-1] for cherches in _id_cherches(titre_lu or titre_arr)
                   for lu in [_id_lecture(cherches, mots)] if lu), default=0)
    debut = next((p for i, (m, p) in enumerate(jetons) if i > dernier and _ID_SUITE.match(m)), len(origine))
    reste = origine[debut:]
    annee_reste = re.match(r"(19|20)\d\d(?!\d)", reste)
    if annee and annee_reste and int(annee_reste.group()) != annee:
        reste = f"{annee}{reste[annee_reste.end():]}"
    elif annee and not annee_reste:
        reste = f"{annee} {reste}"
    an_titre = re.search(r"\((\d{4})\)\s*$", titre_arr or "")
    if an_titre:
        # « JoJo's Bizarre Adventure (2012) » : Sonarr ne relit pas « … 2012 2012 S06E02 ». Une date
        # (« 2024.03.15 ») garde son année.
        reste = re.sub(rf"^{an_titre.group(1)}(?:[\s._-]+(?=[^\d\s._-])|[\s._-]*$)", "", reste)
    if code and not _ID_NUMERO.search(reste):
        reste = f"{code} {reste}"
    titre = re.sub(r"[:/\\]", " ", re.sub(r"\((\d{4})\)", r"\1", titre_arr or ""))
    return re.sub(r"\s+", " ", f"{titre} {reste}").strip()


def _id_avec_source(nom_refait: str, qualite: str) -> str | None:
    """
    Le nom refait, avec la source de `qualite` juste après l'année ou la numérotation ; None si elle est inconnue,
    ou si le nom la porte déjà : l'ajouter n'y changerait rien (« 2021 WEBRip.MULTi.VFF.1080p.WEBRip… »).
    """
    q = (qualite or "").lower().replace("-", "")
    source = next((s for cle_q, s in _ID_SOURCES if cle_q in q), None)
    if not source or re.sub(r"[^a-z0-9]", "", source.lower()) in re.sub(r"[^a-z0-9]", "", nom_refait.lower()):
        return None
    m = _ID_ANNEE_OU_NUMERO.search(nom_refait)
    if not m:
        return f"{nom_refait} {source}"
    return f"{nom_refait[:m.end()]} {source}{nom_refait[m.end():]}"


def _id_titres(arr: str, media: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """Titres connus du média : ceux de l'*arr, puis ceux de Seerr (TMDB) en français et en anglais."""
    titres = [media.get("title"), media.get("originalTitle")]
    titres += [a.get("title") for a in media.get("alternateTitles") or []]
    tmdb = media.get("tmdbId")
    if tmdb and SEERR_URL and SEERR_API_KEY:
        cache = ctx.setdefault("titres_seerr", {})
        if (arr, tmdb) not in cache:
            trouves: list[str] = []
            for langue in ("fr", "en"):
                try:
                    info = _seerr_get(f"{'movie' if arr == 'radarr' else 'tv'}/{tmdb}", language=langue) or {}
                except Exception as e:
                    log.warning("  Titres Seerr de %s illisibles (%s)", media.get("title"), e)
                    continue
                trouves += [info.get("title") or info.get("name"), info.get("originalTitle") or info.get("originalName")]
            cache[(arr, tmdb)] = trouves
        titres += cache[(arr, tmdb)]
    return list(dict.fromkeys(t for t in titres if t))


def _id_minimum(url: str, cle: str, qualite: str, ctx: dict[str, Any]) -> float:
    """Taille minimale de cette qualité dans l'*arr, en Mo par minute ; 0 si elle n'en a pas."""
    cache = ctx.setdefault("qualites", {})
    if url not in cache:
        cache[url] = {d["quality"]["name"]: d.get("minSize") or 0
                      for d in _arr_request("GET", url, cle, "qualitydefinition") or [] if d.get("quality")}
    return float(cache[url].get(qualite) or 0)


def _id_taille(videos: list[str]) -> int:
    total = 0
    for v in videos:
        try:
            total += os.path.getsize(v)
        except OSError:
            continue
    return total


def _id_code(url: str, cle: str, serie_id: int, records: list[dict[str, Any]]) -> str:
    """S01, ou S01E02 pour un seul épisode : la numérotation des épisodes de la file."""
    voulus = {r.get("episodeId") for r in records if r.get("episodeId")}
    eps = [e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []
           if e.get("id") in voulus]
    saisons = {e.get("seasonNumber") for e in eps}
    if len(saisons) != 1:
        return ""
    s = saisons.pop()
    return f"S{s:02d}E{eps[0]['episodeNumber']:02d}" if len(eps) == 1 else f"S{s:02d}"


def _id_confirmee(
    arr: str, url: str, cle: str, media_id: int, records: list[dict[str, Any]], t: dict[str, Any],
    release: str, ctx: dict[str, Any],
) -> tuple[str, str, dict[str, Any]] | str:
    """
    Identité confirmée (voir plus haut) : (nom refait, preuve, lecture de ce nom par
    l'*arr), ou la raison pour laquelle l'identité reste à vérifier à la main.
    """
    media = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media_id}") or {}
    annee = media.get("year") or None
    titres = _id_titres(arr, media, ctx)
    nom, reconnu = next(((n, r) for n in dict.fromkeys(x for x in (t.get("name") or "", release) if x)
                         for r in [_id_titre_reconnu(n, titres, annee)] if r), ("", None))
    if not reconnu:
        return (f"aucun titre connu de {media.get('title')} dans le nom, à la bonne année : seul l'identifiant "
                "de l'indexeur relie ce téléchargement au média")
    videos = _torrent_videos(t) or []
    if not videos:
        return "aucune vidéo dans le torrent"
    info = "parsedMovieInfo" if arr == "radarr" else "parsedEpisodeInfo"
    lu = _arr_request("GET", url, cle, "parse", params={"title": nom}) or {}
    qualite = (((lu.get(info) or {}).get("quality") or {}).get("quality") or {}).get("name") or ""
    duree = (media.get("runtime") or 0) * (max(1, len(records)) if arr == "sonarr" else 1)
    if duree and qualite:
        mini = _id_minimum(url, cle, qualite, ctx)
        par_minute = _id_taille(videos) / 1e6 / duree
        if mini and par_minute < mini:
            return (f"vidéos trop petites pour du {qualite} : {par_minute:.1f} Mo par minute attendue, "
                    f"{arr.capitalize()} en demande au moins {mini:g}")
    code = _id_code(url, cle, media_id, records) if arr == "sonarr" and not _ID_NUMERO.search(nom) else ""
    refait = _id_nom_refait(nom, media.get("title") or "", annee if arr == "radarr" else None, code, reconnu)
    attendus = {r.get("episodeId") for r in records if r.get("episodeId")}
    raison = ""
    for essai in dict.fromkeys(x for x in (refait, _id_avec_source(refait, qualite)) if x):
        p = _arr_request("GET", url, cle, "parse", params={"title": essai}) or {}
        cible = p.get("movie" if arr == "radarr" else "series") or {}
        lue = (((p.get(info) or {}).get("quality") or {}).get("quality") or {}).get("name") or ""
        if cible.get("id") != media_id:
            raison = f"{arr.capitalize()} ne relit pas le nom refait « {essai} » comme {media.get('title')}"
        elif arr == "sonarr" and not attendus <= {e.get("id") for e in p.get("episodes") or []}:
            raison = f"le nom refait « {essai} » ne couvre pas les épisodes de la file"
        elif lue != qualite:
            raison = f"le nom refait « {essai} » changerait la qualité lue ({qualite} → {lue})"
        else:
            an = [a for a in _id_annees(nom) if str(a) not in _id_mots(reconnu)]
            preuve = f"identité confirmée, « {reconnu} » dans « {nom} »" + (f", année {an[-1]}" if an else "")
            return essai, preuve, p
    return raison


# ── Assistant d'import, règle 2 : import par titre d'épisode ────────────────
#
# Sonarr range une vidéo d'après le numéro de son nom. Une release qui numérote
# autrement que TVDB est donc mal rangée : la version Netflix de Pokémon a retiré
# trois épisodes interdits (S01E18, E35, E38), et décale de 1 à 3 tous les
# suivants. « Tentacool and Tentacruel », 18e chez Netflix, finirait sous « Beauty
# and the Beach ». Quand Sonarr ne relie la release que par la prise, mais que ses
# vidéos portent les titres exacts d'épisodes, le titre fait foi : il prouve
# l'identité, et range chaque vidéo à sa place.

# Part minimale des vidéos reconnues par leur titre : en dessous, rien n'est importé.
_TITRES_PART_MIN = 0.8
# Un titre d'épisode plus court (lettres et chiffres) ne prouve rien.
_TITRES_LONGUEUR_MIN = 6
_TITRES_EPISODE_RE = re.compile(r"S(\d{1,2})E(\d{1,3})", re.IGNORECASE)
# Mots de scène qui peuvent précéder le titre : « S01E52.FiNAL.The.Breeding.Center.Secret ».
_TITRES_TETE_RE = re.compile(r"^(?:final|proper|repack|internal)+")


def _titre_cle(texte: str) -> str:
    """Titre comparable : sans casse, accents ni ponctuation, « & » lu « and »."""
    return _episode_title_key((texte or "").replace("&", " and "))


def _episode_by_title(nom: str, par_cle: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """
    L'épisode dont le titre ouvre ce qui suit SxxEyy dans le nom de la vidéo : le plus
    long des titres qui conviennent, s'il désigne un seul épisode (à défaut, un seul de
    la saison du nom). None sans titre reconnu : pour une vidéo de plusieurs épisodes
    (« S01E21-E22 »), le second numéro empêche déjà de lire un titre.
    """
    base = os.path.splitext(os.path.basename(nom))[0]
    m = _TITRES_EPISODE_RE.search(base)
    if not m:
        return None
    reste = _titre_cle(base[m.end():])
    essais = {reste, _TITRES_TETE_RE.sub("", reste)}
    titre = max((k for k in par_cle if len(k) >= _TITRES_LONGUEUR_MIN and any(e.startswith(k) for e in essais)),
                key=len, default="")
    episodes = par_cle.get(titre) or []
    if len(episodes) > 1:
        episodes = [e for e in episodes if e.get("seasonNumber") == int(m.group(1))]
    return episodes[0] if len(episodes) == 1 else None


def _titles_plan(
    url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any], media_id: int,
    ctx: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Ce que l'import par titre ferait de ce téléchargement, vidéo par vidéo. None si
    les titres ne suffisent pas : moins de _TITRES_PART_MIN des vidéos reconnues, ou
    deux vidéos pour un même épisode. Sinon, parmi les reconnues (épisodes de la prise,
    hors saison écartée par la règle 5) :
    - `vides` : l'épisode n'a pas de fichier ;
    - `mieux` : la vidéo est d'une qualité de rang supérieur dans le profil (480p →
      1080p) : elle remplace le fichier en place, comme un upgrade ;
    - `deja` : le fichier en place est d'une qualité au moins égale ;
    - `doute` : Sonarr ne permet pas de comparer (qualité inconnue du profil, pas de
      proposition d'import) : le fichier en place reste, et rien n'est jeté.
    La qualité d'une vidéo est celle que Sonarr lui donne à l'import (proposition
    d'import manuel). Le score de formats ne départage pas : celui d'un fichier en
    place dépend de son nom. Les fichiers YLAMARCH de Pokémon, en français mais
    renommés sans « VFF », comptent 0, et la version Netflix MULTi 85 : comparer les
    scores remplacerait 50 bons fichiers français.
    """
    videos = _torrent_videos(t) or []
    if not videos:
        return None
    episodes = _arr_request("GET", url, cle, "episode", params={"seriesId": media_id}) or []
    par_cle: dict[str, list[dict[str, Any]]] = {}
    for e in episodes:
        k = _titre_cle(e.get("title") or "")
        if len(k) >= _TITRES_LONGUEUR_MIN:
            par_cle.setdefault(k, []).append(e)
    attendus = {r["episodeId"] for r in records if r.get("episodeId")}
    ecartees = (ctx.get("ecartees") or {}).get(media_id) or set()
    reconnus: dict[str, dict[str, Any]] = {}
    for v in videos:
        e = _episode_by_title(v, par_cle)
        if e is not None and e["id"] in attendus and e.get("seasonNumber") not in ecartees:
            reconnus[v] = e
    if len(reconnus) < max(1, -(-len(videos) * _TITRES_PART_MIN // 1)):
        return None
    if len({e["id"] for e in reconnus.values()}) < len(reconnus):
        return None  # deux vidéos pour un même épisode : les titres ne départagent rien
    propositions = {it.get("path"): it for it in _arr_request(
        "GET", url, cle, "manualimport", timeout=300,
        params={"downloadId": dl.upper(), "filterExistingFiles": "false"}) or []}
    fichiers = {f["id"]: f for f in _arr_request("GET", url, cle, "episodefile", params={"seriesId": media_id}) or []}
    rang = _quality_rank(url, cle, (_arr_request("GET", url, cle, f"series/{media_id}") or {}).get("qualityProfileId"))

    def niveau(objet: dict[str, Any]) -> int | None:
        return rang.get(((objet.get("quality") or {}).get("quality") or {}).get("id"))

    plan: dict[str, Any] = {"videos": videos, "reconnus": reconnus, "propositions": propositions,
                            "vides": {}, "mieux": {}, "deja": {}, "doute": {}}
    for v, e in reconnus.items():
        proposition = propositions.get(v) or {}
        if not proposition.get("quality"):
            plan["doute"][v] = e  # sans qualité, Sonarr n'importerait pas
        elif not e.get("hasFile"):
            plan["vides"][v] = e
        else:
            r_video, r_place = niveau(proposition), niveau(fichiers.get(e.get("episodeFileId")) or {})
            if r_video is None or r_place is None:
                plan["doute"][v] = e
            elif r_video > r_place:
                plan["mieux"][v] = e
            else:
                plan["deja"][v] = e
    return plan


def _titles_done(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
                 media_id: int, ctx: dict[str, Any], lies: int) -> bool:
    """
    Un téléchargement importé en partie par titre d'épisode n'a-t-il plus rien à
    apporter ? Ses vidéos utiles sont dans la bibliothèque, les autres ne valent pas
    les fichiers en place. Il peut alors quitter la file comme un import complet.
    """
    if arr != "sonarr" or not lies or _assist_last(dl, "import-titles", False) is None:
        return False
    plan = _titles_plan(url, cle, dl, records, t, media_id, ctx)
    return plan is not None and not plan["vides"] and not plan["mieux"]


def _import_by_titles(
    url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any], media_id: int,
    ctx: dict[str, Any], verdict: dict[str, Any],
) -> tuple[dict[str, Any], bool] | None:
    """
    Règle 2, import par titre d'épisode : chaque vidéo reconnue par son titre est
    importée (hardlink) sous cet épisode, s'il est vide ou si elle vaut mieux que le
    fichier en place (_titles_plan). Si toutes ses vidéos sont reconnues et qu'aucune
    n'apporte rien, le téléchargement est confié à la règle 7. None si les titres ne
    suffisent pas.
    """
    dry = ctx["apercu"] or IMPORT_ASSIST_NOM_DRY_RUN or IMPORT_ASSIST_TITRES_DRY_RUN
    titre = records[0].get("title") or dl
    plan = _titles_plan(url, cle, dl, records, t, media_id, ctx)
    if plan is None:
        return None
    videos, reconnus = plan["videos"], plan["reconnus"]
    a_importer = {**plan["vides"], **plan["mieux"]}
    if not a_importer:
        if len(reconnus) < len(videos) or plan["doute"]:
            return None  # une vidéo non reconnue, ou impossible à comparer, apporte peut-être quelque chose
        siens = {e["id"] for e in reconnus.values()}
        if not _library_better("sonarr", url, cle, media_id, [r for r in records if r.get("episodeId") in siens], dl,
                               _jugement_arr(records[0])):
            return None  # à qualité égale, la release vaut peut-être mieux (une VF) : rien ne prouve le contraire
        # Tant que l'import par titre simule, la règle 7 qui en découle simule aussi.
        return _useless("sonarr", url, cle, dl, records, t, dict(ctx, apercu=True) if dry else ctx, verdict,
                        f"ses {len(videos)} vidéo(s), reconnues au titre exact de leur épisode, n'apportent rien : "
                        "chaque épisode a déjà un fichier de qualité au moins égale")
    decales = [(nom[m.start():], e) for v, e in sorted(reconnus.items())
               for nom in [os.path.splitext(os.path.basename(v))[0]] if (m := _TITRES_EPISODE_RE.search(nom))
               and (int(m.group(1)), int(m.group(2))) != (e.get("seasonNumber"), e.get("episodeNumber"))]
    details = (f"{len(reconnus)}/{len(videos)} vidéo(s) reconnue(s) au titre exact de leur épisode, "
               f"{len(plan['vides'])} importée(s) dans un épisode vide")
    if plan["mieux"]:
        _, e = sorted(plan["mieux"].items())[0]
        details += (f", {len(plan['mieux'])} à la place d'un fichier moins bon "
                    f"(S{e['seasonNumber']:02d}E{e['episodeNumber']:02d} « {e.get('title')} »)")
    if plan["deja"]:
        details += f", {len(plan['deja'])} laissée(s) : le fichier en place est de qualité au moins égale"
    if plan["doute"]:
        details += f", {len(plan['doute'])} laissée(s) faute de pouvoir les comparer au fichier en place"
    if decales:
        nom, e = decales[0]
        details += (f" ; {len(decales)} rangée(s) sous un autre numéro que celui de leur nom "
                    f"(« {nom[:50]} » → S{e['seasonNumber']:02d}E{e['episodeNumber']:02d} « {e.get('title')} »)")
    if len(reconnus) < len(videos):
        details += f" ; {len(videos) - len(reconnus)} sans épisode reconnu parmi ceux de la prise, à importer à la main"
    verdict.update(decision="import-titles", reason=details, files=len(a_importer))
    if _assist_seen(dl, "import-titles", dry):
        return verdict, False
    if not dry:
        entrees = [{"path": v, "seriesId": media_id, "episodeIds": [e["id"]], "quality": p["quality"],
                    "languages": p.get("languages") or [], "releaseGroup": p.get("releaseGroup") or "",
                    "indexerFlags": p.get("indexerFlags") or 0, "releaseType": "singleEpisode",
                    "downloadId": dl.upper()}
                   for v, e in sorted(a_importer.items()) for p in [plan["propositions"][v]]]
        # « copy » : hardlink depuis le torrent, qui continue de seeder. Un fichier en place
        # moins bon est remplacé, comme lors d'un upgrade.
        _arr_request("POST", url, cle, "command", json={"name": "ManualImport", "importMode": "copy", "files": entrees})
    _assist_record(dl, "sonarr", titre, "import-titles", details, dry, 2)
    _assist_log(2, "✓", "sonarr", titre, details, dry)
    return verdict, True


def _misnamed(
    arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
    media_id: int, ctx: dict[str, Any], verdict: dict[str, Any], ecarte: Any, illisible: bool = False,
) -> tuple[dict[str, Any], bool]:
    """
    Règle 2 sur un téléchargement bloqué « matched by ID », ou que l'*arr ne sait pas lire
    (`illisible`, _unparsable), dont rien n'est dans la bibliothèque. Le torrent prend le
    titre de la release, s'il désigne à lui seul ce média ; sinon un nom refait, si
    l'identité est confirmée (_id_confirmee), sous l'interrupteur de simulation de
    l'identité confirmée. Un téléchargement illisible suit aussi le sien. Avant tout,
    le détrompeur : rien n'est renommé si la release désigne une autre œuvre du même
    titre, ou peut en désigner une (_detrompeur).
    """
    dry = ctx["apercu"] or IMPORT_ASSIST_NOM_DRY_RUN
    if illisible:
        dry = dry or IMPORT_ASSIST_ILLISIBLE_DRY_RUN
        # Tant qu'elle est en simulation, rien de ce qui en découle n'agit (règle 7 comprise).
        if IMPORT_ASSIST_ILLISIBLE_DRY_RUN:
            ctx = dict(ctx, apercu=True)
    titre = records[0].get("title") or dl

    def signaler(decision: str, details: str) -> tuple[dict[str, Any], bool]:
        verdict.update(decision=decision, reason=details)
        if _assist_seen(dl, decision, dry):
            return verdict, False
        _assist_record(dl, arr, titre, decision, details, dry, 2)
        _assist_log(2, "⚠", arr, titre, details, dry)
        return verdict, True

    grabs = [g for g in (_arr_request("GET", url, cle, "history",
                                      params={"downloadId": records[0]["downloadId"], "pageSize": 50})
                         or {}).get("records") or []
             if g.get("eventType") == "grabbed" and g.get("sourceTitle")]
    if not grabs:
        return ecarte("aucun grab dans l'historique : rien ne prouve le média", 2, dry)
    release = max(grabs, key=lambda g: g.get("date") or "")["sourceTitle"]
    nom_actuel = t.get("name") or ""
    renomme = _assist_last(dl, "rename", False)

    suspects = _suspects(dl)
    if suspects:
        return signaler("rename-suspect", f"{', '.join(suspects[:3])} dans le torrent : release suspecte, "
                                          "rien n'est renommé")

    # Détrompeur : une release d'une autre œuvre du même titre, ou qui peut en être une,
    # n'est pas renommée ; l'*arr l'importerait sous ce média.
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media_id}") or {}
    publie = (max(grabs, key=lambda g: g.get("date") or "").get("data") or {}).get("publishedDate")
    detrompe = _detrompeur(arr, fiche, [release, nom_actuel], ctx, videos=_torrent_videos(t) or [], publie=publie)
    if detrompe.sens == "rien" and detrompe.sans_titre:
        # Le contrôle des prises simule : ce qu'il ferait est noté à part, la règle décide comme avant.
        _detrompe_note(dl, arr, titre, 2, f"{detrompe.sans_titre} → serait retirée de la file en liste noire, "
                                          "et mise en corbeille (contrôle des prises, en simulation)")
    if detrompe.sens in ("autre", "ambigu"):
        if not IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
            if detrompe.sens == "autre":
                return _wrong_work(arr, url, cle, dl, records, t, verdict, dry, f"détrompeur : {detrompe.raison}")
            # Seulement ambiguë : l'identifiant de l'indexeur la relie à ce média. À voir à la main.
            return ecarte(f"détrompeur : {detrompe.raison}", 2, dry)
        _detrompe_note(dl, arr, titre, 2, f"{detrompe.raison} → " + (
            "serait retirée de la file en liste noire, et mise en corbeille" if detrompe.sens == "autre"
            else "rien ne serait renommé, à voir à la main"))
    elif detrompe.sens == "inconnu" and not IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
        verdict.update(decision="rename-pending", reason=f"détrompeur : {detrompe.raison}, on attend")
        return verdict, False

    # Le nom à donner : le titre de la release, s'il désigne ce média sans l'aide de
    # l'identifiant ; sinon un nom refait, une fois l'identité confirmée sans lui.
    cible_nom, p, preuve = "", {}, ""
    if _sans_extension(release) != _sans_extension(nom_actuel):
        lu = _arr_request("GET", url, cle, "parse", params={"title": release}) or {}
        autre = lu.get("movie" if arr == "radarr" else "series") or {}
        if autre.get("id") == media_id:
            cible_nom, p = release, lu
        elif autre:
            return ecarte(f"le titre de la release désigne un autre média ({autre.get('title')})", 2, dry)
    elif renomme is not None:
        cible_nom = release  # déjà renommé avec le titre de la release : en attente, ou bloqué malgré tout
    if not cible_nom:
        confirme = _id_confirmee(arr, url, cle, media_id, records, t, release, ctx)
        if isinstance(confirme, str):
            # Sans titre de la série dans le nom, les titres des épisodes peuvent suffire.
            par_titres = _import_by_titles(url, cle, dl, records, t, media_id, ctx, verdict) if arr == "sonarr" else None
            return par_titres or ecarte(confirme, 2, dry)
        cible_nom, preuve, p = confirme
        dry = dry or IMPORT_ASSIST_IDENTITE_DRY_RUN
        # Tant que l'identité confirmée est en simulation, rien de ce qui en découle n'agit.
        if IMPORT_ASSIST_IDENTITE_DRY_RUN:
            ctx = dict(ctx, apercu=True)

    if _sans_extension(cible_nom) == _sans_extension(nom_actuel):
        if renomme is None:
            return ecarte(f"le torrent porte déjà le nom « {cible_nom} », que {arr.capitalize()} bloque pourtant", 2, dry)
        if time.time() - renomme < _NOM_DELAI:
            verdict.update(decision="rename-pending", reason="renommé à l'instant, pas encore relu par l'*arr")
            return verdict, False
        return signaler("rename-blocked", f"renommé {cible_nom}, mais {arr.capitalize()} le bloque toujours : "
                                          "import à faire à la main")

    cible = p.get("movie" if arr == "radarr" else "series") or {}
    if arr == "sonarr":
        attendus = {r["episodeId"] for r in records if r.get("episodeId")}
        if not attendus <= {e.get("id") for e in p.get("episodes") or []}:
            return ecarte("le titre de la release ne couvre pas les épisodes de la file", 2, dry)
        saison = (p.get("parsedEpisodeInfo") or {}).get("seasonNumber")
        if saison in ((ctx.get("ecartees") or {}).get(media_id) or set()):
            return ecarte(f"règle 5 : la saison {saison} demandée est une autre saison TVDB", 2, dry)
    q = _arr_request("GET", url, cle, "parse", params={"title": t.get("name") or ""}) or {}
    actuel = q.get("movie" if arr == "radarr" else "series") or {}
    if actuel and actuel.get("id") != media_id:
        return ecarte(f"le nom du torrent désigne un autre média ({actuel.get('title')})", 2, dry)

    # Le score que l'*arr donnera à la release : les langues des MULTi de son indexeur, et sa taille.
    indexeur = (records[0].get("indexer") or "").lower()
    multi: list[int] = []
    if indexeur and _MULTI_ARR.search(cible_nom):
        multi = _indexers_multi(url, cle)["nom"].get(indexeur) or []
    p = _in_context(arr, p, cible_nom, _quality_profile(url, cle, cible.get("qualityProfileId")), multi,
                    records[0].get("size") or 0)
    # Règle 7 : un autre import a pu passer devant entre-temps — l'*arr refuserait alors celui-ci.
    # Le nom retenu peut ne dire ni la langue ni la qualité : il ne juge pas la release à lui seul.
    lecture = p.get("parsedMovieInfo" if arr == "radarr" else "parsedEpisodeInfo") or {}
    mieux = _library_better(arr, url, cle, media_id, records, dl, _jugement_arr(records[0]),
                            _jugement_arr(dict(p, quality=lecture.get("quality"))))
    if mieux:
        en_place, lue = mieux
        return _useless(arr, url, cle, dl, records, t, ctx, verdict,
                        f"la bibliothèque a déjà mieux ({en_place}) que la release {release} ({lue})")
    # Un orphelin a perdu son média dans l'*arr : relu sous le bon nom, il serait reconnu,
    # mais l'import partirait sans film ni série (Import() n'utilise que celui du suivi).
    if records[0].get("orphelin"):
        return signaler("rename-orphan", f"{arr.capitalize()} a détaché ce téléchargement de son média : "
                                         "renommer ne suffirait plus, import manuel à faire")

    nom = f"{cible.get('title')} ({cible.get('year')})" if arr == "radarr" else cible.get("title")
    preuve = preuve or f"le titre de la release désigne bien {nom}"
    if illisible:
        preuve = f"{arr.capitalize()} ne lit pas le nom du téléchargement (« Unable to parse file »), {preuve}"
    details = f"{preuve} : torrent renommé {cible_nom} → {arr.capitalize()} l'importera seul"
    verdict.update(decision="rename", reason=details, release=cible_nom)
    if _assist_seen(dl, "rename", dry):
        return verdict, False
    if not dry:
        try:
            _qbit_post("rename", {"hash": dl, "name": cible_nom})
        except Exception as e:
            return signaler("rename-failed", f"renommage en {cible_nom} impossible ({e}) : import à faire à la main")
    _assist_record(dl, arr, titre, "rename", details, dry, 2)
    _assist_log(2, "✓", arr, titre, details, dry)
    return verdict, True


# ── Assistant d'import, règle 7 : téléchargement inutile ────────────────────
#
# Un téléchargement fini que l'*arr n'importera jamais, parce que la
# bibliothèque a déjà mieux : un pack qui n'améliore aucun épisode, ou un
# upgrade dépassé par un autre arrivé entre-temps. Il reste bloqué dans la file
# indéfiniment, et Jellyfin, qui lit les dossiers de téléchargement, le montre
# en double. La règle le retire de la file, sans blacklist : l'*arr ne le
# reprendra pas, puisqu'il n'est pas un upgrade. Le torrent part en corbeille,
# où il continue de seeder. Rien n'est supprimé. La règle 6 lui confie aussi un
# téléchargement mort dont la bibliothèque a déjà mieux : inutile de le remplacer.
# Une vidéo unique refusée n'émet aucun event : seul le passage de renfort la voit.
#
# Pas de preuve, pas de geste : rien n'est jeté sur la foi d'un seul nom. La release est
# comparée au fichier en place d'après tous les jugements que l'*arr en a rendus, à
# commencer par celui de la prise (_library_better). S'ils ne concordent pas, le
# téléchargement suit son cours : l'*arr l'importe, ou le refuse après avoir lu son audio.
# Ce refus-là vaut preuve, sauf pour ce qu'il n'a pas pu lire (_refusal_doubt).
#
# Le filet hors file. La corbeille attend un signal : un event sur un fichier de la
# bibliothèque, une ligne de file. Un signal raté n'est jamais rattrapé, et le
# torrent reste rangé « après import » sans plus servir à rien : un import refusé
# puis sorti de la file, un upgrade passé avant que l'index connaisse le fichier.
# Le filet regarde l'état réel, à chaque passage.

# Au plus tant de torrents par passage : une telle vague serait suspecte.
_INUTILE_HORS_FILE_MAX = 10

# Le nom que Sonarr et Radarr donnent à une qualité qu'ils n'ont pas su lire.
_QUALITE_INCONNUE = "Unknown"

_INUTILE_REJET = re.compile(r"not an upgrade|not a custom format upgrade|not a quality revision upgrade",
                            re.IGNORECASE)
_INUTILE_ECHANTILLON = re.compile(r"\bsample\b", re.IGNORECASE)


def _rejected_as_no_upgrade(records: list[dict[str, Any]]) -> int:
    """
    Nombre de vidéos que l'*arr a refusées parce que la bibliothèque a déjà mieux,
    si c'est le cas de toutes ; 0 sinon. Un échantillon refusé comme tel ne compte
    pas. Pour plusieurs vidéos, la file donne une entrée de statut par fichier, plus
    un en-tête ; pour une seule, une entrée au nom du téléchargement, parfois sans
    extension.
    """
    titre = records[0].get("title")
    refus = [s.get("messages") or [] for s in records[0].get("statusMessages") or []
             if s.get("title") == titre or os.path.splitext(s.get("title") or "")[1].lower() in VIDEO_EXTENSIONS]
    refus = [m for m in refus if not any(_INUTILE_ECHANTILLON.search(x) for x in m)]
    if refus and all(any(_INUTILE_REJET.search(x) for x in m) for m in refus):
        return len(refus)
    return 0


def _quality_rank(url: str, cle: str, profil: int | None) -> dict[int, int]:
    """Rang de chaque qualité du profil, de la plus basse à la plus haute ; les qualités d'un groupe partagent son rang."""
    items = ((_arr_request("GET", url, cle, f"qualityprofile/{profil}") or {}).get("items") or []) if profil else []
    return {q["quality"]["id"]: i for i, item in enumerate(items) for q in [item, *(item.get("items") or [])]
            if q.get("quality")}


def _upgrade_rules(url: str, cle: str, profil: int | None) -> dict[str, Any]:
    """
    Ce qui fait un upgrade pour l'*arr, d'après le profil :
    - le rang de chaque qualité, celles d'un groupe partageant son rang ;
    - si les upgrades sont permis ;
    - le seuil, en rang et en score de formats, au-delà duquel un fichier n'est plus remplacé ;
    - l'écart minimal de score entre deux releases de même rang : au moins 1, comme l'*arr ;
    - l'id de chaque qualité d'après son nom (le payload de prise ne donne que le nom), et
      la note de chaque format du profil.
    """
    p = (_arr_request("GET", url, cle, f"qualityprofile/{profil}") or {}) if profil else {}
    items = p.get("items") or []
    membres = [(i, q["quality"]) for i, item in enumerate(items) for q in [item, *(item.get("items") or [])]
               if q.get("quality")]
    rangs = {q["id"]: i for i, q in membres}
    seuil = p.get("cutoff")
    rang_seuil = next((i for i, item in enumerate(items)
                       if seuil is not None and seuil in (item.get("id"), (item.get("quality") or {}).get("id"))), None)
    return {"rangs": rangs, "upgrades": p.get("upgradeAllowed", True), "rang_seuil": rang_seuil,
            "score_seuil": p.get("cutoffFormatScore") or 0, "ecart": max(1, p.get("minUpgradeFormatScore") or 0),
            "qualites": {q.get("name"): q["id"] for _, q in membres if q.get("name")},
            "notes": {f.get("format"): f.get("score") or 0 for f in p.get("formatItems") or [] if f.get("score")}}


def _upgrade_closed(regles: dict[str, Any], r: int, s: int) -> str:
    """Pourquoi l'*arr ne remplacerait plus un fichier (rang `r`, score `s`), quelle que soit la release ; « » sinon."""
    if not regles["upgrades"]:
        return "upgrades désactivés dans le profil"
    if regles["rang_seuil"] is not None and r >= regles["rang_seuil"] and s >= regles["score_seuil"]:
        return "seuil du profil atteint"
    return ""


def _upgrade_refuse(regles: dict[str, Any], r: int, s: int, r_release: int, score: int) -> str | None:
    """
    Pourquoi l'*arr ne prendrait pas une release (qualité de rang `r_release`, score
    `score`) pour remplacer un fichier en place (rang `r`, score `s`), d'après les règles
    du profil (_upgrade_rules) : None s'il la prendrait, « » quand le fichier a une
    meilleure qualité, ou un score au moins égal.
    """
    ferme = _upgrade_closed(regles, r, s)
    if ferme:
        return ferme
    if r < r_release or (r == r_release and score >= s + regles["ecart"]):
        return None
    if r == r_release and score > s:
        return f"un upgrade demande {regles['ecart']} points de plus"
    return ""


def _release_rank(regles: dict[str, Any], jugement: dict[str, Any]) -> int | None:
    """Rang dans le profil de la qualité d'une release (_jugement_arr), par son id, sinon par son nom ; None hors profil."""
    qid = jugement.get("qualite_id")
    return regles["rangs"].get(qid if qid is not None else regles["qualites"].get(jugement.get("qualite")))


def _files_in_place(arr: str, url: str, cle: str, media_id: int, episodes: set[int]) -> list[dict[str, Any] | None]:
    """
    Le fichier en place du film, ou de chacun de ces épisodes (None pour un épisode qui
    n'en a pas). Vide si on ne peut pas le dire : aucun épisode, ou l'un d'eux inconnu.
    """
    if arr == "radarr":
        return list(_arr_request("GET", url, cle, "moviefile", params={"movieId": media_id}) or [])
    fichiers = {f["id"]: f for f in _arr_request("GET", url, cle, "episodefile", params={"seriesId": media_id}) or []}
    trouves = [e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": media_id}) or []
               if e.get("id") in episodes]
    return [fichiers.get(e.get("episodeFileId")) for e in trouves] if len(trouves) == len(episodes) else []


def _library_better(arr: str, url: str, cle: str, media_id: int, records: list[dict[str, Any]], dl: str,
                    *autres: dict[str, Any] | None) -> tuple[str, str] | None:
    """
    La preuve que la bibliothèque a déjà au moins aussi bien que ce téléchargement :
    (le fichier en place, la release telle que l'*arr l'a jugée) ; None sans preuve, et
    rien n'est alors jeté.

    L'*arr juge une release sur un nom, et ce nom change en route : le titre du tracker à
    la prise, avec les langues de son indexeur ; celui du torrent dans la file ; celui que
    la règle 2 lui referait. La preuve part du jugement de la prise, noté dans son
    historique ; `autres` : ceux qu'il a rendus depuis (_jugement_arr). Pour chaque
    fichier que l'*arr remplacerait encore (_upgrade_closed), tous doivent refuser la
    release, dont un au moins sur une qualité connue : « Unknown » veut dire que l'*arr
    n'a pas su lire le nom, et la langue y manque peut-être aussi.

    L'autre monde, le 14 décembre 2026 : sa VF, notée 1710 à la prise, a été jetée sur le
    nom interne du torrent, « L'autre monde S01 intégrale-NoTag » (Unknown, -20), alors
    que la bibliothèque n'avait que du japonais, à 80.

    La règle suivie est celle de l'*arr, d'après le profil. The Greatest Hits, le
    29 novembre 2026 : la VOSTFR en place notait 51, la MULTi morte 70, et Radarr exige 20
    points de plus. Pour une série, chaque épisode de `records` doit avoir un tel fichier.
    """
    prise = _jugement_arr(_grab_history(url, cle, dl))
    if not prise:
        return None
    jugements = [prise, *(j for j in autres if j)]
    en_place = _files_in_place(arr, url, cle, media_id, {r["episodeId"] for r in records if r.get("episodeId")})
    if not en_place:
        return None
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media_id}") or {}
    regles = _upgrade_rules(url, cle, fiche.get("qualityProfileId"))
    lisible = any(j["qualite"] != _QUALITE_INCONNUE for j in jugements)
    raisons: set[str] = set()
    for f in en_place:
        r = regles["rangs"].get((((f or {}).get("quality") or {}).get("quality") or {}).get("id"))
        s = (f or {}).get("customFormatScore")
        if r is None or s is None:
            return None
        ferme = _upgrade_closed(regles, r, s)
        if ferme:
            raisons.add(ferme)
            continue
        for j in jugements:
            r_release = _release_rank(regles, j)
            refus = _upgrade_refuse(regles, r, s, r_release, j["score"]) if r_release is not None else None
            if refus is None or not lisible:
                return None
            if refus:
                raisons.add(refus)
    f = en_place[0]
    return (f"{f['quality']['quality']['name']}, score {f['customFormatScore']}"
            + (f", pour les {len(en_place)} épisodes" if len(en_place) > 1 else "")
            + (f", {' ; '.join(sorted(raisons))}" if raisons else ""),
            " ; ".join(dict.fromkeys(f"{j['qualite']}, score {j['score']}" for j in jugements)))


def _refusal_doubt(arr: str, url: str, cle: str, dl: str, media_id: int, records: list[dict[str, Any]]) -> str:
    """
    L'*arr a refusé chaque vidéo d'un téléchargement : son refus dément-il ce que la prise
    annonçait ? Le constat s'il ne le prouve pas, et si elle apportait du français à un
    fichier en place qui n'en a pas ; « » sinon.

    À l'import, l'*arr lit la langue des pistes audio, si elles la disent ; sinon il s'en
    remet aux noms, puis à la langue originale. Une VF aux pistes sans langue passe alors
    pour une VO, et la langue originale, lue seule, ne prouve rien. Une autre langue, si :
    Dragon Ball Super Beerus, le 24 décembre 2026, annoncé en français, avait huit pistes
    audio, dont aucune en français. Quant aux sous-titres, l'*arr ne les lit jamais : une
    VOSTFR passe pour une VO si le nom de ses fichiers ne le dit pas.
    """
    prise = _jugement_arr(_grab_history(url, cle, dl))
    if not prise:
        return ""
    marques = set(_vostfr_formats(url, cle).values())
    vf = _LANGUE_FRENCH in prise["langues"]
    if not vf and not marques & set(prise["formats"]):
        return ""

    def sans_ce_francais(f: dict[str, Any]) -> bool:
        """Le fichier en place n'a pas ce que la prise annonçait, d'après ses pistes et le jugement de l'*arr."""
        audio, sous = _pistes_francaises(f.get("mediaInfo")) or (False, False)
        audio = audio or _LANGUE_FRENCH in {x.get("id") for x in f.get("languages") or []}
        sous = sous or bool(marques & {c.get("name") for c in f.get("customFormats") or []})
        return not audio and (vf or not sous)

    en_place = _files_in_place(arr, url, cle, media_id, {r["episodeId"] for r in records if r.get("episodeId")})
    if not any(f and sans_ce_francais(f) for f in en_place):
        return ""
    if _library_better(arr, url, cle, media_id, records, dl):
        return ""  # moins bonne même en tenant sa promesse : la résolution passe avant la langue dans le profil 4K
    nom = arr.capitalize()
    if not vf:
        return (f"la prise annonçait une VOSTFR, {nom} la refuse sans lire ses sous-titres, et un fichier en place n'a "
                "aucun français : à voir à la main")
    lues = {x.get("id") for v in _arr_request("GET", url, cle, "manualimport", timeout=300,
                                              params={"downloadId": dl.upper(), "filterExistingFiles": "false"}) or []
            for x in v.get("languages") or []}
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media_id}") or {}
    if lues - {_LANGUE_INCONNUE, (fiche.get("originalLanguage") or {}).get("id")}:
        return ""  # l'*arr a lu les pistes, et refuse en connaissance de cause
    return (f"la prise annonçait du français, que {nom} ne trouve pas dans ses vidéos (pistes sans langue ?), et un "
            "fichier en place n'en a pas : à voir à la main")


def _useless(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
             ctx: dict[str, Any], verdict: dict[str, Any], constat: str, arreter: bool = False) -> tuple[dict[str, Any], bool]:
    """
    Règle 7 : retire de la file, sans blacklist, un téléchargement qui n'apporterait
    rien, et le met en corbeille. Il y continue de seeder, sauf `arreter` : un
    téléchargement mort n'a rien à seeder. Une ligne sans id : il n'est déjà plus
    dans la file (run_forgotten).
    """
    dry = ctx["apercu"] or IMPORT_ASSIST_INUTILE_DRY_RUN
    titre = records[0].get("title") or dl
    en_file = bool(records[0].get("id"))
    corbeille = "en corbeille et arrêté : il n'a rien à seeder" if arreter else "en corbeille, où il continue de seeder"
    details = f"{constat} → {'retiré de la file sans blacklist, ' if en_file else ''}{corbeille}"
    verdict.update(decision="useless", reason=details)
    if _assist_seen(dl, "useless", dry):
        return verdict, False
    if not dry:
        if en_file:
            _arr_request("DELETE", url, cle, f"queue/{records[0]['id']}",
                         params={"removeFromClient": "false", "blocklist": "false", "skipRedownload": "true"})
        if not _assist_trash(t, arreter=arreter):
            details = (f"{constat} → {'retiré de la file sans blacklist ; ' if en_file else ''}laissé dans sa catégorie, "
                       "son dossier est aussi celui d'un autre torrent")
            verdict["reason"] = details
    _assist_record(dl, arr, titre, "useless", details, dry, 7)
    _assist_log(7, "✓", arr, titre, details, dry)
    return verdict, True


def _wrong_work(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
                verdict: dict[str, Any], dry: bool, constat: str) -> tuple[dict[str, Any], bool]:
    """
    Règle 2, détrompeur : un téléchargement qui désigne une autre œuvre du même titre ne
    sera jamais celui de ce média. Il sort de la file en liste noire, pour ce média
    seulement : la même release reste à prendre pour l'autre œuvre, et l'*arr ne la
    reprend pas à sa prochaine recherche. Aucune recherche n'est relancée, comme aux
    règles 4 et 7. Il part en corbeille, arrêté, sauf un fini ou un privé entamé, qui
    continue de seeder (_must_seed). Une ligne sans id : il n'est déjà plus dans la file.
    """
    titre = records[0].get("title") or dl
    seeder = _must_seed(t)
    en_file = bool(records[0].get("id"))
    retrait = "retiré de la file en liste noire, " if en_file else ""
    details = f"{constat} → {retrait}" + (
        "en corbeille, où il continue de seeder" if seeder else "en corbeille, arrêté")
    verdict.update(decision="wrong-work", reason=details)
    if _assist_seen(dl, "wrong-work", dry):
        return verdict, False
    if not dry:
        if not seeder:
            _qbit_post("stop", {"hashes": dl})  # tout de suite : il ne télécharge plus rien
        if en_file:
            _arr_request("DELETE", url, cle, f"queue/{records[0]['id']}",
                         params={"removeFromClient": "false", "blocklist": "true", "skipRedownload": "true"})
        if not _assist_trash(t, arreter=not seeder):
            details = (f"{constat} → {retrait}laissé dans sa catégorie{'' if seeder else ', arrêté'} : "
                       "son dossier est aussi celui d'un autre torrent")
            verdict["reason"] = details
    _assist_record(dl, arr, titre, "wrong-work", details, dry, 2)
    _assist_log(2, "✓", arr, titre, details, dry)
    return verdict, True


# Une release piégée n'a souvent aucun grab à son identifiant : le hash annoncé par
# l'indexeur n'est pas celui du torrent reçu. Son grab se retrouve alors à son nom,
# parmi les prises récentes du média dont le hash n'est celui d'aucun torrent.
_PIEGE_JOURS = 14


def _trap_grab(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
               ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Le grab de cette release, par son identifiant, sinon par son nom (voir plus haut) ; None s'il est introuvable."""
    rep = _arr_request("GET", url, cle, "history", params={"downloadId": dl.upper(), "pageSize": 50}) or {}
    grabs = [g for g in rep.get("records") or [] if g.get("eventType") == "grabbed"]
    if not grabs:
        route, cle_media = ("history/movie", "movieId") if arr == "radarr" else ("history/series", "seriesId")
        media = records[0].get(cle_media)
        if not media:
            return None
        depuis = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - _PIEGE_JOURS * 86400))
        grabs = [g for g in _arr_request("GET", url, cle, route, params={cle_media: media}) or []
                 if g.get("eventType") == "grabbed" and (g.get("date") or "") >= depuis
                 and _nom_compact(g.get("sourceTitle") or "") == _nom_compact(t.get("name") or "")
                 and (g.get("downloadId") or "").lower() not in ctx["torrents"]]
    return max(grabs, key=lambda g: g.get("date") or "") if grabs else None


def _nom_compact(nom: str) -> str:
    """Un nom de release sans extension, ponctuation, espaces ni accents : « DDP5 1 » et « DDP 5.1 » se valent."""
    base, ext = os.path.splitext(nom)
    return "".join(_id_ascii(base if ext.lower() in VIDEO_EXTENSIONS | _NOM_SUSPECTS else nom))


def _trapped(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], t: dict[str, Any],
             ctx: dict[str, Any], verdict: dict[str, Any], pieges: list[str]) -> tuple[dict[str, Any], bool]:
    """
    Règle 7, release piégée : aucune vidéo, mais un exécutable ou un script. Le
    réglage « Fail Downloads » de l'*arr ne s'applique pas quand il ne relie pas le
    téléchargement à son grab. Le grab est marqué échoué dans l'*arr (liste noire,
    nouvelle recherche s'il est réglé pour), et le torrent part en corbeille, arrêté.
    Rien n'est supprimé : les fichiers partent au vidage de la corbeille.
    """
    dry = ctx["apercu"] or IMPORT_ASSIST_PIEGE_DRY_RUN
    titre = records[0].get("title") or dl
    grab = _trap_grab(arr, url, cle, dl, records, t, ctx)
    if grab:
        geste = (f"grab ({(grab.get('data') or {}).get('indexer') or 'indexeur inconnu'}) marqué échoué dans "
                 f"{arr.capitalize()}, qui met la release en liste noire")
    else:
        geste = f"aucun grab de ce nom dans {arr.capitalize()} pour la liste noire"
    constat = f"{', '.join(pieges[:3])} et aucune vidéo : release piégée"
    details = f"{constat} → {geste}, torrent arrêté et mis en corbeille"
    verdict.update(decision="trap", reason=details)
    if _assist_seen(dl, "trap", dry):
        return verdict, False
    if not dry:
        if grab:
            _arr_request("POST", url, cle, f"history/failed/{grab['id']}", retries=0)
        if not _assist_trash(t, arreter=True):
            details = f"{constat} → {geste} ; torrent arrêté, laissé dans sa catégorie : son dossier est aussi celui d'un autre torrent"
            verdict["reason"] = details
    _assist_record(dl, arr, titre, "trap", details, dry, 7)
    _assist_log(7, "⚠", arr, titre, details, dry)
    return verdict, True


def _no_longer_used(t: dict[str, Any]) -> tuple[str, str, str, str, bool] | None:
    """
    L'*arr qui a pris ce torrent, le constat, et la preuve qu'il ne sert plus, si la
    bibliothèque n'en utilise plus rien et a tout par d'autres fichiers ; None sinon. La
    preuve manque quand rien ne dit que ces fichiers valent la release (_library_better) :
    une VF peut avoir cédé sa place à une VO. Les inodes sont lus sur le disque, pas dans
    l'index : un import à la main n'y figure qu'à la sync suivante.
    """
    for arr, url, cle in _assist_arrs():
        rep = _arr_request("GET", url, cle, "history",
                           params={"downloadId": t["hash"].upper(), "pageSize": 200, "eventType": 1}) or {}
        grabs = [g for g in rep.get("records") or [] if g.get("eventType") == "grabbed"]
        if grabs:
            break
    else:
        return None  # jamais pris par un *arr : un ajout manuel
    cle_media, route = ("movieId", "movie") if arr == "radarr" else ("seriesId", "series")
    media = grabs[0].get(cle_media)
    dossier = (_arr_request("GET", url, cle, f"{route}/{media}") or {}).get("path") if media else ""
    inodes = set(scan_video_files(dossier)) if dossier else set()
    videos = _torrent_videos(t)
    # Rien à juger, ou bibliothèque absente (montage perdu) : on ne conclut rien.
    if not videos or not inodes or any(os.stat(v).st_ino in inodes for v in videos):
        return None
    en_place = _files_in_place(arr, url, cle, media, {g["episodeId"] for g in grabs if g.get("episodeId")})
    if not en_place or not all(f and os.path.exists(f.get("path") or "") for f in en_place):
        return None
    constat = (f"hors de la file, aucune de ses {len(videos)} vidéo(s) n'est dans la bibliothèque, "
               "qui a déjà tout par d'autres fichiers")
    mieux = _library_better(arr, url, cle, media, grabs, t["hash"])
    if mieux:
        return arr, url, cle, f"{constat}, au moins aussi bons ({mieux[0]}) que la release ({mieux[1]})", True
    prise = _jugement_arr(_grab_history(url, cle, t["hash"]))
    note = f"{prise['qualite']}, score {prise['score']} à la prise" if prise else "prise sans note"
    return arr, url, cle, f"{constat}, mais rien ne prouve qu'ils valent la release ({note})", False


def _useless_doubt(arr: str, dl: str, titre: str, verdict: dict[str, Any], constat: str,
                   ctx: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Le torrent ne sert plus, mais vaut peut-être mieux que ce qui l'a remplacé : il reste, et c'est dit une seule fois."""
    dry = ctx["apercu"] or IMPORT_ASSIST_INUTILE_DRY_RUN
    details = f"{constat} → laissé en place, à voir à la main"
    verdict.update(decision="useless-doubt", reason=details)
    if _assist_last(dl, "useless-doubt", dry) is not None:
        return verdict, False
    _assist_record(dl, arr, titre, "useless-doubt", details, dry, 7)
    _assist_log(7, "⚠", arr, titre, details, dry)
    return verdict, True


def run_forgotten(en_file: set[str], ctx: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """
    Règle 7, le filet hors file : un torrent fini depuis plus de CLEANUP_GRACE_HOURS,
    rangé dans une catégorie après import, qu'un *arr a pris et que la bibliothèque
    n'utilise plus. Il part en corbeille, où il continue de seeder. Un torrent qui en
    est déjà sorti n'y retourne pas : quelqu'un l'a voulu. Sans la preuve que la
    bibliothèque a au moins aussi bien, il reste, et c'est dit une fois (`useless-doubt`).
    Retourne (verdicts, journalisés maintenant).
    """
    try:
        rangees: set[str] = set()
        for arr, url, cle in _assist_arrs():
            clients = _arr_request("GET", url, cle, "downloadclient") or []
            rangees |= {c for c in (_imported_category(clients, x.get("name") or "") for x in clients) if c}
    except Exception as e:
        log.error("  ⚠ [%s] clients des *arr illisibles (%s)", _regle(7), e)
        return [], 0
    # L'index écarte d'emblée la plupart des torrents, sans appel à l'*arr.
    with _db_lock:
        with get_db() as conn:
            utilises = {r[0] for r in conn.execute("SELECT DISTINCT torrent_hash FROM files WHERE path LIKE '/data/Media/%' "
                                                   "AND stale = 0 AND torrent_hash IS NOT NULL")}
            sortis = {r[0] for r in conn.execute("SELECT DISTINCT torrent_hash FROM cleanup_log")}
    limite = time.time() - CLEANUP_GRACE_HOURS * 3600
    candidats = sorted(
        (t for h, t in ctx["torrents"].items()
         if t.get("category") in rangees and (t.get("progress") or 0) >= 1 and 0 < (t.get("completion_on") or 0) <= limite
         and h not in en_file and h not in utilises and h not in sortis),
        key=lambda t: t["completion_on"],
    )
    verdicts: list[dict[str, Any]] = []
    nouveaux = attente = 0
    for t in candidats:
        dl, titre = t["hash"].lower(), t.get("name") or t["hash"]
        try:
            inutile = _no_longer_used(t)
            if not inutile:
                continue
            if nouveaux >= _INUTILE_HORS_FILE_MAX:
                attente += 1
                continue
            arr, url, cle, constat, prouve = inutile
            verdict = {"arr": arr, "download_id": dl, "title": titre}
            if prouve:
                verdict, nouveau = _useless(arr, url, cle, dl, [{"title": titre}], t, ctx, verdict, constat)
            else:
                verdict, nouveau = _useless_doubt(arr, dl, titre, verdict, constat, ctx)
        except Exception as e:
            # Un torrent en erreur n'empêche pas de traiter les suivants.
            log.error("  ⚠ [%s] %s en erreur (%s)", _regle(7), titre, e)
            continue
        verdicts.append(verdict)
        nouveaux += nouveau
    if attente:
        log.info("  [%s] %d autre(s) torrent(s) inutile(s) attendront le passage suivant", _regle(7), attente)
    return verdicts, nouveaux


# ── Assistant d'import, règle 4 : packs de saison partiels ──────────────────
#
# Sonarr prend tout « S01 » pour la saison entière. Un pack qui n'en contient
# qu'une partie (une moitié de saison TVDB, une « Part 1 ») passe donc pour
# complet, et un vrai pack complet est ensuite refusé : il n'améliore pas les
# épisodes déjà là. La règle lit la liste des fichiers dès le grab ; s'il manque
# des épisodes, le torrent est arrêté avant d'avoir téléchargé et remplacé par un
# pack complet trouvé dans Prowlarr. Après import, elle sert de filet.

# Un torrent privé déjà entamé n'est jamais arrêté (hit-and-run) : au-delà de
# cette part téléchargée, on le laisse finir et la règle reprend après l'import.
_PACK_STOP_MAX_PROGRESS = 0.02
# Un magnet n'a pas encore sa liste de fichiers au grab : délai d'attente.
_PACK_METADATA_WAIT = 120
# Sources minimum d'un pack candidat.
_PACK_MIN_SEEDERS = 3
# .torrent lus au plus par recherche : chaque lecture passe par un tracker.
_PACK_MAX_TORRENTS = 4
# Remplacements réels au plus par saison sur la période : au-delà, la saison
# tourne en rond (numérotation, releases mal nommées) et revient à la main.
_PACK_MAX_ATTEMPTS = 2
_PACK_ATTEMPTS_WINDOW = 7 * 24 * 3600
# Au-delà, un pack n'est pas analysé : chaque vidéo coûte un /parse à Sonarr.
_PACK_MAX_FILES = 300
_PACK_TORRENT_MAX_BYTES = 20 * 1024 * 1024
# Un torrent arrêté par une vérification restée sans verdict (service redémarré
# pendant la recherche) est relancé par le passage de renfort, passé ce délai.
_PACK_RECOVER_AFTER = 1800
# Recherches Prowlarr simultanées par process : l'arrêt du torrent, lui, n'attend pas.
_pack_slots = threading.BoundedSemaphore(2)
# Saisons trouées : une série ajoutée, une saison demandée depuis ce délai ont eu la
# recherche de Sonarr, qui prend une minute (American Dragon : demandée à 23:18:00,
# releases prises à 23:18:33 et 23:18:57). Pour une série déjà diffusée, ce qui manque
# ensuite manque pour de bon : le RSS n'apporte que des nouveautés.
_TROUS_ATTENTE_DEMANDE = 2 * 3600
# Un épisode n'est un trou que diffusé depuis ce délai : sa release à l'unité arrive
# par le RSS dans les heures qui suivent la diffusion.
_TROUS_ATTENTE_DIFFUSION = 24 * 3600
# Une saison déjà examinée ne l'est de nouveau qu'après ce délai.
_TROUS_REPRISE = 3 * 86400
# Saisons cherchées au plus par passage : chaque recherche interroge tous les indexeurs.
_TROUS_MAX_PAR_PASSAGE = 2
# VO de dernier recours : une release sous le score minimum du profil, qui en exige du
# français. Elle ne comble qu'un épisode diffusé depuis ce délai : la VOSTFR d'une
# nouveauté arrive souvent dans les jours qui suivent sa diffusion.
_TROUS_ATTENTE_VO = 3 * 86400
# Trous cherchés à l'unité au plus, par saison et par examen : chaque recherche
# interactive de Sonarr interroge tous les indexeurs.
_TROUS_VO_MAX = 5
# Le plancher d'une VO de dernier recours ne dépasse pas ce score. Un minimum positif exige
# du français (Opti à 10 000 : une VOSTFR au moins). Dans Opti, les formats négatifs qui
# touchent une VO sont BR-DISK et Extras (-100 000) : les autres exigent le français.
_VO_PLANCHER = 0
# Le refus de Sonarr (« … below Series profile minimum … ») et de Radarr (« … below Movie's
# profile minimum … ») pour un score sous le minimum du profil.
_REFUS_MINIMUM = "profile minimum"
# Saisons trouées, examen à la fin de la recherche de Sonarr : un regard toutes les tant de
# secondes ; la marge laisse ses prises entrer dans la file ; seules les demandes changées
# dans la fenêtre sont regardées, le passage de renfort prend les autres.
_VEILLE_INTERVALLE = 300
_VEILLE_MARGE = 180
_VEILLE_FENETRE = 3 * 3600
# Les commandes de Sonarr qui cherchent des releases pour une série, ou qui la préparent :
# Seerr l'ajoute (RefreshSeries, puis SeriesSearch) ou demande une saison (SeriesSearch).
_VEILLE_COMMANDES = frozenset({"RefreshSeries", "SeriesSearch", "SeasonSearch", "EpisodeSearch",
                               "MissingEpisodeSearch", "CutoffUnmetEpisodeSearch"})


def schedule_pack_check(data: dict[str, Any]) -> bool:
    """
    Lance la vérification d'un grab Sonarr de pack de saison, en arrière-plan : la règle 4,
    puis le contrôle des prises (_run_pack_check). False si le grab n'en est pas un : film,
    épisode seul, plusieurs saisons.
    """
    serie = data.get("series") if isinstance(data.get("series"), dict) else {}
    release = data.get("release") if isinstance(data.get("release"), dict) else {}
    episodes = [e for e in data.get("episodes") or [] if isinstance(e, dict)]
    saisons = {e.get("seasonNumber") for e in episodes}
    titre = release.get("releaseTitle") or ""
    dl = (data.get("downloadId") or "").lower().strip()
    if not (SONARR_URL and SONARR_API_KEY) or not serie.get("id") or not dl or not titre:
        return False
    if len(episodes) < 2 or len(saisons) != 1 or None in saisons:
        return False
    if (data.get("downloadClientType") or "").lower() != "qbittorrent":
        return False
    # Le jugement de Sonarr à la prise : formats et score, avec l'indexeur et la taille.
    jugement = data.get("customFormatInfo") if isinstance(data.get("customFormatInfo"), dict) else None
    ids = [e["id"] for e in episodes if e.get("id")]
    threading.Thread(target=_run_pack_check, args=(serie["id"], saisons.pop(), dl, titre, jugement, ids),
                     kwargs={"prise": _jugement_arr(data)}, daemon=True).start()
    return True


def _run_pack_check(serie_id: int, saison: int, dl: str, titre: str, jugement: dict[str, Any] | None = None,
                    episodes: Iterable[int] = (), prise: dict[str, Any] | None = None) -> None:
    """
    La règle 4, puis, si le pack reste dans la file, le contrôle des prises : langue réelle
    et portée, sans repasser le détrompeur que la règle 4 vient de passer. Un pack que la
    règle 4 retire, ou remplace (même en simulation), n'est plus à contrôler. `prise` : le
    jugement de Sonarr sur la release (_jugement_arr).
    """
    try:
        verdict = check_pack_grab(serie_id, saison, dl, titre, jugement=jugement)
    except Exception as e:
        log.error("  ⚠ [%s] [sonarr] %s : vérification en erreur (%s)", _regle(4), titre, e)
        _assist_record(dl, "sonarr", titre, "pack-error", str(e), IMPORT_ASSIST_PACK_DRY_RUN, 4)
        return
    if isinstance(verdict, dict) and verdict.get("decision") not in ("pack-wrong", "pack-replace"):
        _run_grab_check("sonarr", serie_id, episodes, dl, titre, attente=0, detrompeur="detrompe" not in verdict,
                        prise=prise)


def check_pack_grab(serie_id: int, saison: int, dl: str, titre: str,
                    dry_run: bool | None = None, jugement: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Règle 4, au grab : le pack apporte-t-il tous les épisodes attendus de la saison ?
    `jugement` : formats et score que Sonarr lui a donnés à la prise (payload).

    La liste des fichiers vient de qBittorrent, qui a le .torrent dès le grab ;
    chaque vidéo passe par le parseur de Sonarr, celui qui servira à l'import.
    S'il manque des épisodes, le torrent est arrêté tout de suite, puis remplacé
    par un pack complet trouvé dans Prowlarr : le complet est ajouté d'abord, puis
    le partiel est blacklisté (sans suppression ni nouvelle recherche) et part en
    corbeille, arrêté. Sans pack complet, le partiel repart : mieux vaut une
    demi-saison que rien. Avant tout, le détrompeur : un pack d'une autre œuvre du
    même titre est retiré (_pack_wrong_work), même si aucun épisode n'est attendu.
    """
    dry_run = IMPORT_ASSIST_PACK_DRY_RUN if dry_run is None else dry_run
    dl = dl.lower()
    url, cle = SONARR_URL, SONARR_API_KEY
    verdict: dict[str, Any] = {"arr": "sonarr", "download_id": dl, "title": titre, "stage": "grab"}

    def fin(decision: str, details: str, signe: str = "⏭") -> dict[str, Any]:
        verdict.update(decision=decision, reason=details)
        _assist_record(dl, "sonarr", titre, decision, details, dry_run, 4)
        _assist_log(4, signe, "sonarr", titre, details, dry_run)
        return verdict

    if saison == 0:
        return fin("pack-skipped", "saison 0 (épisodes spéciaux) : non traitée")
    serie = _arr_request("GET", url, cle, f"series/{serie_id}") or {}
    profil = _quality_profile(url, cle, serie.get("qualityProfileId"))
    ref = _release_ref(url, cle, titre, profil, jugement)
    if not ref["season_pack"]:
        return fin("pack-skipped", "pas un pack de saison")
    t, fichiers = _qbit_torrent_files(dl, _PACK_METADATA_WAIT)
    if t is None:
        return fin("pack-skipped", "absent de qBittorrent")
    if fichiers is None:
        return fin("pack-skipped", "liste des fichiers inconnue (magnet sans métadonnées) : "
                                   "la règle reprendra après l'import")
    noms = _video_names(fichiers)
    if len(noms) > _PACK_MAX_FILES:
        return fin("pack-skipped", f"{len(noms)} vidéos : trop pour être analysées")
    episodes = [e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []
                if e.get("seasonNumber") == saison]
    voulus = _episodes_wanted(episodes)
    lecture = not IMPORT_ASSIST_LECTURE_DRY_RUN
    lectures: dict[Any, Any] = {}
    contexte: dict[str, Any] = {}
    titres = _id_titres("sonarr", serie, contexte)
    # Détrompeur : un pack d'une autre œuvre du même titre ne reste pas, même en upgrade.
    detrompe = _detrompeur("sonarr", serie, [titre, t.get("name") or ""], contexte, videos=noms,
                           publie=_grab_publie(url, cle, dl))
    verdict["detrompe"] = detrompe.sens  # le contrôle des prises, qui suit, ne le repasse pas
    if detrompe.sens == "rien" and detrompe.sans_titre:
        # Le contrôle des prises simule : ce qu'il ferait est noté à part, la règle décide comme avant.
        _detrompe_note(dl, "sonarr", titre, 4, f"{detrompe.sans_titre} → pack d'une autre œuvre, serait retiré de "
                                               "la file en liste noire, et mis en corbeille (contrôle des prises, "
                                               "en simulation)")
    couverture: set[int] = set()
    if voulus or detrompe.sens == "ambigu":
        couverture = _pack_coverage(url, cle, serie_id, saison, episodes, noms, propre=lecture, cache=lectures,
                                    tailles=dict(fichiers), titres=titres)
    if detrompe.sens == "autre" or (detrompe.sens == "ambigu" and not couverture):
        mauvais = _pack_wrong_work(url, cle, serie_id, saison, dl, titre, t, detrompe, couverture, dry_run)
        if mauvais is not None:
            return fin(*mauvais)
    if not voulus:
        return fin("pack-ok", "aucun épisode manquant dans la saison", "✓")
    couverts = couverture & voulus
    # Lecture propre en simulation : ce qu'elle aurait lu, quand elle aurait lu autre chose.
    note = ""
    if not lecture:
        try:
            propres = _pack_coverage(url, cle, serie_id, saison, episodes, noms, propre=True, cache=lectures,
                                     tailles=dict(fichiers), titres=titres) & voulus
            if propres != couverts:
                note = f" (lecture propre, en simulation : {len(propres)}/{len(voulus)})"
        except Exception as e:
            log.error("  ⚠ [%s] [sonarr] %s : lecture propre en erreur (%s)", _regle(4), titre, e)
    if couverts == voulus:
        return fin("pack-ok", f"le pack apporte les {len(voulus)} épisodes attendus", "✓")
    resume = f"pack partiel : {len(couverts)}/{len(voulus)} épisodes attendus de la saison {saison}{note}"
    if _pack_attempts(serie_id, saison) >= _PACK_MAX_ATTEMPTS:
        return fin("pack-partial", f"{resume}, limite de remplacements atteinte pour cette saison : "
                                   "à voir à la main", "⚠")
    if not (PROWLARR_URL and PROWLARR_API_KEY):
        # Sans recherche possible, l'arrêter ne servirait à rien.
        return fin("pack-partial", f"{resume}, Prowlarr non configuré : rien à remplacer", "⚠")

    arrete = False
    if not dry_run:
        # Arrêté d'abord, mesuré ensuite : la part téléchargée n'augmente plus
        # pendant qu'on la lit.
        _qbit_post("stop", {"hashes": dl})
        progres = (_qbit_info(dl) or {}).get("progress") or 0
        if t.get("private") and progres > _PACK_STOP_MAX_PROGRESS:
            _qbit_post("start", {"hashes": dl})
            return fin("pack-partial", f"{resume}, déjà téléchargé à {progres:.0%} sur un tracker privé : "
                                       "on le laisse finir, la règle reprendra après l'import", "⚠")
        arrete = True
        # Tracé tout de suite : si le service redémarre pendant la recherche, le
        # passage de renfort relance le torrent.
        _assist_record(dl, "sonarr", titre, "pack-stopped", resume, False, 4)
    try:
        with _pack_slots:
            cand, ecartes = _pack_candidate(url, cle, serie, saison, episodes, voulus, ref, profil, {dl}, propre=lecture,
                                            ctx=contexte)
        if cand is None:
            if arrete:
                _qbit_post("start", {"hashes": dl})
            return fin("pack-partial", f"{resume}, aucun pack complet trouvé{_ecarts(ecartes)} : on le garde", "⚠")
        if cand["vo"]:
            # Pas de pack complet en français : le partiel est gardé, et seuls ses
            # épisodes manquants sont pris dans le pack d'une autre langue.
            trous = voulus - couverts
            seulement = _pack_files_for(cand, trous)
            details = (f"{resume} → gardé, ses {len(trous)} épisode(s) manquant(s) pris en VO dans {cand['title']} "
                       f"({cand['indexer']}, {cand['seeders']} sources, score {cand['score']}) : "
                       f"{len(seulement)} fichier(s) téléchargé(s) sur {len(cand['par_fichier'])}")
            verdict["vo"] = cand["title"]
            if dry_run:
                return fin("pack-fill", details, "✓")
            _qbit_add(cand, t.get("category") or "", t, seulement=seulement)
            if arrete:
                _qbit_post("start", {"hashes": dl})
                arrete = False
            _pack_register(serie_id, saison, dl, cand, "vo", trous)
            return fin("pack-fill", details, "✓")
        moins = f", moins bien noté que le partiel ({ref['score']}) mais complet" if cand["score"] < ref["score"] else ""
        details = (f"{resume} → remplacé par {cand['title']} ({cand['indexer']}, "
                   f"{cand['seeders']} sources, score {cand['score']}{moins})")
        verdict["replacement"] = cand["title"]
        if dry_run:
            return fin("pack-replace", details, "✓")
        _qbit_add(cand, t.get("category") or "", t)
    except Exception:
        if arrete:
            _qbit_restart(dl)
        raise

    # Le pack complet est en place : le partiel peut partir.
    _pack_register(serie_id, saison, dl, cand, "grab", voulus)
    try:
        if not _sonarr_blocklist(url, cle, serie_id, dl):
            details += " (pas blacklisté : absent de la file Sonarr)"
    except Exception as e:
        details += f" (blacklist Sonarr impossible : {e})"
        log.error("  ⚠ [%s] [sonarr] %s : blacklist impossible (%s)", _regle(4), titre, e)
    if not _assist_trash(t):
        details += " (laissé arrêté dans sa catégorie : son dossier est aussi celui d'un autre torrent)"
    return fin("pack-replace", details, "✓")


def _pack_wrong_work(url: str, cle: str, serie_id: int, saison: int, dl: str, titre: str, t: dict[str, Any],
                     detrompe: _Verdict, couverture: set[int], dry_run: bool) -> tuple[str, str, str] | None:
    """
    Règle 4 au grab, détrompeur : le pack est d'une autre œuvre du même titre s'il en
    nomme une (« autre »), ou si rien ne les distingue (« ambigu ») et qu'aucune de ses
    vidéos ne se lit comme un épisode de la saison : il ne sert à rien pour elle. Le 2
    décembre 2026, deux packs du remake de Kenshin ont été arrêtés à 0/27 et 0/35, puis
    relancés. Un tel pack sort de la file de Sonarr en liste noire, pour cette série
    seulement : la même release reste à prendre pour l'autre œuvre, et Sonarr ne la
    reprend pas à sa prochaine recherche. Aucune recherche n'est relancée. Il part en
    corbeille, arrêté, sauf un privé entamé (hit-and-run). Rend (décision, compte rendu,
    signe) pour la règle ; None en simulation du détrompeur, qui journalise à part ce
    retrait et laisse la règle décider.
    """
    lus = (f"{len(couverture)} épisode(s) de la saison {saison} lu(s) dans ses vidéos" if couverture
           else f"aucun épisode de la saison {saison} lu dans ses vidéos")
    details = f"{detrompe.raison} ; {lus} : pack d'une autre œuvre"
    serait = f"{details} → serait retiré de la file en liste noire, et mis en corbeille"
    if IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
        _detrompe_note(dl, "sonarr", titre, 4, serait)
        return None
    if dry_run:
        return "pack-wrong", serait, "⚠"
    seeder = _must_seed(_qbit_info(dl) or t)
    if not seeder:
        _qbit_post("stop", {"hashes": dl})  # tout de suite : il ne télécharge plus rien
    try:
        retire = _sonarr_blocklist(url, cle, serie_id, dl)
        details += " → " + ("retiré de la file en liste noire" if retire else "absent de la file Sonarr")
    except Exception as e:
        details += f" → sortie de la file Sonarr impossible ({e})"
        log.error("  ⚠ [%s] [sonarr] %s : sortie de la file impossible (%s)", _regle(4), titre, e)
    if _assist_trash(t, arreter=not seeder):
        details += ", en corbeille" + ("" if seeder else ", arrêté")
    else:
        details += (", laissé dans sa catégorie" + ("" if seeder else ", arrêté")
                    + " : son dossier est aussi celui d'un autre torrent")
    return "pack-wrong", details, "✓"


# ── Règle 7 : contrôle des prises ────────────────────────────────────────────
#
# Rien ne contrôlait les prises de Sonarr et de Radarr, hormis les packs d'une saison
# (règle 4). En moins d'un mois, deux prises automatiques ont mal tourné : l'intégrale de
# Pokémon (1 149 vidéos, 584 Go) prise pour l'épisode S01E18 par la recherche de nuit de
# Sonarr, le 23 novembre 2026 ; Ray.2004 pris pour Ray Gunn par celle de Radarr, le 10
# décembre (_detrompeur). Chaque prise passe par trois contrôles, à son webhook « Grab »
# et, pour celles qu'il n'a pas vues, au passage horaire (run_grab_sweep) :
#   1. le détrompeur : désigne-t-elle ce média ?
#   2. la langue réelle : est-elle un upgrade du fichier en place, une fois le français de
#      ses pistes vu (_grab_sans_gain) ? L'*arr juge ce fichier sur son nom : une VO aux
#      sous-titres français dont le nom ne dit pas VOSTFR passe pour une VO, et la première
#      VOSTFR venue la remplace. Cure et The General y ont perdu leur Remux début décembre
#      2026 ; le 21, les 25 épisodes d'Orb ont été retéléchargés pour leurs propres
#      sous-titres ;
#   3. la portée : ses vidéos apportent-elles ce qu'elle doit apporter, une fois lues comme
#      l'*arr les lira à l'import ? Sonarr lit chaque vidéo par son nom, et n'importe que les
#      épisodes attachés à la prise. Radarr n'importe qu'une vidéo, la meilleure puis la
#      plus grande, quel que soit son nom (_grab_scope). Dans un torrent qui en compte bien
#      plus que la prise n'en demande, les utiles restent ; les autres ne sont pas
#      téléchargées.
# Une prise d'une autre œuvre, sans gain de langue, ou dont aucune vidéo n'apporte ce
# qu'elle doit apporter, sort de la file en liste noire, pour ce média seulement : l'*arr
# ne la reprend pas à sa prochaine recherche, et aucune recherche n'est relancée. Son
# torrent part en corbeille.

# Les vidéos d'un torrent qui en compte plus que 2 × ses épisodes + _PRISE_MARGE (un film :
# un) ne sont pas toutes téléchargées : un pack de saison avec ses bonus passe, une
# intégrale prise pour un épisode non. Sonarr les lit une à une au-delà de ce nombre
# seulement ; Radarr dès deux vidéos, puisqu'il n'en importe qu'une.
_PRISE_MARGE = 4
# Le passage horaire contrôle au plus tant de prises de la file, les plus anciennes d'abord.
_PRISES_MAX_PAR_PASSAGE = 10
# Une prise plus récente est laissée au contrôle que son webhook a lancé.
_PRISE_DELAI = 900
# Les verdicts qui closent le contrôle d'une prise. « grab-wait » le laisse au passage suivant.
_PRISE_VERDICTS = ("grab-ok", "grab-doubt", "grab-trimmed", "grab-wrong", "grab-lateral", "grab-oversize",
                   "grab-skip")
# Une prise sans gain de langue confirme d'abord qu'elle n'est pas un choix à la main
# (_PRISES_A_LA_MAIN) ; si l'*arr n'a pas encore écrit son historique, tant d'essais,
# espacés de tant de secondes.
_PRISE_HISTORIQUE_ESSAIS = 3
_PRISE_HISTORIQUE_PAUSE = 3
# Une release choisie par une personne, dans une recherche interactive ou poussée par
# un autre outil : son choix fait foi, la langue réelle ne la juge pas.
_PRISES_A_LA_MAIN = ("InteractiveSearch", "ReleasePush")


def _prises_simulees() -> bool:
    """Le contrôle des prises simule-t-il ? Il suit aussi la simulation de la règle 7."""
    return IMPORT_ASSIST_INUTILE_DRY_RUN or IMPORT_ASSIST_PRISES_DRY_RUN


def _etiquettes(t: dict[str, Any]) -> set[str]:
    """Les étiquettes d'un torrent, que qBittorrent donne en une chaîne « a, b »."""
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


def schedule_grab_check(data: dict[str, Any]) -> str:
    """
    Le contrôle d'une prise que Sonarr ou Radarr annonce (webhook « Grab »), en arrière-plan,
    avant qu'elle ait eu le temps de télécharger. Un pack d'une saison passe par la règle 4,
    puis par le contrôle des prises (schedule_pack_check) ; toute autre prise de qBittorrent,
    par le contrôle des prises seul. Rend « pack » ou « grab » selon ce qui est lancé, « » sinon.
    """
    if schedule_pack_check(data):
        return "pack"
    arr = "sonarr" if isinstance(data.get("series"), dict) else "radarr" if isinstance(data.get("movie"), dict) else ""
    if not arr:
        return ""
    url, cle = _arr_conf(arr)
    media = data["series"] if arr == "sonarr" else data["movie"]
    release = data.get("release") if isinstance(data.get("release"), dict) else {}
    titre = release.get("releaseTitle") or ""
    dl = (data.get("downloadId") or "").lower().strip()
    episodes = [e["id"] for e in data.get("episodes") or [] if isinstance(e, dict) and e.get("id")]
    if not (url and cle) or not media.get("id") or not dl or not titre or (arr == "sonarr" and not episodes):
        return ""
    if (data.get("downloadClientType") or "").lower() != "qbittorrent":
        return ""
    threading.Thread(target=_run_grab_check, args=(arr, media["id"], episodes, dl, titre),
                     kwargs={"prise": _jugement_arr(data)}, daemon=True).start()
    return "grab"


def _jugement_arr(source: dict[str, Any]) -> dict[str, Any] | None:
    """
    Le jugement de l'*arr sur une release, tel qu'il l'a rendu à la prise, avec l'indexeur
    et la taille : le payload du webhook « Grab » (release, customFormatInfo), ou une ligne
    de sa file. Qualité (son nom, et son id quand la file le donne), score de formats, noms
    des formats, langues. Ou une prise de son historique, notée avec le profil actuel. None
    s'il manque la qualité ou le score, ou si la ligne a perdu son média : l'*arr ne sait
    plus la noter.
    """
    if source.get("orphelin"):
        return None
    release = source.get("release") if isinstance(source.get("release"), dict) else source
    info = source.get("customFormatInfo") if isinstance(source.get("customFormatInfo"), dict) else {}
    qualite = release.get("quality")
    if isinstance(qualite, dict):  # ligne de file : {"quality": {"id", "name"}, "revision"}
        qualite = qualite.get("quality") or {}
        qid, qnom = qualite.get("id"), qualite.get("name")
    else:
        qid, qnom = None, qualite
    score = info.get("customFormatScore", release.get("customFormatScore"))
    formats = info.get("customFormats") or release.get("customFormats") or []
    noms = [f.get("name") if isinstance(f, dict) else f for f in formats]
    langues = [x.get("id") for x in release.get("languages") or [] if isinstance(x, dict) and x.get("id") is not None]
    if not isinstance(score, int) or (qid is None and not qnom):
        return None
    return {"qualite_id": qid, "qualite": qnom, "score": score, "formats": [n for n in noms if n], "langues": langues}


def _run_grab_check(arr: str, media_id: int, episodes: Iterable[int], dl: str, titre: str, **options: Any) -> None:
    try:
        check_grab(arr, media_id, episodes, dl, titre, **options)
    except Exception as e:
        log.error("  ⚠ [%s] [%s] %s : contrôle de la prise en erreur (%s)", _REGLE_PRISES, arr, titre, e)
        _assist_record(dl.lower(), arr, titre, "grab-error", str(e), _prises_simulees(), 7)


def check_grab(arr: str, media_id: int, episodes: Iterable[int], dl: str, titre: str, *,
               attente: float = _PACK_METADATA_WAIT, detrompeur: bool = True, dry_run: bool | None = None,
               ctx: dict[str, Any] | None = None, prise: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    """
    Règle 7, le contrôle d'une prise (voir plus haut). `episodes` : ceux que Sonarr attache
    à la prise ; aucun pour un film. Seules comptent les vidéos à télécharger : celles que
    l'outil a déjà écartées ne sont plus de la prise. `attente` : le temps laissé à un magnet
    pour recevoir ses métadonnées. `detrompeur` : False quand la règle 4 vient de le passer.
    `prise` : le jugement de l'*arr sur la release (_jugement_arr) ; sans lui, la langue
    réelle ne juge pas. En simulation du détrompeur ou de la langue réelle, ce qu'ils
    auraient retiré est noté à part, et la portée décide comme s'ils n'avaient rien dit.
    Rend (verdict, journalisé maintenant) ; `sortie` dans le verdict dit que la prise vient
    de sortir de la file.
    """
    dry = _prises_simulees() if dry_run is None else dry_run
    dl = dl.lower()
    url, cle = _arr_conf(arr)
    ctx = {} if ctx is None else ctx
    attendus = set(episodes)
    verdict: dict[str, Any] = {"arr": arr, "download_id": dl, "title": titre, "stage": "grab"}

    def fin(decision: str, details: str, signe: str = "⏭") -> tuple[dict[str, Any], bool]:
        verdict.update(decision=decision, reason=details)
        # Une prise en attente n'est journalisée qu'une fois par jour : le passage horaire la reprend.
        if decision == "grab-wait" and _assist_seen(dl, decision, dry):
            return verdict, False
        _assist_record(dl, arr, titre, decision, details, dry, 7)
        _assist_log(_REGLE_PRISES, signe, arr, titre, details, dry)
        return verdict, True

    def retirer(decision: str, constat: str) -> tuple[dict[str, Any], bool]:
        details, signe, verdict["sortie"] = _grab_remove(arr, url, cle, media_id, dl, t, constat, dry)
        return fin(decision, details, signe)

    t, fichiers = _qbit_torrent_entries(dl, attente)
    if t is None:
        return fin("grab-wait", "absente de qBittorrent : contrôlée au passage suivant")
    if "cleanup-linker" in _etiquettes(t):
        return fin("grab-skip", "ajoutée par l'outil, qui a déjà choisi ses fichiers")
    if fichiers is None:
        return fin("grab-wait", "liste des fichiers inconnue (magnet sans métadonnées) : contrôlée au passage suivant")
    a_telecharger = [f for f in fichiers if (f.get("priority") or 0) > 0]
    if any(_LECTURE_DISQUE.search(f.get("name") or "") for f in a_telecharger):
        return fin("grab-skip", "image ou dossier de disque : ses vidéos ne se lisent pas une à une")
    tailles = {f.get("name") or "": f.get("size") or 0 for f in a_telecharger}
    videos = _video_names(list(tailles.items()))
    if not videos:
        return fin("grab-skip", "aucune vidéo à télécharger : laissée aux autres règles")
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media_id}") or {}
    if not fiche.get("id"):
        return fin("grab-wait", f"média {media_id} introuvable dans {arr.capitalize()} : contrôlée au passage suivant")

    doute = ""
    if detrompeur:
        detrompe = _detrompeur(arr, fiche, [titre, t.get("name") or ""], ctx, videos=videos,
                               publie=_grab_publie(url, cle, dl))
        if detrompe.sens == "inconnu":
            return fin("grab-wait", f"détrompeur : {detrompe.raison} ; contrôlée au passage suivant")
        autre = detrompe.raison if detrompe.sens == "autre" else detrompe.sans_titre
        if autre and IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
            _detrompe_note(dl, arr, titre, 7, f"{autre} → serait retirée de la file en liste noire, et mise en corbeille",
                           _REGLE_PRISES)
        elif autre:
            return retirer("grab-wrong", f"détrompeur : {autre}")
        if detrompe.sens == "ambigu":
            doute = f" ; détrompeur : {detrompe.raison}, à voir à la main"

    # La langue réelle : le français des pistes du fichier en place, que l'*arr ne voit pas.
    try:
        sans_gain = _grab_sans_gain(arr, url, cle, fiche, attendus, prise, dl)
    except Exception as e:
        # Une erreur ici ne prive pas la prise des autres contrôles.
        log.warning("  [%s] [%s] %s : langue réelle illisible (%s)", _REGLE_PRISES, arr, titre, e)
        sans_gain = ""
    if sans_gain and IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN:
        _note_simulee(dl, arr, titre, 7, "lateral", "langue réelle",
                      f"{sans_gain} → serait retirée de la file en liste noire, et mise en corbeille", _REGLE_PRISES)
    elif sans_gain:
        return retirer("grab-lateral", f"{sans_gain}{doute}")

    # La portée : ce que la prise doit apporter, face à ses vidéos.
    k = max(len(attendus), 1) if arr == "sonarr" else 1
    n = len(videos)
    constat = f"{n} vidéo{'s' if n > 1 else ''} pour " + (
        f"{k} épisode{'s' if k > 1 else ''}" if arr == "sonarr" else "un film")
    large = n > 2 * k + _PRISE_MARGE
    if not large and (arr == "sonarr" or n == 1):
        if doute:
            return fin("grab-doubt", f"{constat}, dans sa portée{doute}", "⚠")
        return fin("grab-ok", f"{constat} : dans sa portée", "✓")
    if n > _PACK_MAX_FILES:
        return retirer("grab-oversize", f"{constat}, trop pour être lues une à une : la prise dépasse de loin "
                                        f"ce qu'elle doit apporter{doute}")
    garder, autres, note = _grab_scope(arr, url, cle, fiche, attendus, videos, tailles, ctx)
    if not garder and arr == "radarr":
        return retirer("grab-wrong", f"{constat}{note}{doute}")
    if not garder:
        return retirer("grab-oversize", f"{constat}, aucune n'apporte ce que la prise doit apporter{doute}")
    details = f"{constat}, {len(garder)} utile{'s' if len(garder) > 1 else ''}{note}"
    if not autres or not large:
        return fin("grab-ok", f"{details} : {'dans sa portée' if autres else 'toutes servent'}{doute}",
                   "⚠" if doute else "✓")
    a_sauter = [f for f in a_telecharger if (f.get("name") or "") in set(autres) and (f.get("progress") or 0) < 1]
    if not a_sauter:
        return fin("grab-ok", f"{details} : les autres sont déjà téléchargées{doute}", "⚠" if doute else "✓")
    if dry:
        return fin("grab-trimmed", f"{details} → les {len(a_sauter)} autres ne seraient pas téléchargées{doute}",
                   "⚠" if doute else "✓")
    _qbit_skip_files(dl, [f["index"] for f in a_sauter])
    return fin("grab-trimmed", f"{details} → les {len(a_sauter)} autres ne sont pas téléchargées{doute}",
               "⚠" if doute else "✓")


def _grab_scope(arr: str, url: str, cle: str, fiche: dict[str, Any], attendus: set[int], videos: list[str],
                tailles: dict[str, int], ctx: dict[str, Any]) -> tuple[list[str], list[str], str]:
    """
    Les vidéos d'une prise qui apportent ce qu'elle doit apporter, les autres, et une note
    pour le compte rendu.

    Sonarr importe chaque vidéo d'un torrent qui en a plusieurs d'après son seul nom, et
    seulement les épisodes attachés à la prise : une vidéo est utile si son parseur, ou la
    lecture propre quand elle agit, y lit l'un d'eux, ou un épisode attendu de la série
    (surveillé, diffusé, sans fichier), que les saisons trouées prendront sur le disque pour
    une série demandée dans Seerr. Les autres, rejetées à l'import, ne servent à rien.

    Radarr range chaque vidéo sous la prise, quel que soit son nom, puis n'en importe qu'une :
    la meilleure, puis la plus grande (ImportApprovedMovie). À qualité égale, comme d'ordinaire
    dans un même torrent, c'est la plus grande. Une vidéo est de ce film s'il la range sous ce
    film à la lecture de son seul nom (/parse), ou si, rangée sous aucun, son nom en porte un
    titre. La prise sert si la plus grande en est une, ou, quand aucune n'en est, si la plus
    grande n'est rangée sous aucun autre film : ce peut être le film, sous un nom qu'il ne lit
    pas (« title_t00.mkv »). Sinon, Radarr importerait autre chose que ce film : rien n'est
    gardé, et la note dit pourquoi. Une vidéo de ce film n'est jamais écartée : la meilleure
    qualité de Radarr peut être la plus petite. Une vidéo écartée en partage parfois un
    morceau avec une gardée : qBittorrent l'écrit alors en partie, à sa taille entière sur
    le disque. Elle n'est pas plus grande pour autant que la vidéo que Radarr importera.
    """
    if arr == "sonarr":
        episodes = _arr_request("GET", url, cle, "episode", params={"seriesId": fiche["id"]}) or []
        utiles = attendus | _episodes_wanted(episodes)
        saison = min((e.get("seasonNumber") or 0 for e in episodes if e["id"] in attendus), default=1)
        par_video = _pack_file_episodes(url, cle, fiche["id"], saison, episodes, videos,
                                        propre=not IMPORT_ASSIST_LECTURE_DRY_RUN, toutes=True, cache={},
                                        tailles=tailles, titres=_id_titres("sonarr", fiche, ctx))
        garder = [v for v in videos if par_video.get(v, set()) & utiles]
        return garder, [v for v in videos if v not in garder], ""
    titres = _id_titres("radarr", fiche, ctx)
    garder: list[str] = []
    autres: dict[str, dict[str, Any]] = {}  # vidéo → le film sous lequel Radarr la range
    for v in videos:
        base = os.path.basename(v)
        film = (_arr_request("GET", url, cle, "parse", params={"title": base}) or {}).get("movie") or {}
        if film.get("id") == fiche["id"] or (not film.get("id") and _lire_titres(titres, _facons_nom(base))):
            garder.append(v)
        elif film.get("id"):
            autres[v] = film
    # À taille égale, une vidéo de ce film d'abord : rien ne dit que Radarr en prendrait une autre.
    choix = max(videos, key=lambda v: (tailles.get(v, 0), v in garder))
    nom = os.path.basename(choix)
    if choix in garder:
        return garder, [v for v in videos if v not in garder], f" (Radarr importera la plus grande, « {nom} »)"
    if choix in autres:
        film = autres[choix]
        return [], videos, (f" : Radarr importerait la plus grande, « {nom} », qu'il range sous "
                            f"{film.get('title')} ({film.get('year')})")
    if garder:
        return [], videos, (f" : Radarr importerait la plus grande, « {nom} », qui ne se lit pas comme ce film, "
                            f"et non « {os.path.basename(garder[0])} »")
    return ([choix], [v for v in videos if v != choix],
            f" (aucune ne se lit comme ce film : Radarr importera la plus grande, « {nom} », "
            "qu'il ne range sous aucun autre)")


# ── Règle 7, contrôle des prises : la langue réelle ─────────────────────────
#
# Sonarr et Radarr jugent un fichier en place sur son nom (langues lues, formats), jamais
# sur ses pistes. Une prise est un upgrade pour eux si elle bat ce jugement. Mais une VO
# dont le nom ne dit pas VOSTFR peut porter des sous-titres français, et un nom perdu à
# l'import (qBittorrent nomme le torrent d'après son contenu, pas d'après le titre du
# tracker) fait d'une VOSTFR une VO. Alors la première VOSTFR venue la remplace, sans
# gain de langue, même moins bonne : Cure (Remux 2160p remplacé par un 1080p x264), The
# General, Batman Knightfall 2 trois fois de suite, Orb (25 épisodes). Cela contredit la
# règle de langue des profils : une VO ou une VOSTFR ne cède qu'à une langue meilleure.
#
# Le fichier en place est donc rejugé comme l'*arr le jugerait s'il voyait ses pistes :
# l'audio français ajoute la langue French, des sous-titres français sans audio français
# la marque VOSTFR (une VF sous-titrée n'est pas une VOSTFR). Ne sont rejugés que les
# formats de langue du profil (conditions de langue, marque VOSTFR du titre) : ceux qui
# mêlent la langue à autre chose (VF · 2160p, VFF) ne le sont pas, et une VF cachée n'est
# créditée que de ses formats de langue. Une prise qui n'est un
# upgrade que faute de voir ces pistes, pour chacun des fichiers qu'elle remplacerait,
# n'apporte rien. Le profil décide : dans le profil 4K, la résolution passe avant la
# langue, et une prise 2160p y reste un upgrade d'une VOSTFR 1080p.

# Les étiquettes de langue des pistes, lues par l'*arr avec ffprobe (mediaInfo) : le français.
_PISTES_FRANCAIS = {"fre", "fra", "fr", "french"}
# La marque VOSTFR d'un titre : une condition qui note ces titres, et pas le même sans elle.
_VOSTFR_TEMOINS = ("Titre.S01.VOSTFR.1080p.WEB.H264-GRP", "Titre.S01.SUBFRENCH.1080p.WEB.H264-GRP")
_SANS_MARQUE = "Titre.S01.1080p.WEB.H264-GRP"


def _pistes_francaises(mi: dict[str, Any] | None) -> tuple[bool, bool] | None:
    """(audio français, sous-titres français) d'un fichier, d'après ses pistes ; None si l'*arr ne les a pas lues."""
    if not mi:
        return None

    def francais(champ: str) -> bool:
        codes = (c.strip().lower() for c in re.split(r"[/,]", mi.get(champ) or ""))
        return any(c in _PISTES_FRANCAIS or c.startswith("fr-") for c in codes if c)
    return francais("audioLanguages"), francais("subtitles")


def _marque_vostfr(s: dict[str, Any]) -> bool:
    """Condition de titre qui lit la marque VOSTFR (VOSTFR, SUBFRENCH) ; sa négation compte à part."""
    if s.get("implementation") != "ReleaseTitleSpecification":
        return False
    motif = next((c.get("value") for c in s.get("fields") or [] if c.get("name") == "value"), None)
    try:
        return (bool(motif) and any(re.search(motif, t, re.IGNORECASE) for t in _VOSTFR_TEMOINS)
                and not re.search(motif, _SANS_MARQUE, re.IGNORECASE))
    except re.error:
        return False  # syntaxe propre au moteur .NET de l'*arr : rien ne se déduit


def _vostfr_formats(url: str, cle: str, formats: list[dict[str, Any]] | None = None) -> dict[int, str]:
    """Les formats de l'*arr qui lisent la marque VOSTFR d'un titre : id → nom."""
    formats = (_arr_request("GET", url, cle, "customformat") or []) if formats is None else formats
    return {cf["id"]: cf.get("name") or "" for cf in formats if cf.get("id") is not None
            and any(_marque_vostfr(s) and not s.get("negate") for s in cf.get("specifications") or [])}


def _format_de_langue(cf: dict[str, Any]) -> bool:
    """Format qui ne parle que de langue : conditions de langue, et marques VOSTFR du titre."""
    specs = cf.get("specifications") or []
    return bool(specs) and all(s.get("implementation") == "LanguageSpecification" or _marque_vostfr(s) for s in specs)


def _score_reel(f: dict[str, Any], audio: bool, sous: bool, formats: dict[int, dict[str, Any]],
                notes: dict[int, int], marques: set[int], originale: int) -> int:
    """
    Le score que l'*arr donnerait au fichier en place `f` s'il voyait le français de ses
    pistes : ses formats de langue (`formats`, notés `notes` par le profil) rejugés avec la
    langue French s'il a l'audio français, et la marque VOSTFR s'il a des sous-titres
    français sans audio français, en plus de ce que son nom dit déjà (`marques` : les
    formats qui la lisent). VOSTFR dit une VO sous-titrée : une VF sous-titrée n'en porte
    pas la marque, et le gagnerait à tort (+100 dans testtesttest). Un format qui ne se juge
    pas ici garde son sort.
    """
    a_formats = {c.get("id") for c in f.get("customFormats") or []}
    langues = [x.get("id") for x in f.get("languages") or []]
    if audio and _LANGUE_FRENCH not in langues:
        langues.append(_LANGUE_FRENCH)
    marque = (sous and _LANGUE_FRENCH not in langues) or bool(a_formats & marques)
    contexte = {"langues": langues, "originale": originale, "titre": _VOSTFR_TEMOINS[0] if marque else _SANS_MARQUE}
    score = f.get("customFormatScore") or 0
    for fid, cf in formats.items():
        if not notes.get(fid):
            continue
        par_type: dict[str, list[dict[str, Any]]] = {}
        for s in cf.get("specifications") or []:
            par_type.setdefault(s.get("implementation") or "", []).append(s)
        jugements = [_condition_group(conditions, contexte) for conditions in par_type.values()]
        if None in jugements:
            continue
        score += notes[fid] * (int(all(jugements)) - int(fid in a_formats))
    return score


def _grab_sans_gain(arr: str, url: str, cle: str, fiche: dict[str, Any], attendus: set[int],
                    prise: dict[str, Any] | None, dl: str) -> str:
    """
    La langue réelle (voir plus haut) : le constat, si la prise n'est un upgrade de chacun
    des fichiers qu'elle remplacerait que parce que l'*arr ne voit pas le français de leurs
    pistes. « » sinon, et dans le doute : jugement de la prise inconnu, épisode sans
    fichier, pistes non lues, qualité inconnue du profil, prise que l'*arr ne tiendrait pas
    lui-même pour un upgrade, prise choisie à la main, historique introuvable.
    """
    if not prise:
        return ""
    nom_arr = arr.capitalize()
    if arr == "radarr":
        en_place = _arr_request("GET", url, cle, "moviefile", params={"movieId": fiche["id"]}) or []
    else:
        episodes = {e.get("id"): e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": fiche["id"]}) or []}
        voulus = [episodes.get(i) or {} for i in attendus]
        if not voulus or not all(e.get("episodeFileId") for e in voulus):
            return ""  # la prise apporte un épisode qui manque
        fichiers = {f.get("id"): f for f in _arr_request("GET", url, cle, "episodefile",
                                                         params={"seriesId": fiche["id"]}) or []}
        ids = sorted({e["episodeFileId"] for e in voulus})
        if not all(i in fichiers for i in ids):
            return ""
        en_place = [fichiers[i] for i in ids]
    pistes = [_pistes_francaises(f.get("mediaInfo")) for f in en_place]
    if not en_place or None in pistes or not any(audio or sous for audio, sous in pistes):
        return ""
    regles = _upgrade_rules(url, cle, fiche.get("qualityProfileId"))
    r_prise = _release_rank(regles, prise)
    if r_prise is None:
        return ""
    formats = _arr_request("GET", url, cle, "customformat") or []
    de_langue = {cf["id"]: cf for cf in formats if cf.get("id") is not None and _format_de_langue(cf)}
    vostfr = _vostfr_formats(url, cle, formats)
    originale = (fiche.get("originalLanguage") or {}).get("id", _LANGUE_INCONNUE)
    score = prise["score"]
    constats = []
    for f, (audio, sous) in zip(en_place, pistes):
        r = regles["rangs"].get(((f.get("quality") or {}).get("quality") or {}).get("id"))
        s = f.get("customFormatScore")
        if r is None or s is None:
            return ""
        if _upgrade_refuse(regles, r, s, r_prise, score) is not None:
            return ""  # l'*arr lui-même ne la prendrait pas pour ce fichier : rien à corriger
        reel = _score_reel(f, audio, sous, de_langue, regles["notes"], set(vostfr), originale)
        raison = _upgrade_refuse(regles, r, reel, r_prise, score)
        if raison is None:
            return ""  # un vrai upgrade de ce fichier
        constats.append((audio, s, reel, raison))
    source = _grab_source(url, cle, dl)
    if source is None or source in _PRISES_A_LA_MAIN:
        if source:
            log.info("  [%s] [%s] prise %s sans gain de langue, mais choisie à la main (%s) : laissée",
                     _REGLE_PRISES, arr, dl[:8], source)
        return ""
    n = len(constats)
    _, s, reel, raison = constats[0]
    pistes_fr = ("l'audio français" if all(c[0] for c in constats)
                 else "des sous-titres français" if not any(c[0] for c in constats) else "du français")
    if n == 1:
        sujet = f"le fichier en place a déjà {pistes_fr}, que {nom_arr} ne voit pas à son nom ; il noterait"
    else:
        sujet = f"les {n} fichiers en place ont déjà {pistes_fr}, que {nom_arr} ne voit pas à leur nom ; le premier noterait"
    langue = ("VF" if _LANGUE_FRENCH in (prise.get("langues") or [])
              else "VOSTFR" if set(prise.get("formats") or []) & set(vostfr.values()) else "VO")
    pourquoi = raison or "elle n'a pas mieux"
    return f"sans gain de langue : {sujet} {reel} au lieu de {s}, la prise ({langue}) {score} : {pourquoi}"


def _grab_remove(arr: str, url: str, cle: str, media_id: int, dl: str, t: dict[str, Any], constat: str,
                 dry: bool) -> tuple[str, str, bool]:
    """
    Une prise qui ne sert pas ce média sort de la file de l'*arr en liste noire, pour ce
    média seulement, sans nouvelle recherche ; son torrent part en corbeille, arrêté, sauf
    un privé entamé (hit-and-run) ou un fini, qui continuent de seeder (_must_seed). Rend
    (compte rendu, signe, sortie de la file).
    """
    if dry:
        return f"{constat} → serait retirée de la file en liste noire, et mise en corbeille", "⚠", False
    t = _qbit_info(dl) or t
    seeder = _must_seed(t)
    if not seeder:
        _qbit_post("stop", {"hashes": dl})  # tout de suite : elle ne télécharge plus rien
    nom_arr = arr.capitalize()
    try:
        retiree = _arr_blocklist(arr, url, cle, media_id, dl)
        details = f"{constat} → " + ("retirée de la file en liste noire" if retiree else f"absente de la file {nom_arr}")
    except Exception as e:
        details = f"{constat} → sortie de la file {nom_arr} impossible ({e})"
        log.error("  ⚠ [%s] [%s] %s : sortie de la file impossible (%s)", _REGLE_PRISES, arr, t.get("name") or dl, e)
    if _assist_trash(t, arreter=not seeder):
        details += ", en corbeille" + ("" if seeder else ", arrêtée")
    else:
        details += (", laissée dans sa catégorie" + ("" if seeder else ", arrêtée")
                    + " : son dossier est aussi celui d'un autre torrent")
    return details, "✓", True


def _prise_jugee(dl: str, dry: bool) -> bool:
    """Le contrôle de cette prise est-il clos dans ce mode, ou en erreur depuis moins d'un jour ?"""
    with _db_lock:
        with get_db() as conn:
            clos = conn.execute(
                f"SELECT 1 FROM assist_log WHERE download_id = ? AND dry_run = ? "
                f"AND decision IN ({','.join('?' * len(_PRISE_VERDICTS))})",
                (dl, int(dry), *_PRISE_VERDICTS),
            ).fetchone() is not None
    return clos or _assist_seen(dl, "grab-error", dry)


def run_grab_sweep(en_cours: list[tuple[str, str, str, dict[str, list[dict[str, Any]]]]],
                   ctx: dict[str, Any]) -> tuple[list[dict[str, Any]], int, set[str]]:
    """
    Règle 7, le contrôle des prises sur la file : les téléchargements en cours qu'aucun
    contrôle n'a jugés — pris pendant un arrêt du service, avant que l'*arr envoie ses
    prises, ou magnet resté sans métadonnées. Ni ceux de moins de _PRISE_DELAI, que le
    contrôle lancé par leur webhook juge encore, ni ceux que l'outil a ajoutés lui-même. Au
    plus _PRISES_MAX_PAR_PASSAGE, les plus anciens d'abord. Rend (verdicts, journalisés
    maintenant, téléchargements sortis de la file), ces derniers pour la règle 6.
    """
    dry = ctx["apercu"] or _prises_simulees()
    maintenant = time.time()
    a_voir: list[tuple[float, str, str, list[dict[str, Any]]]] = []
    for arr, _, _, par_dl in en_cours:
        for dl, records in par_dl.items():
            t = ctx["torrents"].get(dl)
            media = records[0].get("movieId" if arr == "radarr" else "seriesId")
            if (t is None or not media or "cleanup-linker" in _etiquettes(t)
                    or maintenant - (t.get("added_on") or 0) < _PRISE_DELAI or _prise_jugee(dl, dry)):
                continue
            a_voir.append((t.get("added_on") or 0, arr, dl, records))
    a_voir.sort(key=lambda x: x[0])
    verdicts: list[dict[str, Any]] = []
    nouveaux = 0
    sortis: set[str] = set()
    for _, arr, dl, records in a_voir[:_PRISES_MAX_PAR_PASSAGE]:
        titre = records[0].get("title") or dl
        media = records[0].get("movieId") if arr == "radarr" else records[0].get("seriesId")
        episodes = {r["episodeId"] for r in records if r.get("episodeId")} if arr == "sonarr" else set()
        try:
            verdict, nouveau = check_grab(arr, media, episodes, dl, titre, attente=0, dry_run=dry, ctx=ctx,
                                          prise=_jugement_arr(records[0]))
        except Exception as e:
            # Une prise en erreur n'empêche pas de contrôler les suivantes ; elle est reprise dans un jour.
            log.error("  ⚠ [%s] [%s] %s : contrôle de la prise en erreur (%s)", _REGLE_PRISES, arr, titre, e)
            _assist_record(dl, arr, titre, "grab-error", str(e), dry, 7)
            verdict, nouveau = {"arr": arr, "download_id": dl, "title": titre, "decision": "grab-error",
                                "reason": str(e)}, True
        verdicts.append(verdict)
        nouveaux += nouveau
        if verdict.get("sortie"):
            sortis.add(dl)
    if len(a_voir) > _PRISES_MAX_PAR_PASSAGE:
        log.info("  [%s] %d autre(s) prise(s) seront contrôlées au passage suivant", _REGLE_PRISES,
                 len(a_voir) - _PRISES_MAX_PAR_PASSAGE)
    return verdicts, nouveaux, sortis


def _pack_after_import(
    url: str, cle: str, serie_id: int, dl: str, titre: str, records: list[dict[str, Any]],
    episodes: list[dict[str, Any]], manquants: list[int], videos: list[str],
    clients: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """
    Règle 4, filet après import : le pack de saison est importé mais n'a pas tout
    apporté — pris pendant un arrêt du service, magnet sans métadonnées au grab,
    torrent privé trop entamé pour être arrêté. Cherche un pack complet qui
    remplacera ses épisodes et apportera les manquants.
    Retourne (pack à ajouter, ou None ; note pour le verdict).
    """
    deja = _pack_replacement(dl, "old_hash")
    if deja:
        # Ajouté par un passage précédent, ou au grab : ses épisodes sont en route.
        return {"title": deja["new_title"], "deja": True, "vo": deja["stage"] == "vo"}, ""
    saisons = {e.get("seasonNumber") for e in episodes if e["id"] in manquants}
    if len(saisons) != 1 or 0 in saisons:
        return None, ""
    saison = saisons.pop()
    serie = _arr_request("GET", url, cle, f"series/{serie_id}") or {}
    profil = _quality_profile(url, cle, serie.get("qualityProfileId"))
    # Sa ligne de file porte le jugement de Sonarr, avec l'indexeur et la taille.
    ref = _release_ref(url, cle, titre, profil, records[0] if records else None)
    if not ref["season_pack"] or ref["season"] != saison:
        return None, ""
    if _pack_attempts(serie_id, saison) >= _PACK_MAX_ATTEMPTS:
        return None, "règle 4 : limite de remplacements atteinte pour cette saison"
    categorie = _client_field(clients, records[0].get("downloadClient") or "", ("tvCategory",))
    if not categorie:
        return None, "règle 4 : pas de catégorie de téléchargement sur le client"

    de_la_saison = [e for e in episodes if e.get("seasonNumber") == saison]
    # Épisodes que ce pack a apportés : leur fichier est un hardlink d'une de ses vidéos.
    inodes: set[int] = set()
    for v in videos:
        try:
            inodes.add(os.stat(v).st_ino)
        except OSError:
            continue
    chemins = {f["id"]: f.get("path") for f in
               _arr_request("GET", url, cle, "episodefile", params={"seriesId": serie_id}) or []}
    apportes: set[int] = set()
    for e in de_la_saison:
        chemin = chemins.get(e.get("episodeFileId"))
        try:
            if chemin and os.stat(chemin).st_ino in inodes:
                apportes.add(e["id"])
        except OSError:
            continue
    a_couvrir = apportes | set(manquants)
    with _pack_slots:
        cand, ecartes = _pack_candidate(url, cle, serie, saison, de_la_saison, a_couvrir, ref, profil, {dl},
                                        propre=not IMPORT_ASSIST_LECTURE_DRY_RUN)
    if cand is None:
        return None, f"règle 4 : aucun pack complet trouvé{_ecarts(ecartes)}"
    # Moins bien noté que le partiel, il ne fait que combler les trous : les
    # épisodes déjà importés gardent leur meilleure version. En VO, seuls les
    # fichiers des trous seront téléchargés.
    combler = cand["vo"] or cand["score"] < ref["score"]
    cand.update(season=saison, episodes=set(manquants) if combler else a_couvrir, category=categorie, combler=combler)
    return cand, ""


def _pack_finish(
    url: str, cle: str, dl: str, titre: str, inodes_media: set[int], remplacement: sqlite3.Row,
    ctx: dict[str, Any], verdict: dict[str, Any], ecarte: Any, t: dict[str, Any], categorie: str,
) -> tuple[dict[str, Any], bool]:
    """
    Règle 4, fin du remplacement. Le pack complet est téléchargé : Sonarr a importé
    seul les épisodes manquants, mais refuse de remplacer ceux du pack partiel,
    qu'il n'améliore pas (même score). On les importe à la main, en hardlink, à la
    place des fichiers du pack partiel — de ceux-là seulement : un épisode remplacé
    entre-temps par autre chose n'est pas touché. Le pack partiel, qui n'a plus de
    fichier dans la bibliothèque, part ensuite en corbeille par l'event d'upgrade.
    Un pack complet moins bien noté n'a été prévu que pour les trous : les épisodes
    du partiel, meilleurs, restent.

    Quand chaque épisode prévu a son fichier, le pack complet sort de la file par
    la catégorie après import, comme le ferait la règle 1 : ses autres vidéos
    (épisodes déjà mieux pourvus) restent en seed. Suit la simulation de la
    règle 4 seule, sauf aperçu.
    """
    dry_run = ctx["apercu"] or IMPORT_ASSIST_PACK_DRY_RUN
    if not dry_run and _assist_seen(dl, "pack-reimport", False):
        return ecarte("remplacement déjà lancé dans les dernières 24 h, toujours dans la file", 4, dry_run)
    serie_id = remplacement["series_id"]
    # Au grab, le partiel a été arrêté avant d'avoir rien apporté : seuls les trous
    # comptent. Après l'import, ses épisodes se reconnaissent à ses inodes.
    inodes_ancien: set[int] = set()
    if remplacement["stage"] not in ("grab", "vo"):
        ancien = ctx["torrents"].get(remplacement["old_hash"])
        for v in (_torrent_videos(ancien) or []) if ancien else []:
            try:
                inodes_ancien.add(os.stat(v).st_ino)
            except OSError:
                continue
        if not inodes_ancien:
            # Retiré de qBittorrent : ses épisodes ne se reconnaissent plus.
            return ecarte("aucun fichier du pack partiel à remplacer, import à finir à la main", 4, dry_run)

    prevus = set(json.loads(remplacement["episodes"] or "[]"))
    chemins = {f["id"]: f.get("path") for f in
               _arr_request("GET", url, cle, "episodefile", params={"seriesId": serie_id}) or []}
    fichier_de = {e["id"]: chemins.get(e.get("episodeFileId"))
                  for e in _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []}

    def du_partiel(episode_id: int) -> bool:
        chemin = fichier_de.get(episode_id)
        if not chemin:
            return True  # sans fichier : rien à écraser
        try:
            return os.stat(chemin).st_ino in inodes_ancien
        except OSError:
            return False

    restants = {i for i in prevus if du_partiel(i)}
    if not restants:
        # Remplacement terminé : le pack complet sort de la file.
        obstacle = _seed_obstacle(categorie, t, ctx)
        if obstacle:
            return ecarte(f"remplacement terminé, mais {obstacle}", 4, dry_run)
        resume = f"remplacement terminé : les {len(prevus)} épisode(s) prévu(s) sont en place → {categorie}"
        # Les trous comblés en VO sont aussitôt cherchés en français.
        recherche_vo = sorted(prevus)[:_ASSIST_MAX_SEARCH] if remplacement["stage"] == "vo" else []
        if recherche_vo:
            resume += f", recherche en français des {len(recherche_vo)} épisode(s) pris en VO"
        verdict.update(decision="pack-done", category=categorie)
        if _assist_seen(dl, "pack-done", dry_run):
            return verdict, False
        if not dry_run:
            _qbit_post("setCategory", {"hashes": dl, "category": categorie})
        _assist_record(dl, "sonarr", titre, "pack-done", resume, dry_run, 4)
        _assist_log(4, "✓", "sonarr", titre, resume, dry_run)
        if recherche_vo and not dry_run:
            try:
                _arr_request("POST", url, cle, "command", json={"name": "EpisodeSearch", "episodeIds": recherche_vo})
            except Exception as e:
                log.error("  ⚠ [%s] [sonarr] %s : recherche en français non lancée (%s), à lancer depuis Sonarr",
                          _regle(4), titre, e)
        return verdict, True

    entrees: list[dict[str, Any]] = []
    propositions = _arr_request("GET", url, cle, "manualimport", timeout=300,
                                params={"downloadId": dl.upper(), "filterExistingFiles": "false"}) or []
    # Sonarr ne numérote pas les vidéos qu'il ne sait pas lire (« Invalid season or episode ») :
    # la lecture faite à l'ajout du pack les range, sous la simulation de la lecture propre.
    lus = json.loads(remplacement["files"] or "{}") if "files" in remplacement.keys() else {}
    par_lecture = 0
    for it in propositions:
        ids = [e["id"] for e in it.get("episodes") or []]
        lu_ici = not ids and bool(lus)
        if lu_ici:
            ids = _episodes_lus(it.get("path") or "", lus)
        if (not ids or not it.get("quality") or (it.get("series") or {}).get("id") != serie_id
                or not set(ids) <= prevus or not all(du_partiel(i) for i in ids)):
            continue
        try:
            if os.stat(it["path"]).st_ino in inodes_media:
                continue  # déjà importé
        except OSError:
            continue
        if lu_ici and IMPORT_ASSIST_LECTURE_DRY_RUN:
            par_lecture += 1
            continue
        entrees.append({
            "path": it["path"], "seriesId": serie_id, "episodeIds": ids, "quality": it["quality"],
            "languages": it.get("languages") or [], "releaseGroup": it.get("releaseGroup") or "",
            "indexerFlags": it.get("indexerFlags") or 0,
            "releaseType": "singleEpisode" if lu_ici else it.get("releaseType") or "singleEpisode",
            "downloadId": dl.upper(),
        })
    if not entrees:
        note = (f" (lecture propre, en simulation : {par_lecture} vidéo(s) importable(s) d'après la lecture du pack)"
                if par_lecture else "")
        return ecarte(f"{len(restants)} épisode(s) prévu(s) sans fichier importable du pack complet : "
                      f"import à finir à la main{note}", 4, dry_run)

    resume = f"pack complet de remplacement : {len(entrees)} vidéo(s) importée(s) à la place du pack partiel"
    if par_lecture:
        resume += f" (lecture propre, en simulation : {par_lecture} de plus d'après la lecture du pack)"
    verdict.update(decision="pack-reimport", files=len(entrees))
    if dry_run:
        if _assist_seen(dl, "pack-reimport", True):
            return verdict, False
        _assist_record(dl, "sonarr", titre, "pack-reimport", resume, True, 4)
        _assist_log(4, "✓", "sonarr", titre, resume, True)
        return verdict, True
    # « copy » : hardlink depuis le torrent, qui continue de seeder.
    _arr_request("POST", url, cle, "command", json={"name": "ManualImport", "importMode": "copy", "files": entrees})
    _assist_record(dl, "sonarr", titre, "pack-reimport", resume, False, 4)
    _assist_log(4, "✓", "sonarr", titre, resume, False)
    return verdict, True


def _episodes_lus(chemin: str, lus: dict[str, list[int]]) -> list[int]:
    """
    Les épisodes notés pour cette vidéo à l'ajout du pack : sa clé est son chemin dans le
    .torrent, sous la racine. Le plus long qui termine le sien : « EN/Ninja 01.mkv » passe
    avant « Ninja 01.mkv », une autre vidéo, à la racine.
    """
    cles = [nom for nom in lus if chemin == nom or chemin.endswith("/" + nom)]
    return lus[max(cles, key=len)] if cles else []


def _pack_recover() -> int:
    """
    Relance les packs arrêtés par une vérification restée sans verdict — service
    redémarré pendant la recherche. Sans ça, ils resteraient arrêtés dans la file
    de Sonarr. Retourne le nombre de torrents relancés.
    """
    maintenant = int(time.time())
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT a.download_id, a.title FROM assist_log a "
                "WHERE a.decision = 'pack-stopped' AND a.dry_run = 0 AND a.at BETWEEN ? AND ? "
                "AND NOT EXISTS (SELECT 1 FROM assist_log b WHERE b.download_id = a.download_id "
                "AND b.id > a.id AND b.decision LIKE 'pack-%')",
                (maintenant - 2 * 86400, maintenant - _PACK_RECOVER_AFTER),
            ).fetchall()
    relances = 0
    for row in rows:
        dl, titre = row["download_id"], row["title"]
        try:
            t = _qbit_info(dl)
            if t and t.get("category") != TARGET_CAT and t.get("state") in ("stoppedDL", "pausedDL"):
                _qbit_post("start", {"hashes": dl})
                relances += 1
                details = "vérification interrompue : torrent relancé"
            else:
                details = "vérification interrompue : torrent déjà reparti ou retiré"
            _assist_record(dl, "sonarr", titre, "pack-resumed", details, False, 4)
            _assist_log(4, "↻", "sonarr", titre, details, False)
        except Exception as e:
            log.error("  ⚠ [%s] [sonarr] %s : relance impossible (%s)", _regle(4), titre, e)
    return relances


def _episodes_wanted(episodes: list[dict[str, Any]]) -> set[int]:
    """Épisodes diffusés, surveillés et sans fichier : ceux que Sonarr attend."""
    maintenant = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {e["id"] for e in episodes if e.get("monitored") and not e.get("hasFile")
            and (e.get("airDateUtc") or "9999") <= maintenant}


def _video_names(fichiers: list[tuple[str, int]]) -> list[str]:
    """Vidéos d'une liste (chemin, taille), échantillons exclus — comme _torrent_videos, sans le disque."""
    return [nom for nom, taille in fichiers
            if os.path.splitext(nom)[1].lower() in VIDEO_EXTENSIONS
            and not (taille < _SAMPLE_MAX_BYTES and _SAMPLE_RE.search(nom))]


def _pack_coverage(url: str, cle: str, serie_id: int, saison: int,
                   episodes: list[dict[str, Any]], noms: list[str], **lecture: Any) -> set[int]:
    """Épisodes de la saison qu'apportent ces vidéos, toutes ensemble (`lecture` : voir _pack_file_episodes)."""
    return set().union(*_pack_file_episodes(url, cle, serie_id, saison, episodes, noms, **lecture).values())


def _pack_file_episodes(url: str, cle: str, serie_id: int, saison: int,
                        episodes: list[dict[str, Any]], noms: list[str], *, propre: bool = False,
                        toutes: bool = False, cache: dict[Any, Any] | None = None,
                        tailles: dict[str, int] | None = None, titres: Iterable[str] = ()) -> dict[str, set[int]]:
    """
    Épisodes de la saison qu'apporte chaque vidéo, d'après le parseur de Sonarr.
    Seul le nom du fichier compte, comme à l'import : une vidéo qui ne porte pas
    son numéro ne couvre rien, même rangée dans un dossier « S01 ».

    `propre` : la lecture propre complète celle de Sonarr — titre exact de l'épisode
    pour une vidéo qu'il range sous une autre série (_lecture_par_titre), numéro lu
    dans le nom de celles dont il ne tire rien (_lecture_propre), avec les titres
    connus de la série (`titres`). Quand une vidéo porte l'un d'eux, celles qui portent
    un autre titre devant leur numéro sont d'une autre série : elles ne couvrent rien,
    que Sonarr les numérote ou non. `toutes` : les épisodes de toutes les saisons
    comptent, pour un pack de plusieurs saisons ; `episodes` est alors la série
    entière. `cache` garde les lectures de Sonarr d'un appel à l'autre ; `tailles`
    donne la taille de chaque vidéo.
    """
    cache = {} if cache is None else cache
    titres = list(titres)
    gardes = [e for e in episodes if toutes or e.get("seasonNumber") == saison]
    par_numero = {(e.get("seasonNumber"), e["episodeNumber"]): e["id"] for e in gardes}
    par_absolu = {e["absoluteEpisodeNumber"]: e["id"] for e in gardes if e.get("absoluteEpisodeNumber")}
    par_fichier: dict[str, set[int]] = {}
    zones: dict[str, str] = {}  # ce que dit de la série le titre que Sonarr lit dans le nom (_lecture_zone)
    a_lire: list[str] = []
    for nom in noms:
        base = os.path.basename(nom)
        if base not in cache:
            cache[base] = _arr_request("GET", url, cle, "parse", params={"title": base}) or {}
        p = cache[base]
        info = p.get("parsedEpisodeInfo") or {}
        couverts: set[int] = set()
        serie = p.get("series") or {}
        zone = ""
        if not info or info.get("fullSeason"):
            pass
        elif serie:
            # Série reconnue : la correspondance de Sonarr fait foi, numérotation
            # de scène comprise. Une autre série ne couvre rien, sauf, en lecture
            # propre, par le titre exact de l'épisode.
            if serie.get("id") == serie_id:
                couverts = {e["id"] for e in p.get("episodes") or [] if toutes or e.get("seasonNumber") == saison}
            elif propre:
                couverts = _lecture_par_titre(nom, gardes, p.get("episodes") or [])
            zone = "serie" if serie.get("id") == serie_id or couverts else ""
        else:
            if info.get("episodeNumbers"):
                if toutes or info.get("seasonNumber") == saison:
                    couverts = {par_numero[(info.get("seasonNumber"), n)] for n in info["episodeNumbers"]
                                if (info.get("seasonNumber"), n) in par_numero}
            else:
                couverts = {par_absolu[n] for n in info.get("absoluteEpisodeNumbers") or [] if n in par_absolu}
            if propre:
                zone = _lecture_zone(info.get("seriesTitle") or "", titres)
        par_fichier[nom] = couverts
        zones[nom] = zone
        # Lue seulement si Sonarr n'en tire aucun épisode : une vidéo qu'il range dans une
        # autre saison de la série reste à lui, même si son numéro dit autre chose.
        if propre and not couverts and serie.get("id") in (None, serie_id) and not p.get("episodes"):
            a_lire.append(nom)
    if not propre:
        return par_fichier
    porte = "serie" in zones.values()
    lus: dict[str, set[int]] = {}
    if a_lire:
        # Les numéros se lisent dans toute la série : un numéro absolu n'a de sens qu'avec toutes ses saisons.
        cle_serie = ("episodes", serie_id)
        if cle_serie not in cache:
            cache[cle_serie] = _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []
        lus, porte_lu = _lecture_propre(a_lire, cache[cle_serie], saison, toutes, tailles or {}, titres, porte)
        porte = porte or porte_lu
    if porte:
        for nom, zone in zones.items():
            if zone == "autre":
                par_fichier[nom] = set()
    deja = set().union(*par_fichier.values())
    for nom, eps in lus.items():
        par_fichier[nom] = eps - deja
    return par_fichier


# ── Règle 4 : lecture propre ─────────────────────────────────────────────────
#
# Le parseur de Sonarr ne lit pas les vieux OAV ni les rips de DVD : « Hakkenden 08.avi »,
# « [Fansubber]_Ninja_Resurrection_-_01_[7FEC8F14].mkv » n'ont ni « S01E01 » ni numéro
# qu'il rattache à une série standard. Et deux séries du même nom se confondent : il
# range « [hchcsen] Rurouni Kenshin S01E01 Handsome Swordsman of Legend… » sous le remake
# de 2023, et la règle 4 a lu 0 épisode sur 27 dans le bon pack de la série de 1996, le
# 3 décembre 2026. La lecture propre complète la sienne, sans jamais la contredire.

# « S01E05 », « S01 E05 », « 1x05 » : saison et épisode. Un numéro à décimale (« Ep11.5 », « S01E11.5 ») est
# un récapitulatif ou un spécial, que TVDB range ailleurs (Nana « Ep11.5 » est S00E01) : il ne se lit pas.
_LECTURE_SXE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[\s._-]?e(\d{1,3})(?![0-9]|\.\d(?![0-9]))", re.IGNORECASE)
_LECTURE_X = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![a-z0-9]|\.\d(?![0-9]))", re.IGNORECASE)
# « Episode 05 », « Ep.05 », « E05 », « OAV 1 », « #3 » : un numéro absolu, dit comme tel.
_LECTURE_MARQUE = re.compile(r"(?<![a-z0-9])(?:[eé]pisode|ep|e|ova|oav|#)[\s._-]*(\d{1,3})(?![0-9]|\.\d(?![0-9]))",
                             re.IGNORECASE)
# Un nombre seul, de un à trois chiffres, version comprise (« 01v2 ») : ni année, ni résolution, ni « 5.1 »,
# ni « x264 », ni « 10bit ».
_LECTURE_NOMBRE = re.compile(r"(?<![a-z0-9.])(\d{1,3})(?:v\d)?(?![0-9a-z]|\.\d)", re.IGNORECASE)
_LECTURE_CROCHETS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}")
# « 01 of 13 » : le total n'est pas un numéro.
_LECTURE_TOTAL = re.compile(r"(?<![a-z0-9])(?:of|sur)[\s._-]*\d{1,3}(?![0-9])", re.IGNORECASE)
# Bandes-annonces, génériques, bonus : pas des épisodes.
_LECTURE_BONUS = re.compile(
    r"(?<![a-z])(?:trailers?|teasers?|previews?|promos?|extras?|bonus|featurettes?|interviews?|making[\s._-]?of|"
    r"commentar(?:y|ies)|specials?|omake|menus?|creditless|nc[\s._-]?(?:op|ed)\d{0,2}|(?:op|ed|sp|pv|cm)\d{1,2})(?![a-z])",
    re.IGNORECASE)
# Images de disque, dossiers de DVD et de Blu-ray : Jellyfin ne les lit pas comme des épisodes.
_LECTURE_DISQUE = re.compile(r"(?:^|/)(?:video_ts|bdmv)(?:/|$)|\.(?:iso|img)$", re.IGNORECASE)
# L'article qui ouvre un titre d'épisode : TVDB écrit « The Handsome Swordsman of Legend: … », la
# release « Handsome Swordsman of Legend … ».
_LECTURE_ARTICLE = re.compile(r"^\s*(?:the|an?|les?|la|l['’])\s+", re.IGNORECASE)
# Ce qui numérote sans nommer, devant le numéro d'une vidéo : « Episode 05 », « OAV 2 », « Vol. 3 », « Disc 1 »,
# une langue. Ces mots ne disent pas de quelle série elle est.
_LECTURE_MOTS = frozenset({
    "episode", "episodes", "ep", "eps", "ova", "ovas", "oav", "oavs", "oad", "vol", "volume", "disc", "disque", "disk",
    "dvd", "cd", "tv", "part", "partie", "chapter", "chapitre", "no", "num", "numero", "number", "sub", "subs", "dub",
    "raw", "vost", "vf", "eng", "jap", "jpn", "jp", "rus", "fr", "fra", "fre", "ita", "spa", "esp", "ger", "deu"})


class _Lu(NamedTuple):
    """L'épisode que désigne le nom d'une vidéo (_lecture_nom)."""
    saison: int | None  # None : un numéro absolu
    numero: int
    zone: str  # ce que dit de la série la partie du nom qui précède le numéro (_lecture_zone)
    seul: bool  # un nombre d'un seul chiffre, sans marque (« Youma 2 ») : il ne vaut qu'avec d'autres


def _titre_suit(reste: str, titre: str | None) -> bool:
    """Le titre exact de l'épisode ouvre `reste`, article et mots de scène compris ou non."""
    cles = {_titre_cle(x) for x in (titre or "", _LECTURE_ARTICLE.sub("", titre or ""))}
    debut = re.sub(r"^[\s._-]+", "", reste or "")
    lus = {_titre_cle(x) for x in (debut, _LECTURE_ARTICLE.sub("", debut))}
    lus |= {_TITRES_TETE_RE.sub("", x) for x in lus}
    return any(len(k) >= _TITRES_LONGUEUR_MIN and x.startswith(k) for k in cles for x in lus)


def _lecture_par_titre(nom: str, episodes: list[dict[str, Any]], autres: list[dict[str, Any]]) -> set[int]:
    """
    Une vidéo que Sonarr range sous une autre série du même nom : elle est de celle-ci si
    le titre exact de son épisode, de même numéro, suit son « SxxEyy », et que celui de
    l'épisode de l'autre série (`autres`, tels que Sonarr les lui donne) ne le suit pas.
    """
    base = os.path.splitext(os.path.basename(nom))[0]
    m = _TITRES_EPISODE_RE.search(base)
    if not m:
        return set()
    reste = base[m.end():]
    e = next((x for x in episodes if (x.get("seasonNumber"), x.get("episodeNumber"))
              == (int(m.group(1)), int(m.group(2)))), None)
    if e is None or not _titre_suit(reste, e.get("title")) or any(_titre_suit(reste, a.get("title")) for a in autres):
        return set()
    return {e["id"]}


def _lecture_sans_titre(nom: str, titres: Iterable[str]) -> str:
    """
    Le nom, chaque titre connu de la série qui s'y lit (_id_lecture) remplacé par autant
    d'espaces : les positions ne bougent pas. Le nombre d'un titre n'est pas un numéro
    d'épisode : « Golgo 13 - The Professional » n'est pas l'épisode 13, « Golgo 13 - 05 »
    est l'épisode 5.
    """
    for titre in titres:
        for cherches in _id_cherches(titre):
            jetons = _id_jetons(nom)
            lu = _id_lecture(cherches, [m for m, _ in jetons])
            if lu:
                debut = jetons[lu[0][0]][1]
                fin = _MOT_RE.match(nom, jetons[lu[0][-1]][1]).end()
                nom = nom[:debut] + " " * (fin - debut) + nom[fin:]
    return nom


def _lecture_zone(zone: str, titres: Iterable[str]) -> str:
    """
    Ce que dit de la série la partie d'un nom de vidéo qui précède son numéro : « serie »
    si elle porte un titre connu de la série, en entier, ou seulement des mots de l'un
    d'eux (« Hakkenden 08 » pour « The Hakkenden: Legend of the Dog Warriors ») ; « autre »
    si d'autres mots y font un titre (« Ninja Scroll - 01 » dans un pack de Ninja
    Resurrection) ; « » si elle n'en porte aucun (« 01 - … », « [Groupe] Episode 01 »).
    Ce qui est entre crochets (groupe, qualité) ne sert qu'à y trouver le titre de la série.
    """
    facons = [c for t in titres for c in _id_cherches(t)]
    if any(_id_lecture(c, _id_mots(zone)) for c in facons):
        return "serie"
    mots = {_id_forme(m) for m in _id_utiles(_id_mots(_LECTURE_CROCHETS.sub(" ", zone)))
            if not _ID_SUITE.match(m) and m not in _LECTURE_MOTS}
    mots = {m for m in mots if not m.isdigit()}
    if not mots:
        return ""
    return "serie" if any(mots <= set().union(*c) for c in facons) else "autre"


def _lecture_nom(chemin: str, titres: Iterable[str] = ()) -> _Lu | None:
    """
    L'épisode que le nom d'une vidéo désigne, lu sans Sonarr, une fois ôtés les titres
    connus de la série (`titres`, _lecture_sans_titre) : (saison, numéro) pour « S01E05 »
    ou « 1x05 » ; (None, numéro absolu) pour « Episode 05 », « OAV 1 », un nombre seul
    hors crochets, ou « [01] ». None si rien de sûr : deux numéros différents, marqués ou
    non (« Hakkenden OVA 2 - 05 »), un bonus, une image de disque. Un chiffre seul sans
    marque (« Youma 2 ») est noté `seul` : il ne vaut qu'avec d'autres (_lecture_propre).
    """
    if _LECTURE_DISQUE.search(chemin) or _LECTURE_BONUS.search(chemin):
        return None
    titres = list(titres)
    base = unicodedata.normalize("NFC", _id_sans_resolution(os.path.splitext(os.path.basename(chemin))[0]))
    texte = _lecture_sans_titre(base, titres)

    def vide(m: re.Match[str]) -> str:
        return " " * len(m.group())

    numeros: dict[tuple[int, int], int] = {}
    for m in [*_LECTURE_SXE.finditer(texte), *_LECTURE_X.finditer(texte)]:
        numeros.setdefault((int(m.group(1)), int(m.group(2))), m.start())
    if numeros:
        if len(numeros) > 1:
            return None
        (s, e), debut = numeros.popitem()
        return _Lu(s, e, _lecture_zone(base[:debut], titres), False)
    sans = _LECTURE_CROCHETS.sub(vide, texte)
    marques: dict[int, int] = {}
    for m in _LECTURE_MARQUE.finditer(sans):
        marques.setdefault(int(m.group(1)), m.start())
    # Les autres nombres : entre crochets seuls (« [01] »), ou hors crochets, sans marque ni total.
    nus: dict[int, tuple[int, bool]] = {}
    for m in [*re.finditer(r"\[\s*(\d{1,3})\s*\]", texte),
              *_LECTURE_NOMBRE.finditer(_LECTURE_TOTAL.sub(vide, _LECTURE_MARQUE.sub(vide, sans)))]:
        debut, seul = nus.get(int(m.group(1)), (m.start(), True))
        nus[int(m.group(1))] = (min(debut, m.start()), seul and len(m.group(1)) == 1)
    if marques:
        if len(marques) > 1 or set(nus) - set(marques):
            return None
        n, debut = marques.popitem()
        return _Lu(None, n, _lecture_zone(base[:debut], titres), False)
    if len(nus) != 1:
        return None
    n, (debut, seul) = nus.popitem()
    return _Lu(None, n, _lecture_zone(base[:debut], titres), seul)


def _lecture_propre(noms: list[str], episodes: list[dict[str, Any]], saison: int, toutes: bool,
                    tailles: dict[str, int], titres: Iterable[str] = (),
                    titre_porte: bool = False) -> tuple[dict[str, set[int]], bool]:
    """
    Épisodes des vidéos dont Sonarr ne tire rien, d'après leur nom (_lecture_nom) ;
    `episodes` est la série entière, `titres` ses titres connus. Un numéro sans saison
    est un numéro absolu : le rang de l'épisode dans la série, saisons dans l'ordre, lu
    seulement là où TVDB le numérote de même (Nana : il compte les récapitulatifs, et
    « Ep20 » serait S01E19). Il n'est sûr que si la série n'a qu'une saison,
    ou si les vidéos vont exactement de 1 au nombre d'épisodes de la série : une saison 2
    numérotée de 1 à 7 se lirait sinon comme la saison 1. Deux vidéos pour un même
    épisode (le pack de Ninja Resurrection en a trois versions) : la plus grande seule.

    Les autres vidéos du lot gardent de deux pièges :
    - quand l'une d'elles porte un titre connu de la série devant son numéro, ou une
      vidéo que Sonarr a lue (`titre_porte`), celles qui en portent un autre sont d'une
      autre série : « Ninja Scroll - 01 » dans un pack de Ninja Resurrection ;
    - un chiffre seul, sans marque, n'est lu que si le lot a aussi le 1 et le 2 ainsi
      écrits : « Youma 2 » seul, ou « Youma », « Youma 2 », « Youma 3 », sont des films.
    Rend les épisodes de chaque vidéo, et si l'une d'elles porte un titre de la série.
    """
    serie = sorted((e for e in episodes if (e.get("seasonNumber") or 0) > 0),
                   key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
    par_numero = {(e["seasonNumber"], e["episodeNumber"]): e for e in serie}
    # Le rang de l'épisode, là où il est aussi son numéro absolu chez TVDB. Ailleurs (TVDB compte les
    # récapitulatifs de Nana : « 11.5 » est l'absolu 12, S01E20 l'absolu 21), une release peut suivre l'un
    # ou l'autre : rien n'est lu.
    absolus_tvdb: dict[int, set[int]] = {}
    for e in episodes:
        if e.get("absoluteEpisodeNumber"):
            absolus_tvdb.setdefault(e["absoluteEpisodeNumber"], set()).add(e["id"])
    par_absolu = {rang: e for rang, e in enumerate(serie, 1)
                  if e.get("absoluteEpisodeNumber") in (None, rang) and absolus_tvdb.get(rang, {e["id"]}) == {e["id"]}}
    titres = list(titres)
    lus: dict[str, _Lu] = {}
    for nom in noms:
        lu = _lecture_nom(nom, titres)
        if lu:
            lus[nom] = lu
    porte = any(lu.zone == "serie" for lu in lus.values())
    if porte or titre_porte:
        lus = {nom: lu for nom, lu in lus.items() if lu.zone != "autre"}
    if not {1, 2} <= {lu.numero for lu in lus.values() if lu.seul}:
        lus = {nom: lu for nom, lu in lus.items() if not lu.seul}
    absolus = {lu.numero for lu in lus.values() if lu.saison is None}
    sur = len({e["seasonNumber"] for e in serie}) == 1 or absolus == set(range(1, len(serie) + 1))
    retenue: dict[int, str] = {}
    for nom, lu in sorted(lus.items()):
        if lu.saison is not None:
            e = par_numero.get((lu.saison, lu.numero))
        else:
            e = par_absolu.get(lu.numero) if sur else None
        if e is None or not (toutes or e["seasonNumber"] == saison):
            continue
        autre = retenue.get(e["id"])
        if autre is None or tailles.get(nom, 0) > tailles.get(autre, 0):
            retenue[e["id"]] = nom
    par_fichier: dict[str, set[int]] = {nom: set() for nom in noms}
    for eid, nom in retenue.items():
        par_fichier[nom].add(eid)
    return par_fichier, porte


_LANGUE_FRENCH = 2  # identifiant de la langue French dans Radarr et Sonarr


def _francais_seul(cf: dict[str, Any]) -> bool:
    """Format dont toutes les conditions disent « langue : French » : celui qui porte l'audio français d'un profil."""
    specs = cf.get("specifications") or []

    def champ(spec: dict[str, Any], nom: str) -> Any:
        return next((c.get("value") for c in spec.get("fields") or [] if c.get("name") == nom), None)

    return bool(specs) and all(
        s.get("implementation") == "LanguageSpecification" and not s.get("negate")
        and champ(s, "value") == _LANGUE_FRENCH and not champ(s, "exceptLanguage") for s in specs)


# Un même titre de release, avec et sans le mot MULTi : un format qui note le premier
# et pas le second note ce mot.
_MULTI_TEMOINS = ("Titre.S01.MULTi.1080p.WEB.H264-GRP", "Titre.S01.1080p.WEB.H264-GRP")


def _format_multi(cf: dict[str, Any]) -> bool:
    """
    Format qui note le mot « MULTi » du titre, sans condition de langue : il dit
    qu'une release a plusieurs pistes audio, pas que l'une d'elles est française.
    """
    specs = cf.get("specifications") or []
    if any(s.get("implementation") == "LanguageSpecification" for s in specs):
        return False
    avec, sans = _MULTI_TEMOINS
    for s in specs:
        if s.get("implementation") != "ReleaseTitleSpecification" or s.get("negate"):
            continue
        motif = next((c.get("value") for c in s.get("fields") or [] if c.get("name") == "value"), None)
        try:
            if motif and re.search(motif, avec, re.IGNORECASE) and not re.search(motif, sans, re.IGNORECASE):
                return True
        except re.error:
            continue  # syntaxe propre au moteur de l'*arr
    return False


# ── Score d'une release dans son contexte ───────────────────────────────────
#
# /parse lit un titre seul. À la recherche, l'*arr connaît aussi l'indexeur et la
# taille de la release, et son score en dépend :
# - un titre qui dit MULTi reçoit les langues du réglage « Multi Languages » de son
#   indexeur, posé sur les trackers français : Original et French ;
# - les formats de taille (profil Opti) ne s'appliquent qu'avec la taille.
# « Cars.3.2017.Custom.MULTI.VFF.2160p… » (C411) : 227 au /parse, 328 à la prise,
# « Language: Original + French » en plus. Sous Opti, un pack MULTi 1080p de C411
# sans VFF dans le titre passerait pour une VO : 3 000 points au lieu de 23 100.
# Les formats qui dépendent des langues ou de la taille sont donc rejugés comme
# l'*arr les juge (AggregateLanguages, LanguageSpecification et SizeSpecification
# de Sonarr 4.0.19 et de Radarr 7.0.3). Quand l'*arr a lui-même jugé la release
# (payload de prise, ligne de file), son jugement fait foi.

_LANGUE_INCONNUE, _LANGUE_ORIGINALE = 0, -2  # Unknown et Original dans Radarr et Sonarr
# Le test « MULTi » de Sonarr 4.0.19 et de Radarr 7.0.3 (Parser.HasMultipleLanguages) :
# « Titre.MULTi-GRP » n'en est pas une. La version de développement de Sonarr l'élargit
# (tiret, crochets, multilang) : à reprendre quand elle sortira.
_MULTI_ARR = re.compile(r"[_. ]multi[_. ]", re.IGNORECASE)
# Conditions de format qui dépendent du contexte de la release, et pas de son seul titre.
_CONDITIONS_CONTEXTE = ("LanguageSpecification", "SizeSpecification")
# Les types de release de Sonarr, tels que /parse les nomme (ReleaseTypeSpecification).
_TYPES_RELEASE = {"unknown": 0, "singleEpisode": 1, "multiEpisode": 2, "seasonPack": 3}
# Les sources de qualité, telles que /parse les nomme (SourceSpecification) : les énumérations QualitySource de
# Sonarr 4.0.19 et de Radarr 7.0.3. Puis les modificateurs de Radarr (QualityModifierSpecification).
_SOURCES = {
    "sonarr": {"unknown": 0, "television": 1, "televisionraw": 2, "web": 3, "webrip": 4, "dvd": 5, "bluray": 6,
               "blurayraw": 7},
    "radarr": {"unknown": 0, "cam": 1, "telesync": 2, "telecine": 3, "workprint": 4, "dvd": 5, "tv": 6, "webdl": 7,
               "webrip": 8, "bluray": 9},
}
_MODIFICATEURS = {"none": 0, "regional": 1, "screener": 2, "rawhd": 3, "brdisk": 4, "remux": 5}


def _indexers_multi(url: str, cle: str) -> dict[str, dict[Any, list[int]]]:
    """
    Les langues des MULTi de chaque indexeur de l'*arr, d'après son réglage « Multi
    Languages » : par nom, celui que notent la file et l'historique, et par numéro
    dans Prowlarr, qui termine l'adresse des indexeurs qu'il synchronise. Vide si
    l'*arr ne répond pas : les MULTi gardent alors les langues de leur titre.
    """
    multi: dict[str, dict[Any, list[int]]] = {"nom": {}, "prowlarr": {}}
    try:
        indexeurs = _arr_request("GET", url, cle, "indexer") or []
    except Exception as e:
        log.warning("  Indexeurs illisibles, les MULTi gardent les langues de leur titre : %s", e)
        return multi
    for i in indexeurs:
        champs = {c.get("name"): c.get("value") for c in i.get("fields") or []}
        langues = [x for x in champs.get("multiLanguages") or [] if isinstance(x, int)]
        if not langues:
            continue
        multi["nom"][(i.get("name") or "").lower()] = langues
        m = re.search(r"/(\d+)/?$", str(champs.get("baseUrl") or ""))
        if m:
            multi["prowlarr"][int(m.group(1))] = langues
    return multi


def _release_languages(arr: str, p: dict[str, Any], titre: str, multi: list[int]) -> list[int]:
    """
    Les langues que l'*arr donne à la release `titre`, lue par /parse (`p`), quand
    elle vient d'un indexeur dont les MULTi ont les langues `multi`. Si le titre dit
    MULTi, elles s'ajoutent à celles du titre ; « Original » devient la langue
    originale du média, ou « Unknown » si elle y est déjà (AggregateLanguages).
    Faute de langue dans le titre, /parse s'est replié sur la langue originale : ce
    repli n'a pas lieu quand l'indexeur en apporte.
    """
    lues = [lang.get("id") for lang in p.get("languages") or []]
    media = p.get("movie" if arr == "radarr" else "series") or {}
    if not multi or not media or not _MULTI_ARR.search(titre or ""):
        return lues
    originale = (media.get("originalLanguage") or {}).get("id", _LANGUE_INCONNUE)
    info = p.get("parsedMovieInfo" if arr == "radarr" else "parsedEpisodeInfo") or {}
    du_titre = [lang.get("id") for lang in info.get("languages") or []]
    repli = lues == [originale] and originale not in du_titre
    langues = [] if repli else [x for x in lues if x != _LANGUE_INCONNUE]
    langues += [x for x in multi if x not in langues]
    if _LANGUE_ORIGINALE in langues:
        langues.remove(_LANGUE_ORIGINALE)
        langues.append(originale if originale not in langues else _LANGUE_INCONNUE)
    return langues


def _condition(s: dict[str, Any], contexte: dict[str, Any]) -> bool | None:
    """Une condition de format jugée dans ce contexte, comme l'*arr la juge ; None si elle ne se juge pas ici."""
    champs = {c.get("name"): c.get("value") for c in s.get("fields") or []}
    sorte = s.get("implementation")
    if sorte == "LanguageSpecification":
        valeur, originale = champs.get("value"), contexte["originale"]
        langue = originale if valeur == _LANGUE_ORIGINALE and originale != _LANGUE_INCONNUE else valeur
        if champs.get("exceptLanguage"):
            oui = any(x != langue for x in contexte["langues"])
        else:
            oui = langue in contexte["langues"]
    elif sorte == "SizeSpecification":
        # Des Gio, comme Gigabytes() ; la borne basse exclue, la haute comprise.
        bas, haut = (round((champs.get(c) or 0) * 2**30) for c in ("min", "max"))
        oui = bas < contexte["taille"] <= haut
    elif sorte in ("ReleaseTitleSpecification", "ReleaseGroupSpecification"):
        # Le titre, ou l'équipe lue par /parse ; sans équipe, la condition n'est pas remplie, comme dans l'*arr.
        cible = contexte["titre"] if sorte == "ReleaseTitleSpecification" else contexte.get("groupe")
        try:
            oui = bool(cible) and bool(re.search(champs.get("value") or "", cible, re.IGNORECASE))
        except re.error:
            return None  # syntaxe propre au moteur .NET de l'*arr
    elif sorte == "ReleaseTypeSpecification" and contexte.get("type") is not None:
        oui = champs.get("value") == contexte["type"]
    elif sorte == "ResolutionSpecification" and contexte.get("qualite"):
        oui = (contexte["qualite"].get("resolution") or 0) == champs.get("value")
    elif sorte == "SourceSpecification" and contexte.get("qualite"):
        source = _SOURCES.get(contexte.get("arr") or "", {}).get(str(contexte["qualite"].get("source") or "unknown").lower())
        if source is None:
            return None
        oui = source == champs.get("value")
    elif sorte == "QualityModifierSpecification" and contexte.get("qualite"):
        modificateur = _MODIFICATEURS.get(str(contexte["qualite"].get("modifier") or "none").lower())
        if modificateur is None:
            return None
        oui = modificateur == champs.get("value")
    else:
        return None
    return not oui if s.get("negate") else oui


def _condition_group(conditions: list[dict[str, Any]], contexte: dict[str, Any]) -> bool | None:
    """Les conditions d'un même type : aucune obligatoire en échec, au moins une remplie (SpecificationMatchesGroup)."""
    jugees = [(bool(s.get("required")), _condition(s, contexte)) for s in conditions]
    if any(oui is None for _, oui in jugees):
        return None
    return not any(obligatoire and not oui for obligatoire, oui in jugees) and any(oui for _, oui in jugees)


def _format_in_context(cf: dict[str, Any], au_parse: bool, reel: dict[str, Any], lu: dict[str, Any]) -> bool:
    """
    Le format `cf` s'applique-t-il à la release dans son contexte réel (`reel`) ?
    /parse l'a jugé dans le sien (`lu` : langues du titre seul, taille nulle), d'où
    `au_parse`. Les conditions qui ne dépendent pas du contexte y ont eu le même
    sort : il se déduit le plus souvent du jugement du /parse. Sinon elles sont
    rejugées ici ; dans le doute, ce jugement reste.
    """
    par_type: dict[str, list[dict[str, Any]]] = {}
    for s in cf.get("specifications") or []:
        par_type.setdefault(s.get("implementation") or "", []).append(s)
    contexte = [t for t in par_type if t in _CONDITIONS_CONTEXTE]
    autres = [t for t in par_type if t not in _CONDITIONS_CONTEXTE]
    if not all(_condition_group(par_type[t], reel) for t in contexte):
        return False
    if au_parse or not autres:
        return True  # au /parse, les autres types étaient remplis
    if all(_condition_group(par_type[t], lu) for t in contexte):
        return False  # le contexte du /parse remplissait le format : un autre type a échoué
    jugements = [_condition_group(par_type[t], reel) for t in autres]
    return None not in jugements and all(jugements)


def _in_context(arr: str, p: dict[str, Any], titre: str, profil: dict[str, Any], multi: list[int],
                taille: int) -> dict[str, Any]:
    """
    La lecture `p` du titre par /parse, remise dans le contexte de la release : les
    langues des MULTi de son indexeur (`multi`) et sa taille. Formats, score et
    langues deviennent ceux que l'*arr lui donne à la recherche. Inchangée si
    /parse n'a pas reconnu le média (il ne donne alors ni langues ni score), ou
    si le profil n'a aucun format de contexte.
    """
    media = p.get("movie" if arr == "radarr" else "series") or {}
    formats = profil.get("formats_contexte") or {}
    if not media or not formats or "languages" not in p:
        return p
    info = p.get("parsedMovieInfo" if arr == "radarr" else "parsedEpisodeInfo") or {}
    commun = {
        "arr": arr,
        "originale": (media.get("originalLanguage") or {}).get("id", _LANGUE_INCONNUE),
        # Radarr juge le titre sans le nom du film (« A Movie.2012.Multi… »), Sonarr tel quel.
        "titre": (info.get("simpleReleaseTitle") if arr == "radarr" else None) or info.get("releaseTitle") or titre,
        "type": _TYPES_RELEASE.get(info.get("releaseType")) if arr == "sonarr" else None,
        "qualite": (info.get("quality") or {}).get("quality") or {},
        "groupe": info.get("releaseGroup"),
    }
    lu = dict(commun, langues=[lang.get("id") for lang in p.get("languages") or []], taille=0)
    langues = _release_languages(arr, p, titre, multi)
    reel = dict(commun, langues=langues, taille=taille or 0)
    trouves = list(p.get("customFormats") or [])
    score = p.get("customFormatScore") or 0
    for fid, (note, cf) in formats.items():
        avant = any(f.get("id") == fid for f in trouves)
        if _format_in_context(cf, avant, reel, lu) == avant:
            continue
        if avant:
            trouves = [f for f in trouves if f.get("id") != fid]
            score -= note
        else:
            trouves.append({"id": fid, "name": cf.get("name")})
            score += note
    return dict(p, customFormats=trouves, customFormatScore=score, languages=[{"id": x} for x in langues])


def _quality_profile(url: str, cle: str, profil_id: int | None) -> dict[str, Any]:
    """
    Qualités autorisées par le profil, et leur rang : l'ordre du profil, de la
    moins bonne à la meilleure. Plus le bonus que le profil donne aux packs
    eux-mêmes : score des formats dont une condition porte sur le type de release.
    Plus celui des formats qui notent le mot « MULTi » (_format_multi). Plus le
    seuil du français, à l'échelle du profil : les trois quarts du score de son
    format « langue : French », ou IMPORT_ASSIST_PACK_MIN_SCORE sans ce format.
    Plus les formats notés qui dépendent du contexte de la release (_in_context).
    """
    profil = (_arr_request("GET", url, cle, f"qualityprofile/{profil_id}") or {}) if profil_id else {}
    autorisees: set[int] = set()
    rangs: dict[int, int] = {}
    for rang, item in enumerate(profil.get("items") or []):
        for membre in [item] if item.get("quality") else item.get("items") or []:
            qid = (membre.get("quality") or {}).get("id")
            if qid is None:
                continue
            rangs[qid] = rang
            if item.get("allowed"):
                autorisees.add(qid)
    notes = {f.get("format"): f.get("score") or 0 for f in profil.get("formatItems") or [] if f.get("score")}
    formats = (_arr_request("GET", url, cle, "customformat") or []) if notes else []
    bonus_pack = {f["id"]: notes[f["id"]] for f in formats if f.get("id") in notes and any(
        c.get("implementation") == "ReleaseTypeSpecification" for c in f.get("specifications") or [])}
    francais = [notes[f["id"]] for f in formats if notes.get(f.get("id"), 0) > 0 and _francais_seul(f)]
    bonus_multi = {f["id"]: notes[f["id"]] for f in formats if notes.get(f.get("id"), 0) > 0 and _format_multi(f)}
    contexte = {f["id"]: (notes[f["id"]], f) for f in formats if f.get("id") in notes and any(
        c.get("implementation") in _CONDITIONS_CONTEXTE for c in f.get("specifications") or [])}
    return {"autorisees": autorisees, "rangs": rangs, "bonus_pack": bonus_pack, "bonus_multi": bonus_multi,
            "formats_contexte": contexte, "score_min": profil.get("minFormatScore") or 0,
            "seuil_fr": max(francais) * 3 // 4 if francais else IMPORT_ASSIST_PACK_MIN_SCORE}


def _score_hors_pack(p: dict[str, Any], profil: dict[str, Any]) -> int:
    """
    Score de formats d'une release lue par /parse, sans le bonus de pack : le pack
    partiel et ses remplaçants en sont tous, il ne départage rien, et ne doit pas
    faire passer le seuil à une release sans français.
    """
    bonus = sum(profil["bonus_pack"].get(f.get("id"), 0) for f in p.get("customFormats") or [])
    return (p.get("customFormatScore") or 0) - bonus


def _series_title_key(titre: str) -> str:
    """Titre de série tel que lu dans une release, comparable : sans casse, accents, ponctuation ni année."""
    t = unicodedata.normalize("NFKD", titre).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\b(19|20)\d{2}\b", " ", t)
    return re.sub(r"[^a-z0-9]+", "", t)


def _release_ref(url: str, cle: str, titre: str, profil: dict[str, Any],
                 jugement: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Titre de série, saison, score de formats et rang de qualité d'une release, d'après le parseur de Sonarr.
    Quand Sonarr l'a déjà jugée (`jugement` : formats et score du payload de prise, ou de sa ligne de file), son
    score fait foi : il connaissait l'indexeur et la taille, et rattachait la release à la série même quand son
    titre seul ne la désigne pas, ce qui vaut 0 au /parse.
    """
    p = _arr_request("GET", url, cle, "parse", params={"title": titre}) or {}
    if jugement and jugement.get("customFormatScore") is not None:
        p = dict(p, customFormatScore=jugement["customFormatScore"], customFormats=jugement.get("customFormats") or [])
    info = p.get("parsedEpisodeInfo") or {}
    qid = ((info.get("quality") or {}).get("quality") or {}).get("id")
    return {
        "series_title": _series_title_key(info.get("seriesTitle") or ""),
        # Sonarr reconnaît-il la série à ce titre seul ? « Pokemon The Series » : non.
        "connu": bool(p.get("series")),
        "season": info.get("seasonNumber"),
        "season_pack": bool(info.get("fullSeason") or info.get("isPartialSeason")) and not info.get("isMultiSeason"),
        "score": _score_hors_pack(p, profil),
        "rang": profil["rangs"].get(qid, -1),
    }


# Un tiret entre deux lettres ou chiffres : « Mushi-Shi », « Spider-Man ».
_TIRET_MOTS = re.compile(r"(?<=[^\W_])-([^\W_])")


def _pack_queries(serie: dict[str, Any], saison: int, nu: bool = False, sans_tiret: bool = False) -> list[str]:
    """
    Requêtes « Titre S01 » : titre de la série et titres alternatifs valables pour cette
    saison, deux au plus, sans accents comme les noms de releases. « Pokémon » cherche
    « Pokemon S04 », puis « Pokemon Johto League Champions S04 », et non le titre de
    scène d'une autre saison (« Pokemon Indigo League », celui de la saison 1).
    `nu` : les titres seuls, sans « S01 », que les releases d'OAV n'ont pas (lecture propre).
    `sans_tiret` : le premier de ces titres qui lie deux mots d'un tiret est aussi cherché
    sans lui, juste après, en plus des deux. « Mushi-Shi » donne « Mushi Shi S02 », puis
    « Mushishi S02 » : les releases de la saison 2 s'appellent « Mushishi », titre que
    Sonarr ne rattache qu'à la saison de scène 1.
    """
    titres = [serie.get("title") or ""] + [
        a.get("title") or "" for a in serie.get("alternateTitles") or []
        if a.get("seasonNumber") in (None, -1, saison) and a.get("sceneSeasonNumber") in (None, -1, saison)
    ]

    def requete_de(brut: str) -> str:
        titre = unicodedata.normalize("NFKD", brut).encode("ascii", "ignore").decode()
        titre = re.sub(r"\(\d{4}\)", " ", titre)
        titre = re.sub(r"['’]", "", titre)
        titre = re.sub(r"[^\w]+", " ", titre).strip()
        return (titre if nu else f"{titre} S{saison:02d}") if titre else ""

    requetes: list[str] = []
    sources: list[str] = []
    for brut in titres:
        requete = requete_de(brut)
        if requete and requete.lower() not in {r.lower() for r in requetes}:
            requetes.append(requete)
            sources.append(brut)
    requetes, sources = requetes[:2], sources[:2]
    if sans_tiret:
        for i, brut in enumerate(sources):
            colle = requete_de(_TIRET_MOTS.sub(lambda m: m.group(1).lower(), brut))
            if colle and colle.lower() not in {r.lower() for r in requetes}:
                requetes.insert(i + 1, colle)
                break
    return requetes


# ── Règle 4, lecture propre : une release que Sonarr ne lit pas ─────────────
#
# « Hakkenden: Legend of the Dog Warriors E13 of 13 [RUS, JAP] … [1990, DVDRip] »,
# « [1998] Ninja Resurrection_魔界轉生 (魔界転生)_OVA » : Sonarr n'y voit pas la série,
# ou pas la saison. La règle y lit elle-même un titre connu de la série, puis refait
# le nom pour que Sonarr le relise : c'est sous ce nom que le torrent est ajouté, et
# que Sonarr le suit jusqu'à l'import.

# Ce qui peut précéder le titre d'une release : groupe, saison, année, langues
# (« [Fansubber]  S01 [1998] [Dub-ES/EN/FR] Ninja Resurrection ~ Demonic Resurrection… »).
_PACK_PREFIXE = re.compile(
    r"\s*(?:\[[^\]]*\]|\([^)]*\)|\{[^}]*\}|s\d{1,2}(?![a-z0-9])|(?:season|saison)[\s._]*\d{1,2}(?![0-9]))[\s._-]*",
    re.IGNORECASE)
# Les saisons qu'une release nomme : « S01 », « S01-S02 », « Season 2 ».
_PACK_SAISONS = re.compile(r"(?<![a-z0-9])(?:s|season[\s._]*|saison[\s._]*)(\d{1,2})(?![0-9])", re.IGNORECASE)
# La numérotation d'une release, que remplace le « S01 » de la saison voulue : « E13 of 13 », « E01-13 »,
# « 01-13 », « S01 », « S01-S02 », « Season 1 ».
_PACK_NUMEROTATION = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,2}(?:e\d{1,3})?(?:[\s._]*-[\s._]*s?\d{1,2}(?:e\d{1,3})?)?"
    r"|(?:season|saison)[\s._]*\d{1,2}(?:[\s._]*-[\s._]*\d{1,2})?"
    r"|(?:episodes?|eps?|e)[\s._]*\d{1,3}(?:[\s._]*[-~][\s._]*e?\d{1,3})?(?:[\s._]+(?:of|sur)[\s._]+\d{1,3})?"
    r"|\d{1,3}[\s._]*[-~][\s._]*\d{1,3}(?:[\s._]+(?:of|sur)[\s._]+\d{1,3})?)(?![a-z0-9])",
    re.IGNORECASE)
_MOT_RE = re.compile(r"[^\W_]+")


def _pack_video(r: dict[str, Any]) -> bool:
    """Une release que Prowlarr range en films ou en séries : ni musique (la bande originale d'un OAV), ni livres."""
    return any(2000 <= (c.get("id") or 0) < 3000 or 5000 <= (c.get("id") or 0) < 6000
               for c in r.get("categories") or [])


def _pack_identite(nom: str, titres: list[str], annee: int | None) -> tuple[str, str, list[str]] | None:
    """
    Le titre connu de la série lu dans le nom d'une release (_id_titre_reconnu), le nom à
    partir de ce qui précède le titre, et ce qui en a été ôté. La numérotation peut
    précéder le titre (« [Fansubber]  S01 [1998] [Dub-ES/EN/FR] Ninja Resurrection… ») :
    groupe, saison, année et langues de tête sont alors mis de côté, et l'année qu'ils
    portent doit être celle de la série à un an près.
    """
    lu = _id_titre_reconnu(nom, titres, annee)
    if lu:
        return lu, nom, []
    reste, prefixe = nom or "", []
    while (m := _PACK_PREFIXE.match(reste)) and m.end():
        prefixe.append(m.group().strip(" ._-"))
        reste = reste[m.end():]
    if not prefixe or not reste:
        return None
    annees = [a for p in prefixe for a in _id_annees(p)]
    if annees and annee and not any(abs(a - annee) <= 1 for a in annees):
        return None
    lu = _id_titre_reconnu(f"{reste} {annees[0]}" if annees else reste, titres, annee)
    return (lu, reste, prefixe) if lu else None


def _pack_noms_refaits(nom: str, titre_serie: str, saison: int, titre_lu: str, prefixe: list[str]) -> list[str]:
    """
    Les noms à essayer pour une release que Sonarr ne lit pas : le titre de la série dans
    Sonarr, la saison voulue (« S01 »), puis tout ce qui suit le titre lu, sa numérotation
    en moins ; à la fin, les mentions qui précédaient le titre (« [Dub-ES/EN/FR] ») ; le
    groupe en tête (« [Kuraze] »), puis sans lui. Sonarr doit encore les relire comme la
    saison complète de la série (_pack_nom_lu).
    """
    s = unicodedata.normalize("NFC", nom or "")
    jetons = _id_jetons(_id_sans_resolution(s))
    mots = [m for m, _ in jetons]
    debut = fin = None
    for cherches in _id_cherches(titre_lu):
        lu = _id_lecture(cherches, mots)
        if lu:
            debut = jetons[lu[0][0]][1]
            fin = _MOT_RE.match(s, jetons[lu[0][-1]][1]).end()
            break
    if fin is None:
        return []
    reste = re.sub(r"^[\s._~:/-]+", "", _PACK_NUMEROTATION.sub(" ", s[fin:]))
    mentions = [p for p in prefixe[1:] if p[:1] in "[({" and not _PACK_NUMEROTATION.search(p) and not _id_annees(p)]
    tete = prefixe[0] if prefixe else (m.group(1) if (m := re.match(r"\s*(\[[^\]]+\])", s)) and m.end() <= debut else "")
    groupe = tete if tete[:1] == "[" and not _PACK_NUMEROTATION.search(tete) and not _id_annees(tete) else ""
    titre = re.sub(r"[:/\\]", " ", re.sub(r"\((\d{4})\)", r"\1", titre_serie or ""))
    base = re.sub(r"\s+", " ", f"{titre} S{saison:02d} {reste} {' '.join(mentions)}").strip()
    return list(dict.fromkeys(x for x in (f"{groupe} {base}" if groupe else "", base) if x))


def _pack_nom_lu(url: str, cle: str, serie: dict[str, Any], saison: int, titre: str, ctx: dict[str, Any],
                 toutes: bool) -> tuple[str, dict[str, Any]] | None:
    """
    Lecture propre d'une release que Sonarr ne range pas sous la saison : un titre connu de
    la série dans son nom (_pack_identite), pas d'épisode seul (« S01E05 »), pas d'autre
    saison nommée que celle-ci (d'autres avec elle si `toutes`). Rend le nom refait et sa
    lecture par Sonarr, qui doit y voir la saison complète de la série ; None sinon.
    """
    ident = _pack_identite(titre, _id_titres("sonarr", serie, ctx), serie.get("year") or None)
    if not ident or _LECTURE_SXE.search(titre):
        return None
    lu, nom, prefixe = ident
    saisons = {int(n) for n in _PACK_SAISONS.findall(titre)}
    if saisons and (saison not in saisons or (len(saisons) > 1 and not toutes)):
        return None
    for refait in _pack_noms_refaits(nom, serie.get("title") or "", saison, lu, prefixe):
        p = _arr_request("GET", url, cle, "parse", params={"title": refait}) or {}
        info = p.get("parsedEpisodeInfo") or {}
        if ((p.get("series") or {}).get("id") == serie.get("id") and info.get("seasonNumber") == saison
                and info.get("fullSeason") and not (info.get("isPartialSeason") or info.get("isMultiSeason")
                                                    or info.get("isSeasonExtra") or info.get("special"))):
            return refait, p
    return None


def _pack_candidate(
    url: str, cle: str, serie: dict[str, Any], saison: int, episodes: list[dict[str, Any]],
    a_couvrir: set[int], ref: dict[str, Any], profil: dict[str, Any], exclus: set[str], *,
    propre: bool = False, toutes: bool = False, ctx: dict[str, Any] | None = None,
    recherches: dict[str, list[dict[str, Any]]] | None = None, sans_tiret: bool | None = None,
    dernier_recours: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Cherche dans Prowlarr un pack de la saison qui apporte tous les épisodes à
    couvrir. Mieux vaut une saison sans trou : son score de formats peut être plus
    bas que celui du pack partiel, tant qu'il atteint le seuil du français du profil
    (le français reste le français), ou le score du partiel s'il est plus bas.
    À défaut, un pack d'une autre langue que Sonarr accepterait encore (score
    minimal du profil) : marqué « vo », il ne sert qu'à combler les trous, et
    seuls les fichiers de ces épisodes seront téléchargés. Avec `dernier_recours`,
    aussi un pack sous ce minimum, quand il exige du français : la VO de dernier
    recours (_pack_choice), marquée « recours ».
    Sa qualité est autorisée par le profil, et au moins aussi bonne.

    Chaque pack est noté comme Sonarr le noterait à la recherche (_in_context) :
    une MULTi reçoit les langues des MULTi de son indexeur (réglage « Multi
    Languages »), le français pour les seuls trackers français. Une MULTi restée
    sans français ne garde pas le bonus « MULTi ».
    « American.Dragon.Jake.Long…MULTI…-OldT » (OldToonsWorld, anglophone) a huit
    pistes audio, aucune en français. Au seuil du français grâce à ce bonus, un
    pack pareil aurait pu remplacer un pack partiel en VF.

    Il doit aussi porter le même titre de série que le pack partiel. Une série
    d'anthologie rassemble sous une fiche TVDB des histoires que leurs releases
    nomment chacune « S01 » : « Monster: The Lizzie Borden Story » est la saison 4
    de « Monster » pour TVDB, mais Sonarr la range en saison 1, celle de Dahmer.
    Le « S01 complet » serait alors une autre histoire que celle demandée.

    Les mieux notés d'abord ; seuls leurs .torrent sont lus, la liste des
    fichiers faisant foi. Retourne (candidat, motifs d'écart).

    En lecture propre (`propre`), une release que Sonarr ne range ni sous une autre série
    ni sous la saison voulue peut encore servir : rangée par Prowlarr en films ou en
    séries, avec un titre connu de la série, sous un nom refait que Sonarr relit comme la
    saison complète (_pack_nom_lu). Le candidat porte ce nom (`nom`), que prendra le
    torrent. Sans source dans son nom, sa qualité est inconnue de Sonarr : il ne fait
    alors que combler, comme un pack d'une autre langue. Si les requêtes « Titre S01 »
    ne donnent rien, les titres seuls sont cherchés. `toutes` : le pack peut aussi
    couvrir d'autres saisons, et `episodes` est la série entière. `recherches` garde
    les résultats de chaque requête d'un appel à l'autre. `sans_tiret` : les titres à
    tiret sont aussi cherchés sans lui (_pack_queries) ; None : selon
    IMPORT_ASSIST_SANS_TIRET_DRY_RUN.
    """
    if not (PROWLARR_URL and PROWLARR_API_KEY):
        return None, ["Prowlarr non configuré"]
    recherches = {} if recherches is None else recherches
    sans_tiret = not IMPORT_ASSIST_SANS_TIRET_DRY_RUN if sans_tiret is None else sans_tiret
    lots = [_pack_queries(serie, saison, sans_tiret=sans_tiret)] + (
        [_pack_queries(serie, saison, nu=True, sans_tiret=sans_tiret)] if propre else [])
    deja: set[str] | None = None
    vus: set[tuple[str, Any]] = set()
    lectures: dict[Any, Any] = {}
    ecartes: list[str] = []
    for n, requetes in enumerate(lots):
        resultats: list[dict[str, Any]] = []
        for requete in requetes:
            if requete not in recherches:
                recherches[requete] = _prowlarr_search(requete)
            resultats += recherches[requete]
        if deja is None:
            # Déjà dans qBittorrent, partiel compris : rien à ajouter.
            with qbit_session() as s:
                deja = exclus | {t["hash"].lower() for t in qbit_get_torrents(s)}
        cand, motifs = _pack_choice(url, cle, serie, saison, episodes, a_couvrir, ref, profil, resultats, deja, vus,
                                    propre=propre, toutes=toutes, ctx={} if ctx is None else ctx,
                                    lectures=lectures, titres_seuls=n > 0, dernier_recours=dernier_recours)
        ecartes += motifs
        if cand is not None:
            return cand, ecartes
    return None, ecartes


def _pack_choice(
    url: str, cle: str, serie: dict[str, Any], saison: int, episodes: list[dict[str, Any]],
    a_couvrir: set[int], ref: dict[str, Any], profil: dict[str, Any], resultats: list[dict[str, Any]],
    deja: set[str], vus: set[tuple[str, Any]], *, propre: bool, toutes: bool, ctx: dict[str, Any],
    lectures: dict[Any, Any], titres_seuls: bool, dernier_recours: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Le choix de _pack_candidate parmi les résultats d'un lot de requêtes."""
    seuil = min(ref["score"], profil.get("seuil_fr", IMPORT_ASSIST_PACK_MIN_SCORE))
    # Pour combler des trous, une autre langue suffit, tant que Sonarr l'accepterait. Un
    # minimum positif exige du français (Opti à 10 000) : la VO en dessous n'est plus qu'un
    # dernier recours (`dernier_recours`), au plancher de _VO_PLANCHER. Un minimum de 0 ou
    # moins (testtesttest, Opti et 4K aujourd'hui) n'en a pas : rien ne change.
    minimum = profil["score_min"]
    plancher = min(seuil, minimum, *([_VO_PLANCHER] if dernier_recours else []))
    # Saisons trouées : plusieurs titres admis, faute de pack partiel de référence.
    titres_admis = set(ref.get("series_titles") or ({ref["series_title"]} if ref.get("series_title") else set()))
    if titres_admis and ref.get("connu") is False:
        # Sonarr ne reconnaît pas le titre du pack partiel (« Pokemon The Series », la
        # version Netflix) : ses propres titres pour la série sont admis aussi. Un titre
        # qu'il connaît, comme « Monster The Lizzie Borden Story », reste seul juge.
        titres_admis |= _series_titles(url, cle, serie, saison, [])
    candidats: list[tuple[int, int, int, dict[str, Any], str, bool]] = []
    autres_titres: set[str] = set()
    detrompeur = not IMPORT_ASSIST_DETROMPEUR_DRY_RUN
    detrompees: list[str] = []  # écartées par le détrompeur
    multi: dict[Any, list[int]] | None = None  # lus au premier titre MULTi
    for r in resultats:
        titre = r.get("title") or ""
        cle_r = (titre.lower(), r.get("size"))
        if cle_r in vus:
            continue
        vus.add(cle_r)
        # Un magnet n'a pas de liste de fichiers à lire avant d'être ajouté.
        if r.get("protocol") != "torrent" or not r.get("downloadUrl"):
            continue
        if (r.get("seeders") or 0) < _PACK_MIN_SEEDERS:
            continue
        if (r.get("infoHash") or "").lower() in deja:
            continue
        if r.get("files") and r["files"] < len(a_couvrir):
            continue  # Prowlarr connaît le nombre de fichiers : trop peu
        p = _arr_request("GET", url, cle, "parse", params={"title": titre}) or {}
        info = p.get("parsedEpisodeInfo") or {}
        nom = ""
        if ((p.get("series") or {}).get("id") != serie.get("id") or info.get("seasonNumber") != saison
                or not info.get("fullSeason") or info.get("isPartialSeason") or info.get("isMultiSeason")
                or info.get("isSeasonExtra") or info.get("special")):
            # Lecture propre : Sonarr ne la range pas sous la saison, mais pas non plus sous une autre série.
            if not propre or (p.get("series") or {}).get("id") not in (None, serie.get("id")) or not _pack_video(r):
                continue
            lu = _pack_nom_lu(url, cle, serie, saison, titre, ctx, toutes)
            if lu is None:
                continue
            nom, p = lu
            info = p.get("parsedEpisodeInfo") or {}
        titre_serie = info.get("seriesTitle") or ""
        if titres_admis and _series_title_key(titre_serie) not in titres_admis:
            autres_titres.add(titre_serie)
            continue
        # Détrompeur : au nom seul, une autre œuvre est écartée. Une release ambiguë, ou dont
        # aucun titre de la série ne se lit, attend la lecture du nom de son torrent et de
        # ses vidéos, plus bas.
        v = _detrompeur("sonarr", serie, [titre], ctx, publie=r.get("publishDate"))
        if v.sens == "inconnu" and detrompeur:
            return None, [v.raison]
        if v.sens == "autre":
            if detrompeur:
                detrompees.append(f"{titre} : {v.raison}")
                continue
            _detrompe_note(f"detrompeur:{(r.get('infoHash') or titre).lower()[:120]}", "sonarr", titre, 4,
                           f"{v.raison} → release écartée des packs de {serie.get('title')} S{saison:02d}")
        lu_sous = nom or titre
        if multi is None and _MULTI_ARR.search(lu_sous):
            multi = _indexers_multi(url, cle)["prowlarr"]
        p = _in_context("sonarr", p, lu_sous, profil, (multi or {}).get(r.get("indexerId")) or [], r.get("size") or 0)
        qid = ((info.get("quality") or {}).get("quality") or {}).get("id")
        score, rang = _score_hors_pack(p, profil), profil["rangs"].get(qid, -1)
        bonus_multi = sum((profil.get("bonus_multi") or {}).get(f.get("id"), 0) for f in p.get("customFormats") or [])
        if bonus_multi and not any(lang.get("id") == _LANGUE_FRENCH for lang in p.get("languages") or []):
            score -= bonus_multi
        # Un nom refait sans source (« Ninja Resurrection S01 … OVA ») : qualité inconnue de Sonarr.
        inconnue = bool(nom) and not qid
        if (qid not in profil["autorisees"] and not inconnue) or rang < ref["rang"] or score < plancher:
            continue
        candidats.append((score, rang, r.get("seeders") or 0, r, nom, inconnue))
    ecartes: list[str] = []
    if autres_titres:
        ecartes.append("sous un autre titre : " + ", ".join(sorted(autres_titres)[:3]))
    ecartes += detrompees[:2]
    if not candidats:
        quoi = "aucune release du titre seul" if titres_seuls else "aucun pack de la saison"
        return None, [f"{quoi} à la hauteur dans Prowlarr"] + ecartes

    candidats.sort(key=lambda c: (-c[0], -c[1], -c[2]))
    titres = _id_titres("sonarr", serie, ctx) if propre else []
    # Les packs au seuil d'abord ; à défaut, ceux d'une autre langue ou d'une qualité
    # inconnue, qui ne serviront qu'à combler les trous. Chaque groupe a son lot de
    # .torrent à lire.
    for vo, groupe in ((False, [c for c in candidats if c[0] >= seuil and not c[5]]),
                       (True, [c for c in candidats if c[0] < seuil or c[5]])):
        for score, _, seeders, r, nom, inconnue in groupe[:_PACK_MAX_TORRENTS]:
            titre = r.get("title") or ""
            try:
                contenu = _fetch_torrent(r["downloadUrl"])
                meta = _torrent_meta(contenu)
            except Exception as e:
                ecartes.append(f"{titre} : .torrent illisible ({e})")
                continue
            if meta["hash"] in deja:
                ecartes.append(f"{titre} : déjà dans qBittorrent")
                continue
            noms = _video_names(meta["files"])
            if len(noms) > _PACK_MAX_FILES:
                ecartes.append(f"{titre} : {len(noms)} vidéos, trop pour être analysées")
                continue
            # Détrompeur, avec les vidéos : le pack doit être de cette série.
            v = _detrompeur("sonarr", serie, [titre, meta.get("name") or ""], ctx, videos=noms,
                            publie=r.get("publishDate"))
            if v.sens != "oeuvre":
                if detrompeur:
                    ecartes.append(f"{titre} : {v.raison}")
                    continue
                if v.sens != "inconnu":
                    _detrompe_note(f"detrompeur:{meta['hash']}", "sonarr", titre, 4,
                                   f"{v.raison} → pack écarté pour {serie.get('title')} S{saison:02d}")
            par_fichier = _pack_file_episodes(url, cle, serie["id"], saison, episodes, noms, propre=propre,
                                              toutes=toutes, cache=lectures, tailles=dict(meta["files"]),
                                              titres=titres)
            couverts = set().union(*par_fichier.values()) & a_couvrir
            if couverts == a_couvrir:
                return {"title": titre, "indexer": r.get("indexer") or "?", "seeders": seeders, "score": score,
                        "hash": meta["hash"], "torrent": contenu, "vo": vo, "par_fichier": par_fichier,
                        "nom": nom, "inconnue": inconnue, "recours": dernier_recours and score < minimum}, ecartes
            ecartes.append(f"{titre} : {len(couverts)}/{len(a_couvrir)} épisodes")
    return None, ecartes


def _pack_files_for(cand: dict[str, Any], trous: set[int]) -> list[str]:
    """Vidéos du pack qui apportent au moins un de ces épisodes : les seules à télécharger."""
    return sorted(nom for nom, eps in cand["par_fichier"].items() if eps & trous)


def _ecarts(ecartes: list[str]) -> str:
    if not ecartes:
        return ""
    return " (" + " ; ".join(ecartes[:3]) + (" ; …" if len(ecartes) > 3 else "") + ")"


def _prowlarr_search(requete: str) -> list[dict[str, Any]]:
    """Recherche texte sur tous les indexeurs de Prowlarr. Rien n'est téléchargé."""
    r = requests.get(
        f"{PROWLARR_URL}/api/v1/search",
        params={"query": requete, "type": "search", "limit": 100},
        headers={"X-Api-Key": PROWLARR_API_KEY},
        timeout=300,
    )
    r.raise_for_status()
    return r.json() or []


def _fetch_torrent(lien: str) -> bytes:
    """
    Télécharge un .torrent par son lien Prowlarr. Le lien porte une clé d'API, et
    le tracker vers lequel il redirige souvent une clé personnelle : il n'apparaît
    dans aucun message, l'erreur ne garde que son type.
    """
    try:
        with requests.get(lien, timeout=60, stream=True) as r:
            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code}")
            contenu = b""
            for bloc in r.iter_content(65536):
                contenu += bloc
                if len(contenu) > _PACK_TORRENT_MAX_BYTES:
                    raise ValueError("fichier trop gros")
            return contenu
    except requests.RequestException as e:
        # Un lien magnet (InvalidSchema) aboutit aussi ici.
        raise ValueError(type(e).__name__) from None


def _bdecode(data: bytes, i: int = 0) -> tuple[Any, int]:
    """Décode une valeur bencode à partir de la position i. Retourne (valeur, position suivante)."""
    c = data[i:i + 1]
    if c == b"i":
        fin = data.index(b"e", i)
        return int(data[i + 1:fin]), fin + 1
    if c in (b"l", b"d"):
        i += 1
        items: list[Any] = []
        while data[i:i + 1] != b"e":
            if i >= len(data):
                raise ValueError("bencode tronqué")
            v, i = _bdecode(data, i)
            items.append(v)
        return (items if c == b"l" else dict(zip(items[::2], items[1::2]))), i + 1
    if c.isdigit():
        sep = data.index(b":", i)
        n = int(data[i:sep])
        if sep + 1 + n > len(data):
            raise ValueError("bencode tronqué")
        return data[sep + 1:sep + 1 + n], sep + 1 + n
    raise ValueError("bencode invalide")


def _torrent_meta(contenu: bytes) -> dict[str, Any]:
    """Nom, fichiers (chemin, taille) et infohash v1 d'un .torrent. Les trackers n'en sortent jamais."""
    if contenu[:1] != b"d":
        raise ValueError("pas un .torrent")
    i, info, brut = 1, None, b""
    while contenu[i:i + 1] != b"e":
        if i >= len(contenu):
            raise ValueError("bencode tronqué")
        k, i = _bdecode(contenu, i)
        debut = i
        v, i = _bdecode(contenu, i)
        if k == b"info":
            info, brut = v, contenu[debut:i]
    if not isinstance(info, dict):
        raise ValueError("pas de dictionnaire info")
    nom = info.get(b"name", b"").decode("utf-8", "replace")
    if b"files" in info:
        fichiers = [("/".join(p.decode("utf-8", "replace") for p in f[b"path"]), f[b"length"])
                    for f in info[b"files"]]
    elif b"length" in info:
        fichiers = [(nom, info[b"length"])]
    else:
        raise ValueError("torrent v2 seul, non pris en charge")
    return {"name": nom, "files": fichiers, "hash": hashlib.sha1(brut).hexdigest()}


def _qbit_torrent_files(
    dl: str, attente: float
) -> tuple[dict[str, Any] | None, list[tuple[str, int]] | None]:
    """
    Le torrent et ses fichiers (chemin relatif, taille). Les fichiers valent None
    tant que qBittorrent n'a pas les métadonnées : un magnet les tient des pairs.
    """
    t, fichiers = _qbit_torrent_entries(dl, attente)
    return t, None if fichiers is None else [(f.get("name") or "", f.get("size") or 0) for f in fichiers]


def _qbit_torrent_entries(dl: str, attente: float) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    """
    Comme _qbit_torrent_files, avec chaque fichier tel que qBittorrent le donne : chemin
    relatif (`name`), taille, progression, priorité (0 : à ne pas télécharger), et son
    `index`, sa position s'il n'en a pas. Attend au plus `attente` secondes les métadonnées.
    """
    fin = time.time() + attente
    with qbit_session() as s:
        while True:
            r = s.get(f"{QBIT_URL}/api/v2/torrents/info", params={"hashes": dl}, timeout=10)
            r.raise_for_status()
            infos = r.json()
            t = infos[0] if infos else None
            if t is not None and t.get("has_metadata", True):
                r = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": dl}, timeout=10)
                r.raise_for_status()
                fichiers = [dict(f, index=f.get("index", i)) for i, f in enumerate(r.json() or [])]
                if fichiers:
                    return t, fichiers
            if time.time() >= fin:
                return t, None
            time.sleep(5)


def _qbit_info(dl: str) -> dict[str, Any] | None:
    with qbit_session() as s:
        r = s.get(f"{QBIT_URL}/api/v2/torrents/info", params={"hashes": dl}, timeout=10)
        r.raise_for_status()
        infos = r.json()
    return infos[0] if infos else None


def _qbit_post(action: str, data: dict[str, str]) -> None:
    with qbit_session() as s:
        r = s.post(f"{QBIT_URL}/api/v2/torrents/{action}", data=data, timeout=10)
        r.raise_for_status()


def _qbit_skip_files(dl: str, index: Iterable[int]) -> None:
    """Ces fichiers du torrent (leur `index`) passent en « ne pas télécharger »."""
    _qbit_post("filePrio", {"hash": dl, "id": "|".join(str(i) for i in index), "priority": "0"})


def _qbit_restart(dl: str) -> None:
    """Relance un torrent arrêté par la règle, sans masquer l'erreur qui a interrompu la vérification."""
    try:
        _qbit_post("start", {"hashes": dl})
    except Exception as e:
        log.error("  ⚠ [%s] torrent %s : relance impossible (%s), à relancer depuis qBittorrent", _regle(4), dl, e)


def _qbit_add(cand: dict[str, Any], categorie: str, ref: dict[str, Any], seulement: list[str] | None = None) -> None:
    """
    Ajoute le pack complet dans la catégorie de téléchargement du client Sonarr,
    rangé comme le torrent qu'il remplace. Il porte le titre de sa release : Sonarr,
    qui ne l'a pas pris lui-même, le reconnaît par ce titre. Une release que Sonarr ne
    lit pas porte le nom refait par la lecture propre (`nom`). Vérifie qu'il est là.

    `seulement` : chemins (dans le .torrent) des seuls fichiers à télécharger. Le
    pack est alors ajouté à l'arrêt, les autres fichiers passent en « ne pas
    télécharger », puis il démarre : Sonarr n'importera que ce qu'il trouve.
    """
    if not categorie:
        raise RuntimeError("catégorie de téléchargement inconnue")
    arret = "true" if seulement is not None else "false"
    data = {"category": categorie, "rename": cand.get("nom") or cand["title"], "tags": "cleanup-linker",
            "stopped": arret, "paused": arret}
    if ref.get("auto_tmm"):
        data["autoTMM"] = "true"
    else:
        data.update(autoTMM="false", savepath=ref.get("save_path") or "")
    with qbit_session() as s:
        r = s.post(f"{QBIT_URL}/api/v2/torrents/add", data=data, timeout=30,
                   files={"torrents": (f"{cand['hash']}.torrent", cand["torrent"], "application/x-bittorrent")})
        r.raise_for_status()
        for _ in range(10):
            r = s.get(f"{QBIT_URL}/api/v2/torrents/info", params={"hashes": cand["hash"]}, timeout=10)
            r.raise_for_status()
            if r.json():
                break
            time.sleep(1)
        else:
            raise RuntimeError("qBittorrent n'a pas ajouté le torrent")
        if seulement is None:
            return
        r = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": cand["hash"]}, timeout=10)
        r.raise_for_status()
        fichiers = r.json() or []
        # qBittorrent préfixe les chemins du dossier racine du torrent, ou pas, selon sa disposition.
        garder = [any(f.get("name") == g or (f.get("name") or "").endswith("/" + g) for g in seulement) for f in fichiers]
        if not any(garder):
            # Laissé à l'arrêt : rien de ce qu'il fallait n'est dans le torrent.
            raise RuntimeError("aucun des fichiers voulus dans le torrent ajouté, laissé à l'arrêt")
        sauter = [str(f.get("index", i)) for i, (f, g) in enumerate(zip(fichiers, garder)) if not g]
        if sauter:
            r = s.post(f"{QBIT_URL}/api/v2/torrents/filePrio", timeout=10,
                       data={"hash": cand["hash"], "id": "|".join(sauter), "priority": "0"})
            r.raise_for_status()
        r = s.post(f"{QBIT_URL}/api/v2/torrents/start", data={"hashes": cand["hash"]}, timeout=10)
        r.raise_for_status()


def _sonarr_blocklist(url: str, cle: str, serie_id: int, dl: str) -> bool:
    """
    Sort le téléchargement de la file Sonarr en le blacklistant : ni suppression
    dans le client, ni nouvelle recherche — le pack complet est déjà là.
    Retourne False s'il n'apparaît pas dans la file.
    """
    return _arr_blocklist("sonarr", url, cle, serie_id, dl)


def _arr_blocklist(arr: str, url: str, cle: str, media_id: int, dl: str) -> bool:
    """
    Comme _sonarr_blocklist, pour Sonarr ou Radarr : la release va en liste noire pour ce
    média seulement, sans suppression dans le client ni nouvelle recherche. Retourne False
    si le téléchargement n'apparaît pas dans la file.
    """
    param = {"movieId": media_id} if arr == "radarr" else {"seriesId": media_id}
    for essai in range(3):
        if essai:
            time.sleep(10)  # l'*arr rafraîchit sa file quelques secondes après le grab
        ids = [q["id"] for q in _arr_request("GET", url, cle, "queue/details", params=param) or []
               if (q.get("downloadId") or "").lower() == dl]
        if ids:
            _arr_request("DELETE", url, cle, f"queue/{ids[0]}",
                         params={"removeFromClient": "false", "blocklist": "true", "skipRedownload": "true"})
            return True
    return False


def _pure_crossseeds(s: requests.Session, t: dict[str, Any], tous: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Les torrents dont chaque vidéo est un lien d'une vidéo de `t` : ses cross-seeds, ou la
    même release prise sur un autre tracker. Ils ne servent à rien de plus que lui. Lus
    dans les listes de fichiers ; les candidats viennent de l'index et du nom, jamais du
    nom seul (plusieurs torrents s'appellent « Season 2 » sans rien partager).
    """
    def videos(h: str, base: str) -> set[int]:
        rep = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": h}, timeout=30)
        rep.raise_for_status()
        inodes: set[int] = set()
        for f in rep.json() or []:
            p = os.path.join(base.rstrip("/"), f.get("name") or "")
            if os.path.splitext(p)[1].lower() in VIDEO_EXTENSIONS:
                try:
                    inodes.add(os.lstat(p).st_ino)
                except OSError:
                    continue
        return inodes

    par_hash = {x["hash"].lower(): x for x in tous}
    h = t["hash"].lower()
    moi = par_hash.get(h, t)
    mes = videos(h, moi.get("save_path") or "")
    if not mes:
        return []
    candidats = {x for x, o in par_hash.items() if o.get("name") == moi.get("name")}
    liste = sorted(mes)
    with _db_lock:
        with get_db() as conn:
            for i in range(0, len(liste), _SQL_CHUNK):
                lot = liste[i:i + _SQL_CHUNK]
                candidats |= {r[0].lower() for r in conn.execute(
                    f"SELECT DISTINCT torrent_hash FROM files WHERE stale = 0 AND torrent_hash IS NOT NULL "
                    f"AND inode IN ({','.join('?' * len(lot))})", lot)}
    candidats.discard(h)
    out = []
    for c in sorted(candidats):
        o = par_hash.get(c)
        if not o or not o.get("category") or o.get("category") == TARGET_CAT:
            continue
        siennes = videos(c, o.get("save_path") or "")
        if siennes and siennes <= mes:
            out.append(o)
    return out


def _assist_trash(t: dict[str, Any], arreter: bool = True) -> bool:
    """
    Le torrent part en corbeille, arrêté : un pack partiel à peine entamé, un
    téléchargement mort n'ont rien à seeder (`arreter=False` le laisse en route).
    Sauf s'il partage son dossier avec un autre torrent — un pack complet publié
    sous le même nom : ATM emporterait les fichiers de l'autre dans le dossier de
    la corbeille. Il reste alors dans sa catégorie. True s'il est parti.

    Ses cross-seeds aux mêmes fichiers le suivent (_pure_crossseeds) : un média part
    dans toutes ses versions. Un cross-seed fini continue de seeder dans la corbeille.
    Si leur recherche échoue, le torrent part seul, comme avant.
    """
    jumeaux: list[dict[str, Any]] = []
    with qbit_session() as s:
        tous = qbit_get_torrents(s)
        partage = _shared_content({t["hash"]}, tous)
        actions = [("stop", {"hashes": t["hash"]})] if arreter else []
        if not partage:
            actions.insert(0, ("setCategory", {"hashes": t["hash"], "category": TARGET_CAT}))
        for action, data in actions:
            r = s.post(f"{QBIT_URL}/api/v2/torrents/{action}", data=data, timeout=10)
            r.raise_for_status()
        if not partage:
            try:
                candidats = _pure_crossseeds(s, t, tous)
            except Exception as e:
                log.warning("  Cross-seeds de %s non cherchés : %s", t.get("name"), e)
                candidats = []
            # Comme pour lui : un cross-seed dont le dossier est celui d'un autre torrent reste.
            partages = _shared_content({t["hash"]} | {c["hash"] for c in candidats}, tous)
            jumeaux = [c for c in candidats if c["hash"].lower() not in partages]
            for c in jumeaux:
                r = s.post(f"{QBIT_URL}/api/v2/torrents/setCategory", timeout=10,
                           data={"hashes": c["hash"], "category": TARGET_CAT})
                r.raise_for_status()
                if arreter and not _must_seed(c):
                    r = s.post(f"{QBIT_URL}/api/v2/torrents/stop", data={"hashes": c["hash"]}, timeout=10)
                    r.raise_for_status()
    if partage:
        return False
    log_move(t["hash"], t.get("name", ""), t.get("category", ""), "assist")
    for c in jumeaux:
        log_move(c["hash"], c.get("name", ""), c.get("category", ""), "assist")
        log.info("    + en corbeille aussi, mêmes fichiers : [%s] %s", c.get("category"), c.get("name"))
    return True


def _pack_register(serie_id: int, saison: int, ancien: str, cand: dict[str, Any],
                   etape: str, episodes: set[int]) -> None:
    """
    Note un pack ajouté par la règle 4. `files` garde la lecture de chacune de ses vidéos
    (chemin dans le .torrent → épisodes) : Sonarr ne numérote pas celles qu'il ne sait
    pas lire, _pack_finish les importe alors d'après elle.
    """
    fichiers = {nom: sorted(eps) for nom, eps in (cand.get("par_fichier") or {}).items() if eps}
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO pack_replace (series_id, season, old_hash, new_hash, new_title, stage, episodes, files) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (serie_id, saison, ancien, cand["hash"], cand["title"], etape, json.dumps(sorted(episodes)),
                 json.dumps(fichiers)),
            )


def _pack_attempts(serie_id: int, saison: int) -> int:
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM pack_replace WHERE series_id = ? AND season = ? AND at > ?",
                (serie_id, saison, int(time.time()) - _PACK_ATTEMPTS_WINDOW),
            ).fetchone()[0]


def _pack_replacement(h: str, colonne: str = "new_hash") -> sqlite3.Row | None:
    """Dernier remplacement où ce torrent est le pack complet (new_hash) ou le partiel (old_hash)."""
    if colonne not in ("new_hash", "old_hash"):
        raise ValueError(colonne)
    with _db_lock:
        with get_db() as conn:
            return conn.execute(
                f"SELECT * FROM pack_replace WHERE {colonne} = ? ORDER BY id DESC LIMIT 1", (h.lower(),)
            ).fetchone()


# ── Détrompeur : une release désigne-t-elle ce média, ou une autre œuvre du même titre ? ──
#
# L'*arr rattache une release à un média par son titre seul. Le titre d'un remake (Kenshin
# 2023, Ranma 2024), d'un film du même nom (Ninja Scroll) ou d'une série qui l'allonge
# (« Monster: The Jeffrey Dahmer Story », où l'on lit « Monster ») lui convient aussi. En
# novembre 2026, un pack de Dahmer a écrasé l'anime Monster. Le 2 décembre, la règle 4 a
# relancé deux packs du remake de Kenshin, qu'elle avait arrêtés à 0 épisode sur 27 et sur
# 35 de la série de 1996 : rien de faux n'a été importé, mais rien ne l'empêchait.
#
# À l'inverse, TVDB, que suit Sonarr, range parfois sous une seule série ce que TMDB
# sépare : Pokémon Horizons y est une saison de Pokémon. Une release de ces parties est
# bien du média (_trier_oeuvres).
#
# Le détrompeur cherche dans TMDB, par Seerr, les autres œuvres qui portent un titre du
# média (_homonymes), puis lit chaque nom de release (_detrompeur). Une œuvre dont le
# titre couvre plus de mots du nom que tout titre du média est celle que le nom désigne
# (« Monster: The Jeffrey Dahmer Story »). À titre égal, ce qui les distingue décide :
# l'année, la date de publication, des épisodes ou une saison plutôt qu'un film, un numéro
# ou une saison que l'autre n'atteint pas (« One Piece - 1155 » face à la série de 2023),
# les titres exacts des épisodes. Face à un film, l'année exacte du média l'emporte sur
# la sienne, un an plus tôt ou plus tard (« Teddy.2020 » face à un autre Teddy, de
# 2021). Sinon, la release est ambiguë. À titre égal, un homonyme ancien et presque
# inconnu ne fait pas douter : le « Monster » coréen de 2016 (8 votes TMDB) face à
# l'anime (886). Une année qui n'est ni celle du média, ni celle d'une autre œuvre
# connue, fait douter sans condamner : un nom se trompe parfois d'année (« Interstella
# 5555 (2001) », l'album).
#
# L'*arr rattache aussi une release par l'identifiant que lui donne l'indexeur, sans aucun
# titre. Le 10 décembre 2026, Radarr a pris Ray.2004, le film de 2004, pour Ray Gunn
# (2026) : DigitalCore lui donnait l'identifiant IMDb de Ray Gunn. Un nom qui ne porte
# aucun titre du média désigne une autre œuvre s'il porte une année qui n'est pas la
# sienne, ou s'il est publié plus d'un an avant sa sortie, et que l'*arr lui-même ne le
# lit pas comme ce média. Ce jugement appartient au contrôle des prises : tant qu'il
# simule, le verdict reste « rien », avec la raison qu'il aurait donnée (`sans_titre`).
#
# Verdicts : « oeuvre » (ce média), « autre » (une autre œuvre), « ambigu » (rien ne les
# départage), « rien » (aucun titre du média dans le nom), « inconnu » (Seerr ne répond pas).

# Les homonymes d'un média, et les fiches TMDB lues, sont gardés tant que ça.
_HOMONYMES_DUREE = 24 * 3600
# Titres du média cherchés au plus, chacun en français et en anglais.
_HOMONYMES_REQUETES = 3
# Une release publiée plus tôt que ça avant la sortie d'une œuvre n'en est pas : marge
# des fuites et des avant-premières. Pour le média lui-même, un an : sa date dans l'*arr
# peut être celle d'une autre sortie que la première.
_DETROMPEUR_AVANCE = 30 * 86400
_DETROMPEUR_AVANCE_MEDIA = 365 * 86400
# Une date de publication plus ancienne est une date par défaut d'indexeur (1995-01-01).
_DETROMPEUR_PUBLIE_MIN = 788918400
# À titre égal, un homonyme sorti depuis plus de tant, et qui a moins de cette part des
# votes TMDB du média, est ignoré : ses releases sont rares. Un homonyme récent compte
# toujours : ses releases viennent avant ses votes.
_DETROMPEUR_RECENT = 3 * 365 * 86400
_DETROMPEUR_PART_VOTES = 0.1
# Une série encore en production peut ajouter une saison à son total d'épisodes.
_DETROMPEUR_A_VENIR = 13
# Vidéos lues au plus pour savoir si l'une porte un titre du média, quand aucun nom de la
# release n'en porte : au-delà, le nom des premières suffit.
_DETROMPEUR_SANS_TITRE_VIDEOS = 100
# Les parties d'un film, pas des épisodes : « CD1 », « Disc 2 », « Part 1 », « Vol. 2 ».
_DETROMPEUR_PARTIES = re.compile(r"(?<![a-z])(?:cd|dis[ck]|disque|part|partie|vol(?:ume)?)[\s._-]*\d",
                                 re.IGNORECASE)
# Un numéro absolu de quatre chiffres (« One.Piece.E1063 ») : _LECTURE_MARQUE s'arrête à
# trois. Rien de collé après : « [E1234ABC] » est une somme de contrôle.
_DETROMPEUR_ABSOLU = re.compile(r"(?<![a-z0-9])(?:[eé]pisode|ep|e)[\s._-]*(\d{4})(?![0-9a-z])", re.IGNORECASE)
# Une résolution écrite sans son « p » (« Titre.1080.WEB ») n'est pas un numéro sans marque
# (_numero_apres_titre). L'épisode 1080 de One Piece reste donc à lire autrement.
_DETROMPEUR_RESOLUTIONS = frozenset({"1080", "2160"})
# Lettres seules qui ne distinguent pas un titre : articles et liaisons d'une lettre
# (« A Quiet Place », « Y tu mamá también », « O Brother », « Romeo e Giulietta »).
_DETROMPEUR_LETTRES_VIDES = frozenset({"a", "e", "o", "u", "y"})


class _Oeuvre(NamedTuple):
    """Une œuvre de TMDB, telle que la recherche de Seerr la donne."""
    type: str  # « movie » ou « tv »
    id: int
    nom: str
    date: str  # AAAA-MM-JJ de sa sortie, ou de sa première diffusion ; « » si inconnue
    titres: tuple[str, ...]  # en français, en anglais, d'origine
    votes: int


class _Verdict(NamedTuple):
    """Le jugement du détrompeur sur une release (voir plus haut)."""
    sens: str  # « oeuvre », « autre », « ambigu », « rien » ou « inconnu »
    raison: str
    # Aucun titre du média dans les noms, et de quoi dire qu'ils désignent une autre œuvre : pourquoi
    # (_detrompeur). Le verdict est alors « autre », ou « rien » tant que le contrôle des prises simule.
    sans_titre: str = ""


class _Lecture(NamedTuple):
    """Un titre lu dans un nom (_lire_titres)."""
    precision: int  # mots utiles du nom que le titre couvre, et ses lettres seules (_lettres_titre)
    annees: tuple[int, ...]  # les années du nom, hors du titre lu
    allonge: str = ""  # le titre lu et les mots qui l'allongent (_titre_allonge) ; « » sans
    annees_titre: tuple[int, ...] = ()  # les années lues comme mots du titre : « What If 2021 », alias de Sonarr


class _Homonymes(NamedTuple):
    """Ce que Seerr dit des autres œuvres du même titre qu'un média (_trier_oeuvres)."""
    oeuvres: list[_Oeuvre]  # les autres œuvres
    votes: int | None  # les votes TMDB du média ; None s'il n'est pas parmi les résultats
    parties: tuple[str, ...]  # les titres des œuvres de TMDB que Sonarr range sous la série


# (arr, tmdb du média) → (lus à, homonymes) ; (arr, tmdb du média, titre allongé) → (lus à, homonymes) ;
# route Seerr → (lue à, fiche, ou le refus de Seerr : une saison qui n'existe pas n'est pas redemandée).
_homonymes_cache: dict[tuple[str, Any], tuple[float, _Homonymes]] = {}
_homonymes_noms: dict[tuple[str, Any, str], tuple[float, _Homonymes]] = {}
_seerr_fiches: dict[str, tuple[float, Any]] = {}


def _seerr_search(requete: str, langue: str) -> list[dict[str, Any]]:
    """
    Films et séries que Seerr (TMDB) trouve pour ce texte, première page. La requête est
    encodée en %20 : Seerr refuse le « + » que requests met pour une espace.
    """
    r = requests.get(f"{SEERR_URL}/api/v1/search?query={quote(requete, safe='')}&page=1&language={langue}",
                     headers={"X-Api-Key": SEERR_API_KEY}, timeout=60)
    r.raise_for_status()
    return [x for x in (r.json() or {}).get("results") or [] if x.get("mediaType") in ("movie", "tv")]


def _seerr_garde(route: str) -> dict[str, Any]:
    """
    Une fiche de Seerr en anglais (« tv/123 », « tv/123/season/1 »), gardée _HOMONYMES_DUREE,
    comme son refus (4xx). Une panne (5xx, réseau) n'est pas gardée.
    """
    garde = _seerr_fiches.get(route)
    if garde and time.time() - garde[0] < _HOMONYMES_DUREE:
        if isinstance(garde[1], Exception):
            raise garde[1]
        return garde[1]
    try:
        fiche = _seerr_get(route, language="en") or {}
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code < 500:
            _seerr_fiches[route] = (time.time(), e)
        raise
    _seerr_fiches[route] = (time.time(), fiche)
    return fiche


def _date_epoch(valeur: Any) -> float:
    """Une date (« 2023-07-07 », ISO 8601, ou des secondes) en secondes UTC ; 0 si absente ou illisible."""
    if isinstance(valeur, (int, float)) and not isinstance(valeur, bool):
        return float(valeur) if valeur > 0 else 0.0
    try:
        return (datetime.strptime(str(valeur or "")[:10], "%Y-%m-%d") - datetime(1970, 1, 1)).total_seconds()
    except ValueError:
        return 0.0


def _jour(secondes: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(secondes))


def _cle_titre(titre: str) -> str:
    """
    Un titre comparable d'une écriture à l'autre : ses mots utiles collés, sans année ni
    ponctuation. « Ranma ½ », « Ranma 1/2 » et « Ranma1/2 » donnent tous « ranma12 ».
    """
    return "".join(_id_forme(m) for m in _id_utiles(_id_mots(re.sub(r"\(\d{4}\)", " ", titre or ""))))


def _titres_canoniques(arr: str, media: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """
    Les titres propres du média : celui de l'*arr, son titre d'origine, ceux de Seerr (TMDB)
    en français et en anglais. Pas ses titres alternatifs : un alias peut être le titre
    d'une autre œuvre (« Rurouni Kenshin », alias du remake de 2023 dans Sonarr).
    """
    titres = [media.get("title"), media.get("originalTitle")]
    tmdb = media.get("tmdbId")
    if tmdb and SEERR_URL and SEERR_API_KEY:
        _id_titres(arr, media, ctx)  # lit les titres de Seerr, gardés dans ctx
        titres += (ctx.get("titres_seerr") or {}).get((arr, tmdb)) or []
    return list(dict.fromkeys(t for t in titres if t))


def _titres_alias(media: dict[str, Any]) -> list[str]:
    return [a.get("title") for a in media.get("alternateTitles") or [] if a.get("title")]


def _seerr_oeuvres(requetes: Iterable[str], langues: tuple[str, ...],
                   pour: Any) -> dict[tuple[str, Any], dict[str, Any]] | None:
    """
    Les films et séries que Seerr trouve pour ces textes, première page de chaque recherche,
    réunis par œuvre avec leurs titres dans chaque langue. None s'il ne répond pas ; une
    recherche qu'il refuse (4xx) est passée.
    """
    trouvees: dict[tuple[str, Any], dict[str, Any]] = {}
    for requete in requetes:
        for langue in langues:
            try:
                resultats = _seerr_search(requete, langue)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code < 500:
                    log.warning("  Recherche Seerr « %s » refusée (%s)", requete, e)
                    continue
                log.warning("  Homonymes de %s inconnus : Seerr ne répond pas (%s)", pour, e)
                return None
            except Exception as e:
                log.warning("  Homonymes de %s inconnus : Seerr ne répond pas (%s)", pour, e)
                return None
            for r in resultats:
                o = trouvees.setdefault((r["mediaType"], r.get("id")), {"r": r, "titres": []})
                o["titres"] += [r.get("title") or r.get("name"), r.get("originalTitle") or r.get("originalName")]
                if langue == "en":
                    o["r"] = r  # le nom anglais, pour les comptes rendus
    return trouvees


# Un tiret entre deux espaces sépare, dans un titre de TMDB, ce qui précède le nom que les
# releases donnent souvent à l'œuvre : « DAHMER - Monster: The Jeffrey Dahmer Story ».
_DETROMPEUR_TIRET = re.compile(r"\s[-–—]\s")


def _titres_tmdb(titres: Iterable[str]) -> tuple[str, ...]:
    """
    Les titres d'une œuvre de TMDB, et la fin de ceux qui ont un tiret si elle a deux mots
    utiles au moins : « Monster.The.Jeffrey.Dahmer.Story.S01 » nomme ainsi « DAHMER -
    Monster: The Jeffrey Dahmer Story ». Pas le début : souvent un mot seul, ou le nom
    d'une franchise que portent d'autres œuvres.
    """
    tous: list[str] = []
    for t in titres:
        if not t:
            continue
        tous.append(t)
        morceaux = _DETROMPEUR_TIRET.split(t, maxsplit=1)
        if len(morceaux) == 2 and len(_id_utiles(_id_mots(morceaux[1]))) >= 2:
            tous.append(morceaux[1].strip())
    return tuple(dict.fromkeys(tous))


def _tvdb_de(ident: Any) -> Any:
    """
    L'identifiant TVDB d'une série de TMDB, d'après sa fiche dans Seerr ; None si elle n'en
    a pas, ou si Seerr refuse la fiche (4xx). Une panne de Seerr remonte.
    """
    try:
        fiche = _seerr_garde(f"tv/{ident}")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code < 500:
            return None
        raise
    return (fiche.get("externalIds") or {}).get("tvdbId")


def _trier_oeuvres(arr: str, media: dict[str, Any], ctx: dict[str, Any],
                   trouvees: dict[tuple[str, Any], dict[str, Any]]) -> _Homonymes:
    """
    Les œuvres trouvées (_seerr_oeuvres), sans le média lui-même, ni une œuvre de l'autre
    type, du même titre, sortie à un an près : la même, éditée en OAV et en film (Blood
    Reign, Ninja Resurrection).

    Ni, pour une série, une partie de la série : Sonarr suit TVDB, qui range parfois sous
    une seule série ce que TMDB sépare. « Pokémon Horizons » est la saison 20 de Pokémon
    pour TVDB, Dahmer et Lizzie Borden des saisons de l'anthologie Monster. Une série de
    TMDB en est une partie si l'un des titres alternatifs du média dans Sonarr est l'un des
    siens (ou ce qui précède ou suit son tiret), à l'année de ce titre s'il en porte une, et
    si sa fiche ne la rattache pas à une autre série de TVDB. Pas un titre alternatif qui
    n'est qu'un titre propre du média, ou son début : « The Office », pour « The Office
    (US) », est aussi le titre de la série anglaise, que TMDB ne rattache pas toujours à
    TVDB. « Rurouni Kenshin », alias du remake de 2023, est celui de la série de 1996 : TVDB
    les distingue. Les titres de ces parties sont rendus à part : ce sont ceux du média.
    Une panne de Seerr remonte.
    """
    tmdb = media.get("tmdbId")
    tvdb = media.get("tvdbId")
    type_media = "movie" if arr == "radarr" else "tv"
    annee = int(media.get("year") or 0)
    propres = {_cle_titre(t) for t in _titres_canoniques(arr, media, ctx)} - {""}
    cles_media = propres | ({_cle_titre(t) for t in _titres_alias(media)} - {""})
    # Les titres alternatifs qui peuvent nommer une partie de la série : (clé, année du titre ou None).
    parties_alias: list[tuple[str, int | None]] = []
    if type_media == "tv":
        for t in _titres_alias(media):
            cle_t = _cle_titre(t)
            if cle_t and not any(p.startswith(cle_t) for p in propres) and _id_ecriture_latine(t):
                m = re.search(r"\((\d{4})\)", t)
                parties_alias.append((cle_t, int(m.group(1)) if m else None))
    votes: int | None = None
    oeuvres: list[_Oeuvre] = []
    parties: list[str] = []
    for (type_, ident), o in trouvees.items():
        r = o["r"]
        titres = _titres_tmdb(o["titres"])
        date = str((r.get("releaseDate") if type_ == "movie" else r.get("firstAirDate")) or "")[:10]
        an = int(date[:4]) if date[:4].isdigit() else 0
        cles_h = {_cle_titre(t) for t in titres} - {""}
        meme_titre = bool(cles_media & cles_h)
        proche = bool(an and annee and abs(an - annee) <= 1)
        if type_ == type_media and (ident == tmdb if tmdb else meme_titre and proche):
            votes = int(r.get("voteCount") or 0)
            continue
        if type_ != type_media and meme_titre and proche:
            continue
        if type_ == "tv" and parties_alias:
            cles_parties = cles_h | {_cle_titre(m) for t in titres for m in _DETROMPEUR_TIRET.split(t)}
            if (any(c in cles_parties and (a is None or not an or abs(a - an) <= 1) for c, a in parties_alias)
                    and (tvdb_h := _tvdb_de(ident)) in (None, tvdb)):
                log.debug("  %s : partie de %s pour TVDB (%s)", r.get("name"), media.get("title"), tvdb_h)
                parties += titres
                continue
        oeuvres.append(_Oeuvre(type_, ident, r.get("title") or r.get("name") or "?", date, titres,
                               int(r.get("voteCount") or 0)))
    return _Homonymes(oeuvres, votes, tuple(dict.fromkeys(parties)))


def _homonymes(arr: str, media: dict[str, Any], ctx: dict[str, Any]) -> _Homonymes | None:
    """
    Les autres œuvres de TMDB qui portent un titre du média (_trier_oeuvres). Ses titres en
    écriture latine, les propres (_titres_canoniques) d'abord, _HOMONYMES_REQUETES au plus,
    sont cherchés dans Seerr en français et en anglais, première page de chaque recherche.
    Vide sans Seerr ; None s'il ne répond pas.
    """
    if not (SEERR_URL and SEERR_API_KEY):
        return _Homonymes([], None, ())
    tmdb = media.get("tmdbId")
    cache_cle = (arr, tmdb or f"id{media.get('id')}")
    garde = _homonymes_cache.get(cache_cle)
    if garde and time.time() - garde[0] < _HOMONYMES_DUREE:
        return garde[1]
    # Ses titres propres d'abord, puis ses titres alternatifs : l'un d'eux peut être le titre
    # d'une autre œuvre. Un titre qui ne fait qu'allonger un titre déjà cherché est passé :
    # chercher « Pokémon » trouve aussi « Pokémon : la ligue indigo ».
    requetes: dict[str, str] = {}
    for t in [*_titres_canoniques(arr, media, ctx), *_titres_alias(media)]:
        cle_t = _cle_titre(t or "")
        if t and cle_t and _id_ecriture_latine(t) and not any(cle_t.startswith(k) for k in requetes):
            requetes[cle_t] = re.sub(r"\s+", " ", re.sub(r"\(\d{4}\)", " ", t)).strip()
    trouvees = _seerr_oeuvres(list(requetes.values())[:_HOMONYMES_REQUETES], ("fr", "en"), media.get("title"))
    if trouvees is None:
        return None
    try:
        resultat = _trier_oeuvres(arr, media, ctx, trouvees)
    except Exception as e:
        log.warning("  Homonymes de %s inconnus : Seerr ne répond pas (%s)", media.get("title"), e)
        return None
    _homonymes_cache[cache_cle] = (time.time(), resultat)
    return resultat


def _homonymes_du_nom(arr: str, media: dict[str, Any], ctx: dict[str, Any], allonge: str) -> _Homonymes | None:
    """
    Les œuvres que Seerr trouve pour le titre allongé d'un nom (_titre_allonge), en anglais,
    première page, triées comme celles du média (_trier_oeuvres). Une œuvre au titre plus
    long que celui du média n'est pas toujours sur la première page de la recherche de son
    titre : « Monster » ne donne pas « Dahmer – Monster: The Jeffrey Dahmer Story », dont
    un pack avait écrasé l'anime Monster en novembre 2026. None si Seerr ne répond pas.
    """
    cle = (arr, media.get("tmdbId") or f"id{media.get('id')}", _cle_titre(allonge))
    garde = _homonymes_noms.get(cle)
    if garde and time.time() - garde[0] < _HOMONYMES_DUREE:
        return garde[1]
    trouvees = _seerr_oeuvres([allonge], ("en",), allonge)
    if trouvees is None:
        return None
    try:
        resultat = _trier_oeuvres(arr, media, ctx, trouvees)
    except Exception as e:
        log.warning("  Œuvres nommées « %s » inconnues : Seerr ne répond pas (%s)", allonge, e)
        return None
    _homonymes_noms[cle] = (time.time(), resultat)
    return resultat


def _facons_nom(nom: str) -> list[tuple[list[str], list[str]]]:
    """
    Les façons de lire un nom de release ou de vidéo : ses mots, puis, s'il commence par ce
    qui peut précéder un titre (_PACK_PREFIXE : groupe, saison, année, langues), les mots
    qui suivent. Chacune avec les mots mis de côté devant, dont les années comptent.
    """
    base, ext = os.path.splitext(nom or "")
    texte = _id_sans_resolution(base if ext.lower() in VIDEO_EXTENSIONS else (nom or ""))
    facons: list[tuple[list[str], list[str]]] = [([], _id_mots(texte))]
    reste = texte
    while (m := _PACK_PREFIXE.match(reste)) and m.end():
        reste = reste[m.end():]
    if reste.strip() and reste != texte:
        facons.append((_id_mots(texte[:len(texte) - len(reste)]), _id_mots(reste)))
    return facons


def _cle_lue(cle: str, mots: list[str]) -> list[int] | None:
    """
    Les positions de mots utiles qui se suivent dans la partie titre d'un nom (avant sa
    suite : _ID_SUITE), et qui, collés, font la clé d'un titre (_cle_titre) ; None sinon.
    « Ranma 1/2 » se lit ainsi pour « Ranma ½ », que _id_lecture ne voit pas.
    """
    fin = next((i for i in range(1, len(mots)) if _ID_SUITE.match(mots[i])), len(mots))
    for debut in range(fin):
        colle, pris = "", []
        for i in range(debut, fin):
            if not _id_utiles([mots[i]]):
                if not pris:
                    break
                continue
            colle += _id_forme(mots[i])
            pris.append(i)
            if colle == cle:
                return pris
            if not cle.startswith(colle):
                break
    return None


def _lettres_titre(titre: str) -> list[str]:
    """
    Les lettres seules d'un titre, telles qu'elles sont comparées (_id_forme), hors articles
    et liaisons : _id_cherches les ignore, mais le « Z » de « Dragon Ball Z » ou le « V » de
    « Rocky V » distinguent une œuvre. Les apostrophes sont ôtées d'abord : le « s » de
    « Marvel's » n'est pas une lettre seule.
    """
    mots = _id_mots(_ID_APOSTROPHES.sub("", re.sub(r"\(\d{4}\)", " ", titre or "")))
    return [_id_forme(m) for m in mots if len(m) == 1 and not m.isdigit() and m not in _DETROMPEUR_LETTRES_VIDES]


def _lire_titres(titres: Iterable[str], facons: list[tuple[list[str], list[str]]],
                 lettres: bool = False) -> _Lecture | None:
    """
    La plus précise des lectures de ces titres, en écriture latine, dans un nom
    (_facons_nom) : un titre en entier, dans l'ordre (_id_lecture), ou ses mots utiles
    collés (_cle_lue). Les lettres seules du titre (_lettres_titre) comptent si elles sont
    toutes dans la partie titre du nom. Avec `lettres`, un titre ne se lit pas sans elles :
    « Dragon Ball Z » n'est pas dans « Dragon.Ball.S01E05 ». None si aucun n'y est.
    """
    meilleure: _Lecture | None = None
    for titre in titres:
        if not _id_ecriture_latine(titre):
            continue
        cle = _cle_titre(titre)
        seules = _lettres_titre(titre)
        for tete, mots in facons:
            lus = [lu[0] for c in _id_cherches(titre) for lu in [_id_lecture(c, mots)] if lu]
            if cle and (colles := _cle_lue(cle, mots)):
                lus.append(colles)
            for pris in lus:
                fin = next((i for i in range(pris[-1] + 1, len(mots)) if _ID_SUITE.match(mots[i])), len(mots))
                partie = {_id_forme(m) for m in mots[:fin]}
                toutes = all(x in partie for x in seules)
                if lettres and not toutes:
                    continue
                precision = len(pris) + (len(seules) if toutes else 0)
                if meilleure is None or precision > meilleure.precision:
                    annees = [int(m) for m in tete if _ID_ANNEE.fullmatch(m)]
                    annees += [int(m) for i, m in enumerate(mots) if i not in pris and _ID_ANNEE.fullmatch(m)]
                    meilleure = _Lecture(precision, tuple(annees), _titre_allonge(mots, pris),
                                         tuple(int(mots[i]) for i in pris if _ID_ANNEE.fullmatch(mots[i])))
    return meilleure


# Ce qui, après un titre, dit une édition ou une version, pas une autre œuvre : le titre
# allongé s'arrête là (« Blade.Runner.The.Final.Cut »).
_DETROMPEUR_EDITION = frozenset({
    "extended", "uncut", "unrated", "uncensored", "remastered", "remaster", "restored", "directors", "director",
    "cut", "edition", "version", "final", "theatrical", "special", "collectors", "collector", "anniversary",
    "criterion", "redux", "imax", "proper", "repack", "rerip", "internal", "limited", "hybrid", "uhd", "hdr",
    "dv", "4k", "audio", "subbed", "dubbed", "vostfr", "vost", "custom", "fansub", "batch", "bd", "bdremux"})


def _titre_allonge(mots: list[str], pris: list[int]) -> str:
    """
    Le titre lu dans un nom (positions `pris`), avec les mots qui le suivent avant un
    nombre, la suite du nom (_ID_SUITE), un mot de numérotation (_LECTURE_MOTS) ou
    d'édition, s'il y en a d'utiles : « monster the jeffrey dahmer story » dans
    « Monster.The.Jeffrey.Dahmer.Story.S01E01 », où se lit « Monster ». « » sinon.
    """
    if not pris:
        return ""
    fin = pris[-1] + 1
    while (fin < len(mots) and not mots[fin].isdigit() and not _ID_SUITE.match(mots[fin])
           and mots[fin] not in _LECTURE_MOTS and mots[fin] not in _DETROMPEUR_EDITION):
        fin += 1
    if not _id_utiles(mots[pris[-1] + 1:fin]):
        return ""
    return " ".join(mots[pris[0]:fin])


def _numero_apres_titre(nom: str, titres: Iterable[str]) -> int:
    """
    Le nombre de quatre chiffres qui suit, sans marque, un titre du média lu dans le nom
    (_id_lecture) : le numéro absolu d'un long anime (« One Piece - 1155 », « One Piece
    1144 VOSTFR »). Ni une année, ni une résolution sans son « p ». 0 sinon.
    """
    mots = _id_mots(_id_sans_resolution(nom))
    for titre in titres:
        for cherches in _id_cherches(titre):
            lu = _id_lecture(cherches, mots)
            suivant = mots[lu[0][-1] + 1] if lu and lu[0][-1] + 1 < len(mots) else ""
            if (len(suivant) == 4 and suivant.isdigit() and not _ID_ANNEE.fullmatch(suivant)
                    and suivant not in _DETROMPEUR_RESOLUTIONS):
                return int(suivant)
    return 0


def _numerotation(nom: str, titres: list[str], absolus: bool = False) -> tuple[bool, int, int]:
    """
    Ce que dit la numérotation d'un nom : des épisodes (« S01E05 », « 1x05 », « Episode 5 »,
    « E1063 », « OAV 2 », « E01-13 », « 01-13 », « S01 », « Season 1 »), le plus grand numéro d'épisode
    et la plus grande saison qu'il nomme (0 sans). Les titres du média sont ôtés d'abord :
    le « 13 » de « Golgo 13 » n'est pas un numéro. Avec `absolus` (une série), le nombre
    de quatre chiffres qui suit le titre en est un aussi (_numero_apres_titre).
    """
    base, ext = os.path.splitext(nom or "")
    lu_tel_quel = base if ext.lower() in VIDEO_EXTENSIONS else (nom or "")
    texte = _lecture_sans_titre(_id_sans_resolution(lu_tel_quel), titres)
    numerotes = [*_LECTURE_SXE.finditer(texte), *_LECTURE_X.finditer(texte)]
    numeros = [int(m.group(2)) for m in numerotes]
    saisons = [int(m.group(1)) for m in numerotes] + [int(m.group(1)) for m in _PACK_SAISONS.finditer(texte)]
    numeros += [int(m.group(1)) for r in (_LECTURE_MARQUE, _DETROMPEUR_ABSOLU) for m in r.finditer(texte)]
    if absolus:
        numeros += [n for n in [_numero_apres_titre(lu_tel_quel, titres)] if n]
    episodes = bool(numeros)
    for m in _PACK_NUMEROTATION.finditer(texte):
        episodes = True
        if re.match(r"s|season|saison", m.group(), re.IGNORECASE):
            numeros += [int(n) for n in re.findall(r"e(\d{1,3})", m.group(), re.IGNORECASE)]
        else:
            numeros += [int(n) for n in re.findall(r"\d{1,3}", m.group())]
    lu = _lecture_nom(nom, titres)
    if lu and not lu.seul:
        episodes = True
        numeros.append(lu.numero)
        saisons.append(lu.saison or 0)
    return episodes, max(numeros, default=0), max(saisons, default=0)


def _media_periode(arr: str, media: dict[str, Any]) -> tuple[float, int, int]:
    """
    La sortie du média (secondes, 0 si inconnue), et les années où il a paru : celle d'un
    film ; de la première à la dernière diffusion d'une série, l'an prochain si elle continue.
    """
    annee = int(media.get("year") or 0)
    if arr == "radarr":
        dates = [d for d in (_date_epoch(media.get(k)) for k in ("inCinemas", "digitalRelease", "physicalRelease"))
                 if d]
        sortie = min(dates) if dates else (_date_epoch(f"{annee}-01-01") if annee else 0.0)
        return sortie, annee, annee
    sortie = _date_epoch(media.get("firstAired"))
    debut = annee or (int(_jour(sortie)[:4]) if sortie else 0)
    derniere = _date_epoch(media.get("lastAired"))
    fin = int(_jour(derniere)[:4]) if media.get("ended") and derniere else int(time.strftime("%Y")) + 1
    return sortie, debut, max(fin, debut)


def _oeuvre_an(h: _Oeuvre) -> int:
    return int(h.date[:4]) if h.date[:4].isdigit() else 0


def _oeuvre_desc(h: _Oeuvre) -> str:
    return f"{h.nom} ({h.date[:4] or '?'}, {'film' if h.type == 'movie' else 'série'})"


def _oeuvre_fiche(h: _Oeuvre) -> dict[str, Any]:
    """La fiche TMDB d'une série homonyme ; {} si Seerr ne la donne pas : rien n'en est déduit."""
    try:
        return _seerr_garde(f"tv/{h.id}")
    except Exception as e:
        log.warning("  Fiche Seerr de %s illisible (%s)", h.nom, e)
        return {}


def _oeuvre_total(h: _Oeuvre) -> int:
    """Les épisodes d'une série homonyme, une saison de plus si elle est en production ; 0 si on l'ignore."""
    fiche = _oeuvre_fiche(h)
    total = int(fiche.get("numberOfEpisodes") or 0)
    return total + _DETROMPEUR_A_VENIR if total and fiche.get("inProduction") else total


def _oeuvre_saisons(h: _Oeuvre) -> int:
    """
    Les saisons d'une série homonyme (la dernière, hors spéciaux), une de plus si elle est
    en production ; 0 si on l'ignore.
    """
    fiche = _oeuvre_fiche(h)
    saisons = [int(s.get("seasonNumber") or 0) for s in fiche.get("seasons") or []
               if s.get("episodeCount") is None or s.get("episodeCount")]
    derniere = max(saisons, default=0)
    return derniere + 1 if derniere and fiche.get("inProduction") else derniere


def _saison_oeuvre(h: _Oeuvre, saison: int) -> int:
    """Les épisodes d'une saison d'une série homonyme, d'après TMDB ; 0 si on l'ignore."""
    return next((int(s.get("episodeCount") or 0) for s in _oeuvre_fiche(h).get("seasons") or []
                 if s.get("seasonNumber") == saison), 0)


def _saison_media(media: dict[str, Any], saison: int, ctx: dict[str, Any]) -> tuple[int, int]:
    """Les épisodes d'une saison de la série : dans Sonarr, et dans TMDB d'après Seerr ; 0 si on l'ignore."""
    sonarr = tmdb = 0
    if media.get("id"):
        try:
            sonarr = sum(1 for e in _series_episodes(media["id"], ctx) if e.get("seasonNumber") == saison)
        except Exception as e:
            log.warning("  Épisodes Sonarr de %s illisibles (%s)", media.get("title"), e)
    if media.get("tmdbId") and SEERR_URL and SEERR_API_KEY:
        try:
            tmdb = next((int(s.get("episodeCount") or 0) for s in _seerr_garde(f"tv/{media['tmdbId']}").get("seasons")
                         or [] if s.get("seasonNumber") == saison), 0)
        except Exception as e:
            log.warning("  Fiche Seerr de %s illisible (%s)", media.get("title"), e)
    return sonarr, tmdb


# « FiNAL » après le numéro d'un épisode : le dernier de sa saison (« Ranma1.-.2.S01E12.MULTi.FiNAL… »).
_DETROMPEUR_FINAL = re.compile(r"(?<![a-z0-9])final(?![a-z0-9])", re.IGNORECASE)


def _finale(noms: Iterable[str], titres: list[str]) -> tuple[int, int] | None:
    """
    La fin de saison qu'une release marque : (saison, épisode) d'un nom, ou d'une vidéo, qui
    porte un seul « SxxEyy », suivi plus loin de « FiNAL ». None sans marque, ou si deux
    noms en marquent deux différentes. Les titres du média sont ôtés d'abord : « Final
    Space » n'est pas une marque. Un épisode double (« S01E11E12 ») n'en donne pas.
    """
    fins: set[tuple[int, int]] = set()
    for nom in noms:
        base, ext = os.path.splitext(nom or "")
        texte = os.path.basename(base) if ext.lower() in VIDEO_EXTENSIONS else (nom or "")
        texte = _lecture_sans_titre(_id_sans_resolution(texte), titres)
        numeros = list(_LECTURE_SXE.finditer(texte))
        if len(numeros) != 1 or re.match(r"[\s._-]?e\d", texte[numeros[0].end():], re.IGNORECASE):
            continue
        if _DETROMPEUR_FINAL.search(texte, numeros[0].end()):
            fins.add((int(numeros[0].group(1)), int(numeros[0].group(2))))
    return fins.pop() if len(fins) == 1 else None


def _hors_periode(h: _Oeuvre, annees: tuple[int, ...]) -> bool:
    """
    Aucune de ces années n'est celle de l'homonyme, à un an près : l'année de sa sortie, ou
    ses années de diffusion, jusqu'à l'an prochain s'il continue ou si on l'ignore.
    """
    an = _oeuvre_an(h)
    if not (an and annees):
        return False
    fin = an
    if h.type == "tv" and max(annees) > an + 1:
        fiche = _oeuvre_fiche(h)
        derniere = str(fiche.get("lastAirDate") or "")[:4]
        fin = (int(derniere) if fiche.get("status") in ("Ended", "Canceled") and derniere.isdigit()
               else int(time.strftime("%Y")) + 1)
    return not any(an - 1 <= a <= max(fin, an) + 1 for a in annees)


def _homonyme_compte(h: _Oeuvre, votes_media: int | None, reference: float) -> bool:
    """
    À titre égal, cet homonyme fait-il douter ? Oui s'il est récent, ou assez connu
    (_DETROMPEUR_RECENT). Sans date, il n'est pas encore sorti, ou si peu connu que TMDB
    l'ignore : seuls ses votes comptent (« High Noon », sans date ni vote, face au film de 1952).
    """
    sortie = _date_epoch(h.date)
    if votes_media is None or (sortie and reference - sortie < _DETROMPEUR_RECENT):
        return True
    return h.votes >= _DETROMPEUR_PART_VOTES * votes_media


def _cles_titres(titres: Iterable[str | None]) -> set[str]:
    """Des titres d'épisodes comparables (_titre_cle), avec et sans leur article, assez longs pour prouver."""
    return {k for t in titres if t for x in (t, _LECTURE_ARTICLE.sub("", t)) for k in [_titre_cle(x)]
            if len(k) >= _TITRES_LONGUEUR_MIN}


def _suit_un_titre(reste: str, cles: set[str]) -> bool:
    """L'un de ces titres d'épisodes (_cles_titres) ouvre `reste`, comme pour _titre_suit."""
    debut = re.sub(r"^[\s._-]+", "", reste or "")
    lus = {_titre_cle(x) for x in (debut, _LECTURE_ARTICLE.sub("", debut))}
    lus |= {_TITRES_TETE_RE.sub("", x) for x in lus}
    return any(x.startswith(k) for k in cles for x in lus)


def _series_episodes(serie_id: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Les épisodes d'une série de Sonarr, lus une fois par passage."""
    garde = ctx.setdefault("detrompeur_episodes", {})
    if serie_id not in garde:
        url, cle = _arr_conf("sonarr")
        garde[serie_id] = _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []
    return garde[serie_id]


def _oeuvre_titres_episodes(h: _Oeuvre, saisons: set[int], ctx: dict[str, Any]) -> set[str] | None:
    """
    Les titres d'épisodes d'une série homonyme (_cles_titres) : ceux de Sonarr si elle y
    est, sinon ceux de TMDB pour ces saisons. None si on ne peut pas les lire.
    """
    try:
        if "series_par_tmdb" not in ctx:
            url, cle = _arr_conf("sonarr")
            ctx["series_par_tmdb"] = {s["tmdbId"]: s["id"] for s in _arr_request("GET", url, cle, "series") or []
                                      if s.get("tmdbId")}
        serie_id = ctx["series_par_tmdb"].get(h.id)
        if serie_id:
            return _cles_titres(e.get("title") for e in _series_episodes(serie_id, ctx))
    except Exception as e:
        log.warning("  Épisodes Sonarr de %s illisibles (%s)", h.nom, e)
        return None
    titres: list[str | None] = []
    lues = 0
    for s in sorted(saisons):
        try:
            titres += [e.get("name") for e in _seerr_garde(f"tv/{h.id}/season/{s}").get("episodes") or []]
            lues += 1
        except Exception as e:
            log.warning("  Saison %d de %s illisible dans Seerr (%s)", s, h.nom, e)
    return _cles_titres(titres) if lues else None


def _detrompeur(arr: str, media: dict[str, Any], noms: Iterable[str], ctx: dict[str, Any], *,
                videos: Iterable[str] = (), publie: Any = None) -> _Verdict:
    """
    Les noms d'une release (son titre, celui de son torrent) désignent-ils ce média (sa
    fiche dans l'*arr), ou une autre œuvre du même titre ? Voir plus haut. Chaque nom est
    jugé seul ; ses vidéos (`videos`, chemins) et sa date de publication (`publie`) valent
    pour tous. Une autre œuvre nommée l'emporte, puis un nom que Seerr n'a pas pu juger,
    puis ce média, puis le doute.

    Le nom doit lire un titre du média, alias compris, et ne pas être publié plus d'un an
    avant sa sortie. Une année du nom qui n'est pas celle du média, à un an près, est
    celle d'une autre œuvre du même titre ; sinon, elle fait douter. Un homonyme compte
    s'il se lit aussi dans le nom, ses lettres seules comprises (« Dragon Ball Z »), sur au
    moins autant de mots que les titres propres du média (_titres_canoniques, et ceux des
    œuvres que Sonarr range sous la série) : un alias peut être son titre. Ancien, ou sans
    date, et presque inconnu, il ne compte que si le nom porte son année. Le nom d'une
    release de série qui allonge le titre du média (« Monster The Jeffrey Dahmer Story »)
    est aussi cherché tel quel. Un homonyme est écarté s'il est un film et que la release
    a des épisodes ou une saison, s'il est sorti après la publication, si l'année du nom
    est celle du média et pas la sienne (exactement celle du média suffit face à un
    film), ou n'est pas des siennes, si la release va au-delà de son nombre d'épisodes
    (le nombre de quatre chiffres qui suit le titre d'une série en est un : « One Piece -
    1155 ») ou de saisons, ou si les vidéos portent les titres exacts des épisodes du
    média (au moins _TITRES_PART_MIN d'entre elles) et aucun des siens.

    Une série homonyme est nommée aussi quand la release finit une saison (« FiNAL », _finale)
    au nombre d'épisodes de la sienne, et pas à celui de la saison du média, ni dans Sonarr
    ni dans TMDB : le pack « Ranma.1-2.S01…-TFA » finit à l'épisode 12, comme la saison 1
    du remake de 2024 ; celle de la série de 1989 en compte 18.

    Quand aucun nom ni aucune vidéo ne porte de titre du média, un nom désigne encore une
    autre œuvre s'il porte une année hors des siennes, à un an près, ou s'il est publié
    plus d'un an avant sa sortie, et que l'*arr ne le lit pas comme ce média (_lu_par_l_arr) :
    « autre », ou « rien » avec cette raison (`sans_titre`) tant que le contrôle des prises
    simule. Voir plus haut, Ray.2004.
    """
    noms = list(dict.fromkeys(n for n in noms if n))
    homonymes = _homonymes(arr, media, ctx)
    if homonymes is None:
        return _Verdict("inconnu", "Seerr ne répond pas : les autres œuvres du même titre sont inconnues")
    oeuvres, votes, parties = homonymes
    titres = [t for t in dict.fromkeys([*_id_titres(arr, media, ctx), *parties]) if _id_ecriture_latine(t)]
    propres = [t for t in dict.fromkeys([*_titres_canoniques(arr, media, ctx), *parties]) if _id_ecriture_latine(t)]
    nom_media = f"{media.get('title') or '?'} ({media.get('year') or '?'})"
    sortie, debut, fin = _media_periode(arr, media)
    publie_le = _date_epoch(publie)
    if publie_le < _DETROMPEUR_PUBLIE_MIN:
        publie_le = 0.0
    serie = arr == "sonarr"
    videos = list(videos)
    lues = [lu for v in videos if not _DETROMPEUR_PARTIES.search(os.path.basename(v))
            for lu in [_lecture_nom(v, titres)] if lu]
    episodes_videos = serie and len({(lu.saison, lu.numero) for lu in lues}) > 1
    numero_videos = max((lu.numero for lu in lues), default=0)
    saison_videos = max((lu.saison or 0 for lu in lues), default=0)
    textes_videos = [os.path.splitext(os.path.basename(v))[0] for v in videos]
    finale = _finale([*noms, *videos], titres) if serie else None
    saison_media: list[tuple[int, int]] = []  # lue au premier homonyme qui en a besoin

    def fin_de_saison(h: _Oeuvre) -> str:
        """La release finit sa saison comme cet homonyme, pas comme le média : pourquoi, ou « »."""
        if not finale or h.type != "tv":
            return ""
        s, n = finale
        if not saison_media:
            saison_media.append(_saison_media(media, s, ctx))
        dans_sonarr, dans_tmdb = saison_media[0]
        if not dans_sonarr or n in (dans_sonarr, dans_tmdb) or _saison_oeuvre(h, s) != n:
            return ""
        return (f"finit sa saison {s} à l'épisode {n} (« FiNAL »), comme {_oeuvre_desc(h)} ; la saison {s} "
                f"de {nom_media} en compte {dans_sonarr}")

    def titres_episodes(nom: str, h: _Oeuvre) -> bool:
        """Les titres exacts des épisodes du média suivent leur « SxxEyy », aucun de ceux de l'homonyme."""
        numerotes = [(t[m.end():], (int(m.group(1)), int(m.group(2))))
                     for t in (textes_videos or [nom]) for m in [_TITRES_EPISODE_RE.search(t)] if m]
        if not numerotes or not media.get("id"):
            return False
        try:
            par_numero = {(e.get("seasonNumber"), e.get("episodeNumber")): e.get("title")
                          for e in _series_episodes(media["id"], ctx)}
        except Exception as e:
            log.warning("  Épisodes Sonarr de %s illisibles (%s)", media.get("title"), e)
            return False
        suivis = sum(1 for reste, n in numerotes if _titre_suit(reste, par_numero.get(n)))
        if suivis < _TITRES_PART_MIN * len(numerotes):
            return False
        cles_h = _oeuvre_titres_episodes(h, {n[0] for _, n in numerotes}, ctx)
        return cles_h is not None and not any(_suit_un_titre(reste, cles_h) for reste, _ in numerotes)

    def juger(nom: str) -> _Verdict:
        facons = _facons_nom(nom)
        lu = _lire_titres(titres, facons)
        if lu is None:
            return _Verdict("rien", f"aucun titre de {nom_media} dans « {nom} »")
        if publie_le and sortie and publie_le < sortie - _DETROMPEUR_AVANCE_MEDIA:
            return _Verdict("autre", f"« {nom} » est publiée le {_jour(publie_le)}, plus d'un an avant la sortie "
                                     f"de {nom_media} ({_jour(sortie)})")
        # Une année du nom hors de celles du média : celle d'une autre œuvre du même titre (plus
        # bas), ou une erreur du nom (« Interstella 5555 (2001) », l'année de l'album).
        hors = bool(debut and lu.annees) and not any(debut - 1 <= a <= fin + 1 for a in lu.annees)
        episodes_nom, numero_nom, saison_nom = _numerotation(nom, titres, absolus=serie)
        episodique = episodes_nom or episodes_videos
        plus_grand = max(numero_nom, numero_videos)
        derniere_saison = max(saison_nom, saison_videos)
        # L'année d'un titre alternatif lu (« What If 2021 ») est aussi celle du média.
        annees_lues = (*lu.annees, *lu.annees_titre)
        annee_media = bool(debut) and any(abs(a - debut) <= 1 for a in annees_lues)
        annee_exacte = bool(debut) and debut in annees_lues
        # Le titre allongé d'une release de série : une autre série peut le porter.
        candidates, parties_nom = oeuvres, ()
        if serie and lu.allonge and SEERR_URL and SEERR_API_KEY:
            du_nom = _homonymes_du_nom(arr, media, ctx, lu.allonge)
            if du_nom is None:
                return _Verdict("inconnu", f"Seerr ne répond pas : les œuvres nommées « {lu.allonge} » sont inconnues")
            connues = {(h.type, h.id) for h in oeuvres}
            candidates = oeuvres + [h for h in du_nom.oeuvres if (h.type, h.id) not in connues]
            parties_nom = du_nom.parties
        propre = _lire_titres([*propres, *(t for t in parties_nom if _id_ecriture_latine(t))], facons)
        seuil = propre.precision if propre else 0
        autres: list[str] = []
        doutes: list[str] = []
        ecartees: list[str] = []
        for h in candidates:
            lu_h = _lire_titres(h.titres, facons, lettres=True)
            if lu_h is None or lu_h.precision < seuil:
                continue
            plus_precis = lu_h.precision > lu.precision
            desc, an = _oeuvre_desc(h), _oeuvre_an(h)
            annee_h = bool(an) and any(abs(a - an) <= 1 for a in (*lu_h.annees, *lu_h.annees_titre))
            # Un homonyme ancien et presque inconnu ne fait pas douter, sauf si le nom porte son année.
            if (not plus_precis and not (annee_h and not annee_media)
                    and not _homonyme_compte(h, votes, publie_le or time.time())):
                continue
            if h.type == "movie" and (episodique or derniere_saison):
                ecartees.append(f"{desc}, un film : la release a des épisodes ou une saison")
            elif publie_le and h.date and publie_le < _date_epoch(h.date) - _DETROMPEUR_AVANCE:
                ecartees.append(f"{desc}, sorti après la publication de la release")
            elif annee_media and lu_h.annees and an and not annee_h:
                ecartees.append(f"{desc} : l'année de la release est celle de {nom_media}")
            # Un film homonyme : l'année exacte du média l'emporte sur la sienne à un an près. Pas
            # une série : son nom peut porter l'année d'une saison (« Utopia.S02.2014 »).
            elif (h.type == "movie" and annee_exacte and lu_h.annees and an
                  and an not in (*lu_h.annees, *lu_h.annees_titre)):
                ecartees.append(f"{desc} : l'année de la release est exactement celle de {nom_media}, pas la sienne")
            elif _hors_periode(h, lu_h.annees):
                ecartees.append(f"{desc} : l'année de la release n'est pas la sienne")
            elif h.type == "tv" and plus_grand and plus_grand > (total := _oeuvre_total(h)) > 0:
                ecartees.append(f"{desc} : {total} épisodes au plus, la release va jusqu'au {plus_grand}")
            elif h.type == "tv" and derniere_saison and derniere_saison > (saisons := _oeuvre_saisons(h)) > 0:
                ecartees.append(f"{desc} : {saisons} saison(s) au plus, la release nomme la saison {derniere_saison}")
            elif serie and titres_episodes(nom, h):
                ecartees.append(f"{desc} : les vidéos portent les titres des épisodes de {nom_media}")
            elif plus_precis:
                autres.append(f"« {nom} » nomme plus précisément {desc}")
            elif annee_h and not annee_media:
                autres.append(f"l'année de « {nom} » est celle de {desc}, pas celle de {nom_media}")
            elif fin_saison := fin_de_saison(h):
                autres.append(f"« {nom} » {fin_saison}")
            else:
                doutes.append(desc)
        if autres:
            return _Verdict("autre", autres[0])
        if hors:
            return _Verdict("ambigu", f"« {nom} » porte l'année {lu.annees[0]}, qui n'est ni celle de {nom_media}, "
                                      "ni celle d'une autre œuvre connue du même titre")
        if doutes:
            return _Verdict("ambigu", f"« {nom} » peut aussi désigner {', '.join(doutes[:3])} : rien ne les distingue")
        return _Verdict("oeuvre", f"« {nom} » désigne {nom_media}"
                        + (f" ; écarté(s) : {' ; '.join(ecartees[:2])}" if ecartees else ""))

    def sans_titre(nom: str) -> str:
        """Pourquoi ce nom, qui ne porte aucun titre du média, en désigne une autre œuvre ; « » si rien ne le dit."""
        annees = [int(m) for m in _facons_nom(nom)[0][1] if _ID_ANNEE.fullmatch(m)]
        if publie_le and sortie and publie_le < sortie - _DETROMPEUR_AVANCE_MEDIA:
            pourquoi = f", et elle est publiée le {_jour(publie_le)}, plus d'un an avant sa sortie ({_jour(sortie)})"
        elif debut and annees and not any(debut - 1 <= a <= fin + 1 for a in annees):
            pourquoi = f", mais l'année {annees[0]}, qui n'est pas la sienne"
        else:
            return ""
        if _lu_par_l_arr(arr, media, nom, ctx):
            return ""
        return (f"« {nom} » ne porte aucun titre de {nom_media}{pourquoi} : {arr.capitalize()} ne la lit pas "
                f"comme {'ce film' if arr == 'radarr' else 'cette série'}")

    verdicts = [juger(n) for n in noms]
    for sens in ("autre", "inconnu", "oeuvre", "ambigu"):
        trouve = next((v for v in verdicts if v.sens == sens), None)
        if trouve:
            return trouve
    # Aucun nom ne porte de titre du média : l'un d'eux peut encore désigner une autre œuvre,
    # si aucune vidéo n'en porte non plus.
    if not any(_lire_titres(titres, _facons_nom(os.path.basename(v)))
               for v in videos[:_DETROMPEUR_SANS_TITRE_VIDEOS]):
        for nom, verdict in zip(noms, verdicts, strict=True):
            pourquoi = sans_titre(nom)
            if pourquoi and _prises_simulees():
                return verdict._replace(sans_titre=pourquoi)
            if pourquoi:
                return _Verdict("autre", pourquoi, pourquoi)
    return verdicts[0] if verdicts else _Verdict("rien", f"aucun nom à lire pour {nom_media}")


def _lu_par_l_arr(arr: str, media: dict[str, Any], nom: str, ctx: dict[str, Any]) -> bool:
    """
    L'*arr lit-il ce nom comme ce média, par son titre seul (/parse) ? Dans le doute, oui :
    fiche sans identifiant, *arr injoignable. Lu une fois par passage.
    """
    if not media.get("id"):
        return True
    garde = ctx.setdefault("detrompeur_lectures", {})
    if (arr, nom) not in garde:
        url, cle = _arr_conf(arr)
        try:
            p = _arr_request("GET", url, cle, "parse", params={"title": nom}) or {}
        except Exception as e:
            log.warning("  %s ne lit pas « %s » (%s)", arr.capitalize(), nom, e)
            return True
        garde[(arr, nom)] = (p.get("movie" if arr == "radarr" else "series") or {}).get("id")
    return garde[(arr, nom)] == media["id"]


def _detrompe_note(cle: str, arr: str, titre: str, regle: int, details: str, nom: str = "") -> None:
    """
    En simulation, ce que le détrompeur aurait changé : journalisé à part, une fois par
    période. `nom` : celui de la règle dans les logs, s'il n'est pas le sien (_REGLE_PRISES).
    """
    _note_simulee(cle, arr, titre, regle, "detrompe", "détrompeur", details, nom)


def _note_simulee(cle: str, arr: str, titre: str, regle: int, decision: str, sujet: str, details: str,
                  nom: str = "") -> None:
    """
    En simulation, ce qu'un jugement (`sujet`) aurait changé : journalisé à part, sous
    `decision`, une fois par période, sans que la décision du contrôle en dépende.
    """
    if _assist_seen(cle, decision, True):
        return
    _assist_record(cle, arr, titre, decision, details, True, regle)
    _assist_log(nom or regle, "⚠", arr, titre, f"{sujet} : {details}", True)


def _grab_history(url: str, cle: str, dl: str) -> dict[str, Any]:
    """La prise de ce téléchargement dans l'historique de l'*arr, la plus récente ; {} si on ne la trouve pas."""
    try:
        # Seulement les prises (eventType 1) : les imports d'un grand pack rempliraient la page à eux seuls.
        rep = _arr_request("GET", url, cle, "history",
                           params={"downloadId": dl.upper(), "pageSize": 50, "eventType": 1}) or {}
    except Exception as e:
        log.warning("  Prise de %s illisible (%s)", dl, e)
        return {}
    grabs = [g for g in rep.get("records") or [] if g.get("eventType") == "grabbed"]
    return max(grabs, key=lambda g: g.get("date") or "") if grabs else {}


def _grab_publie(url: str, cle: str, dl: str) -> str:
    """La date de publication de la release, notée par l'*arr à sa prise ; « » si on ne la trouve pas."""
    return (_grab_history(url, cle, dl).get("data") or {}).get("publishedDate") or ""


def _grab_source(url: str, cle: str, dl: str) -> str | None:
    """
    D'où vient la prise, d'après l'historique de l'*arr : « Rss », « Search »,
    « UserInvokedSearch », « InteractiveSearch »… Au webhook, l'*arr peut l'envoyer avant
    d'écrire son historique (ses deux gestionnaires de la prise n'ont pas d'ordre) : au plus
    _PRISE_HISTORIQUE_ESSAIS lectures. None si on ne la trouve pas.
    """
    for essai in range(_PRISE_HISTORIQUE_ESSAIS):
        if essai:
            time.sleep(_PRISE_HISTORIQUE_PAUSE)
        prise = _grab_history(url, cle, dl)
        if prise:
            return (prise.get("data") or {}).get("releaseSource")
    return None


# ── Assistant d'import, règle 4 : saisons trouées ───────────────────────────
#
# Sonarr cherche les épisodes d'une série à son ajout, puis n'écoute plus que le
# RSS. Un épisode sans release à l'unité reste donc manquant, même quand un pack
# de la saison existe : Sonarr le refuse, parce que d'autres épisodes ont déjà
# mieux ou sont dans la file. StuGo, demandé le 20 novembre 2026 : 30 épisodes
# sur 40 sans aucune release à l'unité, seul un pack 720p hongrois et anglais.
# Comme après un pack partiel, ce pack comble les seuls trous : ses autres
# fichiers ne sont pas téléchargés. Seules les séries demandées dans Seerr ces
# derniers jours sont regardées : une vieille série incomplète ne se comble pas
# d'elle-même.


def _iso_epoch(texte: str | None) -> float:
    """Date ISO 8601 (UTC) en secondes. 0 si absente ou illisible."""
    try:
        return (datetime.strptime((texte or "")[:19], "%Y-%m-%dT%H:%M:%S") - datetime(1970, 1, 1)).total_seconds()
    except ValueError:
        return 0.0


def _series_client(clients: list[dict[str, Any]], serie: dict[str, Any]) -> str:
    """Le client qBittorrent de Sonarr qui prend cette série : celui de ses étiquettes, sinon un client sans étiquette."""
    actifs = sorted((c for c in clients if c.get("enable") and (c.get("implementation") or "").lower() == "qbittorrent"),
                    key=lambda c: c.get("priority") or 1)
    etiquettes = set(serie.get("tags") or [])
    for c in actifs:
        if etiquettes & set(c.get("tags") or []):
            return c.get("name") or ""
    return next((c.get("name") or "" for c in actifs if not c.get("tags")), "")


def _series_titles(url: str, cle: str, serie: dict[str, Any], saison: int, releases: list[str]) -> set[str]:
    """
    Titres de série qu'un pack de cette saison peut porter : celui de Sonarr, ses
    titres alternatifs valables pour elle, et ceux des releases déjà prises pour elle.
    Un titre alternatif propre à une autre saison de scène n'en est pas : « Pokemon
    Horizons » est la saison 25 de Pokémon, pas sa saison 1. Garde-fou des
    anthologies, comme dans _pack_candidate.
    """
    noms = [serie.get("title") or ""] + [a.get("title") or "" for a in serie.get("alternateTitles") or []
                                         if a.get("seasonNumber") in (None, -1, saison)
                                         and a.get("sceneSeasonNumber") in (None, -1, saison)]
    cles = {_series_title_key(n) for n in noms}
    for titre in list(dict.fromkeys(releases))[:4]:
        info = (_arr_request("GET", url, cle, "parse", params={"title": titre}) or {}).get("parsedEpisodeInfo") or {}
        cles.add(_series_title_key(info.get("seriesTitle") or ""))
    return cles - {""}


def _dead_waiting(dl: str, torrents: dict[str, dict[str, Any]], maintenant: float) -> bool:
    """
    Ce téléchargement est-il mort, sans autre version trouvée par la règle 6 ces derniers jours ?
    Une course rend son verdict au nom de son original, encore en file : il vaut pour chacun de
    ses téléchargements, morts eux aussi. Mushi-Shi S02, jusqu'au 18 décembre 2026 : la version
    prise en plus d'un pack mort, morte à son tour, n'avait jamais de verdict à elle ; elle
    tenait les épisodes 11 à 20, et les saisons trouées ne les examinaient plus.
    """
    t = torrents.get(dl)
    inactif = _dead_since(t, maintenant)
    if inactif is None or inactif < _dead_threshold(t, True):
        return False
    course = {dl}
    for c in _races():
        hashes = set(json.loads(c["hashes"])) | {c["original"]}
        if dl in hashes:
            course |= hashes
    return any(_assist_recent(h, ("dead-wait",), simulation, _TROUS_REPRISE)
               for h in sorted(course) for simulation in (False, True))


def _holes_pending(serie_id: int, saison: int, torrents: dict[str, dict[str, Any]],
                   trous: set[int] | None = None) -> bool:
    """
    Un pack ajouté pour cette saison, ou qui en apporte des trous (pack de plusieurs
    saisons, lecture propre), est-il encore en route dans qBittorrent ?
    """
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute("SELECT new_hash, season, episodes FROM pack_replace WHERE series_id = ? AND at > ?",
                                (serie_id, int(time.time()) - _PACK_ATTEMPTS_WINDOW)).fetchall()
    for r in rows:
        t = torrents.get(r["new_hash"])
        if t is None or (t.get("progress") or 0) >= 1:
            continue
        if r["season"] == saison or (trous and trous & set(json.loads(r["episodes"] or "[]"))):
            return True
    return False


# Verdicts après lesquels une saison n'est réexaminée qu'au bout de _TROUS_REPRISE.
_TROUS_VERDICTS = ("pack-hole-fill", "pack-hole-none", "pack-hole-skip", "pack-hole-disk", "pack-hole-vo")


def _saisons_pleines(serie: dict[str, Any], saisons: Iterable[int]) -> bool:
    """
    D'après les statistiques de Sonarr, chacune de ces saisons a-t-elle un fichier pour
    chaque épisode surveillé déjà diffusé ? Elles n'ont alors aucun trou. Sans statistiques,
    non : la saison est lue.
    """
    stats = {s.get("seasonNumber"): s.get("statistics") or {} for s in serie.get("seasons") or []}
    for saison in saisons:
        st = stats.get(saison) or {}
        if "episodeCount" not in st or "episodeFileCount" not in st or st["episodeFileCount"] < st["episodeCount"]:
            return False
    return True


def run_season_holes(ctx: dict[str, Any], veille: dict[int, float] | None = None,
                     ) -> tuple[list[dict[str, Any]], int]:
    """
    Règle 4, saisons trouées, sur les séries demandées dans Seerr, les demandes récentes
    d'abord. Une série qu'aucune demande des _ACCORD_WINDOW_DAYS derniers jours ne nomme
    suit aussi la simulation de l'élargissement (IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN) ; les
    autres sont examinées comme avant lui. Suit sa propre simulation et celle de la règle 4,
    sauf aperçu (tout simulé). Retourne (verdicts, journalisés maintenant).

    `veille` : l'examen à la fin de la recherche de Sonarr (run_veille), pour ces seules
    séries (TVDB → moment de la demande), sans les deux heures d'attente. Toutes leurs
    saisons surveillées, comme au passage de renfort : la saison demandée dans Seerr
    (TMDB) n'est pas toujours celle de Sonarr (TVDB), que la règle 5 vient d'accorder. Pas
    de VO de dernier recours : elle attend le passage de renfort. Suit aussi la simulation
    de IMPORT_ASSIST_VEILLE_DRY_RUN. Les séries dont une saison attend le passage suivant
    sont ajoutées à ctx["veille_reste"] (TVDB).
    """
    if not (SONARR_URL and SONARR_API_KEY and SEERR_URL and SEERR_API_KEY and PROWLARR_URL and PROWLARR_API_KEY):
        return [], 0
    dry = ctx["apercu"] or IMPORT_ASSIST_PACK_DRY_RUN or IMPORT_ASSIST_TROUS_DRY_RUN
    if veille is not None:
        dry = dry or IMPORT_ASSIST_VEILLE_DRY_RUN
    url, cle = SONARR_URL, SONARR_API_KEY
    maintenant = time.time()
    fenetre = maintenant - _ACCORD_WINDOW_DAYS * 86400
    # Chaque saison compte depuis sa dernière demande ; une saison qu'aucune demande ne
    # nomme, depuis la plus récente de la série (clé None). Pokémon : la saison 1,
    # demandée ce matin, ne retarde pas la saison 4, demandée la veille. Une demande de
    # plus de 30 jours ne compte que pour la série, comme avant l'élargissement : une série
    # demandée de nouveau a toutes ses saisons cherchées de nouveau par Sonarr.
    demandee_le: dict[int, dict[int | None, float]] = {}
    if veille is None:
        try:
            demandes = _seerr_tv_requests(0.0)  # toutes : au-delà de 30 jours, l'élargissement
        except Exception as e:
            log.error("  ⚠ [%s] saisons trouées : Seerr injoignable ou réponse inattendue (%s)", _regle(4), e)
            return [], 0
        for d in demandes:
            quand = _iso_epoch(d.get("createdAt"))
            par_saison = demandee_le.setdefault(d["media"]["tvdbId"], {})
            nommees = [x.get("seasonNumber") for x in d.get("seasons") or []] if quand >= fenetre else []
            for s in nommees + [None]:
                par_saison[s] = max(par_saison.get(s, 0.0), quand)
    else:
        demandee_le = {tvdb: {None: moment} for tvdb, moment in veille.items()}
    diffuse_avant = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(maintenant - _TROUS_ATTENTE_DIFFUSION))
    verdicts: list[dict[str, Any]] = []
    nouveaux = cherchees = attente = 0
    clients: list[dict[str, Any]] | None = None
    for tvdb, depuis in demandee_le.items():
        # Une série qu'aucune demande des 30 derniers jours ne nomme : l'élargissement.
        dry_serie = dry or (veille is None and depuis[None] < fenetre and IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN)
        try:
            serie = next(iter(_arr_request("GET", url, cle, "series", params={"tvdbId": tvdb}) or []), None)
            if not serie or not serie.get("monitored"):
                continue
            if veille is None and maintenant - _iso_epoch(serie.get("added")) < _TROUS_ATTENTE_DEMANDE:
                continue
            serie_id = serie["id"]
            # Les saisons que la règle 5 a écartées ne sont pas celles de la demande.
            ecartees = (ctx.get("ecartees") or {}).get(serie_id) or set()
            saisons = sorted({s["seasonNumber"] for s in serie.get("seasons") or []
                              if s.get("monitored") and (s.get("seasonNumber") or 0) > 0} - ecartees)
            # Avec l'élargissement, presque toutes les séries demandées sont complètes : leurs
            # statistiques le disent, sans lire leurs épisodes ni leur file.
            if not saisons or _saisons_pleines(serie, saisons):
                continue
            episodes = _arr_request("GET", url, cle, "episode", params={"seriesId": serie_id}) or []
            file = _arr_request("GET", url, cle, "queue/details", params={"seriesId": serie_id}) or []
            # Un téléchargement mort pour lequel la règle 6 n'a trouvé aucune autre version
            # ne tient pas ses épisodes : un pack peut partir en parallèle, sans que le mort
            # soit retiré. Le premier fini gagne. Pokémon S04 : un magnet resté sans liste
            # de fichiers.
            en_file = {q.get("episodeId") for q in file
                       if not _dead_waiting((q.get("downloadId") or "").lower(), ctx["torrents"], maintenant)}
            # Les trous de chaque saison d'abord : une vidéo déjà sur le disque, ou un pack de
            # plusieurs saisons, comble aussi ceux des autres (lecture propre).
            trous_par_saison: dict[int, set[int]] = {}
            for saison in saisons:
                if veille is None and maintenant - depuis.get(saison, depuis[None]) < _TROUS_ATTENTE_DEMANDE:
                    continue
                de_la_saison = [e for e in episodes if e.get("seasonNumber") == saison]
                voulus = _episodes_wanted(de_la_saison)
                trous = {e["id"] for e in de_la_saison if e["id"] in voulus
                         and e["id"] not in en_file and (e.get("airDateUtc") or "9999") <= diffuse_avant}
                if trous:
                    trous_par_saison[saison] = trous
            en_route = {s for s, t in trous_par_saison.items() if _holes_pending(serie_id, s, ctx["torrents"], t)}
            pris: set[int] = set()  # trous comblés pendant ce passage, depuis le disque ou par un pack
            for saison, trous in trous_par_saison.items():
                trous = trous - pris
                cle_journal = f"trous-{serie_id}-s{saison}"
                if (not trous or saison in en_route
                        or _assist_recent(cle_journal, _TROUS_VERDICTS, dry_serie, _TROUS_REPRISE)
                        or _assist_seen(cle_journal, "pack-hole-error", dry_serie)):
                    continue
                if cherchees >= _TROUS_MAX_PAR_PASSAGE:
                    attente += 1
                    ctx.setdefault("veille_reste", set()).add(tvdb)
                    continue
                cherchees += 1
                if clients is None:
                    clients = _arr_request("GET", url, cle, "downloadclient") or []
                titre = f"{serie.get('title') or tvdb} S{saison:02d}"
                autres = set().union(*(t for s, t in trous_par_saison.items()
                                       if s != saison and s not in en_route)) - pris
                try:
                    verdict = _fill_season_holes(url, cle, serie, saison, episodes, trous, file, clients, dry_serie,
                                                 ctx, autres, dernier_recours=veille is None)
                    pris |= set(verdict.get("episodes") or [])
                    verdicts.append(verdict)
                except Exception as e:
                    log.error("  ⚠ [%s] [sonarr] %s : saison trouée en erreur (%s)", _regle(4), titre, e)
                    _assist_record(cle_journal, "sonarr", titre, "pack-hole-error", str(e), dry_serie, 4)
                    verdicts.append({"arr": "sonarr", "download_id": cle_journal, "title": titre,
                                     "decision": "pack-hole-error", "reason": str(e)})
                nouveaux += 1
        except Exception as e:
            log.error("  ⚠ [%s] [sonarr] série TVDB %s : saisons trouées en erreur (%s)", _regle(4), tvdb, e)
    if attente:
        log.info("  [%s] %d autre(s) saison(s) trouée(s) attendront le passage suivant", _regle(4), attente)
    return verdicts, nouveaux


def _sonarr_cherche(serie_id: int, commandes: list[dict[str, Any]], maintenant: float,
                    episodes: Callable[[], set[int]]) -> str:
    """
    La commande de Sonarr qui cherche pour cette série, en attente, en cours ou finie depuis
    moins de _VEILLE_MARGE : son nom, ou « ». Une recherche de tous les manquants (sans
    série) compte pour toutes. `episodes` : les épisodes de la série, lus seulement pour une
    recherche d'épisodes.
    """
    for c in commandes:
        nom = c.get("name") or ""
        if nom not in _VEILLE_COMMANDES:
            continue
        if (c.get("status") not in ("queued", "started")
                and maintenant - _iso_epoch(c.get("ended")) >= _VEILLE_MARGE):
            continue
        corps = c.get("body") or {}
        ids = set(corps.get("seriesIds") or []) | ({corps["seriesId"]} if corps.get("seriesId") else set())
        if serie_id in ids:
            return nom
        if nom in ("MissingEpisodeSearch", "CutoffUnmetEpisodeSearch") and not ids:
            return nom
        if nom == "EpisodeSearch" and set(corps.get("episodeIds") or []) & episodes():
            return nom
    return ""


def run_veille() -> list[dict[str, Any]] | None:
    """
    Saisons trouées, examen à la fin de la recherche de Sonarr. Une série demandée dans
    Seerr (demande créée, approuvée ou modifiée depuis moins de _VEILLE_FENETRE) est
    examinée dès que Sonarr a fini de chercher pour elle : aucune de ses recherches en
    attente ou en cours, ni finie depuis moins de _VEILLE_MARGE, le temps que ses prises
    entrent dans la file. Sans les deux heures d'attente du passage de renfort, qui reste
    le filet, et qui seul prend la VO de dernier recours. Une demande n'est examinée qu'une
    fois par changement (marque « veille » dans le journal). Suit la simulation des saisons
    trouées et la sienne (IMPORT_ASSIST_VEILLE_DRY_RUN). Rend les verdicts, ou None si
    rien n'était prêt, ou si un autre passage tournait.
    """
    if not (SONARR_URL and SONARR_API_KEY and SEERR_URL and SEERR_API_KEY and PROWLARR_URL and PROWLARR_API_KEY):
        return None
    dry = IMPORT_ASSIST_PACK_DRY_RUN or IMPORT_ASSIST_TROUS_DRY_RUN or IMPORT_ASSIST_VEILLE_DRY_RUN
    url, cle = SONARR_URL, SONARR_API_KEY
    maintenant = time.time()
    try:
        demandes = _seerr_tv_modifiees(maintenant - _VEILLE_FENETRE)
    except Exception as e:
        log.error("  ⚠ [%s] examen à la fin de la recherche de Sonarr : Seerr injoignable ou réponse inattendue (%s)",
                  _regle(4), e)
        return None
    # Par série : le dernier changement de ses demandes.
    a_voir: dict[int, dict[str, Any]] = {}
    for d in demandes:
        moment = max(_iso_epoch(d.get("createdAt")), _iso_epoch(d.get("updatedAt")))
        if maintenant - moment < _VEILLE_MARGE or (_assist_last(f"veille-{d.get('id')}", "veille", dry) or 0) >= moment:
            continue
        x = a_voir.setdefault(d["media"]["tvdbId"], {"moment": 0.0, "demandes": []})
        x["moment"] = max(x["moment"], moment)
        x["demandes"].append(d)
    if not a_voir:
        return None
    try:
        commandes = _arr_request("GET", url, cle, "command") or []
    except Exception as e:
        log.error("  ⚠ [%s] examen à la fin de la recherche de Sonarr : Sonarr injoignable (%s)", _regle(4), e)
        return None
    pretes: dict[int, dict[str, Any]] = {}
    for tvdb, x in a_voir.items():
        try:
            serie = next(iter(_arr_request("GET", url, cle, "series", params={"tvdbId": tvdb}) or []), None)
            if serie is None:
                continue  # pas encore dans Sonarr : au regard suivant
            lus: list[set[int]] = []

            def episodes(serie_id: int = serie["id"], lus: list[set[int]] = lus) -> set[int]:
                if not lus:
                    lus.append({e["id"] for e in _arr_request("GET", url, cle, "episode",
                                                              params={"seriesId": serie_id}) or []})
                return lus[0]

            if _sonarr_cherche(serie["id"], commandes, maintenant, episodes):
                continue  # Sonarr cherche encore : au regard suivant
            x["titre"] = serie.get("title") or str(tvdb)
            pretes[tvdb] = x
        except Exception as e:
            log.error("  ⚠ [%s] [sonarr] série TVDB %s : examen à la fin de la recherche en erreur (%s)",
                      _regle(4), tvdb, e)
    if not pretes:
        return None
    with _assist_exclusive(_ASSIST_LOCK_WAIT) as libre:
        if not libre:
            return None  # un passage tourne : au regard suivant
        # Comme le passage de renfort : la règle 5 d'abord, dont les saisons écartées ne sont pas celles de la demande.
        # En simulation, elle est simulée ici aussi : elle n'agit pas plus tôt qu'au passage de renfort, et ses
        # saisons écartées sont les mêmes.
        _, ecartees = run_accord(dry)
        try:
            with qbit_session() as s:
                torrents = {t["hash"].lower(): t for t in qbit_get_torrents(s)}
                r = s.get(f"{QBIT_URL}/api/v2/torrents/categories", timeout=10)
                r.raise_for_status()
                categories = {nom: (info.get("savePath") or "").rstrip("/") for nom, info in r.json().items()}
        except Exception as e:
            log.error("  ⚠ [%s] examen à la fin de la recherche de Sonarr : qBittorrent injoignable (%s)", _regle(4), e)
            return None
        ctx: dict[str, Any] = {"torrents": torrents, "categories": categories, "dry_run": IMPORT_ASSIST_DRY_RUN,
                               "apercu": False, "ecartees": ecartees}
        verdicts, _ = run_season_holes(ctx, veille={tvdb: x["moment"] for tvdb, x in pretes.items()})
        for tvdb, x in pretes.items():
            if tvdb in ctx.get("veille_reste", set()):
                continue  # une saison attend le regard suivant : la demande n'est pas encore examinée
            for d in x["demandes"]:
                _assist_record(f"veille-{d.get('id')}", "sonarr", x["titre"], "veille",
                               f"demande Seerr {d.get('id')} examinée à la fin de la recherche de Sonarr", dry, 4)
        log.info("  [%s] examen à la fin de la recherche de Sonarr : %d série(s), %d verdict(s)%s", _regle(4),
                 len(pretes), len(verdicts), " (simulation)" if dry else "")
    return verdicts


def _fill_season_holes(url: str, cle: str, serie: dict[str, Any], saison: int, episodes: list[dict[str, Any]],
                       trous: set[int], file: list[dict[str, Any]], clients: list[dict[str, Any]],
                       dry: bool, ctx: dict[str, Any] | None = None, autres: set[int] | None = None,
                       dernier_recours: bool = True) -> dict[str, Any]:
    """
    Comble les trous d'une saison par un pack trouvé dans Prowlarr : seuls les
    fichiers des trous sont téléchargés, dans la catégorie du client de la série.
    Le pack est noté comme un comblement en VO de la règle 4, qui le suit jusqu'à
    l'import puis cherche ces épisodes en français. `episodes` : toute la série.

    Lecture propre (IMPORT_ASSIST_LECTURE_DRY_RUN) : le disque d'abord
    (_holes_on_disk), puis une recherche qui admet un pack que Sonarr ne sait pas
    lire, ou de plusieurs saisons ; il comble alors aussi `autres`, les trous des
    autres saisons. En simulation, la recherche habituelle décide seule, et ce que la
    lecture propre aurait fait de plus est journalisé à part, en simulation, comme ce
    qu'aurait trouvé la requête sans tiret (IMPORT_ASSIST_SANS_TIRET_DRY_RUN). Le
    verdict rend les épisodes comblés (`episodes`).

    VO de dernier recours, quand le minimum du profil exige du français : un pack sous ce
    minimum ne comble que les trous diffusés depuis _TROUS_ATTENTE_VO, et seulement avec
    `dernier_recours` (le passage de renfort, deux heures au moins après la demande).
    Faute de pack, ces trous sont pris à l'unité, comme Sonarr les classe
    (_holes_vo_episodes). Les deux suivent la simulation de IMPORT_ASSIST_VO_DRY_RUN : le
    verdict reste alors « aucun pack », et ce qu'elle aurait pris est journalisé à part.
    Sans `dernier_recours` (examen à la fin de la recherche de Sonarr), une saison où rien
    n'est trouvé reste au passage de renfort (« pack-hole-wait »).
    """
    ctx = {} if ctx is None else ctx
    autres = set(autres or ())
    lecture = not IMPORT_ASSIST_LECTURE_DRY_RUN
    serie_id = serie["id"]
    cle_journal = f"trous-{serie_id}-s{saison}"
    titre = f"{serie.get('title')} S{saison:02d}"
    verdict: dict[str, Any] = {"arr": "sonarr", "download_id": cle_journal, "title": titre, "stage": "trous",
                               "episodes": []}

    def fin(decision: str, details: str, signe: str = "⏭", simulation: bool | None = None) -> dict[str, Any]:
        simulation = dry if simulation is None else simulation
        verdict.update(decision=decision, reason=details)
        _assist_record(cle_journal, "sonarr", titre, decision, details, simulation, 4)
        _assist_log(4, signe, "sonarr", titre, details, simulation)
        return verdict

    resume = (f"{len(trous)} épisode(s) diffusé(s) depuis plus de {_TROUS_ATTENTE_DIFFUSION // 3600} h, "
              "sans fichier ni téléchargement")
    de_la_saison = [e for e in episodes if e.get("seasonNumber") == saison]

    # Le disque d'abord : un épisode déjà là n'a pas à être téléchargé.
    try:
        disque = _holes_on_disk(url, cle, serie, saison, episodes, trous | autres, file, ctx)
    except Exception as e:
        disque = []
        log.error("  ⚠ [%s] [sonarr] %s : lecture du disque impossible (%s)", _regle(4), titre, e)
    if disque:
        sur_disque = set().union(*(set(x["entree"]["episodeIds"]) for x in disque))
        sources = sorted({x["torrent"] for x in disque})
        details = (f"{resume} → {len(sur_disque & trous)} comblé(s) depuis le disque, sans téléchargement"
                   + (f", et {len(sur_disque - trous)} d'autres saisons" if sur_disque - trous else "")
                   + f" : {len(disque)} vidéo(s) de « {sources[0]} »"
                   + (f" et de {len(sources) - 1} autre(s) torrent(s)" if len(sources) > 1 else "")
                   + ", importée(s) en lien dur")
        simulation = dry or not lecture
        if not simulation:
            # « copy » : lien dur, le torrent continue de seeder. Sans downloadId : aucun suivi de téléchargement.
            _arr_request("POST", url, cle, "command", json={"name": "ManualImport", "importMode": "copy",
                                                             "files": [x["entree"] for x in disque]})
        fin("pack-hole-disk", details, "✓", simulation)
        if lecture:
            verdict["episodes"] = sorted(sur_disque)
            trous, autres = trous - sur_disque, autres - sur_disque
            if not trous:
                return verdict
            resume = f"{resume}, dont {len(trous)} encore sans fichier après le disque"

    if _pack_attempts(serie_id, saison) >= _PACK_MAX_ATTEMPTS:
        return fin("pack-hole-skip", f"{resume}, limite de remplacements atteinte pour cette saison : à voir à la main", "⚠")
    client = _series_client(clients, serie)
    categorie = _client_field(clients, client, ("tvCategory",)) if client else ""
    if not categorie:
        return fin("pack-hole-skip", f"{resume}, aucun client qBittorrent de Sonarr ne prend cette série", "⚠")
    ids_saison = {e["id"] for e in de_la_saison}
    releases = [q.get("title") or "" for q in file if q.get("episodeId") in ids_saison]
    releases += [f.get("sceneName") or "" for f in _arr_request("GET", url, cle, "episodefile",
                                                                  params={"seriesId": serie_id}) or []
                 if f.get("seasonNumber") == saison]
    # Ni score ni qualité de référence : un pack que Sonarr accepterait vaut mieux que rien. Au seuil du
    # français du profil, il est pris pour la saison ; en dessous, il ne fait que combler, en VO.
    profil = _quality_profile(url, cle, serie.get("qualityProfileId"))
    ref = {"series_title": "", "series_titles": _series_titles(url, cle, serie, saison, [r for r in releases if r]),
           "season": saison, "season_pack": True, "score": profil["seuil_fr"], "rang": -1}
    recherches: dict[str, list[dict[str, Any]]] = {}  # une requête n'est faite qu'une fois
    with _pack_slots:
        cand, ecartes = _pack_candidate(url, cle, serie, saison, episodes if lecture else de_la_saison, trous, ref,
                                        profil, set(), propre=lecture, toutes=lecture, ctx=ctx, recherches=recherches)
    # VO de dernier recours : le minimum du profil exige du français. Elle ne comble que les
    # trous diffusés depuis _TROUS_ATTENTE_VO, et attend le passage de renfort.
    recours = profil["score_min"] > _VO_PLANCHER
    diffuse_avant = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - _TROUS_ATTENTE_VO))
    murs = {e["id"] for e in episodes if (e.get("airDateUtc") or "9999") <= diffuse_avant}
    eligibles = trous & murs
    cibles = trous | autres  # les trous que le pack pris comble
    if cand is None and recours and dernier_recours and eligibles:
        with _pack_slots:
            cand, ecartes_vo = _pack_candidate(url, cle, serie, saison, episodes if lecture else de_la_saison,
                                               eligibles, ref, profil, set(), propre=lecture, toutes=lecture, ctx=ctx,
                                               recherches=recherches, dernier_recours=True)
        ecartes += [m for m in ecartes_vo if m not in ecartes]
        if cand is not None:
            cibles = eligibles | (autres & murs)
    simulees = ([] if lecture else ["lecture propre"]) + (
        ["requête sans tiret"] if IMPORT_ASSIST_SANS_TIRET_DRY_RUN
        and _pack_queries(serie, saison, sans_tiret=True) != _pack_queries(serie, saison) else [])
    if cand is None and simulees:
        # Lecture propre ou requête sans tiret en simulation : ce qu'elles auraient pris, journalisé à part.
        try:
            with _pack_slots:
                ombre, _ = _pack_candidate(url, cle, serie, saison, episodes, trous, ref, profil, set(),
                                           propre=True, toutes=True, ctx=ctx, recherches=recherches, sans_tiret=True)
        except Exception as e:
            ombre = None
            log.error("  ⚠ [%s] [sonarr] %s : %s en erreur (%s)", _regle(4), titre, " et ".join(simulees), e)
        if ombre is not None:
            couverts = set().union(*ombre["par_fichier"].values()) & (trous | autres)
            details = f"{' et '.join(simulees)} : " + _holes_fill_details(
                resume, ombre, trous, couverts, _pack_files_for(ombre, trous | autres), categorie)
            _assist_record(cle_journal, "sonarr", titre, "pack-hole-fill", details, True, 4)
            _assist_log(4, "✓", "sonarr", titre, details, True)
    if cand is None:
        aucun = f"{resume}, aucun pack de la saison ne les apporte{_ecarts(ecartes)}"
        if not (recours and dernier_recours and eligibles):
            if recours and not dernier_recours:
                # Rien en français : le passage de renfort cherchera aussi la VO de dernier recours.
                return fin("pack-hole-wait", f"{aucun} ; la VO de dernier recours attend le passage de renfort")
            if recours and trous - eligibles:
                aucun += (f" ; en VO de dernier recours, seulement après {_TROUS_ATTENTE_VO // 86400} jours "
                          "de diffusion")
            return fin("pack-hole-none", aucun)
        return _holes_vo_fin(url, cle, serie, eligibles, trous, profil, ctx, dry, aucun, verdict, fin)
    couverts = set().union(*cand["par_fichier"].values()) & cibles
    seulement = _pack_files_for(cand, cibles)
    details = _holes_fill_details(resume, cand, trous, couverts, seulement, categorie)
    if cand.get("recours") and trous - cibles:
        details += (f" ; {len(trous - cibles)} autre(s), diffusé(s) depuis moins de {_TROUS_ATTENTE_VO // 86400} jours, "
                    "attendent leur version française")
    if cand.get("recours") and IMPORT_ASSIST_VO_DRY_RUN and not dry:
        # VO de dernier recours en simulation : le verdict reste « aucun pack », et ce qu'elle
        # aurait pris est journalisé à part, en simulation.
        _assist_record(cle_journal, "sonarr", titre, "pack-hole-fill", details, True, 4)
        _assist_log(4, "✓", "sonarr", titre, details, True)
        return fin("pack-hole-none", f"{resume}, aucun pack de la saison ne les apporte{_ecarts(ecartes)}")
    verdict["vo"] = cand["title"]
    verdict["episodes"] = sorted(set(verdict["episodes"]) | couverts)
    if not dry:
        _qbit_add(cand, categorie, {"auto_tmm": True}, seulement=seulement)
        _pack_register(serie_id, saison, cle_journal, cand, "vo", couverts)
    return fin("pack-hole-fill", details, "✓")


def _holes_vo_fin(url: str, cle: str, serie: dict[str, Any], eligibles: set[int], trous: set[int],
                  profil: dict[str, Any], ctx: dict[str, Any], dry: bool, aucun: str, verdict: dict[str, Any],
                  fin: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """
    Saisons trouées, sans aucun pack : les trous diffusés depuis _TROUS_ATTENTE_VO sont pris
    à l'unité, en VO de dernier recours (_holes_vo_episodes). Sa propre simulation : quand
    la saison agit mais pas elle, le verdict reste « aucun pack », et ce qu'elle aurait pris
    est journalisé à part, en simulation.
    """
    dry_vo = dry or IMPORT_ASSIST_VO_DRY_RUN
    prises, ecarts = _holes_vo_episodes(url, cle, serie, eligibles, profil, ctx, dry_vo)
    attente = (f" ; {len(trous - eligibles)} autre(s), diffusé(s) depuis moins de {_TROUS_ATTENTE_VO // 86400} jours, "
               "attendent leur version française" if trous - eligibles else "")
    if not prises:
        return fin("pack-hole-none", f"{aucun} ; en dernier recours, aucune release à l'unité que Sonarr prendrait"
                                     f"{_ecarts(ecarts)}{attente}")
    pris = set().union(*(eps for _, eps in prises))
    details = (f"{aucun} → en dernier recours, {len(pris)} épisode(s) pris à l'unité, en tête du classement de "
               "Sonarr, son refus « score sous le minimum » levé : "
               + " ; ".join(f"{r.get('title')} ({r.get('indexer')}, {r.get('seeders')} source(s), score "
                            f"{r.get('customFormatScore')})" for r, _ in prises[:3])
               + (f" et {len(prises) - 3} autre(s)" if len(prises) > 3 else "")
               + (f" ; {len(eligibles - pris)} trou(s) sans release" if eligibles - pris else "")
               + attente + _ecarts(ecarts))
    if dry_vo and not dry:
        titre = verdict["title"]
        _assist_record(verdict["download_id"], "sonarr", titre, "pack-hole-vo", details, True, 4)
        _assist_log(4, "✓", "sonarr", titre, details, True)
        return fin("pack-hole-none", f"{aucun}{attente}")
    verdict["episodes"] = sorted(set(verdict["episodes"]) | pris)
    return fin("pack-hole-vo", details, "✓")


def _holes_vo_episodes(url: str, cle: str, serie: dict[str, Any], eligibles: set[int], profil: dict[str, Any],
                       ctx: dict[str, Any], dry: bool) -> tuple[list[tuple[dict[str, Any], set[int]]], list[str]]:
    """
    VO de dernier recours, faute de pack : chaque trou est cherché à l'unité par la recherche
    interactive de Sonarr (_TROUS_VO_MAX au plus), et la release qu'il classe en tête est
    prise, comme « télécharger quand même » dans Sonarr. Seul son refus « score sous le
    minimum du profil » est levé, au plancher de _VO_PLANCHER : ni BR-DISK, ni Extras. Elle
    n'apporte que des trous, et le détrompeur la veut de cette série, comme pour la règle 6.
    Rend les releases prises (en simulation : qui l'auraient été) avec leurs épisodes, et
    les motifs d'écart.
    """
    plancher = min(profil["score_min"], _VO_PLANCHER)
    detrompeur = not IMPORT_ASSIST_DETROMPEUR_DRY_RUN
    deja = set(ctx.get("torrents") or {})
    prises: list[tuple[dict[str, Any], set[int]]] = []
    ecarts: list[str] = []
    pris: set[int] = set()
    cherches = 0
    for episode in sorted(eligibles):
        if episode in pris:
            continue  # apporté par la release d'un trou précédent (épisode double)
        if cherches >= _TROUS_VO_MAX:
            break
        cherches += 1
        try:
            resultats = _arr_request("GET", url, cle, "release", params={"episodeId": episode}, timeout=300) or []
        except Exception as e:
            # Les indexeurs ne répondent pas : les trous suivants attendront l'examen suivant.
            ecarts.append(f"recherche de Sonarr en erreur ({e})")
            break
        for r in resultats:
            eps = {e.get("id") for e in r.get("mappedEpisodeInfo") or []}
            if (not eps or not eps <= eligibles - pris or r.get("protocol") != "torrent"
                    or (r.get("infoHash") or "").lower() in deja
                    or not all(_REFUS_MINIMUM in m.lower() for m in r.get("rejections") or [])
                    or (r.get("customFormatScore") or 0) < plancher):
                continue
            titre = r.get("title") or ""
            v = _detrompeur("sonarr", serie, [titre], ctx, publie=r.get("publishDate"))
            if v.sens != "oeuvre":
                if detrompeur:
                    ecarts.append(f"{titre} : {v.raison}")
                    if v.sens == "inconnu":
                        break
                    continue
                if v.sens != "inconnu":
                    _detrompe_note(f"detrompeur:{(r.get('infoHash') or titre).lower()[:120]}", "sonarr", titre, 4,
                                   f"{v.raison} → release écartée des trous de {serie.get('title')}")
            if not dry:
                try:
                    # Un seul appel : qBittorrent refuserait de nouveau un torrent qu'il a déjà.
                    _arr_request("POST", url, cle, "release", json={"guid": r["guid"], "indexerId": r["indexerId"]},
                                 timeout=120, retries=0)
                except Exception as e:
                    ecarts.append(f"{titre} refusée par Sonarr ({e})")
                    break
            pris |= eps
            prises.append((r, eps))
            break
    return prises, ecarts


def _holes_fill_details(resume: str, cand: dict[str, Any], trous: set[int], couverts: set[int],
                        seulement: list[str], categorie: str) -> str:
    """Le compte rendu d'un pack pris pour des trous."""
    details = (f"{resume} → pris {'en dernier recours, ' if cand.get('recours') else ''}{'en VO ' if cand['vo'] else ''}"
               f"dans {cand['title']} ({cand['indexer']}, {cand['seeders']} sources, score {cand['score']}) : "
               f"{len(seulement)} fichier(s) téléchargé(s) sur {len(cand['par_fichier'])}, dans {categorie}")
    if couverts - trous:
        details += f", avec {len(couverts - trous)} trou(s) d'autres saisons"
    if cand.get("inconnue"):
        details += ", qualité inconnue de Sonarr"
    if cand.get("nom"):
        details += f" ; Sonarr ne lit pas la release : le torrent prend le nom « {cand['nom']} »"
    return details


def _holes_on_disk(url: str, cle: str, serie: dict[str, Any], saison: int, episodes: list[dict[str, Any]],
                   trous: set[int], file: list[dict[str, Any]], ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Saisons trouées, lecture propre : les trous que des vidéos déjà sur le disque
    comblent. Blood Reign, le 3 décembre 2026 : les deux épisodes de l'OAV, demandé en
    série et en film, étaient dans le torrent du film, et la série restait vide.

    Un torrent hors corbeille et hors de la file de Sonarr, dont le nom porte un titre
    connu de la série (_pack_identite) ; ses vidéos entières (cochées, téléchargées,
    présentes), lues ensemble comme celles d'un pack (_pack_file_episodes, lecture propre,
    toutes saisons). Une vidéo n'est prise que si tous ses épisodes sont des trous, et pas
    si elle a déjà un lien sous une série de Sonarr (_deja_rangees) : sous une autre, elle
    est à elle ; sous celle-ci, elle y est déjà. Un torrent dont toutes les vidéos sont
    ainsi rangées n'est pas lu. Pour un même épisode, la plus grande. Les lectures de
    Sonarr servent d'une saison et d'une série à l'autre pendant le passage. Rend, par
    vidéo, son entrée d'import manuel et le nom de son torrent.

    Un torrent que Sonarr suit encore, pour cette série ou une autre, lui reste : une
    autre série du même nom ne l'a pas encore rangé, et _deja_rangees ne le verrait
    pas. Celui d'un film, même dans la file de Radarr, peut servir : un OAV demandé en
    film et en série est gardé deux fois (Blood Reign).
    """
    suivis = {(q.get("downloadId") or "").lower() for q in file}
    restants = [t for h, t in (ctx.get("torrents") or {}).items()
                if h not in suivis and t.get("category") != TARGET_CAT and (t.get("progress") or 0) > 0]
    if not restants:
        return []
    titres = _id_titres("sonarr", serie, ctx)
    annee = serie.get("year") or None
    torrents = [t for t in restants if _pack_identite(t.get("name") or "", titres, annee)]
    if not torrents:
        return []
    if "file_sonarr" not in ctx:
        ctx["file_sonarr"] = {(q.get("downloadId") or "").lower() for q in _queue_pages(url, cle) if q.get("downloadId")}
    torrents = [t for t in torrents if (t.get("hash") or "").lower() not in ctx["file_sonarr"]]
    if not torrents:
        return []
    lectures = ctx.setdefault("lectures_disque", {})
    videos: list[tuple[int, str, set[int], dict[str, Any]]] = []
    with qbit_session() as s:
        for t in torrents:
            r = s.get(f"{QBIT_URL}/api/v2/torrents/files", params={"hash": t["hash"]}, timeout=30)
            r.raise_for_status()
            racine = (t.get("save_path") or "").rstrip("/")
            entiers = {f.get("name") or "": f.get("size") or 0 for f in r.json() or []
                       if (f.get("priority") or 0) > 0 and (f.get("progress") or 0) >= 1}
            chemins = {n: os.path.join(racine, n) for n in _video_names(list(entiers.items()))
                       if os.path.isfile(os.path.join(racine, n))}
            if not chemins or len(chemins) > _PACK_MAX_FILES:
                continue
            ranges = _deja_rangees(url, cle, list(chemins.values()), ctx)
            if len(ranges) == len(chemins):
                continue
            # Détrompeur : le torrent doit être de cette série, pas d'une autre œuvre du même titre.
            v = _detrompeur("sonarr", serie, [t.get("name") or ""], ctx, videos=list(chemins),
                            publie=_torrent_cree(s, t["hash"]))
            if v.sens != "oeuvre":
                if not IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
                    continue
                if v.sens != "inconnu":
                    _detrompe_note(f"detrompeur:{t['hash']}", "sonarr", t.get("name") or "", 4,
                                   f"{v.raison} → ses vidéos ne comblent pas {serie.get('title')} S{saison:02d}")
            # Toutes ses vidéos sont lues ensemble, même rangées : la lecture d'un numéro tient au lot entier.
            par_fichier = _pack_file_episodes(url, cle, serie["id"], saison, episodes, list(chemins), propre=True,
                                              toutes=True, cache=lectures, tailles=entiers, titres=titres)
            videos += [(entiers.get(nom, 0), chemins[nom], eps, t) for nom, eps in par_fichier.items()
                       if eps and eps <= trous and chemins[nom] not in ranges]
    pris: set[int] = set()
    sortie: list[dict[str, Any]] = []
    for _, chemin, eps, t in sorted(videos, key=lambda v: (-v[0], v[1])):
        if eps & pris:
            continue
        pris |= eps
        sortie.append({"torrent": t.get("name") or t["hash"],
                       "entree": _disk_entry(url, cle, serie, chemin, eps, episodes, lectures, t)})
    return sortie


def _torrent_cree(s: requests.Session, h: str) -> float:
    """La date de création du .torrent, sa date de publication à peu près ; 0 si qBittorrent ne la donne pas."""
    try:
        r = s.get(f"{QBIT_URL}/api/v2/torrents/properties", params={"hash": h}, timeout=30)
        r.raise_for_status()
        return float((r.json() or {}).get("creation_date") or 0)
    except Exception as e:
        log.warning("  Date du torrent %s illisible (%s)", h, e)
        return 0.0


def _deja_rangees(url: str, cle: str, chemins: list[str], ctx: dict[str, Any]) -> set[str]:
    """
    Les vidéos qui ont déjà un lien dans le dossier d'une série de Sonarr, celle-ci
    comprise, d'après l'index des liens ; par prudence, aussi celles qu'on ne peut pas
    lire. Les dossiers des séries sont lus une fois par passage.
    """
    inodes: dict[str, int] = {}
    illisibles: set[str] = set()
    for chemin in chemins:
        try:
            inodes[chemin] = os.stat(chemin).st_ino
        except OSError:
            illisibles.add(chemin)
    if not inodes:
        return illisibles
    if "dossiers_series" not in ctx:
        ctx["dossiers_series"] = tuple((x.get("path") or "").rstrip("/") + "/"
                                       for x in _arr_request("GET", url, cle, "series") or [] if x.get("path"))
    uniques = sorted(set(inodes.values()))
    with _db_lock:
        with get_db() as conn:
            lignes = conn.execute(f"SELECT inode, path FROM files WHERE stale = 0 AND inode IN "
                                  f"({', '.join('?' * len(uniques))})", uniques).fetchall()
    ranges = {inode for inode, chemin in lignes if chemin.startswith(ctx["dossiers_series"])}
    return illisibles | {c for c, inode in inodes.items() if inode in ranges}


def _disk_entry(url: str, cle: str, serie: dict[str, Any], chemin: str, eps: set[int],
                episodes: list[dict[str, Any]], lectures: dict[Any, Any], t: dict[str, Any]) -> dict[str, Any]:
    """
    L'entrée d'import manuel d'une vidéo du disque : qualité, langues et groupe que
    Sonarr lit dans son nom ; à défaut de qualité, dans le nom de son torrent, placé
    après le titre de la série et le numéro de l'épisode. Inconnue sinon.
    """
    p = lectures.get(os.path.basename(chemin)) or {}
    info = p.get("parsedEpisodeInfo") or {}
    if not ((info.get("quality") or {}).get("quality") or {}).get("id"):
        e = min((x for x in episodes if x["id"] in eps), key=lambda x: (x["seasonNumber"], x["episodeNumber"]))
        titre = re.sub(r"[:/\\]", " ", serie.get("title") or "")
        nom = f"{titre} S{e['seasonNumber']:02d}E{e['episodeNumber']:02d} {t.get('name') or ''}"
        p = _arr_request("GET", url, cle, "parse", params={"title": nom}) or {}
        info = p.get("parsedEpisodeInfo") or {}
    qualite = info.get("quality") or {"quality": {"id": 0, "name": "Unknown"},
                                      "revision": {"version": 1, "real": 0, "isRepack": False}}
    return {"path": chemin, "seriesId": serie["id"], "episodeIds": sorted(eps), "quality": qualite,
            "languages": p.get("languages") or info.get("languages") or [],
            "releaseGroup": info.get("releaseGroup") or "", "indexerFlags": 0,
            "releaseType": "multiEpisode" if len(eps) > 1 else "singleEpisode"}


# ── Assistant d'import, règle 5 : accorder la demande Seerr et la saison Sonarr ─
#
# Seerr demande des saisons numérotées comme TMDB, Sonarr les range comme TVDB,
# et les deux ne s'accordent pas toujours. « Monster: The Lizzie Borden Story »
# est une mini-série d'une saison pour TMDB, mais la saison 4 de « Monster »
# pour TVDB : Seerr a demandé la saison 1, celle de Dahmer, et Sonarr y a rangé
# les 8 épisodes de Lizzie Borden. C'est la demande qui tranche. La saison TVDB
# qui lui correspond se reconnaît à ses épisodes : mêmes dates de diffusion,
# mêmes titres. La règle surveille alors la bonne saison, cesse de surveiller
# l'autre, et réaffecte les fichiers déjà rangés au mauvais endroit — sur place,
# puis par un renommage : rien n'est supprimé, le torrent reste lié.

# Demandes examinées : celles des derniers jours.
_ACCORD_WINDOW_DAYS = 30
_ACCORD_PAGE = 50
# Une saison correspond si toutes ses dates coïncident, ou au moins cette part de
# ses titres : les épisodes à venir n'ont pas encore de date.
_ACCORD_TITLES_MIN = 0.8
# Attente maximale de l'import manuel qui réaffecte les fichiers, avant le renommage.
_ACCORD_COMMAND_WAIT = 120


def _seerr_get(route: str, **params: Any) -> Any:
    r = requests.get(f"{SEERR_URL}/api/v1/{route}", params=params or None,
                     headers={"X-Api-Key": SEERR_API_KEY}, timeout=60)
    r.raise_for_status()
    return r.json()


def _seerr_tv_requests(depuis: float) -> list[dict[str, Any]]:
    """Demandes de séries approuvées ou terminées depuis cette date, les plus récentes d'abord."""
    demandes: list[dict[str, Any]] = []
    skip = 0
    while True:
        page = _seerr_get("request", take=_ACCORD_PAGE, skip=skip, filter="all", sort="added") or {}
        lot = page.get("results") or []
        for d in lot:
            cree = datetime.strptime((d.get("createdAt") or "1970-01-01")[:19], "%Y-%m-%dT%H:%M:%S")
            if (cree - datetime(1970, 1, 1)).total_seconds() < depuis:
                return demandes
            media = d.get("media") or {}
            if d.get("type") == "tv" and d.get("status") in (2, 5) and media.get("tmdbId") and media.get("tvdbId"):
                demandes.append(d)
        skip += len(lot)
        if not lot or skip >= ((page.get("pageInfo") or {}).get("results") or 0):
            return demandes


def _seerr_tv_modifiees(depuis: float) -> list[dict[str, Any]]:
    """
    Demandes de séries approuvées ou terminées, changées depuis cette date : créées,
    approuvées ou modifiées. Les plus récemment changées d'abord.
    """
    demandes: list[dict[str, Any]] = []
    skip = 0
    while True:
        page = _seerr_get("request", take=_ACCORD_PAGE, skip=skip, filter="all", sort="modified") or {}
        lot = page.get("results") or []
        for d in lot:
            if max(_iso_epoch(d.get("createdAt")), _iso_epoch(d.get("updatedAt"))) < depuis:
                return demandes
            if d.get("type") == "tv" and d.get("status") in (2, 5) and (d.get("media") or {}).get("tvdbId"):
                demandes.append(d)
        skip += len(lot)
        if not lot or skip >= ((page.get("pageInfo") or {}).get("results") or 0):
            return demandes


def _episode_title_key(titre: str) -> str:
    t = unicodedata.normalize("NFKD", titre or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", t)


def _season_scores(tmdb_eps: list[dict[str, Any]], tvdb_eps: list[dict[str, Any]]) -> tuple[int, int] | None:
    """(dates identiques, titres identiques), épisode par épisode dans l'ordre. None si les nombres diffèrent."""
    if not tmdb_eps or len(tmdb_eps) != len(tvdb_eps):
        return None
    dates = titres = 0
    for a, b in zip(tmdb_eps, tvdb_eps):
        dates += bool(a.get("airDate")) and a.get("airDate") == b.get("airDate")
        cle = _episode_title_key(a.get("name") or "")
        titres += bool(cle) and cle == _episode_title_key(b.get("title") or "")
    return dates, titres


def _season_for_request(tmdb_eps: list[dict[str, Any]], par_saison: dict[int, list[dict[str, Any]]],
                        demandee: int) -> tuple[int | None, str]:
    """
    Saison TVDB qui correspond à la saison TMDB demandée : la sienne si elle colle,
    sinon la seule autre qui colle. None si aucune ne colle, ou plusieurs.
    """
    n = len(tmdb_eps)

    def colle(saison: int) -> tuple[int, int] | None:
        scores = _season_scores(tmdb_eps, par_saison.get(saison) or [])
        if scores and (scores[0] == n or scores[1] >= max(1, round(n * _ACCORD_TITLES_MIN))):
            return scores
        return None

    if not tmdb_eps:
        return None, "saison sans épisode connu de TMDB"
    if colle(demandee):
        return demandee, ""
    autres = [(s, sc) for s in sorted(par_saison) if s != demandee for sc in [colle(s)] if sc]
    if len(autres) == 1:
        s, (dates, titres) = autres[0]
        return s, f"{dates}/{n} dates et {titres}/{n} titres identiques"
    if autres:
        return None, "plusieurs saisons TVDB correspondent : " + ", ".join(f"S{s:02d}" for s, _ in autres)
    return None, f"aucune saison TVDB de {n} épisode{'s' if n > 1 else ''} ne correspond"


def run_accord(apercu: bool) -> tuple[list[dict[str, Any]], dict[int, set[int]]]:
    """
    Règle 5, sur les demandes Seerr récentes. Elle suit sa propre simulation, sauf
    aperçu (`apercu`), qui simule tout. Retourne (verdicts, saisons écartées
    par série Sonarr) : la règle 1 ne compte plus les épisodes de ces saisons parmi
    les manquants, même en simulation.
    """
    if not (SEERR_URL and SEERR_API_KEY and SONARR_URL and SONARR_API_KEY):
        return [], {}
    dry = apercu or IMPORT_ASSIST_ACCORD_DRY_RUN
    url, cle = SONARR_URL, SONARR_API_KEY
    try:
        demandes = _seerr_tv_requests(time.time() - _ACCORD_WINDOW_DAYS * 86400)
    except Exception as e:
        log.error("  ⚠ [%s] Seerr injoignable ou réponse inattendue (%s)", _regle(5), e)
        return [], {}
    # Plusieurs fiches Seerr peuvent viser la même série TVDB : Monster et Lizzie Borden.
    par_tvdb: dict[int, list[dict[str, Any]]] = {}
    for d in demandes:
        par_tvdb.setdefault(d["media"]["tvdbId"], []).append(d)

    verdicts: list[dict[str, Any]] = []
    ecartees: dict[int, set[int]] = {}
    for tvdb, liste in par_tvdb.items():
        try:
            verdicts += _accord_series(url, cle, tvdb, liste, dry, ecartees)
        except Exception as e:
            log.error("  ⚠ [%s] [sonarr] série TVDB %s en erreur (%s)", _regle(5), tvdb, e)
            verdicts.append({"arr": "sonarr", "download_id": f"tvdb-{tvdb}", "title": f"série TVDB {tvdb}",
                             "decision": "error", "reason": str(e)})
    return verdicts, ecartees


def _accord_series(url: str, cle: str, tvdb: int, demandes: list[dict[str, Any]], dry: bool,
                   ecartees: dict[int, set[int]]) -> list[dict[str, Any]]:
    """Accorde les demandes d'une même série TVDB. Les saisons écartées s'ajoutent à `ecartees`."""
    series = _arr_request("GET", url, cle, "series", params={"tvdbId": tvdb}) or []
    if not series:
        return []
    serie = series[0]
    episodes = [e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": serie["id"]}) or []
                if (e.get("seasonNumber") or 0) > 0]
    par_saison: dict[int, list[dict[str, Any]]] = {}
    for e in sorted(episodes, key=lambda e: (e["seasonNumber"], e["episodeNumber"])):
        par_saison.setdefault(e["seasonNumber"], []).append(e)

    # Toutes les correspondances d'abord : une saison qu'une autre demande vise
    # pour de bon reste surveillée.
    plan: list[tuple[dict[str, Any], int, int | None, str, str]] = []
    for d in demandes:
        tmdb = d["media"]["tmdbId"]
        titre_tmdb = (_seerr_get(f"tv/{tmdb}", language="en") or {}).get("name") or ""
        for s in d.get("seasons") or []:
            demandee = s.get("seasonNumber") or 0
            if demandee <= 0:
                continue
            tmdb_eps = (_seerr_get(f"tv/{tmdb}/season/{demandee}", language="en") or {}).get("episodes") or []
            cible, detail = _season_for_request(tmdb_eps, par_saison, demandee)
            plan.append((d, demandee, cible, detail, titre_tmdb))
    voulues = {cible for _, demandee, cible, _, _ in plan if cible == demandee}

    verdicts: list[dict[str, Any]] = []
    for d, demandee, cible, detail, titre_tmdb in plan:
        if cible == demandee:
            continue
        cle_journal = f"seerr-{d['id']}-s{demandee}"
        titre = f"{serie['title']} S{demandee:02d} (demande Seerr {d['id']}, {(d.get('requestedBy') or {}).get('displayName') or '?'})"
        verdict: dict[str, Any] = {"arr": "sonarr", "download_id": cle_journal, "title": titre}
        if cible is None:
            verdict.update(decision="accord-unknown", reason=detail)
            if not _assist_seen(cle_journal, "accord-unknown", dry):
                _assist_record(cle_journal, "sonarr", titre, "accord-unknown", detail, dry, 5)
                _assist_log(5, "⏭", "sonarr", titre, detail, dry)
            verdicts.append(verdict)
            continue
        resume, ecartee = _accord_apply(url, cle, serie, par_saison, demandee, cible, demandee not in voulues,
                                        titre_tmdb, dry, cle_journal)
        if ecartee:
            ecartees.setdefault(serie["id"], set()).add(demandee)
        if resume is None:
            continue  # déjà accordée
        verdict.update(decision="accord-fix", reason=f"saison {demandee} demandée = S{cible:02d} TVDB ({detail}) → {resume}",
                       season=cible)
        verdicts.append(verdict)
        if not _assist_seen(cle_journal, "accord-fix", dry):
            _assist_record(cle_journal, "sonarr", titre, "accord-fix", verdict["reason"], dry, 5)
            _assist_log(5, "✓", "sonarr", titre, verdict["reason"], dry)
    return verdicts


def _accord_apply(url: str, cle: str, serie: dict[str, Any], par_saison: dict[int, list[dict[str, Any]]],
                  demandee: int, cible: int, libre: bool, titre_tmdb: str, dry: bool,
                  cle_journal: str) -> tuple[str | None, bool]:
    """
    Surveille la saison TVDB qui correspond à la demande, y reprend les fichiers de
    la demande rangés dans la saison demandée, et cesse de surveiller celle-ci —
    seulement si aucune autre demande ne la vise (`libre`) et qu'elle n'a pas
    d'autres fichiers. Retourne (résumé, ou None s'il n'y a plus rien à faire ;
    saison demandée écartée).
    """
    saisons = {s["seasonNumber"]: s for s in serie.get("seasons") or []}
    surveiller = not (saisons.get(cible) or {}).get("monitored")

    # Fichiers de la demande rangés dans la saison demandée : leur release porte le
    # titre de la fiche demandée (« Monster The Lizzie Borden Story »), pas celui
    # d'une autre histoire de la même série.
    cible_par_numero = {e["episodeNumber"]: e for e in par_saison.get(cible) or []}
    fichiers = {f["id"]: f for f in _arr_request("GET", url, cle, "episodefile", params={"seriesId": serie["id"]}) or []}
    titre_cle = _series_title_key(titre_tmdb)
    a_reprendre: list[tuple[dict[str, Any], dict[str, Any]]] = []
    autres = 0
    bloque = ""
    for e in par_saison.get(demandee) or []:
        f = fichiers.get(e.get("episodeFileId"))
        if not f:
            continue
        nom = f.get("sceneName") or os.path.basename(f.get("relativePath") or "")
        info = (_arr_request("GET", url, cle, "parse", params={"title": nom}) or {}).get("parsedEpisodeInfo") or {}
        if not titre_cle or _series_title_key(info.get("seriesTitle") or "") != titre_cle:
            autres += 1
            continue
        dest = cible_par_numero.get(e["episodeNumber"])
        if dest is None or dest.get("episodeFileId"):
            bloque = f"S{cible:02d}E{e['episodeNumber']:02d} absent ou déjà pourvu"
        else:
            a_reprendre.append((f, dest))
    if bloque:
        a_reprendre = []  # tout ou rien : pas de saison à moitié réaffectée
    # Une saison qui garde des fichiers d'une autre release (une autre histoire,
    # demandée plus tôt) reste surveillée.
    ecartee = libre and not autres and not bloque
    ne_plus = ecartee and bool((saisons.get(demandee) or {}).get("monitored"))

    if not (surveiller or ne_plus or a_reprendre or bloque):
        return None, ecartee
    morceaux = []
    if surveiller:
        morceaux.append(f"S{cible:02d} surveillée")
    if ne_plus:
        morceaux.append(f"S{demandee:02d} plus surveillée")
    if a_reprendre:
        morceaux.append(f"{len(a_reprendre)} fichier(s) réaffecté(s) de S{demandee:02d} à S{cible:02d}")
    elif bloque:
        morceaux.append(f"fichiers laissés en S{demandee:02d} ({bloque})")
    resume = ", ".join(morceaux)
    if dry or _assist_seen(cle_journal, "accord-fix", False):
        return resume, ecartee

    if surveiller or ne_plus:
        a_jour = _arr_request("GET", url, cle, f"series/{serie['id']}") or {}
        for s in a_jour.get("seasons") or []:
            if s["seasonNumber"] == cible:
                s["monitored"] = True
            elif s["seasonNumber"] == demandee and ne_plus:
                s["monitored"] = False
        # Sonarr aligne la surveillance des épisodes sur celle de leur saison.
        _arr_request("PUT", url, cle, f"series/{serie['id']}", json=a_jour)
    if a_reprendre:
        # Sans downloadId, un fichier déjà dans le dossier de la série est réaffecté
        # sur place (ImportApprovedEpisodes, newDownload=false) : ni copie ni suppression.
        entrees = [{
            "path": f["path"], "seriesId": serie["id"], "episodeIds": [dest["id"]], "quality": f.get("quality"),
            "languages": f.get("languages") or [], "releaseGroup": f.get("releaseGroup") or "",
            "indexerFlags": f.get("indexerFlags") or 0, "releaseType": "singleEpisode",
        } for f, dest in a_reprendre]
        commande = _arr_request("POST", url, cle, "command", json={"name": "ManualImport", "importMode": "auto", "files": entrees})
        if not _arr_wait_command(url, cle, commande):
            return resume + " (import manuel non terminé : renommage à lancer depuis Sonarr)", ecartee
        # Le renommage range ensuite les fichiers dans le dossier de leur nouvelle saison.
        nouveaux = {e.get("episodeFileId") for e in _arr_request("GET", url, cle, "episode", params={"seriesId": serie["id"]}) or []
                    if e.get("seasonNumber") == cible and e.get("episodeFileId")}
        a_renommer = [r["episodeFileId"] for r in _arr_request("GET", url, cle, "rename", params={"seriesId": serie["id"]}) or []
                      if r.get("episodeFileId") in nouveaux]
        if a_renommer:
            _arr_request("POST", url, cle, "command", json={"name": "RenameFiles", "seriesId": serie["id"], "files": a_renommer})
    return resume, ecartee


def _arr_wait_command(url: str, cle: str, commande: dict[str, Any] | None) -> bool:
    """Attend la fin d'une commande *arr. True si elle s'est terminée sans erreur."""
    if not commande or not commande.get("id"):
        return False
    fin = time.time() + _ACCORD_COMMAND_WAIT
    while time.time() < fin:
        etat = (_arr_request("GET", url, cle, f"command/{commande['id']}") or {}).get("status")
        if etat in ("completed", "failed", "aborted", "cancelled", "orphaned"):
            return etat == "completed"
        time.sleep(2)
    return False


# ── Assistant d'import, règle 6 : téléchargements morts ─────────────────────
#
# Un torrent sans source reste dans la file de Sonarr ou de Radarr indéfiniment.
# Aucun des deux ne le remplace : il refuse même toute autre version tant que
# celle-ci occupe la file. La demande attend, des mois parfois. Passé
# IMPORT_ASSIST_MORT_JOURS sans rien recevoir, l'assistant lance une course :
# la meilleure autre version, choisie par l'*arr lui-même, est prise en plus,
# sans rien retirer — un seeder peut revenir, même après des mois. Le premier
# téléchargement fini et importé gagne, original compris ; les autres sortent
# de la file sans blacklist et partent en corbeille. Si l'alternative meurt à
# son tour, la suivante est prise. Rien n'est supprimé. Une prise refusée par
# l'*arr compte comme un essai : la suivante attend la période suivante.

# Files *arr d'un téléchargement en cours.
_MORT_ETATS_FILE = {"downloading"}
# États qBittorrent où le torrent attend son tour, se vérifie ou a perdu ses
# fichiers : pas un téléchargement mort, ou un autre problème.
_MORT_ETATS_ATTENTE = {"queuedDL", "checkingDL", "checkingResumeData", "moving", "allocating", "missingFiles", "error"}
# Au plus tant de recherches par passage, les téléchargements les plus anciens
# d'abord : une recherche interroge tous les indexeurs.
_MORT_MAX_PAR_PASSAGE = 5
# Refus de l'*arr qui ne disqualifient pas une autre version : la place est prise
# dans la file — justement par le téléchargement mort — ou il lui manque des
# sources, qui peuvent revenir comme pour l'original.
_MORT_REFUS_ADMIS = ("in queue", "seeder")
# États de file où une version de la course peut encore se trouver.
_MORT_ETATS_COURSE = {"downloading", "importBlocked", "importPending", "importing", "failedPending"}


def _dead_since(t: dict[str, Any] | None, maintenant: float) -> float | None:
    """
    Depuis combien de secondes ce torrent n'a rien reçu, sans source connectée.
    None s'il est fini, actif, en attente, ou s'il ne peut pas être jugé (pas de
    date d'ajout).
    """
    if not t or (t.get("progress") or 0) >= 1 or not t.get("added_on"):
        return None
    if t.get("state") in _MORT_ETATS_ATTENTE or t.get("num_seeds") or t.get("dlspeed"):
        return None
    return maintenant - max(t.get("last_activity") or 0, t["added_on"])


def _never_started(t: dict[str, Any] | None) -> bool:
    """Rien reçu depuis son ajout, et aucune copie complète jamais vue : un torrent mort-né."""
    return bool(t) and not (t.get("downloaded") or 0) and not (t.get("completed") or 0) \
        and (t.get("seen_complete") or 0) <= 0


def _dead_threshold(t: dict[str, Any] | None, court: bool) -> float:
    """Inactivité au-delà de laquelle ce torrent est mort : IMPORT_ASSIST_MORT_JAMAIS_HEURES pour un mort-né si `court`."""
    jours = IMPORT_ASSIST_MORT_JOURS * 86400
    return min(jours, IMPORT_ASSIST_MORT_JAMAIS_HEURES * 3600) if court and _never_started(t) else jours


def _dead_desc(t: dict[str, Any] | None, inactif: float) -> str:
    if not _never_started(t):
        return f"plus rien reçu depuis {inactif / 86400:.0f} j"
    duree = f"{inactif / 3600:.0f} h" if inactif < 2 * 86400 else f"{inactif / 86400:.0f} j"
    return f"rien reçu depuis son ajout il y a {duree}, aucune copie complète jamais vue"


def _must_seed(t: dict[str, Any]) -> bool:
    """Un torrent fini, ou un privé entamé (hit-and-run), continue de seeder dans la corbeille."""
    progres = t.get("progress") or 0
    return progres >= 1 or (bool(t.get("private")) and progres > 0)


def _arr_conf(arr: str) -> tuple[str, str]:
    return (SONARR_URL, SONARR_API_KEY) if arr == "sonarr" else (RADARR_URL, RADARR_API_KEY)


def _races() -> list[sqlite3.Row]:
    with _db_lock:
        with get_db() as conn:
            return conn.execute("SELECT * FROM dead_race WHERE done = 0 ORDER BY id").fetchall()


def _race_update(race_id: int, **champs: Any) -> None:
    with _db_lock:
        with get_db() as conn:
            conn.execute(f"UPDATE dead_race SET {', '.join(f'{k} = ?' for k in champs)} WHERE id = ?",
                         (*champs.values(), race_id))


def run_dead_downloads(
    en_cours: list[tuple[str, str, str, dict[str, list[dict[str, Any]]]]], ctx: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    """Règle 6, sur les téléchargements en cours des files. Retourne (verdicts, journalisés maintenant)."""
    dry = ctx["apercu"] or IMPORT_ASSIST_MORT_DRY_RUN
    maintenant = time.time()
    seuil = IMPORT_ASSIST_MORT_JOURS * 86400
    verdicts: list[dict[str, Any]] = []
    nouveaux = 0

    def noter(verdict: dict[str, Any] | None, nouveau: bool) -> None:
        nonlocal nouveaux
        if verdict is not None:
            verdicts.append(verdict)
            nouveaux += nouveau

    # 1. Les courses déjà lancées : le premier fini gagne. Aucune n'existe en simulation.
    #    Une course close à l'instant vient de retirer ses perdants de la file, qui
    #    a été lue avant : l'étape 2 ne doit pas les reprendre pour des morts.
    sortis: set[str] = set()
    if not dry:
        for course in _races():
            try:
                noter(*_race_resolve(course, ctx, sortis))
            except Exception as e:
                log.error("  ⚠ [%s] [%s] course %s en erreur (%s)", _regle(6), course["arr"], course["original"], e)

    # 2. Les téléchargements morts : une course commence, ou repart avec la version
    #    suivante quand tous ses téléchargements sont morts depuis une période. Un
    #    mort-né est jugé après IMPORT_ASSIST_MORT_JAMAIS_HEURES, sous sa propre
    #    simulation tant qu'il n'a pas atteint IMPORT_ASSIST_MORT_JOURS.
    court_actif = not IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN
    courses = _races()
    files = {arr: par_dl for arr, _, _, par_dl in en_cours}
    morts = []
    for arr, url, cle, par_dl in en_cours:
        for dl, records in par_dl.items():
            t = ctx["torrents"].get(dl)
            inactif = _dead_since(t, maintenant)
            if inactif is not None and inactif >= _dead_threshold(t, True) and dl not in sortis:
                morts.append((inactif, arr, url, cle, dl, records))
    morts.sort(key=lambda m: -m[0])
    vues: set[int] = set()
    lancees = attente = 0
    for inactif, arr, url, cle, dl, records in morts:
        course = next((c for c in courses if c["arr"] == arr and dl in json.loads(c["hashes"])), None)
        if course is not None:
            if course["id"] in vues:
                continue
            vues.add(course["id"])
            presents = [ctx["torrents"][h] for h in json.loads(course["hashes"]) if h in ctx["torrents"]]
            inactifs = [_dead_since(x, maintenant) for x in presents]
            seuil_course = max(_dead_threshold(x, court_actif) for x in presents)
            if any(d is None or d < _dead_threshold(x, court_actif) for x, d in zip(presents, inactifs, strict=True)) \
                    or maintenant - (course["last_try"] or 0) < seuil_course:
                continue
            inactif = min(inactifs)
            if course["original"] in files[arr]:
                # La course se poursuit au nom de l'original, dont le titre est alors exclu.
                dl, records = course["original"], files[arr][course["original"]]
        # Un mort-né pas encore mort depuis IMPORT_ASSIST_MORT_JOURS : délai court, simulation propre.
        court = inactif < seuil
        seuil_dl = _dead_threshold(ctx["torrents"].get(dl), True) if court else seuil
        dry_dl = dry or (court and IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN)
        if _assist_recent(dl, ("dead-race", "dead-wait"), dry_dl, seuil_dl) or _assist_seen(dl, "dead-error", dry_dl):
            continue  # déjà cherché il y a moins d'une période, ou en erreur il y a moins de 24 h
        # Une course qui a épuisé ses essais ne cherche plus : elle ne prend pas de place.
        cherche = course is None or len(json.loads(course["tried"])) < IMPORT_ASSIST_MORT_ESSAIS
        if cherche and lancees >= _MORT_MAX_PAR_PASSAGE:
            attente += 1
            continue
        lancees += cherche
        try:
            # En simulation du délai court, rien de ce qui en découle n'agit, règle 7 comprise.
            ctx_dl = dict(ctx, apercu=True) if court and IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN else ctx
            noter(*_race_try(arr, url, cle, dl, records, course, inactif, dry_dl, ctx_dl))
        except Exception as e:
            # Journalisé : sans ça, chaque passage relancerait une recherche sur tous les indexeurs.
            titre = records[0].get("title") or dl
            log.error("  ⚠ [%s] [%s] %s en erreur (%s)", _regle(6), arr, titre, e)
            _assist_record(dl, arr, titre, "dead-error", str(e), dry_dl, 6)
            noter({"arr": arr, "download_id": dl, "title": titre, "decision": "dead-error", "reason": str(e)}, True)
    if attente:
        log.info("  [%s] %d autre(s) téléchargement(s) mort(s) attendront le passage suivant", _regle(6), attente)
    return verdicts, nouveaux


def _race_grabs(url: str, cle: str, hashes: set[str]) -> tuple[set[str], set[tuple[str, str]]]:
    """
    Ce que l'*arr a noté à la prise de ces téléchargements : le guid de chaque
    release chez son indexeur, et les couples (indexeur, titre). Son historique ne
    répond qu'au downloadId écrit comme il le note, en majuscules.
    """
    guids: set[str] = set()
    prises: set[tuple[str, str]] = set()
    for h in hashes:
        rep = _arr_request("GET", url, cle, "history", params={"downloadId": h.upper(), "pageSize": 200}) or {}
        for g in rep.get("records") or []:
            if g.get("eventType") == "grabbed":
                data = g.get("data") or {}
                if data.get("guid"):
                    guids.add(data["guid"])
                prises.add(((data.get("indexer") or "").lower(), (g.get("sourceTitle") or "").lower()))
    return guids, prises


def _race_floor(arr: str, url: str, cle: str, media: int | None, record: dict[str, Any]) -> int | None:
    """
    VO de dernier recours : une release morte prise sous le score minimum de son profil (la
    règle 4 en prend ainsi, quand ce minimum exige du français) n'a d'autres versions qu'en
    dessous de lui. La course lève alors aussi ce refus, au plancher de _VO_PLANCHER :
    rend ce plancher. None si l'original atteignait le minimum, ou si son score est inconnu.
    Seulement quand la VO de dernier recours agit (IMPORT_ASSIST_VO_DRY_RUN, vu par
    _race_try).
    """
    score = record.get("customFormatScore")
    if score is None or media is None:
        return None
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media}") or {}
    profil_id = fiche.get("qualityProfileId")
    minimum = ((_arr_request("GET", url, cle, f"qualityprofile/{profil_id}") or {}) if profil_id else {}).get(
        "minFormatScore") or 0
    return min(minimum, _VO_PLANCHER) if score < minimum else None


def _alternatives(arr: str, url: str, cle: str, film: int | None, episodes: set[int], guids: set[str],
                  prises: set[tuple[str, str]], essayees: list[str], hashes: set[str],
                  plancher: int | None = None) -> list[dict[str, Any]]:
    """
    Les autres versions du même film ou des mêmes épisodes, d'après la recherche
    interactive de l'*arr, dans son ordre de préférence. Seuls les refus « la place
    est prise dans la file » et « pas assez de sources » sont passés outre : une
    version sans source peut revenir, comme l'original. Avec `plancher` (_race_floor),
    l'original était une VO de dernier recours : le refus « score sous le minimum du
    profil » l'est aussi, pour une version notée au moins `plancher`.

    La release déjà prise se reconnaît à son guid, ou à son titre sur le même
    indexeur. Le nom du torrent ne dit rien (`Parking.mkv`), et le titre noté à la
    prise peut différer de celui de la recherche (accents abîmés). La même release
    sur un autre tracker reste une vraie alternative : c'est un autre torrent, avec
    d'autres sources. Un torrent que qBittorrent a déjà, `hashes`, est écarté quand
    l'indexeur donne son hash ; sinon, il refusera la prise, comptée comme un essai.
    """
    if arr == "radarr":
        resultats = _arr_request("GET", url, cle, "release", params={"movieId": film}, timeout=300) or []
        memes = [r for r in resultats if r.get("mappedMovieId") == film]
    else:
        if not episodes:
            return []
        resultats = _arr_request("GET", url, cle, "release", params={"episodeId": min(episodes)}, timeout=300) or []
        memes = [r for r in resultats if episodes <= {e.get("id") for e in r.get("mappedEpisodeInfo") or []}]
    deja = {t.lower() for t in essayees}
    admis = _MORT_REFUS_ADMIS + ((_REFUS_MINIMUM,) if plancher is not None else ())
    return [
        r for r in memes
        if r.get("protocol") == "torrent" and r.get("guid") not in guids
        and ((r.get("indexer") or "").lower(), (r.get("title") or "").lower()) not in prises
        and (r.get("title") or "").lower() not in deja
        and (r.get("infoHash") or "").lower() not in hashes
        and all(any(a in m.lower() for a in admis) for m in r.get("rejections") or [])
        and (plancher is None or (r.get("customFormatScore") or 0) >= plancher)
    ]


def _race_choice(arr: str, url: str, cle: str, media: int, cands: list[dict[str, Any]], ctx: dict[str, Any],
                 dl: str, titre: str) -> tuple[dict[str, Any] | None, str]:
    """
    La version à prendre pour la course : la première, dans l'ordre de l'*arr, que le
    détrompeur reconnaît comme ce média, d'après son titre et sa date de publication.
    L'*arr rattache aussi par le titre seul, ou par l'identifiant de l'indexeur :
    « Ray.2004 » passait pour Ray Gunn. Rend aussi pourquoi la première ne l'a pas été.
    Si Seerr ne répond pas, aucune ce coup-ci. En simulation du détrompeur, la première
    reste prise, et ce qu'il aurait changé est journalisé à part.
    """
    if not cands:
        return None, ""
    fiche = _arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media}") or {}
    retenue: dict[str, Any] | None = None
    verdicts: list[_Verdict] = []
    for c in cands:
        v = _detrompeur(arr, fiche, [c.get("title") or ""], ctx, publie=c.get("publishDate"))
        if v.sens == "oeuvre":
            retenue = c
            break
        verdicts.append(v)
        if v.sens == "inconnu":
            break
    if not IMPORT_ASSIST_DETROMPEUR_DRY_RUN:
        return retenue, verdicts[0].raison if verdicts else ""
    if retenue is not cands[0] and verdicts[0].sens != "inconnu":
        suite = f"la course aurait pris {retenue.get('title')}" if retenue else "la course aurait attendu"
        _detrompe_note(dl, arr, titre, 6, f"{cands[0].get('title')} refusée, {verdicts[0].raison} → {suite}")
    return cands[0], ""


def _race_pointless(arr: str, url: str, cle: str, media: int, episodes: set[int]) -> str:
    """
    Pourquoi une course n'aurait pas d'objet. Elle sert une demande qui attend :
    un film, ou au moins un épisode, surveillé et sans fichier. Un épisode non
    surveillé n'attend rien, comme ceux d'une saison où un alias a rangé des
    releases d'une autre série (Pokémon Horizons en saison 20). Un fichier déjà en
    place non plus : la release morte n'était qu'un upgrade. "" si la course a un
    objet, ou si les épisodes du téléchargement ne sont pas connus.
    """
    if arr == "radarr":
        film = _arr_request("GET", url, cle, f"movie/{media}") or {}
        if not film.get("monitored"):
            return "le film n'est pas surveillé"
        return "le film a déjà un fichier" if film.get("hasFile") else ""
    if not episodes:
        return ""
    serie = _arr_request("GET", url, cle, f"series/{media}") or {}
    if not serie.get("monitored"):
        return "la série n'est pas surveillée"
    eps = [e for e in _arr_request("GET", url, cle, "episode", params={"seriesId": media}) or []
           if e.get("id") in episodes]
    if not eps or any(e.get("monitored") and not e.get("hasFile") for e in eps):
        return ""
    presents = sum(1 for e in eps if e.get("hasFile"))
    if presents == len(eps):
        return "ses épisodes ont déjà un fichier" if len(eps) > 1 else "l'épisode a déjà un fichier"
    if not presents:
        return "ses épisodes ne sont pas surveillés" if len(eps) > 1 else "l'épisode n'est pas surveillé"
    return f"{presents} de ses {len(eps)} épisodes ont déjà un fichier, et les autres ne sont pas surveillés"


def _race_try(arr: str, url: str, cle: str, dl: str, records: list[dict[str, Any]], course: sqlite3.Row | None,
              inactif: float, dry: bool, ctx: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """
    Prend en plus la meilleure version pas encore essayée. Sans elle, l'original
    reste seul et en route. Si la bibliothèque a déjà mieux, il n'y a rien à
    remplacer : la règle 7 retire le téléchargement mort, sans rien chercher.
    Si aucune demande ne l'attend (_race_pointless), rien n'est cherché, et une
    course déjà lancée est close.
    """
    titre = records[0].get("title") or dl
    if course:
        essayees, hashes = json.loads(course["tried"]), set(json.loads(course["hashes"]))
        media, episodes = course["media_id"], set(json.loads(course["episodes"] or "[]"))
    else:
        essayees, hashes = [], {dl}
        media = records[0].get("movieId") if arr == "radarr" else records[0].get("seriesId")
        episodes = {r["episodeId"] for r in records if r.get("episodeId")} if arr == "sonarr" else set()
    verdict: dict[str, Any] = {"arr": arr, "download_id": dl, "title": titre}
    depuis = _dead_desc(ctx["torrents"].get(dl), inactif)
    if not course:
        mieux = _library_better(arr, url, cle, media, records, dl, _jugement_arr(records[0]))
        if mieux:
            en_place, lue = mieux
            t = ctx["torrents"][dl]
            return _useless(arr, url, cle, dl, records, t, ctx, verdict,
                            f"{depuis}, et la bibliothèque a déjà mieux ({en_place}) que cette release ({lue})",
                            arreter=not _must_seed(t))
    sans_objet = _race_pointless(arr, url, cle, media, episodes)
    if sans_objet:
        details = f"{depuis}, mais {sans_objet} : aucune autre version cherchée"
        decision = "dead-wait"
        if course and not dry:
            # Ses téléchargements seront jugés un par un : la règle 7 retire ceux que la bibliothèque a déjà en mieux.
            _race_update(course["id"], done=1)
            details += " ; la course est close"
    elif len(essayees) >= IMPORT_ASSIST_MORT_ESSAIS:
        details = f"{depuis}, {len(essayees)} autre(s) version(s) déjà essayée(s), sans résultat : on attend que l'une reparte"
        decision = "dead-wait"
    else:
        guids, prises = _race_grabs(url, cle, hashes)
        prises.add(((records[0].get("indexer") or "").lower(), titre.lower()))
        cands = _alternatives(arr, url, cle, media, episodes, guids, prises, essayees, hashes | set(ctx["torrents"]),
                              plancher=_race_floor(arr, url, cle, media, records[0])
                              if (arr == "radarr" or episodes) and not IMPORT_ASSIST_VO_DRY_RUN else None)
        alt, refus = _race_choice(arr, url, cle, media, cands, ctx, dl, titre)
        if not cands:
            details = f"{depuis}, aucune autre version trouvée : on attend, le torrent reste en route"
            decision = "dead-wait"
        elif alt is None:
            details = (f"{depuis}, {len(cands)} autre(s) version(s), aucune sûrement de ce média ({refus}) : "
                       "on attend, le torrent reste en route")
            decision = "dead-wait"
        else:
            decision = "dead-race"
            details = (f"{depuis} → {'essai %d : ' % (len(essayees) + 1) if essayees else ''}autre version prise en plus, "
                       f"{alt.get('title')} ({alt.get('indexer')}, {alt.get('seeders')} source(s), score "
                       f"{alt.get('customFormatScore')}) ; la première finie gagnera")
            verdict["alternative"] = alt.get("title")
            if not dry:
                try:
                    # Comme « télécharger quand même » dans l'*arr : il passe outre la place prise dans sa file.
                    # Un seul appel : qBittorrent refuserait de nouveau un torrent qu'il a déjà.
                    _arr_request("POST", url, cle, "release", json={"guid": alt["guid"], "indexerId": alt["indexerId"]},
                                 timeout=120, retries=0)
                except Exception as e:
                    decision = "dead-refused"
                    details = (f"{depuis} → {alt.get('title')} ({alt.get('indexer')}) refusée par {arr.capitalize()} "
                               f"({e}) : comptée comme un essai, une autre version à la période suivante")
                essayees = essayees + [alt.get("title")]
                if course:
                    _race_update(course["id"], tried=json.dumps(essayees), last_try=int(time.time()))
                else:
                    with _db_lock:
                        with get_db() as conn:
                            conn.execute(
                                "INSERT INTO dead_race (arr, media_id, episodes, original, hashes, tried, last_try) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (arr, media, json.dumps(sorted(episodes)) if episodes else None, dl, json.dumps([dl]),
                                 json.dumps(essayees), int(time.time())),
                            )
    if decision == "dead-wait" and course and not dry:
        _race_update(course["id"], last_try=int(time.time()))  # on y revient dans une période
    verdict.update(decision=decision, reason=details)
    # Une fois par période au plus : le verdict lui-même espace les recherches.
    _assist_record(dl, arr, titre, decision, details, dry, 6)
    _assist_log(6, {"dead-race": "✓", "dead-refused": "⚠"}.get(decision, "⏭"), arr, titre, details, dry)
    return verdict, True


def _race_resolve(course: sqlite3.Row, ctx: dict[str, Any], sortis: set[str]) -> tuple[dict[str, Any] | None, bool]:
    """
    Le premier téléchargement de la course fini et importé — ses vidéos sont dans
    la bibliothèque du média — gagne. Les autres sortent de la file sans
    blacklist et partent en corbeille, arrêtés, sauf un privé entamé ou un fini,
    qui continuent de seeder. Une course close ajoute ses téléchargements à `sortis`.
    """
    arr, media = course["arr"], course["media_id"]
    url, cle = _arr_conf(arr)
    hashes = json.loads(course["hashes"])
    essayees = set(json.loads(course["tried"]))
    # Les versions prises se retrouvent par leur grab dans l'historique.
    route, param = ("history/movie", "movieId") if arr == "radarr" else ("history/series", "seriesId")
    for g in _arr_request("GET", url, cle, route, params={param: media}) or []:
        h = (g.get("downloadId") or "").lower()
        if g.get("eventType") == "grabbed" and g.get("sourceTitle") in essayees and h and h not in hashes:
            hashes.append(h)
    if hashes != json.loads(course["hashes"]):
        _race_update(course["id"], hashes=json.dumps(hashes))
    dossier = (_arr_request("GET", url, cle, f"{'movie' if arr == 'radarr' else 'series'}/{media}") or {}).get("path") or ""
    inodes = set(scan_video_files(dossier)) if dossier else set()

    gagnant, finis = None, []
    for h in hashes:
        t = ctx["torrents"].get(h)
        if not t or (t.get("progress") or 0) < 1:
            continue
        lies = 0
        for v in _torrent_videos(t) or []:
            try:
                lies += os.stat(v).st_ino in inodes
            except OSError:
                continue
        if lies:
            gagnant = t
            break
        finis.append(t)
    if gagnant is None:
        if not any(ctx["torrents"].get(h) for h in hashes):
            _race_update(course["id"], done=1)  # tous retirés de qBittorrent : plus de course
            sortis.update(hashes)
            return None, False
        if not finis or _assist_seen(course["original"], "dead-blocked", False):
            return None, False
        details = (f"{finis[0].get('name')} a fini, mais {arr.capitalize()} ne l'a pas importé : "
                   "import à faire à la main ; les autres versions continuent")
        _assist_record(course["original"], arr, finis[0].get("name") or "", "dead-blocked", details, False, 6)
        _assist_log(6, "⚠", arr, finis[0].get("name") or "", details, False)
        return {"arr": arr, "download_id": course["original"], "title": finis[0].get("name"),
                "decision": "dead-blocked", "reason": details}, True

    # Le gagnant est là : les autres versions sortent de la file, sans blacklist.
    file = {dl: recs for dl, recs in _assist_blocked(url, cle, _MORT_ETATS_COURSE).items()}
    perdants = [h for h in hashes if h != gagnant["hash"].lower()]
    retires = 0
    for h in perdants:
        if h in file:
            _arr_request("DELETE", url, cle, f"queue/{file[h][0]['id']}",
                         params={"removeFromClient": "false", "blocklist": "false", "skipRedownload": "true"})
        t = ctx["torrents"].get(h)
        if t and t.get("category") != TARGET_CAT:
            retires += _assist_trash(t, arreter=not _must_seed(t))
    _race_update(course["id"], hashes=json.dumps(hashes), done=1)
    sortis.update(hashes)
    details = f"{gagnant.get('name')} a fini le premier → {retires} autre(s) version(s) retirée(s) de la file, sans blacklist, et en corbeille"
    _assist_record(course["original"], arr, gagnant.get("name") or "", "dead-won", details, False, 6)
    _assist_log(6, "✓", arr, gagnant.get("name") or "", details, False)
    return {"arr": arr, "download_id": course["original"], "title": gagnant.get("name"),
            "decision": "dead-won", "reason": details}, True


def _still_on_disk(event: str, path: str) -> bool:
    """
    Un fichier « supprimé » qui est toujours là n'a pas été supprimé : l'*arr l'a
    réaffecté à d'autres épisodes par un import manuel, sur place (raison
    « manualOverride », règle 5). Il supprime toujours le fichier avant d'émettre
    une vraie suppression. Déplacer son torrent le mettrait en corbeille à tort.
    """
    if not os.path.isfile(path):
        return False
    log.info("%s ignoré : %s est toujours sur le disque (fichier réaffecté)", event, path)
    return True


def _validate_webhook_payload(data: Any) -> tuple[bool, str]:
    """Valide la structure minimale d'un payload webhook Sonarr/Radarr."""
    if not isinstance(data, dict):
        return False, "Payload doit être un objet JSON"
    if "eventType" not in data:
        return False, "Champ 'eventType' manquant"
    event = data["eventType"]
    if not isinstance(event, str) or not event:
        return False, "'eventType' doit être une chaîne non vide"
    return True, ""


# ── Webhook ──────────────────────────────────────────────────────────────────


@app.route("/webhook", methods=["POST"])
def webhook():
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Invalid or missing JSON body"}), 400

    valid, error_msg = _validate_webhook_payload(data)
    if not valid:
        return jsonify({"error": error_msg}), 400

    event: str = data["eventType"]
    is_upgrade: bool = bool(data.get("isUpgrade", False))
    log.info("Reçu event: %s | isUpgrade: %s", event, is_upgrade)

    # Marque toujours le downloadId comme arr_managed dès qu'il est présent
    download_id = data.get("downloadId", "")
    if download_id:
        mark_arr_managed(download_id)

    # Test ping
    if event == "Test":
        log.info("Test webhook reçu ✓")
        return jsonify({"status": "ok"})

    # ── SONARR ───────────────────────────────────────────────────────────────
    if event in ("EpisodeFileDelete", "EpisodeFileDeleteForUpgrade"):
        path = data.get("episodeFile", {}).get("path")
        if path and _still_on_disk(event, path):
            return jsonify({"status": "ignored", "reason": "file still on disk", "path": path})
        if path:
            log.info("Sonarr %s: %s", event, path)
            n = _delete_gesture([path], "webhook", f"Sonarr {event}", check_links=True)
            return jsonify({"moved": n, "path": path})

    elif event == "SeriesDelete":
        path = data.get("series", {}).get("path")
        if path:
            log.info("Sonarr SeriesDelete: %s", path)
            n = _delete_gesture([path], "webhook", "Sonarr SeriesDelete", check_links=False,
                                deleted_files=data.get("deletedFiles"))
            return jsonify({"moved": n, "path": path})

    # ── RADARR ───────────────────────────────────────────────────────────────
    elif event in ("MovieFileDelete", "MovieFileDeleteForUpgrade"):
        movie = data.get("movie", {})
        mfile = data.get("movieFile", {})
        path = mfile.get("path")
        if not path:
            folder = movie.get("folderPath", "").rstrip("/")
            rel = mfile.get("relativePath", "")
            path = f"{folder}/{rel}" if folder and rel else folder
        if path and _still_on_disk(event, path):
            return jsonify({"status": "ignored", "reason": "file still on disk", "path": path})
        if path:
            log.info("Radarr %s: %s", event, path)
            n = _delete_gesture([path], "webhook", f"Radarr {event}", check_links=True)
            return jsonify({"moved": n, "path": path})

    elif event == "MovieDelete":
        path = data.get("movie", {}).get("folderPath")
        if path:
            log.info("Radarr MovieDelete: %s", path)
            n = _delete_gesture([path], "webhook", "Radarr MovieDelete", check_links=False,
                                deleted_files=data.get("deletedFiles"))
            return jsonify({"moved": n, "path": path})

    elif event == "Download":
        # Le fichier importé est indexé tout de suite : une suppression qui
        # suivrait avant la prochaine sync doit pouvoir le retrouver.
        indexed = index_import(data)
        if not is_upgrade:
            log.info("Import simple : %d ligne(s) indexée(s)", indexed)
            return jsonify({"status": "indexed", "rows": indexed})

        log.info("Upgrade détecté (event Download)")
        moved = 0
        deleted_files = data.get("deletedFiles", [])
        for df in deleted_files:
            if isinstance(df, dict):
                path = df.get("path")
                if path:
                    log.info("Fichier remplacé: %s", path)
                    moved += _delete_gesture([path], "webhook", "upgrade", check_links=True)

        return jsonify({"moved": moved, "event": "DownloadUpgrade", "rows": indexed})

    elif event == "Grab":
        # Règles 4 et 7 : une prise vient d'être faite. Sa liste de fichiers est
        # vérifiée tout de suite, avant qu'elle ait eu le temps de télécharger.
        lance = schedule_grab_check(data)
        return jsonify({"status": f"{lance} check started" if lance else "ignored", "event": event})

    elif event == "ManualInteractionRequired":
        # L'*arr vient de bloquer un import : titre non reconnu, grab rattaché par
        # ID, ou épisodes attendus manquants. Passage de l'assistant sous deux minutes.
        programme = schedule_import_assist("webhook")
        return jsonify({"status": "assist scheduled" if programme else "assist already scheduled"})

    return jsonify({"status": "ignored", "event": event})


# ── Webhook Jellyfin ─────────────────────────────────────────────────────────


@app.route("/jellyfin", methods=["POST"])
def jellyfin_webhook():
    """
    Reçoit les events du plugin Webhook de Jellyfin (destination "Generic",
    option "Send All Properties" cochée pour recevoir le JSON brut).

    Le payload ne contient pas le chemin du fichier, seulement un ItemId — d'où
    la résolution via la colonne `files.jellyfin_item_id` remplie à chaque sync.
    ItemAdded programme justement une sync, pour qu'un média tout juste arrivé
    soit connu avant qu'on puisse le supprimer.
    """
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401

    if not jellyfin_enabled():
        return jsonify({"error": "JELLYFIN_URL / JELLYFIN_API_KEY non configurés"}), 503

    # force=True : le plugin Webhook ne garantit pas l'en-tête Content-Type
    data = request.get_json(silent=True, force=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid or missing JSON body"}), 400

    dry_run = request.args.get("dry_run", "false").lower() in ("1", "true", "yes")
    notif = data.get("NotificationType", "")
    item_type = data.get("ItemType", "")
    item_id = data.get("ItemId", "")
    label = data.get("SeriesName") or data.get("Name") or item_id

    if notif == "ItemAdded":
        # Un par épisode d'un pack : journalisé en debug, la sync qui suit dit combien.
        log.debug("Reçu event Jellyfin: ItemAdded | type=%s | %s", item_type, label)
        if item_type not in ("Movie", "Episode", "Video"):
            return jsonify({"status": "ignored", "notification": notif, "type": item_type})
        programme = schedule_jellyfin_index()
        return jsonify({"status": "index scheduled" if programme else "index already scheduled"})

    log.info(
        "Reçu event Jellyfin: %s | type=%s | %s%s",
        notif, item_type, label, " [DRY RUN]" if dry_run else "",
    )

    if notif != "ItemDeleted":
        return jsonify({"status": "ignored", "notification": notif})

    if not item_id:
        return jsonify({"error": "Champ 'ItemId' manquant"}), 400

    # Supprimer une série ou une saison émet un event par épisode, plus un pour la
    # saison et un pour la série, l'un après l'autre (Jellyfin 12.4, Fool Night le
    # 2026-11-28). Un conteneur remonte à ses fichiers via jellyfin_series_id /
    # jellyfin_season_id.
    paths = _jellyfin_paths_for_item(item_id, item_type)
    resolution = "index"

    # Pas encore relié par une sync : l'id se recalcule depuis les chemins connus.
    if not paths:
        try:
            paths = _jellyfin_paths_by_id(item_id, item_type)
        except Exception as e:
            log.error("  Id recalculé : recherche impossible (%s)", e)
            paths = []
        if paths:
            resolution = "id recalculé"
            log.info("  Retrouvé par son id recalculé : %s",
                     paths[0] if len(paths) == 1 else f"{len(paths)} fichier(s) sous {os.path.dirname(paths[0])}")

    if not paths:
        log.warning(
            "  Item Jellyfin non résolu: %s (%s). Aucun chemin connu ne donne cet id : hors torrents et hors "
            "*arr, rien à faire.",
            label, item_id,
        )
        return jsonify({"status": "unresolved", "item_id": item_id}), 200

    # Garde-fou : ItemDeleted part aussi quand un item quitte simplement la base
    # Jellyfin (refresh, réidentification, retrait d'une bibliothèque) alors que
    # les fichiers sont toujours là. On ne retient que les hardlinks réellement
    # supprimés — sur un conteneur, c'est ce qui distingue une suppression d'un
    # simple retrait de bibliothèque, qui laisserait tout en place.
    disparus = [p for p in paths if not os.path.exists(p)]
    if not disparus:
        log.info(
            "  ⏭ Ignoré : les %d chemin(s) sont encore présents sur le disque "
            "(retrait de bibliothèque ou refresh, pas une suppression)",
            len(paths),
        )
        return jsonify({"status": "ignored", "reason": "file still on disk"})

    # Un chemin disparu peut avoir seulement changé de nom : titre déplacé vers une
    # autre bibliothèque. Le fichier existe encore, il ne faut rien supprimer.
    deplaces = _moved_paths(disparus)
    if deplaces:
        disparus = [p for p in disparus if p not in deplaces]
        if not disparus:
            log.info(
                "  ⏭ Ignoré : les %d chemin(s) disparus ont été déplacés, pas supprimés "
                "(changement de bibliothèque)",
                len(deplaces),
            )
            return jsonify({"status": "ignored", "reason": "file moved"})
        log.info("  %d chemin(s) déplacés, pas supprimés : ignorés", len(deplaces))

    if len(disparus) < len(paths):
        log.info(
            "  %d/%d chemin(s) réellement supprimés, les autres sont conservés",
            len(disparus), len(paths),
        )

    # Traduction en action *arr quand le média y est géré : sans ça l'*arr croit
    # toujours détenir le fichier et le retélécharge. C'est lui qui émettra ensuite
    # son propre webhook, lequel déplace les torrents par le chemin de code habituel.
    if JELLYFIN_DELEGATE_TO_ARR:
        delegated = delegate_to_arr(disparus, item_type, dry_run)
        if delegated and not delegated.get("garde"):
            vides = _trash_emptied_torrents(disparus, dry_run)
            return jsonify({
                "status": "delegated",
                "delegated_to": delegated,
                "deleted_paths": len(disparus),
                "emptied_torrents": vides,
                "resolution": resolution,
                "dry_run": dry_run,
            })
        if delegated:
            log.info("  Fiche gardée : les torrents du fichier remplacé passent par la corbeille")
        else:
            log.info("  Média inconnu de Sonarr/Radarr — déplacement direct des torrents")

    # Un seul point d'entrée : la branche préfixe de move_torrents_for_path traite
    # tous les inodes d'un dossier en une passe, au lieu d'une session qBit par épisode.
    root = _common_root(disparus)

    if root:
        log.info("  Jellyfin ItemDeleted (%s) %s: %s", resolution, item_type or "?", root)
        # La corbeille globale ne reçoit que les chemins disparus : le dossier commun
        # peut contenir des fichiers encore en place.
        moved = _delete_gesture(list(disparus), "jellyfin", f"Jellyfin ItemDeleted {item_type or '?'}",
                                check_links=True, dry_run=dry_run, anciens=[root])
    else:
        # Les chemins ne partagent pas de dossier commun assez profond : on traite
        # chacun séparément plutôt que de risquer un préfixe trop large.
        log.warning(
            "  Pas de dossier commun sûr pour %d chemins — traitement individuel",
            len(disparus),
        )
        moved = _delete_gesture(list(disparus), "jellyfin", f"Jellyfin ItemDeleted {item_type or '?'}",
                                check_links=True, dry_run=dry_run)

    return jsonify({
        "moved": moved,
        "root": root or None,
        "deleted_paths": len(disparus),
        "emptied_torrents": _trash_emptied_torrents(disparus, dry_run),
        "resolution": resolution,
        "dry_run": dry_run,
    })


def _a_des_videos(racine: str) -> bool:
    """Une vidéo est-elle encore sur le disque sous cette racine de torrent, fichier ou dossier ?"""
    if os.path.isfile(racine):
        return os.path.splitext(racine)[1].lower() in VIDEO_EXTENSIONS
    return any(os.path.splitext(n)[1].lower() in VIDEO_EXTENSIONS for _, _, noms in os.walk(racine) for n in noms)


def _trash_emptied_torrents(chemins: list[str], dry_run: bool) -> int:
    """
    Les torrents dont Jellyfin vient d'effacer le fichier : quand sa bibliothèque lit
    le dossier de téléchargement (« Films »), c'est le fichier du torrent qu'il
    supprime. S'il ne reste aucune de leurs vidéos sur le disque, ils ne peuvent plus
    seeder. La corbeille globale ne les voit pas, elle part des noms restés sur le
    disque. Et qBittorrent ne les marque pas « fichiers manquants » de lui-même :
    Oppenheimer est resté 16 h en seed sur du vide. Ils partent en corbeille, comme
    les torrents perdus de /cleanup. Rend leur nombre.
    """
    hashes: set[str] = set()
    with _db_lock:
        with get_db() as conn:
            for i in range(0, len(chemins), _SQL_CHUNK):
                lot = chemins[i:i + _SQL_CHUNK]
                hashes |= {r[0].lower() for r in conn.execute(
                    f"SELECT DISTINCT torrent_hash FROM files WHERE torrent_hash IS NOT NULL "
                    f"AND path IN ({','.join('?' * len(lot))})", lot)}
    if not hashes:
        return 0
    try:
        with qbit_session() as s:
            vides = [t for t in qbit_get_torrents(s) if (t.get("hash") or "").lower() in hashes
                     and t.get("category") and t.get("category") != TARGET_CAT
                     and not _a_des_videos(torrent_root(t))]
            for t in vides:
                log.info("  %s🗑 Plus aucune vidéo sur le disque, torrent en corbeille : [%s] %s",
                         "[DRY RUN] " if dry_run else "", t.get("category"), t.get("name"))
            if not vides or dry_run:
                return len(vides)
            plan = {"torrents": [{"hash": t["hash"], "name": t.get("name"), "category": t.get("category")}
                                 for t in vides], "corbeilles": []}
            return _trash_apply(plan, s, "jellyfin")["torrents"]
    except Exception as e:
        log.error("  Torrents vidés par Jellyfin non traités : %s", e)
        return 0


@app.route("/jellyfin/index", methods=["POST"])
def jellyfin_reindex():
    """Force une réindexation Jellyfin sans attendre la prochaine sync complète."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    if not jellyfin_enabled():
        return jsonify({"error": "JELLYFIN_URL / JELLYFIN_API_KEY non configurés"}), 503
    threading.Thread(target=sync_jellyfin_ids, daemon=True).start()
    return jsonify({"status": "jellyfin index started"})


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/sync", methods=["POST"])
def trigger_sync():
    """Endpoint pour forcer une sync manuelle. `force=true` passe outre son garde-fou, une fois."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    force = request.args.get("force", "false").lower() in ("1", "true", "yes")
    threading.Thread(target=sync_db, kwargs={"force": force}, daemon=True).start()
    return jsonify({"status": "sync started", "force": force})



def _arr_queue_hashes() -> set[str]:
    """Les téléchargements que Sonarr et Radarr suivent encore dans leur file. Lève si une file ne répond pas."""
    en_file: set[str] = set()
    for nom, url, cle in _assist_arrs():
        inconnus = "includeUnknownMovieItems" if nom == "radarr" else "includeUnknownSeriesItems"
        for r in _queue_pages(url, cle, {inconnus: "true"}):
            if r.get("downloadId"):
                en_file.add(r["downloadId"].lower())
    return en_file


def _trace_ancien(sim: dict[str, Any] | None, n: int, dry_run: bool) -> None:
    """En simulation : ce que l'ancien /cleanup a fait, à côté de la décision de la corbeille globale."""
    if not sim or not sim.get("id"):
        return
    with _db_lock:
        with get_db() as conn:
            conn.execute("UPDATE corbeille_log SET ancien = ? WHERE id = ?", (n, sim["id"]))
    log.info("  [SIMULATION] Corbeille globale (cleanup) : l'ancien /cleanup %s %d torrent(s)",
             "aurait déplacé" if dry_run else "a déplacé", n)


def _cleanup_refus() -> str:
    """
    La raison de refuser /cleanup d'après la dernière sync réussie, ou "" : trop
    vieille (plus de deux SYNC_INTERVAL), ou qui a fait perdre plus de la moitié de
    l'index, jusqu'à le vider. Sans sync réussie, rien n'est refusé : /cleanup en
    lance une avant de juger.
    """
    with _db_lock:
        with get_db() as conn:
            dernier = conn.execute(
                "SELECT finished_at, rows_before, rows_after FROM sync_log "
                "WHERE status = 'success' ORDER BY id DESC LIMIT 1"
            ).fetchone()
    if not dernier:
        return ""
    age, max_age = int(time.time()) - (dernier["finished_at"] or 0), SYNC_INTERVAL * 2
    if age > max_age:
        return f"dernière sync réussie il y a {age // 3600} h (max {max_age // 3600} h). Lancez /sync d'abord"
    avant, apres = dernier["rows_before"] or 0, dernier["rows_after"] or 0
    if avant and apres < avant * 0.5:
        return f"la dernière sync a perdu {(1 - apres / avant) * 100:.0f} % des lignes ({avant} → {apres}). Vérifiez la base"
    return ""


@app.route("/cleanup", methods=["POST"])
def cleanup_orphans():
    """
    Recherche et déplace les torrents orphelins (upgrades ratés passés). Avec la
    corbeille globale active, c'est elle qui juge ; en simulation, elle trace ce
    qu'elle ferait, avant l'ancien balayage.
    """
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401

    dry_run = request.args.get("dry_run", "false").lower() in ("1", "true", "yes")

    def run_cleanup():
        prefix = "[DRY RUN] " if dry_run else ""
        log.info("=== %sDébut du nettoyage des orphelins ===", prefix)

        # ── Garde-fou : vérifier que la dernière sync est récente et OK ───────
        refus = _cleanup_refus()
        if refus:
            log.warning("⚠️ Cleanup refusé : %s", refus)
            return

        # B1 : sync fraîche seulement si > 2 min depuis la dernière
        with _db_lock:
            with get_db() as conn:
                last_ok = conn.execute(
                    "SELECT finished_at FROM sync_log WHERE status='success' ORDER BY id DESC LIMIT 1"
                ).fetchone()
        cooldown = 120  # secondes
        if last_ok and (int(time.time()) - (last_ok["finished_at"] or 0)) < cooldown:
            log.info("Sync récente (<2 min), skip re-sync avant cleanup")
        else:
            statut = sync_db()
            if statut != "success":
                # Un index refusé ou une sync ratée ne disent pas l'état réel des liens.
                log.warning("⚠️ Cleanup interrompu : la sync préalable n'a pas réussi (%s)", statut)
                return

        # Un téléchargement qu'un *arr suit encore dans sa file n'est jamais orphelin,
        # même bloqué depuis des jours : on attend qu'il soit importé ou retiré.
        try:
            en_file = _arr_queue_hashes()
        except Exception as e:
            log.error("⚠️ Cleanup interrompu : file des *arr illisible (%s)", e)
            return

        # La corbeille globale juge au repos. Active, elle remplace l'ancien balayage ;
        # en simulation, elle trace ce qu'elle ferait, avant lui.
        if CORBEILLE_GLOBALE == "active":
            rest_trash(dry_run, en_file)
            log.info("=== %sNettoyage terminé (corbeille globale) ===", prefix)
            return
        sim = rest_trash(True, en_file) if CORBEILLE_GLOBALE == "simulation" else None

        # A1 : requête en 2 étapes pour éviter le NOT EXISTS corrélé (lent sur 124k rows)
        t_query = time.time()
        with _db_lock:
            with get_db() as conn:
                # Étape 1 : hash qui ont AU MOINS un fichier dans /data/Media/ — 1 seule passe
                media_hashes = set(
                    r[0] for r in conn.execute(
                        "SELECT DISTINCT torrent_hash FROM files "
                        "WHERE path LIKE '/data/Media/%' AND stale = 0 AND torrent_hash IS NOT NULL"
                    ).fetchall()
                )
                log.info("Étape 1 (hashes Media) : %d hashes en %.2fs",
                         len(media_hashes), time.time() - t_query)

                # Étape 2 : orphelins = arr_managed ET hash PAS dans media_hashes
                t2 = time.time()
                if media_hashes:
                    placeholders = ",".join("?" * len(media_hashes))
                    torrents = conn.execute(
                        f"""
                        SELECT DISTINCT f.torrent_hash, f.torrent_name, f.category
                        FROM files f
                        INNER JOIN arr_managed am ON am.torrent_hash = f.torrent_hash
                        WHERE f.torrent_hash IS NOT NULL
                          AND f.category != ?
                          AND f.stale = 0
                          AND f.torrent_hash NOT IN ({placeholders})
                        """,
                        (TARGET_CAT, *media_hashes),
                    ).fetchall()
                else:
                    torrents = conn.execute(
                        """
                        SELECT DISTINCT f.torrent_hash, f.torrent_name, f.category
                        FROM files f
                        INNER JOIN arr_managed am ON am.torrent_hash = f.torrent_hash
                        WHERE f.torrent_hash IS NOT NULL
                          AND f.category != ?
                          AND f.stale = 0
                        """,
                        (TARGET_CAT,),
                    ).fetchall()
                log.info("Étape 2 (orphelins) : %d trouvés en %.2fs",
                         len(torrents), time.time() - t2)

                # Étape 3 : étendre aux cross-seeds partageant les mêmes inodes.
                # Sans ça le cleanup ne déplace que le hash importé par l'*arr et
                # laisse ses cross-seeds derrière : ils hardlinkent le même fichier,
                # donc aucun espace n'est libéré.
                # Ils ne sont jamais dans arr_managed (cross-seed les ajoute lui-même),
                # d'où leur exclusion par l'INNER JOIN de l'étape 2.
                t3 = time.time()
                orphan_hashes = [t["torrent_hash"] for t in torrents]

                # Amorce sur deux sources : les orphelins qu'on vient de trouver, et
                # les torrents déjà dans la catégorie cible — leurs cross-seeds ont pu
                # rester derrière lors d'un move précédent, ou être ajoutés après coup.
                # Les clauses sont construites conditionnellement : avec une liste vide,
                # "NOT IN (NULL)" vaudrait NULL et écarterait toutes les lignes.
                params: list[Any] = [TARGET_CAT]
                exclusion = ""
                if orphan_hashes:
                    ph = ",".join("?" * len(orphan_hashes))
                    exclusion = f"AND torrent_hash NOT IN ({ph})"
                    params += orphan_hashes
                    amorce = f"(torrent_hash IN ({ph}) OR category = ?)"
                    params += [*orphan_hashes, TARGET_CAT]
                else:
                    amorce = "category = ?"
                    params.append(TARGET_CAT)

                voisins = conn.execute(
                    f"""
                    SELECT DISTINCT torrent_hash, torrent_name, category
                    FROM files
                    WHERE stale = 0
                      AND torrent_hash IS NOT NULL
                      AND category != ?
                      {exclusion}
                      AND inode IN (
                          SELECT DISTINCT inode FROM files
                          WHERE stale = 0 AND {amorce}
                      )
                    """,
                    params,
                ).fetchall()
                # Un torrent multi-fichiers peut partager un inode avec un
                # orphelin tout en gardant d'autres fichiers encore hardlinkés
                # (pack de saison cross-seedé avec un épisode isolé). media_hashes
                # les écarte — même garantie que _check_hardlinks_active côté webhook.
                crossseeds = [v for v in voisins if v["torrent_hash"] not in media_hashes]
                protégés = len(voisins) - len(crossseeds)
                if protégés:
                    log.info("  %d voisin(s) conservé(s) : hardlinks /data/Media actifs", protégés)
                torrents = list(torrents) + crossseeds
                log.info("Étape 3 (cross-seeds) : +%d en %.2fs",
                         len(crossseeds), time.time() - t3)

        # ── Étape 4 : délai de grâce ─────────────────────────────────────────
        # Un torrent que l'*arr vient de grab est déjà dans arr_managed — le
        # webhook a enregistré son downloadId — mais n'a pas encore de hardlink
        # tant que l'import n'a pas eu lieu. Il coche donc les deux critères
        # d'orphelin alors qu'il attend simplement d'être importé.
        if torrents and CLEANUP_GRACE_HOURS > 0:
            t4 = time.time()
            limite = time.time() - CLEANUP_GRACE_HOURS * 3600
            try:
                with qbit_session() as s:
                    infos = {x["hash"]: x for x in qbit_get_torrents(s)}
            except Exception as e:
                log.error("⚠️ Cleanup interrompu : impossible de dater les torrents (%s)", e)
                return

            def trop_recent(h: str) -> bool:
                x = infos.get(h)
                if not x:
                    return False
                quand = x.get("completion_on") or 0
                if quand <= 0:
                    quand = x.get("added_on") or 0
                return quand > limite

            gardes = [t for t in torrents if trop_recent(t["torrent_hash"])]
            if gardes:
                torrents = [t for t in torrents if not trop_recent(t["torrent_hash"])]
                log.info(
                    "Étape 4 (délai de grâce) : %d torrent(s) épargnés, terminés depuis "
                    "moins de %dh — import *arr probablement en attente",
                    len(gardes), CLEANUP_GRACE_HOURS,
                )
                for t in gardes[:10]:
                    log.info("    ⏳ %s", t["torrent_name"])
            log.info("Étape 4 (délai de grâce) : %.2fs", time.time() - t4)

        # ── Étape 4 bis : file des *arr ──────────────────────────────────────
        dans_file = [t for t in torrents if t["torrent_hash"].lower() in en_file]
        if dans_file:
            torrents = [t for t in torrents if t["torrent_hash"].lower() not in en_file]
            log.info("Étape 4 bis (file des *arr) : %d torrent(s) épargnés, encore suivis par un *arr",
                     len(dans_file))
            for t in dans_file[:10]:
                log.info("    ⏳ %s", t["torrent_name"])

        # ── Étape 5 : fichiers partagés ──────────────────────────────────────
        # Un orphelin peut occuper le même emplacement qu'un torrent qui, lui,
        # sert encore : le déplacer emporterait ses fichiers (_shared_content).
        if torrents:
            try:
                with qbit_session() as s:
                    partages = _shared_content({t["torrent_hash"] for t in torrents}, qbit_get_torrents(s))
            except Exception as e:
                log.error("⚠️ Cleanup interrompu : impossible de vérifier les fichiers partagés (%s)", e)
                return
            for t in torrents:
                autre = partages.get(t["torrent_hash"].lower())
                if autre:
                    log.info("  ⏭ [%s] %s ignoré (fichiers partagés avec [%s] %s)",
                             t["category"], t["torrent_name"], autre.get("category", "?"), autre.get("name", "?"))
            torrents = [t for t in torrents if t["torrent_hash"].lower() not in partages]

        if not torrents:
            log.info("%sAucun torrent orphelin trouvé.", prefix)
            _trace_ancien(sim, 0, dry_run)
            return

        for t in torrents:
            log.info("  %sOrphan [%s] %s → %s",
                     "[DRY RUN] " if dry_run else "✓ ",
                     t["category"], t["torrent_name"], TARGET_CAT)

        if dry_run:
            log.info("=== [DRY RUN] %d torrents seraient déplacés ===", len(torrents))
            _trace_ancien(sim, len(torrents), dry_run)
            return

        try:
            with qbit_session() as s:
                hashes = "|".join(t["torrent_hash"] for t in torrents)
                r = s.post(
                    f"{QBIT_URL}/api/v2/torrents/setCategory",
                    data={"hashes": hashes, "category": TARGET_CAT},
                    timeout=10,
                )
                r.raise_for_status()
                for t in torrents:
                    log_move(t["torrent_hash"], t["torrent_name"], t["category"], "cleanup")
                log.info("=== Nettoyage terminé : %d torrents déplacés ===", len(torrents))
            _trace_ancien(sim, len(torrents), dry_run)
        except Exception as e:
            log.error("Erreur qBit lors du nettoyage: %s", e)

    threading.Thread(target=run_cleanup, daemon=True).start()
    return jsonify({"status": "cleanup started"})


# Un /cleanup trace tous ses moves juste après un seul setCategory : ses lignes de
# cleanup_log tombent dans la même poignée de secondes.
_RESTORE_WINDOW = 300


@app.route("/restore", methods=["POST"])
def restore_last_cleanup():
    """
    Remet dans leur catégorie d'origine les torrents déplacés par le dernier /cleanup.

    `since` (timestamp Unix) élargit à tous les moves tracés depuis cette date, quelle
    qu'en soit la source : webhook, jellyfin ou cleanup.

    Le bornage compte : sans lui, tout ce qui est dans la catégorie cible et figure au
    journal repartirait. Ça représente des mois de suppressions légitimes, plus les
    torrents qu'on y laisse seeder pour honorer les trackers.

    Un torrent de corbeille (tag sans-torrent) est retiré sans ses fichiers. Un vrai
    torrent revient dans sa catégorie d'origine, même vide.
    """
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401

    since_raw = request.args.get("since")
    try:
        since = int(since_raw) if since_raw else None
    except ValueError:
        return jsonify({"error": "since doit être un timestamp Unix"}), 400

    def run_restore():
        log.info("=== Début de la restauration ===")
        try:
            with qbit_session() as s:
                all_torrents = qbit_get_torrents(s)
                in_target = {
                    t["hash"]: t for t in all_torrents if t.get("category") == TARGET_CAT
                }

                if not in_target:
                    log.info("Aucun torrent dans la catégorie cible, rien à restaurer.")
                    return

                # Source 1 : cleanup_log, borné au dernier /cleanup ou à `since`
                with _db_lock:
                    with get_db() as conn:
                        journal_vide = conn.execute(
                            "SELECT COUNT(*) FROM cleanup_log"
                        ).fetchone()[0] == 0
                        if since is not None:
                            log.info("Moves tracés depuis %s, toutes sources", datetime.fromtimestamp(since))
                            log_rows = conn.execute(
                                "SELECT torrent_hash, torrent_name, original_cat FROM cleanup_log "
                                "WHERE original_cat != ? AND moved_at >= ? ORDER BY moved_at DESC",
                                (TARGET_CAT, since),
                            ).fetchall()
                        else:
                            dernier = conn.execute(
                                "SELECT MAX(moved_at) FROM cleanup_log WHERE source = 'cleanup'"
                            ).fetchone()[0]
                            if dernier is None:
                                log_rows = []
                                if not journal_vide:
                                    log.info("Aucun /cleanup au journal : rien à restaurer "
                                             "(passer since=<timestamp> pour les autres moves).")
                            else:
                                log.info("Dernier /cleanup : %s", datetime.fromtimestamp(dernier))
                                log_rows = conn.execute(
                                    "SELECT torrent_hash, torrent_name, original_cat FROM cleanup_log "
                                    "WHERE source = 'cleanup' AND original_cat != ? AND moved_at >= ? "
                                    "ORDER BY moved_at DESC",
                                    (TARGET_CAT, dernier - _RESTORE_WINDOW),
                                ).fetchall()

                hash_to_cat: dict[str, tuple[str, str]] = {}
                for r in log_rows:
                    if r["torrent_hash"] not in hash_to_cat:
                        hash_to_cat[r["torrent_hash"]] = (r["torrent_name"], r["original_cat"])

                # Source 2 : fallback sur la table files, pour une base sans journal
                if journal_vide:
                    log.info("cleanup_log vide, fallback sur la table files...")
                    with _db_lock:
                        with get_db() as conn:
                            file_rows = conn.execute(
                                "SELECT DISTINCT torrent_hash, torrent_name, category "
                                "FROM files WHERE torrent_hash IS NOT NULL AND category != ?",
                                (TARGET_CAT,),
                            ).fetchall()
                    for r in file_rows:
                        hash_to_cat[r["torrent_hash"]] = (r["torrent_name"], r["category"])

                # Même garde-fou qu'à l'aller : remettre un torrent dans sa catégorie
                # déplace ses fichiers, au détriment d'un jumeau resté en corbeille.
                partages = _shared_content(
                    {h for h in hash_to_cat if h in in_target}, all_torrents
                )

                # Regroupe par catégorie d'origine. Un torrent de corbeille se reconnaît à son
                # tag, jamais à une catégorie d'origine vide : un vrai torrent noté sans
                # catégorie revient sans catégorie, il n'est pas retiré de qBittorrent.
                by_cat: dict[str | None, list[dict[str, str]]] = {}
                for h, (name, cat) in hash_to_cat.items():
                    if h not in in_target:
                        continue
                    autre = partages.get(h.lower())
                    if autre:
                        log.info("  ⏭ [%s] %s non restauré (fichiers partagés avec [%s] %s)",
                                 TARGET_CAT, name, autre.get("category", "?"), autre.get("name", "?"))
                        continue
                    cle = None if _CORBEILLE_TAG in _tags(in_target[h]) else (cat or "")
                    by_cat.setdefault(cle, []).append({"hash": h, "name": name})

                if not by_cat:
                    log.info("Aucun torrent à restaurer.")
                    return

                restored: list[dict[str, str]] = []
                for cat, cat_torrents in by_cat.items():
                    hashes = "|".join(t["hash"] for t in cat_torrents)
                    if cat is None:
                        # Torrent de corbeille de la corbeille globale : le retirer sans
                        # ses fichiers laisse leurs noms en place, comme avant le geste.
                        try:
                            rep = s.post(f"{QBIT_URL}/api/v2/torrents/delete", timeout=10,
                                         data={"hashes": hashes, "deleteFiles": "false"})
                            rep.raise_for_status()
                        except requests.RequestException as e:
                            log.error("  ✗ Retrait des torrents de corbeille impossible : %s", e)
                            continue
                        for t in cat_torrents:
                            log.info("  ↩ Retiré [%s] %s, fichiers gardés", TARGET_CAT, t["name"])
                            restored.append(t)
                        continue
                    try:
                        rep = s.post(
                            f"{QBIT_URL}/api/v2/torrents/setCategory",
                            data={"hashes": hashes, "category": cat},
                            timeout=10,
                        )
                        rep.raise_for_status()
                    except requests.RequestException as e:
                        log.error("  ✗ Restauration vers '%s' impossible : %s", cat, e)
                        continue
                    for t in cat_torrents:
                        log.info("  ↩ Restauré [%s] %s → %s", TARGET_CAT, t["name"], cat or "(sans catégorie)")
                        restored.append(t)

                log.info("=== Restauration terminée : %d torrents remis en place ===", len(restored))
        except Exception as e:
            log.error("Erreur lors de la restauration: %s", e)

    threading.Thread(target=run_restore, daemon=True).start()
    return jsonify({"status": "restore started", "since": since})



@app.route("/bootstrap", methods=["POST"])
def bootstrap_arr_managed():
    """
    Peuple arr_managed depuis trois sources complémentaires :
    1. Historique *arr (downloadId)
    2. Historique *arr (droppedPath)
    3. DB locale hardlinks actifs
    """
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401

    dry_run = request.args.get("dry_run", "false").lower() in ("1", "true", "yes")

    def run_bootstrap():
        prefix = "[DRY RUN] " if dry_run else ""
        log.info("=== %sDébut bootstrap arr_managed ===", prefix)

        marked_hashes: set[str] = set()

        # ── Sources 1 & 2 : historique *arr ──────────────────────────────────
        for label, base_url, api_key in [
            ("Sonarr", SONARR_URL, SONARR_API_KEY),
            ("Radarr", RADARR_URL, RADARR_API_KEY),
        ]:
            if not api_key:
                log.warning("%s: API key manquante, ignoré", label)
                continue
            try:
                page, page_size = 1, 500
                by_dlid = 0
                by_path = 0

                with _db_lock:
                    with get_db() as conn:
                        path_rows = conn.execute(
                            "SELECT path, torrent_hash FROM files WHERE torrent_hash IS NOT NULL"
                        ).fetchall()
                path_to_hash = {r["path"]: r["torrent_hash"] for r in path_rows}

                session = _create_retry_session()
                try:
                    while True:
                        r = session.get(
                            f"{base_url}/api/v3/history",
                            params={"pageSize": page_size, "page": page, "eventType": 3},
                            headers={"X-Api-Key": api_key},
                            timeout=30,
                        )
                        r.raise_for_status()
                        data = r.json()
                        records = data.get("records", [])
                        if not records:
                            break

                        for rec in records:
                            did = rec.get("downloadId", "")
                            if did:
                                h = did.lower().strip()
                                if h not in marked_hashes:
                                    marked_hashes.add(h)
                                    by_dlid += 1

                            dropped = rec.get("data", {}).get("droppedPath", "")
                            if dropped and dropped in path_to_hash:
                                h = path_to_hash[dropped]
                                if h not in marked_hashes:
                                    marked_hashes.add(h)
                                    by_path += 1

                        if len(records) < page_size:
                            break
                        page += 1
                finally:
                    session.close()

                log.info(
                    "%s: %d via downloadId + %d via droppedPath (%s)",
                    label, by_dlid, by_path, "dry run" if dry_run else "marqués"
                )
            except Exception as e:
                log.error("Erreur bootstrap %s: %s", label, e)

        # ── Source 3 : hardlinks actifs dans /data/Media/ ────────────────────
        try:
            with _db_lock:
                with get_db() as conn:
                    rows = conn.execute(
                        "SELECT DISTINCT torrent_hash FROM files "
                        "WHERE torrent_hash IS NOT NULL AND path LIKE '/data/Media/%'"
                    ).fetchall()
            new_from_links = sum(1 for r in rows if r["torrent_hash"] not in marked_hashes)
            for r in rows:
                marked_hashes.add(r["torrent_hash"])
            log.info(
                "DB locale: %d nouveaux via hardlinks /data/Media/ (%s)",
                new_from_links, "dry run" if dry_run else "marqués"
            )
        except Exception as e:
            log.error("Erreur bootstrap DB locale: %s", e)

        # ── Écriture en DB (sauf dry run) ─────────────────────────────────────
        if not dry_run:
            for h in marked_hashes:
                mark_arr_managed(h)

        log.info("=== %sBootstrap terminé : %d hashes uniques ===", prefix, len(marked_hashes))

    threading.Thread(target=run_bootstrap, daemon=True).start()
    return jsonify({"status": "bootstrap started", "dry_run": dry_run})


@app.route("/assist", methods=["POST"])
def import_assist():
    """Lance un passage de l'assistant d'import et renvoie ses verdicts (param dry_run)."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    if not _assist_arrs():
        return jsonify({"error": "SONARR_URL / RADARR_URL non configurés"}), 503
    raw = request.args.get("dry_run")
    # Sans paramètre, chaque règle suit son interrupteur. Seuls 0/false/no font
    # agir : une valeur mal saisie simule toutes les règles.
    dry_run = None if raw is None else raw.strip().lower() not in ("0", "false", "no")
    verdicts = run_import_assist(dry_run=dry_run, source="manuel")
    # dry_run : la simulation de la règle 1 ; chaque verdict des autres règles dit la sienne au journal.
    regle_1 = IMPORT_ASSIST_DRY_RUN if dry_run is None else dry_run
    if verdicts is None:
        return jsonify({"dry_run": regle_1, "error": "un autre passage est en cours, réessayer dans un instant"}), 409
    return jsonify({"dry_run": regle_1, "verdicts": verdicts})


@app.route("/assist/history")
def import_assist_history():
    """Derniers verdicts de l'assistant d'import, simulation comprise (params limit, rule)."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        limit = min(int(request.args.get("limit", 50)), 500)
    except (ValueError, TypeError):
        limit = 50
    try:
        regle = int(request.args["rule"]) if "rule" in request.args else None
    except ValueError:
        return jsonify({"error": "rule : numéro de règle attendu (%s)" % ", ".join(map(str, _REGLES))}), 400
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, download_id, arr, title, decision, details, dry_run, rule, "
                "datetime(at, 'unixepoch') as at "
                "FROM assist_log WHERE ? IS NULL OR rule = ? ORDER BY id DESC LIMIT ?",
                (regle, regle, limit),
            ).fetchall()
    return jsonify([
        {**dict(r), "rule": _regle(r["rule"]) if r["rule"] in _REGLES else r["rule"]} for r in rows
    ])


@app.route("/history")
def history():
    """Historique des derniers moves effectués par cleanup-linker."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        limit = min(int(request.args.get("limit", 50)), 500)
    except (ValueError, TypeError):
        limit = 50
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, torrent_hash, torrent_name, original_cat, source, "
                "datetime(moved_at, 'unixepoch') as moved_at "
                "FROM cleanup_log ORDER BY moved_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/corbeille/history")
def corbeille_history():
    """Décisions de la corbeille globale, simulées ou réelles, les plus récentes d'abord."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        limit = min(int(request.args.get("limit", 50)), 500)
    except (ValueError, TypeError):
        limit = 50
    with _db_lock:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, source, motif, chemin, dry_run, resume, decision, ancien, "
                "datetime(at, 'unixepoch') AS at FROM corbeille_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return jsonify([{**dict(r), "decision": json.loads(r["decision"]) if r["decision"] else None} for r in rows])


@app.route("/etat")
def etat_page():
    """
    État du flux, en lecture seule : demandes Seerr, files des *arr, fin de vie,
    activité (module etat). `?refresh=1` relance un calcul, `?format=json` rend
    l'instantané brut.
    """
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    import etat  # importé ici : etat importe app

    instantane = etat.lire()
    if request.args.get("refresh") or instantane is None:
        etat.lancer()
    if request.args.get("format") == "json":
        return jsonify(instantane or {})
    from urllib.parse import quote

    lien = f"/etat?token={quote(token or '', safe='')}&refresh=1"
    return etat.page_html(instantane, etat.journal(), lien), 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/stats")
def stats():
    """Statistiques de la DB."""
    token = request.args.get("token") or request.headers.get("X-Token")
    if not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    with _db_lock:
        with get_db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM files WHERE stale = 0").fetchone()[0]
            total_paths = conn.execute("SELECT COUNT(DISTINCT path) FROM files WHERE stale = 0").fetchone()[0]
            linked = conn.execute(
                "SELECT COUNT(*) FROM files WHERE torrent_hash IS NOT NULL AND stale = 0"
            ).fetchone()[0]
            inodes = conn.execute("SELECT COUNT(DISTINCT inode) FROM files WHERE stale = 0").fetchone()[0]
            arr_managed_count = conn.execute("SELECT COUNT(*) FROM arr_managed").fetchone()[0]
            log_count = conn.execute("SELECT COUNT(*) FROM cleanup_log").fetchone()[0]
            jellyfin_tagged = conn.execute(
                "SELECT COUNT(DISTINCT path) FROM files WHERE jellyfin_item_id IS NOT NULL"
            ).fetchone()[0]
            last_sync = conn.execute(
                "SELECT finished_at, status, rows_after, duration_s "
                "FROM sync_log WHERE status = 'success' ORDER BY id DESC LIMIT 1"
            ).fetchone()
    last_sync_info = None
    if last_sync:
        last_sync_info = {
            "finished_at": last_sync["finished_at"],
            "status": last_sync["status"],
            "rows": last_sync["rows_after"],
            "duration_s": last_sync["duration_s"],
        }
    return jsonify({
        "total_rows": total,
        "total_paths": total_paths,
        "linked_to_torrent": linked,
        "unique_inodes": inodes,
        "arr_managed_torrents": arr_managed_count,
        "cleanup_log_entries": log_count,
        "jellyfin_enabled": jellyfin_enabled(),
        "jellyfin_indexed_paths": jellyfin_tagged,
        "last_sync": last_sync_info,
    })


# ── Main ─────────────────────────────────────────────────────────────────────

def create_app() -> Flask:
    """Factory pour gunicorn : `gunicorn 'app:create_app()'`."""
    init_db()
    log.info("Corbeille globale : %s", {"off": "désactivée", "simulation": "en simulation",
                                       "active": "ACTIVE"}[CORBEILLE_GLOBALE])
    threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=import_assist_loop, daemon=True).start()
    import etat  # importé ici : etat importe app

    threading.Thread(target=etat.boucle, daemon=True).start()
    return app


if __name__ == "__main__":
    init_db()
    threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=import_assist_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=5000)
