"""Détrompeur des règles 2, 4 et 6 : une release désigne-t-elle ce média, ou une autre œuvre du même titre ?"""
import pytest
import requests

import app
from faux import Rep, faux_arr

# ── Les œuvres, telles que Seerr (TMDB) et les *arr les donnent ──────────────


def serie(ident, titre, annee, tmdb, premiere, derniere=None, alias=(), tvdb=None):
    return {"id": ident, "title": titre, "year": annee, "tmdbId": tmdb, "tvdbId": tvdb, "firstAired": premiere,
            "lastAired": derniere, "ended": derniere is not None, "alternateTitles": [{"title": a} for a in alias]}


def film(ident, titre, annee, tmdb, sortie, alias=()):
    return {"id": ident, "title": titre, "year": annee, "tmdbId": tmdb, "inCinemas": sortie,
            "alternateTitles": [{"title": a} for a in alias]}


def tv(ident, nom, date, votes):
    return {"mediaType": "tv", "id": ident, "name": nom, "originalName": nom, "firstAirDate": date, "voteCount": votes}


def movie(ident, titre, date, votes):
    return {"mediaType": "movie", "id": ident, "title": titre, "originalTitle": titre, "releaseDate": date,
            "voteCount": votes}


KENSHIN_1996 = serie(507, "Rurouni Kenshin", 1996, 45845, "1996-01-10T00:00:00Z", "1998-09-08T00:00:00Z")
KENSHIN_2023 = serie(333, "Rurouni Kenshin (2023)", 2023, 210879, "2023-07-07T00:00:00Z",
                     alias=("Rurouni Kenshin", "Rurouni Kenshin - Meiji Kenkaku Romantan (2023)"))
KENSHIN = [tv(45845, "Rurouni Kenshin", "1996-01-10", 842), tv(210879, "Rurouni Kenshin", "2023-07-07", 156),
           movie(127533, "Rurouni Kenshin", "2012-08-25", 1300)]
KENSHIN_FICHES = {"tv/210879": {"numberOfEpisodes": 47, "inProduction": True, "status": "Returning Series",
                                "seasons": [{"seasonNumber": 1, "episodeCount": 24}, {"seasonNumber": 2, "episodeCount": 23}]}}

POKEMON = serie(494, "Pokémon", 1997, 60572, "1997-04-01T00:00:00Z", tvdb=76703,
                alias=("Pokémon: Indigo League", "Pokemon Horizons", "Pokemon Horizons The Series",
                       "Pocket Monsters (2023)", "Pocket Monsters Horizons"))
POKEMONS = [tv(60572, "Pokémon", "1997-04-01", 2329), tv(220150, "Pokémon Horizons: The Series", "2023-04-14", 120),
            movie(10228, "Pokémon: The First Movie", "1998-07-18", 2000)]

RANMA = serie(330, "Ranma ½", 1989, 21730, "1989-04-15T00:00:00Z", "1992-09-25T00:00:00Z", alias=("Ranma 1/2 (1989)",))
RANMAS = [tv(21730, "Ranma ½", "1989-04-15", 1562), tv(260000, "Ranma1/2", "2024-10-06", 208)]

NINJA_SERIE = serie(289, "Ninja Scroll: The Series", 2003, 4561, "2003-04-11T00:00:00Z", "2003-09-26T00:00:00Z",
                    alias=("Ninja Scroll",))
NINJAS = [tv(4561, "Ninja Scroll: The Series", "2003-04-11", 77), movie(14282, "Ninja Scroll", "1993-06-05", 806)]

MONSTER = serie(475, "Monster", 2004, 30981, "2004-04-07T00:00:00Z", "2005-09-27T00:00:00Z")
MONSTERS = [tv(30981, "Monster", "2004-04-07", 886), tv(67146, "Monster", "2016-03-28", 8),
            movie(1050035, "Monster", "2023-06-02", 1023)]
MONSTER_NETFLIX = serie(459, "Monster", 2022, 299939, "2022-09-21T00:00:00Z", tvdb=389492,
                        alias=("Dahmer", "Monster The Jeffrey Dahmer Story", "Monster The Lizzie Borden Story"))
DAHMER = tv(113988, "DAHMER - Monster: The Jeffrey Dahmer Story", "2022-09-21", 1900)
ANTHOLOGIE = [tv(299939, "Monster: The Lizzie Borden Story", "2026-10-02", 40), DAHMER, *MONSTERS]

GHOSTS_UK = serie(280, "Ghosts", 2019, 87917, "2019-04-15T00:00:00Z", "2023-12-25T00:00:00Z")
GHOSTS_US = serie(279, "Ghosts (US)", 2021, 128839, "2021-10-07T00:00:00Z", alias=("Ghosts 2021", "Ghosts (2021)", "Ghosts"))
GHOSTS = [tv(87917, "Ghosts", "2019-04-15", 289), tv(128839, "Ghosts", "2021-10-07", 530)]

WHAT_IF = serie(191, "What If…?", 2021, 91363, "2021-08-11T00:00:00Z", alias=("What If 2021", "What If"))
WHAT_IFS = [tv(91363, "What If...?", "2021-08-11", 4796), tv(155555, "What if ...?", "2021-03-01", 3)]
UNE_SAISON = {"tv/155555": {"numberOfEpisodes": 10, "inProduction": False, "status": "Ended",
                            "lastAirDate": "2021-05-01", "seasons": [{"seasonNumber": 1, "episodeCount": 10}]}}

