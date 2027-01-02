"""
Règle 6 : la course d'un film. Elle ne sert qu'une demande qui attend, un film surveillé et sans fichier. Les
téléchargements morts des séries passent par la recherche des saisons trouées (test_morts_par_saison).
"""
import json
import time

import pytest

import app
from faux import faux_arr

DL = "a" * 40
FILM = 714


@pytest.fixture
def regle6(monkeypatch):
    """Un faux Radarr par route ; la comparaison de qualité et l'historique des prises sont neutres."""
    with app.get_db() as conn:
        conn.execute("DELETE FROM dead_race")
    etat = {"film": {"id": FILM, "monitored": True, "hasFile": False}, "refus": [], "appels": []}
    alternative = {"protocol": "torrent", "guid": "g-alt", "indexer": "C411 (Prowlarr)", "indexerId": 3, "infoHash": "b" * 40,
                   "title": "Autre.Version.1080p", "rejections": [], "seeders": 4, "customFormatScore": 10}
    routes = {
        ("GET", f"movie/{FILM}"): lambda kw: etat["film"],
        ("GET", "release"): lambda kw: [dict(alternative, rejections=etat["refus"], mappedMovieId=FILM)],
        ("POST", "release"): {},
    }
    monkeypatch.setattr(app, "_arr_request", faux_arr(routes, etat["appels"]))
    monkeypatch.setattr(app, "_library_better", lambda *a, **k: "")
    monkeypatch.setattr(app, "_race_grabs", lambda url, cle, hashes: (set(), set()))
    monkeypatch.setattr(app, "IMPORT_ASSIST_MORT_ESSAIS", 5)
    return etat


def _torrent():
    return {"hash": DL, "name": "Parking 1985", "progress": 0, "downloaded": 0, "completed": 0,
            "seen_complete": -1, "added_on": time.time() - 20 * 3600, "state": "stalledDL"}


def _essai(course=None, dry=False):
    records = [{"title": "Parking.mkv", "movieId": FILM, "indexer": "TR4KER"}]
    ctx = {"torrents": {DL: _torrent()}, "apercu": False}
    return app._race_try("http://radarr.invalid", "cle", DL, records, course, 20 * 3600, dry, ctx)[0]


def _cherche(etat):
    return [a for a in etat["appels"] if a[1] == "release"]


def _courses():
    with app.get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM dead_race")]


@pytest.mark.parametrize("film,raison", [
    ({"id": FILM, "monitored": False, "hasFile": False}, "le film n'est pas surveillé"),
    ({"id": FILM, "monitored": True, "hasFile": True}, "le film a déjà un fichier"),
])
def test_film_sans_objet(regle6, film, raison):
    regle6["film"] = film
    verdict = _essai()
    assert verdict["decision"] == "dead-wait" and f"mais {raison}" in verdict["reason"]
    assert not _cherche(regle6) and not _courses()


def test_film_attendu(regle6):
    verdict = _essai()
    assert verdict["decision"] == "dead-race" and [c["original"] for c in _courses()] == [DL]
    assert ("POST", "release", None, {"guid": "g-alt", "indexerId": 3}) in regle6["appels"]


def _course_ouverte(arr="radarr"):
    with app.get_db() as conn:
        conn.execute("INSERT INTO dead_race (arr, media_id, original, hashes, tried, last_try) "
                     "VALUES (?, ?, ?, ?, '[\"Essai.1\"]', 0)", (arr, FILM, DL, json.dumps([DL])))
        return conn.execute("SELECT * FROM dead_race WHERE original = ?", (DL,)).fetchone()


def test_course_sans_objet_close(regle6):
    """Le film a reçu un fichier d'ailleurs : la course n'a plus d'objet, elle est close sans rien chercher."""
    regle6["film"]["hasFile"] = True
    verdict = _essai(_course_ouverte())
    assert verdict["reason"].endswith("aucune autre version cherchée ; la course est close")
    assert not _cherche(regle6) and _courses()[0]["done"] == 1


def test_course_sans_objet_en_simulation(regle6):
    regle6["film"]["monitored"] = False
    verdict = _essai(_course_ouverte(), dry=True)
    assert verdict["decision"] == "dead-wait" and "course est close" not in verdict["reason"]
    assert _courses()[0]["done"] == 0 and _courses()[0]["last_try"] == 0


def test_course_qui_attend_encore(regle6):
    """Une course dont le film manque toujours continue : la version suivante est prise."""
    verdict = _essai(_course_ouverte())
    assert verdict["decision"] == "dead-race"
    assert _courses()[0]["done"] == 0 and json.loads(_courses()[0]["tried"]) == ["Essai.1", "Autre.Version.1080p"]


def test_les_series_n_ont_plus_de_course(regle6, monkeypatch):
    """Ni les courses ouvertes avant janvier 2027, ni la file de Sonarr : tout passe par la recherche par saison."""
    _course_ouverte("sonarr")
    monkeypatch.setattr(app, "IMPORT_ASSIST_MORT_DRY_RUN", False)
    monkeypatch.setattr(app, "IMPORT_ASSIST_MORT_JAMAIS_DRY_RUN", False)
    file = {DL: [{"title": "Pokemon S25E14 NOTAG", "seriesId": 494, "episodeId": 1, "downloadId": DL.upper()}]}
    ctx = {"torrents": {DL: _torrent()}, "categories": {}, "dry_run": False, "apercu": False}
    assert app.run_dead_downloads([("sonarr", "http://sonarr.invalid", "cle", file)], ctx) == ([], 0)
    assert regle6["appels"] == [] and _courses()[0]["last_try"] == 0


# ── Les refus de l'*arr ──────────────────────────────────────────────────────

@pytest.mark.parametrize("refus,decision", [
    (["Release in queue already meets cutoff: WEBDL-1080p"], "dead-race"),  # la place prise par le téléchargement mort
    (["Not enough seeders: 0. Minimum seeders: 1"], "dead-race"),
    (["Custom Formats Opti · 720p have score 600 below Movie profile minimum 10000"], "dead-wait"),
    (["Not enough seeders: 0. Minimum seeders: 1", "Not an upgrade for existing movie file"], "dead-wait"),
])
def test_seuls_la_place_prise_et_les_sources_sont_passes_outre(regle6, refus, decision):
    """Une version que le profil refuse, sous son score minimum par exemple, n'est pas prise pour la course."""
    regle6["refus"] = refus
    verdict = _essai()
    assert verdict["decision"] == decision
    assert any(a[:2] == ("POST", "release") for a in regle6["appels"]) is (decision == "dead-race")
