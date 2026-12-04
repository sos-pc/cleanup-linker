"""
Règles 2 et 4, lecture propre : les vieux OAV et rips de DVD que les *arr ne savent pas lire, demandés le
2 décembre 2026 — Sword for Truth (Radarr 732), Blood Reign (Sonarr 505), Ninja Resurrection (508), Hakkenden
(506) — et les deux Rurouni Kenshin, que Sonarr confond. Faux Sonarr, Radarr, Prowlarr et qBittorrent ; vraie base.
"""
import json
import logging
import re
import sqlite3
import time
from contextlib import contextmanager

import pytest
from faux import FauxQbit, faux_arr

import app


def il_y_a(secondes: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - secondes))


def journal():
    with app.get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT download_id, decision, dry_run, details FROM assist_log ORDER BY id")]


def remplacements():
    with app.get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT series_id, season, stage, episodes, files FROM pack_replace")]


# ── Règle 2 : un téléchargement que l'*arr ne sait pas lire ──────────────────

DL = "e" * 40
# Les noms relevés le 4 décembre 2026 : le torrent, sa vidéo, et la release prise par Radarr.
NOM_SWORD = "Sword for Truth [480p-AAC-Dual Audio]"
VIDEO_SWORD = "Sword for Truth [480p-AAC-Dual Audio][9AB34DBD]  [MCR].mkv"
RELEASE_SWORD = "Sword for Truth 1990 [480p-AAC-Dual Audio]"


@pytest.fixture
def sword(monkeypatch, tmp_path):
    """Sword for Truth dans Radarr : le torrent porte un nom sans année, que Radarr ne lit pas."""
    notes = {"post": []}
    video = tmp_path / VIDEO_SWORD
    video.write_bytes(b"0" * 1024)

    def parse(kwargs):
        titre = kwargs["params"]["title"]
        if titre.startswith("Sword for Truth 1990"):
            return {"movie": {"id": 732, "title": "Sword for Truth", "year": 1990},
                    "parsedMovieInfo": {"quality": {"quality": {"id": 1, "name": "SDTV"}}}, "customFormatScore": 0}
        return {}

    routes = {
        ("GET", "movie/732"): {"id": 732, "title": "Sword for Truth", "year": 1990, "qualityProfileId": 1,
                               "alternateTitles": [], "path": str(tmp_path / "Sword for Truth (1990)")},
        ("GET", "history"): {"records": [{"eventType": "grabbed", "sourceTitle": RELEASE_SWORD, "date": il_y_a(3600),
                                          "movieId": 732}]},
        ("GET", "parse"): parse,
        ("GET", "moviefile"): [],
        ("GET", "qualityprofile/1"): {"items": []},
    }
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, []))
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: notes["post"].append((action, data)))
    monkeypatch.setattr(app, "_suspects", lambda dl: [])
    monkeypatch.setattr(app, "_torrent_videos", lambda t: [str(video)])
    monkeypatch.setattr(app, "scan_video_files", lambda dossier: {})
    monkeypatch.setattr(app, "SEERR_URL", "")
    monkeypatch.setattr(app, "IMPORT_ASSIST_NOM_DRY_RUN", False)
    return notes


def lancer_sword(messages):
    t = {"hash": DL, "name": NOM_SWORD, "progress": 1, "category": "USERS films", "save_path": "/tmp"}
    records = [{"id": 1, "downloadId": DL.upper(), "movieId": 732, "title": NOM_SWORD, "downloadClient": "USERS films",
                "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning",
                "statusMessages": [{"title": NOM_SWORD, "messages": messages}]}]
    ctx = {"torrents": {DL: t}, "categories": {}, "dry_run": False, "apercu": False, "ecartees": {}}
    return app._assist_download("radarr", "http://radarr.invalid", "cle", DL, records, [], {}, ctx)


def test_illisible_en_simulation_par_defaut(sword):
    assert app.IMPORT_ASSIST_ILLISIBLE_DRY_RUN  # le réglage par défaut
    verdict, nouveau = lancer_sword(["Unable to parse file"])
    assert verdict["decision"] == "rename" and nouveau
    assert verdict["release"] == RELEASE_SWORD
    assert "ne lit pas le nom du téléchargement" in verdict["reason"]
    assert sword["post"] == []
    assert [(j["decision"], j["dry_run"]) for j in journal()] == [("rename", 1)]