ONE_PIECE = serie(240, "One Piece", 1999, 37854, "1999-10-20T00:00:00Z", tvdb=81797)
ONE_PIECES = [tv(37854, "One Piece", "1999-10-20", 5685), tv(111110, "ONE PIECE", "2023-08-31", 2015)]
ONE_PIECE_FICHES = {"tv/111110": {"numberOfEpisodes": 16, "inProduction": True, "status": "Returning Series",
                                  "seasons": [{"seasonNumber": 1, "episodeCount": 8},
                                              {"seasonNumber": 2, "episodeCount": 8}]}}

DRAGON_BALL = serie(153, "Dragon Ball", 1986, 12609, "1986-02-26T00:00:00Z", "1989-04-19T00:00:00Z")
DRAGON_BALL_Z = serie(154, "Dragon Ball Z", 1989, 12971, "1989-04-26T00:00:00Z", "1996-01-31T00:00:00Z")
DRAGON_BALLS = [tv(12609, "Dragon Ball", "1986-02-26", 3517), tv(12971, "Dragon Ball Z", "1989-04-26", 5098),
                tv(61709, "Dragon Ball Z Kai", "2009-04-05", 846)]

OFFICE_US = serie(361, "The Office (US)", 2005, 2316, "2005-03-24T00:00:00Z", "2013-05-16T00:00:00Z",
                  alias=("The Office",))
OFFICES = [tv(2316, "The Office", "2005-03-24", 5808), tv(2996, "The Office", "2001-07-09", 1035),
           tv(239555, "The Office", "2024-10-18", 44)]
OFFICE_FICHES = {
    "tv/2316": {"name": "The Office", "originalName": "The Office"},
    "tv/2996": {"numberOfEpisodes": 14, "inProduction": False, "status": "Ended", "lastAirDate": "2003-12-27",
                "seasons": [{"seasonNumber": 0, "episodeCount": 2}, {"seasonNumber": 1, "episodeCount": 6},
                            {"seasonNumber": 2, "episodeCount": 6}]},
    "tv/239555": {"numberOfEpisodes": 8, "inProduction": False, "status": "Ended", "lastAirDate": "2024-12-06",
                  "seasons": [{"seasonNumber": 1, "episodeCount": 8}]},
}

BLOOD_REIGN = serie(505, "Blood Reign: Curse of the Yoma", 1989, 5550, "1989-07-21T00:00:00Z", "1989-07-21T00:00:00Z")
BLOOD_REIGNS = [tv(5550, "Blood Reign: Curse of the Yoma", "1989-07-21", 5),
                movie(7770, "Blood Reign: Curse of the Yoma", "1989-04-15", 20)]

RAY_GUNN = film(717, "Ray Gunn", 2026, 1234, "2026-08-01T00:00:00Z")
RAYS = [movie(1234, "Ray Gunn", "2026-08-01", 10), movie(1677, "Ray", "2004-10-29", 2000)]

BUG = film(90, "Bug", 2007, 9000, "2006-05-19T00:00:00Z")
BUGS = [movie(9000, "Bug", "2006-05-19", 700), movie(9001, "Bug", "1975-06-18", 40)]

INTERSTELLA = film(599, "Interstella 5555: The 5tory of the 5ecret 5tar 5ystem", 2003, 11049, "2003-05-28T00:00:00Z",
                   alias=("Interstella 5555",))
INTERSTELLAS = [movie(11049, "Interstella 5555: The 5tory of the 5ecret 5tar 5ystem", "2003-05-28", 557)]

TEDDY = film(551, "Teddy", 2020, 640001, "2020-07-15T00:00:00Z")
TEDDYS = [movie(640001, "Teddy", "2020-07-15", 300), movie(587186, "Teddy", "2021-03-12", 40)]
TEDDYS_2022 = [movie(640001, "Teddy", "2020-07-15", 300), movie(700003, "Teddy", "2022-05-01", 40)]

UTOPIA = serie(364, "Utopia", 2013, 46511, "2013-01-15T00:00:00Z", "2014-08-12T00:00:00Z")
# Une série du même titre, partie un an plus tôt : sa deuxième saison serait de 2013.
UTOPIAS = [tv(46511, "Utopia", "2013-01-15", 900), tv(700002, "Utopia", "2012-09-01", 200)]

HIGH_NOON = film(404, "High Noon", 1952, 288, "1952-07-24T00:00:00Z")
HIGH_NOONS = [movie(288, "High Noon", "1952-07-24", 1800), movie(999001, "High Noon", "", 0)]
HIGH_NOONS_CONNU = [movie(288, "High Noon", "1952-07-24", 1800), movie(999002, "High Noon", "", 500)]


@pytest.fixture
def seerr(monkeypatch):
    """
    Un faux Seerr : chaque recherche rend ces résultats, ou ceux propres à son texte
    (`par_requete`) ; chaque fiche se lit par sa route (404 sinon), ou lève son erreur.
    """
    etat = {"resultats": [], "par_requete": {}, "fiches": {}, "recherches": [], "panne": False}

    def recherche(requete, langue):
        etat["recherches"].append((requete, langue))
        if etat["panne"]:
            raise requests.ConnectionError("Seerr injoignable")
        return [dict(r) for r in etat["par_requete"].get(requete, etat["resultats"])]

    def fiche(route, **params):
        if route not in etat["fiches"]:
            raise requests.HTTPError("404", response=Rep(code=404))
        if isinstance(etat["fiches"][route], Exception):
            raise etat["fiches"][route]
        return etat["fiches"][route]

    monkeypatch.setattr(app, "SEERR_URL", "http://seerr.invalid")
    monkeypatch.setattr(app, "SEERR_API_KEY", "tests")
    monkeypatch.setattr(app, "_seerr_search", recherche)
    monkeypatch.setattr(app, "_seerr_get", fiche)
    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "episode"): [], ("GET", "series"): []}, []))
    return etat


