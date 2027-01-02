"""
Pas de preuve, pas de geste : la règle 7 ne jette un téléchargement que si rien ne dit qu'il vaut mieux que le fichier
en place. Chaque cas rejoue l'un des retraits « inutile » faits en prod entre novembre et décembre 2026 : une seule
perte, L'autre monde, une VF jugée sur le nom interne de son torrent.
"""
import contextlib
import os
import time

import pytest
from faux import FauxQbit, faux_arr

import app

DL = "e" * 40
JAPONAIS, ANGLAIS, FRANCAIS = 8, 1, 2
INCONNUE, HDTV, WEB720, WEB, BLURAY, WEB2160 = 0, 9, 14, 3, 7, 18
NOMS = {INCONNUE: "Unknown", HDTV: "HDTV-1080p", WEB720: "WEBRip-720p", WEB: "WEBDL-1080p", BLURAY: "Bluray-1080p",
        WEB2160: "WEBDL-2160p"}
FORMATS = [{"id": 17, "name": "VOSTFR", "specifications": [{
    "implementation": "ReleaseTitleSpecification", "negate": False, "required": False,
    "fields": [{"name": "value", "value": r"\b(VOSTFR|SUBFRENCH)\b"}]}]}]
REFUS = "Not a Custom Format upgrade for existing episode file(s). New: [] (0) do not improve on Existing: [] (80)"
SERIE = {"id": 377, "title": "Now and Then, Here and There", "path": "/data/Media/Séries animation/L'autre monde",
         "qualityProfileId": 7, "originalLanguage": {"id": JAPONAIS}}


def note(qualite, score, langues=(), formats=()):
    """Un jugement de l'*arr sur une release ou un fichier, tel que ses API le donnent."""
    return {"quality": {"quality": {"id": qualite, "name": NOMS[qualite]}}, "customFormatScore": score,
            "languages": [{"id": x} for x in langues], "customFormats": [{"id": 17, "name": f} for f in formats]}


def prise(jugement, **champs):
    return [dict(jugement, eventType="grabbed", date="2026-12-14T20:00:00Z", sourceTitle="Release", seriesId=377, episodeId=e,
                 **champs) for e in (1, 2)] if jugement else []


def en_place(jugement, audio="jpn", sous="", chemin=""):
    """Les fichiers des deux épisodes. `audio` à None : pistes jamais lues par l'*arr."""
    return [dict(jugement, id=900 + e, path=chemin,
                 mediaInfo=None if audio is None else {"audioLanguages": audio, "subtitles": sous}) for e in (1, 2)]


@pytest.fixture
def sonarr(monkeypatch, tmp_path):
    """Un faux Sonarr et ses deux épisodes, tous pourvus ; la corbeille et les renommages sont notés."""
    etat = {"prise": [], "en_place": [], "manualimport": [], "appels": [], "corbeille": [], "post": [], "seuil": 1600,
            "groupes": ((INCONNUE, HDTV, WEB720, WEB, BLURAY, WEB2160),)}

    def profil(_kw):
        return {"items": [{"id": 1000 + i, "items": [{"quality": {"id": q, "name": NOMS[q]}} for q in g]}
                          for i, g in enumerate(etat["groupes"])],
                "cutoff": 1000 + len(etat["groupes"]) - 1, "cutoffFormatScore": etat["seuil"], "minUpgradeFormatScore": 200,
                "upgradeAllowed": True}

    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "series/377"): SERIE,
        ("GET", "history"): lambda kw: {"records": etat["prise"]},
        ("GET", "episode"): [{"id": e, "seasonNumber": 1, "episodeNumber": e, "episodeFileId": 900 + e, "hasFile": True,
                              "monitored": True} for e in (1, 2)],
        ("GET", "episodefile"): lambda kw: etat["en_place"],
        ("GET", "qualityprofile/7"): profil,
        ("GET", "customformat"): FORMATS,
        ("GET", "manualimport"): lambda kw: etat["manualimport"],
        ("GET", "downloadclient"): [{"name": "qBittorrent", "fields": [{"name": "tvImportedCategory", "value": "[seed] Séries"}]}],
        ("GET", "parse"): {},
        ("DELETE", "queue/70"): {},
    }, etat["appels"]))
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: etat["corbeille"].append(arreter) or True)
    monkeypatch.setattr(app, "_qbit_post", lambda action, data: etat["post"].append((action, data)))
    monkeypatch.setattr(app, "_suspects", lambda dl: [])
    monkeypatch.setattr(app, "SEERR_URL", "")
    for nom in ("INUTILE", "NOM", "IDENTITE"):
        monkeypatch.setattr(app, f"IMPORT_ASSIST_{nom}_DRY_RUN", False)
    video = tmp_path / "video.mkv"
    video.write_bytes(b"x")
    etat["video"] = str(video)
    monkeypatch.setattr(app, "_torrent_videos", lambda t: [str(video)])
    monkeypatch.setattr(app, "scan_video_files", lambda dossier: {})
    return etat


