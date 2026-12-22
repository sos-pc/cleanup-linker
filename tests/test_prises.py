"""
Règle 7, contrôle des prises : chaque prise de Sonarr et de Radarr passe par le détrompeur, la langue réelle, puis par
la portée de son torrent. Et le jugement « sans titre » du détrompeur (Ray.2004, pris pour Ray Gunn).
"""
import json
import time

import pytest
import requests

import app
from faux import FilsImmediats, Rep, faux_arr

DL = "d" * 40


def actif(monkeypatch, prises=True, detrompeur=True, langue=True):
    """Le contrôle des prises (et la règle 7) agit ; le détrompeur et la langue réelle aussi, sauf demande."""
    monkeypatch.setattr(app, "IMPORT_ASSIST_INUTILE_DRY_RUN", not prises)
    monkeypatch.setattr(app, "IMPORT_ASSIST_PRISES_DRY_RUN", not prises)
    monkeypatch.setattr(app, "IMPORT_ASSIST_DETROMPEUR_DRY_RUN", not detrompeur)
    monkeypatch.setattr(app, "IMPORT_ASSIST_LANGUE_REELLE_DRY_RUN", not langue)


def journal():
    with app.get_db() as conn:
        return [tuple(x) for x in conn.execute("SELECT decision, dry_run, rule FROM assist_log ORDER BY id")]


# ── Détrompeur : un nom qui ne porte aucun titre du média ────────────────────

RAY_GUNN = {"id": 717, "title": "Ray Gunn", "year": 2026, "tmdbId": 1234, "inCinemas": "2026-08-01T00:00:00Z",
            "alternateTitles": []}
RAYS = [{"mediaType": "movie", "id": 1234, "title": "Ray Gunn", "originalTitle": "Ray Gunn",
         "releaseDate": "2026-08-01", "voteCount": 10},
        {"mediaType": "movie", "id": 1677, "title": "Ray", "originalTitle": "Ray", "releaseDate": "2004-10-29",
         "voteCount": 2000}]
RAY_2004 = "Ray.2004.MULTi.1080p.BluRay.x264-GRP"


@pytest.fixture
def seerr(monkeypatch):
    """Un faux Seerr qui connaît les deux Ray, et un faux Radarr dont le /parse lit ce qu'on lui dit."""
    etat = {"lectures": {}, "appels": []}
    monkeypatch.setattr(app, "SEERR_URL", "http://seerr.invalid")
    monkeypatch.setattr(app, "SEERR_API_KEY", "tests")
    monkeypatch.setattr(app, "_seerr_search", lambda requete, langue: [dict(r) for r in RAYS])

    def fiche(route, **params):
        raise requests.HTTPError("404", response=Rep(code=404))
    monkeypatch.setattr(app, "_seerr_get", fiche)
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "parse"): lambda k: etat["lectures"].get(k["params"]["title"], {}),
        ("GET", "episode"): [], ("GET", "series"): []}, etat["appels"]))
    return etat


def test_sans_titre_en_simulation_le_verdict_reste_rien(seerr):
    v = app._detrompeur("radarr", RAY_GUNN, [RAY_2004], {})
    assert v.sens == "rien"
    assert "l'année 2004" in v.sans_titre and "Radarr ne la lit pas comme ce film" in v.sans_titre


def test_sans_titre_actif_c_est_une_autre_oeuvre(seerr, monkeypatch):
    actif(monkeypatch)
    v = app._detrompeur("radarr", RAY_GUNN, [RAY_2004], {})
    assert v.sens == "autre" and v.raison == v.sans_titre
    assert "ne porte aucun titre de Ray Gunn (2026)" in v.raison


def test_sans_titre_que_l_arr_lit_comme_ce_media(seerr, monkeypatch):
    """Radarr range le nom sous ce film par un titre qu'on ne connaît pas : rien ne dit que c'en est un autre."""
    actif(monkeypatch)
    seerr["lectures"][RAY_2004] = {"movie": {"id": 717}}
    v = app._detrompeur("radarr", RAY_GUNN, [RAY_2004], {})
    assert v.sens == "rien" and not v.sans_titre


def test_sans_titre_de_l_annee_du_media(seerr, monkeypatch):
    actif(monkeypatch)
    v = app._detrompeur("radarr", RAY_GUNN, ["Ray.2026.MULTi.1080p.WEB"], {})
    assert v.sens == "rien" and not v.sans_titre
    assert not any(a[1] == "parse" for a in seerr["appels"])  # rien à demander à Radarr


def test_sans_titre_publie_avant_la_sortie(seerr, monkeypatch):
    actif(monkeypatch)
    v = app._detrompeur("radarr", RAY_GUNN, ["Some.Movie.MULTi.1080p.BluRay"], {}, publie="2019-05-01T00:00:00Z")
    assert v.sens == "autre" and "publiée le 2019-05-01" in v.raison


def test_sans_titre_un_autre_nom_porte_le_titre(seerr, monkeypatch):
    """Le titre de la release n'en dit rien, mais le nom du torrent nomme le média : il l'emporte."""
    actif(monkeypatch)
    v = app._detrompeur("radarr", RAY_GUNN, [RAY_2004, "Ray.Gunn.2026.MULTi.1080p.WEB"], {})
    assert v.sens == "oeuvre"


def test_sans_titre_une_video_porte_le_titre(seerr, monkeypatch):
    actif(monkeypatch)
    v = app._detrompeur("radarr", RAY_GUNN, [RAY_2004], {}, videos=["Ray.Gunn.2026.MULTi.1080p.WEB.mkv"])
    assert v.sens == "rien" and not v.sans_titre


def test_regle2_note_le_retrait_tant_que_les_prises_simulent(monkeypatch):
    """Ray.2004 bloqué « matched by ID » : la règle 2 décide comme avant, le retrait est noté à part."""
    monkeypatch.setattr(app, "IMPORT_ASSIST_DETROMPEUR_DRY_RUN", False)
    raison = "« Ray.2004 » ne porte aucun titre de Ray Gunn (2026), mais l'année 2004"
    monkeypatch.setattr(app, "_detrompeur", lambda *a, **k: app._Verdict("rien", "aucun titre", raison))
    monkeypatch.setattr(app, "_suspects", lambda dl: [])
    monkeypatch.setattr(app, "_torrent_videos", lambda t: [])
    monkeypatch.setattr(app, "_id_confirmee", lambda *a, **k: "identité non confirmée")
    grab = {"eventType": "grabbed", "sourceTitle": RAY_2004, "date": "2026-12-10T04:00:00Z", "data": {}}
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "history"): {"records": [grab]}, ("GET", "movie/717"): RAY_GUNN,
        ("GET", "parse"): {}}, []))
    ecartes = []
    app._misnamed("radarr", "u", "k", DL, [{"downloadId": DL.upper(), "title": RAY_2004}], {"name": RAY_2004},
                  717, {"apercu": False, "torrents": {}}, {}, lambda *a: ecartes.append(a) or ({}, False))
    assert ("detrompe", 1, 2) in journal()