def juger(etat, arr, media, noms, resultats, fiches=None, par_requete=None, **kwargs):
    etat["resultats"], etat["fiches"], etat["par_requete"] = resultats, fiches or {}, par_requete or {}
    return app._detrompeur(arr, media, noms, {}, **kwargs)


# ── Verdicts ─────────────────────────────────────────────────────────────────

CAS = [
    # (média, autres œuvres, fiches, nom de la release, publiée le, verdict attendu)
    # Pokémon Horizons, une série pour TMDB, est une saison de Pokémon pour TVDB, que suit Sonarr :
    # ses titres alternatifs la nomment, et TMDB ne la rattache à aucune autre série de TVDB.
    (POKEMON, POKEMONS, {}, "Pokemon.Horizons.The.Series.S01E18.MULTi.1080p.WEB", "2024-03-01", "oeuvre"),
    (POKEMON, POKEMONS, {}, "Pokemon.S25E18.FRENCH.1080p.WEB", "2024-03-01", "oeuvre"),
    # Une série de TVDB à elle : un titre alternatif ne suffit plus à la ranger sous Pokémon.
    (POKEMON, POKEMONS, {"tv/220150": {"externalIds": {"tvdbId": 421069}}},
     "Pokemon.Horizons.The.Series.S01E18.MULTi.1080p.WEB", "2024-03-01", "ambigu"),
    # L'anthologie Monster : Dahmer en est une saison pour TVDB, quel que soit le nom de sa release.
    (MONSTER_NETFLIX, ANTHOLOGIE, {}, "DAHMER.Monster.The.Jeffrey.Dahmer.Story.S01E01.MULTi.1080p.NF.WEB",
     "2022-10-01", "oeuvre"),
    (MONSTER_NETFLIX, ANTHOLOGIE, {}, "Monster.The.Jeffrey.Dahmer.Story.S01.MULTi.1080p.NF.WEB", "2022-10-01", "oeuvre"),
    # Le remake de 2023 porte le même titre que la série de 1996.
    (KENSHIN_1996, KENSHIN, KENSHIN_FICHES, "Rurouni.Kenshin.S01.MULTi.1080p.WEB", "2024-05-01", "ambigu"),
    (KENSHIN_1996, KENSHIN, KENSHIN_FICHES, "Rurouni.Kenshin.2023.S01.MULTi.1080p.WEB", "2024-05-01", "autre"),
    (KENSHIN_1996, KENSHIN, KENSHIN_FICHES, "Rurouni.Kenshin.S01.1996.MULTi.DVDRip", "2024-05-01", "oeuvre"),
    # Publiée avant le remake : elle ne peut pas en être.
    (KENSHIN_1996, KENSHIN, KENSHIN_FICHES, "Rurouni.Kenshin.S01E05.FRENCH.DVDRip-hchcsen", "2010-02-01", "oeuvre"),
    # Publiée des années avant la sortie du média : c'est l'autre œuvre.
    (KENSHIN_2023, KENSHIN, KENSHIN_FICHES, "Rurouni.Kenshin.S01E05.FRENCH.DVDRip", "2010-02-01", "autre"),
    (RANMA, RANMAS, {}, "[New-raws] Ranma 1/2 - 05 [1080p]", "2024-11-01", "ambigu"),
    (RANMA, RANMAS, {}, "Ranma.1.2.2024.S01E05.1080p.WEB", "2024-11-01", "autre"),
    (RANMA, RANMAS, {}, "Ranma.1.2.S01E05.FRENCH.DVDRip", "2015-01-01", "oeuvre"),
    # Un film du même titre que la série : l'année, ou des épisodes, les distinguent.
    (NINJA_SERIE, NINJAS, {}, "Ninja.Scroll.1993.MULTi.1080p.BluRay", None, "autre"),
    (NINJA_SERIE, NINJAS, {}, "Ninja.Scroll.MULTi.1080p.BluRay", None, "ambigu"),
    (NINJA_SERIE, NINJAS, {}, "Ninja.Scroll.E01-13.MULTi.1080p", None, "oeuvre"),
    (NINJA_SERIE, NINJAS, {}, "Ninja.Scroll.The.Series.S01.MULTi.1080p", None, "oeuvre"),
    # Un homonyme ancien et presque inconnu ne fait pas douter ; un film non plus, face à des épisodes.
    (MONSTER, MONSTERS, {}, "Monster.S01E05.MULTi.1080p", "2026-11-01", "oeuvre"),
    (MONSTER, MONSTERS, {}, "Monster.2023.MULTi.1080p.WEB", "2026-11-01", "autre"),
    # Publiée en 2017, l'homonyme de 2016 était récent : il compte.
    (MONSTER, MONSTERS, {}, "Monster.S01E05.MULTi.1080p", "2017-01-01", "ambigu"),
    # L'année du nom est celle de l'autre série, pas celle du média.
    (GHOSTS_UK, GHOSTS, {}, "Ghosts.2021.S03E01.1080p.WEB", "2024-01-01", "autre"),
    (GHOSTS_UK, GHOSTS, {}, "Ghosts.S03E01.1080p.WEB", "2024-01-01", "ambigu"),
    # Lue dans un titre alternatif de Sonarr (« Ghosts 2021 »), l'année du nom reste celle du média.
    (GHOSTS_US, GHOSTS, {}, "Ghosts.2021.S05.MULTi.1080p.NF.WEB.H265-BYOR", "2025-11-01", "oeuvre"),
    # Un autre « What If » de 2021 : même titre, même année ; sa saison unique l'écarte d'une saison 2.
    (WHAT_IF, WHAT_IFS, {}, "What.If.2021.S02.MULTi.HDR.DV.2160p.WEB.H265-FW", "2023-12-22", "ambigu"),
    (WHAT_IF, WHAT_IFS, UNE_SAISON, "What.If.2021.S02.MULTi.HDR.DV.2160p.WEB.H265-FW", "2023-12-22", "oeuvre"),
    # Un numéro absolu de quatre chiffres : la série de 2023 n'a pas tant d'épisodes.
    (ONE_PIECE, ONE_PIECES, ONE_PIECE_FICHES, "One.Piece.E1063.MULTI.CUSTOM.WEBRip.1080p.HEVC-Nocto.mkv",
     "2025-06-01", "oeuvre"),
    (ONE_PIECE, ONE_PIECES, ONE_PIECE_FICHES, "One.Piece.S01E05.MULTi.1080p.NF.WEB", "2025-06-01", "ambigu"),
    # Sans marque, juste après le titre, il en est un aussi.
    (ONE_PIECE, ONE_PIECES, ONE_PIECE_FICHES, "[OECUF] One Piece - 1155 VOSTFR [1080p WEB x264 AAC].mkv",
     "2025-12-01", "oeuvre"),
    # Sauf « 1080 », lu comme une résolution sans son « p » : rien ne distingue alors l'épisode 1080.
    (ONE_PIECE, ONE_PIECES, ONE_PIECE_FICHES, "[Erai-raws] One Piece - 1080 [1080p]", "2023-10-01", "ambigu"),
    # Une lettre seule distingue deux titres : le « Z » de Dragon Ball Z.
    (DRAGON_BALL, DRAGON_BALLS, {}, "Dragon.Ball.FRENCH.1080p.WEBRip.CR.x265.10bits.AAC-Amen", "2024-01-01", "oeuvre"),
    (DRAGON_BALL, DRAGON_BALLS, {}, "Dragon.Ball.Z.S01E05.FRENCH.1080p.WEBRip", "2024-01-01", "autre"),
    (DRAGON_BALL_Z, DRAGON_BALLS, {}, "Dragon.Ball.Z.S01E05.FRENCH.1080p.WEBRip", "2024-01-01", "oeuvre"),
    (DRAGON_BALL_Z, DRAGON_BALLS, {}, "Dragon.Ball.Z.Kai.Integrale.MULTI.BDRip.Collector.1080p.x264.AC3-LILAS",
     "2024-01-01", "autre"),
    # La saison nommée dépasse celles des homonymes.
    (OFFICE_US, OFFICES, OFFICE_FICHES, "The.Office.S05E01.1080p.WEB", "2025-01-01", "oeuvre"),
    (OFFICE_US, OFFICES, OFFICE_FICHES, "The.Office.S02E01.1080p.WEB", "2025-01-01", "ambigu"),
    (OFFICE_US, OFFICES, OFFICE_FICHES, "The.Office.US.S02E01.1080p.WEB", "2025-01-01", "oeuvre"),
    # L'année exacte du média ne l'emporte que sur un film : « 2013 » peut être l'année de la
    # deuxième saison de l'autre série, partie en 2012.
    (UTOPIA, UTOPIAS, {}, "Utopia.S02.2013.1080p.WEB", "2014-01-01", "ambigu"),
    # Le même OAV édité en série et en film n'est pas un homonyme.
    (BLOOD_REIGN, BLOOD_REIGNS, {}, "Blood.Reign.Curse.of.the.Yoma.1989.DVDRip", None, "oeuvre"),
]


