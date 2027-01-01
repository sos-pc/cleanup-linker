"""
Les alertes du contrôle quotidien, sur les cas réels de novembre et décembre 2026 : ceux qui auraient dû
prévenir (L'autre monde, Monster, Batman, Grey's Anatomy, Vera, Yona, les indexeurs), et ceux qui ne
doivent rien dire (Beerus, Solo Leveling, Clayface, Megalobox).
"""
import contextlib
import json
import logging
import os
import re
import time

import pytest
import requests

import alertes
import app
import logs
from faux import Rep, faux_arr

MAINTENANT = 1_798_700_400.0  # le 31 décembre 2026 à 07:00 UTC : les âges ne dépendent pas de l'heure du test
H, J = 3600, 86400
FR, JA, IT, AR = ({"id": 2, "name": "French"}, {"id": 8, "name": "Japanese"}, {"id": 5, "name": "Italian"},
                  {"id": 26, "name": "Arabic"})
VOSTFR = [{"id": 7, "name": "VOSTFR"}]
FORMATS = [{"id": 7, "name": "VOSTFR", "specifications": [
    {"implementation": "ReleaseTitleSpecification", "negate": False,
     "fields": [{"name": "value", "value": r"\b(VOSTFR|SUBFRENCH)\b"}]}]}]


def _iso(instant):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(instant))


def _prise(dl, item=1, langues=(FR,), formats=(), **autres):
    return {"eventType": "grabbed", "downloadId": dl.upper(), "seriesId": 10, "movieId": 10, "episodeId": item,
            "date": _iso(MAINTENANT - 2 * J), "languages": list(langues), "customFormats": list(formats), **autres}


def _import(dl, item=1, fichier=501, il_y_a=2 * H, media=10):
    return {"eventType": "downloadFolderImported", "downloadId": dl.upper(), "seriesId": media, "movieId": media,
            "episodeId": item, "date": _iso(MAINTENANT - il_y_a), "data": {"fileId": str(fichier)}}


def _fichier(audio, sous="", langues=(JA,), pistes=None, id_=501):
    return {"id": id_, "languages": list(langues),
            "mediaInfo": {"audioLanguages": audio, "subtitles": sous,
                          "audioStreamCount": len(audio.split("/")) if pistes is None else pistes}}


@pytest.fixture
def arr(monkeypatch):
    """
    Un *arr à remplir : son historique, ses fichiers (épisode ou film → fichier), et ce qu'il relit sur le disque.
    Il ne connaît que la série 10, d'une saison de treize épisodes, et le film 10, du même titre.
    """
    class Faux:
        def __init__(self):
            self.historique, self.en_place, self.disque, self.appels = [], {}, [], []
            self.titre = "Now and Then, Here and There"

        def __call__(self, nom="sonarr"):
            return alertes._Arr(nom, "http://arr", "cle")

    faux = Faux()
    episodes = [{"id": i, "seasonNumber": 1, "episodeNumber": i} for i in range(1, 14)]
    routes = {
        ("GET", "history/since"): lambda kw: [h for h in faux.historique if h["eventType"] == kw["params"]["eventType"]
                                              and h["date"] >= kw["params"]["date"]],
        ("GET", "history"): lambda kw: {"records": [h for h in faux.historique if h["eventType"] == "grabbed"
                                                    and h["downloadId"] == kw["params"]["downloadId"]]},
        ("GET", "customformat"): FORMATS,
        ("GET", "episode"): lambda kw: [{**e, "episodeFileId": (faux.en_place.get(e["id"]) or {}).get("id", 0)} for e in episodes],
        ("GET", "episodefile"): lambda kw: [f for f in faux.en_place.values()],
        ("GET", "moviefile"): lambda kw: [f for f in faux.en_place.values()],
        ("GET", "series/10"): lambda kw: {"title": faux.titre},
        ("GET", "movie/10"): lambda kw: {"title": faux.titre},
        ("GET", "manualimport"): lambda kw: faux.disque,
    }
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, faux.appels))
    return faux


# ── Une VF dans la corbeille ────────────────────────────────────────────────


