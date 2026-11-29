"""Dateisystem-Adapter fuer den BlobStore-Port.

Layout: <wurzel>/<benutzer_id>/<hash[:2]>/<hash>. Pool pro Nutzer isoliert
(kein Cross-User-Dedup, kein Info-Leak). Schreiben ist atomar (temp + fsync +
rename), damit ein Absturz nie einen halben Block hinterlaesst.

Volume-Marker: am Pool-Wurzelverzeichnis liegt eine Datei .kellerwolke_pool mit
einer UUID, die zugleich in der DB steht. Vor jedem put/get/delete wird geprueft,
ob diese Datei da ist und passt - nur dann ist BEWIESEN, dass das richtige
Laufwerk gemountet ist. Fehlt der Mount (abgehaengter Mountpoint = leeres
Verzeichnis auf der Systemplatte), schlaegt die Pruefung fehl und es wird gar
nicht geschrieben, statt still auf die falsche Platte auszuweichen.
"""

import errno
import hashlib
import os
import tempfile
import time
from pathlib import Path

from app.ports import DateiZuGross, SpeicherNichtVerfuegbar

MARKER_DATEI = ".kellerwolke_pool"
# Vorsilbe der Zwischendateien beim Schreiben (liegen im Benutzerordner, bis sie zum Block umbenannt sind)
TEMP_VORSILBE = ".kw-schreibt-"

_UNGESETZT = object()  # Sentinel: "Parameter nicht uebergeben" vs. ausdruecklich None

# Fehler, mit denen ein Netzlaufwerk (SMB) kurz hakt, statt zu scheitern (KW-16): "Resource temporarily unavailable",
# "Host is down", Zeitablauf, veralteter Verweis. Sie werden einige Male mit wachsender Pause wiederholt; bleibt es
# dabei, gilt der Speicher als nicht verfuegbar (503 mit Retry-After), nicht als Fehler der Anfrage (500).
VORUEBERGEHEND = frozenset({errno.EAGAIN, errno.EHOSTDOWN, errno.ETIMEDOUT, errno.ESTALE, errno.ECONNRESET})
WIEDERHOLEN_PAUSEN = (0.2, 0.5, 1.0, 2.0, 4.0)


def voruebergehend(fehler: BaseException) -> bool:
    return isinstance(fehler, OSError) and fehler.errno in VORUEBERGEHEND


def nicht_verfuegbar(fehler: OSError) -> SpeicherNichtVerfuegbar:
    return SpeicherNichtVerfuegbar(f"Speicher hakt: {fehler.strerror or fehler}")


def wiederholt(fn, *args, pausen=None):
    """Ruft fn auf und wiederholt sie bei vorübergehenden Fehlern des Laufwerks; danach SpeicherNichtVerfuegbar.
    Nur für Schritte, die sich gefahrlos wiederholen lassen (Umbenennen, Anlegen, Öffnen, Löschen, Nachsehen)."""
    for pause in (*(WIEDERHOLEN_PAUSEN if pausen is None else pausen), None):
        try:
            return fn(*args)
        except OSError as f:
            if not voruebergehend(f):
                raise
            if pause is None:
                raise nicht_verfuegbar(f) from f
            time.sleep(pause)