def test_illisible_renomme_quand_il_agit(sword, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_ILLISIBLE_DRY_RUN", False)
    verdict, _ = lancer_sword(["Unable to parse file"])
    assert verdict["decision"] == "rename"
    assert sword["post"] == [("rename", {"hash": DL, "name": RELEASE_SWORD})]
    assert [(j["decision"], j["dry_run"]) for j in journal()] == [("rename", 0)]


def test_un_autre_motif_n_est_pas_un_telechargement_illisible(sword, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_ILLISIBLE_DRY_RUN", False)
    verdict, _ = lancer_sword(["Unable to parse file", "No audio tracks detected"])
    assert verdict["decision"] == "ignored"
    assert sword["post"] == []


@pytest.mark.parametrize("messages,attendu", [
    (["Unable to parse file"], True),
    (["Unable to parse file", "unable to parse file"], True),
    (["Unable to parse file", "Not an upgrade for existing movie file"], False),
    ([], False),
])
def test_unparsable(messages, attendu):
    assert app._unparsable([{"statusMessages": [{"title": "x", "messages": messages}]}]) is attendu


def test_les_modes_disent_les_deux_simulations(monkeypatch):
    for nom in ("SONARR_URL", "SONARR_API_KEY", "PROWLARR_URL", "PROWLARR_API_KEY"):
        monkeypatch.setattr(app, nom, "tests")
    modes = app._assist_modes()
    assert "téléchargement illisible" in modes and "lecture propre" in modes


# ── Lecture propre : le nom d'une vidéo ──────────────────────────────────────

@pytest.mark.parametrize("nom,attendu", [
    ("Hakkenden 08.avi", (None, 8)),
    ("[Fansubber]_Ninja_Resurrection_-_01_[7FEC8F14].mkv", (None, 1)),
    ("[Kuraze] Blood Reign - Curse of the Yoma 02 (DVD 702x480 H264 Hi10p AC3) [4F8E8D7A].mkv", (None, 2)),
    ("Show - 03v2 [720p].mkv", (None, 3)),
    ("[Group] Show [04] [DVD].mkv", (None, 4)),
    ("Show OAV 2.mkv", (None, 2)),
    ("Hakkenden E13 of 13 [RUS, JAP].avi", (None, 13)),
    ("Show 05 of 13.avi", (None, 5)),
    ("Rurouni Kenshin S01E05 Title.mkv", (1, 5)),
    ("Show 2x07.mkv", (2, 7)),
    ("[Kuraze] Blood Reign - Curse of the Yoma Trailer (DVD 704x480 H264 Hi10p AC3) [8C2C43B2].mkv", None),
    ("Show NCOP1.mkv", None),
    ("Show 01 02.mkv", None),
    ("Show 1990 1080p x264 5.1.mkv", None),
    ("Hakkenden/VIDEO_TS/VTS_01_1.VOB", None),
    ("Hakkenden disc 1.iso", None),
])
def test_lecture_nom(nom, attendu):
    lu = app._lecture_nom(nom)
    assert (lu[:2] if lu else None) == attendu and not (lu and lu.seul)


# ── Lecture propre : les pièges, cherchés le 4 décembre 2026 ─────────────────

@pytest.mark.parametrize("nom,titres,attendu", [
    # Le nombre d'un titre n'est pas un numéro d'épisode : sans le titre, « Golgo 13 - The Professional »
    # était l'épisode 13, « Macross 7 Encore » l'épisode 7, et « Golgo 13 - 05 » n'était rien.
    ("Golgo 13 - The Professional.mkv", ["Golgo 13"], None),
    ("Golgo 13 - 05 [DVD].mkv", ["Golgo 13"], (None, 5)),
    ("[Group] Golgo 13 - 13.mkv", ["Golgo 13"], (None, 13)),
    ("Golgo XIII - 05.mkv", ["Golgo 13"], (None, 5)),
    ("Macross 7 Encore.mkv", ["Macross 7"], None),
    ("Mobile Suit Gundam 00 - 05.mkv", ["Mobile Suit Gundam 00"], (None, 5)),
    ("[Kuraze] Blood Reign - Curse of the Yoma 02 (DVD) [4F8E8D7A].mkv", ["Blood Reign: Curse of the Yoma"], (None, 2)),
    # Une marque et un autre nombre : deux numéros, rien de sûr (c'était l'OAV 2).
    ("Hakkenden OVA 2 - 05.avi", [], None),
    ("Episode 05 - Part 2.avi", [], None),
    ("Hakkenden E13 of 13.avi", [], (None, 13)),
    # Un numéro à décimale est un récapitulatif ou un spécial : Nana « Ep11.5 » est S00E01, pas l'épisode 11
    # (relevé dans la bibliothèque par l'essai à blanc du 4 décembre 2026).
    ("Nana.Ep11.5.MULTi.DVDRip.x264-NEGI3737.mkv", [], None),
    ("Show.S01E11.5.mkv", [], None),
    ("Show 1x11.5.mkv", [], None),
    ("Show - 06.5 [1080p].mkv", [], None),
    ("Show Ep11,5.mkv", [], None),
    ("Show.S01E11.1080p.WEB.mkv", [], (1, 11)),
    ("Show.E11.1080p.mkv", [], (None, 11)),
    ("Show - 11.v2.mkv", [], (None, 11)),
])
def test_lecture_nom_piegee(nom, titres, attendu):
    lu = app._lecture_nom(nom, titres)
    assert (lu[:2] if lu else None) == attendu


@pytest.mark.parametrize("zone,attendu", [
    ("Ninja Resurrection - ", "serie"),
    ("[BBF] Makai Tenshou - Ninja Resurrection OAV ", "serie"),
    ("[Fosky_Fansub][Ninja_Resurrection][DVDrip]", "serie"),  # le titre entre crochets compte
    ("Hakkenden ", "serie"),  # une partie du titre
    ("Ninja Scroll - The Series - ", "autre"),
    ("Ninja ", "serie"),
    ("[Fansubber] Episode ", ""),  # ni le groupe ni la marque ne font un titre
    ("", ""),
])
def test_lecture_zone(zone, attendu):
    assert app._lecture_zone(zone, ["Ninja Resurrection", "The Hakkenden: Legend of the Dog Warriors"]) == attendu


def test_un_chiffre_seul_ne_vaut_qu_avec_le_1_et_le_2():
    """« Youma 2 » seul, ou la trilogie « Youma », « Youma 2 », « Youma 3 » : des films, pas les épisodes 2 et 3."""
    serie = serie_de(13)
    assert app._lecture_nom("Youma 2.avi").seul and not app._lecture_nom("Youma OAV 2.avi").seul
    lus, _ = app._lecture_propre(["Youma 2.avi"], serie, 1, False, {})
    assert lus == {"Youma 2.avi": set()}
    lus, _ = app._lecture_propre(["Youma.mkv", "Youma 2.mkv", "Youma 3.mkv"], serie, 1, False, {})
    assert set().union(*lus.values()) == set()
    # Numérotées à partir de 1, ce sont des épisodes.
    lus, _ = app._lecture_propre([f"Youma {n}.avi" for n in range(1, 14)], serie, 1, False, {})
    assert lus["Youma 2.avi"] == {102} and lus["Youma 13.avi"] == {113}


def test_un_pack_de_deux_series_ne_prend_que_la_sienne():
    """Ninja Scroll, un film plus gros, ne passe plus pour l'OAV 1 de Ninja Resurrection."""
    noms = ["Ninja Scroll - 01.mkv", "Ninja Resurrection - 01.mkv", "Ninja Resurrection - 02.mkv"]
    tailles = {"Ninja Scroll - 01.mkv": 1500, "Ninja Resurrection - 01.mkv": 700, "Ninja Resurrection - 02.mkv": 700}
    lus, porte = app._lecture_propre(noms, serie_de(2), 1, False, tailles, ["Ninja Resurrection"])
    assert lus == {"Ninja Scroll - 01.mkv": set(), "Ninja Resurrection - 01.mkv": {101},
                   "Ninja Resurrection - 02.mkv": {102}}
    assert porte
    # Une partie du titre reste la série.
    noms = ["Hakkenden 01.avi", "The Hakkenden - Legend of the Dog Warriors 02.avi"]
    lus, _ = app._lecture_propre(noms, serie_de(2), 1, False, {}, ["The Hakkenden: Legend of the Dog Warriors"])
    assert lus == {noms[0]: {101}, noms[1]: {102}}
    # Sans vidéo au titre de la série, rien n'est écarté : « Youma » est un autre nom de Blood Reign.
    lus, porte = app._lecture_propre(["Youma 01.avi", "Youma 02.avi"], serie_de(2), 1, False, {},
                                     ["Blood Reign: Curse of the Yoma"])
    assert lus == {"Youma 01.avi": {101}, "Youma 02.avi": {102}} and not porte


def test_une_video_que_sonarr_lit_sous_un_autre_titre_n_est_pas_prise(monkeypatch):
    """Sonarr numérote « Ninja Scroll S01E01 » sans connaître la série : dans ce pack, elle est d'une autre."""
    serie = serie_de(2)

    def parse(kwargs):
        if kwargs["params"]["title"].startswith("Ninja Scroll"):
            return {"parsedEpisodeInfo": {"seriesTitle": "Ninja Scroll", "seasonNumber": 1, "episodeNumbers": [1]}}
        return {}

    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "parse"): parse, ("GET", "episode"): serie}, []))
    noms = ["Ninja Scroll S01E01.mkv", "Ninja Resurrection - 01.mkv", "Ninja Resurrection - 02.mkv"]
    assert app._pack_file_episodes("u", "k", 508, 1, serie, noms)[noms[0]] == {101}  # hors lecture propre, inchangé
    avec = app._pack_file_episodes("u", "k", 508, 1, serie, noms, propre=True, titres=["Ninja Resurrection"])
    assert avec == {noms[0]: set(), noms[1]: {101}, noms[2]: {102}}