def _corbeille(progres=1.0, **autres):
    return {"a" * 40: {"hash": "a" * 40, "category": app.TARGET_CAT, "progress": progres, "added_on": MAINTENANT - 3 * J,
                       "name": "L'autre monde S01 intégrale-NoTag", "content_path": "/data/corbeille/L'autre monde", **autres}}


def test_l_autre_monde_sa_vf_est_en_corbeille(arr):
    """Du 14 au 26 décembre. Sonarr ne reconnaît pas la série à ce nom : il n'en lit pas les pistes, et rien ne dément la prise."""
    arr.historique = [_prise("a" * 40, 1), _prise("a" * 40, 2)]
    arr.en_place = {1: _fichier("jpn"), 2: _fichier("jpn", id_=502)}
    arr.disque = [{"languages": [{"id": 0, "name": "Unknown"}], "rejections": [{"reason": "Unknown Series"}]}]
    assert alertes._francais_en_corbeille(arr(), _corbeille()) == [
        "français en corbeille : Now and Then, Here and There S01 (2 épisodes) : la bibliothèque n'a pas de VF, "
        "« L'autre monde S01 intégrale-NoTag » en annonçait une, à remettre avant de vider la corbeille"]


def test_vf_en_corbeille_confirmee_par_ses_pistes(arr):
    arr.historique, arr.en_place = [_prise("a" * 40, 3)], {3: _fichier("jpn")}
    arr.disque = [{"series": {"id": 10}, "languages": [FR, JA]}]
    [ligne] = alertes._francais_en_corbeille(arr(), _corbeille())
    assert "Now and Then, Here and There S01E03 : " in ligne and "» en a une, " in ligne


@pytest.mark.parametrize("en_place,disque,torrent", [
    # Beerus S01E07 : annoncé MULTi, relu sans une seule piste française.
    ({1: _fichier("jpn", "fre")}, [{"series": {"id": 10}, "languages": [JA]}], {}),
    # Solo Leveling S03E01 : un faux épisode, supprimé à la main ; plus aucun fichier en place.
    ({}, [], {}),
    ({1: _fichier("jpn/fre", langues=(JA, FR))}, [], {}),
    # Des pistes sans langue ne prouvent rien : toutes, ou une seule que l'*arr ne liste pas.
    ({1: _fichier("und")}, [], {}),
    ({1: _fichier("jpn", pistes=2)}, [], {}),
    ({1: {"id": 501, "languages": [JA]}}, [], {}),
    # Le français est à son nom, et la piste mal étiquetée : la VF de Clayface.
    ({1: _fichier("ful", "fre", langues=(FR,))}, [], {}),
    # Un téléchargement jamais fini n'a rien à rendre ; un torrent hors corbeille ne risque rien.
    ({1: _fichier("jpn")}, [], {"progress": 0.4}),
    ({1: _fichier("jpn")}, [], {"category": "tv-sonarr"}),
])
def test_corbeille_sans_alerte(arr, en_place, disque, torrent):
    arr.historique, arr.en_place, arr.disque = [_prise("a" * 40)], en_place, disque
    assert alertes._francais_en_corbeille(arr(), _corbeille() | {"a" * 40: _corbeille()["a" * 40] | torrent}) == []


def test_corbeille_les_pistes_ne_sont_relues_que_pour_un_cas_douteux(arr):
    """274 torrents finis dans la corbeille le 31 décembre : l'*arr n'ouvre que les fichiers qui changeraient quelque chose."""
    arr.historique, arr.en_place = [_prise("a" * 40)], {1: _fichier("fre", langues=(FR,))}
    alertes._francais_en_corbeille(arr(), _corbeille())
    assert not [a for a in arr.appels if a[1] == "manualimport"]


# ── Les imports du jour ─────────────────────────────────────────────────────


def _suppression(item=1, langues=(FR,), raison="Upgrade"):
    return {"eventType": "episodeFileDeleted", "seriesId": 10, "episodeId": item, "date": _iso(MAINTENANT - 2 * H),
            "languages": list(langues), "data": {"reason": raison}}


