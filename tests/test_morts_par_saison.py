"""
Règle 4, une seule recherche : les épisodes qu'un téléchargement mort devait apporter rejoignent la recherche par
saison. Jusqu'à la fin de décembre 2026, la règle 6 les cherchait un par un, et ratait les packs. Cas réels : Vera S14,
Grey's Anatomy, StuGo, Mushi-Shi S02, Slime S04E08. Faux Sonarr, Prowlarr et qBittorrent ; vraie base.
"""
import re
import time

import pytest
import requests
from faux import FauxQbit, faux_arr

import app

JOUR = 86400
SERIE = 521
ANGLAIS, FRANCAIS, ALLEMAND = 1, 2, 4
WEB = {"quality": {"id": 3, "name": "WEBDL-1080p"}, "revision": {"version": 1}}
# Le profil Opti, réduit à ce qui compte ici : le français (+20 000), la marque VOSTFR (+10 000), une VO à 100.
FORMATS = [
    {"id": 1, "name": "Opti · Audio français", "specifications": [
        {"implementation": "LanguageSpecification", "negate": False, "required": False,
         "fields": [{"name": "value", "value": FRANCAIS}, {"name": "exceptLanguage", "value": False}]}]},
    {"id": 17, "name": "Opti · VOSTFR seul", "specifications": [
        {"implementation": "ReleaseTitleSpecification", "negate": False, "required": False,
         "fields": [{"name": "value", "value": r"\b(VOSTFR|SUBFRENCH)\b"}]}]},
]
PROFIL = {"items": [{"id": 1000, "items": [{"quality": WEB["quality"], "allowed": True}], "allowed": True}],
          "cutoff": 1000, "cutoffFormatScore": 23300, "minUpgradeFormatScore": 250, "upgradeAllowed": True,
          "minFormatScore": -10000, "formatItems": [{"format": 1, "score": 20000}, {"format": 17, "score": 10000}]}
# Les MULTi de The Old School, tracker français, ont la langue originale et le français ; celles des autres, non.
INDEXEURS = [{"name": "The Old School (API) (Prowlarr)", "fields": [
    {"name": "baseUrl", "value": "http://prowlarr:9696/11/"}, {"name": "multiLanguages", "value": [-2, FRANCAIS]}]}]
TOS, AUTRE = ("The Old School (API)", 11), ("seedpool (API)", 12)


def il_y_a(secondes):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - secondes))


def note(titre):
    """Ce que Sonarr donne à un titre : score, formats, langues. Une MULTi, sans son indexeur, est lue en VO."""
    langue = FRANCAIS if re.search(r"FRENCH|VFF", titre) else ALLEMAND if "GERMAN" in titre else ANGLAIS
    vostfr = "VOSTFR" in titre
    return {"customFormatScore": 100 + 20000 * (langue == FRANCAIS) + 10000 * vostfr, "languages": [{"id": langue}],
            "customFormats": [{"id": 1, "name": FORMATS[0]["name"]}] * (langue == FRANCAIS)
            + [{"id": 17, "name": FORMATS[1]["name"]}] * vostfr}


