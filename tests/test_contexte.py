"""
Le score d'une release dans son contexte : les langues des MULTi de son indexeur, et sa taille. /parse ne lit que le
titre ; à la recherche, l'*arr sait d'où vient la release et ce qu'elle pèse. contexte_prises.json : des prises réelles
de Radarr 7.0.3 et de Sonarr 4.0.19 (novembre 2026), avec le score que l'*arr leur a donné ; seuls y figurent les
formats qui dépendent du contexte et leurs notes, les autres étant déjà dans le score du /parse.
"""
import json
import os

import pytest
from faux import FilsImmediats, faux_arr
from test_assistant import DL, contexte, journal, qbit  # noqa: F401  (qbit : fixture du faux qBittorrent)

import app

BANC = json.load(open(os.path.join(os.path.dirname(__file__), "contexte_prises.json"), encoding="utf-8"))
INCONNUE, ANGLAIS, FRANCAIS, JAPONAIS = 0, 1, 2, 8
GIO = 2**30
CAS = [(arr, cas) for arr in BANC for cas in BANC[arr]["cas"]]


def banc(monkeypatch, arr, **routes):
    d = BANC[arr]
    toutes = {("GET", "customformat"): d["formats"], ("GET", "indexer"): d["indexeurs"],
              **{("GET", f"qualityprofile/{pid}"): p for pid, p in d["profils"].items()}}
    toutes.update({("GET", chemin): valeur for chemin, valeur in routes.items()})
    monkeypatch.setattr(app, "_arr_request", faux_arr(toutes, []))


def en_contexte(arr, p, titre, profil_id, indexeur, taille):
    profil = app._quality_profile("u", "k", profil_id)
    multi = app._indexers_multi("u", "k")["nom"].get(indexeur.lower()) or []
    return app._in_context(arr, p, titre, profil, multi, taille)


def cas(titre):
    return next((arr, c) for arr, c in CAS if c["titre"].startswith(titre))


@pytest.mark.parametrize("arr,prise", CAS, ids=[c["titre"][:45] for _, c in CAS])
def test_prises_reelles_le_score_de_l_arr(monkeypatch, arr, prise):
    """Recalculé depuis le /parse, l'indexeur et la taille, le score égale celui que l'*arr a donné à la prise."""
    banc(monkeypatch, arr)
    p = en_contexte(arr, prise["parse"], prise["titre"], prise["profil"], prise["indexer"], prise["size"])
    assert p["customFormatScore"] == prise["attendu"]


def test_cars_3_c411_apporte_la_vo_et_la_vf(monkeypatch):
    """227 au /parse : il ne lit que le VFF du titre. C411 met Original et French dans ses MULTi : 328."""
    arr, prise = cas("Cars.3.2017")
    banc(monkeypatch, arr)
    p = en_contexte(arr, prise["parse"], prise["titre"], 7, prise["indexer"], prise["size"])
    assert [lang["id"] for lang in p["languages"]] == [FRANCAIS, ANGLAIS]
    assert {"id": 17, "name": "Language: Original + French"} in p["customFormats"]
    assert p["customFormatScore"] == 328


def test_film_francais_l_originale_deja_la_devient_unknown(monkeypatch):
    """Dogman, film français : Original est déjà là sous French, l'*arr ajoute Unknown, comme dans son historique."""
    arr, prise = cas("Dogman.2023")
    banc(monkeypatch, arr)
    p = en_contexte(arr, prise["parse"], prise["titre"], 7, prise["indexer"], prise["size"])
    assert [lang["id"] for lang in p["languages"]] == [FRANCAIS, INCONNUE] and p["customFormatScore"] == 291


def test_un_tracker_etranger_n_ajoute_rien(monkeypatch):
    """The Greatest Hits sur 1337x : pas de « Multi Languages », la lecture du /parse reste."""
    arr, prise = cas("The.Greatest.Hits")
    banc(monkeypatch, arr)
    p = en_contexte(arr, prise["parse"], prise["titre"], 7, prise["indexer"], prise["size"])
    assert p["languages"] == [{"id": ANGLAIS}] and p["customFormatScore"] == 70