def test_monster_l_anime_ecrase_par_une_autre_oeuvre(arr):
    arr.titre = "Monster"
    arr.historique = [_suppression(i) for i in range(1, 11)]
    arr.en_place = {i: _fichier("ita/eng", langues=(IT,), id_=500 + i) for i in range(1, 11)}
    assert alertes._vf_remplacee(arr(), MAINTENANT - J) == [
        "VF remplacée : Monster S01 (10 épisodes) : un upgrade l'a remplacée par un fichier sans VF"]


@pytest.mark.parametrize("suppression,audio", [
    (_suppression(raison="Manual"), "ita"),    # supprimé par quelqu'un
    (_suppression(langues=(JA,)), "ita"),      # ce n'était pas une VF
    (_suppression(), "fre/jpn"),               # la nouvelle version en est une aussi
])
def test_remplacement_sans_perte(arr, suppression, audio):
    arr.historique, arr.en_place = [suppression], {1: _fichier(audio)}
    assert alertes._vf_remplacee(arr(), MAINTENANT - J) == []


@pytest.mark.parametrize("prise,fichier,constat", [
    # NAZA : « VO ARABE », que Radarr a lu comme du français.
    ({}, _fichier("ara", langues=(AR,)), "annoncé en français, le fichier n'a pas de VF"),
    ({}, _fichier("jpn", "fre/eng"), "annoncé en français, le fichier n'a pas de VF, seulement des sous-titres français"),
    ({"langues": (JA,), "formats": VOSTFR}, _fichier("jpn", "eng/spa"), "annoncé en VOSTFR, ses sous-titres sont dans d'autres langues"),
    # Clayface : une VF étiquetée « ful ». Megalobox S02E10, Ramayana : des sous-titres français sans étiquette.
    ({}, _fichier("ful", "fre", langues=(FR,)), None),
    ({"langues": (JA,), "formats": VOSTFR}, _fichier("jpn", ""), None),
    ({"langues": (JA,), "formats": VOSTFR}, _fichier("jpn", "eng/fre"), None),
    ({"langues": (JA,)}, _fichier("jpn", "eng"), None),               # la prise n'annonçait rien
    ({}, _fichier("ara", langues=(AR,), id_=777), None),              # déjà remplacé par un autre import
])
def test_langue_promise(arr, prise, fichier, constat):
    arr.titre, arr.en_place = "NAZA", {10: fichier}
    arr.historique = [_prise("b" * 40, **prise), _import("b" * 40)]
    attendu = [f"langue promise absente : NAZA : {constat}"] if constat else []
    assert alertes._imports(arr("radarr"), MAINTENANT - J, MAINTENANT) == attendu


def test_langue_promise_une_ligne_par_saison(arr):
    arr.historique = [_prise("b" * 40, 1)] + [_import("b" * 40, i, 500 + i) for i in (1, 2, 3)]
    arr.en_place = {i: _fichier("jpn", id_=500 + i) for i in (1, 2, 3)}
    [ligne] = alertes._imports(arr(), MAINTENANT - J, MAINTENANT)
    assert ligne.startswith("langue promise absente : Now and Then, Here and There S01 (3 épisodes) : ")
    # Un fait n'est dit qu'une fois : le contrôle suivant ne regarde que les imports d'après.
    assert alertes._imports(arr(), MAINTENANT - H, MAINTENANT) == []


def _suite(*imports):
    """Les imports d'un même titre, du plus ancien au plus récent : (âge, note du fichier rangé, définition)."""
    return [{**_import(c * 40, il_y_a=age), "customFormatScore": note, "quality": {"quality": {"resolution": definition}}}
            for c, (age, note, definition) in zip("abcdef", imports)]


# Batman: Knightfall Part 2, en décembre 2026 : chaque VOSTFR était notée 631 à la prise, et 80 une fois rangée.
BATMAN = [("2026-12-09T22:42", 80, 2160), ("2026-12-12T01:09", 80, 1080), ("2026-12-13T11:50", 80, 1080),
          ("2026-12-13T17:16", 80, 1080), ("2026-12-15T18:49", 80, 1080), ("2026-12-22T16:16", 631, 2160)]


