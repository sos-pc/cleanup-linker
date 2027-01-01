"""
Les logs : un fichier par jour, partagé par les trois processus de gunicorn, et des alertes qu'un
`grep ^ALERTE` retrouve. Et le démarrage du service, qui les installe avec ses boucles.
"""
import logging
import multiprocessing
import os
import time

import pytest

import alertes
import app
import etat
import logs

JOUR = 86400
MIDI = time.mktime((2026, 12, 31, 12, 0, 0, 0, 0, -1))


def _ligne(message, instant=MIDI, niveau=logging.INFO):
    record = logging.LogRecord("app", niveau, __file__, 1, message, None, None)
    record.created, record.msecs = instant, 0
    return record


def test_un_fichier_par_jour(tmp_path):
    fichiers = logs._ParJour(str(tmp_path / "logs"), 365)
    fichiers.emit(_ligne("Sync terminée"))
    fichiers.emit(_ligne("Règle 4 : rien à combler", MIDI + JOUR))
    fichiers.emit(_ligne("Encore", MIDI + JOUR))
    assert sorted(os.listdir(tmp_path / "logs")) == ["2026-12-31.log", "2027-01-01.log"]
    assert (tmp_path / "logs" / "2026-12-31.log").read_text(encoding="utf-8") == "2026-12-31 12:00:00,000 INFO Sync terminée\n"
    assert len((tmp_path / "logs" / "2027-01-01.log").read_text(encoding="utf-8").splitlines()) == 2


def test_une_alerte_commence_par_alerte_et_tient_sur_une_ligne(tmp_path):
    fichiers = logs._ParJour(str(tmp_path), 365)
    fichiers.emit(_ligne("import coincé : Vera\n  (No files found\tare eligible)", niveau=logs.ALERTE))
    fichiers.emit(_ligne("rien d'une ALERTE", niveau=logging.ERROR))
    lignes = (tmp_path / "2026-12-31.log").read_text(encoding="utf-8").splitlines()
    assert lignes[0] == "ALERTE 2026-12-31 12:00:00,000 import coincé : Vera (No files found are eligible)"
    assert lignes[1].startswith("2026-12-31 12:00:00,000 ERROR ")


@pytest.mark.parametrize("jours,gardes", [
    (30, {"2026-12-01.log", "2026-12-31.log"}),
    (0, {"2025-12-31.log", "2026-11-30.log", "2026-12-01.log", "2026-12-31.log"}),
])
def test_retention(tmp_path, jours, gardes):
    """Seuls les fichiers de logs trop vieux partent : rien d'autre dans le dossier n'est touché."""
    autres = {"notes.log", "2025-12-31.log.gz", "2025-12-31.txt"}
    for nom in {"2025-12-31.log", "2026-11-30.log", "2026-12-01.log"} | autres:
        (tmp_path / nom).write_text("x")
    logs._ParJour(str(tmp_path), jours).emit(_ligne("Bonjour"))
    assert set(os.listdir(tmp_path)) == gardes | autres


def _ecrire(fichiers, qui):
    for n in range(200):
        fichiers.emit(_ligne(f"{qui} {n} " + "é" * 300))


def test_trois_processus_ecrivent_le_meme_fichier(tmp_path):
    """Le maître de gunicorn et ses deux workers : aucune ligne perdue, ni coupée par une autre."""
    fichiers = logs._ParJour(str(tmp_path), 365)
    processus = [multiprocessing.get_context("fork").Process(target=_ecrire, args=(fichiers, q)) for q in "abc"]
    for p in processus:
        p.start()
    for p in processus:
        p.join()
    lignes = (tmp_path / "2026-12-31.log").read_text(encoding="utf-8").splitlines()
    assert sorted(lignes) == sorted(f"2026-12-31 12:00:00,000 INFO {q} {n} " + "é" * 300 for q in "abc" for n in range(200))


def test_un_dossier_inaccessible_n_arrete_rien(tmp_path, capsys):
    (tmp_path / "logs").write_text("un fichier à la place du dossier")
    logs._ParJour(str(tmp_path / "logs"), 365).emit(_ligne("Bonjour"))
    assert "Logging error" in capsys.readouterr().err


def test_le_demarrage_installe_les_fichiers_et_les_boucles(tmp_path, monkeypatch):
    lances = []

    class Fil:
        def __init__(self, target, daemon=None, **_):
            self.target = target

        def start(self):
            lances.append(self.target)

    monkeypatch.setattr(app.threading, "Thread", Fil)
    monkeypatch.setattr(app, "init_db", lambda: None)
    monkeypatch.setattr(app, "DB_PATH", str(tmp_path / "db.sqlite"))
    racine, gunicorn = logging.getLogger(), logging.getLogger("gunicorn.error")
    monkeypatch.setattr(gunicorn, "propagate", False)  # comme le règle gunicorn
    avant = list(racine.handlers), list(gunicorn.handlers), racine.level
    racine.setLevel(logging.INFO)
    try:
        assert app.create_app() is app.app
        gunicorn.error("Worker (pid:12) was sent SIGKILL!")
    finally:
        racine.handlers[:], gunicorn.handlers[:] = avant[0], avant[1]
        racine.setLevel(avant[2])
    assert lances == [app.sync_loop, app.import_assist_loop, etat.boucle, alertes.boucle]
    [fichier] = os.listdir(tmp_path / "logs")
    contenu = (tmp_path / "logs" / fichier).read_text(encoding="utf-8")
    assert "INFO Corbeille globale : " in contenu and "ERROR Worker (pid:12) was sent SIGKILL!" in contenu