@pytest.mark.parametrize("media, resultats, fiches, nom, publie, attendu", CAS)
def test_verdicts(seerr, media, resultats, fiches, nom, publie, attendu):
    v = juger(seerr, "sonarr", media, [nom], resultats, fiches, publie=publie)
    assert v.sens == attendu, v.raison


@pytest.mark.parametrize("media, resultats, nom, attendu", [
    (RAY_GUNN, RAYS, "Ray.2004.MULTi.1080p.BluRay", "rien"),
    (RAY_GUNN, RAYS, "Ray.Gunn.2026.MULTi.1080p.WEB", "oeuvre"),
    # Ancien et presque inconnu, l'homonyme compte quand le nom porte son année.
    (BUG, BUGS, "Bug.1975.1080p.BluRay", "autre"),
    (BUG, BUGS, "Bug.2006.1080p.BluRay", "oeuvre"),
    # Une année qu'aucune œuvre du même titre ne porte : le nom se trompe peut-être (l'année de l'album).
    (INTERSTELLA, INTERSTELLAS, "Interstella 5555 - Daft Punk (2001) 1080p BluRay x264 DTS-HDMA.mkv", "ambigu"),
    (INTERSTELLA, INTERSTELLAS, "Interstella.5555.2003.1080p.BluRay.x264", "oeuvre"),
    # L'année exacte du média l'emporte sur celle d'un film homonyme à un an près ; pas l'inverse.
    (TEDDY, TEDDYS, "Teddy.2020.VOF.1080p.BluRay.x265.DTS-HD.MA.5.1-NOTAG.mkv", "oeuvre"),
    (TEDDY, TEDDYS, "Teddy.2021.1080p.WEB", "ambigu"),
    (TEDDY, TEDDYS, "Teddy.1080p.BluRay", "ambigu"),
    # Exacte : 2021 est à un an du média comme du film de 2022.
    (TEDDY, TEDDYS_2022, "Teddy.2021.1080p.WEB", "ambigu"),
    # Sans date ni vote, un homonyme n'est pas sorti, ou si peu connu que TMDB l'ignore : pas de doute.
    (HIGH_NOON, HIGH_NOONS, "High Noon (1952) MULTi VFI 2160p 10bit 4KLight DV HDR BluRay DDP 1.0 x265-QTZ.mkv",
     "oeuvre"),
    (HIGH_NOON, HIGH_NOONS, "High.Noon.MULTi.1080p.BluRay", "oeuvre"),
    (HIGH_NOON, HIGH_NOONS_CONNU, "High.Noon.MULTi.1080p.BluRay", "ambigu"),
])
def test_verdicts_films(seerr, media, resultats, nom, attendu):
    assert juger(seerr, "radarr", media, [nom], resultats).sens == attendu


