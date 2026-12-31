"""
Les alertes : une fois par jour, des contrôles en lecture seule. Chaque anomalie
donne une ligne qui commence par « ALERTE » dans les logs du jour (logs.py). Rien
ici ne répare, et rien n'est envoyé.

Une anomalie qui dure est redite chaque jour : le fichier du jour suffit pour savoir
ce qui ne va pas. Un fait passé (un import sans la langue promise, un titre repris en
boucle) n'est dit qu'une fois, au contrôle qui le suit.

La langue se juge sur les pistes lues dans les fichiers, jamais sur un nom : « MULTi »
ne dit pas que la VF y est (Dragon Ball Super Beerus S01E07, décembre 2026). Des pistes
qui ne disent pas leur langue ne prouvent rien.
"""
from __future__ import annotations

import collections
import glob
import json
import os
import re
import shutil
import time
from datetime import datetime
from typing import Any, Callable, Iterable

import requests

import app
import etat
import logs

_HEURE, _JOUR = 3600, 86400

_CONTROLE = 6                  # le contrôle du jour : au premier réveil passé 6 h, à l'heure des logs
_REVEIL = 15 * 60
_LIGNES_MAX = 10               # par sorte d'alerte ; au-delà, les autres sont comptées
# Un même film ou épisode remplacé 2 fois en 14 jours sans y gagner : la même place prise et reprise.
_REPRISES, _REPRISES_FENETRE = 2, 14 * _JOUR
# En décembre 2026, 95 % des prises étaient importées en moins de 9 h. Passé un jour, un
# titre attendu est en retard si rien n'arrive plus, ou s'il lui faut encore deux jours.
_RETARD, _RETARD_RESTE = _JOUR, 2 * _JOUR
_RETARD_DIT = 14 * _JOUR       # ensuite, seule la page /etat le montre : une source peut revenir des mois plus tard
_IMPORT = 3 * _HEURE           # un import coincé : l'assistant a déjà eu trois passages
_INDEXEUR = _JOUR
_JELLYFIN = _JOUR              # deux analyses de la bibliothèque, et deux syncs
_DISQUE_LIBRE = 1.5e12

FICHIER = app.DB_PATH + ".alertes.json"

# Étiquettes de piste qui ne disent pas une langue.
_SANS_LANGUE = {"und", "unk", "mis", "mul", "zxx"}


def _nom(titre: str, episodes: Iterable[tuple[int, int]] = ()) -> str:
    """« Cure », « Vera S14E02 », « Ruri Rocks S01 (12 épisodes) »."""
    eps = sorted(set(episodes))
    if not eps:
        return titre
    if len(eps) == 1:
        return f"{titre} S{eps[0][0]:02d}E{eps[0][1]:02d}"
    saisons = ", ".join(f"S{s:02d}" for s in sorted({s for s, _ in eps}))
    return f"{titre} {saisons} ({len(eps)} épisodes)"


class _Arr:
    """Un *arr en lecture : les fiches et les fichiers d'un média ne sont demandés qu'une fois par contrôle."""

    def __init__(self, nom: str, url: str, cle: str) -> None:
        self.nom, self.url, self.cle = nom, url, cle
        self.media, self.item = ("movieId", "movieId") if nom == "radarr" else ("seriesId", "episodeId")
        self._lus: dict[tuple[Any, ...], Any] = {}

    def lire(self, route: str, **params: Any) -> Any:
        cle = (route, *sorted(params.items()))
        if cle not in self._lus:
            self._lus[cle] = app._arr_request("GET", self.url, self.cle, route, params=params or None, timeout=300)
        return self._lus[cle]

    def historique(self, debut: float, evenement: str) -> list[dict[str, Any]]:
        date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(debut))
        return [h for h in self.lire("history/since", date=date, eventType=evenement) or []
                if h.get("eventType") == evenement and h.get(self.item)]

    def en_place(self, media: int) -> dict[int, dict[str, Any]]:
        """Le fichier de la bibliothèque : film → fichier, ou épisode → fichier pour ceux qui en ont un."""
        if self.nom == "radarr":
            return {media: f for f in self.lire("moviefile", movieId=media) or []}
        fichiers = {f["id"]: f for f in self.lire("episodefile", seriesId=media) or []}
        return {e["id"]: fichiers[e["episodeFileId"]] for e in self.lire("episode", seriesId=media) or []
                if e.get("episodeFileId") in fichiers}

    def titre(self, media: int, items: Iterable[int]) -> str:
        if self.nom == "radarr":
            return (self.lire(f"movie/{media}") or {}).get("title") or f"film {media}"
        voulus = set(items)
        return _nom((self.lire(f"series/{media}") or {}).get("title") or f"série {media}",
                    ((e["seasonNumber"], e["episodeNumber"]) for e in self.lire("episode", seriesId=media) or []
                     if e["id"] in voulus))

    def promesse(self, prise: dict[str, Any]) -> str:
        """La langue qu'annonçait une prise : « VF », « VOSTFR », ou « »."""
        if _francais(prise):
            return "VF"
        marques = set(app._vostfr_formats(self.url, self.cle, self.lire("customformat") or []).values())
        return "VOSTFR" if marques & {f.get("name") for f in prise.get("customFormats") or []} else ""