# ── Contrôle d'une prise : la portée ─────────────────────────────────────────

POKEMON = {"id": 494, "title": "Pokémon", "year": 1997, "alternateTitles": []}
FILM = {"id": 50, "title": "Film Trois", "year": 2003, "alternateTitles": []}


def episodes_pokemon():
    """S01E01 à E20 (ids 101 à 120) : E07 manque, tous les autres ont leur fichier."""
    return [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": n != 7,
             "airDateUtc": "1997-05-01T00:00:00Z"} for n in range(1, 21)]


def lecture_sonarr(k):
    """Le parseur de Sonarr : « Pokemon.S01E05.mkv » est l'épisode 105 de la série 494."""
    nom = k["params"]["title"]
    n = int(nom.split("E")[-1].split(".")[0])
    return {"parsedEpisodeInfo": {"seasonNumber": 1, "episodeNumbers": [n]}, "series": {"id": 494},
            "episodes": [{"id": 100 + n, "seasonNumber": 1}]}


def prise(monkeypatch, fichiers, routes, verdict=None, t=None):
    """Le torrent et ses fichiers, l'*arr (`routes`), un détrompeur qui rend `verdict` ; note chaque geste."""
    notes = {"sautes": [], "post": [], "listes": [], "corbeille": [], "detrompeur": 0}
    t = t or {"hash": DL, "name": "Release", "progress": 0.0, "private": False, "tags": ""}
    verdict = verdict or app._Verdict("oeuvre", "désigne le média")

    def detrompeur(*a, **k):
        notes["detrompeur"] += 1
        return verdict
    monkeypatch.setattr(app, "_qbit_torrent_entries", lambda dl, attente: (t, fichiers))
    monkeypatch.setattr(app, "_detrompeur", detrompeur)
    monkeypatch.setattr(app, "_qbit_skip_files", lambda dl, index: notes["sautes"].append(sorted(index)))
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: notes["post"].append(action))
    monkeypatch.setattr(app, "_qbit_info", lambda dl: t)
    monkeypatch.setattr(app, "_arr_blocklist",
                        lambda arr, url, cle, media, dl: notes["listes"].append((arr, media)) or True)
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: notes["corbeille"].append(arreter) or True)
    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "history"): {"records": []}, **routes}, []))
    return notes


def video(nom, index, taille=500_000_000, progres=0.0, priorite=1):
    return {"name": nom, "index": index, "size": taille, "progress": progres, "priority": priorite}


SONARR = {("GET", "series/494"): POKEMON, ("GET", "episode"): episodes_pokemon(), ("GET", "parse"): lecture_sonarr}


def test_un_episode_dans_sa_portee(monkeypatch):
    notes = prise(monkeypatch, [video("Pokemon.S01E05.mkv", 0)], SONARR)
    verdict, nouveau = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=False)
    assert nouveau and verdict["decision"] == "grab-ok" and "1 vidéo pour 1 épisode" in verdict["reason"]
    assert notes["post"] == notes["sautes"] == notes["corbeille"] == []


def test_integrale_prise_pour_un_episode_simulation(monkeypatch):
    """L'intégrale de Pokémon, 1 149 vidéos pour S01E18 : retirée, en simulation rien n'agit."""
    fichiers = [video(f"Pokemon.S{1 + i // 50:02d}E{1 + i % 50:02d}.mkv", i) for i in range(1149)]
    notes = prise(monkeypatch, fichiers, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [118], DL, "Pokemon.S01E18.MULTi", dry_run=True)
    assert verdict["decision"] == "grab-oversize" and "1149 vidéos pour 1 épisode" in verdict["reason"]
    assert "serait retirée de la file en liste noire" in verdict["reason"]
    assert notes["post"] == notes["listes"] == notes["corbeille"] == [] and not verdict.get("sortie")
    assert journal() == [("grab-oversize", 1, 7)]


def test_integrale_prise_pour_un_episode(monkeypatch):
    fichiers = [video(f"Pokemon.S{1 + i // 50:02d}E{1 + i % 50:02d}.mkv", i) for i in range(1149)]
    notes = prise(monkeypatch, fichiers, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [118], DL, "Pokemon.S01E18.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-oversize" and verdict["sortie"]
    assert notes["post"] == ["stop"] and notes["listes"] == [("sonarr", 494)] and notes["corbeille"] == [True]
    assert "retirée de la file en liste noire, en corbeille, arrêtée" in verdict["reason"]


def test_saison_prise_pour_un_episode_seuls_les_utiles_restent(monkeypatch):
    """
    Vingt vidéos pour l'épisode 5 : il reste, avec l'épisode 7 qui manque à la série ; les autres ne
    sont pas téléchargées, sauf l'épisode 10, déjà entier.
    """
    fichiers = [video(f"Pokemon.S01E{n:02d}.mkv", n - 1, progres=1.0 if n == 10 else 0.0) for n in range(1, 21)]
    fichiers.append({"name": "Pokemon.S01E05.fr.srt", "index": 20, "size": 40_000, "progress": 0, "priority": 1})
    notes = prise(monkeypatch, fichiers, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=False)
    assert verdict["decision"] == "grab-trimmed", verdict["reason"]
    assert notes["sautes"] == [[n - 1 for n in range(1, 21) if n not in (5, 7, 10)]]
    assert "20 vidéos pour 1 épisode, 2 utiles" in verdict["reason"]
    assert notes["post"] == notes["corbeille"] == []


def test_saison_prise_pour_un_episode_en_simulation(monkeypatch):
    fichiers = [video(f"Pokemon.S01E{n:02d}.mkv", n - 1) for n in range(1, 21)]
    notes = prise(monkeypatch, fichiers, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=True)
    assert verdict["decision"] == "grab-trimmed" and "les 18 autres ne seraient pas téléchargées" in verdict["reason"]
    assert notes["sautes"] == []


def test_aucune_video_attendue(monkeypatch):
    """Vingt vidéos de la saison 2 pour un épisode de la saison 1 qui n'y est pas : la prise sort de la file."""
    episodes = episodes_pokemon() + [{"id": 200 + n, "seasonNumber": 2, "episodeNumber": n, "monitored": True,
                                      "hasFile": True, "airDateUtc": "1998-05-01T00:00:00Z"} for n in range(1, 21)]
    fichiers = [video(f"Pokemon.S02E{n:02d}.mkv", n - 1) for n in range(1, 21)]

    def lecture(k):
        n = int(k["params"]["title"].split("E")[-1].split(".")[0])
        return {"parsedEpisodeInfo": {"seasonNumber": 2, "episodeNumbers": [n]}, "series": {"id": 494},
                "episodes": [{"id": 200 + n, "seasonNumber": 2}]}
    notes = prise(monkeypatch, fichiers, {**SONARR, ("GET", "episode"): [dict(e, hasFile=True) for e in episodes],
                                          ("GET", "parse"): lecture})
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=False)
    assert verdict["decision"] == "grab-oversize" and "aucune n'apporte" in verdict["reason"]
    assert notes["listes"] == [("sonarr", 494)]