def ligne(jugement, message, **champs):
    """Les deux lignes de la file de Sonarr pour ce téléchargement, avec la raison de son blocage."""
    return [dict(jugement, id=70, downloadId=DL.upper(), seriesId=377, episodeId=e, title="Release", downloadClient="qBittorrent",
                 trackedDownloadState="importBlocked", statusMessages=[{"title": "Release", "messages": [message]}], **champs)
            for e in (1, 2)]


def assister(records):
    t = {"hash": DL, "name": "L'autre monde S01 intégrale-NoTag", "progress": 1, "category": "Séries", "save_path": "/tmp"}
    ctx = {"torrents": {DL: t}, "categories": {}, "dry_run": False, "apercu": False, "ecartees": {}}
    return app._assist_download("sonarr", "http://sonarr.invalid", "k", DL, records, [], {}, ctx)[0]


def retires(etat):
    return [a[1] for a in etat["appels"] if a[0] == "DELETE"]


# ── Un nom pauvre ne dément pas la prise ─────────────────────────────────────

BLOQUE = "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible."
REFAIT = "Now and Then, Here and There S01 intégrale-NoTag"


@pytest.fixture
def autre_monde(sonarr, monkeypatch):
    """Le nom interne du torrent porte le titre du média, mais ni sa langue ni sa qualité : Sonarr le lit « Unknown », -20."""
    lu = {"series": {"id": 377, "title": SERIE["title"], "qualityProfileId": 7}, "episodes": [{"id": 1}, {"id": 2}],
          "parsedEpisodeInfo": {"seasonNumber": 1, "quality": note(INCONNUE, 0)["quality"]}, "customFormatScore": -20}
    monkeypatch.setattr(app, "_id_confirmee", lambda *a, **k: (REFAIT, "identité confirmée", lu))
    sonarr["en_place"] = en_place(note(HDTV, 80, [JAPONAIS]))
    return sonarr


def test_l_autre_monde_est_renomme_pas_jete(autre_monde):
    autre_monde["prise"] = prise(note(WEB720, 1710, [FRANCAIS], ["VFF"]))
    verdict = assister(ligne(note(WEB720, 1600, [FRANCAIS]), BLOQUE))
    assert verdict["decision"] == "rename"
    assert autre_monde["post"] == [("rename", {"hash": DL, "name": REFAIT})]
    assert autre_monde["corbeille"] == [] and retires(autre_monde) == []


def test_la_file_seule_suffit_a_en_douter(autre_monde):
    autre_monde["prise"] = prise(note(WEB720, 50))
    assert assister(ligne(note(WEB720, 1600, [FRANCAIS]), BLOQUE))["decision"] == "rename"