# ── Langues ──────────────────────────────────────────────────────────────────

def lecture(titre, lues, du_titre, originale=ANGLAIS, arr="sonarr", **infos):
    media = {"id": 1, "originalLanguage": {"id": originale}}
    info = {"languages": [{"id": x} for x in du_titre], "releaseTitle": titre, **infos}
    return {"movie" if arr == "radarr" else "series": media, "languages": [{"id": x} for x in lues],
            "parsedMovieInfo" if arr == "radarr" else "parsedEpisodeInfo": info, "customFormats": [],
            "customFormatScore": 0}


@pytest.mark.parametrize("titre,lues,du_titre,originale,attendu", [
    # Rien dans le titre : /parse s'est replié sur la langue originale ; l'indexeur la remplace.
    ("Show.S01.MULTi.1080p.WEB.H264-GRP", [ANGLAIS], [INCONNUE], ANGLAIS, [FRANCAIS, ANGLAIS]),
    # VFF dans le titre : French y est déjà, Original devient la langue originale.
    ("Show.S01E10.MULTi.VFF.1080p.WEB.H264-GRP", [FRANCAIS], [FRANCAIS], JAPONAIS, [FRANCAIS, JAPONAIS]),
    # « ENGLISH » dans le titre d'une série anglaise : Original y est déjà, d'où Unknown.
    ("Show.S01.MULTi.ENGLISH.1080p.WEB.H264-GRP", [ANGLAIS], [ANGLAIS], ANGLAIS, [ANGLAIS, FRANCAIS, INCONNUE]),
    # Le test MULTi de Sonarr 4.0.19 veut un séparateur de chaque côté : ni tiret, ni fin de titre.
    ("Show.S01.1080p.WEB.H264.MULTi-GRP", [ANGLAIS], [INCONNUE], ANGLAIS, [ANGLAIS]),
    ("Show S01 1080p MULTI", [ANGLAIS], [INCONNUE], ANGLAIS, [ANGLAIS]),
    ("Show S01 1080p MULTI AAC", [ANGLAIS], [INCONNUE], ANGLAIS, [FRANCAIS, ANGLAIS]),
])
def test_langues_d_une_multi_d_un_tracker_francais(titre, lues, du_titre, originale, attendu):
    p = lecture(titre, lues, du_titre, originale)
    assert app._release_languages("sonarr", p, titre, [-2, FRANCAIS]) == attendu


def test_sans_reglage_ni_media_reconnu_les_langues_du_parse():
    titre = "Show.S01.MULTi.1080p.WEB.H264-GRP"
    p = lecture(titre, [ANGLAIS], [INCONNUE])
    assert app._release_languages("sonarr", p, titre, []) == [ANGLAIS]
    assert app._release_languages("sonarr", dict(p, series=None), titre, [-2, FRANCAIS]) == [ANGLAIS]


def test_indexeurs_par_nom_et_par_numero_prowlarr(monkeypatch):
    banc(monkeypatch, "sonarr")
    multi = app._indexers_multi("u", "k")
    assert multi["nom"]["c411 (prowlarr)"] == [-2, FRANCAIS] and multi["prowlarr"][33] == [-2, FRANCAIS]
    assert "oldtoonsworld (api) (prowlarr)" not in multi["nom"]


# ── Opti : français, VOSTFR, taille ──────────────────────────────────────────

