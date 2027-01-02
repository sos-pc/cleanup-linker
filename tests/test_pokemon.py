"""
Le cas Pokémon du 21 novembre 2026. La version Netflix de la saison 1 (« Pokemon The Series ») : Sonarr ne la relie
que par la prise, et elle a retiré l'épisode interdit S01E18 « Beauty and the Beach », ce qui décale tous les suivants.
Rien ne l'importe à sa place : un numéro décalé la rangerait mal. La règle 4 admet les titres que Sonarr connaît quand
il ne reconnaît pas celui du pack partiel, sans rouvrir le piège Monster ni prendre Pokémon Horizons pour la saison 1.
"""
import re
from contextlib import contextmanager

import pytest
from faux import FauxQbit, faux_arr

import app

SERIE = 494
DL = "0c1ec103" + "0" * 32


# ── Règles 1 et 2 : une release qui ne porte aucun titre connu de la série ───

@pytest.mark.parametrize("arr", ["sonarr", "radarr"])
def test_sans_identite_confirmee_rien_n_est_importe(monkeypatch, arr):
    """Sans titre de la série dans le nom, la règle 2 dit pourquoi elle s'arrête ; ni renommage, ni import."""
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "history"): {"records": [{"eventType": "grabbed", "sourceTitle": "Pokemon.The.Series.S01.MULTi.FRENCH.1080p.NF.WEB-BTT",
                                          "date": "2026-11-21T09:58:00Z"}]},
        ("GET", "parse"): {},
        ("GET", f"series/{SERIE}"): {"id": SERIE, "title": "Pokémon", "year": 1997, "tmdbId": 60572,
                                     "firstAired": "1997-04-01T00:00:00Z", "ended": False},
        ("GET", f"movie/{SERIE}"): {"id": SERIE, "title": "Pokémon", "year": 1997, "tmdbId": 60572},
    }, []))
    monkeypatch.setattr(app, "_suspects", lambda dl: [])
    monkeypatch.setattr(app, "_id_confirmee", lambda *a: "aucun titre connu de Pokémon dans le nom")
    ctx = {"torrents": {}, "categories": {}, "dry_run": False, "apercu": False, "ecartees": {}}

    def ecarte(raison, regle, dry):
        return {"decision": "ignored", "reason": raison}, True

    records = [{"downloadId": DL.upper(), "episodeId": 2015, "title": "Pokemon"}]
    torrent = {"hash": DL, "name": "Pokemon.The.Series.S01.Indigo.League.MULTi.1080p.NF.WEB.DDP.AV1-BTT"}
    verdict, _ = app._misnamed(arr, "u", "k", DL, records, torrent, SERIE, ctx, {}, ecarte)
    assert verdict == {"decision": "ignored", "reason": "aucun titre connu de Pokémon dans le nom"}


def test_un_pack_importe_en_partie_reste_dans_la_file(monkeypatch, tmp_path):
    """Une vidéo sur huit a son lien dans la bibliothèque : la règle 1 ne sort pas le téléchargement de la file."""
    dossier = tmp_path / "Pokemon.The.Series.S01.Indigo.League.MULTi.1080p.NF.WEB.DDP.AV1-BTT"
    dossier.mkdir()
    videos = []
    for n in range(15, 23):
        videos.append(dossier / f"Pokemon.The.Series.Indigo.League.S01E{n:02d}.MULTi.1080p.NF.WEB.DDP.AV1-BTT.mkv")
        videos[-1].write_bytes(b"x")
    torrent = {"hash": DL, "name": dossier.name, "content_path": str(dossier), "save_path": str(tmp_path), "progress": 1}
    ctx = {"torrents": {DL: torrent}, "categories": {}, "dry_run": False, "apercu": False, "ecartees": {}}
    records = [{"episodeId": 2000 + n, "seriesId": SERIE, "downloadId": DL.upper(), "title": dossier.name}
               for n in range(15, 24)]
    verdict, _ = app._assist_download("sonarr", "u", "k", DL, records, [], {SERIE: {videos[0].stat().st_ino}}, ctx)
    assert verdict["reason"] == "1/8 vidéo(s) dans la bibliothèque"


# ── Règle 4 : titres admis pour un pack complet ──────────────────────────────

POKEMON = {"id": SERIE, "title": "Pokémon", "qualityProfileId": 7, "alternateTitles": [
    {"title": "Pokemon", "seasonNumber": -1}, {"title": "Pokemon Indigo League", "sceneSeasonNumber": 1},
    {"title": "Pokemon Horizons", "sceneSeasonNumber": 25}]}
MONSTER = {"id": 459, "title": "Monster", "qualityProfileId": 7, "alternateTitles": [
    {"title": "Monster The Lizzie Borden Story", "seasonNumber": -1}]}