class Scene:
    """Une série de Sonarr, sa file, qBittorrent et Prowlarr. L'épisode n de la saison s a l'id s * 100 + n."""

    def __init__(self, titre, **saisons):
        self.titre, self.demandee, self.surveillee = titre, 20 * JOUR, True  # demandée dans Seerr depuis tant, ou None
        self.episodes = [{"id": s * 100 + n, "seasonNumber": s, "episodeNumber": n, "monitored": True, "hasFile": False,
                          "episodeFileId": 0, "airDateUtc": "2025-01-11T00:00:00Z"}
                         for cle, nombre in saisons.items() for s in [int(cle[1:])] for n in range(1, nombre + 1)]
        self.file, self.torrents, self.prises, self.fichiers = [], {}, {}, []
        self.prowlarr, self.contenus, self.refusees = [], {}, []
        self.recherches, self.lus, self.ajouts, self.appels, self.corbeille, self.routes = [], [], [], [], [], {}
        self.qbit = FauxQbit()

    def fiche(self):
        return {"id": SERIE, "title": self.titre, "tvdbId": 1, "monitored": self.surveillee, "qualityProfileId": 10, "tags": [],
                "added": il_y_a(50 * JOUR), "originalLanguage": {"id": ANGLAIS},
                "seasons": [{"seasonNumber": s, "monitored": True} for s in sorted({e["seasonNumber"] for e in self.episodes})]}

    def parse(self, titre):
        m = re.match(r"(.+?)[. ]S(\d\d)(?:E(\d\d)(?:-?E(\d\d))?)?(?![0-9])", titre, re.IGNORECASE)
        if not m:
            return {}
        nom, saison = m.group(1).replace(".", " "), int(m.group(2))
        numeros = list(range(int(m.group(3)), int(m.group(4) or m.group(3)) + 1)) if m.group(3) else []
        connue = app._series_title_key(nom) == app._series_title_key(self.titre)
        return dict(note(titre), series=self.fiche() if connue else None,
                    episodes=[e for e in self.episodes if connue and e["seasonNumber"] == saison and e["episodeNumber"] in numeros],
                    parsedEpisodeInfo={"seriesTitle": nom, "seasonNumber": saison, "episodeNumbers": numeros,
                                       "fullSeason": not numeros, "quality": WEB, "releaseTitle": titre, "languages": []})

    def release(self, titre, sources, indexeur=AUTRE, videos=None, taille=1_000_000_000):
        """Une release de Prowlarr et ses vidéos : tous les épisodes de la saison pour un pack, le sien sinon."""
        saison = int(re.search(r"S(\d\d)", titre).group(1))
        if videos is None:
            videos = [f"{titre}.mkv"] if re.search(r"S\d\dE", titre) else [
                f"{self.titre.replace(' ', '.')}.S{saison:02d}E{e['episodeNumber']:02d}.mkv"
                for e in self.episodes if e["seasonNumber"] == saison]
        lien = f"http://prowlarr.invalid/{len(self.contenus)}"
        # Deux trackers ne donnent jamais le même torrent : leur nom distingue les empreintes.
        self.contenus[lien] = app._bencode({"info": {"name": titre, "piece length": 16384, "pieces": b"\0" * 20, "source": indexeur[0],
                                                     "files": [{"length": 900_000_000, "path": [v]} for v in videos]}})
        self.prowlarr.append({"title": titre, "protocol": "torrent", "downloadUrl": lien, "seeders": sources, "size": taille,
                              "indexer": indexeur[0], "indexerId": indexeur[1]})
        return app._torrent_meta(self.contenus[lien])["hash"]

    def telecharge(self, h, titre, *episodes, heures=100, recu=0.0, prive=False, prise=True, mort=True, **t):
        """Un téléchargement de la file ; mort : rien reçu depuis `heures`. `prise` : Sonarr l'a pris lui-même."""
        depuis = time.time() - heures * 3600
        self.torrents[h] = dict({"hash": h, "name": titre, "category": "USERS séries", "tags": "", "state": "stalledDL",
                                 "progress": recu, "downloaded": int(recu * 1e9), "completed": int(recu * 1e9), "seen_complete": -1,
                                 "added_on": depuis, "last_activity": depuis, "num_seeds": 0 if mort else 3, "dlspeed": 0,
                                 "private": prive}, **t)
        for i in episodes:
            ligne = dict(note(titre), id=len(self.file) + 1, downloadId=h.upper(), seriesId=SERIE, episodeId=i, title=titre,
                         quality=WEB, trackedDownloadState="downloading")
            self.file.append(ligne)
            self.routes[("DELETE", f"queue/{ligne['id']}")] = {}
        if prise:
            self.prises[h.upper()] = dict(note(titre), eventType="grabbed", quality=WEB, sourceTitle=titre)

    def pourvoir(self, titre, *episodes):
        """Ces épisodes ont un fichier, importé d'une release de ce titre."""
        for e in self.episodes:
            if e["id"] in episodes:
                e.update(hasFile=True, episodeFileId=9000 + e["id"])
                self.fichiers.append(dict(note(titre), id=9000 + e["id"], quality=WEB, seasonNumber=e["seasonNumber"]))

    def ajouter(self, cand, categorie, ref, seulement=None):
        """Comme Sonarr, la file montre un pack sous tous les épisodes de sa saison, même ceux qu'il n'apportera pas."""
        self.ajouts.append((cand["title"], seulement))
        lu = self.parse(cand["title"])
        episodes = lu["episodes"] or [e for e in self.episodes if e["seasonNumber"] == lu["parsedEpisodeInfo"]["seasonNumber"]]
        self.telecharge(cand["hash"], cand["title"], *(e["id"] for e in episodes), heures=0, prise=False, mort=False, tags="cleanup-linker")

    def passage(self, **ctx):
        en_cours = {}
        for q in self.file:
            en_cours.setdefault(q["downloadId"].lower(), []).append(q)
        return app.run_season_holes({"torrents": self.torrents, "categories": {}, "dry_run": False, "apercu": False,
                                     "ecartees": {}, **ctx}, [("sonarr", "http://sonarr.invalid", "k", en_cours)])

    def attendre(self, secondes):
        """Le passage suivant a lieu plus tard : le journal et les téléchargements vieillissent d'autant."""
        with app.get_db() as conn:
            conn.execute("UPDATE assist_log SET at = at - ?", (secondes,))
        for t in self.torrents.values():
            t["added_on"] -= secondes
            t["last_activity"] -= secondes

    def arrive(self, h, titre, *episodes):
        """Ce téléchargement finit : ses épisodes ont un fichier, et il sort de la file."""
        self.pourvoir(titre, *episodes)
        self.file = [q for q in self.file if q["downloadId"].lower() != h]
        del self.torrents[h]

    def retires(self):
        return [a[1] for a in self.appels if a[0] == "DELETE"]