DAHMER_SEUL = {"monster the jeffrey dahmer story": [DAHMER]}


def test_nom_qui_allonge_le_titre(seerr):
    """
    « Monster » ne trouve pas Dahmer en première page : le nom allongé de la release est
    cherché tel quel, et la fin du titre TMDB, après son tiret, s'y lit (pack Dahmer
    rangé sous l'anime Monster en novembre 2026).
    """
    for nom in ("Monster.The.Jeffrey.Dahmer.Story.S01E01.MULTi.1080p.NF.WEB", "DAHMER.Monster.The.Jeffrey.Dahmer.Story.S01"):
        v = juger(seerr, "sonarr", MONSTER, [nom], MONSTERS, par_requete=DAHMER_SEUL, publie="2022-10-01")
        assert v.sens == "autre", v.raison
        assert "DAHMER" in v.raison
    # Cherché une fois : les œuvres d'un nom allongé sont gardées.
    assert seerr["recherches"].count(("monster the jeffrey dahmer story", "en")) == 1


def test_nom_qui_n_allonge_pas_le_titre(seerr):
    """Après le titre, la numérotation, une édition ou des mots vides : rien de plus à chercher."""
    for nom in ("Monster.S01E05.MULTi.1080p", "Monster.The.Integrale.MULTi", "Monster.Uncut.Edition.S01"):
        juger(seerr, "sonarr", MONSTER, [nom], MONSTERS, par_requete=DAHMER_SEUL, publie="2026-11-01")
    assert {r for r, _ in seerr["recherches"]} == {"Monster"}


def test_une_autre_oeuvre_nommee_l_emporte(seerr):
    """Le titre de la release nomme Dahmer ; le nom du torrent, plus court, ne dit rien de plus."""
    v = juger(seerr, "sonarr", MONSTER, ["Monster.The.Jeffrey.Dahmer.Story.S01E01.MULTi", "Monster S01E01"], MONSTERS,
              par_requete=DAHMER_SEUL, publie="2022-10-01")
    assert v.sens == "autre"
    assert "DAHMER" in v.raison


def test_partie_de_la_serie_seerr_en_panne(seerr):
    """La fiche d'une partie possible est illisible (Seerr en panne) : on ne sait pas, on attend."""
    panne = requests.HTTPError("503", response=Rep(code=503))
    v = juger(seerr, "sonarr", POKEMON, ["Pokemon.Horizons.The.Series.S01E18"], POKEMONS, {"tv/220150": panne})
    assert v.sens == "inconnu"
    assert app._homonymes_cache == {}


def test_titres_tmdb():
    assert app._titres_tmdb(["DAHMER - Monster: The Jeffrey Dahmer Story", "Star Wars – Andor", ""]) == (
        "DAHMER - Monster: The Jeffrey Dahmer Story", "Monster: The Jeffrey Dahmer Story", "Star Wars – Andor")


def test_titre_allonge():
    def allonge(titres, nom):
        return app._lire_titres(titres, app._facons_nom(nom)).allonge
    assert allonge(["Monster"], "Monster.The.Jeffrey.Dahmer.Story.S01E01.MULTi") == "monster the jeffrey dahmer story"
    assert allonge(["Blade Runner"], "Blade.Runner.The.Final.Cut.1982.1080p") == ""
    assert allonge(["Pokémon"], "Pokemon.S01E01.MULTi") == ""


def test_lettres_seules():
    assert app._lettres_titre("Dragon Ball Z") == ["z"]
    assert app._lettres_titre("Rocky V") == ["5"]
    assert app._lettres_titre("A Quiet Place") == []
    assert app._lettres_titre("Marvel's Agents of S.H.I.E.L.D.") == ["s", "h", "1", "l", "d"]
    facons = app._facons_nom("Rocky.V.1990.1080p.BluRay")
    assert app._lire_titres(["Rocky V"], facons).precision == 2
    assert app._lire_titres(["Rocky V"], app._facons_nom("Rocky.1976.1080p"), lettres=True) is None
    # Sans exiger ses lettres, le titre se lit quand même, sans elles.
    assert app._lire_titres(["Rocky V"], app._facons_nom("Rocky.1976.1080p")).precision == 1


def test_annee_lue_dans_le_titre():
    lu = app._lire_titres(["What If…?", "What If 2021"], app._facons_nom("What.If.2021.S02.MULTi"))
    assert (lu.precision, lu.annees, lu.annees_titre) == (3, (), (2021,))


def test_numero_absolu():
    assert app._numerotation("One Piece E1115 VOSTFR 1080p WEB x264 AAC.mkv", ["One Piece"]) == (True, 1115, 0)
    # Une somme de contrôle n'est pas un numéro.
    assert app._numerotation("[Groupe] One Piece [1080p][E1234ABC].mkv", ["One Piece"])[1] == 0