def test_opti_une_multi_de_c411_sans_vff_est_une_vf(monkeypatch):
    """
    Sous Opti, le /parse ne lit pas de français : 1080p seul, 3000. Pour Sonarr, venue de C411 et pesant 1,5 Gio :
    audio français +20000, VO + VF +100 (le mot MULTi du titre rejugé ici), épisode de 1 à 2 Go +100.
    """
    banc(monkeypatch, "sonarr")
    titre = "Show.S01E05.MULTi.1080p.WEB.H264-GRP"
    p = dict(lecture(titre, [ANGLAIS], [INCONNUE], releaseType="singleEpisode"), customFormats=[{"id": 33}],
             customFormatScore=3000)
    assert en_contexte("sonarr", p, titre, 10, "C411 (Prowlarr)", int(1.5 * GIO))["customFormatScore"] == 23200
    # La même chez un tracker sans « Multi Languages » : seule la taille compte.
    assert en_contexte("sonarr", p, titre, 10, "1337x (Prowlarr)", int(1.5 * GIO))["customFormatScore"] == 3100
    # Un pack de saison n'a pas de note de taille : elles sont pour les épisodes seuls.
    pack = dict(p, parsedEpisodeInfo=dict(p["parsedEpisodeInfo"], releaseType="seasonPack"))
    assert en_contexte("sonarr", pack, titre, 10, "C411 (Prowlarr)", int(1.5 * GIO))["customFormatScore"] == 23100


def test_opti_une_vostfr_multi_de_c411_n_est_plus_une_vostfr_seule(monkeypatch):
    """« VOSTFR seul » (+10000) suppose l'absence de français : la MULTi de C411 en a, c'est une VF (+20000)."""
    banc(monkeypatch, "radarr")
    titre = "Film.2024.MULTi.VOSTFR.1080p.WEB.H264-GRP"
    p = dict(lecture(titre, [ANGLAIS], [INCONNUE], arr="radarr", simpleReleaseTitle="A.Movie.2024.MULTi.VOSTFR.1080p.WEB.H264-GRP"),
             customFormats=[{"id": 33}, {"id": 34}], customFormatScore=13000)
    r = en_contexte("radarr", p, titre, 8, "C411 (Prowlarr)", int(6 * GIO))
    assert {f["id"] for f in r["customFormats"]} == {34, 32, 21, 41}
    assert r["customFormatScore"] == 13000 - 10000 + 20000 + 100 + 100


@pytest.mark.parametrize("titre,taille,attendu", [
    ("Film.2024.FRENCH.1080p.WEB.x265-GRP", 3.5, 200),   # ≤ 4 Go et HEVC
    ("Film.2024.FRENCH.1080p.WEB.x264-GRP", 3.5, 0),     # ≤ 4 Go, mais pas HEVC
    ("Film.2024.FRENCH.1080p.WEB.x264-GRP", 4.0, 0),     # 4 Go pile : borne haute de « ≤ 4 », exclue de « 4-8 »
    ("Film.2024.FRENCH.1080p.WEB.x264-GRP", 5.0, 100),   # 4-8 Go
    ("Film.2024.FRENCH.2160p.BluRay.x265-GRP", 20, -200),
    ("Film.2024.FRENCH.2160p.BluRay.REMUX-GRP", 45, -400),
])
def test_opti_les_formats_de_taille_d_un_film(monkeypatch, titre, taille, attendu):
    banc(monkeypatch, "radarr")
    p = lecture(titre, [FRANCAIS], [FRANCAIS], arr="radarr", simpleReleaseTitle="A.Movie" + titre[4:])
    profil = app._quality_profile("u", "k", 8)
    r = app._in_context("radarr", dict(p, customFormats=[{"id": 32}], customFormatScore=20000), titre, profil, [],
                        round(taille * GIO))
    assert r["customFormatScore"] == 20000 + attendu


def test_une_condition_que_python_ne_sait_pas_lire_laisse_le_jugement_du_parse():
    """Un regard en arrière de longueur variable, permis par .NET, ne se rejuge pas : le /parse garde le dernier mot."""
    cf = {"id": 99, "specifications": [
        {"implementation": "LanguageSpecification", "negate": False, "required": True,
         "fields": [{"name": "value", "value": FRANCAIS}]},
        {"implementation": "ReleaseTitleSpecification", "negate": False, "required": True,
         "fields": [{"name": "value", "value": r"(?<=^.*)MULTi"}]}]}
    reel = {"langues": [FRANCAIS, ANGLAIS], "taille": 0, "titre": "Show.S01.MULTi.1080p", "type": 3, "originale": ANGLAIS}
    lu = dict(reel, langues=[ANGLAIS])
    assert app._format_in_context(cf, False, reel, lu) is False
    assert app._format_in_context(cf, True, reel, lu) is True