@pytest.fixture
def scene(monkeypatch):
    """Rend de quoi monter une scène : scene("Vera", s14=2)."""
    def panne(*args, **kwargs):
        raise requests.ConnectionError("Seerr injoignable")

    def monter(titre, **saisons):
        sc = Scene(titre, **saisons)
        sc.routes.update({
            ("GET", "series"): lambda kw: [sc.fiche()], ("GET", f"series/{SERIE}"): lambda kw: sc.fiche(),
            ("GET", "episode"): lambda kw: sc.episodes, ("GET", "queue/details"): lambda kw: sc.file,
            ("GET", "episodefile"): lambda kw: sc.fichiers, ("GET", "blocklist"): lambda kw: {"records": sc.refusees},
            ("GET", "history"): lambda kw: {"records": [p for h, p in sc.prises.items() if h == kw["params"]["downloadId"]]},
            ("GET", "parse"): lambda kw: sc.parse(kw["params"]["title"]), ("GET", "qualityprofile/10"): PROFIL,
            ("GET", "customformat"): FORMATS, ("GET", "indexer"): INDEXEURS,
            ("GET", "downloadclient"): [{"name": "Défaut", "enable": True, "implementation": "QBittorrent", "tags": [],
                                         "fields": [{"name": "tvCategory", "value": "USERS séries"}]}]})
        monkeypatch.setattr(app, "_arr_request", faux_arr(sc.routes, sc.appels))
        monkeypatch.setattr(app, "_seerr_tv_requests", lambda depuis: [
            {"media": {"tvdbId": 1, "tmdbId": 1}, "createdAt": il_y_a(sc.demandee)}] if sc.demandee else [])
        monkeypatch.setattr(app, "_prowlarr_search", lambda requete: sc.recherches.append(requete) or list(sc.prowlarr))
        monkeypatch.setattr(app, "_fetch_torrent", lambda lien: sc.lus.append(lien) or sc.contenus[lien])
        monkeypatch.setattr(app, "qbit_get_torrents", lambda s: list(sc.torrents.values()))
        monkeypatch.setattr(app, "qbit_session", lambda: _Session(sc.qbit))
        monkeypatch.setattr(app, "_qbit_add", sc.ajouter)
        monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: sc.corbeille.append((t["hash"], arreter)) or True)
        return sc

    for nom, valeur in {"SONARR_URL": "http://sonarr.invalid", "SONARR_API_KEY": "tests", "SEERR_URL": "http://seerr.invalid",
                        "SEERR_API_KEY": "tests", "PROWLARR_URL": "http://prowlarr.invalid", "PROWLARR_API_KEY": "tests",
                        "IMPORT_ASSIST_MORT_ESSAIS": 5, "_seerr_search": panne, "_seerr_get": panne}.items():
        monkeypatch.setattr(app, nom, valeur)
    for nom in ("PACK", "TROUS", "MORT", "MORT_JAMAIS", "INUTILE"):
        monkeypatch.setattr(app, f"IMPORT_ASSIST_{nom}_DRY_RUN", False)
    with app.get_db() as conn:
        conn.execute("DELETE FROM pack_replace")
    return monter


class _Session:
    def __init__(self, qbit):
        self.qbit = qbit

    def __enter__(self):
        return self.qbit

    def __exit__(self, *exc):
        return False


def videos(titre, saison, *numeros):
    return [f"{titre}.S{saison:02d}E{n:02d}.mkv" for n in numeros]


# ── Les cas de décembre 2026 : un pack, du premier coup ──────────────────────

def test_vera_s14_un_seul_pack_pour_les_deux_episodes(scene):
    """
    Le 24 décembre, la règle 6 prenait une version à 1 source pour l'épisode 2, et la règle 4 un pack en VO pour
    l'épisode 1 seul. Le pack français, à 2 sources, a été pris à la main deux jours plus tard : il avait les deux.
    """
    vera = scene("Vera", s14=2)
    vera.telecharge("a1" * 20, "Vera.S14E01.HDTV.x264-S4LVE", 1401, heures=13)
    vera.telecharge("a2" * 20, "Vera.S14E02.FiNAL.MULTi.1080p.AMZN.WEB.H264-NoNE", 1402, heures=13)
    vera.release("Vera.S14E02.HDTV.x264-S4LVE", 1)
    vera.release("Vera.S14E01.FRENCH.720p.WEB.H264-XX", 0, TOS)
    vera.release("Vera.S14.1080p.WEB.H264-Kitsune", 16)
    vera.release("Vera.S14.MULTi.1080p.AMZN.WEB.H264-NoNE", 2, TOS)
    [verdict], nouveaux = vera.passage()
    assert vera.ajouts == [("Vera.S14.MULTi.1080p.AMZN.WEB.H264-NoNE", videos("Vera", 14, 1, 2))]
    assert vera.recherches == ["Vera S14"] and nouveaux == 1
    assert "2 épisode(s) diffusé(s) et sans fichier, dont 2 qu'un téléchargement mort devait apporter" in verdict["reason"]
    assert vera.corbeille == [] and vera.retires() == []  # les deux morts restent : une source peut revenir