def test_episodes_lus_le_chemin_le_plus_long():
    lus = {"Ninja 01.mkv": [1], "EN/Ninja 01.mkv": [2]}
    assert app._episodes_lus("/data/Racine/EN/Ninja 01.mkv", lus) == [2]
    assert app._episodes_lus("/data/Racine/Ninja 01.mkv", lus) == [1]
    assert app._episodes_lus("/data/Racine/FR/Ninja 03.mkv", lus) == []


def serie_de(*saisons, absolus=False):
    """Épisodes d'une série, saison par saison : l'identifiant de S02E03 est 203."""
    sortie, n = [], 0
    for s, nombre in enumerate(saisons, 1):
        for e in range(1, nombre + 1):
            n += 1
            sortie.append({"id": s * 100 + e, "seasonNumber": s, "episodeNumber": e,
                           "absoluteEpisodeNumber": n if absolus else None})
    return sortie


def test_une_saison_seule_se_lit_par_numero():
    noms = [f"Hakkenden {n:02d}.avi" for n in range(1, 14)]
    lus, _ = app._lecture_propre(noms, serie_de(13), 1, False, {})
    assert {nom: sorted(eps) for nom, eps in lus.items()} == {f"Hakkenden {n:02d}.avi": [100 + n] for n in range(1, 14)}


def test_deux_versions_d_un_episode_la_plus_grande_seule():
    """Le pack de Ninja Resurrection a trois versions de chaque OAV : la plus complète, multiDub, est la plus grande."""
    noms = ["Ninja 01 [multiDub].mkv", "Ninja 01 [EN].mkv", "Ninja 02 [multiDub].mkv", "Ninja 02 [EN].mkv"]
    tailles = {"Ninja 01 [multiDub].mkv": 900, "Ninja 01 [EN].mkv": 500, "Ninja 02 [multiDub].mkv": 900,
               "Ninja 02 [EN].mkv": 500}
    lus, _ = app._lecture_propre(noms, serie_de(2), 1, False, tailles)
    assert lus == {"Ninja 01 [multiDub].mkv": {101}, "Ninja 01 [EN].mkv": set(),
                   "Ninja 02 [multiDub].mkv": {102}, "Ninja 02 [EN].mkv": set()}


def test_plusieurs_saisons_numerotees_de_1_a_n_seulement():
    """Une saison 2 numérotée de 1 à 6 se lirait comme la saison 1 : sans les 13 numéros, rien n'est lu."""
    serie = serie_de(7, 6)
    lus, _ = app._lecture_propre([f"Show {n:02d}.mkv" for n in range(1, 8)], serie, 1, True, {})
    assert set().union(*lus.values()) == set()
    toute, _ = app._lecture_propre([f"Show {n:02d}.mkv" for n in range(1, 14)], serie, 1, True, {})
    assert toute["Show 08.mkv"] == {201} and toute["Show 13.mkv"] == {206}
    seule, _ = app._lecture_propre([f"Show {n:02d}.mkv" for n in range(1, 14)], serie, 1, False, {})
    assert set().union(*seule.values()) == {101, 102, 103, 104, 105, 106, 107}


def test_le_numero_absolu_de_la_serie_fait_foi():
    serie = serie_de(2, 2, absolus=True)
    lus, _ = app._lecture_propre([f"Show {n:02d}.mkv" for n in range(1, 5)] + ["Show S02E01.mkv"], serie, 2, False, {})
    assert lus["Show 03.mkv"] == {201} and lus["Show 04.mkv"] == {202}
    assert lus["Show S02E01.mkv"] == set()  # déjà lu sous son numéro absolu : un seul fichier par épisode