def test_sans_langues_du_parse_rien_n_est_rejuge(monkeypatch):
    banc(monkeypatch, "sonarr")
    p = {"series": {"id": 1}, "customFormats": [{"id": 31}], "customFormatScore": 20000}
    assert app._in_context("sonarr", p, "Show.S01.MULTi.1080p", app._quality_profile("u", "k", 10), [-2, 2], GIO) is p


# ── Règle 4 : le pack partiel jugé par Sonarr ────────────────────────────────

def test_la_reference_est_le_jugement_de_sonarr_quand_il_existe(monkeypatch):
    """« Pokemon The Series » : Sonarr ne relit pas ce titre (0 au /parse), mais l'avait noté 225 à la prise."""
    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "parse"): {"parsedEpisodeInfo": {
        "seriesTitle": "Pokemon The Series", "seasonNumber": 1, "fullSeason": True, "quality": {"quality": {"id": 3}}}}}, []))
    profil = {"rangs": {3: 1}, "bonus_pack": {18: 75}}
    titre = "Pokemon.The.Series.S01.MULTi.1080p.NF.WEB-DL-GRP"
    assert app._release_ref("u", "k", titre, profil)["score"] == 0
    jugement = {"customFormatScore": 300, "customFormats": [{"id": 16, "name": "Original + French"}, {"id": 18, "name": "Season Pack"}]}
    assert app._release_ref("u", "k", titre, profil, jugement)["score"] == 225


def test_le_payload_de_prise_porte_le_jugement_jusqu_a_la_regle_4(monkeypatch):
    vus = []
    monkeypatch.setattr(app, "threading", FilsImmediats())
    monkeypatch.setattr(app, "SONARR_URL", "http://sonarr.invalid")
    monkeypatch.setattr(app, "SONARR_API_KEY", "tests")
    monkeypatch.setattr(app, "check_pack_grab", lambda *a, **k: vus.append(k.get("jugement")))
    info = {"customFormats": [{"id": 16, "name": "Language: Original + French"}], "customFormatScore": 345}
    data = {"series": {"id": 5}, "episodes": [{"seasonNumber": 1}, {"seasonNumber": 1}], "downloadId": "ABC",
            "release": {"releaseTitle": "Show.S01.MULTi.1080p.WEB.H264-GRP"}, "downloadClientType": "qBittorrent",
            "customFormatInfo": info}
    assert app.schedule_pack_check(data) and vus == [info]


# ── Règle 2 : une MULTi de TR4KER bloquée, une VOSTFR en place ───────────────

PARKING = "Parking.2024.MULTi.1080p.WEB.H264-GRP"


def routes_parking(indexeur):
    """
    Radarr, profil 7 réduit : la VOSTFR en place note 51, un upgrade demande 20 points de plus. La prise est notée 30,
    comme au /parse : seul l'indexeur, relu au renommage, départage une MULTi française d'une autre.
    """
    webdl = {"quality": {"id": 3, "name": "WEBDL-1080p"}}

    def parse(kwargs):
        titre = kwargs["params"]["title"]
        if titre != PARKING:
            return {"movie": None, "parsedMovieInfo": {}}
        return {"movie": {"id": 706, "title": "Parking", "year": 2024, "qualityProfileId": 7,
                          "originalLanguage": {"id": ANGLAIS}},
                "languages": [{"id": ANGLAIS}], "customFormats": [{"id": 16}, {"id": 1}], "customFormatScore": 30,
                "parsedMovieInfo": {"languages": [{"id": INCONNUE}], "quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}},
                                    "simpleReleaseTitle": "A.Movie.2024.MULTi.1080p.WEB.H264-GRP"}}
    profil = {"items": [{"id": 1001, "name": "HIGH", "allowed": True, "items": [{"quality": {"id": 3}}]}],
              "cutoff": 1001, "cutoffFormatScore": 150, "minUpgradeFormatScore": 20, "upgradeAllowed": True,
              "formatItems": [{"format": 1, "score": -20}, {"format": 16, "score": 50}, {"format": 17, "score": 101}]}
    return {
        ("GET", "history"): {"records": [{"eventType": "grabbed", "sourceTitle": PARKING, "date": "2026-11-30T10:00:00Z",
                                          "quality": webdl, "customFormatScore": 30}]},
        ("GET", "parse"): parse,
        ("GET", "movie/706"): {"id": 706, "title": "Parking", "qualityProfileId": 7},
        ("GET", "moviefile"): [{"quality": webdl, "customFormatScore": 51}],
        ("GET", "qualityprofile/7"): profil,
        ("GET", "customformat"): [f for f in BANC["radarr"]["formats"] if f["id"] in (1, 17)],
        ("GET", "indexer"): BANC["radarr"]["indexeurs"],
    }


