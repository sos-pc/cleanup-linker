"""Règle 2 élargie (identité confirmée), releases piégées (règle 7), mort-nés (règle 6) : fonctions pures."""
import pytest

import app

CAS_IDENTITE = [
    # (nom de la release, titres connus du média, année du média, reconnu ?)
    ("Celles.Qu.On.N.A.Pas.Eues.1981.TRUEFRENCH.1080p", ["The Ones That Got Away", "Celles qu'on n'a pas eues"], 1981, True),
    ("Pokémon.Film.14.Noir.Victini.et.Reshiram.2011.TRUEFRENCH", ["Pokémon, le film : Noir - Victini et Reshiram"], 2011, True),
    ("Pokémon.Film.14.Blanc.Victini.et.Zekrom.2011.TRUEFRENCH",
     ["Pokémon, le film : Noir - Victini et Reshiram", "Pokémon the Movie: Black - Victini and Reshiram"], 2011, False),
    ("Hunger.Games.La.Revolte.Partie.2.2015.MULTi.1080p",
     ["Hunger Games : La Révolte, partie 1", "The Hunger Games: Mockingjay - Part 1"], 2014, False),
    ("Hunger.Games.La.Revolte.Partie.1.2014.MULTi.1080p", ["Hunger Games : La Révolte, partie 1"], 2014, True),
    ("Ghosts.2019.S06E03.1080p.WEB", ["Ghosts", "Ghosts : Fantômes à la maison"], 2021, False),
    ("Ghosts.Fantomes.A.La.Maison.S06E01.VOSTFR.1080p", ["Ghosts", "Ghosts : Fantômes à la maison"], 2021, True),
    ("Le.College.Noir.Complainte.D.Auvergne.S02E06.FRENCH", ["Le Collège Noir"], 2025, True),
    ("Le.Collegien.S01E01.FRENCH.1080p", ["Le Collège Noir"], 2025, False),
    ("The.Blacklist.S01E01.1080p", ["Black Lightning"], 2018, False),
    ("Bug.2007.1080p.BluRay", ["Bug"], 2007, True),
    ("Bug.1975.1080p.BluRay", ["Bug"], 2007, False),
    ("Bug.1080p.BluRay", ["Bug"], 2007, False),  # un seul mot utile : l'année est exigée
    ("Alien.Romulus.2024.1080p", ["Alien"], 1979, False),
    ("Aliens.1986.1080p", ["Alien"], 1979, False),
    ("Devil.May.Cry.S01.AD.MULTI.VFF.1080p.WEB", ["Devil May Cry (2025)"], 2025, True),
    ("[PM]Pocket Monsters XY Movie 17 Premiere Special with TV Special - Diancie, Princess of the Ore Country[H264 720P]",
     ["Pokémon: Diancie - Princess of the Diamond Domain", "Diancie, Princess of the Ore Country"], 2014, True),
    ("Pokemon.Movie.17.Diancie.and.the.Cocoon.of.Destruction.2014.720p",
     ["Pokémon: Diancie - Princess of the Diamond Domain", "Diancie, Princess of the Ore Country"], 2014, False),
    # Un titre en partie thaï se réduisait au seul mot « pokemon » : il ne confirme plus rien.
    ("Pokemon.le film.Les.secrets.de.la.jungle.2021.MULTi.VFF.1080p", ["Pokémon: การผจญภัยของพิคาชูและโคโค"], 2020, False),
    ("Pokemon.Detective.Pikachu.2019.MULTi.1080p",
     ["Pokémon: การผจญภัยของพิคาชูและโคโค", "Pokémon, le film : Les secrets de la jungle"], 2020, False),
    ("Pokemon.le film.Les.secrets.de.la.jungle.2021.MULTi.VFF.1080p",
     ["Pokémon: การผจญภัยของพิคาชูและโคโค", "Pokémon, le film : Les secrets de la jungle"], 2020, True),
    # Accents et lettres latines particulières restent latins.
    ("Amelie.2001.FRENCH.1080p", ["Le Fabuleux Destin d'Amélie Poulain", "Amélie"], 2001, True),
    ("Smorrebrod.I.Mit.Hjerte.2019.1080p", ["Smørrebrød i mit hjerte"], 2019, True),
    # Apostrophe omise, ou remplacée par un séparateur.
    ("Carlitos.Way.1993.MULTi.1080p.BluRay", ["Carlito's Way", "L'Impasse"], 1993, True),
    ("Carlito.s.Way.1993.MULTi.1080p", ["Carlito's Way"], 1993, True),
    ("JoJos.Bizarre.Adventure.S05E01.MULTi.1080p", ["JoJo's Bizarre Adventure"], 2012, True),
    # Chiffre romain ou nombre : le même mot ; un autre numéro reste un autre film.
    ("The.NeverEnding.Story.3.1994.MULTi.1080p", ["The NeverEnding Story III"], 1994, True),
    ("Rocky.2.1979.MULTi.1080p", ["Rocky II"], 1979, True),
    ("Rocky.III.1980.MULTi.1080p", ["Rocky II"], 1979, False),
    # Mot technique ou année dans le titre : lu s'il suit le mot précédent du titre ; il ne compte pas comme distinctif.
    ("The.French.Connection.1971.MULTi.1080p", ["The French Connection"], 1971, True),
    ("The.French.Connection.MULTi.1080p", ["The French Connection"], 1971, False),
    ("A.Complete.Unknown.2024.MULTi.1080p", ["A Complete Unknown"], 2024, True),
    ("Blade.Runner.2049.MULTi.2160p", ["Blade Runner 2049"], 2017, True),
    ("Blade.Runner.1982.Final.Cut.1080p", ["Blade Runner 2049"], 2017, False),
    ("Godzilla.Vs.Megaguirus.2000.1080p", ["Godzilla 2000"], 1999, False),
    ("Charlottes.Web.2006.1080p", ["Charlotte's Web"], 2006, True),
    ("Charlotte.WEB.1080p", ["Charlotte's Web"], 2006, False),
    ("Some.Movie.DUAL.2022.1080p", ["Dual"], 2022, False),
    # Une résolution n'est pas une année.
    ("[Erai-raws] One Piece - 1100 [1920x1080][Multiple Subtitle]", ["One Piece"], 1999, True),
    ("[Erai-raws] One Piece - 1100 [1920×1080][Multiple Subtitle]", ["One Piece"], 1999, True),
    # Autres écritures : ue, oe, ae, aa, ı turc.
    ("Die.Bruecke.1959.1080p", ["Die Brücke"], 1959, True),
    ("Laat.Den.Raette.Komma.In.2008.1080p", ["Let the Right One In", "Låt den rätte komma in"], 2008, True),
    ("Smoerrebroed.I.Mit.Hjerte.2019.1080p", ["Smørrebrød i mit hjerte"], 2019, True),
    ("Kis.Uykusu.2014.1080p", ["Winter Sleep", "Kış Uykusu"], 2014, True),
    ("Morse.2008.MULTi.1080p", ["Let the Right One In", "Låt den rätte komma in", "Morse"], 2008, True),
    # Titre mêlé : ses mots latins ne valent que s'ils sont toute la partie titre du nom.
    ("Kimi.no.Na.wa.2016.MULTi.1080p", ["Your Name.", "Kimi no Na wa. 君の名は。"], 2016, True),
    ("Pokemon.the.Movie.Black.Victini.and.Reshiram.2011", ["Pokémon the Movie: ความลับของป่า"], 2011, False),
    ("Hunger.Games.La.Revolte.Partie.1.2014.MULTi", ["Αγώνες Πείνας: Η Επανάσταση - Μέρος 1"], 2014, False),
]