@pytest.mark.parametrize("nom, numero", [
    ("[OECUF] One Piece - 1155 VOSTFR [1080p WEB x264 AAC].mkv", 1155),
    ("[Kaerizaki-Fansub] One Piece 1144 VOSTFR FHD (1920x1080).mp4", 1144),
    ("One.Piece.1000-1100.VOSTFR.1080p", 1000),
    # Une année, une résolution sans son « p », un nombre qui ne suit pas le titre : pas un numéro.
    ("One.Piece.2023.S01.MULTi.1080p.WEB", 0),
    ("One.Piece.1080.WEB.x264", 0),
    ("One.Piece.FRENCH.1155.WEB", 0),
    ("[Erai-raws] Naruto - 1155 [1080p]", 0),
])
def test_numero_apres_titre(nom, numero):
    assert app._numero_apres_titre(nom, ["One Piece"]) == numero
    # Pour une série seulement : sans marque, un nombre ne dit pas d'un film qu'il a des épisodes.
    assert app._numerotation(nom, ["One Piece"], absolus=True)[1] == numero
    if numero:
        assert app._numerotation(nom, ["One Piece"]) == (False, 0, 0)


def test_seerr_injoignable(seerr):
    seerr["panne"] = True
    assert juger(seerr, "sonarr", KENSHIN_1996, ["Rurouni.Kenshin.S01.MULTi"], KENSHIN).sens == "inconnu"
    assert app._homonymes_cache == {}  # rien de gardé : on redemandera


def test_sans_seerr(monkeypatch):
    """
    Sans Seerr, aucune autre œuvre n'est connue : une année qui n'est pas celle du média
    fait douter, une publication des années avant sa sortie condamne.
    """
    monkeypatch.setattr(app, "SEERR_URL", "")
    assert app._detrompeur("sonarr", KENSHIN_1996, ["Rurouni.Kenshin.S01.MULTi"], {}).sens == "oeuvre"
    assert app._detrompeur("sonarr", KENSHIN_1996, ["Rurouni.Kenshin.2023.S01.MULTi"], {}).sens == "ambigu"
    assert app._detrompeur("sonarr", KENSHIN_2023, ["Rurouni.Kenshin.S01.MULTi"], {},
                           publie="2010-02-01").sens == "autre"


def test_homonymes_gardes(seerr):
    """Les homonymes d'un média sont cherchés une fois, ses titres propres d'abord."""
    juger(seerr, "sonarr", OFFICE_US, ["The.Office.S05E01"], OFFICES, OFFICE_FICHES)
    juger(seerr, "sonarr", OFFICE_US, ["The.Office.S02E01"], OFFICES, OFFICE_FICHES)
    requetes = [r for r, _ in seerr["recherches"]]
    assert requetes == ["The Office (US)", "The Office (US)", "The Office", "The Office"]


def test_un_titre_qui_allonge_n_est_pas_cherche(seerr):
    """« Pokémon » trouve aussi « Pokemon Horizons » ; « Pocket Monsters (2023) » est cherché, sans son année."""
    juger(seerr, "sonarr", POKEMON, ["Pokemon.S01E01"], POKEMONS)
    assert {r for r, _ in seerr["recherches"]} == {"Pokémon", "Pocket Monsters"}


def test_cle_titre():
    assert app._cle_titre("Ranma ½") == app._cle_titre("Ranma 1/2") == app._cle_titre("Ranma1/2 (2024)")


# ── Les vidéos ───────────────────────────────────────────────────────────────


def test_numeros_au_dela_de_l_homonyme(seerr):
    """94 épisodes : le remake n'en a pas autant, même avec une saison de plus à venir."""
    videos = [f"Kenshin/Rurouni Kenshin - {n:02d}.mkv" for n in range(1, 95)]
    v = juger(seerr, "sonarr", KENSHIN_1996, ["Kenshin.Integrale.MULTi.DVDRip", "Rurouni.Kenshin.MULTi.DVDRip"],
              KENSHIN, KENSHIN_FICHES, videos=videos, publie="2024-05-01")
    assert v.sens == "oeuvre", v.raison


def test_titres_des_episodes(seerr, monkeypatch):
    """Les vidéos portent les titres exacts des épisodes de la série de 1996, aucun de ceux du remake."""
    episodes = {
        507: [{"seasonNumber": 1, "episodeNumber": n, "title": t} for n, t in
              [(1, "The Handsome Swordsman of Legend"), (2, "The Kamiya Dojo")]],
        333: [{"seasonNumber": 1, "episodeNumber": n, "title": t} for n, t in [(1, "Kenshin Himura"), (2, "Battousai")]],
    }
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "episode"): lambda kw: episodes[kw["params"]["seriesId"]],
        ("GET", "series"): [{"id": 507, "tmdbId": 45845}, {"id": 333, "tmdbId": 210879}],
    }, []))
    videos = ["Rurouni.Kenshin.S01E01.The.Handsome.Swordsman.of.Legend.FRENCH.DVDRip.mkv",
              "Rurouni.Kenshin.S01E02.The.Kamiya.Dojo.FRENCH.DVDRip.mkv"]
    v = juger(seerr, "sonarr", KENSHIN_1996, ["Rurouni.Kenshin.S01.FRENCH.DVDRip"], KENSHIN, KENSHIN_FICHES,
              videos=videos, publie="2024-05-01")
    assert v.sens == "oeuvre", v.raison
    # Les titres du remake : ses vidéos ne sont pas de la série de 1996.
    autres = ["Rurouni.Kenshin.S01E01.Kenshin.Himura.MULTi.1080p.mkv", "Rurouni.Kenshin.S01E02.Battousai.MULTi.1080p.mkv"]
    v = juger(seerr, "sonarr", KENSHIN_1996, ["Rurouni.Kenshin.S01.MULTi.1080p"], KENSHIN, KENSHIN_FICHES,
              videos=autres, publie="2024-05-01")
    assert v.sens == "ambigu", v.raison