@pytest.mark.parametrize("matin,fois", [
    ("2026-12-12", None),  # un seul remplacement pour rien
    ("2026-12-14", 3),
    ("2026-12-15", None),  # rien depuis la veille
    ("2026-12-16", 4),
    ("2026-12-23", None),  # celui du 22 a rapporté 551 points
])
def test_batman_repris_en_boucle(arr, matin, fois):
    controle = alertes.etat._ts(f"{matin}T06:00:00Z")
    ages = [(controle - alertes.etat._ts(f"{quand}:00Z"), note, definition) for quand, note, definition in BATMAN]
    arr.titre = "Batman: Knightfall Part 2"
    arr.historique = _suite(*(a for a in ages if a[0] > 0))[::-1]  # l'ordre de l'historique ne compte pas
    lignes = alertes._imports(arr("radarr"), MAINTENANT - J, MAINTENANT)
    assert lignes == ([f"repris en boucle : Batman: Knightfall Part 2 : remplacé {fois} fois en 14 jours, sans gain"] if fois else [])


@pytest.mark.parametrize("suite", [
    [(29 * H, 100, 1080), (25 * H, 23100, 1080), (2 * H, 23650, 1080)],                              # Hunger Games, le jour de sa sortie
    [(25 * H, 80, 1080), (3 * H, 631, 1080), (2 * H, 2080, 1080)],                                   # Clayface : VO, VOSTFR, VF
    [(45 * H, 80, 1080), (42 * H, 2151, 1080), (12 * H, 2171, 2160), (11 * H, 2211, 2160), (H, 2231, 2160)],  # Resident Evil
    [(30 * H, 500, 720), (20 * H, 400, 1080), (2 * H, 300, 2160)],                                   # profil 4K : la définition d'abord
])
def test_un_titre_ameliore_n_est_pas_une_boucle(arr, suite):
    arr.historique = _suite(*suite)
    assert alertes._imports(arr("radarr"), MAINTENANT - J, MAINTENANT) == []


def test_une_version_qui_revient_compte_dans_la_boucle(arr):
    """Deux versions qui se remplacent l'une l'autre : trois imports, deux téléchargements."""
    arr.historique = [_import("a" * 40, il_y_a=9 * H), _import("b" * 40, il_y_a=6 * H), _import("a" * 40, il_y_a=3 * H)]
    [ligne] = alertes._imports(arr(), MAINTENANT - J, MAINTENANT)
    assert ligne == "repris en boucle : Now and Then, Here and There S01E01 : remplacé 2 fois en 14 jours, sans gain"


@pytest.mark.parametrize("imports", [
    [_import("a" * 40, il_y_a=5 * J), _import("b" * 40, il_y_a=4 * J), _import("c" * 40, il_y_a=2 * J)],  # déjà dit avant-hier
    [_import("a" * 40, il_y_a=20 * J), _import("b" * 40, il_y_a=5 * J), _import("c" * 40)],               # sur plus de 14 jours
    [_import("a" * 40, il_y_a=4 * H), _import("a" * 40, il_y_a=3 * H), _import("a" * 40)],                # un seul téléchargement
    [_import("a" * 40, 1), _import("b" * 40, 2), _import("c" * 40, 3)],                                   # trois épisodes
])
def test_pas_repris_en_boucle(arr, imports):
    arr.historique = imports
    assert alertes._imports(arr(), MAINTENANT - J, MAINTENANT) == []


# ── La file ─────────────────────────────────────────────────────────────────


def _en_file(progres=0.0, age=2 * J, actif=None, etat="en cours", detail="", eps=((1, 1),), fichier=False, fini=0, pris=None):
    """Un téléchargement de Sonarr en file ; `actif` : secondes depuis le dernier octet reçu, `pris` : depuis la prise."""
    return {"etat": etat, "detail": detail,
            "torrent": {"progress": progres, "added_on": MAINTENANT - age, "completion_on": MAINTENANT - fini if fini else -1,
                        "last_activity": MAINTENANT - (age if actif is None else actif)},
            "records": [{"episodeId": 100 * s + e, "series": {"title": "Vera"}, "added": _iso(MAINTENANT - (age if pris is None else pris)),
                         "episode": {"seasonNumber": s, "episodeNumber": e, "monitored": True, "hasFile": fichier}} for s, e in eps]}