def _francais(source: dict[str, Any]) -> bool:
    """L'*arr y voit-il du français ? Une prise, un fichier, une vidéo relue."""
    return app._LANGUE_FRENCH in {x.get("id") for x in source.get("languages") or []}


def _langues(f: dict[str, Any], pistes: str) -> list[str]:
    """Les étiquettes de langue des pistes d'un fichier : `audioLanguages` ou `subtitles`."""
    return [c.strip().lower() for c in re.split(r"[/,]", (f.get("mediaInfo") or {}).get(pistes) or "") if c.strip()]


def _sans_vf(f: dict[str, Any]) -> bool:
    """
    Toutes les pistes audio de ce fichier disent leur langue, et aucune n'est le français.
    L'*arr doit être du même avis : quand il ne connaît pas une étiquette, il s'en remet au
    nom. La VF de Clayface est étiquetée « ful ».
    """
    codes = _langues(f, "audioLanguages")
    if not codes or _SANS_LANGUE & set(codes) or len(codes) < (f["mediaInfo"].get("audioStreamCount") or 0):
        return False
    return not _francais(f) and not (app._pistes_francaises(f["mediaInfo"]) or (True, True))[0]


# ── Contrôles : chacun rend ses lignes, sans rien écrire ────────────────────


def _francais_en_corbeille(arr: _Arr, torrents: dict[str, dict[str, Any]]) -> list[str]:
    """
    Une VF attend dans la corbeille, et le fichier en place n'en a pas : la vider la
    perdrait. L'autre monde y est resté du 14 au 26 décembre 2026. Un média sans fichier
    ne compte pas : quelqu'un l'a supprimé.
    """
    corbeille = {h: t for h, t in torrents.items()
                 if t.get("category") == app.TARGET_CAT and (t.get("progress") or 0) >= 1 and t.get("added_on")}
    if not corbeille:
        return []
    sans: dict[tuple[str, int], set[int]] = collections.defaultdict(set)
    # Un mois de marge : un torrent remis dans qBittorrent y porte une date bien après sa prise.
    for prise in arr.historique(min(t["added_on"] for t in corbeille.values()) - 30 * _JOUR, "grabbed"):
        dl, media = (prise.get("downloadId") or "").lower(), prise[arr.media]
        if dl in corbeille and _francais(prise):
            f = arr.en_place(media).get(prise[arr.item])
            if f and _sans_vf(f):
                sans[(dl, media)].add(prise[arr.item])
    lignes = []
    for (dl, media), items in sans.items():
        vf = _vf_sur_disque(arr, corbeille[dl].get("content_path") or "")
        if vf is not False:
            lignes.append(f"français en corbeille : {arr.titre(media, items)} : la bibliothèque n'a pas de VF, « "
                          f"{corbeille[dl].get('name')} » {'en a une' if vf else 'en annonçait une'}, "
                          "à remettre avant de vider la corbeille")
    return lignes