def test_quand_tout_concorde_il_part(autre_monde):
    """Resident Evil en VOSTFR, face à une MULTi française : chaque jugement le dit, il est inutile."""
    autre_monde["prise"] = prise(note(WEB720, 60))
    verdict = assister(ligne(note(WEB720, 50), BLOQUE))
    assert verdict["decision"] == "useless" and autre_monde["corbeille"] == [False] and retires(autre_monde) == ["queue/70"]
    assert ("la bibliothèque a déjà mieux (HDTV-1080p, score 80, pour les 2 épisodes) que la release Release "
            "(WEBRip-720p, score 60 ; WEBRip-720p, score 50 ; Unknown, score -20)") in verdict["reason"]


def test_un_telechargement_detache_de_son_media_n_est_plus_note(autre_monde):
    """Sans son média, Sonarr note la ligne 0 : ce zéro ne prouve rien, et la prise n'a pas su lire la qualité."""
    autre_monde["prise"] = prise(note(INCONNUE, 60))
    assert assister(ligne(note(WEB, 0), BLOQUE, orphelin=True))["decision"] == "rename-orphan"


# ── Le refus de l'*arr, à l'import ───────────────────────────────────────────

def langues_lues(*langues):
    return [{"path": "video.mkv", "languages": [{"id": x} for x in langues]}]


def test_un_refus_que_la_prise_annoncait(sonarr):
    """Veronica Mars : 22 900 à la prise, au moins 23 300 en place. Rien à vérifier de plus."""
    sonarr["prise"] = prise(note(WEB, 1500, [FRANCAIS]))
    sonarr["en_place"] = en_place(note(WEB, 1650, [FRANCAIS]), audio="fre")
    assert assister(ligne(note(WEB, 1500), REFUS))["decision"] == "useless"
    assert not [a for a in sonarr["appels"] if a[1] == "manualimport"]


@pytest.mark.parametrize("lues", [
    (JAPONAIS, ANGLAIS, 3, 26, 18, 43, 28),  # ce que Sonarr a lu de Beerus
    (ANGLAIS,),                              # ni la langue annoncée, ni l'originale : elle vient des pistes
    (FRANCAIS,),                             # il a vu le français, et refuse quand même : le profil en décide
])
def test_une_langue_lue_autre_que_l_originale_vaut_preuve(sonarr, lues):
    """Dragon Ball Super Beerus, le 24 décembre 2026 : annoncé en français, huit pistes audio, aucune en français."""
    sonarr["prise"] = prise(note(WEB, 1700, [FRANCAIS, JAPONAIS]))
    sonarr["en_place"] = en_place(note(WEB, 680, [JAPONAIS], ["VOSTFR"]), sous="fre")
    sonarr["manualimport"] = langues_lues(*lues)
    assert assister(ligne(note(WEB, 100, [JAPONAIS]), REFUS))["decision"] == "useless"


@pytest.mark.parametrize("lues", [(JAPONAIS,), (INCONNUE,), (INCONNUE, JAPONAIS), ()])
def test_une_vf_aux_pistes_sans_langue_reste(sonarr, lues):
    """Sans langue sur ses pistes, Sonarr retombe sur la langue originale : son refus ne dément pas la prise."""
    sonarr["prise"] = prise(note(WEB, 1700, [FRANCAIS]))
    sonarr["en_place"] = en_place(note(WEB, 80, [JAPONAIS]))
    sonarr["manualimport"] = langues_lues(*lues)
    verdict = assister(ligne(note(WEB, 60, [JAPONAIS]), REFUS))
    assert verdict["decision"] == "ignored" and "la prise annonçait du français, que Sonarr ne trouve pas" in verdict["reason"]
    assert sonarr["corbeille"] == [] and retires(sonarr) == []


def test_une_vostfr_que_sonarr_ne_voit_pas_reste(sonarr):
    """Les fichiers d'un pack VOSTFR ne portent pas toujours la marque, et Sonarr ne lit pas les sous-titres."""
    sonarr["prise"] = prise(note(WEB, 680, [JAPONAIS], ["VOSTFR"]))
    sonarr["en_place"] = en_place(note(WEB, 80, [JAPONAIS]), sous="eng/ara")
    verdict = assister(ligne(note(WEB, 60, [JAPONAIS]), REFUS))
    assert verdict["decision"] == "ignored" and "la prise annonçait une VOSTFR" in verdict["reason"]
    assert sonarr["corbeille"] == [] and not [a for a in sonarr["appels"] if a[1] == "manualimport"]