def test_grey_s_anatomy_trop_lent():
    """Le 26 décembre : la saison 2 à 3 % après seize heures, une seule source, et des semaines devant elle."""
    f = _en_file(0.03, age=30 * H, actif=60, eps=[(2, e) for e in range(1, 23)])
    [ligne] = alertes._retards({"sonarr": {"a": f}}, MAINTENANT)
    assert ligne == "téléchargement en retard : Vera S02 (22 épisodes) : 3 % depuis le 2026-12-30, encore 40 jours à ce rythme"


def test_vera_ses_deux_versions_arretees():
    files = {"sonarr": {"a": _en_file(0.72, age=3 * J, actif=2 * J, eps=[(14, 2)]), "b": _en_file(0, age=50 * H, eps=[(14, 2)])}}
    assert alertes._retards(files, MAINTENANT) == [
        "téléchargement en retard : Vera S14E02 : 72 %, rien reçu depuis le 2026-12-29 ; 0 %, rien reçu depuis le 2026-12-29"]


def test_retard_d_un_film():
    film = {**_en_file(0, age=3 * J), "records": [{"movieId": 7, "movie": {"title": "Cure", "monitored": True, "hasFile": False}}]}
    assert alertes._retards({"radarr": {"a": film}}, MAINTENANT) == [
        "téléchargement en retard : Cure : 0 %, rien reçu depuis le 2026-12-28"]


@pytest.mark.parametrize("en_file", [
    {"a": _en_file(0, age=20 * H)},                                                    # une prise du jour
    {"a": _en_file(0.6, age=30 * H, actif=60)},                                        # finie demain à ce rythme
    {"a": _en_file(0, age=3 * J), "b": _en_file(0.9, age=30 * H, actif=60)},           # une autre version arrive
    {"a": _en_file(0, age=3 * J), "b": _en_file(0, age=2 * H)},                        # une course vient de partir
    {"a": _en_file(0, age=3 * J), "b": _en_file(1, etat="fini", fini=H)},              # l'autre version s'importe
    {"a": _en_file(0, age=3 * J, fichier=True)},                                       # un simple upgrade
    {"a": _en_file(0, age=15 * J), "b": _en_file(0, age=2 * J)},                       # dit pendant 14 jours : /etat le montre
])
def test_pas_de_retard(en_file):
    assert alertes._retards({"sonarr": en_file}, MAINTENANT) == []


@pytest.mark.parametrize("etat,detail,fini,suite", [
    ("bloqué", "Episode has a TBA title", 5 * H, " (Episode has a TBA title)"),
    ("fini", "", 5 * H, ""),
    ("bloqué", "Episode has a TBA title", 2 * H, None),  # l'assistant n'a pas encore eu ses trois passages
])
def test_import_coince(etat, detail, fini, suite):
    """Quel que soit son objet : ici un upgrade."""
    lignes = alertes._retards({"sonarr": {"a": _en_file(1, etat=etat, detail=detail, fini=fini, fichier=True)}}, MAINTENANT)
    assert lignes == ([] if suite is None else
                      [f"import coincé : Vera S01E01 : fini le 2026-12-31, toujours pas importé{suite}"])


def test_une_release_deja_la_reprise_a_l_instant_n_est_pas_coincee():
    f = _en_file(1, age=40 * J, etat="fini", fini=39 * J, pris=60)
    assert alertes._retards({"sonarr": {"a": f}}, MAINTENANT) == []


# ── Les services et le disque ───────────────────────────────────────────────