def _vf_sur_disque(arr: _Arr, chemin: str) -> bool | None:
    """
    Les vidéos de ce chemin ont-elles de l'audio français, d'après leurs pistes ? None si
    l'*arr n'en reconnaît pas le média : il ne lit alors que leur nom, et rien n'est prouvé.
    """
    videos = arr.lire("manualimport", folder=chemin, filterExistingFiles="false") or []
    connues = [v for v in videos if v.get("series") or v.get("movie")]
    if any(_francais(v) for v in connues):
        return True
    return None if len(connues) < max(1, len(videos)) else False


def _imports(arr: _Arr, depuis: float, maintenant: float) -> list[str]:
    """Les imports faits depuis le dernier contrôle, et ce qui cloche chez eux."""
    fenetre = maintenant - _REPRISES_FENETRE
    dates = [(etat._ts(h["date"]) or 0, h) for h in arr.historique(min(depuis, fenetre), "downloadFolderImported")]
    return (_vf_remplacee(arr, depuis)
            + _sans_la_langue(arr, [h for quand, h in dates if quand > depuis])
            + _repris_en_boucle(arr, [(quand, h) for quand, h in dates if quand >= fenetre], depuis))


def _vf_remplacee(arr: _Arr, depuis: float) -> list[str]:
    """
    L'*arr a supprimé une VF pour un « upgrade » qui n'en a pas. Monster, le 9 novembre 2026 :
    dix épisodes de l'anime écrasés par une autre œuvre du même titre.
    """
    perdus: dict[int, set[int]] = collections.defaultdict(set)
    for h in arr.historique(depuis, "movieFileDeleted" if arr.nom == "radarr" else "episodeFileDeleted"):
        if (h.get("data") or {}).get("reason") == "Upgrade" and _francais(h):
            f = arr.en_place(h[arr.media]).get(h[arr.item])
            if f and _sans_vf(f):
                perdus[h[arr.media]].add(h[arr.item])
    return [f"VF remplacée : {arr.titre(media, items)} : un upgrade l'a remplacée par un fichier sans VF"
            for media, items in perdus.items()]


def _sans_la_langue(arr: _Arr, imports: list[dict[str, Any]]) -> list[str]:
    """
    La prise annonçait une VF ou une VOSTFR, et les pistes du fichier disent le contraire.
    Un sous-titre sans étiquette de langue n'apparaît pas chez l'*arr : ceux de Megalobox
    S02E10 et de Ramayana sont français, sans le dire.
    """
    par_dl: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for h in imports:
        if h.get("downloadId"):
            par_dl[h["downloadId"]].append(h)
    manques: dict[tuple[int, str], set[int]] = collections.defaultdict(set)
    for dl, lignes in par_dl.items():
        prise = app._grab_history(arr.url, arr.cle, dl)
        promesse = arr.promesse(prise) if prise else ""
        for h in lignes if promesse else []:
            f = arr.en_place(h[arr.media]).get(h[arr.item])
            # Un autre fichier que celui de cet import : il a déjà été remplacé.
            if not f or str(f["id"]) != str((h.get("data") or {}).get("fileId")) or not _sans_vf(f):
                continue
            sous = (app._pistes_francaises(f["mediaInfo"]) or (False, False))[1]
            if promesse == "VF":
                manques[(h[arr.media], "annoncé en français, le fichier n'a pas de VF"
                         + (", seulement des sous-titres français" if sous else ""))].add(h[arr.item])
            elif not sous and set(_langues(f, "subtitles")) - _SANS_LANGUE:
                manques[(h[arr.media], "annoncé en VOSTFR, ses sous-titres sont dans d'autres langues")].add(h[arr.item])
    return [f"langue promise absente : {arr.titre(media, items)} : {constat}" for (media, constat), items in manques.items()]


def _sans_gain(avant: dict[str, Any], apres: dict[str, Any]) -> bool:
    """Le nouveau fichier ne vaut pas plus, ni en note ni en définition, que celui qu'il remplace."""
    def valeurs(h: dict[str, Any]) -> tuple[int, int]:
        return h.get("customFormatScore") or 0, ((h.get("quality") or {}).get("quality") or {}).get("resolution") or 0
    return all(b <= a for a, b in zip(valeurs(avant), valeurs(apres)))