@pytest.mark.parametrize("saison,nombre,morts", [(4, 17, (1, 2)), (1, 9, range(1, 10)), (2, 27, range(1, 28)), (6, 24, range(3, 25))])
def test_greys_anatomy_un_pack_francais(scene, saison, nombre, morts):
    """S04, le 26 décembre : « aucune autre version » par épisode, un pack français à 288 sources par saison."""
    greys = scene("Greys Anatomy", **{f"s{saison}": nombre})
    greys.telecharge("b1" * 20, f"Greys.Anatomy.S{saison:02d}.MULTi.1080p.WEB.H264-AAA", *(saison * 100 + n for n in morts), recu=0.1)
    greys.release(f"Greys.Anatomy.S{saison:02d}.HUN.ENG.1080p.WEB-DL.H264-HUN", 59)
    greys.release(f"Greys.Anatomy.S{saison:02d}E01.FRENCH.1080p.WEB.H264-BBB", 400, TOS)
    greys.release(f"Greys.Anatomy.S{saison:02d}.MULTi.1080p.WEB.H264-CCC", 288, TOS)
    greys.passage()
    assert greys.ajouts == [(f"Greys.Anatomy.S{saison:02d}.MULTi.1080p.WEB.H264-CCC",
                             videos("Greys.Anatomy", saison, *range(1, nombre + 1)))]


def test_mushi_shi_la_version_en_plus_morte_ne_tient_rien(scene):
    """Deux versions mortes pour les mêmes épisodes : la saison 2 est restée sans recherche du 12 au 19 décembre."""
    mushi = scene("Mushi Shi", s2=20)
    mushi.pourvoir("Mushi.Shi.S02.VOSTFR.1080p-XX", *range(201, 211))
    mushi.telecharge("c1" * 20, "Mushi.Shi.S02.1080p.BluRay-AAA", *range(211, 221), heures=500)
    mushi.telecharge("c2" * 20, "Mushi.Shi.S02.1080p.BluRay-BBB", *range(211, 221), heures=200)
    mushi.release("Mushi.Shi.S02.1080p.BluRay-Delivroozzi", 12)
    mushi.passage()
    assert mushi.ajouts == [("Mushi.Shi.S02.1080p.BluRay-Delivroozzi", videos("Mushi.Shi", 2, *range(11, 21)))]


def test_stugo_la_vo_qui_arrive_et_la_vf_qui_attend(scene):
    """Le pack en VO a des sources et apporte tout ; la VF de l'épisode mort n'en a pas, elle est prise aussi."""
    stugo = scene("StuGo", s1=6)
    stugo.telecharge("d1" * 20, "StuGo.S01E02.FRENCH.1080p.WEB.H264-FW", 102, heures=13)
    stugo.release("StuGo.S01.720p.DSNP.WEB-DL.HUN.ENG-donthave", 3)
    stugo.release("StuGo.S01E02.FRENCH.1080p.WEB.H264-ZZ", 0, TOS)
    stugo.release("StuGo.S01E03.FRENCH.1080p.WEB.H264-ZZ", 0, TOS)  # un trou ordinaire : Sonarr la prend lui-même
    [verdict], _ = stugo.passage()
    assert stugo.ajouts == [("StuGo.S01E02.FRENCH.1080p.WEB.H264-ZZ", ["StuGo.S01E02.FRENCH.1080p.WEB.H264-ZZ.mkv"]),
                            ("StuGo.S01.720p.DSNP.WEB-DL.HUN.ENG-donthave", videos("StuGo", 1, *range(1, 7)))]
    with app.get_db() as conn:
        assert [r[0] for r in conn.execute("SELECT stage FROM pack_replace ORDER BY id")] == ["trous", "vo"]
    assert "pris dans StuGo.S01E02" in verdict["reason"] and "; et pris en VO dans StuGo.S01.720p" in verdict["reason"]


# ── Un épisode qui a déjà un fichier ─────────────────────────────────────────

@pytest.mark.parametrize("en_place,sort", [
    ("Slime.S04E08.VOSTFR.1080p.WEB-XX", False),  # Slime S04E08 : la VF, même retirée par le tracker, attend
    ("Slime.S04E08.1080p.WEB-XX", False),         # StuGo S01E02, le 21 novembre : la VO finie la première avait fait retirer la VF
    ("Slime.S04E08.FRENCH.1080p.WEB-XX", True),
])
def test_une_vf_morte_ne_sort_que_devant_une_vf(scene, en_place, sort):
    slime = scene("Slime", s4=8)
    slime.pourvoir(en_place, *range(401, 409))
    slime.telecharge("e1" * 20, "Slime.S04E08.FRENCH.1080p.WEB.H264-AAA", 408)
    slime.release("Slime.S04E08.FRENCH.1080p.WEB.H264-BBB", 109, TOS)
    verdicts, _ = slime.passage()
    assert slime.recherches == [] and slime.ajouts == []  # l'épisode a un fichier : rien n'est cherché
    assert slime.corbeille == ([("e1" * 20, True)] if sort else []) and slime.retires() == (["queue/1"] if sort else [])
    assert [v["decision"] for v in verdicts] == (["useless"] if sort else [])
    if sort:
        assert "rien reçu depuis son ajout" in verdicts[0]["reason"] and "la bibliothèque a déjà mieux" in verdicts[0]["reason"]