@pytest.mark.parametrize("fichier", [
    {"sous": "eng/fre"},                  # des sous-titres français dans ses pistes
    {"audio": "jpn/fre"},                 # une VF
    {"audio": None, "formats": ["VOSTFR"]},  # pistes jamais lues, mais son nom dit VOSTFR
    {"audio": None, "langues": [FRANCAIS]},  # pistes jamais lues, mais Sonarr le sait français
])
def test_une_vostfr_n_apporte_rien_a_un_fichier_qui_a_du_francais(sonarr, fichier):
    langues, formats = fichier.pop("langues", [JAPONAIS]), fichier.pop("formats", [])
    sonarr["prise"] = prise(note(WEB, 680, [JAPONAIS], ["VOSTFR"]))
    sonarr["en_place"] = en_place(note(WEB, 80, langues, formats), **fichier)
    assert assister(ligne(note(WEB, 60, [JAPONAIS]), REFUS))["decision"] == "useless"


def test_profil_4k_la_resolution_passe_avant_la_langue(sonarr):
    """Une VOSTFR 1080p face à une VO 2160p : le profil la met derrière, sous-titres ou pas."""
    sonarr["groupes"] = ((INCONNUE, WEB), (WEB2160,))
    sonarr["prise"] = prise(note(WEB, 680, [JAPONAIS], ["VOSTFR"]))
    sonarr["en_place"] = en_place(note(WEB2160, 80, [JAPONAIS]))
    assert assister(ligne(note(WEB, 60), REFUS))["decision"] == "useless"


def test_sans_prise_le_refus_de_sonarr_suffit(sonarr):
    """Un ajout à la main : rien n'était annoncé, l'*arr a lu les fichiers."""
    sonarr["en_place"] = en_place(note(WEB, 80, [JAPONAIS]))
    assert assister(ligne(note(WEB, 60), REFUS))["decision"] == "useless"


# ── Une version ajoutée par la règle 4 ───────────────────────────────────────

def ajouter(etape, jugement):
    """Sonarr ne l'a pas prise lui-même : son jugement est celui que la règle 4 a noté en l'ajoutant."""
    with app.get_db() as conn:
        conn.execute("DELETE FROM pack_replace")
    app._pack_register(377, 1, "trous-377-s1", {"hash": DL, "title": "Release", "jugement": app._jugement_arr(jugement)}, etape, {1, 2})


@pytest.mark.parametrize("etape,jugement,place,decision", [
    ("vo", note(WEB, 80, [JAPONAIS]), note(WEB, 1710, [FRANCAIS]), "useless"),       # la VF a fini avant la VO
    ("trous", note(WEB, 1710, [FRANCAIS]), note(WEB, 1710, [FRANCAIS]), "useless"),  # deux VF qui se valent
    ("trous", note(WEB, 1710, [FRANCAIS]), note(WEB, 80, [JAPONAIS]), "ignored"),    # une VF refusée devant une VO : à voir
])
def test_la_version_finie_en_second(sonarr, etape, jugement, place, decision):
    """Sonarr la refuse. Elle part en corbeille, où elle seede, si la bibliothèque a vraiment mieux."""
    ajouter(etape, jugement)
    sonarr["en_place"] = en_place(place)
    verdict = assister(ligne(note(WEB, 60), REFUS))
    assert verdict["decision"] == decision
    assert sonarr["corbeille"] == ([False] if decision == "useless" else [])
    assert ("à voir à la main" in verdict["reason"]) is (decision == "ignored")