def test_indexeurs_en_panne(monkeypatch):
    """1337x et RuTracker depuis le 22 décembre. Un indexeur désactivé, en panne depuis peu, ou qui répond par moments ne dit rien."""
    reussites = {1: MAINTENANT - 9 * J, 2: None, 3: MAINTENANT - H, 4: None, 5: None}
    pannes = {1: 9 * J, 2: 33 * J, 3: 9 * J, 4: 9 * J, 5: 5 * H}

    def get(url, params=None, headers=None, timeout=None):
        assert headers == {"X-Api-Key": "cle"}
        route = url.split("/api/v1/")[1]
        if route == "indexer":
            return Rep([{"id": i, "name": f"indexeur {i}", "enable": i != 4} for i in pannes])
        if route == "indexerstatus":
            return Rep([{"id": 90 + i, "indexerId": i, "initialFailure": _iso(MAINTENANT - d)} for i, d in pannes.items()])
        quand = reussites[params["indexerIds"]]
        return Rep({"records": [{"date": _iso(quand), "successful": True}] if quand else []})

    monkeypatch.setattr(app, "PROWLARR_URL", "http://prowlarr")
    monkeypatch.setattr(app, "PROWLARR_API_KEY", "cle")
    monkeypatch.setattr(requests, "get", get)
    assert alertes._indexeurs(MAINTENANT) == ["indexeur en panne : indexeur 1 : aucune réponse depuis le 2026-12-22",
                                              "indexeur en panne : indexeur 2 : aucune réponse depuis le 2026-11-28"]


def test_yona_absente_de_jellyfin(tmp_path, monkeypatch):
    """L'index ne connaît Yona sous aucun de ses noms ; Vera est connue par son autre nom, et le reste n'est plus là."""
    media, telechargements = tmp_path / "Media", tmp_path / "Multimedia"
    lignes = []
    for i, (serie, item) in enumerate((("Yona of the Dawn", None), ("Vera", "id-vera"), ("Supprimée", None)), 1):
        dossier = media / "Séries" / serie / "Season 01"
        dossier.mkdir(parents=True)
        chemin = dossier / "E01.mkv"
        if serie != "Supprimée":
            chemin.write_text(serie)
        lignes += [(i, str(chemin), None), (i, str(telechargements / f"{serie}.mkv"), item)]
    with app.get_db() as conn:
        conn.execute("DELETE FROM files")
        conn.executemany("INSERT INTO files (inode, path, jellyfin_item_id) VALUES (?, ?, ?)", lignes)
    monkeypatch.setattr(app, "_SYNC_MEDIA_ROOT", str(media))
    try:
        assert alertes._absents_de_jellyfin(time.time() + H) == []  # importée il y a une heure : l'analyse n'est pas passée
        assert alertes._absents_de_jellyfin(time.time() + 2 * J) == [
            "absent de Jellyfin : Séries/Yona of the Dawn : 1 vidéo(s) en place depuis plus d'un jour"]
    finally:
        with app.get_db() as conn:
            conn.execute("DELETE FROM files")


@pytest.mark.parametrize("libre,sante,attendu", [
    (3.2e12, "ONLINE\n", []),
    (1.2e12, "ONLINE\n", ["disque : 1,20 To libres sur /data/Media, sous le seuil de 1,50 To"]),
    (3.2e12, "DEGRADED\n", ["disque : la grappe data est DEGRADED"]),
])
def test_disque(tmp_path, monkeypatch, libre, sante, attendu):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "state").write_text(sante)
    monkeypatch.setattr(alertes.shutil, "disk_usage", lambda _: type("Place", (), {"free": libre}))
    monkeypatch.setattr(alertes.glob, "glob", lambda _: [str(tmp_path / "data" / "state")])
    assert alertes._disque() == attendu


# ── Le contrôle du jour ─────────────────────────────────────────────────────


@pytest.fixture
def services(monkeypatch, tmp_path):
    """Tous les contrôles répondent, sans rien trouver ; chaque test en change un."""
    monkeypatch.setattr(app, "qbit_session", lambda: contextlib.nullcontext("session"))
    monkeypatch.setattr(app, "qbit_get_torrents", lambda s: [])
    monkeypatch.setattr(alertes.etat, "_arrs", lambda: iter([("sonarr", "http://s", "k"), ("radarr", "http://r", "k")]))
    monkeypatch.setattr(alertes.etat, "_files", lambda maintenant, torrents: {})
    monkeypatch.setattr(alertes, "FICHIER", str(tmp_path / "alertes.json"))
    vus = {}
    monkeypatch.setattr(alertes, "_imports", lambda arr, depuis, maintenant: vus.setdefault(arr.nom, []).append(depuis) or [])
    monkeypatch.setattr(alertes, "_disque", lambda: [])
    for nom in ("PROWLARR_URL", "JELLYFIN_URL"):
        monkeypatch.setattr(app, nom, "")
    return vus


