"""
Les logs : sur la console, celle que lit `docker logs`, et dans un fichier par jour
à côté de la base, « logs/AAAA-MM-JJ.log ».

`docker logs` repart de zéro à chaque déploiement : ces fichiers gardent l'historique,
LOG_RETENTION_DAYS jours. Une alerte est une ligne qui commence par « ALERTE » :
`grep ^ALERTE` les retrouve toutes. Voir alertes.py pour ce qui en fait une.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import time

ALERTE = 35  # entre WARNING et ERROR
logging.addLevelName(ALERTE, "ALERTE")

_FICHIER = re.compile(r"\d{4}-\d\d-\d\d\.log")


class _Format(logging.Formatter):
    """« date niveau message » ; une alerte : « ALERTE date message », toujours sur une seule ligne."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        if record.levelno != ALERTE:
            return super().format(record)
        return f"ALERTE {self.formatTime(record)} {' '.join(record.getMessage().split())}"


class _ParJour(logging.Handler):
    """
    Un fichier par jour, daté comme les lignes qu'il contient. Les trois processus de
    gunicorn écrivent le même : chaque ligne part en une seule écriture, en ajout. Le
    fichier est rouvert à chaque ligne, quelques centaines par jour : pas de rotation à
    accorder entre processus, et un fichier effacé revient à la ligne suivante.
    """

    def __init__(self, dossier: str, jours: int) -> None:
        super().__init__()
        self.setFormatter(_Format())
        self.dossier, self.jours, self.jour = dossier, jours, ""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            jour = time.strftime("%Y-%m-%d", time.localtime(record.created))
            os.makedirs(self.dossier, exist_ok=True)
            if jour != self.jour:
                self.jour = jour
                self._purger(record.created)
            fd = os.open(os.path.join(self.dossier, f"{jour}.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, f"{self.format(record)}\n".encode("utf-8", "replace"))
            finally:
                os.close(fd)
        except Exception:
            self.handleError(record)  # disque plein, dossier interdit : dit sur la console, sans rien arrêter

    def _purger(self, maintenant: float) -> None:
        """Efface les fichiers de plus de `jours` jours, et rien d'autre que des fichiers de ce nom. 0 garde tout."""
        if self.jours <= 0:
            return
        limite = time.strftime("%Y-%m-%d.log", time.localtime(maintenant - self.jours * 86400))
        for nom in os.listdir(self.dossier):
            if _FICHIER.fullmatch(nom) and nom < limite:
                with contextlib.suppress(FileNotFoundError):  # un autre processus vient de le faire
                    os.remove(os.path.join(self.dossier, nom))


def console() -> None:
    sortie = logging.StreamHandler()
    sortie.setFormatter(_Format())
    logging.basicConfig(level=logging.INFO, handlers=[sortie])


def par_jour(dossier: str, jours: int) -> None:
    """
    Écrit aussi chaque ligne dans le fichier du jour, celles de gunicorn comprises : il
    garde les siennes pour lui, et c'est lui qui dit qu'un worker trop lent a été tué.
    """
    fichiers = _ParJour(dossier, jours)
    for nom in (None, "gunicorn.error"):
        logging.getLogger(nom).addHandler(fichiers)