@pytest.mark.parametrize("etape,cherches", [("vo", [[1, 2]]), ("trous", [])])
def test_seule_une_vo_importee_est_cherchee_en_francais(sonarr, monkeypatch, etape, cherches):
    """La version française est là : rien de plus à chercher, pas même l'épisode 3, que le pack a aussi et qu'un autre apporte."""
    ajouter(etape, note(WEB, 80, [JAPONAIS]))
    sonarr["en_place"] = en_place(note(WEB, 80))
    commandes, avant = [], app._arr_request

    def arr(methode, url, cle, route, **k):
        if (methode, route) == ("POST", "command"):
            return commandes.append(k["json"]["episodeIds"])
        absent = [{"id": 3, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "airDateUtc": "2000-01-01T00:00:00Z"}]
        return avant(methode, url, cle, route, **k) + (absent if route == "episode" else []) if route != "series/377" else SERIE

    monkeypatch.setattr(app, "_arr_request", arr)
    monkeypatch.setattr(app, "scan_video_files", lambda dossier: {os.stat(sonarr["video"]).st_ino: [sonarr["video"]]})
    qb = FauxQbit()
    qb.torrents = [{"hash": DL, "category": "Séries"}]
    monkeypatch.setattr(app, "qbit_session", lambda: contextlib.nullcontext(qb))
    clients = [{"name": "qBittorrent", "fields": [{"name": "tvImportedCategory", "value": "[seed] Séries"}]}]
    ctx = {"torrents": {DL: {"hash": DL, "progress": 1, "category": "Séries", "save_path": "/tmp"}}, "categories": {"[seed] Séries": "/tmp"},
           "dry_run": False, "apercu": False, "ecartees": {}}
    lignes = ligne(note(WEB, 80), "x")
    lignes.append(dict(lignes[0], episodeId=3))
    verdict, _ = app._assist_download("sonarr", "http://sonarr.invalid", "k", DL, lignes, clients, {}, ctx)
    assert verdict["decision"] == "seed" and qb.torrents[0]["category"] == "[seed] Séries"
    assert commandes == cherches


# ── Un téléchargement mort ───────────────────────────────────────────────────

def mort(monkeypatch, prise_, file_, place, seuil=1600):
    """Un film de Radarr pourvu, et un téléchargement mort qui ne le remplacerait que s'il valait mieux."""
    retraits = []
    profil = {"items": [{"id": 1000, "items": [{"quality": {"id": q, "name": n}} for q, n in NOMS.items()]}], "cutoff": 1000,
              "cutoffFormatScore": seuil, "minUpgradeFormatScore": 200, "upgradeAllowed": True}
    monkeypatch.setattr(app, "_arr_request", faux_arr({
        ("GET", "movie/388"): {"id": 388, "qualityProfileId": 7, "monitored": True, "hasFile": True},
        ("GET", "moviefile"): [place], ("GET", "history"): {"records": prise(prise_)}, ("GET", "qualityprofile/7"): profil,
        ("DELETE", "queue/71"): {}}, retraits))
    monkeypatch.setattr(app, "_assist_trash", lambda t, arreter=True: True)
    monkeypatch.setattr(app, "IMPORT_ASSIST_INUTILE_DRY_RUN", False)
    records = [dict(file_, id=71, title="L.invitee.de.l.hiver.1997.VOSTF.BR.1080P", movieId=388, indexer="Tracker")]
    t = {"hash": DL, "name": "x", "progress": 0.4, "downloaded": 5, "added_on": time.time() - 101 * 86400}
    verdict, _ = app._race_try("http://radarr.invalid", "k", DL, records, None, 101 * 86400, False,
                               {"torrents": {DL: t}, "apercu": False})
    return verdict, [a[1] for a in retraits if a[0] == "DELETE"]


def test_l_invitee_de_l_hiver_les_jugements_divergent(monkeypatch):
    """Sa prise disait « français », son nom dit VOSTF : dans le doute il reste, sans rien chercher (le film a un fichier)."""
    verdict, retraits = mort(monkeypatch, note(INCONNUE, 20000, [FRANCAIS]), note(WEB, 39), note(BLURAY, 60))
    assert verdict["decision"] == "dead-wait" and "le film a déjà un fichier" in verdict["reason"] and retraits == []


