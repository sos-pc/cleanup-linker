"""
Saisons trouées, décembre 2026 : les demandes Seerr de plus de 30 jours (élargissement), et le titre à tiret cherché
aussi sans lui (« Mushi-Shi » → « Mushishi »). Le cas StuGo de test_trous sert de base : 31 trous, un seul pack,
anglais et hongrois.
"""
# ruff: noqa: F811  (stugo : fixture importée de test_trous)
import pytest
import requests
from faux import faux_arr
from test_trous import TROUS, contexte, il_y_a, journal, remplacements, stugo  # noqa: F401  (stugo : fixture)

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

    def examen(url, cle, serie, saison, episodes, trous, file, clients, dry, ctx, autres):
        examens.append((saison, dry, set(trous), set(autres)))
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
    assert examens == [(1, False, TROUS, trous2), (2, False, trous2, TROUS)]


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


# ── Le score minimum du profil ───────────────────────────────────────────────

FRANCAIS = {"id": 1, "name": "Opti · Audio français",
            "specifications": [{"implementation": "LanguageSpecification", "negate": False, "required": False,
                                "fields": [{"name": "value", "value": 2}, {"name": "exceptLanguage", "value": False}]}]}
PACK_DE_SAISON = {"id": 2, "name": "Opti · Pack de saison",
                  "specifications": [{"implementation": "ReleaseTypeSpecification", "negate": False, "required": True,
                                      "fields": [{"name": "value", "value": 3}]}]}


def opti(stugo, minimum):
    """
    Le profil Opti, avec ce score minimum : le français +20 000 (seuil 15 000), le pack +200. Le pack anglais de StuGo
    y vaut 3300, hors bonus de pack.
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


def test_opti_prend_un_pack_en_vo_faute_de_francais(stugo):
    """Le minimum d'Opti (-10 000) accepte la VO : le pack anglais comble les trous."""
    opti(stugo, minimum=-10000)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-fill" and "pris en VO dans" in verdicts[0]["reason"]
    assert len(stugo["ajouts"]) == 1


def test_un_pack_sous_le_minimum_du_profil_n_est_pas_pris(stugo):
    opti(stugo, minimum=10000)
    verdicts, _ = app.run_season_holes(contexte())
    assert verdicts[0]["decision"] == "pack-hole-none" and verdicts[0]["episodes"] == []
    assert stugo["ajouts"] == [] and remplacements() == [] and decisions() == [("pack-hole-none", 0)]