def file_parking(indexeur):
    return [{"id": 1, "downloadId": DL.upper(), "movieId": 706, "title": "Parking.mkv", "indexer": indexeur,
             "size": 4 * GIO, "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning",
             "statusMessages": [{"title": "Parking.mkv", "messages": [
                 "Found matching movie via grab history, but release was matched to movie by ID. Manual Import required."]}]}]


def test_regle_2_une_multi_de_tracker_francais_est_un_upgrade(monkeypatch, qbit):
    """
    30 au /parse (MULTi +50, Not French -20) : sous les 51 + 20 de la VOSTFR, la règle 7 l'aurait retirée. Venue de
    TR4KER, elle a le français : Not French tombe, Original + French s'ajoute, 151. Renommée, Radarr l'importera.
    """
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes_parking("TR4KER (Prowlarr)"), []))
    monkeypatch.setattr(app, "IMPORT_ASSIST_NOM_DRY_RUN", False)
    t = {"hash": DL, "name": "Parking.mkv", "progress": 1, "category": "USERS films", "save_path": "/tmp"}
    verdict, _ = app._assist_download("radarr", "http://arr.invalid", "cle", DL, file_parking("TR4KER (Prowlarr)"),
                                      [], {}, contexte({DL: t}))
    assert verdict["decision"] == "rename" and qbit["post"] == [("rename", {"hash": DL, "name": PARKING})]
    assert qbit["corbeille"] == []


def test_regle_2_la_meme_multi_d_un_tracker_etranger_reste_inutile(monkeypatch, qbit):
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes_parking("1337x (Prowlarr)"), []))
    monkeypatch.setattr(app, "IMPORT_ASSIST_NOM_DRY_RUN", False)
    monkeypatch.setattr(app, "IMPORT_ASSIST_INUTILE_DRY_RUN", True)
    t = {"hash": DL, "name": "Parking.mkv", "progress": 1, "category": "USERS films", "save_path": "/tmp"}
    verdict, _ = app._assist_download("radarr", "http://arr.invalid", "cle", DL, file_parking("1337x (Prowlarr)"),
                                      [], {}, contexte({DL: t}))
    assert verdict["decision"] == "useless"
    assert "(WEBDL-1080p, score 51)" in verdict["reason"] and "(WEBDL-1080p, score 30)" in verdict["reason"]
    assert [r["dry_run"] for r in journal("useless")] == [1]


# ── Conditions de qualité : la langue d'abord ─────────────────────────────────
#
# Les bonus de qualité ne valent qu'en VF (condition « French » ajoutée) : une MULTi de C411 les gagne avec le
# français de son indexeur, ce que /parse ne voit pas. Leurs autres conditions (résolution, source, modificateur,
# équipe) sont alors rejugées ici.

def cond(sorte, valeur, negate=False, required=True):
    return {"implementation": sorte, "negate": negate, "required": required, "fields": [{"name": "value", "value": valeur}]}


def vf_seulement(fid, nom, *conditions):
    return {"id": fid, "name": nom, "specifications": [*conditions, cond("LanguageSpecification", FRANCAIS)]}