def test_un_mort_moins_bon_part(monkeypatch):
    verdict, retraits = mort(monkeypatch, note(WEB, 70), note(WEB, 39), note(BLURAY, 60))
    assert verdict["decision"] == "useless" and retraits == ["queue/71"]
    assert "un upgrade demande 200 points de plus) que cette release (WEBDL-1080p, score 70 ; WEBDL-1080p, score 39)" in verdict["reason"]


def test_ranma_le_fichier_en_place_est_au_seuil(monkeypatch):
    """Ranma ½, épisodes 15 à 21 : une release italienne illisible, face à une VF que rien ne remplacera plus."""
    verdict, retraits = mort(monkeypatch, note(INCONNUE, -20), note(INCONNUE, -20), note(BLURAY, 1935, [FRANCAIS]))
    assert verdict["decision"] == "useless" and "seuil du profil atteint" in verdict["reason"] and retraits == ["queue/71"]


# ── Le filet hors file ───────────────────────────────────────────────────────

@pytest.fixture
def oublie(sonarr, monkeypatch, tmp_path):
    """Un torrent fini, rangé après import, dont la bibliothèque n'utilise plus aucun fichier."""
    place = tmp_path / "bibliotheque.mkv"
    place.write_bytes(b"y")
    monkeypatch.setattr(app, "_assist_arrs", lambda: [("sonarr", "http://sonarr.invalid", "k")])
    monkeypatch.setattr(app, "scan_video_files", lambda dossier: {os.stat(place).st_ino: [str(place)]})
    sonarr["chemin"] = str(place)
    with app.get_db() as conn:
        conn.execute("DELETE FROM cleanup_log")

    def passer():
        t = {"hash": DL, "name": "Monster VF", "progress": 1, "category": "[seed] Séries", "save_path": "/tmp",
             "completion_on": time.time() - 40 * 86400}
        return app.run_forgotten(set(), {"torrents": {DL: t}, "apercu": False})
    sonarr["passer"] = passer
    return sonarr


def test_un_torrent_remplace_par_mieux_part(oublie):
    oublie["prise"] = prise(note(WEB, 100, [JAPONAIS]))
    oublie["en_place"] = en_place(note(WEB, 680, [JAPONAIS], ["VOSTFR"]), chemin=oublie["chemin"])
    [verdict], nouveaux = oublie["passer"]()
    assert verdict["decision"] == "useless" and nouveaux == 1 and oublie["corbeille"] == [False]
    assert "au moins aussi bons (WEBDL-1080p, score 680, pour les 2 épisodes) que la release (WEBDL-1080p, score 100)" in verdict["reason"]


@pytest.mark.parametrize("annonce,constat", [
    (note(WEB, 1700, [FRANCAIS]), "mais rien ne prouve qu'ils valent la release (WEBDL-1080p, score 1700 à la prise)"),
    (note(INCONNUE, 60), "mais rien ne prouve qu'ils valent la release (Unknown, score 60 à la prise)"),
])
def test_une_vf_remplacee_par_une_vo_reste(oublie, annonce, constat):
    """Monster, novembre 2026 : des VF ont cédé leur place à des VO. Leur torrent est la dernière copie de la VF."""
    oublie["prise"] = prise(annonce)
    oublie["en_place"] = en_place(note(WEB, 80, [JAPONAIS]), chemin=oublie["chemin"])
    [verdict], nouveaux = oublie["passer"]()
    assert verdict["decision"] == "useless-doubt" and nouveaux == 1 and constat in verdict["reason"]
    assert oublie["corbeille"] == []
    [verdict], nouveaux = oublie["passer"]()  # dit une fois pour toutes
    assert verdict["decision"] == "useless-doubt" and nouveaux == 0
    with app.get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT decision, dry_run, rule FROM assist_log")] == [("useless-doubt", 0, 7)]