def _repris_en_boucle(arr: _Arr, imports: list[tuple[float, dict[str, Any]]], depuis: float) -> list[str]:
    """
    Le même film ou épisode, remplacé au moins _REPRISES fois pour rien. Batman Knightfall 2,
    quatre fois en décembre 2026 : une VOSTFR notée 631 à la prise, 80 une fois rangée. Une VO,
    puis une VOSTFR, puis une VF, c'est le chemin normal d'une sortie récente.
    """
    par_item: dict[tuple[int, int], list[tuple[float, dict[str, Any]]]] = collections.defaultdict(list)
    for quand, h in sorted(imports, key=lambda i: i[0]):
        par_item[(h[arr.media], h[arr.item])].append((quand, h))
    repris: dict[int, dict[int, int]] = collections.defaultdict(dict)
    for (media, item), suite in par_item.items():
        pour_rien = [quand for (_, avant), (quand, apres) in zip(suite, suite[1:])
                     if (not apres.get("downloadId") or apres["downloadId"] != avant.get("downloadId")) and _sans_gain(avant, apres)]
        if len(pour_rien) >= _REPRISES and pour_rien[-1] > depuis:
            repris[media][item] = len(pour_rien)
    return [f"repris en boucle : {arr.titre(media, items)} : remplacé {max(items.values())} fois en "
            f"{_REPRISES_FENETRE // _JOUR} jours, sans gain" for media, items in repris.items()]


def _attendus(arr: str, records: list[dict[str, Any]]) -> set[int]:
    """Les films ou épisodes surveillés et sans fichier que ce téléchargement amène (etat.objet)."""
    cible, champ = ("movie", "movieId") if arr == "radarr" else ("episode", "episodeId")
    return {r[champ] for r in records if r.get(champ)
            and (r.get(cible) or {}).get("monitored") and not (r.get(cible) or {}).get("hasFile")}


def _titre_en_file(records: list[dict[str, Any]], items: set[int] | None = None) -> str:
    r = records[0]
    if r.get("movie"):
        return r["movie"].get("title") or "?"
    return _nom((r.get("series") or {}).get("title") or r.get("title") or "?",
                ((x["episode"]["seasonNumber"], x["episode"]["episodeNumber"]) for x in records
                 if x.get("episode") and (items is None or x.get("episodeId") in items)))


def _lenteur(t: dict[str, Any], maintenant: float) -> str:
    """Ce qui retarde ce téléchargement ; « » s'il est récent, ou s'il finira à temps à ce rythme."""
    ajout, progres = t.get("added_on") or maintenant, t.get("progress") or 0
    age = maintenant - ajout
    if age < _RETARD:
        return ""
    recu = max(t.get("last_activity") or 0, ajout)
    if maintenant - recu >= _RETARD:
        return f"{100 * progres:.0f} %, rien reçu depuis le {etat._date(recu)}"
    reste = age * (1 - progres) / progres if progres else float("inf")
    if reste <= _RETARD_RESTE:
        return ""
    return f"{100 * progres:.0f} % depuis le {etat._date(ajout)}" + (
        f", encore {reste / _JOUR:.0f} jours à ce rythme" if progres else "")