def test_un_numero_absolu_ne_se_lit_que_la_ou_tvdb_suit_le_rang():
    """
    Nana : TVDB compte les récapitulatifs, « 11.5 » est l'absolu 12 et S01E20 l'absolu 21. Une release qui les nomme
    « Ep11.5 » numérote ses épisodes autrement : « Ep20 » se lisait S01E19 (essai à blanc du 4 décembre 2026).
    Jusqu'à l'épisode 11, les deux numérotations désignent le même épisode : il se lit. Au-delà, rien, sauf « S01E20 ».
    """
    serie = serie_de(25, absolus=True)
    for e in serie:
        if e["episodeNumber"] >= 12:
            e["absoluteEpisodeNumber"] += 1
    serie.append({"id": 1, "seasonNumber": 0, "episodeNumber": 1, "absoluteEpisodeNumber": 12})
    lus, _ = app._lecture_propre([f"Nana.Ep{n:02d}.mkv" for n in range(1, 26)], serie, 1, False, {})
    assert {nom for nom, eps in lus.items() if eps} == {f"Nana.Ep{n:02d}.mkv" for n in range(1, 12)}
    assert lus["Nana.Ep11.mkv"] == {111} and lus["Nana.Ep12.mkv"] == set() and lus["Nana.Ep20.mkv"] == set()
    lus, _ = app._lecture_propre(["Nana.S01E20.mkv"], serie, 1, False, {})
    assert lus == {"Nana.S01E20.mkv": {120}}
    # Une suite que TVDB numérote après la série d'origine (absolu 27 pour S01E01) : rien n'est sûr.
    serie = serie_de(2, absolus=True)
    for e in serie:
        e["absoluteEpisodeNumber"] += 26
    lus, _ = app._lecture_propre(["Suite 01.mkv", "Suite 02.mkv"], serie, 1, False, {})
    assert set().union(*lus.values()) == set()
    # Un numéro absolu manquant ne gêne pas, tant que les autres suivent le rang.
    serie = serie_de(3, absolus=True)
    serie[2]["absoluteEpisodeNumber"] = None
    lus, _ = app._lecture_propre(["Show 01.mkv", "Show 02.mkv", "Show 03.mkv"], serie, 1, False, {})
    assert lus == {"Show 01.mkv": {101}, "Show 02.mkv": {102}, "Show 03.mkv": {103}}


# ── Lecture propre : deux séries du même nom (Rurouni Kenshin, 1996 et 2023) ─

KENSHIN_1996 = [{"id": 5071, "seasonNumber": 1, "episodeNumber": 1, "title": "The Handsome Swordsman of Legend"},
                {"id": 5072, "seasonNumber": 1, "episodeNumber": 2, "title": "The Black Kat Burglar"}]
KENSHIN_2023 = [{"id": 3331, "seasonNumber": 1, "episodeNumber": 1, "title": "Kenshin Himura"},
                {"id": 3332, "seasonNumber": 1, "episodeNumber": 2, "title": "The Sword of Vows"}]


def test_kenshin_le_titre_de_l_episode_departage(monkeypatch):
    """Sonarr range les vidéos de la série de 1996 sous le remake de 2023 : le titre exact de l'épisode les rend."""
    def parse(kwargs):
        m = re.search(r"S01E(\d\d)", kwargs["params"]["title"])
        n = int(m.group(1))
        return {"series": {"id": 333}, "episodes": [KENSHIN_2023[n - 1]],
                "parsedEpisodeInfo": {"seriesTitle": "Rurouni Kenshin", "seasonNumber": 1, "episodeNumbers": [n]}}

    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "parse"): parse}, []))
    noms = ["[hchcsen] Rurouni Kenshin S01E01 Handsome Swordsman of Legend [BD 1080p].mkv",
            "[hchcsen] Rurouni Kenshin S01E02 The Black Kat Burglar [BD 1080p].mkv",
            "Rurouni Kenshin 2023 S01E02 The Sword of Vows 1080p.mkv"]
    sans = app._pack_file_episodes("u", "k", 507, 1, KENSHIN_1996, noms)
    assert set().union(*sans.values()) == set()  # 0 épisode sur 27, le 3 décembre 2026
    avec = app._pack_file_episodes("u", "k", 507, 1, KENSHIN_1996, noms, propre=True)
    assert [avec[n] for n in noms] == [{5071}, {5072}, set()]


def test_la_lecture_propre_ne_contredit_pas_sonarr(monkeypatch):
    """« Show - 02 » que Sonarr range en S02E01 (numérotation de scène) n'est pas relu en S01E02."""
    serie = serie_de(3, 3)

    def parse(kwargs):
        n = int(re.search(r" - (\d\d)", kwargs["params"]["title"]).group(1))
        episodes = [e for e in serie if e["id"] == 201] if n == 2 else []
        return {"series": {"id": 900}, "episodes": episodes,
                "parsedEpisodeInfo": {"seriesTitle": "Show", "absoluteEpisodeNumbers": [n]}}

    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "parse"): parse, ("GET", "episode"): serie}, []))
    noms = [f"Show - {n:02d}.mkv" for n in range(1, 7)]
    lus = app._pack_file_episodes("u", "k", 900, 1, [e for e in serie if e["seasonNumber"] == 1], noms, propre=True)
    assert lus["Show - 02.mkv"] == set() and 102 not in set().union(*lus.values())
    # Les autres ne vont plus de 1 à 6 : leur numérotation n'est plus sûre, rien n'est lu.
    assert set().union(*lus.values()) == set()


# ── Lecture propre : le nom d'une release ────────────────────────────────────

def test_identite_apres_un_prefixe_de_fansubber():
    nom = "[Fansubber]  S01 [1998] [Dub-ES/EN/FR] Ninja Resurrection ~ Demonic Resurrection [DVD 480p]"
    lu, reste, prefixe = app._pack_identite(nom, ["Ninja Resurrection"], 1998)
    assert lu == "Ninja Resurrection" and reste == "Ninja Resurrection ~ Demonic Resurrection [DVD 480p]"
    assert prefixe == ["[Fansubber]", "S01", "[1998]", "[Dub-ES/EN/FR]"]
    assert app._pack_identite(nom.replace("[1998]", "[2005]"), ["Ninja Resurrection"], 1998) is None


def test_noms_refaits():
    assert app._pack_noms_refaits(
        "Hakkenden: Legend of the Dog Warriors E13 of 13 [RUS, JAP] RUS (int) [OVA] [RUS(int), JAP] [1990, DVDRip]",
        "The Hakkenden: Legend of the Dog Warriors", 1, "The Hakkenden: Legend of the Dog Warriors", []) == [
        "The Hakkenden Legend of the Dog Warriors S01 [RUS, JAP] RUS (int) [OVA] [RUS(int), JAP] [1990, DVDRip]"]
    assert app._pack_noms_refaits(
        "Ninja Resurrection ~ Demonic Resurrection [DVD 480p]", "Ninja Resurrection", 1, "Ninja Resurrection",
        ["[Fansubber]", "S01", "[1998]", "[Dub-ES/EN/FR]"]) == [
        "[Fansubber] Ninja Resurrection S01 Demonic Resurrection [DVD 480p] [Dub-ES/EN/FR]",
        "Ninja Resurrection S01 Demonic Resurrection [DVD 480p] [Dub-ES/EN/FR]"]