RANMA_FICHES = {"tv/260000": {"numberOfEpisodes": 36, "inProduction": False, "status": "Ended",
                              "lastAirDate": "2026-12-20",
                              "seasons": [{"seasonNumber": s, "episodeCount": 12} for s in (1, 2, 3)]},
                "tv/21730": {"seasons": [{"seasonNumber": 0, "episodeCount": 21}, {"seasonNumber": 1, "episodeCount": 18}]}}
TFA = "Ranma1.-.2.S01.MULTi.1080p.WEB.x264-TFA"


def tfa(final=True):
    """Les douze vidéos du pack TFA : la dernière porte « FiNAL »."""
    return [f"{TFA}/Ranma1.-.2.S01E{n:02d}.MULTi{'.FiNAL' if final and n == 12 else ''}.1080p.WEB.x264-TFA.mkv"
            for n in range(1, 13)]


def episodes_ranma(monkeypatch, s01=18):
    """La série de 1989 dans Sonarr : 18 épisodes en saison 1, comme dans TVDB et TMDB."""
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "episode"): lambda kw: [{"seasonNumber": 1, "episodeNumber": n} for n in range(1, s01 + 1)]
        if kw["params"]["seriesId"] == 330 else [],
        ("GET", "series"): [],
    }, []))


def test_ranma_une_saison_qui_finit_au_douzieme_episode_est_celle_du_remake(seerr, monkeypatch):
    """
    Le pack TFA de Ranma1/2 (2024), rangé sous la série de 1989 : rien ne les distinguait. Sa saison finit à
    l'épisode 12 (« FiNAL »), comme celle du remake ; celle de 1989 en compte 18.
    """
    episodes_ranma(monkeypatch)
    v = juger(seerr, "sonarr", RANMA, [TFA], RANMAS, RANMA_FICHES, videos=tfa(), publie="2024-12-25")
    assert v.sens == "autre", v.raison
    assert "finit sa saison 1 à l'épisode 12 (« FiNAL »), comme Ranma1/2 (2024, série)" in v.raison
    assert "en compte 18" in v.raison


def test_ranma_sans_fin_de_saison_le_doute_reste(seerr, monkeypatch):
    episodes_ranma(monkeypatch)
    v = juger(seerr, "sonarr", RANMA, [TFA], RANMAS, RANMA_FICHES, videos=tfa(final=False), publie="2024-12-25")
    assert v.sens == "ambigu", v.raison


def test_ranma_une_saison_du_media_au_meme_nombre_ne_dit_rien(seerr, monkeypatch):
    """Si la saison 1 du média finit elle aussi à l'épisode 12, la marque ne distingue rien."""
    episodes_ranma(monkeypatch, s01=12)
    v = juger(seerr, "sonarr", RANMA, [TFA], RANMAS, RANMA_FICHES, videos=tfa(), publie="2024-12-25")
    assert v.sens == "ambigu", v.raison


def test_ranma_sans_les_episodes_de_sonarr_le_doute_reste(seerr):
    """Les épisodes du média illisibles (le faux Sonarr de base n'en a aucun) : rien n'est déduit."""
    v = juger(seerr, "sonarr", RANMA, [TFA], RANMAS, RANMA_FICHES, videos=tfa(), publie="2024-12-25")
    assert v.sens == "ambigu", v.raison


@pytest.mark.parametrize("noms,fin", [
    (["Ranma1.-.2.S01E12.MULTi.FiNAL.1080p.WEB.x264-TFA.mkv"], (1, 12)),
    (["Show.S02E10.FINAL.1080p.WEB.mkv", "Show.S02E09.1080p.WEB.mkv"], (2, 10)),
    (["Show.S02E10.1080p.WEB.mkv"], None),                          # sans marque
    (["Show.S02E09E10.FiNAL.1080p.WEB.mkv"], None),                 # épisode double
    (["Show.S01E12.FiNAL.mkv", "Show.S02E10.FiNAL.mkv"], None),     # deux fins différentes
    (["Final.Space.S01E10.1080p.WEB.mkv"], None),                   # « Final », un mot du titre
    (["Show.S01.FiNAL.SEASON.1080p.WEB"], None),                    # aucun épisode
])
def test_fin_de_saison(noms, fin):
    assert app._finale(noms, ["Final Space", "Show"]) == fin


def test_parties_d_un_film(seerr):
    """« CD1 », « CD2 » ne sont pas des épisodes : le film homonyme n'est pas écarté pour autant."""
    videos = ["Ninja.Scroll.CD1.avi", "Ninja.Scroll.CD2.avi"]
    v = juger(seerr, "sonarr", NINJA_SERIE, ["Ninja.Scroll.MULTi.DVDRip"], NINJAS, videos=videos)
    assert v.sens == "ambigu"


# ── Les règles ───────────────────────────────────────────────────────────────


# Une version du remake, puis une version de la série de 1996, publiée avant le remake.
KENSHIN_VERSIONS = [{"title": "Rurouni.Kenshin.2023.S01E05.MULTi.1080p", "publishDate": "2024-03-01T00:00:00Z"},
                    {"title": "Rurouni.Kenshin.S01E05.FRENCH.DVDRip", "publishDate": "2010-02-01T00:00:00Z"}]


