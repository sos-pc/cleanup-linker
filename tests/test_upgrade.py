"""
_library_better suit la règle d'upgrade de l'*arr : upgrades permis, seuil du profil (rang et score), qualité, puis
écart minimal de score. Le cas de The Greatest Hits (Radarr, 2026-11-29) : VOSTFR en place à 51, MULTi morte à 70,
Radarr exige 20 points de plus. Et elle ne conclut que si tous les jugements connus de la release concordent, à
commencer par celui de la prise.
"""
import pytest
from faux import faux_arr

import app

INCONNUE, SD, WEB1080, WEB2160 = 0, 1, 3, 18
NOMS = {INCONNUE: "Unknown", SD: "SDTV", WEB1080: "WEBDL-1080p", WEB2160: "WEBDL-2160p"}
DL = "a" * 40


def profil(**champs):
    """Le profil 7 de Radarr, réduit : SD, puis le groupe HIGH (inconnue, 1080p et 2160p) ; seuil HIGH et 150, écart 20."""
    p = {"items": [{"quality": {"id": SD, "name": "SDTV"}, "items": [], "allowed": True},
                   {"id": 1001, "name": "HIGH", "allowed": True, "items": [
                       {"quality": {"id": INCONNUE, "name": "Unknown"}},
                       {"quality": {"id": WEB1080, "name": "WEBDL-1080p"}},
                       {"quality": {"id": WEB2160, "name": "WEBDL-2160p"}}]}],
         "cutoff": 1001, "cutoffFormatScore": 150, "minUpgradeFormatScore": 20, "upgradeAllowed": True}
    p.update(champs)
    return p


PRISES: list[dict] = []


def film(monkeypatch, qualite, score, **champs):
    """Un film de Radarr dont le fichier en place a cette qualité et ce score. Sa prise : PRISES."""
    routes = {("GET", "movie/7"): {"id": 7, "qualityProfileId": 7},
              ("GET", "history"): lambda kw: {"records": list(PRISES)},
              ("GET", "moviefile"): [{"quality": {"quality": {"id": qualite, "name": "en place"}},
                                      "customFormatScore": score}],
              ("GET", "qualityprofile/7"): profil(**champs)}
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, []))


def note(qualite, score):
    """Un jugement de l'*arr, tel que le donnent son historique et sa file."""
    return {"quality": {"quality": {"id": qualite, "name": NOMS[qualite]}}, "customFormatScore": score}


def prise(qualite, score):
    return dict(note(qualite, score), eventType="grabbed", date="2026-12-14T20:00:00Z", sourceTitle="Release")


def compare(*notes, prise_=None):
    """Ce que dit la bibliothèque face à une release : sa prise d'abord, puis les jugements rendus depuis."""
    PRISES[:] = [prise_] if prise_ else []
    return app._library_better("radarr", "http://radarr.invalid", "k", 7, [{"movieId": 7}], DL,
                               *(app._jugement_arr(note(*n)) for n in notes))


def mieux(qualite, score):
    trouve = compare(prise_=prise(qualite, score))
    if trouve:
        assert trouve[1] == f"{NOMS[qualite]}, score {score}"
    return trouve[0] if trouve else ""


def test_the_greatest_hits_la_multi_morte_n_est_pas_un_upgrade(monkeypatch):
    film(monkeypatch, WEB1080, 51)
    assert mieux(WEB2160, 70) == "en place, score 51, un upgrade demande 20 points de plus"


def test_avec_l_ecart_c_est_un_upgrade(monkeypatch):
    film(monkeypatch, WEB1080, 51)
    assert mieux(WEB2160, 71) == ""


def test_seuil_atteint_plus_rien_ne_remplace(monkeypatch):
    film(monkeypatch, WEB1080, 150)
    assert mieux(WEB2160, 500) == "en place, score 150, seuil du profil atteint"


def test_une_meilleure_qualite_sous_le_seuil_est_un_upgrade(monkeypatch):
    film(monkeypatch, SD, 300)
    assert mieux(WEB1080, -20) == ""


def test_une_qualite_moindre_n_est_jamais_un_upgrade(monkeypatch):
    film(monkeypatch, WEB1080, 0)
    assert mieux(SD, 500) == "en place, score 0"


def test_upgrades_desactives(monkeypatch):
    film(monkeypatch, SD, 0, upgradeAllowed=False)
    assert mieux(WEB2160, 500) == "en place, score 0, upgrades désactivés dans le profil"