def _retards(files: dict[str, dict[str, dict[str, Any]]], maintenant: float) -> list[str]:
    """
    Un import coincé, ou un titre attendu qu'aucun de ses téléchargements n'amène à temps.
    Grey's Anatomy et Vera, fin décembre 2026 : « en route » depuis des jours, à 3 %.
    """
    lignes = []
    for arr, en_file in files.items():
        attentes: dict[int, dict[str, str]] = collections.defaultdict(dict)
        for dl, f in en_file.items():
            t, constat = f["torrent"] or {}, ""
            if f["etat"] in ("bloqué", "fini"):
                # La prise compte aussi : une release déjà téléchargée, reprise à l'instant, n'est pas coincée.
                fini = max(t.get("completion_on") or 0, t.get("added_on") or 0, etat._ts(f["records"][0].get("added")) or 0)
                if fini and maintenant - fini >= _IMPORT:
                    lignes.append(f"import coincé : {_titre_en_file(f['records'])} : fini le {etat._date(fini)}, toujours "
                                  "pas importé" + (f" ({f['detail']})" if f["detail"] else ""))
            else:
                constat = _lenteur(t, maintenant)
            for item in _attendus(arr, f["records"]):
                attentes[item][dl] = constat
        ensemble: dict[tuple[str, ...], set[int]] = collections.defaultdict(set)
        for item, constats in attentes.items():
            if all(constats.values()) and maintenant - min(en_file[dl]["torrent"]["added_on"] for dl in constats) <= _RETARD_DIT:
                ensemble[tuple(sorted(constats))].add(item)
        for dls, items in ensemble.items():
            constats = attentes[min(items)]
            lignes.append(f"téléchargement en retard : {_titre_en_file(en_file[dls[0]]['records'], items)} : "
                          + " ; ".join(constats[dl] for dl in dls))
    return lignes


def _indexeurs(maintenant: float) -> list[str]:
    """
    Un indexeur activé dans Prowlarr, sans aucune réussite depuis plus d'un jour. Prowlarr
    date le début d'une panne, mais garde cette date tant qu'il n'est pas tout à fait
    remis : la dernière réussite de son historique dit s'il répond encore par moments.
    """
    def lire(route: str, **params: Any) -> Any:
        r = requests.get(f"{app.PROWLARR_URL}/api/v1/{route}", params=params,
                         headers={"X-Api-Key": app.PROWLARR_API_KEY}, timeout=60)
        r.raise_for_status()
        return r.json()

    actifs = {i["id"]: i["name"] for i in lire("indexer") if i.get("enable")}
    lignes = []
    for panne in lire("indexerstatus"):
        ident, debut = panne.get("indexerId"), etat._ts(panne.get("initialFailure"))
        if ident not in actifs or not debut or maintenant - debut < _INDEXEUR:
            continue
        reussites = lire("history", page=1, pageSize=1, sortKey="date", sortDirection="descending",
                         indexerIds=ident, successful="true").get("records") or []
        debut = max(debut, *(etat._ts(r.get("date")) or 0 for r in reussites), 0)
        if maintenant - debut >= _INDEXEUR:
            lignes.append(f"indexeur en panne : {actifs[ident]} : aucune réponse depuis le {etat._date(debut)}")
    return lignes


def _absents_de_jellyfin(maintenant: float) -> list[str]:
    """
    Les vidéos de la bibliothèque que Jellyfin ne connaît sous aucun de leurs noms, d'après
    l'index de la dernière sync. Yona, décembre 2026 : importée juste avant un arrêt de Jellyfin.
    """
    racine = app._SYNC_MEDIA_ROOT + "/"
    with app._db_lock:
        with app.get_db() as conn:
            inconnues = [r["path"] for r in conn.execute(
                "SELECT DISTINCT path FROM files WHERE stale = 0 AND substr(path, 1, ?) = ? AND inode NOT IN "
                "(SELECT inode FROM files WHERE stale = 0 AND jellyfin_item_id IS NOT NULL)", (len(racine), racine))]
    dossiers: collections.Counter[str] = collections.Counter()
    for chemin in inconnues:
        try:
            if maintenant - os.stat(chemin).st_ctime >= _JELLYFIN:
                dossiers["/".join(chemin[len(racine):].split("/")[:2])] += 1
        except FileNotFoundError:
            pass  # supprimée depuis la sync
    return [f"absent de Jellyfin : {dossier} : {n} vidéo(s) en place depuis plus d'un jour" for dossier, n in sorted(dossiers.items())]


def _disque() -> list[str]:
    """Trop peu de place, ou une grappe ZFS qui n'est plus saine. Le reste (SMART, sauvegardes) ne se voit pas d'ici."""
    lignes = []
    libre = shutil.disk_usage(app._SYNC_MEDIA_ROOT).free
    if libre < _DISQUE_LIBRE:
        lignes.append(f"disque : {etat._taille(libre)} libres sur {app._SYNC_MEDIA_ROOT}, sous le seuil de {etat._taille(_DISQUE_LIBRE)}")
    for chemin in sorted(glob.glob("/proc/spl/kstat/zfs/*/state")):
        with open(chemin, encoding="utf-8") as f:
            sante = f.read().strip()
        if sante != "ONLINE":
            lignes.append(f"disque : la grappe {chemin.split('/')[-2]} est {sante}")
    return lignes