def test_un_service_muet_est_une_alerte_et_n_arrete_pas_les_autres(services, monkeypatch):
    def imports(arr, depuis, maintenant):
        if arr.nom == "sonarr":
            raise requests.ConnectionError("Max retries exceeded, apikey=" + "0123456789abcdef" * 2)
        return ["repris en boucle : Cure : remplacé 2 fois en 14 jours, sans gain"]

    monkeypatch.setattr(alertes, "_imports", imports)
    lignes, vus = alertes.controler(MAINTENANT, {"sonarr": 5.0, "radarr": 5.0})
    assert lignes[0].startswith("contrôle impossible : imports, sonarr (ConnectionError : ") and "0123456789abcdef" not in lignes[0]
    assert lignes[1:] == ["repris en boucle : Cure : remplacé 2 fois en 14 jours, sans gain"]
    assert vus == {"sonarr": 5.0, "radarr": MAINTENANT}  # les imports de Sonarr seront vus au prochain contrôle


def test_qbittorrent_muet_une_seule_alerte(services, monkeypatch):
    monkeypatch.setattr(app, "qbit_get_torrents", lambda s: 1 / 0)
    lignes, _ = alertes.controler(MAINTENANT, {})
    assert len(lignes) == 1 and lignes[0].startswith("contrôle impossible : qBittorrent (")


def test_un_controle_bavard_est_resume(services, monkeypatch):
    """Dix lignes par sorte d'alerte, pas par contrôle : une anomalie en nombre n'en cache pas une autre."""
    monkeypatch.setattr(alertes, "_disque", lambda: [f"absent de Jellyfin : Séries/{i} : 1 vidéo(s)" for i in range(25)]
                        + ["disque : la grappe data est DEGRADED"])
    lignes, _ = alertes.controler(MAINTENANT, {})
    assert len(lignes) == 12
    assert lignes[10:] == ["absent de Jellyfin : et 15 autre(s)", "disque : la grappe data est DEGRADED"]


def test_passage_ecrit_les_alertes_puis_repart_de_la(services, monkeypatch, tmp_path):
    monkeypatch.setattr(alertes, "_disque", lambda: ["disque : la grappe data est DEGRADED"])
    fichiers = logs._ParJour(str(tmp_path / "logs"), 365)
    app.log.addHandler(fichiers)
    niveau = app.log.level
    app.log.setLevel(logging.INFO)
    try:
        alertes.passage(MAINTENANT)
        alertes.passage(MAINTENANT + J)
    finally:
        app.log.removeHandler(fichiers)
        app.log.setLevel(niveau)
    [nom] = os.listdir(tmp_path / "logs")
    lignes = (tmp_path / "logs" / nom).read_text(encoding="utf-8").splitlines()
    # Une anomalie qui dure est redite à chaque contrôle, et chaque contrôle laisse sa trace.
    assert [bool(re.match(r"ALERTE \d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ disque : la grappe data est DEGRADED$", x)) for x in lignes] \
        == [True, False, True, False]
    assert " INFO Contrôle quotidien : 1 alerte(s), en 0 s" in lignes[1]
    assert services["sonarr"] == [MAINTENANT - J, MAINTENANT]
    with open(alertes.FICHIER, encoding="utf-8") as f:
        assert json.load(f) == {"at": MAINTENANT + J, "imports": {"sonarr": MAINTENANT + J, "radarr": MAINTENANT + J}}


def test_une_fois_par_jour():
    six_heures = time.mktime((2026, 12, 31, 6, 0, 0, 0, 0, -1))
    assert not alertes._a_faire(six_heures - 60, six_heures - 20 * H)       # trop tôt
    assert alertes._a_faire(six_heures + 60, six_heures - 20 * H)
    assert not alertes._a_faire(six_heures + 10 * H, six_heures + 60)       # déjà fait aujourd'hui
    assert alertes._a_faire(six_heures + 10 * H, six_heures - 3 * J)        # service arrêté ces derniers jours : rattrapé
    assert alertes._a_faire(six_heures + 10 * H, 0)                         # tout premier contrôle