@pytest.mark.parametrize("categories,video", [([{"id": 5070}], True), ([{"id": 2000}], True), ([{"id": 3010}], False),
                                              ([{"id": 7000}], False), ([], False)])
def test_seuls_films_et_series(categories, video):
    """La bande originale d'un OAV, rangée en musique (3010), porte le même titre que lui."""
    assert app._pack_video({"categories": categories}) is video


# ── Saisons trouées en lecture propre : Ninja Resurrection, Blood Reign, packs de plusieurs saisons ──

CLIENTS = [{"name": "Défaut", "enable": True, "implementation": "QBittorrent", "tags": [], "priority": 1,
            "fields": [{"name": "tvCategory", "value": "USERS séries"}]}]
PROFIL = {"items": [{"quality": {"id": 2}, "allowed": True}, {"quality": {"id": 1}, "allowed": True}],
          "minFormatScore": 0, "formatItems": []}


def torrent(nom, fichiers):
    """Un .torrent de plusieurs fichiers : (chemin sous la racine, taille)."""
    return app._bencode({"info": {"name": nom, "piece length": 16384, "pieces": b"\0" * 20,
                                  "files": [{"length": taille, "path": chemin.split("/")} for chemin, taille in fichiers]}})


@pytest.fixture
def oav(monkeypatch, caplog):
    """
    Une série demandée il y a deux jours, à construire par chaque test : `serie`, `episodes`, `parse` (le parseur de
    Sonarr), `prowlarr` (requête → résultats), `torrents` (lien → .torrent), `ctx_torrents` (qBittorrent).
    """
    etat = {"serie": None, "episodes": [], "parse": lambda titre: {}, "prowlarr": {}, "torrents": {},
            "ctx_torrents": {}, "recherches": [], "ajouts": [], "autres_series": [], "file_sonarr": []}
    qb = FauxQbit()
    etat["qbit"] = qb

    def series(kwargs):
        if (kwargs.get("params") or {}).get("tvdbId"):
            return [dict(etat["serie"], added=il_y_a(2 * 86400))]
        return [etat["serie"]] + etat["autres_series"]

    routes = {
        ("GET", "series"): series,
        ("GET", "episode"): lambda kw: etat["episodes"],
        ("GET", "queue/details"): [],
        ("GET", "queue"): lambda kw: {"records": etat["file_sonarr"] if kw["params"]["page"] == 1 else [],
                                      "totalRecords": len(etat["file_sonarr"])},
        ("GET", "downloadclient"): CLIENTS,
        ("GET", "episodefile"): [],
        ("GET", "parse"): lambda kw: etat["parse"](kw["params"]["title"]),
        ("GET", "qualityprofile/7"): PROFIL,
        ("POST", "command"): {"id": 1},
    }
    etat["appels"] = []

    @contextmanager
    def session():
        yield qb

    for nom, valeur in {"SONARR_URL": "http://sonarr.invalid", "SONARR_API_KEY": "tests",
                        "SEERR_URL": "http://seerr.invalid", "SEERR_API_KEY": "tests",
                        "PROWLARR_URL": "http://prowlarr.invalid", "PROWLARR_API_KEY": "tests",
                        "IMPORT_ASSIST_PACK_DRY_RUN": False, "IMPORT_ASSIST_TROUS_DRY_RUN": False,
                        "IMPORT_ASSIST_LECTURE_DRY_RUN": False}.items():
        monkeypatch.setattr(app, nom, valeur)
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, etat["appels"]))
    monkeypatch.setattr(app, "_seerr_tv_requests", lambda depuis: [
        {"media": {"tvdbId": 1, "tmdbId": 1}, "createdAt": il_y_a(2 * 86400)}])
    monkeypatch.setattr(app, "_seerr_get", lambda route, **params: {})
    monkeypatch.setattr(app, "_prowlarr_search", lambda requete: etat["recherches"].append(requete)
                        or list(etat["prowlarr"].get(requete, [])))
    monkeypatch.setattr(app, "_fetch_torrent", lambda lien: etat["torrents"][lien])
    monkeypatch.setattr(app, "qbit_session", session)
    monkeypatch.setattr(app, "_qbit_add", lambda cand, categorie, ref, seulement=None: etat["ajouts"].append(
        {"title": cand["title"], "categorie": categorie, "nom": cand.get("nom"), "seulement": seulement}))
    with app.get_db() as conn:
        conn.execute("DELETE FROM pack_replace")
        conn.execute("DELETE FROM files")
    caplog.set_level(logging.INFO)
    return etat


def contexte(etat, apercu=False):
    return {"torrents": dict(etat["ctx_torrents"]), "categories": {}, "dry_run": False, "apercu": apercu,
            "ecartees": {}}


def episodes_sans_fichier(serie_id, *saisons):
    return [dict(e, id=serie_id * 10 + e["id"], monitored=True, hasFile=False, airDateUtc="1998-01-01T00:00:00Z")
            for e in serie_de(*saisons)]


# Ninja Resurrection : rien sous « Ninja Resurrection S01 », l'OAV sous son titre seul, et sa bande originale.
OVA = "[1998] Ninja Resurrection_魔界轉生 (魔界転生)_OVA"
OVA_REFAIT = "Ninja Resurrection S01 魔界轉生 (魔界転生)_OVA"
FANSUB = ["[Fansubber]_Ninja_Resurrection_-_01_[7FEC8F14].mkv", "[Fansubber]_Ninja_Resurrection_-_02_[1A2B3C4D].mkv"]
ANGLAIS = ["EN/Ninja Resurrection 01 [EN].mkv", "EN/Ninja Resurrection 02 [EN].mkv"]