def test_regle6_prend_la_premiere_version_du_media(seerr, monkeypatch):
    seerr["resultats"], seerr["fiches"] = KENSHIN, KENSHIN_FICHES
    monkeypatch.setattr(app, "IMPORT_ASSIST_DETROMPEUR_DRY_RUN", False)
    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "series/507"): KENSHIN_1996, ("GET", "episode"): []}, []))
    alt, _ = app._race_choice("sonarr", "u", "k", 507, KENSHIN_VERSIONS, {}, "a" * 40, "Rurouni Kenshin S01E05")
    assert alt is KENSHIN_VERSIONS[1]
    alt, refus = app._race_choice("sonarr", "u", "k", 507, KENSHIN_VERSIONS[:1], {}, "a" * 40, "Rurouni Kenshin S01E05")
    assert alt is None
    assert "2023" in refus


def test_regle6_en_simulation(seerr, monkeypatch):
    """En simulation, la course prend la version de l'*arr, et ce que le détrompeur aurait fait est noté."""
    seerr["resultats"], seerr["fiches"] = KENSHIN, KENSHIN_FICHES
    monkeypatch.setattr(app, "_arr_request", faux_arr({("GET", "series/507"): KENSHIN_1996, ("GET", "episode"): []}, []))
    alt, _ = app._race_choice("sonarr", "u", "k", 507, KENSHIN_VERSIONS, {}, "a" * 40, "Rurouni Kenshin S01E05")
    assert alt is KENSHIN_VERSIONS[0]
    with app.get_db() as conn:
        notes = conn.execute("SELECT decision, details, dry_run, rule FROM assist_log").fetchall()
    assert [(n[0], n[2], n[3]) for n in notes] == [("detrompe", 1, 6)]
    assert "Rurouni.Kenshin.S01E05.FRENCH.DVDRip" in notes[0][1]


def test_regle2_retire_la_mauvaise_oeuvre(monkeypatch):
    """Une release d'une autre œuvre : arrêtée, retirée de la file en liste noire, en corbeille."""
    appels, actions, corbeille = [], [], []
    monkeypatch.setattr(app, "_arr_request", faux_arr({("DELETE", "queue/77"): None}, appels))
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: actions.append((action, data)))
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: corbeille.append(arreter) or True)
    t = {"hash": "b" * 40, "name": "Rurouni.Kenshin.2023.S01E05", "progress": 0.2, "private": False}
    verdict, nouveau = app._wrong_work("sonarr", "u", "k", "b" * 40, [{"id": 77, "title": "Rurouni Kenshin S01E05"}],
                                       t, {}, False, "détrompeur : autre œuvre")
    assert nouveau and verdict["decision"] == "wrong-work"
    assert actions == [("stop", {"hashes": "b" * 40})]
    assert appels[0][:3] == ("DELETE", "queue/77",
                             {"removeFromClient": "false", "blocklist": "true", "skipRedownload": "true"})
    assert corbeille == [True]


def test_regle2_mauvaise_oeuvre_qui_seede(monkeypatch):
    """Finie, elle continue de seeder dans la corbeille : ni arrêtée, ni supprimée."""
    actions, corbeille = [], []
    monkeypatch.setattr(app, "_arr_request", faux_arr({("DELETE", "queue/77"): None}, []))
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: actions.append(action))
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: corbeille.append(arreter) or True)
    t = {"hash": "b" * 40, "name": "x", "progress": 1, "private": False}
    app._wrong_work("sonarr", "u", "k", "b" * 40, [{"id": 77}], t, {}, False, "détrompeur : autre œuvre")
    assert actions == [] and corbeille == [False]


def test_regle2_mauvaise_oeuvre_en_simulation(monkeypatch):
    monkeypatch.setattr(app, "_arr_request", faux_arr({}, []))
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: pytest.fail("rien ne doit agir"))
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: pytest.fail("rien ne doit agir"))
    t = {"hash": "b" * 40, "name": "x", "progress": 0.2}
    verdict, _ = app._wrong_work("sonarr", "u", "k", "b" * 40, [{"id": 77}], t, {}, True, "détrompeur : autre œuvre")
    assert verdict["decision"] == "wrong-work"


def test_regle4_retire_le_pack_d_une_autre_oeuvre(monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_DETROMPEUR_DRY_RUN", False)
    actions, listes, corbeille = [], [], []
    monkeypatch.setattr(app, "_qbit_info", lambda dl: {"hash": dl, "progress": 0.05, "private": True})
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: actions.append(action))
    monkeypatch.setattr(app, "_sonarr_blocklist", lambda url, cle, serie_id, dl: listes.append(serie_id) or True)
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: corbeille.append(arreter) or True)
    verdict = app._Verdict("ambigu", "« Rurouni.Kenshin.S01 » peut aussi désigner Rurouni Kenshin (2023, série)")
    decision, details, _ = app._pack_wrong_work("u", "k", 507, 1, "c" * 40, "Rurouni.Kenshin.S01", {"hash": "c" * 40},
                                                verdict, set(), False)
    assert decision == "pack-wrong"
    assert "liste noire" in details and "aucun épisode de la saison 1" in details
    # Privé entamé : il continue de seeder (hit-and-run).
    assert actions == [] and listes == [507] and corbeille == [False]


def test_regle4_pack_d_une_autre_oeuvre_en_simulation(monkeypatch):
    """En simulation du détrompeur, rien n'agit : le retrait est noté à part, la règle décide comme avant."""
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: pytest.fail("rien ne doit agir"))
    verdict = app._Verdict("autre", "l'année de « Rurouni.Kenshin.2023.S01 » est celle de Rurouni Kenshin (2023, série)")
    assert app._pack_wrong_work("u", "k", 507, 1, "c" * 40, "Rurouni.Kenshin.2023.S01", {"hash": "c" * 40},
                                verdict, set(), False) is None
    with app.get_db() as conn:
        lignes = conn.execute("SELECT decision, dry_run, rule FROM assist_log").fetchall()
    assert [tuple(x) for x in lignes] == [("detrompe", 1, 4)]