def test_un_prive_entame_partage_ce_qu_il_a_recu(scene):
    """Grey's S01, S02 et S06, le 26 décembre, faits à la main : jamais arrêtés, sans télécharger le reste."""
    greys = scene("Greys Anatomy", s1=9)
    greys.pourvoir("Greys.Anatomy.S01.FRENCH.1080p.WEB-CCC", *range(101, 110))
    greys.telecharge("b1" * 20, "Greys.Anatomy.S01.FRENCH.1080p.WEB-AAA", *range(101, 110), recu=0.4, prive=True)
    greys.qbit.fichiers["b1" * 20] = [{"name": "E01.mkv", "progress": 1}, {"name": "E02.mkv", "progress": 0.3}, {"name": "E03.mkv", "progress": 0}]
    ecartes = []
    greys.qbit.post = lambda url, data=None, timeout=None: ecartes.append((url.rsplit("/", 1)[-1], data)) or app_rep()
    greys.qbit.torrents = [greys.torrents["b1" * 20]]
    [verdict], _ = greys.passage()
    assert verdict["decision"] == "useless" and "où il continue de seeder" in verdict["reason"]
    assert ecartes == [("filePrio", {"hash": "b1" * 20, "id": "1|2", "priority": "0"})]
    assert greys.corbeille == [("b1" * 20, False)] and greys.retires() == ["queue/1"]


def app_rep():
    from faux import Rep
    return Rep()


@pytest.mark.parametrize("demandee", [20 * JOUR, None])
def test_la_version_de_l_outil_sort_quand_l_original_gagne(scene, demandee):
    """Elle n'est pas dans l'historique de Sonarr : son jugement est celui que la règle 4 a noté en la prenant."""
    vera = scene("Vera", s14=2)
    vera.demandee = demandee
    vera.telecharge("a1" * 20, "Vera.S14.MULTi.FRENCH.1080p.WEB-AAA", 1401, 1402)
    nouveau = vera.release("Vera.S14.FRENCH.1080p.WEB-BBB", 5, TOS)
    vera.passage()
    assert [a[0] for a in vera.ajouts] == ["Vera.S14.FRENCH.1080p.WEB-BBB"]
    vera.torrents[nouveau]["progress"] = 0.2
    assert vera.passage() == ([], 0)  # elle avance : rien à chercher, rien à sortir
    vera.arrive("a1" * 20, "Vera.S14.MULTi.FRENCH.1080p.WEB-AAA", 1401, 1402)
    [verdict], _ = vera.passage()
    assert verdict["decision"] == "useless" and verdict["reason"].startswith("reçu à 20%, et la bibliothèque a déjà mieux")
    assert vera.corbeille == [(nouveau, True)]


def test_en_simulation_de_l_elargissement_rien_ne_sort(scene):
    """Une demande de plus de 30 jours suit la simulation de l'élargissement, active ici : la sortie aussi."""
    vera = scene("Vera", s14=1)
    vera.demandee = 40 * JOUR
    vera.pourvoir("Vera.S14E01.FRENCH.1080p.WEB-BBB", 1401)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401)
    [verdict], _ = vera.passage()
    assert verdict["decision"] == "useless" and vera.corbeille == [] and vera.retires() == []


def test_un_pack_ne_tient_que_ses_episodes(scene):
    """Pris pour l'épisode 1, il est en file sous toute la saison : l'épisode 2, dont la version meurt ensuite, est cherché."""
    vera = scene("Vera", s14=2)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.telecharge("a2" * 20, "Vera.S14E02.FRENCH.1080p.WEB-AAA", 1402, heures=9.5)
    vera.release("Vera.S14.FRENCH.1080p.WEB-BBB", 5, TOS)
    vera.passage()
    assert vera.ajouts == [("Vera.S14.FRENCH.1080p.WEB-BBB", videos("Vera", 14, 1))]
    vera.attendre(3 * 3600)
    vera.release("Vera.S14E02.FRENCH.1080p.WEB-CCC", 5, TOS)
    vera.passage()
    assert [a[0] for a in vera.ajouts[1:]] == ["Vera.S14E02.FRENCH.1080p.WEB-CCC"]


@pytest.mark.parametrize("sort,cherchee", [("vivante", False), ("morte", True), ("en corbeille", True)])
def test_une_version_que_sonarr_ne_suit_pas(scene, sort, cherchee):
    """Absente de sa file, la version ajoutée tient ses épisodes tant qu'elle peut les apporter."""
    vera = scene("Vera", s14=1)
    nouveau = vera.release("Vera.S14.FRENCH.1080p.WEB-BBB", 5, TOS)
    vera.passage()
    vera.file = []
    vera.attendre(4 * JOUR)
    vera.torrents[nouveau].update({"vivante": {}, "morte": {"num_seeds": 0}, "en corbeille": {"category": app.TARGET_CAT}}[sort])
    vera.passage()
    assert vera.recherches == ["Vera S14"] * (2 if cherchee else 1)