# ── Le contrôle du jour ─────────────────────────────────────────────────────


def controler(maintenant: float, depuis: dict[str, float]) -> tuple[list[str], dict[str, float]]:
    """
    (les alertes, l'instant jusqu'où les imports de chaque *arr sont vus). N'écrit rien.
    Un service muet est une alerte à lui seul, et n'empêche pas les autres contrôles : ses
    imports seront vus au contrôle suivant.
    """
    alertes: list[str] = []
    vus = dict(depuis)

    def controle(nom: str, calcul: Callable[..., list[str]], *args: Any) -> bool:
        try:
            lignes = calcul(*args)
        except Exception as e:
            alertes.append(f"contrôle impossible : {nom} ({etat._sans_cle(f'{type(e).__name__} : {e}')})")
            return False
        par_nature: dict[str, list[str]] = {}
        for ligne in lignes:
            par_nature.setdefault(ligne.split(" : ")[0], []).append(ligne)
        for nature, siennes in par_nature.items():
            alertes.extend(siennes[:_LIGNES_MAX])
            if len(siennes) > _LIGNES_MAX:
                alertes.append(f"{nature} : et {len(siennes) - _LIGNES_MAX} autre(s)")
        return True

    torrents: dict[str, dict[str, Any]] = {}

    def lire_torrents() -> list[str]:
        with app.qbit_session() as s:
            torrents.update({t["hash"].lower(): t for t in app.qbit_get_torrents(s)})
        return []

    qbit = controle("qBittorrent", lire_torrents)
    for nom, url, cle in etat._arrs():
        arr = _Arr(nom, url, cle)
        if qbit:
            controle(f"corbeille, {nom}", _francais_en_corbeille, arr, torrents)
        if controle(f"imports, {nom}", _imports, arr, depuis.get(nom, maintenant - _JOUR), maintenant):
            vus[nom] = maintenant
    if qbit:
        controle("files d'attente", lambda: _retards(etat._files(maintenant, torrents), maintenant))
    if app.PROWLARR_URL and app.PROWLARR_API_KEY:
        controle("indexeurs", _indexeurs, maintenant)
    if app.jellyfin_enabled():
        controle("Jellyfin", _absents_de_jellyfin, maintenant)
    controle("disque", _disque)
    return alertes, vus


def _dernier() -> dict[str, Any]:
    try:
        with open(FICHIER, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def passage(maintenant: float | None = None) -> None:
    debut = time.time()
    maintenant = maintenant or debut
    lignes, vus = controler(maintenant, _dernier().get("imports") or {})
    for ligne in lignes:
        app.log.log(logs.ALERTE, "%s", ligne)
    # Dit même sans alerte : un jour sans cette ligne est un jour sans contrôle.
    app.log.info("Contrôle quotidien : %d alerte(s), en %.0f s", len(lignes), time.time() - debut)
    temporaire = FICHIER + ".tmp"
    with open(temporaire, "w", encoding="utf-8") as f:
        json.dump({"at": maintenant, "imports": vus}, f)
    os.replace(temporaire, FICHIER)


def _a_faire(maintenant: float, dernier: float) -> bool:
    """Passé _CONTROLE h, le contrôle du jour reste-t-il à faire ?"""
    heure = datetime.fromtimestamp(maintenant).replace(hour=_CONTROLE, minute=0, second=0, microsecond=0).timestamp()
    return maintenant >= heure > dernier


def boucle() -> None:
    """Un contrôle par jour, dans le maître gunicorn comme la sync ; rattrapé au démarrage si le service était arrêté."""
    while True:
        time.sleep(_REVEIL)
        try:
            if _a_faire(time.time(), _dernier().get("at") or 0):
                passage()
        except Exception as e:
            app.log.error("Contrôle quotidien en erreur : %s", etat._sans_cle(str(e)))