@pytest.mark.parametrize("nom,titres,annee,attendu", CAS_IDENTITE)
def test_titre_reconnu(nom, titres, annee, attendu):
    assert (app._id_titre_reconnu(nom, titres, annee) is not None) is attendu


def test_le_titre_le_plus_precis_est_retenu():
    """Le journal cite la preuve : quatre mots plutôt qu'un seul."""
    nom = "Pokemon.le film.Les.secrets.de.la.jungle.2021.MULTi.VFF.1080p"
    titres = ["Pokémon", "Pokémon, le film : Les secrets de la jungle"]
    assert app._id_titre_reconnu(nom, titres, 2020) == "Pokémon, le film : Les secrets de la jungle"


@pytest.mark.parametrize("titre,latin", [
    ("Pokémon, le film : Les secrets de la jungle", True),
    ("Smørrebrød i mit hjerte", True),
    ("Œdipe roi — 2ᵉ partie", True),
    ("Pokémon: การผจญภัยของพิคาชูและโคโค", False),
    ("劇場版ポケットモンスター ココ", False),
    ("Покемон: Тайны джунглей", False),
])
def test_ecriture_latine(titre, latin):
    assert app._id_ecriture_latine(titre) is latin


@pytest.mark.parametrize("nom,titre_arr,annee,code,attendu", [
    ("Celles.Qu.On.N.A.Pas.Eues.1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES.mkv", "The Ones That Got Away", 1981, "",
     "The Ones That Got Away 1981.TRUEFRENCH.1080p.CNLP.WEB.x264.EAC3-STORiES"),
    ("Pokémon.Film.14.Noir.Victini.et.Reshiram.2011.TRUEFRENCH.WEB-DL.1080p.AVC-MaitreAnonyme.mkv",
     "Pokémon the Movie: Black - Victini and Reshiram", 2011, "",
     "Pokémon the Movie Black - Victini and Reshiram 2011.TRUEFRENCH.WEB-DL.1080p.AVC-MaitreAnonyme"),
    ("[PM]Pocket Monsters XY Movie 17 Premiere Special with TV Special - Diancie, Princess of the Ore Country[H264 720P][B7633A19].mkv",
     "Pokémon: Diancie - Princess of the Diamond Domain", 2014, "",
     "Pokémon Diancie - Princess of the Diamond Domain 2014 H264 720P][B7633A19]"),
    ("Le.College.Noir.Complainte.D.Auvergne.S02E06.FRENCH.1080p.WEB.x264-AMB3R", "Le College Noir", None, "",
     "Le College Noir S02E06.FRENCH.1080p.WEB.x264-AMB3R"),
    ("L.Attaque.Des.Titans.2013.S03E01-E22.MULTI.VFF.720p.BluRay.AAC.2.0.x264-WDQ", "Attack on Titan", None, "",
     "Attack on Titan 2013.S03E01-E22.MULTI.VFF.720p.BluRay.AAC.2.0.x264-WDQ"),
    ("Devil.May.Cry.S01.AD.MULTI.VFF.1080p.WEB.EAC3.5.1.H265-FW", "Devil May Cry (2025)", None, "",
     "Devil May Cry 2025 S01.AD.MULTI.VFF.1080p.WEB.EAC3.5.1.H265-FW"),
    ("Saison 3", "Attack on Titan", None, "S03", "Attack on Titan S03"),
    # Sortie française un an après la sortie japonaise : le nom refait prend l'année de Radarr, seule qu'il relit.
    ("Pokemon.le film.Les.secrets.de.la.jungle.2021.MULTi.VFF.1080p.WEBRip.x264.Eac3-EXTREME.mkv",
     "Pokémon the Movie: Secrets of the Jungle", 2020, "",
     "Pokémon the Movie Secrets of the Jungle 2020.MULTi.VFF.1080p.WEBRip.x264.Eac3-EXTREME"),
    # La partie titre va jusqu'au bout du titre lu, même quand il porte une année ou un mot technique.
    ("Blade.Runner.2049.2017.MULTi.2160p.BluRay.x265-GRP.mkv", "Blade Runner 2049", 2017, "",
     "Blade Runner 2049 2017.MULTi.2160p.BluRay.x265-GRP"),
    ("The.French.Connection.1971.MULTi.1080p.BluRay.x264-GRP.mkv", "The French Connection", 1971, "",
     "The French Connection 1971.MULTi.1080p.BluRay.x264-GRP"),
    # Série enregistrée avec son année : l'année du nom n'est pas répétée, Sonarr ne relirait pas « 2012 2012 ».
    ("JoJos Bizarre Adventure 2012 S06E02 MULTi AD 1080p NF WEB-DL AAC2.0 H.265-Tsundere-Raws",
     "JoJo's Bizarre Adventure (2012)", None, "",
     "JoJo's Bizarre Adventure 2012 S06E02 MULTi AD 1080p NF WEB-DL AAC2.0 H.265-Tsundere-Raws"),
    ("JoJos.Bizarre.Adventure.2012.S06E02.MULTi.1080p.WEB", "JoJo's Bizarre Adventure (2012)", None, "",
     "JoJo's Bizarre Adventure 2012 S06E02.MULTi.1080p.WEB"),
    ("Ghosts.2021.S01.MULTi.1080p.WEB", "Ghosts (2021)", None, "", "Ghosts 2021 S01.MULTi.1080p.WEB"),
    # Une date garde son année.
    ("The.Daily.Show.2024.03.15.Guest.1080p.WEB", "The Daily Show (2024)", None, "",
     "The Daily Show 2024 2024.03.15.Guest.1080p.WEB"),
])
def test_nom_refait(nom, titre_arr, annee, code, attendu):
    assert app._id_nom_refait(nom, titre_arr, annee, code) == attendu