# ── Les sources ──────────────────────────────────────────────────────────────

def test_sans_source_la_premiere_qui_en_a_est_prise_aussi(scene):
    """La mieux notée, quel que soit son nombre de sources, et avec elle la première qui en a. Pas d'autre."""
    vera = scene("Vera", s14=2)
    vera.release("Vera.S14.FRENCH.VOSTFR.1080p.WEB-AAA", 0, TOS)
    vera.release("Vera.S14.FRENCH.VOSTFR.1080p.WEB-BBB", 0, TOS)
    vera.release("Vera.S14.FRENCH.1080p.WEB-CCC", 1, TOS)
    vera.release("Vera.S14.FRENCH.1080p.WEB-DDD", 0, TOS)
    vera.release("Vera.S14.1080p.WEB-EEE", 90)
    vera.passage()
    assert [a[0] for a in vera.ajouts] == ["Vera.S14.FRENCH.VOSTFR.1080p.WEB-AAA", "Vera.S14.FRENCH.1080p.WEB-CCC"]


def test_une_mort_relance_la_recherche_sans_attendre_trois_jours(scene):
    vera = scene("Vera", s14=2)
    vera.telecharge("a1" * 20, "Vera.S14E01.1080p.WEB-AAA", 1401, heures=13)
    vera.telecharge("a2" * 20, "Vera.S14E02.1080p.WEB-AAA", 1402, heures=9.5)  # mort dans deux heures et demie
    for recherches in (1, 1, 1, 2, 2, 2):  # un passage par heure
        vera.passage()
        assert vera.recherches == ["Vera S14"] * recherches
        vera.attendre(3600)
    vera.attendre(3 * JOUR)
    vera.passage()
    assert vera.recherches == ["Vera S14"] * 3


def test_une_mort_pendant_la_recherche_n_est_pas_oubliee(scene):
    """La recherche dure une minute ou deux : l'épisode 2, mort entre-temps, est cherché à l'heure suivante, une seule fois."""
    vera = scene("Vera", s14=2)
    vera.telecharge("a1" * 20, "Vera.S14E01.1080p.WEB-AAA", 1401, heures=13)
    vera.telecharge("a2" * 20, "Vera.S14E02.1080p.WEB-AAA", 1402, heures=12 - 1 / 60)
    vera.passage()
    vera.attendre(60)
    vera.attendre(-60)  # le verdict est noté une minute après le début, quand l'épisode 2 vient de mourir
    with app.get_db() as conn:
        conn.execute("UPDATE assist_log SET at = at + 90")
    for recherches in (2, 2, 2):
        vera.attendre(3600)
        vera.passage()
        assert vera.recherches == ["Vera S14"] * recherches


@pytest.mark.parametrize("mortes,prises", [(5, 1), (6, 0)])
def test_cinq_autres_versions_au_plus_sans_source(scene, mortes, prises):
    vera = scene("Vera", s14=1)
    for n in range(mortes):
        vera.telecharge(f"{n}a" * 20, f"Vera.S14E01.FRENCH.1080p.WEB-{n}", 1401, heures=13)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-NEUVE", 0, TOS)
    vera.passage()
    assert len(vera.ajouts) == prises


def test_apres_cinq_autres_versions_mortes_il_faut_des_sources(scene):
    vera = scene("Vera", s14=1)
    for n in range(6):
        vera.telecharge(f"{n}a" * 20, f"Vera.S14E01.FRENCH.1080p.WEB-{n}", 1401, heures=13)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-NEUVE", 0, TOS)
    vera.passage()
    assert vera.recherches == ["Vera S14"] and vera.ajouts == []
    vera.attendre(2 * JOUR)
    vera.telecharge("7a" * 20, "Vera.S14E01.FRENCH.1080p.WEB-7", 1401, heures=13)
    vera.passage()
    assert vera.recherches == ["Vera S14"]  # une mort de plus ne relance plus rien
    vera.attendre(2 * JOUR)
    vera.release("Vera.S14E01.1080p.WEB-VIVANTE", 2)
    vera.passage()
    assert vera.ajouts == [("Vera.S14E01.1080p.WEB-VIVANTE", ["Vera.S14E01.1080p.WEB-VIVANTE.mkv"])]