def ninja(oav):
    oav["serie"] = {"id": 508, "title": "Ninja Resurrection", "year": 1998, "monitored": True, "tags": [],
                    "qualityProfileId": 7, "alternateTitles": [],
                    "seasons": [{"seasonNumber": 0, "monitored": False}, {"seasonNumber": 1, "monitored": True}]}
    oav["episodes"] = episodes_sans_fichier(508, 2)  # 5181 et 5182

    def parse(titre):
        if titre.startswith("Ninja Resurrection S01"):
            return {"series": {"id": 508}, "episodes": [], "customFormatScore": 0, "customFormats": [],
                    "parsedEpisodeInfo": {"seriesTitle": "Ninja Resurrection", "seasonNumber": 1, "fullSeason": True,
                                          "quality": {"quality": {"id": 0, "name": "Unknown"}}}}
        return {}  # ni la release, ni ses vidéos

    oav["parse"] = parse
    oav["prowlarr"] = {"Ninja Resurrection": [
        {"title": OVA, "protocol": "torrent", "downloadUrl": "http://prowlarr.invalid/ova", "seeders": 7,
         "size": 2_000_000_000, "indexer": "Nyaa", "indexerId": 1, "categories": [{"id": 5070}]},
        {"title": "Ninja Resurrection Original Soundtrack", "protocol": "torrent", "seeders": 9,
         "downloadUrl": "http://prowlarr.invalid/ost", "size": 90_000_000, "indexer": "Nyaa", "indexerId": 1,
         "categories": [{"id": 3010}]}]}
    oav["torrents"] = {"http://prowlarr.invalid/ova": torrent(OVA, [(FANSUB[0], 900), (FANSUB[1], 900),
                                                                    (ANGLAIS[0], 500), (ANGLAIS[1], 500)])}


def test_ninja_l_oav_est_pris_sous_un_nom_que_sonarr_relit(oav):
    ninja(oav)
    verdicts, nouveaux = app.run_season_holes(contexte(oav))
    assert nouveaux == 1 and verdicts[0]["decision"] == "pack-hole-fill"
    # « Titre S01 » d'abord, puis le titre seul ; la bande originale n'est jamais lue.
    assert oav["recherches"] == ["Ninja Resurrection S01", "Ninja Resurrection"]
    [ajout] = oav["ajouts"]
    assert ajout == {"title": OVA, "categorie": "USERS séries", "nom": OVA_REFAIT, "seulement": sorted(FANSUB)}
    assert "qualité inconnue de Sonarr" in verdicts[0]["reason"] and f"le nom « {OVA_REFAIT} »" in verdicts[0]["reason"]
    [r] = remplacements()
    assert (r["series_id"], r["season"], r["stage"], json.loads(r["episodes"])) == (508, 1, "vo", [5181, 5182])
    assert json.loads(r["files"]) == {FANSUB[0]: [5181], FANSUB[1]: [5182]}


