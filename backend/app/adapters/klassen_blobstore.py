"""BlobStore über zwei Speicherklassen (KW-17): Haupt (große Platten) und wahlweise Schnell (SSD).

Beide Klassen sind gewöhnliche FilesystemBlobStores mit eigener Marke. Dieser Adapter entscheidet beim Schreiben mit
der Klassenregel, wohin ein Block geht, und findet ihn beim Lesen: erst am vermerkten Ort (blob.ort, vom Aufrufer
mitgegeben), sonst in der anderen Klasse. Ein Block liegt im Regelfall in genau einer Klasse; nur während eines
Umzugs kurz in beiden, mit gleichem Inhalt (inhaltsadressiert, unveränderlich).

Ohne Schnell-Pool verhält er sich wie der Haupt-Pool allein.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import time
from dataclasses import dataclass

from app.adapters.filesystem_blobstore import FilesystemBlobStore, nicht_verfuegbar, voruebergehend, wiederholt
from app.ports import DateiZuGross, SpeicherNichtVerfuegbar
from app.speicherklassen import HAUPT, SCHNELL, Klassenregel, andere

STUECK = 1024 * 1024
# So lange gilt eine Messung des freien Platzes auf Schnell (Sekunden); spart den Systemaufruf je Upload.
_PLATZ_GUELTIG = 30.0


@dataclass(frozen=True)
class Abgelegt:
    """Ergebnis eines Schreibens: Hash, ob dieser Aufruf den Block erzeugt hat, Größe und Klasse, in der er liegt."""

    hash: str
    neu: bool
    groesse: int
    ort: str


class KlassenBlobStore:
    def __init__(self, haupt: FilesystemBlobStore, schnell: FilesystemBlobStore | None, regel: Klassenregel,
                 reserve: int = 0) -> None:
        self.haupt = haupt
        self.schnell = schnell
        self.regel = regel
        self.reserve = reserve
        self._platz: tuple[float, int] | None = None  # (Zeitpunkt, frei) der letzten Messung auf Schnell

    # --- Klassen ------------------------------------------------------------------------------------------------

    def klassen(self) -> dict[str, FilesystemBlobStore]:
        """Die eingerichteten Klassen, Haupt zuerst."""
        return {HAUPT: self.haupt, **({SCHNELL: self.schnell} if self.schnell is not None else {})}

    def klasse(self, ort: str) -> FilesystemBlobStore:
        store = self.klassen().get(ort)
        if store is None:
            raise SpeicherNichtVerfuegbar(f"Speicherklasse {ort} ist nicht eingerichtet")
        return store

    def _reihenfolge(self, ort: str | None) -> list[FilesystemBlobStore]:
        """Wo gelesen wird: am vermerkten Ort, dann in der anderen Klasse. Ohne Vermerk zuerst Schnell (ein
        fehlender Block kostet dort nur einen Blick auf die SSD)."""
        k = self.klassen()
        erster = ort if ort in k else (SCHNELL if SCHNELL in k else HAUPT)
        return [k[erster]] + [s for n, s in k.items() if n != erster]

    def verfuegbar(self) -> bool:
        """True nur, wenn jede eingerichtete Klasse da ist (Marke passt)."""
        return all(s.verfuegbar() for s in self.klassen().values())

    def schnell_frei(self) -> int | None:
        """Freier Platz auf der Schnell-Platte (kurz zwischengespeichert), None ohne Schnell-Klasse."""
        if self.schnell is None:
            return None
        jetzt = time.monotonic()
        if self._platz is None or jetzt - self._platz[0] > _PLATZ_GUELTIG:
            try:
                frei = shutil.disk_usage(self.schnell.wurzel).free
            except OSError:
                frei = 0
            self._platz = (jetzt, frei)
        return self._platz[1]

    def schnell_hat_platz(self, zusaetzlich: int = 0) -> bool:
        frei = self.schnell_frei()
        return frei is not None and frei - zusaetzlich > self.reserve

    def ziel_fuer(self, name: str | None, groesse: int | None) -> str:
        """Klasse eines neuen Blocks nach der Regel; ohne Schnell-Pool, wenn er nicht erreichbar ist oder dort kein
        Platz mehr ist: Haupt (Schreiben scheitert nie an Schnell)."""
        if self.schnell is None or not self.schnell.verfuegbar() or not self.schnell_hat_platz(groesse or 0):
            return HAUPT
        return self.regel.klasse(name, groesse)

    # --- Schreiben ----------------------------------------------------------------------------------------------

    def ablegen_strom(self, benutzer_id: str, quelle, max_bytes: int = 0, name: str | None = None,
                      groesse: int | None = None) -> Abgelegt:
        """Schreibt stückweise in die Klasse nach der Regel. Ohne bekannte Größe beginnt ein Block auf Schnell und
        weicht auf Haupt aus, sobald er über die Grenze wächst (das bis dahin Geschriebene zieht mit). Liegt der
        Inhalt schon in einer Klasse, bleibt er dort (Dedup über beide Klassen)."""
        ort = self.ziel_fuer(name, groesse)
        grenze = self.regel.wachs_grenze(name)
        darf_wachsen = ort == HAUPT or grenze is None
        store = self.klasse(ort)
        store._sichern()
        hasher = hashlib.sha256()
        geschrieben = 0
        f, tmp = store.temp_anlegen(benutzer_id)
        try:
            while True:
                brocken = quelle.read(STUECK)
                if not brocken:
                    break
                if max_bytes and geschrieben + len(brocken) > max_bytes:
                    raise DateiZuGross(f"Datei größer als {max_bytes} Bytes")
                if not darf_wachsen and geschrieben + len(brocken) >= grenze:
                    f, tmp = self._nach_haupt(benutzer_id, f, tmp, store)
                    store, ort, darf_wachsen = self.haupt, HAUPT, True
                hasher.update(brocken)
                f.write(brocken)
                geschrieben += len(brocken)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            blob_hash = hasher.hexdigest()
            for anderer_ort, anderer in self.klassen().items():
                if anderer_ort != ort and not store.datei(benutzer_id, blob_hash).exists() \
                        and anderer.datei(benutzer_id, blob_hash).exists():
                    store.temp_verwerfen(tmp)
                    return Abgelegt(blob_hash, False, geschrieben, anderer_ort)
            return Abgelegt(blob_hash, store.uebernehmen(benutzer_id, tmp, blob_hash), geschrieben, ort)
        except BaseException as fehler:
            f.close()
            store.temp_verwerfen(tmp)
            if voruebergehend(fehler):
                raise nicht_verfuegbar(fehler) from fehler
            raise

    def _nach_haupt(self, benutzer_id, f, tmp, von: FilesystemBlobStore):
        """Ein Block auf Schnell ist über die Grenze gewachsen: das Geschriebene nach Haupt umlenken."""
        self.haupt._sichern()
        f.flush()
        f.close()
        neu_f, neu_tmp = self.haupt.temp_anlegen(benutzer_id)
        try:
            with open(tmp, "rb") as alt:
                shutil.copyfileobj(alt, neu_f, STUECK)
        except BaseException:
            neu_f.close()
            self.haupt.temp_verwerfen(neu_tmp)
            raise
        von.temp_verwerfen(tmp)
        return neu_f, neu_tmp

    def ablegen(self, benutzer_id: str, daten: bytes, name: str | None = None) -> Abgelegt:
        return self.ablegen_strom(benutzer_id, io.BytesIO(daten), 0, name, len(daten))

    # Port BlobStore (ohne Ort im Ergebnis)
    def put(self, benutzer_id: str, daten: bytes) -> tuple[str, bool]:
        a = self.ablegen(benutzer_id, daten)
        return a.hash, a.neu

    def put_strom(self, benutzer_id: str, quelle, max_bytes: int = 0) -> tuple[str, bool, int]:
        a = self.ablegen_strom(benutzer_id, quelle, max_bytes)
        return a.hash, a.neu, a.groesse

    # --- Lesen --------------------------------------------------------------------------------------------------

    def _finden(self, benutzer_id: str, blob_hash: str, ort: str | None):
        """Pfad des Blocks: am vermerkten Ort, sonst in der anderen Klasse. Eine nicht erreichbare Klasse wird
        übersprungen; ist der Block nirgends lesbar, zählt der Grund (nicht erreichbar vor nicht vorhanden)."""
        fehlt = None
        for store in self._reihenfolge(ort):
            if not store.verfuegbar():
                fehlt = SpeicherNichtVerfuegbar(f"Objekt-Pool nicht erreichbar: {store.wurzel}")
                continue
            p = store.datei(benutzer_id, blob_hash)
            if wiederholt(p.exists):
                return p
        if fehlt is not None:
            raise fehlt
        raise FileNotFoundError(f"Block {blob_hash} nicht gefunden")

    def get(self, benutzer_id: str, blob_hash: str, ort: str | None = None) -> bytes:
        return self.get_bereich(benutzer_id, blob_hash, 0, -1, ort)

    def get_bereich(self, benutzer_id: str, blob_hash: str, start: int = 0, laenge: int = -1,
                    ort: str | None = None) -> bytes:
        # Zweiter Versuch, falls der Block zwischen Finden und Öffnen umgezogen ist (alte Kopie schon entfernt).
        for _ in range(2):
            p = self._finden(benutzer_id, blob_hash, ort)
            try:
                return wiederholt(_lesen, p, start, laenge)
            except FileNotFoundError:
                ort = None
        raise FileNotFoundError(f"Block {blob_hash} nicht gefunden")

    def exists(self, benutzer_id: str, blob_hash: str) -> bool:
        return any(s.datei(benutzer_id, blob_hash).exists() for s in self.klassen().values())

    def pfad(self, benutzer_id: str, blob_hash: str, ort: str | None = None):
        try:
            return self._finden(benutzer_id, blob_hash, ort)
        except FileNotFoundError:
            return None

    # --- Entfernen ----------------------------------------------------------------------------------------------

    def delete(self, benutzer_id: str, blob_hash: str) -> None:
        """Entfernt den Block aus allen Klassen (er wird nirgends mehr gebraucht)."""
        for store in self.klassen().values():
            store.delete(benutzer_id, blob_hash)

    def entfernen_aus(self, ort: str, benutzer_id: str, blob_hash: str) -> None:
        """Entfernt nur die Kopie in einer Klasse (nach einem bestätigten Umzug)."""
        self.klasse(ort).delete(benutzer_id, blob_hash)

    def zwischendateien_aufraeumen(self, aelter_als: float) -> tuple[int, int]:
        """Liegengebliebene Zwischendateien in allen Klassen entfernen (KW-16); liefert (Anzahl, Bytes)."""
        anzahl = groesse = 0
        for store in self.klassen().values():
            a, g = store.zwischendateien_aufraeumen(aelter_als)
            anzahl, groesse = anzahl + a, groesse + g
        return anzahl, groesse

    # --- Umzug --------------------------------------------------------------------------------------------------

    def kopieren(self, benutzer_id: str, blob_hash: str, von: str, nach: str) -> int:
        """Kopiert einen Block von einer Klasse in die andere und bestätigt ihn: beim Lesen der Quelle mitgehasht,
        danach die Kopie am Ziel noch einmal ganz gelesen. Beide Hashes müssen dem Namen gleichen. Liegt am Ziel
        schon eine Kopie, wird nur sie bestätigt. Liefert die Größe; wirft bei jeder Abweichung, die Quelle bleibt
        unberührt."""
        quelle, ziel = self.klasse(von), self.klasse(nach)
        quelle._sichern()
        ziel._sichern()
        if not ziel.datei(benutzer_id, blob_hash).exists():
            hasher = hashlib.sha256()
            f, tmp = ziel.temp_anlegen(benutzer_id)
            try:
                with open(quelle.datei(benutzer_id, blob_hash), "rb") as q:
                    while brocken := q.read(STUECK):
                        hasher.update(brocken)
                        f.write(brocken)
                f.flush()
                os.fsync(f.fileno())
                f.close()
                if hasher.hexdigest() != blob_hash:
                    raise BlockBeschaedigt(f"Quelle von {blob_hash} in {von} passt nicht zum Hash")
                ziel.uebernehmen(benutzer_id, tmp, blob_hash)
            except BaseException as fehler:
                f.close()
                ziel.temp_verwerfen(tmp)
                if voruebergehend(fehler):
                    raise nicht_verfuegbar(fehler) from fehler
                raise
        return _bestaetigen(ziel.datei(benutzer_id, blob_hash), blob_hash, f"Kopie von {blob_hash} in {nach}")


def _lesen(pfad, start: int, laenge: int) -> bytes:
    with open(pfad, "rb") as f:
        if start:
            f.seek(start)
        return f.read(laenge) if laenge >= 0 else f.read()


class BlockBeschaedigt(Exception):
    """Inhalt eines Blocks passt nicht zu seinem Hash."""


def _bestaetigen(pfad, blob_hash: str, was: str) -> int:
    hasher = hashlib.sha256()
    groesse = 0
    with open(pfad, "rb") as f:
        while brocken := f.read(STUECK):
            hasher.update(brocken)
            groesse += len(brocken)
    if hasher.hexdigest() != blob_hash:
        raise BlockBeschaedigt(f"{was} passt nicht zum Hash")
    return groesse