def test_la_meme_release_sur_un_autre_tracker_est_une_autre_version(scene):
    """Même titre, même taille : la première est le mort, déjà dans qBittorrent ; l'autre a des sources."""
    vera = scene("Vera", s14=1)
    mort = vera.release("Vera.S14E01.FRENCH.1080p.WEB-AAA", 0, TOS)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-AAA", 30, ("C411", 33))
    vera.telecharge(mort, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    [verdict], _ = vera.passage()
    assert "pris dans Vera.S14E01.FRENCH.1080p.WEB-AAA (C411, 30 sources" in verdict["reason"] and len(vera.ajouts) == 1


def test_les_torrents_lus_sont_comptes(scene):
    """Quatre packs incomplets lus, pas un de plus ; les versions déjà dans qBittorrent ne comptent pas."""
    vera = scene("Vera", s14=3)
    for n in range(5):
        h = vera.release(f"Vera.S14.FRENCH.VOSTFR.1080p.WEB-{n}", 9, TOS)
        vera.torrents[h] = {"hash": h, "progress": 0}
    for n in range(6):
        vera.release(f"Vera.S14.FRENCH.1080p.WEB-{n}", 9, TOS, videos=videos("Vera", 14, 1, 2))
    [verdict], _ = vera.passage()
    assert verdict["decision"] == "pack-hole-none" and len(vera.lus) == 5 + 4


# ── Ce qu'une release d'épisode peut faire ───────────────────────────────────

def test_cinq_episodes_cinq_versions(scene):
    """Sans pack, chaque épisode a la sienne, et une seule. Les secondes versions des autres ne font pas oublier le dernier."""
    vera = scene("Vera", s14=5)
    for n in range(1, 6):
        vera.telecharge(f"a{n}" * 20, f"Vera.S14E0{n}.FRENCH.1080p.WEB-AAA", 1400 + n, heures=13)
        vera.release(f"Vera.S14E0{n}.FRENCH.1080p.WEB-BBB", 9 if n < 5 else 1, TOS)
        if n < 5:
            vera.release(f"Vera.S14E0{n}.FRENCH.1080p.WEB-CCC", 8, TOS)
    [verdict], _ = vera.passage()
    assert sorted(a[0] for a in vera.ajouts) == [f"Vera.S14E0{n}.FRENCH.1080p.WEB-BBB" for n in range(1, 6)]
    assert verdict["episodes"] == [1401, 1402, 1403, 1404, 1405] and len(vera.lus) == 5


@pytest.mark.parametrize("mort,prises", [(True, ["Vera.S14.FRENCH.1080p.WEB-BBB", "Vera.S14E03.FRENCH.1080p.WEB-CCC"]), (False, [])])
def test_un_pack_sans_l_episode_du_mort(scene, mort, prises):
    """Seul l'épisode d'un téléchargement mort peut manquer au pack : une release à lui l'apporte."""
    vera = scene("Vera", s14=3)
    if mort:
        vera.telecharge("a1" * 20, "Vera.S14E03.FRENCH.1080p.WEB-AAA", 1403, heures=13)
    vera.release("Vera.S14.FRENCH.1080p.WEB-BBB", 9, TOS, videos=videos("Vera", 14, 1, 2))
    vera.release("Vera.S14E03.FRENCH.1080p.WEB-CCC", 9, TOS)
    vera.passage()
    assert [a[0] for a in vera.ajouts] == prises


def test_une_saison_en_cours_de_diffusion(scene):
    """Aucun pack possible : l'épisode du téléchargement mort vient seul ; celui d'hier soir attend ses 24 h."""
    serie = scene("The Pitt", s3=5)
    serie.pourvoir("The.Pitt.S03E01.FRENCH.1080p.WEB-AAA", 301)
    serie.episodes[3]["airDateUtc"] = il_y_a(12 * 3600)
    serie.episodes[4]["airDateUtc"] = il_y_a(-6 * JOUR)
    serie.telecharge("f1" * 20, "The.Pitt.S03E03.FRENCH.1080p.WEB-AAA", 303, heures=13)
    for n in (2, 3, 4):
        serie.release(f"The.Pitt.S03E0{n}.FRENCH.1080p.WEB-BBB", 40, TOS)
    [verdict], _ = serie.passage()
    assert [a[0] for a in serie.ajouts] == ["The.Pitt.S03E03.FRENCH.1080p.WEB-BBB"]
    assert verdict["episodes"] == [303] and "2 épisode(s) diffusé(s) et sans fichier, dont 1 qu'un" in verdict["reason"]


def test_un_doublage_etranger_n_est_pas_une_vo(scene):
    """Les profils notent un doublage allemand comme une VO : il ne remplace pas pour autant un épisode."""
    vera = scene("Vera", s14=1)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.release("Vera.S14E01.GERMAN.1080p.WEB-DEU", 80)
    vera.release("Vera.S14E01.1080p.WEB-ENG", 1)
    vera.passage()
    assert [a[0] for a in vera.ajouts] == ["Vera.S14E01.1080p.WEB-ENG"]


@pytest.mark.parametrize("contenu,prise", [(["abcdef.mkv"], True), (["Vera.S14E02.mkv"], False), (["a.mkv", "b.mkv"], False)])
def test_une_seule_video_au_nom_illisible(scene, contenu, prise):
    """Le titre de la release fait foi, sauf si la vidéo dit un autre épisode, ou si elles sont plusieurs."""
    vera = scene("Vera", s14=2)
    vera.pourvoir("Vera.S14E02.FRENCH.1080p.WEB-AAA", 1402)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-BBB", 9, TOS, videos=contenu)
    vera.passage()
    assert vera.ajouts == ([("Vera.S14E01.FRENCH.1080p.WEB-BBB", contenu)] if prise else [])


def test_la_liste_noire_de_sonarr_vaut_aussi_ici(scene):
    vera = scene("Vera", s14=1)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.refusees = [{"sourceTitle": "Vera.S14E01.FRENCH.1080p.WEB-PIEGE"}, {"sourceTitle": None}]  # une ligne sans titre n'écarte rien
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-PIEGE", 500, TOS)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-BBB", 2, TOS)
    vera.passage()
    assert [a[0] for a in vera.ajouts] == ["Vera.S14E01.FRENCH.1080p.WEB-BBB"]


