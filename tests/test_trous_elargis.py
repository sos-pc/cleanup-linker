"""
Saisons trouées, décembre 2026 : les demandes Seerr de plus de 30 jours (élargissement), le titre à tiret cherché
aussi sans lui (« Mushi-Shi » → « Mushishi »), la VO de dernier recours quand le score minimum du profil exige du
français (Opti relevé à 10 000), et l'examen dès la fin de la recherche de Sonarr. Le cas StuGo de test_trous sert de
base : 31 trous, un seul pack, anglais et hongrois.
"""
# ruff: noqa: F811  (stugo : fixture importée de test_trous)
import threading
from contextlib import contextmanager

import pytest
import requests
from faux import FauxQbit, Rep, faux_arr
from test_trous import PACK, SERIE, TROUS, contexte, il_y_a, journal, remplacements, stugo  # noqa: F401  (stugo : fixture)

import app

TVDB = 454056


@pytest.fixture(autouse=True)
def seerr_injoignable(monkeypatch):
    """Le détrompeur ne sort pas sur le réseau : Seerr ne répond pas, tout de suite (il juge « inconnu »)."""
    def panne(*args, **kwargs):
        raise requests.ConnectionError("Seerr injoignable")

    monkeypatch.setattr(app, "_seerr_search", panne)
    monkeypatch.setattr(app, "_seerr_get", panne)


def decisions():
    return [(j["decision"], j["dry_run"]) for j in journal()]


def noter_les_appels(stugo, monkeypatch):
    """Les appels au faux Sonarr, notés : (méthode, route, paramètres, corps)."""
    appels = []
    monkeypatch.setattr(app, "_arr_request", faux_arr(stugo["routes"], appels))
    return appels


# ── Élargissement : toutes les demandes de Seerr ─────────────────────────────

def test_toutes_les_demandes_de_seerr_sont_lues(stugo, monkeypatch):
    depuis = []
    monkeypatch.setattr(app, "_seerr_tv_requests", lambda d: depuis.append(d) or stugo["demandes"])
    app.run_season_holes(contexte())
    assert depuis == [0.0]


def test_une_demande_de_plus_de_30_jours_est_simulee(stugo):
    """L'élargissement a sa propre simulation : la saison est examinée, rien n'est ajouté."""
    stugo["demandes"][0]["createdAt"] = il_y_a(40 * 86400)
    verdicts, nouveaux = app.run_season_holes(contexte())
    assert nouveaux == 1 and verdicts[0]["decision"] == "pack-hole-fill"
    assert stugo["ajouts"] == [] and remplacements() == []
    assert decisions() == [("pack-hole-fill", 1)]