@pytest.mark.parametrize("arr,condition,qualite,groupe,attendu", [
    ("sonarr", cond("ResolutionSpecification", 1080), {"resolution": 1080}, None, True),
    ("sonarr", cond("ResolutionSpecification", 1080), {"resolution": 720}, None, False),
    ("sonarr", cond("SourceSpecification", 7), {"source": "blurayRaw"}, None, True),     # Remux de Sonarr
    ("sonarr", cond("SourceSpecification", 6), {"source": "blurayRaw"}, None, False),
    ("radarr", cond("SourceSpecification", 9), {"source": "bluray"}, None, True),        # BLURAY de Radarr
    ("radarr", cond("QualityModifierSpecification", 5), {"modifier": "remux"}, None, True),
    ("radarr", cond("QualityModifierSpecification", 5), {"modifier": "none"}, None, False),
    ("sonarr", cond("ReleaseGroupSpecification", r"^(QTZ|KAF)$"), {}, "kaf", True),
    ("sonarr", cond("ReleaseGroupSpecification", r"^(QTZ|KAF)$"), {}, None, False),      # sans équipe : non remplie
    ("sonarr", cond("ResolutionSpecification", 1080, negate=True), {"resolution": 720}, None, True),
    ("sonarr", cond("SourceSpecification", 7), {"source": "inconnue"}, None, None),       # source illisible
    ("sonarr", cond("IndexerFlagSpecification", 1), {"resolution": 1080}, None, None),   # drapeaux : pas ici
])
def test_conditions_de_qualite(arr, condition, qualite, groupe, attendu):
    contexte = {"arr": arr, "langues": [], "taille": 0, "titre": "x", "type": None, "originale": ANGLAIS,
                "qualite": {"resolution": 0, **qualite}, "groupe": groupe}
    assert app._condition(condition, contexte) is attendu


def test_les_bonus_de_qualite_reserves_a_la_vf_suivent_le_francais_de_l_indexeur():
    """
    Opti, 1080p +3000, Remux -300, équipe efficace +50 : en VF seulement. Le pack Remux 1080p de C411, MULTi sans
    VFF dans le titre, n'a pas de français pour /parse : aucun de ces formats. Pour Sonarr, il est en VF.
    """
    formats = {
        31: (20000, {"id": 31, "name": "Opti · Audio français", "specifications": [cond("LanguageSpecification", FRANCAIS, required=False)]}),
        33: (3000, vf_seulement(33, "Opti · 1080p", cond("ResolutionSpecification", 1080, required=False))),
        38: (-300, vf_seulement(38, "Opti · Remux", cond("SourceSpecification", 7))),
        44: (50, vf_seulement(44, "Opti · Teams efficaces", cond("ReleaseGroupSpecification", r"^(QTZ|KAF)$"))),
        45: (100, {"id": 45, "name": "Hors VF · 1080p", "specifications": [
            cond("ResolutionSpecification", 1080), cond("LanguageSpecification", FRANCAIS, negate=True)]}),
    }
    titre = "Show.S01.MULTi.1080p.BluRay.REMUX.AVC-KAF"
    p = dict(lecture(titre, [ANGLAIS], [INCONNUE], releaseType="seasonPack", releaseGroup="KAF",
                     quality={"quality": {"resolution": 1080, "source": "blurayRaw"}}),
             customFormats=[{"id": 45}], customFormatScore=100)
    profil = {"formats_contexte": formats}
    vf = app._in_context("sonarr", p, titre, profil, [-2, FRANCAIS], 20 * GIO)
    assert {f["id"] for f in vf["customFormats"]} == {31, 33, 38, 44}
    assert vf["customFormatScore"] == 20000 + 3000 - 300 + 50
    # Sans le réglage de l'indexeur, elle reste une VO : seul le petit bonus de résolution hors VF compte.
    assert app._in_context("sonarr", p, titre, profil, [], 20 * GIO)["customFormatScore"] == 100