def test_ninja_en_simulation_la_recherche_habituelle_decide(oav, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_LECTURE_DRY_RUN", True)
    ninja(oav)
    verdicts, _ = app.run_season_holes(contexte(oav))
    assert verdicts[0]["decision"] == "pack-hole-none"
    assert oav["ajouts"] == [] and remplacements() == []
    # Ce que la lecture propre aurait pris, journalisé à part, en simulation.
    assert [(j["decision"], j["dry_run"]) for j in journal()] == [("pack-hole-fill", 1), ("pack-hole-none", 0)]
    assert journal()[0]["details"].startswith("lecture propre : ")
    assert oav["recherches"] == ["Ninja Resurrection S01", "Ninja Resurrection"]


def test_pas_de_titre_seul_quand_la_saison_est_trouvee(oav):
    ninja(oav)
    oav["prowlarr"]["Ninja Resurrection S01"] = oav["prowlarr"].pop("Ninja Resurrection")
    app.run_season_holes(contexte(oav))
    assert oav["recherches"] == ["Ninja Resurrection S01"] and len(oav["ajouts"]) == 1


# Blood Reign : les deux épisodes de l'OAV sont déjà dans le torrent du film.
FILM = "f" * 40
DOSSIER_FILM = "[Kuraze] Blood Reign - Curse of the Yoma (DVD H264 Hi10p AC3)"
VIDEOS_FILM = ["[Kuraze] Blood Reign - Curse of the Yoma 01 (DVD 702x480 H264 Hi10p AC3) [4F8E8D7A].mkv",
               "[Kuraze] Blood Reign - Curse of the Yoma 02 (DVD 702x480 H264 Hi10p AC3) [9C1B2E0F].mkv",
               "[Kuraze] Blood Reign - Curse of the Yoma Trailer (DVD 704x480 H264 Hi10p AC3) [8C2C43B2].mkv"]


def blood_reign(oav, tmp_path, categorie="[seed] USERS films"):
    oav["serie"] = {"id": 505, "title": "Blood Reign: Curse of the Yoma", "year": 1989, "monitored": True, "tags": [],
                    "qualityProfileId": 7, "alternateTitles": [], "path": str(tmp_path / "Media" / "Blood Reign"),
                    "seasons": [{"seasonNumber": 1, "monitored": True}]}
    oav["episodes"] = episodes_sans_fichier(505, 2)  # 5151 et 5152
    oav["autres_series"] = [{"id": 999, "title": "Autre", "path": str(tmp_path / "Media" / "Autre")}]

    def parse(titre):
        m = re.search(r"S01E(\d\d)", titre)
        if m and "[Kuraze]" in titre:  # le nom du torrent, sous le titre de la série et le numéro de l'épisode
            return {"series": {"id": 505}, "languages": [{"id": 8, "name": "Japanese"}],
                    "parsedEpisodeInfo": {"seasonNumber": 1, "episodeNumbers": [int(m.group(1))], "releaseGroup": "Kuraze",
                                          "quality": {"quality": {"id": 2, "name": "DVD"},
                                                      "revision": {"version": 1, "real": 0, "isRepack": False}}}}
        return {}

    oav["parse"] = parse
    racine = tmp_path / "Downloads"
    (racine / DOSSIER_FILM).mkdir(parents=True)
    entrees = []
    for i, nom in enumerate(VIDEOS_FILM):
        (racine / DOSSIER_FILM / nom).write_bytes(b"0" * 1024)
        entrees.append({"name": f"{DOSSIER_FILM}/{nom}", "size": 400_000_000 + i, "progress": 1, "priority": 1})
    oav["qbit"].fichiers[FILM] = entrees
    oav["ctx_torrents"] = {FILM: {"hash": FILM, "name": DOSSIER_FILM, "category": categorie,
                                  "save_path": str(racine), "progress": 1}}
    return racine / DOSSIER_FILM


def imports(oav):
    return [j for m, e, p, j in oav["appels"] if (m, e) == ("POST", "command") and j["name"] == "ManualImport"]


def test_blood_reign_comble_depuis_le_disque(oav, tmp_path):
    dossier = blood_reign(oav, tmp_path)
    verdicts, _ = app.run_season_holes(contexte(oav))
    assert verdicts[0]["decision"] == "pack-hole-disk" and verdicts[0]["episodes"] == [5151, 5152]
    [commande] = imports(oav)
    assert commande["importMode"] == "copy"
    fichiers = sorted(commande["files"], key=lambda f: f["episodeIds"])
    assert [(f["path"], f["episodeIds"]) for f in fichiers] == [
        (str(dossier / VIDEOS_FILM[0]), [5151]), (str(dossier / VIDEOS_FILM[1]), [5152])]
    assert all(f["quality"]["quality"]["name"] == "DVD" and "downloadId" not in f and f["seriesId"] == 505
               for f in fichiers)
    # Rien à chercher : tout était déjà là.
    assert oav["recherches"] == [] and oav["ajouts"] == []
    assert [(j["decision"], j["dry_run"]) for j in journal()] == [("pack-hole-disk", 0)]


def test_blood_reign_en_simulation_rien_n_est_importe(oav, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_LECTURE_DRY_RUN", True)
    blood_reign(oav, tmp_path)
    verdicts, _ = app.run_season_holes(contexte(oav))
    assert imports(oav) == []
    # La recherche habituelle cherche tout, comme avant.
    assert verdicts[0]["decision"] == "pack-hole-none"
    assert [(j["decision"], j["dry_run"]) for j in journal()] == [("pack-hole-disk", 1), ("pack-hole-none", 0)]


def test_une_video_deja_rangee_sous_une_autre_serie_n_est_pas_prise(oav, tmp_path):
    dossier = blood_reign(oav, tmp_path)
    inode = (dossier / VIDEOS_FILM[0]).stat().st_ino
    with app.get_db() as conn:
        conn.execute("INSERT INTO files (inode, path, torrent_hash, stale) VALUES (?, ?, NULL, 0)",
                     (inode, str(tmp_path / "Media" / "Autre" / "Season 01" / "Autre S01E01.mkv")))
    app.run_season_holes(contexte(oav))
    [commande] = imports(oav)
    assert [f["episodeIds"] for f in commande["files"]] == [[5152]]


def test_la_corbeille_n_est_pas_lue(oav, tmp_path):
    blood_reign(oav, tmp_path, categorie=app.TARGET_CAT)
    app.run_season_holes(contexte(oav))
    assert imports(oav) == []


def test_un_torrent_que_sonarr_suit_encore_lui_reste(oav, tmp_path):
    """Dans la file de Sonarr, pour une autre série du même nom : elle ne l'a pas encore rangé."""
    blood_reign(oav, tmp_path)
    oav["file_sonarr"] = [{"downloadId": FILM.upper(), "seriesId": 999}]
    app.run_season_holes(contexte(oav))
    assert imports(oav) == []


def lectures_des_videos(oav):
    return [p["title"] for m, e, p, j in oav["appels"] if (m, e) == ("GET", "parse") and p["title"] in VIDEOS_FILM]


def test_un_torrent_deja_range_n_est_pas_lu(oav, tmp_path):
    """Toutes ses vidéos ont un lien sous une série de Sonarr, celle-ci comprise : ni lecture, ni import."""
    dossier = blood_reign(oav, tmp_path)
    with app.get_db() as conn:
        for i, nom in enumerate(VIDEOS_FILM):
            conn.execute("INSERT INTO files (inode, path, torrent_hash, stale) VALUES (?, ?, NULL, 0)",
                         ((dossier / nom).stat().st_ino,
                          str(tmp_path / "Media" / "Blood Reign" / "Season 01" / f"Blood Reign S01E0{i}.mkv")))
    app.run_season_holes(contexte(oav))
    assert imports(oav) == [] and lectures_des_videos(oav) == []


def test_le_disque_se_lit_une_fois_par_passage(oav, tmp_path):
    """Les lectures de Sonarr servent d'une saison à l'autre : chaque vidéo n'est lue qu'une fois."""
    blood_reign(oav, tmp_path)
    ctx = contexte(oav)
    for _ in range(2):
        trouves = app._holes_on_disk("http://sonarr.invalid", "tests", oav["serie"], 1, oav["episodes"],
                                     {5151, 5152}, [], ctx)
        assert len(trouves) == 2
    assert sorted(lectures_des_videos(oav)) == sorted(VIDEOS_FILM)


# Un pack de deux saisons : la saison 1 le trouve, la saison 2 est comblée avec elle.
MULTI = "The Hakkenden S01-S02 1990 DVDRip x264"
FICHIERS_MULTI = [f"Season {s}/The Hakkenden S0{s}E0{e}.mkv" for s in (1, 2) for e in (1, 2)]


def deux_saisons(oav):
    oav["serie"] = {"id": 600, "title": "The Hakkenden", "year": 1990, "monitored": True, "tags": [],
                    "qualityProfileId": 7, "alternateTitles": [],
                    "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]}
    oav["episodes"] = episodes_sans_fichier(600, 2, 2)  # 6101, 6102, 6201, 6202

    def parse(titre):
        info = {"seriesTitle": "The Hakkenden", "quality": {"quality": {"id": 2, "name": "DVD"}}}
        m = re.search(r"S0(\d)E0(\d)", titre)
        if m:
            s, e = int(m.group(1)), int(m.group(2))
            return {"series": {"id": 600}, "episodes": [{"id": 6000 + s * 100 + e, "seasonNumber": s}],
                    "parsedEpisodeInfo": dict(info, seasonNumber=s, episodeNumbers=[e])}
        if "S01-S02" in titre:
            return {"series": {"id": 600}, "episodes": [], "customFormatScore": 0, "customFormats": [],
                    "parsedEpisodeInfo": dict(info, seasonNumber=1, fullSeason=True, isMultiSeason=True)}
        if "S01" in titre:
            return {"series": {"id": 600}, "episodes": [], "customFormatScore": 0, "customFormats": [],
                    "parsedEpisodeInfo": dict(info, seasonNumber=1, fullSeason=True)}
        return {}

    oav["parse"] = parse
    oav["prowlarr"] = {"The Hakkenden S01": [
        {"title": MULTI, "protocol": "torrent", "downloadUrl": "http://prowlarr.invalid/multi", "seeders": 3,
         "size": 9_000_000_000, "indexer": "OldToonsWorld", "indexerId": 14, "categories": [{"id": 5070}]}]}
    oav["torrents"] = {"http://prowlarr.invalid/multi": torrent(MULTI, [(f, 700) for f in FICHIERS_MULTI])}


def test_un_pack_de_deux_saisons_comble_les_deux(oav):
    deux_saisons(oav)
    verdicts, nouveaux = app.run_season_holes(contexte(oav))
    assert nouveaux == 1 and verdicts[0]["decision"] == "pack-hole-fill"
    assert verdicts[0]["episodes"] == [6101, 6102, 6201, 6202]
    assert "avec 2 trou(s) d'autres saisons" in verdicts[0]["reason"]
    [ajout] = oav["ajouts"]
    assert ajout["nom"] == "The Hakkenden S01 1990 DVDRip x264" and ajout["seulement"] == sorted(FICHIERS_MULTI)
    [r] = remplacements()
    assert (r["season"], json.loads(r["episodes"])) == (1, [6101, 6102, 6201, 6202])
    # Tant que le pack est en route, aucune des deux saisons n'est recherchée.
    with app.get_db() as conn:
        nouveau = conn.execute("SELECT new_hash FROM pack_replace").fetchone()[0]
        conn.execute("DELETE FROM assist_log")
    ctx = contexte(oav)
    ctx["torrents"][nouveau] = {"hash": nouveau, "progress": 0.2, "category": "USERS séries", "name": MULTI}
    assert app.run_season_holes(ctx) == ([], 0)


def test_un_pack_de_deux_saisons_attend_la_lecture_propre(oav, monkeypatch):
    """En simulation, Sonarr le range comme plusieurs saisons : la recherche habituelle n'en veut pas."""
    monkeypatch.setattr(app, "IMPORT_ASSIST_LECTURE_DRY_RUN", True)
    deux_saisons(oav)
    verdicts, nouveaux = app.run_season_holes(contexte(oav))
    assert nouveaux == 2 and [v["decision"] for v in verdicts] == ["pack-hole-none", "pack-hole-none"]
    assert oav["ajouts"] == []


# ── La fin du remplacement : les vidéos que Sonarr ne numérote pas ───────────

def test_pack_finish_importe_d_apres_la_lecture_du_pack(monkeypatch, tmp_path):
    nouveau = "9" * 40
    racine = tmp_path / "Ninja Resurrection"
    (racine / "EN").mkdir(parents=True)
    for nom in FANSUB + ANGLAIS:
        (racine / nom).write_bytes(b"0" * 1024)
    cand = {"hash": nouveau, "title": OVA, "par_fichier": {FANSUB[0]: {5181}, FANSUB[1]: {5182},
                                                           ANGLAIS[0]: set(), ANGLAIS[1]: set()}}
    with app.get_db() as conn:
        conn.execute("DELETE FROM pack_replace")
    app._pack_register(508, 1, "trous-508-s1", cand, "vo", {5181, 5182})
    remplacement = app._pack_replacement(nouveau)
    propositions = [{"path": str(racine / nom), "episodes": [], "series": {"id": 508}, "releaseGroup": "Fansubber",
                     "quality": {"quality": {"id": 0, "name": "Unknown"}}, "languages": [],
                     "rejections": [{"reason": "Invalid season or episode"}]} for nom in FANSUB + ANGLAIS]
    appels = []
    routes = {("GET", "episodefile"): [], ("GET", "manualimport"): propositions, ("POST", "command"): {"id": 1},
              ("GET", "episode"): [{"id": 5181}, {"id": 5182}]}
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, appels))
    monkeypatch.setattr(app, "IMPORT_ASSIST_PACK_DRY_RUN", False)

    def finir():
        verdict = {"arr": "sonarr", "download_id": nouveau, "title": OVA_REFAIT}

        def ecarte(raison, regle=1, simulation=None):
            verdict.update(decision="ignored", reason=raison)
            return verdict, True

        ctx = {"torrents": {}, "apercu": False}
        return app._pack_finish("u", "k", nouveau, OVA_REFAIT, set(), remplacement, ctx, verdict, ecarte,
                                {"hash": nouveau}, "USERS séries")

    monkeypatch.setattr(app, "IMPORT_ASSIST_LECTURE_DRY_RUN", True)
    verdict, _ = finir()
    assert verdict["decision"] == "ignored" and "en simulation : 2 vidéo(s) importable(s)" in verdict["reason"]
    assert [j for m, e, p, j in appels if m == "POST"] == []

    monkeypatch.setattr(app, "IMPORT_ASSIST_LECTURE_DRY_RUN", False)
    verdict, _ = finir()
    assert verdict["decision"] == "pack-reimport" and verdict["files"] == 2
    [commande] = [j for m, e, p, j in appels if m == "POST"]
    assert sorted((f["path"], f["episodeIds"], f["downloadId"], f["releaseType"]) for f in commande["files"]) == [
        (str(racine / FANSUB[0]), [5181], nouveau.upper(), "singleEpisode"),
        (str(racine / FANSUB[1]), [5182], nouveau.upper(), "singleEpisode")]


def test_migration_ajoute_la_colonne_files(monkeypatch, tmp_path):
    base = tmp_path / "ancienne.sqlite"
    conn = sqlite3.connect(base)
    conn.execute("CREATE TABLE pack_replace (id INTEGER PRIMARY KEY AUTOINCREMENT, series_id INTEGER NOT NULL, "
                 "season INTEGER NOT NULL, old_hash TEXT NOT NULL, new_hash TEXT NOT NULL, new_title TEXT, stage TEXT, "
                 "episodes TEXT, at INTEGER DEFAULT (strftime('%s','now')))")
    conn.execute("INSERT INTO pack_replace (series_id, season, old_hash, new_hash, new_title, stage, episodes) "
                 "VALUES (1, 1, 'a', 'b', 'T', 'vo', '[1]')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(app, "DB_PATH", str(base))
    app.init_db()
    conn = sqlite3.connect(base)
    colonnes = [r[1] for r in conn.execute("PRAGMA table_info(pack_replace)")]
    ligne = conn.execute("SELECT stage, episodes, files FROM pack_replace").fetchone()
    conn.close()
    assert "files" in colonnes and ligne == ("vo", "[1]", None)