class FilesystemBlobStore:
    def __init__(self, wurzel, marker=None) -> None:
        self.wurzel = Path(wurzel)
        self._marker = marker

    def setze_wurzel(self, neu, marker=_UNGESETZT) -> None:
        """Wechselt die Pool-Wurzel zur Laufzeit (nach dem Verschieben der
        Datenablage auf ein anderes Laufwerk). Wird marker uebergeben, wird der
        erwartete Marker mitgewechselt; sonst bleibt der bisherige bestehen."""
        self.wurzel = Path(neu)
        if marker is not _UNGESETZT:
            self._marker = marker

    @property
    def marker(self):
        return self._marker

    def _marker_pfad(self) -> Path:
        return self.wurzel / MARKER_DATEI

    def marker_schreiben(self, marker: str) -> None:
        """Legt die Marker-Datei am Pool-Wurzelverzeichnis an (Erst-Einrichtung
        oder Adoption eines bestehenden Pools). Setzt zugleich den erwarteten
        Marker. Nur aufrufen, wenn das richtige Laufwerk gemountet ist."""
        self.wurzel.mkdir(parents=True, exist_ok=True)
        self._marker_pfad().write_text(marker)
        self._marker = marker

    @staticmethod
    def vorhandener_marker(pfad) -> "str | None":
        """Marke einer am Pfad schon liegenden Pool-Wurzel, sonst None (auch wenn der Pfad nicht lesbar ist)."""
        try:
            return (Path(pfad) / MARKER_DATEI).read_text().strip() or None
        except OSError:
            return None

    def verfuegbar(self) -> bool:
        """True nur, wenn die Marker-Datei der echten Platte da ist und passt."""
        if not self._marker:
            return False
        try:
            return self._marker_pfad().read_text().strip() == self._marker
        except OSError:
            return False

    def _sichern(self) -> None:
        if not self.verfuegbar():
            raise SpeicherNichtVerfuegbar(
                f"Objekt-Pool nicht erreichbar: {self.wurzel}"
            )

    def _pfad(self, benutzer_id: str, blob_hash: str) -> Path:
        return self.wurzel / benutzer_id / blob_hash[:2] / blob_hash

    def put(self, benutzer_id: str, daten: bytes) -> tuple[str, bool]:
        """Legt die Bytes ab und liefert (hash, neu_geschrieben). neu_geschrieben
        ist False, wenn der Block schon vorhanden war (Dedup)."""
        self._sichern()
        blob_hash = hashlib.sha256(daten).hexdigest()
        ziel = self._pfad(benutzer_id, blob_hash)
        if ziel.exists():
            return blob_hash, False
        wiederholt(lambda: ziel.parent.mkdir(parents=True, exist_ok=True))
        fd, tmp = wiederholt(tempfile.mkstemp, "", TEMP_VORSILBE, str(ziel.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(daten)
                f.flush()
                os.fsync(f.fileno())
            wiederholt(os.replace, tmp, ziel)
            self._verzeichnis_fsync(ziel.parent)
        except BaseException as f:
            self.temp_verwerfen(tmp)
            if voruebergehend(f):
                raise nicht_verfuegbar(f) from f
            raise
        return blob_hash, True

    def put_strom(self, benutzer_id: str, quelle, max_bytes: int = 0,
                  stueck: int = 1024 * 1024) -> tuple[str, bool, int]:
        """Wie put, aber stueckweise aus einem Datei-Objekt - die Datei landet nie
        vollstaendig im Speicher, der Bedarf bleibt konstant (ein Stueck).

        Der inhaltsadressierte Name steht erst am Ende fest, deshalb: erst in eine
        temporaere Datei UNTERHALB der Pool-Wurzel schreiben (gleiches Dateisystem
        -> spaeteres rename ist atomar) und dabei mithashen, dann umbenennen.
        Liefert (hash, neu_geschrieben, groesse).
        """
        self._sichern()
        hasher = hashlib.sha256()
        groesse = 0
        f, tmp = self.temp_anlegen(benutzer_id)
        try:
            with f:
                while True:
                    brocken = quelle.read(stueck)
                    if not brocken:
                        break
                    groesse += len(brocken)
                    # Grenze WAEHREND des Lesens durchsetzen: sonst muesste erst
                    # alles ankommen, nur um es dann abzulehnen.
                    if max_bytes and groesse > max_bytes:
                        raise DateiZuGross(f"Datei größer als {max_bytes} Bytes")
                    hasher.update(brocken)
                    f.write(brocken)
                f.flush()
                os.fsync(f.fileno())
            blob_hash = hasher.hexdigest()
            return blob_hash, self.uebernehmen(benutzer_id, tmp, blob_hash), groesse
        except BaseException as f:
            self.temp_verwerfen(tmp)
            if voruebergehend(f):
                raise nicht_verfuegbar(f) from f
            raise

    # --- Bausteine fuer Schreiber, die selbst entscheiden (Speicherklassen, Umzug) ---------------------------------

    def temp_anlegen(self, benutzer_id: str):
        """Offene temporaere Datei im Benutzerordner des Pools (gleiches Dateisystem wie das Ziel, das spaetere
        Umbenennen ist atomar) und ihr Pfad. Der Aufrufer schreibt, fsynct und schliesst sie, dann uebernehmen() oder
        temp_verwerfen()."""
        basis = self.wurzel / benutzer_id
        wiederholt(lambda: basis.mkdir(parents=True, exist_ok=True))
        fd, tmp = wiederholt(tempfile.mkstemp, "", TEMP_VORSILBE, str(basis))
        return os.fdopen(fd, "wb"), Path(tmp)

    def uebernehmen(self, benutzer_id: str, tmp, blob_hash: str) -> bool:
        """Macht die fertige temporaere Datei zum Block blob_hash. False, wenn er schon da war (Dedup); dann
        verschwindet die temporaere Datei."""
        ziel = self._pfad(benutzer_id, blob_hash)
        if wiederholt(ziel.exists):
            wiederholt(os.unlink, tmp)
            return False
        wiederholt(lambda: ziel.parent.mkdir(parents=True, exist_ok=True))

        def umbenennen():
            try:
                os.replace(tmp, ziel)
            except FileNotFoundError:
                # Ein Versuch davor kam an, meldete aber einen Fehler: dann liegt der Block schon am Ziel.
                if not ziel.exists():
                    raise

        wiederholt(umbenennen)
        self._verzeichnis_fsync(ziel.parent)
        return True

    @staticmethod
    def temp_verwerfen(tmp) -> None:
        """Beste Mühe: bleibt die Zwischendatei liegen (Laufwerk hakt), räumt zwischendateien_aufraeumen sie später."""
        try:
            wiederholt(os.unlink, tmp, pausen=(0.2, 0.5))
        except (FileNotFoundError, SpeicherNichtVerfuegbar):
            pass

    def zwischendateien_aufraeumen(self, aelter_als: float) -> tuple[int, int]:
        """Entfernt liegengebliebene Zwischendateien abgebrochener Schreibvorgänge (Name mit TEMP_VORSILBE oder dem
        früheren "tmp", direkt im Benutzerordner), die älter als aelter_als Sekunden sind; laufende sind jünger.
        Liest nur die oberste Ebene der Benutzerordner, nie den ganzen Pool. Liefert (Anzahl, Bytes)."""
        self._sichern()
        grenze = time.time() - aelter_als
        anzahl = groesse = 0
        for benutzer in wiederholt(lambda: [d for d in os.scandir(self.wurzel) if d.is_dir()]):
            for e in wiederholt(lambda: list(os.scandir(benutzer.path))):
                if not e.is_file() or not e.name.startswith(("tmp", TEMP_VORSILBE)) or len(e.name) == 64:
                    continue
                st = e.stat()
                if st.st_mtime < grenze:
                    try:
                        wiederholt(os.unlink, e.path)
                        anzahl += 1
                        groesse += st.st_size
                    except FileNotFoundError:
                        pass
        return anzahl, groesse

    def datei(self, benutzer_id: str, blob_hash: str) -> Path:
        """Pfad des Blocks, ob es ihn gibt oder nicht (ohne Pruefung der Marke)."""
        return self._pfad(benutzer_id, blob_hash)

    @staticmethod
    def _verzeichnis_fsync(ordner: Path) -> None:
        """Macht den Verzeichnis-Eintrag nach dem Rename dauerhaft (Crash-
        Sicherheit). Auf Dateisystemen ohne Verzeichnis-fsync (z.B. exFAT)
        bestmoeglich - Fehler werden ignoriert."""
        try:
            dfd = os.open(str(ordner), os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def get(self, benutzer_id: str, blob_hash: str) -> bytes:
        self._sichern()
        return self._pfad(benutzer_id, blob_hash).read_bytes()

    def get_bereich(self, benutzer_id: str, blob_hash: str, start: int = 0,
                    laenge: int = -1) -> bytes:
        """Liest NUR den angeforderten Ausschnitt (seek + read), ohne den ganzen
        Block anzufassen. Grundlage fuers Spulen: ein Sprung im Player darf nicht
        die komplette Datei von der Platte holen."""
        self._sichern()
        with open(self._pfad(benutzer_id, blob_hash), "rb") as f:
            if start:
                f.seek(start)
            return f.read(laenge) if laenge >= 0 else f.read()

    def exists(self, benutzer_id: str, blob_hash: str) -> bool:
        return self._pfad(benutzer_id, blob_hash).exists()

    def pfad(self, benutzer_id: str, blob_hash: str):
        """Lokaler Pfad des Blocks - nur fuer Werkzeuge, die zwingend eine echte
        Datei brauchen (z.B. ffmpeg, das selbst gezielt hineinspringt, statt sie
        zu lesen). Bewusst als Zugestaendnis dieses Adapters: ein entfernter
        Speicher hat keinen Pfad und liefert dann None, der Aufrufer muss ohne
        auskommen."""
        self._sichern()
        p = self._pfad(benutzer_id, blob_hash)
        return p if p.exists() else None

    def delete(self, benutzer_id: str, blob_hash: str) -> None:
        self._sichern()
        try:
            wiederholt(self._pfad(benutzer_id, blob_hash).unlink)
        except FileNotFoundError:
            pass