FILMS = {"Film.Un.2001.mkv": 48, "Film.Deux.2002.mkv": 49, "Film.Trois.2003.mkv": 50, "Film.Quatre.2004.mkv": 51,
         "Film.Cinq.2005.mkv": 52, "Film.Six.2006.mkv": 53, "Film.Sept.2007.mkv": 54}


def lecture_radarr(k):
    """Le /parse de Radarr : « Film.Quatre.2004.mkv » est le film 51, Film Quatre (2004)."""
    nom = k["params"]["title"]
    film = FILMS.get(nom) or FILMS.get(nom.replace(".1080p", "").replace(".2160p", ""))
    if not film:
        return {}
    return {"movie": {"id": film, "title": " ".join(nom.split(".")[:2]), "year": int(nom.split(".")[2])}}


RADARR = {("GET", "movie/50"): FILM, ("GET", "parse"): lecture_radarr}


def collection(trois=900_000_000):
    """Les sept films, et un bonus que Radarr ne range sous aucun ; Film Trois pèse `trois`."""
    return ([video(nom, i, taille=trois if FILMS[nom] == 50 else 500_000_000) for i, nom in enumerate(FILMS)]
            + [video("Bonus/Making.Of.mkv", 7, taille=300_000_000)])


def test_collection_prise_pour_un_film(monkeypatch):
    """Film Trois est la plus grande vidéo : Radarr l'importera, les autres ne sont pas téléchargées."""
    notes = prise(monkeypatch, collection(), RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Films.Integrale.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-trimmed" and "8 vidéos pour un film, 1 utile" in verdict["reason"]
    assert "Radarr importera la plus grande, « Film.Trois.2003.mkv »" in verdict["reason"]
    assert notes["sautes"] == [[0, 1, 3, 4, 5, 6, 7]]


def test_collection_dont_un_autre_film_est_plus_grand(monkeypatch):
    """Radarr importerait la plus grande vidéo, Film Un, comme Film Trois : la prise sort de la file."""
    notes = prise(monkeypatch, collection(trois=400_000_000), RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Films.Integrale.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-wrong" and verdict["sortie"]
    assert "Radarr importerait la plus grande, « Film.Un.2001.mkv », qu'il range sous Film Un (2001)" in verdict["reason"]
    assert notes["listes"] == [("radarr", 50)] and notes["sautes"] == []


def test_deux_films_dont_l_autre_est_plus_grand(monkeypatch):
    """Deux vidéos seulement, mais Radarr n'en importe qu'une, et ce ne serait pas ce film."""
    fichiers = [video("Film.Trois.2003.mkv", 0, taille=4_000_000_000),
                video("Film.Quatre.2004.mkv", 1, taille=6_000_000_000)]
    notes = prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Film.Trois.et.Quatre.MULTi", dry_run=True)
    assert verdict["decision"] == "grab-wrong" and "qu'il range sous Film Quatre (2004)" in verdict["reason"]
    assert "serait retirée de la file en liste noire" in verdict["reason"] and notes["listes"] == []


def test_film_et_ses_bonus(monkeypatch):
    """Le film est la plus grande vidéo, et les bonus restent dans la portée : rien ne change."""
    fichiers = [video("Film.Trois.2003.mkv", 0, taille=8_000_000_000), video("Extras/Making.Of.mkv", 1),
                video("Extras/Interview.mkv", 2)]
    notes = prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Film.Trois.2003.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-ok" and "3 vidéos pour un film, 1 utile" in verdict["reason"]
    assert notes["sautes"] == notes["listes"] == []


def test_la_plus_grande_n_est_pas_ce_film(monkeypatch):
    """Un bonus plus grand que le film, que Radarr ne range sous aucun : il l'importerait à sa place."""
    fichiers = [video("Film.Trois.2003.mkv", 0, taille=4_000_000_000),
                video("Extras/Documentaire.Integral.mkv", 1, taille=6_000_000_000)]
    prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Film.Trois.2003.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-wrong"
    assert "« Documentaire.Integral.mkv », qui ne se lit pas comme ce film, et non « Film.Trois.2003.mkv »" \
        in verdict["reason"]


def test_deux_versions_du_film_restent(monkeypatch):
    """Deux versions de ce film dans une collection : Radarr choisit par qualité d'abord, aucune n'est écartée."""
    fichiers = collection() + [video("Film.Trois.2003.2160p.mkv", 8, taille=700_000_000)]
    notes = prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Films.Integrale.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-trimmed" and "9 vidéos pour un film, 2 utiles" in verdict["reason"]
    assert notes["sautes"] == [[0, 1, 3, 4, 5, 6, 7]]


def test_film_aux_noms_illisibles(monkeypatch):
    """Un remux aux vidéos « title_t00.mkv » : la plus grande reste, c'est elle que Radarr importerait."""
    fichiers = [video("Film.Trois.2003.BluRay.Remux/title_t00.mkv", 0, taille=30_000_000_000)]
    fichiers += [video(f"Film.Trois.2003.BluRay.Remux/title_t{i:02d}.mkv", i, taille=200_000_000) for i in range(1, 8)]
    notes = prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Film.Trois.2003.BluRay.Remux", dry_run=False)
    assert verdict["decision"] == "grab-trimmed" and "la plus grande" in verdict["reason"]
    assert notes["sautes"] == [list(range(1, 8))]
    assert notes["listes"] == notes["corbeille"] == []


def test_collection_dont_aucun_film_n_est_le_bon(monkeypatch):
    """Six autres films et un bonus que Radarr ne lit pas : la plus grande est un autre film, la prise sort."""
    fichiers = [video(nom, i) for i, nom in enumerate(FILMS) if FILMS[nom] != 50]
    fichiers.append(video("Bonus/Making.Of.mkv", 7, taille=300_000_000))
    notes = prise(monkeypatch, fichiers, RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Films.Integrale.MULTi", dry_run=False)
    assert verdict["decision"] == "grab-wrong" and notes["listes"] == [("radarr", 50)]


# ── Contrôle d'une prise : le détrompeur ─────────────────────────────────────

AUTRE = app._Verdict("autre", "« Ray.2004 » ne porte aucun titre de Ray Gunn (2026), mais l'année 2004",
                     "« Ray.2004 » ne porte aucun titre de Ray Gunn (2026), mais l'année 2004")


def test_prise_d_une_autre_oeuvre(monkeypatch):
    actif(monkeypatch)
    notes = prise(monkeypatch, [video("Ray.2004.mkv", 0)], {("GET", "movie/717"): RAY_GUNN}, verdict=AUTRE)
    verdict, _ = app.check_grab("radarr", 717, [], DL, RAY_2004)
    assert verdict["decision"] == "grab-wrong" and verdict["sortie"]
    assert notes["listes"] == [("radarr", 717)] and notes["post"] == ["stop"] and notes["corbeille"] == [True]
    assert journal() == [("grab-wrong", 0, 7)]


def test_prise_d_une_autre_oeuvre_en_simulation(monkeypatch):
    actif(monkeypatch, prises=False)
    simule = app._Verdict("rien", "aucun titre de Ray Gunn (2026)", AUTRE.raison)
    notes = prise(monkeypatch, [video("Ray.2004.mkv", 0)], {("GET", "movie/717"): RAY_GUNN}, verdict=simule)
    verdict, _ = app.check_grab("radarr", 717, [], DL, RAY_2004)
    assert verdict["decision"] == "grab-wrong" and "serait retirée" in verdict["reason"]
    assert notes["listes"] == notes["post"] == notes["corbeille"] == []
    assert journal() == [("grab-wrong", 1, 7)]


def test_detrompeur_en_simulation(monkeypatch):
    """Le détrompeur simule : son retrait est noté à part, la portée décide comme s'il n'avait rien dit."""
    actif(monkeypatch, detrompeur=False)
    notes = prise(monkeypatch, [video("Ray.2004.mkv", 0)], {("GET", "movie/717"): RAY_GUNN}, verdict=AUTRE)
    verdict, _ = app.check_grab("radarr", 717, [], DL, RAY_2004)
    assert verdict["decision"] == "grab-ok" and notes["listes"] == []
    assert journal() == [("detrompe", 1, 7), ("grab-ok", 0, 7)]


def test_le_detrompeur_ne_repasse_pas_apres_la_regle_4(monkeypatch):
    notes = prise(monkeypatch, [video("Pokemon.S01E05.mkv", 0)], SONARR, verdict=AUTRE)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", detrompeur=False, dry_run=False)
    assert verdict["decision"] == "grab-ok" and notes["detrompeur"] == 0


def test_seerr_injoignable_la_prise_attend(monkeypatch):
    prise(monkeypatch, [video("Ray.2004.mkv", 0)], {("GET", "movie/717"): RAY_GUNN},
          verdict=app._Verdict("inconnu", "Seerr ne répond pas"))
    verdict, nouveau = app.check_grab("radarr", 717, [], DL, RAY_2004, dry_run=False)
    assert verdict["decision"] == "grab-wait" and nouveau
    # Une fois par jour au plus dans le journal : le passage horaire la reprend.
    assert app.check_grab("radarr", 717, [], DL, RAY_2004, dry_run=False)[1] is False


# ── Contrôle d'une prise : ce qu'il ne lit pas ───────────────────────────────

def test_magnet_sans_metadonnees(monkeypatch):
    prise(monkeypatch, None, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", attente=0, dry_run=False)
    assert verdict["decision"] == "grab-wait" and "magnet" in verdict["reason"]
    assert not app._prise_jugee(DL, False)


def test_ajoutee_par_l_outil(monkeypatch):
    t = {"hash": DL, "name": "Pack", "progress": 0, "tags": "cleanup-linker"}
    notes = prise(monkeypatch, [video("Pokemon.S01E05.mkv", 0)], SONARR, t=t)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=False)
    assert verdict["decision"] == "grab-skip" and notes["detrompeur"] == 0
    assert app._prise_jugee(DL, False)


def test_disque(monkeypatch):
    prise(monkeypatch, [video("FILM/VIDEO_TS/VTS_01_1.VOB", 0), video("FILM/VIDEO_TS/VTS_01_2.VOB", 1)], RADARR)
    verdict, _ = app.check_grab("radarr", 50, [], DL, "Film.Trois.2003.DVD9", dry_run=False)
    assert verdict["decision"] == "grab-skip"


def test_seules_les_videos_a_telecharger_comptent(monkeypatch):
    """Les vidéos que l'outil a déjà écartées (priorité 0) ne font plus partie de la prise."""
    fichiers = [video(f"Pokemon.S01E{n:02d}.mkv", n - 1, priorite=1 if n == 5 else 0) for n in range(1, 21)]
    prise(monkeypatch, fichiers, SONARR)
    verdict, _ = app.check_grab("sonarr", 494, [105], DL, "Pokemon.S01E05", dry_run=False)
    assert verdict["decision"] == "grab-ok" and "1 vidéo pour 1 épisode" in verdict["reason"]


# ── Contrôle d'une prise : la langue réelle ──────────────────────────────────
#
# Les formats et le profil 7 (testtesttest) de Sonarr tels qu'ils sont sur le NAS le 2026-12-22, réduits à ceux qui
# comptent ici ; Opti et 4K pour Radarr. Orb : la VOSTFR Tsundere-Raws (680) a remplacé, le 21 décembre 2026, des
# épisodes iVy (80) qui avaient déjà des sous-titres français.

JAPONAIS, ANGLAIS, FRANCAIS = 8, 1, 2
Q_WEB, Q_BLURAY, Q_2160, Q_REMUX = 3, 7, 19, 31
NOMS_Q = {Q_WEB: "WEBDL-1080p", Q_BLURAY: "Bluray-1080p", Q_2160: "Bluray-2160p", Q_REMUX: "Remux-2160p"}
VOSTFR_RE, SUBFR_RE = r"\b(VOST.*?FR(E|A)?)\b", r"\b(SUBFR(A|ENCH)?)\b"


def condition(sorte, valeur, negate=False, requise=False, sauf=False):
    champs = [{"name": "value", "value": valeur}]
    if sorte == "LanguageSpecification":
        champs.append({"name": "exceptLanguage", "value": sauf})
    return {"implementation": sorte, "negate": negate, "required": requise, "fields": champs}


FORMATS = [
    {"id": 1, "name": "Not French", "specifications": [
        condition("LanguageSpecification", FRANCAIS, requise=True, sauf=True),
        condition("LanguageSpecification", FRANCAIS, negate=True, requise=True)]},
    {"id": 16, "name": "Language: Original + French", "specifications": [
        condition("LanguageSpecification", -2, requise=True), condition("LanguageSpecification", FRANCAIS, requise=True)]},
    {"id": 17, "name": "VOSTFR", "specifications": [
        condition("ReleaseTitleSpecification", VOSTFR_RE), condition("ReleaseTitleSpecification", SUBFR_RE)]},
    {"id": 19, "name": "MULTi", "specifications": [
        condition("ReleaseTitleSpecification", r"\b(Multi)(?![ ._-]?sub(s)?)(\b|\d)", requise=True)]},
    {"id": 31, "name": "Opti · Audio français", "specifications": [condition("LanguageSpecification", FRANCAIS)]},
    {"id": 32, "name": "Opti · VOSTFR seul", "specifications": [
        condition("ReleaseTitleSpecification", VOSTFR_RE), condition("ReleaseTitleSpecification", SUBFR_RE),
        condition("LanguageSpecification", FRANCAIS, negate=True, requise=True)]},
    {"id": 40, "name": "Hors VF · 1080p", "specifications": [
        condition("ResolutionSpecification", 1080, requise=True),
        condition("LanguageSpecification", FRANCAIS, negate=True, requise=True)]},
]
NOTES_7 = {1: -20, 16: 150, 17: 100, 19: 75, 31: 1000, 32: 500, 40: 100}
NOTES_OPTI = {31: 20000, 32: 10000, 40: 100}


def profil(notes, coupure=1600, ecart=200, groupes=((Q_WEB, Q_BLURAY, Q_2160, Q_REMUX),)):
    """Un profil : ses groupes de qualités (le dernier est le seuil), ses notes de formats, son seuil et son écart."""
    items = [{"id": 1000 + i, "name": f"groupe {i}", "allowed": True,
              "items": [{"quality": {"id": q, "name": NOMS_Q[q]}, "allowed": True} for q in g]}
             for i, g in enumerate(groupes)]
    return {"items": items, "cutoff": 1000 + len(groupes) - 1, "upgradeAllowed": True, "cutoffFormatScore": coupure,
            "minUpgradeFormatScore": ecart, "formatItems": [{"format": f, "score": n} for f, n in notes.items()]}


def en_place(fid, audio="jpn", sous="fre/jpn/jpn", score=80, formats=(1, 40), langues=(JAPONAIS,), qualite=Q_WEB):
    """Un fichier en place, tel que l'*arr le donne : son jugement (nom) et ses pistes (mediaInfo)."""
    return {"id": fid, "quality": {"quality": {"id": qualite, "name": NOMS_Q[qualite]}}, "customFormatScore": score,
            "customFormats": [{"id": i} for i in formats], "languages": [{"id": x} for x in langues],
            "mediaInfo": {"audioLanguages": audio, "subtitles": sous} if audio is not None else None}


ORB = {"id": 480, "title": "Orb", "year": 2024, "alternateTitles": [], "qualityProfileId": 7,
       "originalLanguage": {"id": JAPONAIS, "name": "Japanese"}}
EPISODES_ORB = [{"id": 900 + n, "seasonNumber": 1, "episodeNumber": n, "episodeFileId": 9000 + n, "hasFile": True,
                 "monitored": True, "airDateUtc": "2024-10-05T00:00:00Z"} for n in (1, 2)]
VOSTFR_ORB = {"qualite_id": None, "qualite": "WEBDL-1080p", "score": 680, "langues": [JAPONAIS],
              "formats": ["Hors VF · 1080p", "Not French", "Opti · VOSTFR seul", "VOSTFR"]}
VF_ORB = {"qualite_id": None, "qualite": "WEBDL-1080p", "score": 1810, "langues": [FRANCAIS],
          "formats": ["Opti · Audio français", "VFF"]}


def historique(source="Rss"):
    grabs = [{"eventType": "grabbed", "date": "2026-12-21T15:55:39Z", "data": {"releaseSource": source}}] if source else []
    return {"records": grabs}


def orb(monkeypatch, fichiers=None, source="Rss", episodes=None, formats=None):
    """La prise de la saison d'Orb, deux épisodes, face aux fichiers en place."""
    fichiers = fichiers if fichiers is not None else [en_place(9001), en_place(9002)]
    routes = {("GET", "series/480"): ORB, ("GET", "episode"): episodes or EPISODES_ORB, ("GET", "episodefile"): fichiers,
              ("GET", "qualityprofile/7"): profil(NOTES_7), ("GET", "history"): historique(source)}
    if formats is not False:
        routes[("GET", "customformat")] = formats or FORMATS
    return prise(monkeypatch, [video("Orb.S01E01.mkv", 0), video("Orb.S01E02.mkv", 1)], routes)


def controle_orb(prise_=VOSTFR_ORB, dry_run=None):
    return app.check_grab("sonarr", 480, [901, 902], DL, "Orb.S01.VOSTFR.1080p.WEB.AV1-Tsundere-Raws",
                          dry_run=dry_run, prise=prise_)


def test_orb_sans_gain_de_langue(monkeypatch):
    actif(monkeypatch)
    notes = orb(monkeypatch)
    verdict, nouveau = controle_orb()
    assert nouveau and verdict["decision"] == "grab-lateral" and verdict["sortie"]
    assert ("sans gain de langue : les 2 fichiers en place ont déjà des sous-titres français, que Sonarr ne voit pas "
            "à leur nom ; le premier noterait 680 au lieu de 80, la prise (VOSTFR) 680 : elle n'a pas mieux") in verdict["reason"]
    assert notes["listes"] == [("sonarr", 480)] and notes["post"] == ["stop"] and notes["corbeille"] == [True]
    assert journal() == [("grab-lateral", 0, 7)]


def test_langue_reelle_en_simulation(monkeypatch):
    """Son interrupteur simule : le retrait est noté à part (« lateral »), la portée décide comme si de rien n'était."""
    actif(monkeypatch, langue=False)
    notes = orb(monkeypatch)
    verdict, _ = controle_orb()
    assert verdict["decision"] == "grab-ok" and notes["listes"] == notes["corbeille"] == []
    assert journal() == [("lateral", 1, 7), ("grab-ok", 0, 7)]


def test_les_modes_disent_la_langue_reelle(monkeypatch):
    actif(monkeypatch, langue=False)
    assert "contrôle des prises ACTIVE, langue réelle en simulation" in app._assist_modes()
    actif(monkeypatch, prises=False)
    assert "contrôle des prises en simulation, langue réelle en simulation" in app._assist_modes()
    actif(monkeypatch)
    assert "contrôle des prises ACTIVE, langue réelle ACTIVE" in app._assist_modes()


def test_langue_reelle_quand_les_prises_simulent(monkeypatch):
    actif(monkeypatch, prises=False)
    notes = orb(monkeypatch)
    verdict, _ = controle_orb()
    assert verdict["decision"] == "grab-lateral" and "serait retirée de la file en liste noire" in verdict["reason"]
    assert notes["listes"] == notes["post"] == notes["corbeille"] == [] and not verdict.get("sortie")
    assert journal() == [("grab-lateral", 1, 7)]


def test_une_vo_sans_francais_cede_a_la_vostfr(monkeypatch):
    actif(monkeypatch)
    notes = orb(monkeypatch, [en_place(9001, sous="eng"), en_place(9002, sous="")])
    verdict, _ = controle_orb()
    assert verdict["decision"] == "grab-ok" and notes["listes"] == []


def test_une_vf_reste_un_upgrade(monkeypatch):
    actif(monkeypatch)
    orb(monkeypatch)
    assert controle_orb(VF_ORB)[0]["decision"] == "grab-ok"


def test_l_arr_voit_deja_la_vostfr(monkeypatch):
    """Le nom dit déjà VOSTFR : l'*arr ne prendrait pas la prise pour un upgrade, rien n'est à corriger."""
    actif(monkeypatch)
    orb(monkeypatch, [en_place(i, score=680, formats=(1, 17, 32, 40)) for i in (9001, 9002)])
    assert controle_orb()[0]["decision"] == "grab-ok"


def test_pistes_non_lues(monkeypatch):
    actif(monkeypatch)
    orb(monkeypatch, [en_place(9001), en_place(9002, audio=None)])
    assert controle_orb()[0]["decision"] == "grab-ok"


def test_un_episode_sans_fichier(monkeypatch):
    """La prise apporte un épisode qui manque : elle sert."""
    actif(monkeypatch)
    episodes = [EPISODES_ORB[0], dict(EPISODES_ORB[1], episodeFileId=0, hasFile=False)]
    orb(monkeypatch, [en_place(9001)], episodes=episodes)
    assert controle_orb()[0]["decision"] == "grab-ok"


def test_un_vrai_upgrade_pour_un_des_fichiers(monkeypatch):
    """L'épisode 2 n'a aucun français : la VOSTFR en est un vrai upgrade, la prise reste."""
    actif(monkeypatch)
    orb(monkeypatch, [en_place(9001), en_place(9002, sous="eng")])
    assert controle_orb()[0]["decision"] == "grab-ok"


def test_vf_cachee_dans_les_pistes(monkeypatch):
    """L'audio français que le nom ne dit pas : une VOSTFR ne la remplace pas, une VF meilleure si."""
    actif(monkeypatch)
    fichiers = [en_place(i, audio="fre/jpn", sous="") for i in (9001, 9002)]
    orb(monkeypatch, fichiers)
    verdict, _ = controle_orb()
    assert verdict["decision"] == "grab-lateral" and "ont déjà l'audio français" in verdict["reason"]
    assert "noterait 1250 au lieu de 80" in verdict["reason"]  # + audio français, + VO et VF, - « Not French »
    with app.get_db() as conn:
        conn.execute("DELETE FROM assist_log")
    orb(monkeypatch, fichiers)
    assert controle_orb(VF_ORB)[0]["decision"] == "grab-ok"


def test_une_vf_sous_titree_n_est_pas_une_vostfr(monkeypatch):
    """
    Une VF (vue à son nom) aux sous-titres français ne gagne pas la marque VOSTFR (+100) : une VF meilleure de 210
    points, un upgrade pour Sonarr, le reste. L'essai à blanc du 22 décembre 2026 l'a montré sur 5 000 fichiers MULTi.
    """
    actif(monkeypatch)
    fichiers = [en_place(i, audio="fre/jpn", sous="fre", score=1150, formats=(16, 31), langues=(FRANCAIS, JAPONAIS))
                for i in (9001, 9002)]
    orb(monkeypatch, fichiers)
    assert app._score_reel(fichiers[0], True, True, {cf["id"]: cf for cf in FORMATS if app._format_de_langue(cf)},
                           NOTES_7, {17, 32}, JAPONAIS) == 1150
    vf_meilleure = dict(VF_ORB, score=1360, langues=[FRANCAIS, JAPONAIS])
    assert controle_orb(vf_meilleure)[0]["decision"] == "grab-ok"


@pytest.mark.parametrize("source", ["InteractiveSearch", "ReleasePush"])
def test_une_prise_choisie_a_la_main_reste(monkeypatch, source):
    actif(monkeypatch)
    notes = orb(monkeypatch, source=source)
    assert controle_orb()[0]["decision"] == "grab-ok" and notes["listes"] == []


def test_historique_introuvable(monkeypatch):
    """L'*arr n'a pas encore écrit sa prise : quelques lectures, puis rien, dans le doute."""
    actif(monkeypatch)
    monkeypatch.setattr(app, "_PRISE_HISTORIQUE_PAUSE", 0)
    orb(monkeypatch, source=None)
    assert controle_orb()[0]["decision"] == "grab-ok"


def test_sans_jugement_de_l_arr_rien_n_est_lu(monkeypatch):
    """Sans le jugement de l'*arr sur la release, la langue réelle ne lit rien : ni fichiers, ni formats."""
    actif(monkeypatch)
    orb(monkeypatch, formats=False)
    assert controle_orb(None)[0]["decision"] == "grab-ok"


def test_langue_reelle_en_erreur_la_portee_decide(monkeypatch, caplog):
    actif(monkeypatch)
    orb(monkeypatch, formats=False)  # « customformat » manque : le faux Sonarr lève une erreur
    verdict, _ = controle_orb()
    assert verdict["decision"] == "grab-ok" and "langue réelle illisible" in caplog.text


CURE = {"id": 60, "title": "Cure", "year": 1997, "alternateTitles": [], "qualityProfileId": 8,
        "originalLanguage": {"id": JAPONAIS, "name": "Japanese"}}
SUBFRENCH_CURE = {"qualite_id": None, "qualite": "Bluray-1080p", "score": 10100, "langues": [JAPONAIS],
                  "formats": ["Hors VF · 1080p", "Not French", "Opti · VOSTFR seul", "VOSTFR"]}


def cure(monkeypatch, fichier, profil_=None):
    routes = {("GET", "movie/60"): CURE, ("GET", "moviefile"): [fichier] if fichier else [],
              ("GET", "qualityprofile/8"): profil_ or profil(NOTES_OPTI, coupure=23300, ecart=250),
              ("GET", "customformat"): FORMATS, ("GET", "history"): historique("Rss")}
    return prise(monkeypatch, [video("Cure.1997.1080p.BluRay.x264-CherryCoke.mkv", 0)], routes)


def test_cure_le_remux_garde_sous_opti(monkeypatch):
    """Cure, le 3 décembre 2026 : le Remux 2160p aux sous-titres français, nommé sans VOSTFR (score 0), a été remplacé par
    un 1080p « SUBFRENCH » (10 100)."""
    actif(monkeypatch)
    notes = cure(monkeypatch, en_place(1, audio="jpn", sous="eng/fre", score=0, formats=(1,), qualite=Q_REMUX))
    verdict, _ = app.check_grab("radarr", 60, [], DL, "Cure.1997.SUBFRENCH.1080p.BluRay.x264-CherryCoke",
                                prise=SUBFRENCH_CURE)
    assert verdict["decision"] == "grab-lateral" and notes["listes"] == [("radarr", 60)]
    assert ("le fichier en place a déjà des sous-titres français, que Radarr ne voit pas à son nom ; il noterait 10000 "
            "au lieu de 0, la prise (VOSTFR) 10100 : un upgrade demande 250 points de plus") in verdict["reason"]


def test_un_film_sans_fichier(monkeypatch):
    actif(monkeypatch)
    cure(monkeypatch, None)
    verdict, _ = app.check_grab("radarr", 60, [], DL, "Cure.1997.SUBFRENCH.1080p", prise=SUBFRENCH_CURE)
    assert verdict["decision"] == "grab-ok"


NOTES_4K = {31: 40, 32: 20}
PROFIL_4K = profil(NOTES_4K, coupure=54440, ecart=5, groupes=((Q_WEB, Q_BLURAY), (Q_2160, Q_REMUX)))


def test_profil_4k_la_resolution_passe_avant_la_langue(monkeypatch):
    """Dans le profil 4K, une 2160p reste un upgrade d'une 1080p, aux sous-titres français ou non."""
    actif(monkeypatch)
    cure(monkeypatch, en_place(1, sous="fre", score=0, formats=(1,), qualite=Q_BLURAY), PROFIL_4K)
    prise_4k = dict(SUBFRENCH_CURE, qualite="Remux-2160p", score=40020)
    assert app.check_grab("radarr", 60, [], DL, "Cure.1997.VOSTFR.2160p.Remux", prise=prise_4k)[0]["decision"] == "grab-ok"


def test_profil_4k_meme_qualite_sans_gain(monkeypatch):
    """Même qualité : seuls les 20 points de la VOSTFR la départageaient, et le fichier en place les mérite déjà."""
    actif(monkeypatch)
    cure(monkeypatch, en_place(1, sous="fre", score=40000, formats=(1,), qualite=Q_REMUX), PROFIL_4K)
    prise_4k = dict(SUBFRENCH_CURE, qualite="Remux-2160p", score=40020)
    verdict, _ = app.check_grab("radarr", 60, [], DL, "Cure.1997.VOSTFR.2160p.Remux", prise=prise_4k)
    assert verdict["decision"] == "grab-lateral" and "il noterait 40020 au lieu de 40000" in verdict["reason"]


def test_le_passage_horaire_donne_le_jugement_de_la_file(monkeypatch):
    maintenant = time.time()
    torrents = {DL: {"hash": DL, "added_on": maintenant - 3600, "tags": ""}}
    vus = []
    monkeypatch.setattr(app, "check_grab", lambda *a, **k: vus.append(k["prise"]) or ({"decision": "grab-ok"}, True))
    ligne = {"title": "Orb.S01.VOSTFR", "seriesId": 480, "episodeId": 901, "customFormatScore": 680,
             "quality": {"quality": {"id": Q_WEB, "name": "WEBDL-1080p"}}, "customFormats": [{"id": 17, "name": "VOSTFR"}],
             "languages": [{"id": JAPONAIS, "name": "Japanese"}]}
    app.run_grab_sweep([("sonarr", "u", "k", {DL: [ligne]})], {"apercu": False, "torrents": torrents})
    assert vus == [{"qualite_id": Q_WEB, "qualite": "WEBDL-1080p", "score": 680, "formats": ["VOSTFR"],
                    "langues": [JAPONAIS]}]


# ── Le webhook « Grab » ──────────────────────────────────────────────────────

@pytest.fixture
def webhook(monkeypatch):
    lances = []
    monkeypatch.setattr(app, "threading", FilsImmediats())
    for nom in ("SONARR_URL", "RADARR_URL"):
        monkeypatch.setattr(app, nom, f"http://{nom.lower()}.invalid")
    for nom in ("SONARR_API_KEY", "RADARR_API_KEY"):
        monkeypatch.setattr(app, nom, "tests")
    monkeypatch.setattr(app, "check_grab", lambda *a, **k: lances.append((a, k)) or ({}, True))
    return lances


def test_prise_de_radarr(webhook):
    data = {"eventType": "Grab", "movie": {"id": 717}, "downloadId": DL.upper(), "downloadClientType": "qBittorrent",
            "release": {"releaseTitle": RAY_2004}}
    rep = app.app.test_client().post("/webhook?token=tests", json=data).get_json()
    assert rep["status"] == "grab check started"
    assert webhook == [(("radarr", 717, [], DL, RAY_2004), {"prise": None})]


def test_le_jugement_de_l_arr_suit_la_prise(webhook):
    """Le payload porte le jugement de Radarr à la prise : la langue réelle s'en sert, sans relire son historique."""
    data = {"eventType": "Grab", "movie": {"id": 60}, "downloadId": DL.upper(), "downloadClientType": "qBittorrent",
            "release": {"releaseTitle": "Cure.1997.SUBFRENCH.1080p.BluRay.x264-CherryCoke", "quality": "Bluray-1080p",
                        "customFormatScore": 10100, "customFormats": ["VOSTFR", "Opti · VOSTFR seul"],
                        "languages": [{"id": 8, "name": "Japanese"}]},
            "customFormatInfo": {"customFormats": [{"id": 18, "name": "VOSTFR"}, {"id": 33, "name": "Opti · VOSTFR seul"}],
                                 "customFormatScore": 10100}}
    assert app.schedule_grab_check(data) == "grab"
    assert webhook[0][1] == {"prise": {"qualite_id": None, "qualite": "Bluray-1080p", "score": 10100,
                                       "formats": ["VOSTFR", "Opti · VOSTFR seul"], "langues": [8]}}


def test_le_jugement_d_une_ligne_de_file():
    ligne = {"quality": {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1}},
             "customFormatScore": 631, "customFormats": [{"id": 18, "name": "VOSTFR"}],
             "languages": [{"id": 1, "name": "English"}]}
    assert app._jugement_arr(ligne) == {"qualite_id": 7, "qualite": "Bluray-1080p", "score": 631,
                                        "formats": ["VOSTFR"], "langues": [1]}
    assert app._jugement_arr({"title": "Sans jugement"}) is None


def test_episode_de_sonarr(webhook):
    data = {"eventType": "Grab", "series": {"id": 494}, "episodes": [{"id": 118, "seasonNumber": 1}],
            "downloadId": DL.upper(), "downloadClientType": "qBittorrent", "release": {"releaseTitle": "Pokemon.S01E18"}}
    assert app.schedule_grab_check(data) == "grab"
    assert webhook == [(("sonarr", 494, [118], DL, "Pokemon.S01E18"), {"prise": None})]


def test_pack_de_saison_regle_4_puis_portee(webhook, monkeypatch):
    monkeypatch.setattr(app, "check_pack_grab", lambda *a, **k: {"decision": "pack-ok", "detrompe": "oeuvre"})
    data = {"eventType": "Grab", "series": {"id": 494}, "downloadId": DL.upper(), "downloadClientType": "qBittorrent",
            "episodes": [{"id": 101, "seasonNumber": 1}, {"id": 102, "seasonNumber": 1}],
            "release": {"releaseTitle": "Pokemon.S01.MULTi"}}
    assert app.schedule_grab_check(data) == "pack"
    assert webhook == [(("sonarr", 494, [101, 102], DL, "Pokemon.S01.MULTi"),
                        {"attente": 0, "detrompeur": False, "prise": None})]


@pytest.mark.parametrize("decision", ["pack-wrong", "pack-replace"])
def test_pack_retire_par_la_regle_4(webhook, monkeypatch, decision):
    monkeypatch.setattr(app, "check_pack_grab", lambda *a, **k: {"decision": decision, "detrompe": "autre"})
    data = {"eventType": "Grab", "series": {"id": 494}, "downloadId": DL.upper(), "downloadClientType": "qBittorrent",
            "episodes": [{"id": 101, "seasonNumber": 1}, {"id": 102, "seasonNumber": 1}],
            "release": {"releaseTitle": "Pokemon.S01.MULTi"}}
    assert app.schedule_grab_check(data) == "pack" and webhook == []


def test_pack_dont_la_regle_4_n_a_pas_lu_les_fichiers(webhook, monkeypatch):
    """Saison 0, magnet : la règle 4 n'a pas passé le détrompeur, le contrôle des prises le passe."""
    monkeypatch.setattr(app, "check_pack_grab", lambda *a, **k: {"decision": "pack-skipped"})
    data = {"eventType": "Grab", "series": {"id": 494}, "downloadId": DL.upper(), "downloadClientType": "qBittorrent",
            "episodes": [{"id": 101, "seasonNumber": 0}, {"id": 102, "seasonNumber": 0}],
            "release": {"releaseTitle": "Pokemon.S00.MULTi"}}
    app.schedule_grab_check(data)
    assert webhook[0][1] == {"attente": 0, "detrompeur": True, "prise": None}


def test_autre_client_que_qbittorrent(webhook):
    data = {"eventType": "Grab", "movie": {"id": 717}, "downloadId": "x", "downloadClientType": "SABnzbd",
            "release": {"releaseTitle": RAY_2004}}
    assert app.schedule_grab_check(data) == "" and webhook == []


# ── Le passage horaire ───────────────────────────────────────────────────────

def test_passage_horaire(monkeypatch):
    maintenant = time.time()
    hashes = {nom: nom * 40 for nom in "abcdef"}
    torrents = {
        hashes["a"]: {"hash": hashes["a"], "added_on": maintenant - 3600, "tags": ""},
        hashes["b"]: {"hash": hashes["b"], "added_on": maintenant - 60, "tags": ""},  # son webhook la juge encore
        hashes["c"]: {"hash": hashes["c"], "added_on": maintenant - 7200, "tags": "cleanup-linker"},
        hashes["d"]: {"hash": hashes["d"], "added_on": maintenant - 9000, "tags": ""},  # déjà jugée
        hashes["e"]: {"hash": hashes["e"], "added_on": maintenant - 86400, "tags": ""},
    }
    app._assist_record(hashes["d"], "sonarr", "d", "grab-ok", "", False, 7)
    vus = []

    def controle(arr, media, episodes, dl, titre, **k):
        vus.append((arr, media, sorted(episodes), dl, k["attente"]))
        return {"download_id": dl, "decision": "grab-oversize", "sortie": dl == hashes["e"]}, True
    monkeypatch.setattr(app, "check_grab", controle)
    monkeypatch.setattr(app, "IMPORT_ASSIST_INUTILE_DRY_RUN", False)
    monkeypatch.setattr(app, "IMPORT_ASSIST_PRISES_DRY_RUN", False)
    file = {h: [{"title": n, "seriesId": 494, "episodeId": 100 + i}, {"title": n, "seriesId": 494, "episodeId": 200}]
            for i, (n, h) in enumerate(hashes.items())}
    verdicts, nouveaux, sortis = app.run_grab_sweep([("sonarr", "u", "k", file)], {"apercu": False, "torrents": torrents})
    # Les plus anciennes d'abord ; ni la récente, ni celle de l'outil, ni celle déjà jugée, ni celle hors qBittorrent.
    assert vus == [("sonarr", 494, [104, 200], hashes["e"], 0), ("sonarr", 494, [100, 200], hashes["a"], 0)]
    assert nouveaux == 2 and sortis == {hashes["e"]}


def test_passage_horaire_limite(monkeypatch):
    maintenant = time.time()
    torrents = {f"{i:040x}": {"added_on": maintenant - 3600 - i, "tags": ""} for i in range(15)}
    monkeypatch.setattr(app, "check_grab", lambda *a, **k: ({"decision": "grab-ok"}, True))
    file = {h: [{"title": h, "movieId": 7}] for h in torrents}
    verdicts, _, _ = app.run_grab_sweep([("radarr", "u", "k", file)], {"apercu": False, "torrents": torrents})
    assert len(verdicts) == app._PRISES_MAX_PAR_PASSAGE


# ── Règle 6 : la course tient ses épisodes tant que son verdict vaut pour elle ──

ORIGINAL, EN_PLUS = "5a" * 20, "5b" * 20


@pytest.fixture
def course():
    with app.get_db() as conn:
        conn.execute("INSERT INTO dead_race (arr, media_id, episodes, original, hashes, tried, last_try) "
                     "VALUES ('sonarr', 7, '[1]', ?, ?, '[]', 0)", (ORIGINAL, json.dumps([ORIGINAL, EN_PLUS])))
    yield
    with app.get_db() as conn:
        conn.execute("DELETE FROM dead_race WHERE original = ?", (ORIGINAL,))


def mort(maintenant):
    return {"progress": 0.2, "added_on": maintenant - 30 * 86400, "last_activity": maintenant - 20 * 86400,
            "state": "stalledDL", "num_seeds": 0, "dlspeed": 0, "downloaded": 1000}


def test_la_version_prise_en_plus_morte_ne_tient_plus_ses_episodes(course):
    """Mushi-Shi S02 : le verdict de la course est noté au nom de l'original, il vaut pour la version en plus."""
    maintenant = time.time()
    torrents = {ORIGINAL: mort(maintenant), EN_PLUS: mort(maintenant)}
    assert not app._dead_waiting(EN_PLUS, torrents, maintenant)
    app._assist_record(ORIGINAL, "sonarr", "Mushi-Shi S02", "dead-wait", "aucune autre version", False, 6)
    assert app._dead_waiting(EN_PLUS, torrents, maintenant)
    # Vivante, la version en plus tient toujours ses épisodes.
    torrents[EN_PLUS] = dict(mort(maintenant), dlspeed=1000)
    assert not app._dead_waiting(EN_PLUS, torrents, maintenant)


def test_hors_course_le_verdict_d_un_autre_ne_compte_pas():
    maintenant = time.time()
    torrents = {ORIGINAL: mort(maintenant), EN_PLUS: mort(maintenant)}
    app._assist_record(ORIGINAL, "sonarr", "x", "dead-wait", "", False, 6)
    assert app._dead_waiting(ORIGINAL, torrents, maintenant)
    assert not app._dead_waiting(EN_PLUS, torrents, maintenant)