def test_nom_refait_suit_le_titre_lu_dans_le_nom():
    """Le titre français lu dans le nom, et non celui de l'*arr, dit où finit la partie titre."""
    nom = "La.Saison.Des.Amours.2019.FRENCH.1080p.WEB.x264-GRP.mkv"
    assert app._id_nom_refait(nom, "Love Season", 2019, "", "La saison des amours") == \
        "Love Season 2019.FRENCH.1080p.WEB.x264-GRP"


def test_ecritures_d_un_titre():
    assert app._id_cherches("Carlito's Way") == [[{"carlito"}, {"way"}], [{"carlitos"}, {"way"}]]
    assert app._id_cherches("Låt den rätte komma in") == [[{"lat", "laat"}, {"den"}, {"ratte", "raette"}, {"komma"}]]
    assert app._id_cherches("Rocky III") == [[{"rocky"}, {"3"}]]
    assert app._id_cherches("Devil May Cry (2025)") == [[{"devil"}, {"may"}, {"cry"}]]


def test_une_resolution_n_est_pas_une_annee():
    assert app._id_annees("[Erai-raws] One Piece - 1100 [1920x1080][Multiple Subtitle].mkv") == []
    assert app._id_annees("Show.2019.1280×720.WEB") == [2019]
    assert app._id_annees("Movie Name 2019 x264-GRP") == [2019]