@pytest.mark.parametrize("score_release,attendu", [(50, "en place, score 50"), (51, "")])
def test_sans_ecart_un_point_suffit(monkeypatch, score_release, attendu):
    """Écart minimal à 0 : l'*arr veut tout de même un score strictement plus haut."""
    film(monkeypatch, WEB1080, 50, minUpgradeFormatScore=0)
    assert mieux(WEB1080, score_release) == attendu


def test_serie_chaque_episode_doit_avoir_mieux(monkeypatch):
    """Un épisode au seuil, l'autre non : la release reste un upgrade pour le second."""
    fichiers = [{"id": 1, "quality": {"quality": {"id": WEB1080, "name": "en place"}}, "customFormatScore": 150},
                {"id": 2, "quality": {"quality": {"id": WEB1080, "name": "en place"}}, "customFormatScore": 10}]
    routes = {("GET", "series/5"): {"id": 5, "qualityProfileId": 7},
              ("GET", "history"): {"records": [prise(WEB1080, 100)]},
              ("GET", "episodefile"): fichiers,
              ("GET", "episode"): [{"id": 11, "episodeFileId": 1}, {"id": 12, "episodeFileId": 2}],
              ("GET", "qualityprofile/7"): profil()}
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, []))
    records = [{"episodeId": 11}, {"episodeId": 12}]
    assert app._library_better("sonarr", "http://sonarr.invalid", "k", 5, records, DL) is None
    fichiers[1]["customFormatScore"] = 90
    assert app._library_better("sonarr", "http://sonarr.invalid", "k", 5, records, DL) == (
        "en place, score 150, pour les 2 épisodes, seuil du profil atteint ; un upgrade demande 20 points de plus",
        "WEBDL-1080p, score 100")
    assert app._library_better("sonarr", "http://sonarr.invalid", "k", 5, [*records, {"episodeId": 13}], DL) is None


# ── Pas de preuve, pas de geste : plusieurs jugements d'une même release ─────

def test_un_nom_pauvre_ne_dement_pas_la_prise(monkeypatch):
    """L'autre monde, le 14 décembre 2026 : une VF notée 1710 à la prise, jetée sur le nom interne du torrent."""
    film(monkeypatch, WEB1080, 80)
    assert compare((WEB1080, 60), (INCONNUE, -20), prise_=prise(WEB1080, 130)) is None


def test_un_nom_mieux_lu_que_la_prise_compte_aussi(monkeypatch):
    """La prise n'avait rien de mieux, mais la file la note plus haut : ils ne concordent pas."""
    film(monkeypatch, WEB1080, 80)
    assert compare((WEB1080, 120), prise_=prise(WEB1080, 60)) is None


def test_tous_les_jugements_concordent(monkeypatch):
    film(monkeypatch, WEB1080, 80)
    assert compare((WEB1080, 60), (INCONNUE, -20), prise_=prise(WEB1080, 70)) == (
        "en place, score 80", "WEBDL-1080p, score 70 ; WEBDL-1080p, score 60 ; Unknown, score -20")


def test_une_qualite_inconnue_ne_prouve_rien_seule(monkeypatch):
    film(monkeypatch, WEB1080, 80)
    assert compare(prise_=prise(INCONNUE, -20)) is None
    assert compare((WEB1080, 60), prise_=prise(INCONNUE, -20)) is not None  # la file, elle, a su lire le nom


def test_un_fichier_au_seuil_n_attend_rien_de_la_release(monkeypatch):
    """Ranma ½, épisodes 15 à 21 : une prise illisible (Unknown, -20) face à une VF au seuil du profil."""
    film(monkeypatch, WEB1080, 150)
    assert compare(prise_=prise(INCONNUE, -20)) == ("en place, score 150, seuil du profil atteint", "Unknown, score -20")


def test_sans_la_prise_rien_n_est_prouve(monkeypatch):
    """Un pack ajouté par l'outil, ou une fiche recréée : l'historique n'a pas de prise à comparer."""
    film(monkeypatch, WEB1080, 80)
    assert compare((WEB1080, 60)) is None


def test_une_qualite_hors_du_profil_ne_se_compare_pas(monkeypatch):
    film(monkeypatch, WEB1080, 80)
    hors = {"quality": {"quality": {"id": 99, "name": "Raw-HD"}}, "customFormatScore": 0}
    assert compare(prise_=dict(prise(WEB1080, 60), **hors)) is None