def lecture(titre):
    """Le parseur de Sonarr, réduit : il ne reconnaît pas « Pokemon The Series »."""
    serie_lue = re.split(r"\.S\d\d", titre)[0].replace(".", " ")
    connue = {"Pokemon": SERIE, "Pokemon Horizons": SERIE, "Monster": 459, "Monster The Lizzie Borden Story": 459}
    m = re.search(r"S(\d\d)E(\d\d)", titre)
    serie = {"id": connue[serie_lue]} if serie_lue in connue else None
    if m:
        return {"series": serie, "episodes": [{"id": 3000 + int(m.group(2)), "seasonNumber": 1}],
                "parsedEpisodeInfo": {"seriesTitle": serie_lue, "seasonNumber": 1, "episodeNumbers": [int(m.group(2))]}}
    return {"series": serie, "customFormatScore": 110, "customFormats": [],
            "parsedEpisodeInfo": {"seriesTitle": serie_lue, "seasonNumber": 1, "fullSeason": True,
                                  "quality": {"quality": {"id": 3}}}}


@pytest.fixture
def prowlarr(monkeypatch):
    etat = {"titre": ""}
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "parse"): lambda kw: lecture(kw["params"]["title"]),
        ("GET", "qualityprofile/7"): {"items": [{"quality": {"id": 3}, "allowed": True}], "minFormatScore": -20,
                                      "formatItems": []},
    }, []))
    monkeypatch.setattr(app, "PROWLARR_URL", "http://prowlarr.invalid")
    monkeypatch.setattr(app, "PROWLARR_API_KEY", "tests")
    monkeypatch.setattr(app, "_prowlarr_search", lambda requete: [
        {"title": etat["titre"], "protocol": "torrent", "downloadUrl": "http://prowlarr.invalid/1", "seeders": 9,
         "indexer": "C411"}])
    def torrent(lien):
        noms = [f"{etat['titre'].split('.S01')[0]}.S01E{n:02d}.mkv" for n in range(1, 4)]
        return app._bencode({"info": {"name": etat["titre"], "piece length": 16384, "pieces": b"\0" * 20,
                                      "files": [{"length": 1000, "path": [n]} for n in noms]}})

    monkeypatch.setattr(app, "_fetch_torrent", torrent)
    qb = FauxQbit()

    @contextmanager
    def session():
        yield qb

    monkeypatch.setattr(app, "qbit_session", session)
    return etat


def candidat(prowlarr, serie, partiel, complet):
    prowlarr["titre"] = complet
    profil = app._quality_profile("u", "k", 7)
    ref = app._release_ref("u", "k", partiel, profil)
    episodes = [{"id": 3000 + n, "seasonNumber": 1, "episodeNumber": n} for n in range(1, 4)]
    cands, ecartes = app._pack_candidates("u", "k", serie, 1, episodes, {3001, 3002, 3003}, ref, profil, set())
    return next(iter(cands), None), ecartes


def test_titre_du_partiel_inconnu_de_sonarr_les_siens_sont_admis(prowlarr):
    cand, ecartes = candidat(prowlarr, POKEMON, "Pokemon.The.Series.S01.MULTi.1080p.NF.WEB-BTT", "Pokemon.S01.MULTi.1080p.WEB-GRP")
    assert cand is not None and cand["title"] == "Pokemon.S01.MULTi.1080p.WEB-GRP"


def test_monster_reste_protege(prowlarr):
    """« Monster The Lizzie Borden Story » est un titre que Sonarr connaît : il reste seul juge."""
    cand, ecartes = candidat(prowlarr, MONSTER, "Monster.The.Lizzie.Borden.Story.S01.1080p.WEB-GRP", "Monster.S01.1080p.WEB-GRP")
    assert cand is None and any("sous un autre titre" in e for e in ecartes)


def test_horizons_n_est_pas_la_saison_1_de_pokemon(prowlarr):
    cand, ecartes = candidat(prowlarr, POKEMON, "Pokemon.The.Series.S01.MULTi.1080p.NF.WEB-BTT", "Pokemon.Horizons.S01.1080p.WEB-GRP")
    assert cand is None and any("sous un autre titre" in e for e in ecartes)


def test_requetes_de_pack_de_la_bonne_saison_sans_accents():
    serie = dict(POKEMON, alternateTitles=POKEMON["alternateTitles"] + [
        {"title": "Pokemon Johto League Champions", "sceneSeasonNumber": 4}])
    assert app._pack_queries(serie, 4) == ["Pokemon S04", "Pokemon Johto League Champions S04"]
    assert app._pack_queries(serie, 1) == ["Pokemon S01", "Pokemon Indigo League S01"]