def test_la_source_deja_dans_le_nom_n_est_pas_rajoutee():
    assert app._id_avec_source("Pokémon the Movie Secrets of the Jungle 2020.MULTi.VFF.1080p.WEBRip.x264", "WEBRip-1080p") is None
    assert app._id_avec_source("Un Film 2020.MULTi.1080p.BluRay.REMUX.AVC", "Remux-1080p") is None


def test_source_ajoutee_apres_l_annee():
    refait = "Pokémon Diancie - Princess of the Diamond Domain 2014 H264 720P][B7633A19]"
    assert app._id_avec_source(refait, "WEBDL-720p") == \
        "Pokémon Diancie - Princess of the Diamond Domain 2014 WEB-DL H264 720P][B7633A19]"
    assert app._id_avec_source(refait, "Bluray-1080p Remux").split(" 2014 ")[1].startswith("BluRay Remux")
    assert app._id_avec_source(refait, "SDTV") is None


def test_piege_exclut_les_archives():
    assert ".scr" in app._PIEGE_EXTENSIONS and ".exe" in app._PIEGE_EXTENSIONS
    assert ".rar" not in app._PIEGE_EXTENSIONS and ".rar" in app._NOM_SUSPECTS


def test_nom_compact():
    assert app._nom_compact("Ghosts 2021 S06E03 1080p AMZN WEB-DL DDP5 1 H 264 DUAL-BiOMA") == \
        app._nom_compact("Ghosts 2021 S06E03 1080p AMZN WEB-DL DDP 5.1 H 264 DUAL-BiOMA.scr")


def test_mort_ne(monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_MORT_JOURS", 3.0)
    monkeypatch.setattr(app, "IMPORT_ASSIST_MORT_JAMAIS_HEURES", 12.0)
    jamais = {"downloaded": 0, "completed": 0, "seen_complete": -1}
    entame = {"downloaded": 10, "completed": 10, "seen_complete": 0}
    assert app._never_started(jamais) and not app._never_started(entame)
    assert app._dead_threshold(jamais, True) == 12 * 3600
    assert app._dead_threshold(jamais, False) == 3 * 86400
    assert app._dead_threshold(entame, True) == 3 * 86400
    assert "il y a 14 h" in app._dead_desc(jamais, 14 * 3600)
    assert app._dead_desc(entame, 5 * 86400) == "plus rien reçu depuis 5 j"