def test_l_elargissement_actif_comble_une_demande_ancienne(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_TROUS_ELARGI_DRY_RUN", False)
    stugo["demandes"][0]["createdAt"] = il_y_a(400 * 86400)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-fill" and len(stugo["ajouts"]) == 1
    assert decisions() == [("pack-hole-fill", 0)]


def test_une_demande_recente_n_est_pas_simulee_par_l_elargissement(stugo):
    verdicts, _ = app.run_season_holes(contexte())
    assert len(stugo["ajouts"]) == 1 and decisions() == [("pack-hole-fill", 0)]


def deux_saisons(stugo, saison1_il_y_a=2 * 86400):
    """StuGo, avec une saison 2 sans aucun fichier, demandée il y a 40 jours ; la saison 1, il y a 2 jours."""
    serie = stugo["routes"][("GET", "series")]
    stugo["routes"][("GET", "series")] = lambda kw: [dict(s, seasons=[
        {"seasonNumber": 0, "monitored": False}, {"seasonNumber": 1, "monitored": True},
        {"seasonNumber": 2, "monitored": True}]) for s in serie(kw)]
    saison2 = [{"id": 2000 + n, "seasonNumber": 2, "episodeNumber": n, "monitored": True, "hasFile": False,
                "airDateUtc": "2025-06-01T00:00:00Z"} for n in range(1, 11)]
    stugo["episodes"] += saison2
    stugo["demandes"] = [{"media": {"tvdbId": TVDB, "tmdbId": 1}, "createdAt": il_y_a(saison1_il_y_a),
                          "seasons": [{"seasonNumber": 1}]},
                         {"media": {"tvdbId": TVDB, "tmdbId": 1}, "createdAt": il_y_a(40 * 86400),
                          "seasons": [{"seasonNumber": 2}]}]
    return {e["id"] for e in saison2}


def noter_les_examens(monkeypatch):
    examens = []

    def examen(url, cle, serie, saison, episodes, trous, file, clients, dry, ctx, autres, dernier_recours=True):
        examens.append((saison, dry, set(trous), set(autres), dernier_recours))
        return {"episodes": [], "decision": "pack-hole-none"}

    monkeypatch.setattr(app, "_fill_season_holes", examen)
    return examens


def test_une_serie_demandee_de_nouveau_est_examinee_comme_avant(stugo, monkeypatch):
    """
    Avant l'élargissement, toutes les saisons surveillées d'une série demandée ces 30 derniers jours étaient
    examinées : la saison 2, demandée il y a 40 jours, l'est encore, sans simulation.
    """
    trous2 = deux_saisons(stugo)
    examens = noter_les_examens(monkeypatch)
    app.run_season_holes(contexte())
    assert examens == [(1, False, TROUS, trous2, True), (2, False, trous2, TROUS, True)]


def test_une_vieille_saison_attend_aussi_la_nouvelle_demande(stugo, monkeypatch):
    """La recherche de Sonarr qui suit la nouvelle demande porte sur toutes les saisons : la saison 2 attend aussi."""
    deux_saisons(stugo, saison1_il_y_a=3600)
    examens = noter_les_examens(monkeypatch)
    app.run_season_holes(contexte())
    assert examens == []


def test_une_serie_pleine_d_apres_ses_statistiques_n_est_pas_lue(stugo, monkeypatch):
    """Avec l'élargissement, la plupart des séries demandées sont complètes : leurs épisodes ne sont pas lus."""
    serie = stugo["routes"][("GET", "series")]
    stugo["routes"][("GET", "series")] = lambda kw: [dict(s, seasons=[
        {"seasonNumber": 0, "monitored": False, "statistics": {"episodeCount": 0, "episodeFileCount": 0}},
        {"seasonNumber": 1, "monitored": True, "statistics": {"episodeCount": 40, "episodeFileCount": 40}}])
        for s in serie(kw)]
    appels = noter_les_appels(stugo, monkeypatch)
    assert app.run_season_holes(contexte()) == ([], 0)
    assert [a[1] for a in appels] == ["series"]


@pytest.mark.parametrize("statistiques,pleine", [
    ({"episodeCount": 40, "episodeFileCount": 40}, True),
    ({"episodeCount": 40, "episodeFileCount": 41}, True),  # des fichiers d'épisodes non surveillés en plus
    ({"episodeCount": 40, "episodeFileCount": 39}, False),
    ({"episodeCount": 40}, False),
    (None, False),  # sans statistiques, la saison est lue
])
def test_saison_pleine(statistiques, pleine):
    saison = {"seasonNumber": 1, "monitored": True}
    if statistiques is not None:
        saison["statistics"] = statistiques
    assert app._saisons_pleines({"seasons": [saison]}, [1]) is pleine


# ── Le titre à tiret, cherché aussi sans lui ─────────────────────────────────

MUSHI_SHI = {"title": "Mushi-Shi", "alternateTitles": [
    {"title": "Mushishi", "sceneSeasonNumber": 1},
    {"title": "Mushishi Special v2 - Hihamu Kage", "sceneSeasonNumber": 2},
    {"title": "Mushishi Tokubetsu-hen - Hihamukage", "sceneSeasonNumber": 2},
    {"title": "Mushishi Zoku Shou", "sceneSeasonNumber": 3}]}


def test_mushi_shi_saison_2():
    """Les releases de la saison 2 s'appellent « Mushishi », titre que Sonarr ne rattache qu'à la saison 1."""
    assert app._pack_queries(MUSHI_SHI, 2) == ["Mushi Shi S02", "Mushishi Special v2 Hihamu Kage S02"]
    assert app._pack_queries(MUSHI_SHI, 2, sans_tiret=True) == [
        "Mushi Shi S02", "Mushishi S02", "Mushishi Special v2 Hihamu Kage S02"]
    assert app._pack_queries(MUSHI_SHI, 2, nu=True, sans_tiret=True) == [
        "Mushi Shi", "Mushishi", "Mushishi Special v2 Hihamu Kage"]


@pytest.mark.parametrize("titre,attendu", [
    ("StuGo", ["StuGo S01"]),                                   # sans tiret : rien de plus
    ("Spider-Man: The Animated Series", ["Spider Man The Animated Series S01", "Spiderman The Animated Series S01"]),
    ("Pokémon - Indigo League", ["Pokemon Indigo League S01"]),  # un tiret entre deux espaces ne lie rien
])
def test_titres_sans_tiret(titre, attendu):
    assert app._pack_queries({"title": titre}, 1, sans_tiret=True) == attendu


def stu_go(stugo, monkeypatch):
    """StuGo, sous le titre « Stu-Go » : seul « Stugo S01 » trouve le pack."""
    serie = stugo["routes"][("GET", "series")]
    stugo["routes"][("GET", "series")] = lambda kw: [dict(s, title="Stu-Go") for s in serie(kw)]
    monkeypatch.setattr(app, "_prowlarr_search", lambda requete: stugo["recherches"].append(requete) or (
        list(stugo["packs"]) if requete.lower().startswith("stugo") else []))


def test_en_simulation_la_requete_sans_tiret_est_journalisee_a_part(stugo, monkeypatch):
    stu_go(stugo, monkeypatch)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-none" and stugo["ajouts"] == []
    assert decisions() == [("pack-hole-fill", 1), ("pack-hole-none", 0)]
    assert journal()[0]["details"].startswith("lecture propre et requête sans tiret : ")
    assert stugo["recherches"] == ["Stu Go S01", "Stugo S01"]


def test_la_requete_sans_tiret_active_comble(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_SANS_TIRET_DRY_RUN", False)
    stu_go(stugo, monkeypatch)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-fill" and len(stugo["ajouts"]) == 1
    assert stugo["recherches"] == ["Stu Go S01", "Stugo S01"]


# ── VO de dernier recours : le minimum du profil exige du français ───────────

FRANCAIS = {"id": 1, "name": "Opti · Audio français",
            "specifications": [{"implementation": "LanguageSpecification", "negate": False, "required": False,
                                "fields": [{"name": "value", "value": 2}, {"name": "exceptLanguage", "value": False}]}]}
PACK_DE_SAISON = {"id": 2, "name": "Opti · Pack de saison",
                  "specifications": [{"implementation": "ReleaseTypeSpecification", "negate": False, "required": True,
                                      "fields": [{"name": "value", "value": 3}]}]}


def opti(stugo, minimum=10000):
    """
    Le profil Opti, minimum relevé à 10 000 : le français +20 000 (seuil 15 000), le pack +200. Le pack anglais de
    StuGo y vaut 3300, hors bonus de pack : sous le minimum.
    """
    routes = stugo["routes"]
    routes[("GET", "qualityprofile/7")] = {
        "items": [{"quality": {"id": 5}, "allowed": True}, {"quality": {"id": 3}, "allowed": True}],
        "minFormatScore": minimum, "formatItems": [{"format": 1, "score": 20000}, {"format": 2, "score": 200}]}
    routes[("GET", "customformat")] = [FRANCAIS, PACK_DE_SAISON]
    lire = routes[("GET", "parse")]

    def parse(kw):
        r = lire(kw)
        if (r.get("parsedEpisodeInfo") or {}).get("fullSeason"):
            r = dict(r, customFormatScore=3500, customFormats=[{"id": 2}])
        return r

    routes[("GET", "parse")] = parse


def test_sans_minimum_positif_rien_ne_change(stugo):
    """Opti aujourd'hui (-10 000) : le pack anglais comble en VO, comme avant, sans être un dernier recours."""
    opti(stugo, minimum=-10000)
    verdicts, _ = app.run_season_holes(contexte())
    assert "pris en VO dans" in verdicts[0]["reason"] and "dernier recours" not in verdicts[0]["reason"]


def test_un_pack_sous_le_minimum_comble_en_dernier_recours(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    opti(stugo)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-fill"
    assert "pris en dernier recours, en VO dans" in verdicts[0]["reason"] and "score 3300" in verdicts[0]["reason"]
    [(titre, _, _, seulement)] = stugo["ajouts"]
    assert titre == PACK and len(seulement) == 31
    assert decisions() == [("pack-hole-fill", 0)]


def test_en_simulation_le_pack_de_dernier_recours_est_journalise_a_part(stugo):
    """Le minimum relevé, la VO de dernier recours encore en simulation : rien ne part, comme avant elle."""
    opti(stugo)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-none" and verdicts[0]["episodes"] == []
    assert stugo["ajouts"] == [] and remplacements() == []
    assert decisions() == [("pack-hole-fill", 1), ("pack-hole-none", 0)]
    assert "pris en dernier recours, en VO dans" in journal()[0]["details"]


def test_les_trous_diffuses_depuis_moins_de_3_jours_attendent_leur_version_francaise(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    opti(stugo)
    recents = {1000 + n for n in range(30, 41)}  # des trous aussi, diffusés il y a deux jours
    for e in stugo["episodes"]:
        if e["id"] in recents:
            e["airDateUtc"] = il_y_a(2 * 86400)
    verdicts, _ = app.run_season_holes(contexte())
    [(_, _, _, seulement)] = stugo["ajouts"]
    assert len(seulement) == 20 and not any(f"S01E{n - 1000:02d}" in f for n in recents for f in seulement)
    assert "11 autre(s), diffusé(s) depuis moins de 3 jours, attendent leur version française" in verdicts[0]["reason"]
    [r] = remplacements()
    assert set(app.json.loads(r["episodes"])) == TROUS - recents


def test_rien_en_dernier_recours_avant_3_jours_de_diffusion(stugo):
    opti(stugo)
    for e in stugo["episodes"]:
        e["airDateUtc"] = il_y_a(2 * 86400)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-none" and stugo["ajouts"] == []
    assert "en VO de dernier recours, seulement après 3 jours de diffusion" in verdicts[0]["reason"]


def releases(kw):
    """La recherche interactive de Sonarr pour un épisode, dans son ordre : de quoi écarter, puis une VO à prendre."""
    ep = kw["params"]["episodeId"]
    n = ep - 1000
    base = {"protocol": "torrent", "seeders": 5, "indexer": "TL", "indexerId": 2, "mappedEpisodeInfo": [{"id": ep}]}
    return [
        dict(base, title=f"StuGo.S01E{n:02d}.MULTi.1080p.WEB", guid=f"usenet-{n}", protocol="usenet",
             customFormatScore=23000, rejections=[]),
        dict(base, title=f"StuGo.S01E{n:02d}.COMPLETE.BLURAY", guid=f"brdisk-{n}", customFormatScore=-96700,
             rejections=["Custom Formats BR-DISK have score -96700 below Series profile minimum 10000"]),
        dict(base, title=f"StuGo.S01E{n:02d}.720p.WEB", guid=f"lent-{n}", customFormatScore=2900,
             rejections=["Custom Formats Opti · 720p have score 2900 below Series profile minimum 10000",
                         "Release is not wanted, not an upgrade"]),
        dict(base, title=f"StuGo.S01E{n:02d}-E{n + 1:02d}.1080p.WEB", guid=f"double-{n}", customFormatScore=3300,
             rejections=["Custom Formats Opti · 1080p have score 3300 below Series profile minimum 10000"],
             mappedEpisodeInfo=[{"id": ep}, {"id": ep + 1}]),
        dict(base, title=f"StuGo.S01E{n:02d}.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb", guid=f"vo-{n}",
             customFormatScore=3300, infoHash=f"{n:040x}",
             rejections=["Custom Formats Opti · 1080p have score 3300 below Series profile minimum 10000"]),
    ]


def vo_a_l_unite(stugo, monkeypatch):
    opti(stugo)
    stugo["packs"] = []
    stugo["routes"][("GET", "release")] = releases
    stugo["routes"][("POST", "release")] = {}
    return noter_les_appels(stugo, monkeypatch)


# Cinq recherches au plus : E06 (le double E06-E07 apporte E07, dans la file), puis E10, E12, E15 et E17, dont le
# double, en tête, apporte aussi l'épisode suivant, un trou : il n'est pas cherché.
CHERCHES = [1006, 1010, 1012, 1015, 1017]
PRIS = [1006, 1010, 1011, 1012, 1013, 1015, 1016, 1017, 1018]


def test_sans_pack_la_vo_a_l_unite_est_simulee(stugo, monkeypatch):
    """Sa propre simulation : le verdict reste « aucun pack », ce qu'elle aurait pris est journalisé à part."""
    appels = vo_a_l_unite(stugo, monkeypatch)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-none"
    assert [a[2]["episodeId"] for a in appels if a[:2] == ("GET", "release")] == CHERCHES
    assert not [a for a in appels if a[:2] == ("POST", "release")]
    assert decisions() == [("pack-hole-vo", 1), ("pack-hole-none", 0)]
    details = journal()[0]["details"]
    assert "en dernier recours, 9 épisode(s) pris à l'unité" in details and "StuGo.S01E06.1080p.DSNP" in details
    assert "22 trou(s) sans release" in details


def test_la_vo_a_l_unite_prend_la_premiere_que_sonarr_prendrait(stugo, monkeypatch):
    """Ni usenet, ni BR-DISK, ni un autre refus que le minimum, ni un épisode qui n'est pas un trou."""
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    appels = vo_a_l_unite(stugo, monkeypatch)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-vo" and verdicts[0]["episodes"] == PRIS
    prises = [a[3]["guid"] for a in appels if a[:2] == ("POST", "release")]
    assert prises == ["vo-6", "double-10", "double-12", "double-15", "double-17"]
    assert decisions() == [("pack-hole-vo", 0)]
    # La saison n'est pas réexaminée avant 3 jours.
    assert app.run_season_holes(contexte()) == ([], 0)


def test_un_torrent_deja_dans_qbittorrent_n_est_pas_repris(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    appels = vo_a_l_unite(stugo, monkeypatch)
    app.run_season_holes(contexte(torrents={f"{6:040x}": {"progress": 1.0}}))
    assert {"guid": "vo-6", "indexerId": 2} not in [a[3] for a in appels if a[:2] == ("POST", "release")]


def test_le_detrompeur_actif_ecarte_une_autre_oeuvre(stugo, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    monkeypatch.setattr(app, "IMPORT_ASSIST_DETROMPEUR_DRY_RUN", False)
    monkeypatch.setattr(app, "_detrompeur", lambda arr, media, noms, ctx, **kw: app._Verdict(
        "autre" if "DSNP" in noms[0] else "oeuvre", "une autre StuGo"))
    appels = vo_a_l_unite(stugo, monkeypatch)
    verdicts, _ = app.run_season_holes(contexte())
    assert not any(a[3]["guid"].startswith("vo-") for a in appels if a[:2] == ("POST", "release"))
    assert "une autre StuGo" in verdicts[0]["reason"]


# ── Examen à la fin de la recherche de Sonarr ────────────────────────────────

class QbitAvecCategories(FauxQbit):
    def get(self, url, params=None, timeout=None):
        if url.endswith("/torrents/categories"):
            return Rep({})
        return super().get(url, params, timeout)


def demande_seerr(ident, tvdb=TVDB, il_y_a_s=600, saisons=(1,)):
    quand = il_y_a(il_y_a_s)
    return {"id": ident, "type": "tv", "status": 2, "media": {"tvdbId": tvdb, "tmdbId": tvdb}, "createdAt": quand,
            "updatedAt": quand, "seasons": [{"seasonNumber": s} for s in saisons]}


@pytest.fixture
def veille(stugo, monkeypatch):
    """StuGo demandée et ajoutée à Sonarr il y a 10 minutes ; Sonarr a fini de la chercher il y a 5 minutes."""
    etat = {"modifiees": [demande_seerr(77)],
            "commandes": [{"name": "SeriesSearch", "status": "completed", "body": {"seriesId": SERIE},
                           "ended": il_y_a(300)}]}
    stugo["ajoutee"] = il_y_a(600)
    stugo["routes"][("GET", "command")] = lambda kw: etat["commandes"]
    monkeypatch.setattr(app, "_seerr_tv_modifiees", lambda depuis: list(etat["modifiees"]))
    etat["accords"] = []
    monkeypatch.setattr(app, "run_accord", lambda apercu: etat["accords"].append(apercu) or ([], {}))
    qb = QbitAvecCategories()

    @contextmanager
    def session():
        yield qb

    monkeypatch.setattr(app, "qbit_session", session)
    return etat


def test_la_serie_est_examinee_des_que_sonarr_a_fini(stugo, veille):
    """Sans attendre deux heures ; en simulation par défaut."""
    verdicts = app.run_veille()
    assert [v["decision"] for v in verdicts] == ["pack-hole-fill"] and stugo["ajouts"] == []
    assert decisions() == [("pack-hole-fill", 1), ("veille", 1)]
    # La règle 5, active en prod, n'agit pas plus tôt qu'au passage de renfort : simulée ici aussi.
    assert veille["accords"] == [True]
    # Une demande n'est examinée qu'une fois.
    assert app.run_veille() is None and stugo["recherches"] == ["StuGo S01"]


def test_l_examen_actif_comble(stugo, veille, monkeypatch):
    monkeypatch.setattr(app, "IMPORT_ASSIST_VEILLE_DRY_RUN", False)
    app.run_veille()
    assert len(stugo["ajouts"]) == 1 and decisions() == [("pack-hole-fill", 0), ("veille", 0)]
    assert veille["accords"] == [False]


def commande(nom, statut, corps, fini_il_y_a=None):
    c = {"name": nom, "status": statut, "body": corps}
    if fini_il_y_a is not None:
        c["ended"] = il_y_a(fini_il_y_a)
    return c


@pytest.mark.parametrize("nom,statut,corps,fini_il_y_a", [
    ("SeriesSearch", "started", {"seriesId": SERIE}, None),
    ("SeriesSearch", "completed", {"seriesId": SERIE}, 60),  # ses prises entrent peut-être encore dans la file
    ("RefreshSeries", "queued", {"seriesIds": [SERIE], "isNewSeries": True}, None),
    ("SeasonSearch", "started", {"seriesId": SERIE, "seasonNumber": 1}, None),
    ("EpisodeSearch", "started", {"episodeIds": [1006]}, None),
    ("MissingEpisodeSearch", "started", {"monitored": True}, None),  # tous les manquants
])
def test_rien_tant_que_sonarr_cherche(stugo, veille, nom, statut, corps, fini_il_y_a):
    veille["commandes"] = [commande(nom, statut, corps, fini_il_y_a)]
    assert app.run_veille() is None
    assert stugo["recherches"] == [] and journal() == []


@pytest.mark.parametrize("nom,statut,corps,fini_il_y_a", [
    ("SeriesSearch", "started", {"seriesId": 1}, None),
    ("EpisodeSearch", "started", {"episodeIds": [99]}, None),
    ("RefreshSeries", "started", {"seriesIds": []}, None),  # le rafraîchissement de toutes les séries
    ("RssSync", "started", {}, None),
    ("SeriesSearch", "failed", {"seriesId": SERIE}, 400),
])
def test_les_autres_commandes_ne_retiennent_rien(stugo, veille, nom, statut, corps, fini_il_y_a):
    veille["commandes"] = [commande(nom, statut, corps, fini_il_y_a)]
    assert [v["decision"] for v in app.run_veille()] == ["pack-hole-fill"]


def test_une_demande_toute_fraiche_attend_la_marge(stugo, veille):
    veille["modifiees"] = [demande_seerr(77, il_y_a_s=60)]
    assert app.run_veille() is None and journal() == []


def test_une_serie_pas_encore_dans_sonarr_attend(stugo, veille):
    serie = stugo["routes"][("GET", "series")]
    stugo["routes"][("GET", "series")] = lambda kw: []
    assert app.run_veille() is None and journal() == []
    stugo["routes"][("GET", "series")] = serie
    assert [v["decision"] for v in app.run_veille()] == ["pack-hole-fill"]


def test_toutes_les_saisons_surveillees_comme_au_passage_de_renfort(stugo, veille):
    """La saison 2 demandée dans Seerr (TMDB) peut être la saison 1 de Sonarr (TVDB), que la règle 5 vient d'accorder."""
    veille["modifiees"] = [demande_seerr(77, saisons=(2,))]
    assert [v["download_id"] for v in app.run_veille()] == [f"trous-{SERIE}-s1"]


def test_une_serie_complete_est_examinee_sans_recherche(stugo, veille):
    for e in stugo["episodes"]:
        e["hasFile"] = True
    assert app.run_veille() == [] and stugo["recherches"] == []
    assert decisions() == [("veille", 1)]


def test_une_serie_laissee_par_la_limite_est_reprise_au_regard_suivant(stugo, veille):
    stugo["packs"] = []
    veille["commandes"] = []
    veille["modifiees"] = [demande_seerr(1, tvdb=TVDB), demande_seerr(2, tvdb=11), demande_seerr(3, tvdb=12)]
    assert len(app.run_veille()) == 2
    assert {j["download_id"] for j in journal() if j["decision"] == "veille"} == {"veille-1", "veille-2"}
    assert [v["download_id"] for v in app.run_veille()] == ["trous-12-s1"]


def test_avec_un_minimum_qui_exige_du_francais_la_vo_attend_le_passage_de_renfort(stugo, veille, monkeypatch):
    """Rien en français à la fin de la recherche : le passage de renfort, deux heures après la demande, prend la VO."""
    monkeypatch.setattr(app, "IMPORT_ASSIST_VEILLE_DRY_RUN", False)
    monkeypatch.setattr(app, "IMPORT_ASSIST_VO_DRY_RUN", False)
    opti(stugo)
    [verdict] = app.run_veille()
    assert not [r for r in stugo["recherches"] if r != "StuGo S01" and r != "StuGo"]
    assert verdict["decision"] == "pack-hole-wait" and stugo["ajouts"] == []
    assert "la VO de dernier recours attend le passage de renfort" in verdict["reason"]
    stugo["demandes"][0]["createdAt"] = stugo["ajoutee"] = il_y_a(3 * 3600)
    [verdict], _ = app.run_season_holes(contexte())
    assert verdict["decision"] == "pack-hole-fill" and "dernier recours" in verdict["reason"]


def test_entre_deux_passages_un_regard_toutes_les_5_minutes(monkeypatch):
    horloge = [1000.0]
    passages, regards = [], []

    class Fin(BaseException):
        pass

    def dormir(secondes):
        horloge[0] += secondes
        if horloge[0] > 2921:
            raise Fin

    monkeypatch.setattr(app.time, "time", lambda: horloge[0])
    monkeypatch.setattr(app.time, "sleep", dormir)
    monkeypatch.setattr(app, "IMPORT_ASSIST_INTERVAL", 900)
    monkeypatch.setattr(app, "SONARR_URL", "")
    monkeypatch.setattr(app, "_assist_arrs", lambda: [("radarr", "u", "k")])
    monkeypatch.setattr(app, "_assist_started", threading.Event())
    monkeypatch.setattr(app, "run_import_assist", lambda source: passages.append(horloge[0]))
    monkeypatch.setattr(app, "run_veille", lambda: regards.append(horloge[0]))
    with pytest.raises(Fin):
        app.import_assist_loop()
    assert passages == [1120, 2020, 2920]
    assert regards == [1420, 1720, 2320, 2620]