def test_un_episode_special(scene):
    """La saison 0 n'est cherchée que pour ce qu'un téléchargement mort devait apporter."""
    vera = scene("Vera", s0=3)
    vera.telecharge("a1" * 20, "Vera.S00E02.FRENCH.1080p.WEB-AAA", 2, heures=13)
    for n in (1, 2):
        vera.release(f"Vera.S00E0{n}.FRENCH.1080p.WEB-BBB", 4, TOS)
    [verdict], _ = vera.passage()
    assert vera.recherches == ["Vera S00"] and [a[0] for a in vera.ajouts] == ["Vera.S00E02.FRENCH.1080p.WEB-BBB"]
    assert verdict["reason"].startswith("1 épisode(s) diffusé(s) et sans fichier, dont 1 ")


# ── Ce que rien n'attend ─────────────────────────────────────────────────────

def test_une_serie_que_personne_n_a_demandee(scene):
    """Ses épisodes manquants ne sont pas cherchés ; ceux d'un téléchargement mort le sont, comme avec la règle 6."""
    vera = scene("Vera", s14=3)
    vera.demandee = None
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.release("Vera.S14.FRENCH.1080p.WEB-BBB", 9, TOS)
    vera.passage()
    assert vera.ajouts == [("Vera.S14.FRENCH.1080p.WEB-BBB", videos("Vera", 14, 1))]


def test_un_passage_complet(scene, monkeypatch):
    """De la file de Sonarr à la prise : le passage horaire confie les téléchargements morts à la recherche par saison."""
    vera = scene("Vera", s14=1)
    vera.demandee = None
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)
    vera.release("Vera.S14E01.FRENCH.1080p.WEB-BBB", 9, TOS)
    vera.routes[("GET", "queue")] = lambda kw: {"records": vera.file, "totalRecords": len(vera.file)}
    monkeypatch.setattr(app, "run_grab_sweep", lambda en_cours, ctx: ([], 0, set()))  # le contrôle des prises a ses tests
    [verdict] = app.run_import_assist(source="tests")
    assert verdict["decision"] == "pack-hole-fill" and [a[0] for a in vera.ajouts] == ["Vera.S14E01.FRENCH.1080p.WEB-BBB"]


def test_sans_mort_une_serie_non_demandee_n_est_pas_lue(scene):
    vera = scene("Vera", s14=3)
    vera.demandee = None
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, mort=False)
    assert vera.passage() == ([], 0) and [a[1] for a in vera.appels] == ["series"]


@pytest.mark.parametrize("quoi", ["épisode", "série", "règle 5"])
def test_rien_ne_l_attend_rien_n_est_cherche(scene, quoi):
    """
    Pokémon Horizons, le 24 novembre 2026 : des épisodes rangés par un alias en saison 20, non surveillée, ont lancé 28
    recherches et autant de prises mortes.
    """
    pokemon = scene("Pokemon", s20=2)
    pokemon.telecharge("a1" * 20, "Pokemon.S20E01.FRENCH.1080p.WEB-NOTAG", 2001, heures=20)
    pokemon.release("Pokemon.S20E01.FRENCH.1080p.WEB-BBB", 9, TOS)
    if quoi == "épisode":
        pokemon.episodes[0]["monitored"] = pokemon.episodes[1]["monitored"] = False
    pokemon.surveillee = quoi != "série"
    assert pokemon.passage(ecartees={SERIE: {20}} if quoi == "règle 5" else {}) == ([], 0)
    assert pokemon.recherches == [] and pokemon.ajouts == []


def test_sonarr_ou_seerr_ne_repond_pas(scene, monkeypatch):
    """Le détrompeur a besoin de Seerr : sans lui, la recherche ne prendrait rien et la saison attendrait trois jours."""
    vera = scene("Vera", s14=1)
    vera.telecharge("a1" * 20, "Vera.S14E01.FRENCH.1080p.WEB-AAA", 1401, heures=13)

    def panne(depuis):
        raise requests.ConnectionError("Seerr injoignable")

    monkeypatch.setattr(app, "_seerr_tv_requests", panne)
    assert vera.passage() == ([], 0) and vera.recherches == []
