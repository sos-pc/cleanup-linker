"""
_library_better suit la règle d'upgrade de l'*arr : upgrades permis, seuil du profil (rang et score), qualité, puis
écart minimal de score. Le cas de The Greatest Hits (Radarr, 2026-11-29) : VOSTFR en place à 51, MULTi morte à 70,
Radarr exige 20 points de plus.
"""
import pytest
from faux import faux_arr

import app

SD, WEB1080, WEB2160 = 1, 3, 18


def profil(**champs):
    """Le profil 7 de Radarr, réduit : SD, puis le groupe HIGH (1080p et 2160p) ; seuil HIGH et 150, écart 20."""
    p = {"items": [{"quality": {"id": SD, "name": "SDTV"}, "items": [], "allowed": True},
                   {"id": 1001, "name": "HIGH", "allowed": True, "items": [
                       {"quality": {"id": WEB1080, "name": "WEBDL-1080p"}},
                       {"quality": {"id": WEB2160, "name": "WEBDL-2160p"}}]}],
         "cutoff": 1001, "cutoffFormatScore": 150, "minUpgradeFormatScore": 20, "upgradeAllowed": True}
    p.update(champs)
    return p


def film(monkeypatch, qualite, score, **champs):
    """Un film de Radarr dont le fichier en place a cette qualité et ce score."""
    routes = {("GET", "movie/7"): {"id": 7, "qualityProfileId": 7},
              ("GET", "moviefile"): [{"quality": {"quality": {"id": qualite, "name": "en place"}},
                                      "customFormatScore": score}],
              ("GET", "qualityprofile/7"): profil(**champs)}
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, []))


def release(qualite, score):
    return {"parsedMovieInfo": {"quality": {"quality": {"id": qualite}}}, "customFormatScore": score}


def mieux(qualite, score):
    return app._library_better("radarr", "http://radarr.invalid", "k", 7, [{"movieId": 7}], release(qualite, score))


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
              ("GET", "episodefile"): fichiers,
              ("GET", "episode"): [{"id": 11, "episodeFileId": 1}, {"id": 12, "episodeFileId": 2}],
              ("GET", "qualityprofile/7"): profil()}
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, []))
    p = {"parsedEpisodeInfo": {"quality": {"quality": {"id": WEB1080}}}, "customFormatScore": 100}
    records = [{"episodeId": 11}, {"episodeId": 12}]
    assert app._library_better("sonarr", "http://sonarr.invalid", "k", 5, records, p) == ""
    fichiers[1]["customFormatScore"] = 90
    assert app._library_better("sonarr", "http://sonarr.invalid", "k", 5, records, p) == (
        "en place, score 150, pour les 2 épisodes, seuil du profil atteint ; un upgrade demande 20 points de plus")
