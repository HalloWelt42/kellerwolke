"""SpeicherDienst - die Anwendungslogik des Datei-Kerns.

Orchestriert BlobStore (physische Bloecke) und MetadataRepository (logischer
Baum, Versionen, Journal). REST-API und WebDAV rufen ausschliesslich diesen
Dienst, damit ETags und Journal immer konsistent bleiben.
"""

import asyncio
import hashlib
import io
import logging
import os
import shutil
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.adapters.externe_quelle import DateibaumQuelle
from app.adapters.filesystem_blobstore import FilesystemBlobStore
from app.adapters.klassen_blobstore import Abgelegt, KlassenBlobStore
from app.adapters.postgres_metadata import PostgresMetadataRepository
from app.config import EINSTELLUNGEN
from app.inhaltstyp import inhaltstyp_aus_name
from app.io_pool import im_thread
from app.ports import AufraeumenVerweigert, SpeicherNichtVerfuegbar
from app.speicherklassen import HAUPT, SCHNELL, Klassenregel
from module.speicher import begleiter, verweise
from module.speicher.begleiter import GruppeKonflikt
from module.speicher.verweise import VerweisUngueltig

log = logging.getLogger("kellerwolke.papierkorb")
log_klassen = logging.getLogger("kellerwolke.speicherklassen")


@dataclass(frozen=True)
class Entfernt:
    """Was ein endgültiges Löschen entfernt hat: Knoten, Blöcke ohne weitere Verwendung und deren Bytes (der Platz,
    der wirklich frei wird; gleicher Inhalt liegt nur einmal da)."""

    eintraege: int
    bloecke: int
    bytes: int


class _ZipStrom:
    """Nimmt die Bytes des ZIP-Schreibers entgegen und gibt sie haeppchenweise weiter.

    Bewusst OHNE seek/tell: fehlen die, schreibt zipfile im Stroemungsmodus und
    springt nie zurueck - genau das erlaubt es, das Archiv auszuliefern, waehrend
    es noch entsteht, statt es erst komplett im Speicher zu bauen.
    """

    def __init__(self) -> None:
        self._teile: list[bytes] = []

    def write(self, daten) -> int:
        self._teile.append(bytes(daten))
        return len(daten)

    def flush(self) -> None:
        pass

    def entnehmen(self) -> bytes:
        if not self._teile:
            return b""
        d = b"".join(self._teile)
        self._teile.clear()
        return d


class ArchivZuGross(Exception):
    """Die ZIP-Auswahl ueberschreitet die konfigurierte Gesamtgroesse."""


def _kopiere_pool(quelle, ziel, fortschritt):
    """Kopiert alle Bloecke aus quelle nach ziel (Struktur erhalten, vorhandene
    ueberspringen). Ruft fortschritt(kopiert, gesamt) auf."""
    quelle_p = Path(quelle)
    ziel_p = Path(ziel)
    dateien = [p for p in quelle_p.rglob("*") if p.is_file()]
    gesamt = len(dateien)
    fortschritt(0, gesamt)
    for i, p in enumerate(dateien, 1):
        ziel_datei = ziel_p / p.relative_to(quelle_p)
        if not ziel_datei.exists():
            ziel_datei.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, ziel_datei)
        fortschritt(i, gesamt)


def _sha256_datei(pfad: Path, stueck: int = 8 * 1024 * 1024) -> str:
    """Prüfsumme in Stücken: ein Block kann groß sein, die Datei kommt nie ganz in den Speicher (KW-32)."""
    h = hashlib.sha256()
    with open(pfad, "rb") as f:
        while daten := f.read(stueck):
            h.update(daten)
    return h.hexdigest()


def _pool_groesse(pfad) -> int:
    """Summe der Dateigroessen unter pfad (Bytes) - fuer die Platzpruefung."""
    return sum(p.stat().st_size for p in Path(pfad).rglob("*") if p.is_file())


def _ist_unterpfad(a, b) -> bool:
    """True, wenn a gleich b ist oder a innerhalb von b liegt (verhindert ein
    Verschieben in sich selbst)."""
    a = os.path.abspath(a)
    b = os.path.abspath(b)
    return a == b or a.startswith(b + os.sep)


def _ist_uuid(wert) -> bool:
    try:
        uuid.UUID(str(wert))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _ist_hash(wert) -> bool:
    return isinstance(wert, str) and len(wert) == 64 and all(
        c in "0123456789abcdef" for c in wert
    )


# Zwischendateien abgebrochener Schreibvorgaenge gelten erst ab diesem Alter (Sekunden seit der letzten Aenderung) als
# liegengeblieben; laufende Uploads schreiben staendig und sind juenger (KW-16).
ZWISCHENDATEI_ALTER = 24 * 3600


def _juenger_als(pfad, sekunden: float) -> bool:
    try:
        return time.time() - os.stat(pfad).st_mtime < sekunden
    except OSError:
        return False


# Aufraeumen verwaister Bloecke (NETZ-28): bis hierhin immer, darueber nur bis zu diesem Anteil aller Bloecke. Mehr
# heisst fast immer, dass die Datenbank nicht zum Speicher passt; dann wird nichts geloescht.
VERWAIST_IMMER = 25
VERWAIST_ANTEIL = 0.02


def _auf_systemplatte(pfad) -> bool:
    """True, wenn pfad (oder sein naechster vorhandener Elternordner) auf
    DERSELBEN Geraete-Nummer wie '/' liegt - also NICHT auf einer eigenen,
    gemounteten Platte. Nur als Erst-Einrichtungs-Schutz gedacht (K12): ein
    fehlender Mount laesst den Pool-Pfad auf die Systemplatte zeigen."""
    try:
        root_dev = os.stat("/").st_dev
    except OSError:
        return False
    p = os.path.abspath(pfad)
    while p and not os.path.exists(p):
        eltern = os.path.dirname(p)
        if eltern == p:
            break
        p = eltern
    try:
        return os.stat(p).st_dev == root_dev
    except OSError:
        return False


def _pool_pruefen_fs(wurzeln, soll, tief):
    """Vergleicht den physischen Pool mit dem Soll-Zustand (Liste von
    {besitzer_id, hash, groesse} aus der DB). Laeuft im Thread, weil er ueber die
    ganze Platte geht. Liefert:
      verwaist    - auf der Platte, aber nicht in der DB (Rest abgebrochener
                    Vorgaenge/temp-Dateien); Platz kann zurueck.
      fehlend     - in der DB, aber nicht auf der Platte (echter Verlust).
      beschaedigt - nur bei tief: Inhalt passt nicht zum Hash (Bitfaeule).
    Layout: <wurzel>/<benutzer_id>/<hh>/<hash>. Die Marker-Datei am Wurzel liegt
    nicht in einem Benutzerordner und wird so automatisch uebersprungen. wurzeln
    sind die Pools aller Speicherklassen: ein Block zaehlt als da, wenn er in
    irgendeiner liegt (KW-17)."""
    if isinstance(wurzeln, (str, Path)):
        wurzeln = [wurzeln]
    soll_map = {(str(b["besitzer_id"]), b["hash"]): int(b["groesse"]) for b in soll}
    gesehen = set()
    verwaist = []
    beschaedigt = []
    geprueft = 0
    benutzer_dirs = [d for w in map(Path, wurzeln) if w.is_dir() for d in w.iterdir()]
    for benutzer_dir in benutzer_dirs:
        if not benutzer_dir.is_dir():
            continue
        benutzer = benutzer_dir.name
        for datei in benutzer_dir.rglob("*"):
            if not datei.is_file():
                continue
            geprueft += 1
            schluessel = (benutzer, datei.name)
            if schluessel in soll_map:
                gesehen.add(schluessel)
                if tief and _sha256_datei(datei) != datei.name:
                    beschaedigt.append(
                        {"besitzer_id": benutzer, "hash": datei.name, "groesse": soll_map[schluessel]}
                    )
            else:
                try:
                    g = datei.stat().st_size
                except OSError:
                    g = 0
                verwaist.append(
                    {"pfad": str(datei), "groesse": g, "besitzer_id": benutzer, "name": datei.name}
                )
    fehlend = [
        {"besitzer_id": b, "hash": h, "groesse": g}
        for (b, h), g in soll_map.items()
        if (b, h) not in gesehen
    ]
    return {"verwaist": verwaist, "fehlend": fehlend, "beschaedigt": beschaedigt, "geprueft": geprueft}


def name_mit_zusatz(name: str, zusatz: str, ist_datei: bool) -> str:
    """Hängt einen Zusatz in Klammern an, bei Dateien vor der Endung: "Bericht (wiederhergestellt).pdf"."""
    stamm, punkt, endung = name.rpartition(".")
    if ist_datei and punkt and stamm:
        return f"{stamm} ({zusatz}).{endung}"
    return f"{name} ({zusatz})"


class ZielUngueltig(ValueError):
    """Der Zielordner ist kein lebender Ordner des Kontos (gelöscht, fremd, keiner)."""


class NameBelegt(Exception):
    """Unter dem Namen liegt im Ordner schon ein Objekt anderer Art (Datei gegen Ordner)."""


class PruefsummeFalsch(Exception):
    """Der angekommene Inhalt hat eine andere Prüfsumme als angekündigt (Übertragung beschädigt)."""


class VorbedingungVerletzt(Exception):
    """Der Stand der Datei passt nicht zur Bedingung des Schreibers (If-Match oder If-None-Match)."""


class Gesperrt(Exception):
    """Eine andere App hält die Bearbeitungssperre der Datei."""

    def __init__(self, sperre: dict) -> None:
        super().__init__(f"Gesperrt von {sperre['app']} bis {sperre['bis']:%H:%M:%S}" + (f" ({sperre['grund']})" if sperre["grund"] else ""))
        self.sperre = sperre


@dataclass(frozen=True)
class Bedingung:
    """Bedingung für das Schreiben einer Datei, geprüft unter Zeilensperre in derselben Transaktion wie das
    Eintragen der Version: so gewinnt von zwei gleichzeitigen Schreibern mit demselben Stand genau einer.

    etag: nur schreiben, wenn die Datei genau diesen Stand hat (If-Match); nur_neu: nur anlegen, nie überschreiben
    (If-None-Match: *)."""

    etag: str | None = None
    nur_neu: bool = False
    zugang_id: str | None = None      # schreibende App: eine Bearbeitungssperre einer anderen App weist ab


@dataclass(frozen=True)
class DateiStand:
    """Eine Datei in genau einer Version: Knoten und Blöcke, festgehalten beim Nachschlagen."""

    knoten: dict
    teile: tuple

    @property
    def groesse(self) -> int:
        return sum(c.get("groesse", 0) for c in self.teile)

    @property
    def eigentuemer(self) -> str:
        return str(self.knoten["besitzer_id"])

    @property
    def etag(self) -> str | None:
        return self.knoten["etag"]


def erwartete_groesse(quelle) -> int | None:
    """Was eine Quelle noch liefern wird, soweit bekannt: angekündigt (laenge, etwa aus Content-Length) oder bei einer
    echten Datei Größe minus Leseposition. None, wenn es sich nicht feststellen lässt (KW-17)."""
    laenge = getattr(quelle, "laenge", None)
    if isinstance(laenge, int) and laenge >= 0:
        return laenge
    try:
        if not quelle.seekable():
            return None
        pos = quelle.tell()
        ende = quelle.seek(0, os.SEEK_END)
        quelle.seek(pos)
        return max(ende - pos, 0)
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None


def _platte(wurzel):
    """Gesamt- und Freiplatz des Datentraegers unter wurzel. Faellt auf den naechsten vorhandenen Ueberordner
    zurueck."""
    pfad = str(wurzel or "") or "."
    while pfad and not os.path.exists(pfad):
        eltern = os.path.dirname(pfad)
        if eltern == pfad:
            break
        pfad = eltern
    try:
        du = shutil.disk_usage(pfad or "/")
        return du.total, du.free
    except OSError:
        return None, None


def speicher_aus_einstellungen(pool) -> "SpeicherDienst":
    """Der Speicher, wie die Einstellungen ihn beschreiben: Haupt-Pool und, wenn eingestellt, Schnell-Pool (KW-17).
    Danach einrichten() aufrufen. Eine Stelle für die App und alle Werkzeuge."""
    schnell = FilesystemBlobStore(EINSTELLUNGEN.schnell_pfad) if EINSTELLUNGEN.schnell_pfad else None
    return SpeicherDienst(pool, FilesystemBlobStore(EINSTELLUNGEN.objekt_pfad), schnell)


class SpeicherDienst:
    def __init__(self, pool, haupt, schnell=None, regel: Klassenregel | None = None,
                 reserve: int | None = None) -> None:
        """haupt ist der Objekt-Pool (Tabelle speicherort), schnell wahlweise der zweite auf der SSD (KW-17); Regel
        und Reserve kommen ohne Angabe aus den Einstellungen."""
        self.pool = pool
        self.blobstore = KlassenBlobStore(
            haupt, schnell, regel or Klassenregel.aus_einstellungen(EINSTELLUNGEN),
            EINSTELLUNGEN.schnell_reserve if reserve is None else reserve)
        # Stand der laufenden Datenablage-Verschiebung (in-memory, fuer Polling).
        self.verschiebung = {"status": "leer", "kopiert": 0, "gesamt": 0, "ziel": None,
                             "fehler": None}

    def _datentraeger(self):
        """Gesamt- und Freiplatz des Datentraegers, auf dem der Objekt-Pool
        liegt. Faellt auf den naechsten vorhandenen Ueberordner zurueck."""
        return _platte(self.blobstore.haupt.wurzel)

    async def klassen_stand(self) -> list[dict]:
        """Füllstand je Speicherklasse: Pfad, erreichbar, Blöcke und Bytes laut Datenbank, Platz der Platte."""
        async with self.pool.connection() as conn:
            belegung = {r["ort"]: r for r in await PostgresMetadataRepository(conn).klassen_belegung()}
        stand = []
        for ort, store in self.blobstore.klassen().items():
            try:
                da = await im_thread(store.verfuegbar, timeout=EINSTELLUNGEN.io_timeout)
            except SpeicherNichtVerfuegbar:
                da = False
            gesamt, frei = (await asyncio.to_thread(_platte, store.wurzel)) if da else (None, None)
            b = belegung.get(ort) or {}
            stand.append({"klasse": ort, "pfad": str(store.wurzel), "verfuegbar": da,
                          "bloecke": int(b.get("bloecke") or 0), "bytes": int(b.get("bytes") or 0),
                          "gesamt": gesamt, "frei": frei,
                          "reserve": self.blobstore.reserve if ort == SCHNELL else None})
        return stand

    async def speicher_status(self, besitzer_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            status = await repo.speicher_status(besitzer_id)
        verfuegbar = await self.speicher_erreichbar()
        # Bei abgehaengtem Pool NICHT den freien Platz der Systemplatte zeigen
        # (das wuerde falsche Sicherheit vorgaukeln) - dann keine Zahlen.
        if verfuegbar:
            gesamt, frei = self._datentraeger()
        else:
            gesamt, frei = None, None
        status["gesamt"] = gesamt
        status["frei"] = frei
        status["ort"] = str(self.blobstore.haupt.wurzel) or None
        status["verfuegbar"] = verfuegbar
        return status

    # --- Favoriten ------------------------------------------------------------

    async def favoriten(self, besitzer_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return await repo.favoriten(besitzer_id)

    async def favorit_setzen(self, besitzer_id, knoten_id, an: bool):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                if an:
                    await repo.favorit_setzen(besitzer_id, knoten_id)
                else:
                    await repo.favorit_entfernen(besitzer_id, knoten_id)

    # --- Freigaben (Geteilt) -------------------------------------------------

    async def teilen(self, besitzer_id, knoten_id, ziel_id, rechte):
        """Gibt einen eigenen Knoten an ein Konto frei (nur der Eigentuemer)."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    return False
                await repo.freigabe_setzen(knoten_id, ziel_id, rechte)
                return True

    async def teilen_entfernen(self, besitzer_id, knoten_id, ziel_id):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id:
                    return False
                await repo.freigabe_entfernen(knoten_id, ziel_id)
                return True

    async def freigaben(self, besitzer_id, knoten_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await repo.knoten_holen(knoten_id)
            if not knoten or knoten["besitzer_id"] != besitzer_id:
                return None
            return await repo.freigaben(knoten_id)

    async def geteilt_mit(self, benutzer_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return await repo.geteilt_mit(benutzer_id)

    async def geteilt_kinder(self, leser_id, knoten_id):
        """Kinder eines geteilten Ordners - nur bei Lesezugriff (Eigentuemer oder
        Freigabe auf dem Knoten/einem Vorfahren)."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            if not await repo.lese_zugriff(leser_id, knoten_id):
                return None
            return await repo.kinder_nach_parent(knoten_id)

    # --- Konsistenz / Reparatur ----------------------------------------------

    async def pool_pruefen(self, tief: bool = False) -> dict:
        """Gleicht den physischen Pool mit der DB ab (nur lesend). Liefert
        verwaiste (Platz zurueckgewinnbar), fehlende (echter Verlust) und bei
        tief beschaedigte Bloecke. Laeuft ueber die Platte -> im Thread, der
        Event-Loop bleibt frei."""
        if not await self.speicher_erreichbar():
            raise SpeicherNichtVerfuegbar("Speicher nicht erreichbar - Prüfung abgebrochen")
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            soll = await repo.alle_blobs()
        wurzeln = [str(s.wurzel) for s in self.blobstore.klassen().values()]
        return await asyncio.to_thread(_pool_pruefen_fs, wurzeln, soll, tief)

    async def pool_aufraeumen(self) -> dict:
        """Entfernt verwaiste Bloecke und gibt den Platz zurueck. Re-scannt und
        prueft jeden Kandidaten unmittelbar vor dem Loeschen erneut gegen die DB,
        damit ein zwischenzeitlich (durch einen gleichzeitigen Upload) wieder
        referenzierter Block nie geloescht wird."""
        if not await self.speicher_erreichbar():
            raise SpeicherNichtVerfuegbar("Speicher nicht erreichbar - Aufräumen abgebrochen")
        bericht = await self.pool_pruefen()
        bloecke = [o for o in bericht["verwaist"] if _ist_uuid(o["besitzer_id"]) and _ist_hash(o["name"])]
        if len(bloecke) > VERWAIST_IMMER and len(bloecke) > bericht["geprueft"] * VERWAIST_ANTEIL:
            raise AufraeumenVerweigert(
                f"{len(bloecke)} von {bericht['geprueft']} Blöcken wären verwaist (mehr als {VERWAIST_ANTEIL:.0%}); "
                "die Datenbank passt vermutlich nicht zum Speicher. Nichts gelöscht."
            )
        entfernt, bytes_frei = 0, 0
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            for o in bericht["verwaist"]:
                # Nur ein plausibler Block (UUID-Ordner + 64-stelliger Hash)
                # koennte ueberhaupt in der DB stehen; temp-Reste oder fremde
                # Dateien sind sicher verwaist. So bricht ein Nicht-UUID-Name
                # auch nie die uuid-Abfrage.
                if _ist_uuid(o["besitzer_id"]) and _ist_hash(o["name"]):
                    if await repo.blob_holen(o["besitzer_id"], o["name"]):
                        continue  # inzwischen wieder referenziert -> behalten
                elif await asyncio.to_thread(_juenger_als, o["pfad"], ZWISCHENDATEI_ALTER):
                    continue  # vermutlich ein laufender Schreibvorgang (Zwischendatei) -> behalten
                try:
                    await asyncio.to_thread(os.unlink, o["pfad"])
                    entfernt += 1
                    bytes_frei += o["groesse"]
                except FileNotFoundError:
                    pass
        return {"entfernt": entfernt, "bytes": bytes_frei}

    # --- Speicherort (Datenablage) -------------------------------------------

    async def aktiver_pfad(self) -> str:
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            row = await repo.speicherort_holen()
            return row["pfad"] if row else str(self.blobstore.haupt.wurzel)

    # --- Nicht-blockierende Blob-Ein-/Ausgabe --------------------------------
    # Jeder Plattenzugriff laeuft im Thread-Pool mit Zeitlimit, damit eine
    # haengende Platte den Event-Loop nie einfriert (siehe app/io_pool.py).

    def _io_timeout(self, groesse: int = 0) -> float:
        z = EINSTELLUNGEN.io_timeout
        return z + (groesse / EINSTELLUNGEN.io_min_durchsatz if groesse else 0)

    async def blob_put(self, benutzer_id: str, daten: bytes, name: str | None = None) -> Abgelegt:
        return await im_thread(
            self.blobstore.ablegen, benutzer_id, daten, name, timeout=self._io_timeout(len(daten))
        )

    async def blob_put_strom(self, benutzer_id: str, quelle, max_bytes: int = 0, name: str | None = None,
                             groesse: int | None = None) -> Abgelegt:
        """Streamendes Ablegen in die Speicherklasse nach Name und erwarteter Groesse (KW-17). Die Groesse ist
        vorab oft unbekannt, deshalb wird das Zeitlimit auf die erlaubte Obergrenze bemessen - eine grosse Datei darf
        lange dauern, ohne dass die Wache zuschlaegt."""
        if groesse is None:
            groesse = erwartete_groesse(quelle)
        return await im_thread(
            self.blobstore.ablegen_strom, benutzer_id, quelle, max_bytes, name, groesse,
            timeout=self._io_timeout(max_bytes or EINSTELLUNGEN.max_upload),
        )

    async def blob_get(self, benutzer_id: str, blob_hash: str, groesse: int = 0, ort: str | None = None) -> bytes:
        return await im_thread(
            self.blobstore.get, benutzer_id, blob_hash, ort, timeout=self._io_timeout(groesse)
        )

    async def blob_get_bereich(self, benutzer_id: str, blob_hash: str, start: int,
                               laenge: int, ort: str | None = None) -> bytes:
        """Nur den Ausschnitt holen, am vermerkten Ort (sonst in der anderen Klasse). Das Zeitlimit bemisst sich an
        der Ausschnittsgroesse, nicht an der Datei - ein kleiner Sprung bleibt schnell."""
        return await im_thread(
            self.blobstore.get_bereich, benutzer_id, blob_hash, start, laenge, ort,
            timeout=self._io_timeout(max(laenge, 0)),
        )

    async def blob_delete(self, benutzer_id: str, blob_hash: str) -> None:
        await im_thread(
            self.blobstore.delete, benutzer_id, blob_hash, timeout=self._io_timeout()
        )

    async def speicher_erreichbar(self) -> bool:
        """Wie verfuegbar(), aber nicht-blockierend mit Zeitlimit."""
        try:
            return await im_thread(self.blobstore.verfuegbar, timeout=EINSTELLUNGEN.io_timeout)
        except SpeicherNichtVerfuegbar:
            return False

    async def speicher_initialisieren(self, standard: str) -> str:
        """Beim Start: aktiven Pool-Pfad + Volume-Marker ermitteln und den
        BlobStore konfigurieren. Quelle der Wahrheit ist die speicherort-Zeile.

        - Bereits eingerichtet (Zeile mit Marker): nur konfigurieren. Ob der Pool
          erreichbar ist, entscheidet danach die Marker-Datei (verfuegbar()).
        - Erst-Einrichtung/Adoption (keine Zeile oder ohne Marker): frischen
          Marker erzeugen, ERST die Marker-Datei schreiben, dann in der DB
          festschreiben - so steht in der DB nie ein Marker ohne zugehoerige Datei.

        K12-Schutz: Ist KELLERWOLKE_POOL_MUSS_EXTERN gesetzt und liegt der Pfad
        beim Erststart noch auf der Systemplatte (Mount fehlt), wird gar nicht
        eingerichtet - sonst saet man den Pool still auf die Root-Platte. Der Pool
        bleibt nicht verfuegbar, bis die Platte da ist; beim naechsten Start wird
        erneut versucht."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            row = await repo.speicherort_holen()

        if row and row.get("marker"):
            self.blobstore.haupt.setze_wurzel(row["pfad"], row["marker"])
            return row["pfad"]

        pfad = row["pfad"] if row else standard

        # Liegt am Pfad schon ein Pool, wird nie eine neue Marke geschrieben (NETZ-28): Kennt die Datenbank den
        # Speicherort, nur ohne Marke (aelterer Stand), wird die vorhandene uebernommen. Kennt sie ihn gar nicht, ist
        # die Datenbank leer, verloren oder falsch angebunden; dann startet die Kellerwolke nicht, statt einen
        # vorhandenen Speicher als neu zu behandeln.
        try:
            vorhanden = await im_thread(FilesystemBlobStore.vorhandener_marker, pfad, timeout=EINSTELLUNGEN.io_timeout)
        except SpeicherNichtVerfuegbar:
            vorhanden = None
        if vorhanden and row:
            self.blobstore.haupt.setze_wurzel(pfad, vorhanden)
            async with self.pool.connection() as conn:
                async with conn.transaction():
                    await PostgresMetadataRepository(conn).speicherort_setzen(pfad, vorhanden)
            return pfad
        if vorhanden:
            raise SystemExit(
                f"[kellerwolke] Am Speicher {pfad} liegt schon ein Pool (Marke {vorhanden}), aber die Datenbank kennt "
                "keinen Speicherort: Datenbank leer, verloren oder falsch angebunden. Nichts wird neu eingerichtet; "
                "die Datenbank aus der Sicherung zurückspielen (Handbuch)."
            )

        if EINSTELLUNGEN.pool_muss_extern and _auf_systemplatte(pfad):
            self.blobstore.haupt.setze_wurzel(pfad, None)
            print(
                f"[kellerwolke] Pool-Pfad {pfad} liegt auf der Systemplatte und "
                "KELLERWOLKE_POOL_MUSS_EXTERN ist gesetzt - Einrichtung verschoben, "
                "warte auf den Mount.",
                flush=True,
            )
            return pfad

        marker = str(uuid.uuid4())
        self.blobstore.haupt.setze_wurzel(pfad, marker)
        try:
            self.blobstore.haupt.marker_schreiben(marker)
        except OSError:
            # Platte doch nicht beschreibbar/da -> nicht in der DB festschreiben,
            # beim naechsten Start erneut versuchen.
            return pfad
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                await repo.speicherort_setzen(pfad, marker)
        return pfad

    async def zwischendateien_aufraeumen(self) -> int:
        """Pflege: liegengebliebene Zwischendateien abgebrochener Schreibvorgaenge in allen Klassen entfernen (KW-16).
        Nur die oberste Ebene der Benutzerordner, nur aelter als ZWISCHENDATEI_ALTER."""
        if not await self.speicher_erreichbar():
            return 0
        anzahl, groesse = await im_thread(self.blobstore.zwischendateien_aufraeumen, ZWISCHENDATEI_ALTER,
                                          timeout=EINSTELLUNGEN.io_timeout * 5)
        if anzahl:
            log_klassen.info("Zwischendateien: %d entfernt, %d Bytes", anzahl, groesse)
        return anzahl

    async def einrichten(self) -> None:
        """Beim Start: beide Speicherklassen aus der Datenbank konfigurieren (oder erstmals einrichten)."""
        await self.speicher_initialisieren(EINSTELLUNGEN.objekt_pfad)
        await self.schnell_initialisieren()

    async def schnell_initialisieren(self) -> str | None:
        """Beim Start: Pool der Klasse Schnell einrichten (KW-17), nach denselben Regeln wie Haupt. Quelle der
        Wahrheit ist die Zeile in schnellspeicher; beim ersten Mal wird am eingestellten Pfad erst die Marken-Datei
        geschrieben, dann die Zeile. Liegt dort schon ein Pool, den die Datenbank nicht kennt, startet die Kellerwolke
        nicht (Datenbank verloren oder falsch angebunden), statt ihn als neu zu behandeln. Ohne Schnell-Klasse None."""
        schnell = self.blobstore.schnell
        if schnell is None:
            return None
        async with self.pool.connection() as conn:
            row = await PostgresMetadataRepository(conn).schnellspeicher_holen()
        if row:
            if os.path.abspath(row["pfad"]) != os.path.abspath(schnell.wurzel):
                log_klassen.warning("Schnell-Pool liegt laut Datenbank unter %s, eingestellt ist %s; es gilt die Datenbank",
                            row["pfad"], schnell.wurzel)
            schnell.setze_wurzel(row["pfad"], row["marker"])
            return row["pfad"]
        pfad = str(schnell.wurzel)
        vorhanden = await asyncio.to_thread(FilesystemBlobStore.vorhandener_marker, pfad)
        if vorhanden:
            raise SystemExit(
                f"[kellerwolke] Am Schnell-Speicher {pfad} liegt schon ein Pool (Marke {vorhanden}), aber die Datenbank "
                "kennt ihn nicht: Datenbank leer, verloren oder falsch angebunden. Nichts wird neu eingerichtet."
            )
        marker = str(uuid.uuid4())
        await asyncio.to_thread(schnell.marker_schreiben, marker)
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await PostgresMetadataRepository(conn).schnellspeicher_setzen(pfad, marker)
        log_klassen.info("Schnell-Pool eingerichtet unter %s", pfad)
        return pfad

    async def datenablage_verschieben(self, ziel: str) -> None:
        """Verschiebt den Objekt-Pool gehaertet auf einen anderen Pfad: validieren,
        kopieren, frischen Marker am Ziel setzen, aktiven Pfad + Marker atomar
        umstellen, Rest nachziehen, Quelle ERST DANN loeschen. Fortschritt steht
        in self.verschiebung.

        Sicherheit: Die Quelle wird erst nach dem vollstaendigen Kopieren
        entfernt - bei einem Absturz mittendrin gehen keine Bloecke verloren
        (sie liegen noch an der Quelle, die DB zeigt im Zweifel noch dorthin).
        Das Ziel bekommt einen frischen Volume-Marker mit eigener Identitaet, die
        Quelle bleibt mit ihrem alten Marker als 'falsches Laufwerk' erkennbar."""
        quelle = os.path.abspath(await self.aktiver_pfad())
        ziel = os.path.abspath(os.path.expanduser(ziel))
        self.verschiebung = {"status": "laeuft", "kopiert": 0, "gesamt": 0, "ziel": ziel,
                             "fehler": None}

        def fort(k, g):
            self.verschiebung["kopiert"] = k
            self.verschiebung["gesamt"] = g

        try:
            if ziel == quelle:
                self.verschiebung["status"] = "fertig"
                return
            # Validierung: Quelle erreichbar, Ziel sinnvoll, genug Platz.
            if not await self.speicher_erreichbar():
                raise SpeicherNichtVerfuegbar("Quelle nicht erreichbar - Verschiebung abgebrochen")
            if _ist_unterpfad(ziel, quelle) or _ist_unterpfad(quelle, ziel):
                raise ValueError("Ziel darf nicht im Quellordner liegen (oder umgekehrt)")
            os.makedirs(ziel, exist_ok=True)
            if not os.access(ziel, os.W_OK):
                raise ValueError("Ziel ist nicht beschreibbar")
            groesse = await asyncio.to_thread(_pool_groesse, quelle)
            frei = await asyncio.to_thread(lambda: shutil.disk_usage(ziel).free)
            if frei < groesse:
                raise ValueError(f"Zu wenig Platz am Ziel ({groesse} benötigt, {frei} frei)")

            # 1. Bestand kopieren (Quelle bleibt waehrenddessen aktiv).
            await asyncio.to_thread(_kopiere_pool, quelle, ziel, fort)
            # 2. Frischen Marker am Ziel anlegen (eigene Laufwerk-Identitaet).
            neuer_marker = str(uuid.uuid4())
            await asyncio.to_thread(FilesystemBlobStore(ziel).marker_schreiben, neuer_marker)
            # 3. Aktiven Pfad + Marker atomar umstellen (neue Uploads -> Ziel).
            async with self.pool.connection() as conn:
                async with conn.transaction():
                    repo = PostgresMetadataRepository(conn)
                    await repo.speicherort_setzen(ziel, neuer_marker)
            self.blobstore.haupt.setze_wurzel(ziel, neuer_marker)
            # 4. Waehrend des Kopierens an der Quelle Hinzugekommenes nachziehen
            #    (ueberspringt den schon frischen Marker), dann Quelle entfernen.
            await asyncio.to_thread(_kopiere_pool, quelle, ziel, fort)
            await asyncio.to_thread(shutil.rmtree, quelle, True)
            self.verschiebung["status"] = "fertig"
        except Exception as f:  # noqa: BLE001 - Status fuer das Polling festhalten
            self.verschiebung["status"] = "fehler"
            self.verschiebung["fehler"] = str(f)

    async def papierkorb_leeren(self, besitzer_id) -> "Entfernt":
        """Löscht alles im Papierkorb endgültig, auch was nicht als eigene Zeile zu sehen ist (Inhalt gelöschter
        Ordner, Begleiter, mitgenommene Verweise)."""
        return await self._endgueltig(besitzer_id, None, "Papierkorb leeren")

    async def knoten_endgueltig_loeschen(self, besitzer_id, knoten_id) -> bool:
        """Entfernt einen eigenen Papierkorb-Eintrag samt allem, was mit ihm geht. False, wenn er nicht (mehr) im
        Papierkorb liegt, etwa weil ein Ordner ihn schon mitgenommen hat."""
        return (await self._endgueltig(besitzer_id, knoten_id, "endgültig löschen")).eintraege > 0

    async def _endgueltig(self, besitzer_id, knoten_id, anlass: str) -> "Entfernt":
        """Gemeinsamer Weg beider Arten des endgültigen Löschens (HELF-262). Unter der Papierkorb-Sperre des Kontos:
        betroffene Knoten bestimmen, Zähler der Blöcke senken, Knoten entfernen, je Knoten "entfernt" ins Journal.
        Erst nach dem Festschreiben gehen Blöcke ohne Verwendung von der Platte. knoten_id None heißt: alles."""
        # Ist der Pool nicht erreichbar, gar nicht erst Zeilen löschen (sonst blieben verwaiste Blöcke liegen).
        if not await self.speicher_erreichbar():
            raise SpeicherNichtVerfuegbar(f"{anlass}: Speicher nicht erreichbar")
        beginn = time.monotonic()
        verwaiste: list[str] = []
        frei = 0
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                await repo.papierkorb_sperren(besitzer_id)
                if knoten_id is None:
                    wurzeln = await repo.papierkorb_alle(besitzer_id)
                else:
                    knoten = await repo.knoten_holen(knoten_id)
                    ok = knoten and knoten["besitzer_id"] == besitzer_id and knoten["geloescht"]
                    wurzeln = [knoten_id] if ok else []
                ids = await repo.endgueltig_betroffen(besitzer_id, wurzeln)
                for ref in await repo.blobrefs_der_knoten(ids):
                    block = await repo.blob_refcount_senken(besitzer_id, ref["hash"], ref["n"])
                    if block is not None and block["refcount"] <= 0:
                        verwaiste.append(ref["hash"])
                        frei += block["groesse"]
                await repo.knoten_hart_loeschen(ids)
                for h in verwaiste:
                    await repo.blob_zeile_loeschen(besitzer_id, h)
                await repo.journal_entfernt(besitzer_id, ids)
        for h in verwaiste:
            await self.blob_delete(str(besitzer_id), h)
        ergebnis = Entfernt(eintraege=len(ids), bloecke=len(verwaiste), bytes=frei)
        if ids:
            log.info("%s: Konto %s, %s, %d Einträge, %d Blöcke, %d Bytes frei, %.1f s", anlass, besitzer_id,
                     knoten_id or "alles", ergebnis.eintraege, ergebnis.bloecke, ergebnis.bytes,
                     time.monotonic() - beginn)
        else:
            log.info("%s: Konto %s, %s liegt nicht (mehr) im Papierkorb", anlass, besitzer_id, knoten_id or "alles")
        return ergebnis

    async def ordner_anlegen(self, besitzer_id, parent_id, name):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                if not await repo.ordner_lebt(besitzer_id, parent_id):
                    raise ZielUngueltig("Zielordner nicht gefunden")
                knoten = await repo.ordner_anlegen(besitzer_id, parent_id, name)
                await repo.journal_anhaengen(besitzer_id, knoten["id"], "erstellt")
                return knoten

    async def datei_hochladen(self, besitzer_id, parent_id, name, daten):
        # 1. Block zuerst auf die Platte (inhaltsadressiert). neu sagt, ob dieser
        #    Aufruf den Block erzeugt hat - wichtig fuer die Kompensation unten.
        a = await self.blob_put(str(besitzer_id), daten, name)
        return await self._datei_eintragen(besitzer_id, parent_id, name, a.hash, a.neu, a.groesse, ort=a.ort)

    async def datei_hochladen_strom(self, besitzer_id, parent_id, name, quelle, max_bytes: int = 0,
                                    bedingung: Bedingung | None = None, pruefsumme: str | None = None,
                                    groesse: int | None = None):
        """Wie datei_hochladen, nimmt den Inhalt aber als Datei-Objekt und streamt
        ihn auf die Platte - der Speicherbedarf haengt NICHT an der Dateigroesse.
        Mit pruefsumme (sha256, hex) wird nur eingetragen, wenn der Inhalt genau
        diese hat; sonst PruefsummeFalsch und der neue Block verschwindet wieder.
        Liefert (knoten, blob_hash, groesse); Hash und Groesse braucht der Aufrufer
        fuer die Indizierung, ohne die Bytes festhalten zu muessen. groesse ist die erwartete Groesse (etwa aus
        Content-Length) fuer die Wahl der Speicherklasse; ohne sie wird sie, wo moeglich, an der Quelle abgelesen."""
        a = await self.blob_put_strom(str(besitzer_id), quelle, max_bytes, name, groesse)
        blob_hash, neu, groesse = a.hash, a.neu, a.groesse
        if pruefsumme is not None and blob_hash != pruefsumme:
            if neu:
                async with self.pool.connection() as conn:
                    rest = await PostgresMetadataRepository(conn).blob_holen(besitzer_id, blob_hash)
                if not rest:
                    await self.blob_delete(str(besitzer_id), blob_hash)
            raise PruefsummeFalsch("Der Inhalt passt nicht zur angegebenen Prüfsumme")
        knoten = await self._datei_eintragen(
            besitzer_id, parent_id, name, blob_hash, neu, groesse, bedingung, ort=a.ort
        )
        return knoten, blob_hash, groesse

    async def _datei_eintragen(self, besitzer_id, parent_id, name, blob_hash, neu, groesse,
                               bedingung: Bedingung | None = None, ort: str = HAUPT):
        """Traegt einen bereits geschriebenen Block als Datei-Version ein. Geteilt
        von der Bytes- und der Strom-Variante, damit Idempotenz, Journal und die
        Kompensation nur an einer Stelle stehen."""
        try:
            async with self.pool.connection() as conn:
                async with conn.transaction():
                    repo = PostgresMetadataRepository(conn)
                    if not await repo.ordner_lebt(besitzer_id, parent_id):
                        raise ZielUngueltig("Zielordner nicht gefunden")
                    # Atomar anlegen/finden (kein Check-then-act-Race).
                    knoten = await repo.datei_upsert(besitzer_id, parent_id, name)
                    if knoten["typ"] == verweise.TYP:
                        raise NameBelegt(f"{name} ist ein Verweis; geschrieben wird am Original")
                    if knoten["typ"] != "datei":
                        raise NameBelegt(f"{name} ist ein Ordner")
                    war_neu = knoten["eingefuegt"]
                    # Die Zeile ist ab hier bis zum Ende der Transaktion gesperrt (ON CONFLICT DO UPDATE),
                    # der gelesene ETag ist also der gültige Stand.
                    if bedingung and bedingung.nur_neu and not war_neu:
                        raise VorbedingungVerletzt("Die Datei gibt es schon")
                    if bedingung and bedingung.etag is not None and (war_neu or knoten["etag"] != bedingung.etag):
                        raise VorbedingungVerletzt("Die Datei wurde inzwischen geändert")
                    if bedingung and bedingung.zugang_id and not war_neu:
                        fremd = await repo.fremde_sperre(knoten["id"], bedingung.zugang_id)
                        if fremd:
                            raise Gesperrt(fremd)
                    # Idempotenz: identischer Inhalt wie aktuelle Version -> No-Op.
                    if not war_neu and knoten["aktuelle_version_id"]:
                        aktuell = await repo.version_holen(knoten["aktuelle_version_id"])
                        if aktuell and aktuell["inhalt_hash"] == blob_hash:
                            return await repo.knoten_holen(knoten["id"])
                    await repo.blob_erhoehen(besitzer_id, blob_hash, groesse, ort)
                    version = await repo.version_anlegen(knoten["id"], groesse, blob_hash, besitzer_id)
                    await repo.chunk_anlegen(version["id"], 0, blob_hash, groesse)
                    # ETag pro Version (eindeutig), nicht der reine Inhalts-Hash:
                    # bei Dedup haetten sonst verschiedene Knoten denselben ETag.
                    await repo.knoten_setzen_version(knoten["id"], version["id"], str(version["id"]))
                    await repo.journal_anhaengen(
                        besitzer_id, knoten["id"], "erstellt" if war_neu else "geaendert", version["id"]
                    )
                    return await repo.knoten_holen(knoten["id"])
        except Exception:
            # Kompensation: nur einen in DIESEM Aufruf neu geschriebenen, jetzt
            # unreferenzierten Block entfernen (die Transaktion wurde zurueckgerollt).
            if neu:
                async with self.pool.connection() as conn:
                    repo = PostgresMetadataRepository(conn)
                    rest = await repo.blob_holen(besitzer_id, blob_hash)
                if not rest:
                    # Beste-Muehe-Aufraeumung: ein Zeitlimit hier darf den
                    # urspruenglichen Fehler nicht verdecken (verwaister Block
                    # wird spaeter von der Konsistenzpruefung gefunden).
                    try:
                        await self.blob_delete(str(besitzer_id), blob_hash)
                    except SpeicherNichtVerfuegbar:
                        pass
            raise

    async def inhaltstyp(self, knoten) -> str:
        """Inhaltstyp für die Auslieferung: gespeichert (von der schreibenden App) oder aus dem Namen."""
        async with self.pool.connection() as conn:
            typ = await PostgresMetadataRepository(conn).inhaltstyp(knoten["id"])
        return typ or inhaltstyp_aus_name(knoten["name"])

    # --- Lesen: ein Weg für eigene und geteilte Dateien ----------------------------------------------------------

    @staticmethod
    async def _original(repo, knoten) -> dict | None:
        """Die Datei, die ein Knoten liest: er selbst oder, bei einem Verweis, das lebende Original desselben Kontos
        (verwaist: None). Ketten gibt es nicht; sie werden beim Anlegen aufgelöst."""
        if not knoten or knoten["typ"] != verweise.TYP:
            return knoten
        if knoten["geloescht"] or not knoten["ziel_id"]:
            return None
        ziel = await repo.knoten_holen(knoten["ziel_id"])
        if not ziel or ziel["besitzer_id"] != knoten["besitzer_id"] or ziel["geloescht"] or ziel["typ"] != "datei":
            return None
        return ziel

    async def _stand(self, repo, knoten) -> DateiStand | None:
        """Stand der aktuellen Version; ein Verweis liefert den Stand seines Originals (Lesen folgt dem Ziel)."""
        knoten = await self._original(repo, knoten)
        if not knoten or knoten["typ"] != "datei" or knoten["geloescht"] or not knoten["aktuelle_version_id"]:
            return None
        teile = await repo.chunks(knoten["aktuelle_version_id"])
        return DateiStand(knoten=knoten, teile=tuple(teile))

    async def eigene_datei(self, besitzer_id, knoten_id) -> DateiStand | None:
        """Stand einer lebenden Datei des Kontos, ohne den Inhalt zu lesen - sonst None."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await repo.knoten_holen(knoten_id)
            if not knoten or knoten["besitzer_id"] != besitzer_id:
                return None
            return await self._stand(repo, knoten)

    async def stand_im_papierkorb(self, besitzer_id, knoten_id) -> DateiStand | None:
        """Stand einer Datei des Kontos im Papierkorb, nur zum Lesen (etwa ihre Angaben vor dem Zurückholen) - sonst
        None. ETag ist die Kennung der Version wie bei `version_stand`."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await repo.knoten_holen(knoten_id)
            if (not knoten or knoten["besitzer_id"] != besitzer_id or knoten["typ"] != "datei" or not knoten["geloescht"]
                    or not knoten["aktuelle_version_id"]):
                return None
            teile = await repo.chunks(knoten["aktuelle_version_id"])
            return DateiStand(knoten={**knoten, "etag": str(knoten["aktuelle_version_id"])}, teile=tuple(teile))

    async def version_stand(self, besitzer_id, knoten_id, version_id) -> DateiStand | None:
        """Stand einer früheren (oder der aktuellen) Version einer lebenden Datei des Kontos - sonst None. Eine
        Version ändert sich nie; ihr ETag ist ihre Kennung."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await repo.knoten_holen(knoten_id)
            if not knoten or knoten["besitzer_id"] != besitzer_id:
                return None
            knoten = await self._original(repo, knoten)
            if not knoten or knoten["typ"] != "datei" or knoten["geloescht"]:
                return None
            version = await repo.version_holen(version_id)
            if not version or version["knoten_id"] != knoten["id"]:
                return None
            teile = await repo.chunks(version["id"])
            return DateiStand(knoten={**knoten, "etag": str(version["id"])}, teile=tuple(teile))

    async def lesbare_datei(self, leser_id, knoten_id) -> DateiStand | None:
        """Stand einer lebenden Datei, die das Konto lesen darf: eigene oder freigegebene (am Knoten oder einem
        Vorfahren) - sonst None."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            if not await repo.lese_zugriff(leser_id, knoten_id):
                return None
            return await self._stand(repo, await repo.knoten_holen(knoten_id))

    async def stand_stroemen(self, stand: DateiStand, start: int = 0, laenge: int = -1,
                             stueck: int = 1024 * 1024):
        """Inhalt eines Stands stückweise, aus dem Pool des Eigentümers. Der Stand hält die Version fest: wer den Kopf
        mit ETag bekommen hat, bekommt auch genau diesen Inhalt, selbst wenn inzwischen eine neue Version kam."""
        ende = stand.groesse if laenge < 0 else min(start + laenge, stand.groesse)
        pos = 0
        for c in stand.teile:
            cg = c.get("groesse", 0)
            c_start, c_ende = pos, pos + cg
            pos = c_ende
            if c_ende <= start:
                continue
            if c_start >= ende:
                break
            offen, bis = max(0, start - c_start), min(cg, ende - c_start)
            # Auch innerhalb eines Blocks in Häppchen: ein großer Block landet nie am Stück im Speicher.
            while offen < bis:
                nun = min(stueck, bis - offen)
                yield await self.blob_get_bereich(stand.eigentuemer, c["blob_hash"], offen, nun, c.get("ort"))
                offen += nun

    async def stand_pfad(self, stand: DateiStand) -> str | None:
        """Lokaler Pfad des Inhalts - oder None, wenn er aus mehreren Blöcken besteht oder der Speicher keine Pfade
        kennt. Nur für Werkzeuge, die zwingend eine echte Datei brauchen (Bild- und Videobearbeitung lesen daraus
        gezielt, statt dass die Datei in den Speicher kommt); der Aufrufer MUSS None vertragen."""
        holen = getattr(self.blobstore, "pfad", None)
        if holen is None or len(stand.teile) != 1:
            return None
        teil = stand.teile[0]
        return await im_thread(holen, stand.eigentuemer, teil["blob_hash"], teil.get("ort"),
                               timeout=EINSTELLUNGEN.io_timeout)

    async def datei_stroemen(self, besitzer_id, knoten_id, start: int = 0, laenge: int = -1,
                             stueck: int = 1024 * 1024):
        """Eigene Datei stückweise (ZIP, WebDAV); wirft FileNotFoundError, wenn es sie nicht gibt."""
        stand = await self.eigene_datei(besitzer_id, knoten_id)
        if stand is None:
            raise FileNotFoundError("Datei nicht gefunden")
        async for brocken in self.stand_stroemen(stand, start, laenge, stueck):
            yield brocken

    async def datei_lesen(self, besitzer_id, knoten_id) -> bytes:
        """Eigene Datei am Stück - nur für kleine Inhalte; ausgeliefert wird immer über stand_stroemen."""
        return b"".join([b async for b in self.datei_stroemen(besitzer_id, knoten_id)])

    async def _datei_groesse(self, knoten):
        g = knoten.get("groesse")
        return g if g is not None else await self.groesse(knoten)

    async def zip_plan(self, besitzer_id, ids):
        """Sammelt die Archiv-Eintraege und prueft die Groessengrenze.

        Laeuft ausschliesslich ueber die Metadaten - es wird keine einzige Datei
        angefasst. Liefert die Liste (archivpfad, knoten_id | None), wobei None
        einen Verzeichniseintrag meint.
        """
        eintraege = []  # (archivpfad, knoten_id | None); None = Verzeichniseintrag
        gesamt = 0

        async def sammeln(knoten, prefix):
            nonlocal gesamt
            if knoten["typ"] in ("datei", verweise.TYP):
                if knoten.get("verwaist"):
                    return
                gesamt += await self._datei_groesse(knoten)
                if gesamt > EINSTELLUNGEN.max_zip:
                    raise ArchivZuGross()
                eintraege.append((prefix + knoten["name"], knoten["id"]))
            elif knoten["typ"] == "ordner":
                unter = prefix + knoten["name"] + "/"
                eintraege.append((unter, None))
                for kind in await self.kinder(besitzer_id, knoten["id"]):
                    await sammeln(kind, unter)

        # dict.fromkeys entdoppelt mehrfach uebergebene IDs (kein Doppel-Pack).
        for kid in dict.fromkeys(ids):
            knoten = await self.knoten_des_nutzers(besitzer_id, kid)
            if not knoten or knoten["geloescht"] or knoten["typ"] not in ("datei", "ordner", verweise.TYP):
                continue
            await sammeln(knoten, "")

        return eintraege

    async def zip_stroemen(self, besitzer_id, ids):
        """Packt die Knoten in ein ZIP und gibt es STUECKWEISE heraus.

        Weder das Archiv noch eine einzelne Datei landen dabei vollstaendig im
        Speicher: die Dateien kommen haeppchenweise herein und das fertige Archiv
        geht haeppchenweise hinaus. Damit sind auch grosse Auswahlen moeglich.

        Wirft ArchivZuGross, wenn die Auswahl die eingestellte Grenze sprengt -
        das ist jetzt reine Richtlinie, kein Speicherschutz mehr.
        """
        eintraege = await self.zip_plan(besitzer_id, ids)
        if not eintraege:
            return

        belegt: set[str] = set()

        def eindeutig(pfad: str) -> str:
            # Gleiche Archivpfade (z.B. zwei 'bericht.txt' aus verschiedenen
            # Ordnern) wuerden sich beim Entpacken ueberschreiben - durchnummerieren.
            if pfad not in belegt:
                belegt.add(pfad)
                return pfad
            stamm, punkt, endung = pfad.rpartition(".")
            basis, suffix = (stamm, "." + endung) if punkt else (pfad, "")
            n = 2
            while f"{basis} ({n}){suffix}" in belegt:
                n += 1
            neu = f"{basis} ({n}){suffix}"
            belegt.add(neu)
            return neu

        strom = _ZipStrom()
        geschrieben = 0
        zf = zipfile.ZipFile(strom, "w", zipfile.ZIP_DEFLATED)
        try:
            for archivpfad, knoten_id in eintraege:
                if knoten_id is None:
                    zf.writestr(eindeutig(archivpfad), b"")  # (leerer) Ordner
                    geschrieben += 1
                    if (teil := strom.entnehmen()):
                        yield teil
                    continue
                try:
                    # Erst den Eintrag oeffnen, wenn die Datei wirklich da ist -
                    # sonst bliebe ein halber Eintrag im Archiv stehen.
                    haeppchen = self.datei_stroemen(besitzer_id, knoten_id)
                    erstes = await anext(haeppchen, b"")
                except FileNotFoundError:
                    continue  # waehrend des Packens entfernt (TOCTOU): ueberspringen
                with zf.open(eindeutig(archivpfad), "w") as ziel:
                    if erstes:
                        ziel.write(erstes)
                        if (teil := strom.entnehmen()):
                            yield teil
                    async for brocken in haeppchen:
                        ziel.write(brocken)
                        # Nach jedem Stueck herausgeben: so waechst weder das
                        # Archiv noch die Datei im Speicher mit.
                        if (teil := strom.entnehmen()):
                            yield teil
                geschrieben += 1
                if (teil := strom.entnehmen()):
                    yield teil
        finally:
            zf.close()
        if geschrieben:
            if (teil := strom.entnehmen()):
                yield teil  # Zentralverzeichnis am Ende

    async def als_zip(self, besitzer_id, ids):
        """Wie zip_stroemen, nur am Stueck - fuer Aufrufer, die alles auf einmal
        brauchen (Tests). Liefert None, wenn nichts zu packen ist. Fuer die
        Auslieferung bitte zip_stroemen nehmen, sonst liegt das ganze Archiv im
        Speicher."""
        teile = [t async for t in self.zip_stroemen(besitzer_id, ids)]
        return b"".join(teile) if teile else None

    async def kinder(self, besitzer_id, parent_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return await repo.kinder(besitzer_id, parent_id)

    async def knoten_des_nutzers(self, besitzer_id, knoten_id):
        """Liefert den Knoten nur, wenn er dem Nutzer gehoert - sonst None."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await repo.knoten_holen(knoten_id)
        if not knoten or knoten["besitzer_id"] != besitzer_id:
            return None
        return knoten

    async def knoten_per_pfad(self, besitzer_id, pfad):
        """Loest einen logischen Pfad (z.B. 'Dok/bericht.txt') zum Knoten auf.
        Leerer Pfad liefert None (= Wurzel). Unbekannter Pfad liefert None."""
        teile = [t for t in pfad.split("/") if t]
        parent, knoten = None, None
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            for teil in teile:
                knoten = await repo.knoten_finden(besitzer_id, parent, teil)
                if not knoten:
                    return None
                parent = knoten["id"]
        return knoten

    async def externe_quelle_anlegen(self, besitzer_id, parent_id, name, extern_pfad):
        """Haengt einen bestehenden Verzeichnisbaum read-only als 'extern'-Knoten
        ein (Admin-Funktion). Nichts wird kopiert; gelesen wird spaeter direkt."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.extern_anlegen(besitzer_id, parent_id, name, extern_pfad)
                await repo.journal_anhaengen(besitzer_id, knoten["id"], "erstellt")
                return knoten

    async def _externe_quelle(self, besitzer_id, knoten_id):
        knoten = await self.knoten_des_nutzers(besitzer_id, knoten_id)
        if (
            not knoten
            or knoten["geloescht"]
            or knoten["typ"] != "extern"
            or not knoten["extern_pfad"]
        ):
            return None
        return DateibaumQuelle(knoten["extern_pfad"])

    async def externe_kinder(self, besitzer_id, knoten_id, unterpfad=""):
        quelle = await self._externe_quelle(besitzer_id, knoten_id)
        if quelle is None:
            return None
        return await im_thread(quelle.auflisten, unterpfad, timeout=EINSTELLUNGEN.io_timeout)

    async def externe_datei(self, besitzer_id, knoten_id, unterpfad):
        """Quelle und Eintrag einer Datei in einer eigenen externen Quelle - None, wenn der Knoten keine ist.
        Wirft FileNotFoundError, PermissionError oder IsADirectoryError für den Unterpfad."""
        quelle = await self._externe_quelle(besitzer_id, knoten_id)
        if quelle is None:
            return None
        eintrag = await im_thread(quelle.info, unterpfad, timeout=EINSTELLUNGEN.io_timeout)
        if eintrag.ist_ordner:
            raise IsADirectoryError(unterpfad)
        return quelle, eintrag

    async def extern_stroemen(self, quelle, unterpfad, start: int = 0, laenge: int = -1,
                              stueck: int = 1024 * 1024, gesamt: int = 0):
        """Inhalt einer externen Datei stückweise; jedes Stück mit Zeitlimit, damit eine hängende Platte nichts
        einfriert."""
        ende = gesamt if laenge < 0 else start + laenge
        pos = start
        while pos < ende:
            nun = min(stueck, ende - pos)
            brocken = await im_thread(quelle.bereich_lesen, unterpfad, pos, nun, timeout=self._io_timeout(nun))
            if not brocken:
                break
            yield brocken
            pos += len(brocken)

    async def groesse(self, knoten) -> int:
        """Größe der aktuellen Version; bei einem Verweis die des Originals, verwaist 0."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            knoten = await self._original(repo, knoten)
            if not knoten or knoten["typ"] != "datei" or not knoten["aktuelle_version_id"]:
                return 0
            version = await repo.version_holen(knoten["aktuelle_version_id"])
        return version["groesse"] if version else 0

    async def versionen(self, besitzer_id, knoten_id):
        """Versionen einer eigenen Datei, neueste zuerst; ein Verweis zeigt die seines Originals (verwaist: keine)."""
        knoten = await self.knoten_des_nutzers(besitzer_id, knoten_id)
        if not knoten:
            return None
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            original = await self._original(repo, knoten)
            return await repo.versionen(original["id"]) if original else []

    async def papierkorb(self, besitzer_id):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return await repo.papierkorb(besitzer_id)

    async def lebender_knoten(self, besitzer_id, knoten_id):
        """Der Knoten, wenn er dem Konto gehört und nicht im Papierkorb liegt - sonst None."""
        knoten = await self.knoten_des_nutzers(besitzer_id, knoten_id)
        return knoten if knoten and not knoten["geloescht"] else None

    # --- Umbenennen, Verschieben, Papierkorb: Begleitdateien ziehen mit (Regeln in begleiter.py) ---------------

    async def _gruppe(self, repo, knoten) -> tuple[dict, list[dict]]:
        """Hauptdatei und lebende Begleiter der Gruppe, zu der der Knoten gehört; ohne Gruppe (knoten, [])."""
        if knoten["typ"] != "datei":
            return knoten, []
        eintrag = await repo.begleiter_eintrag(knoten["id"])
        if eintrag:
            haupt = await repo.knoten_holen(eintrag["haupt_id"])
            if haupt and not haupt["geloescht"]:
                return haupt, await repo.begleiter_der_haupt(haupt["id"])
            return knoten, []
        return knoten, await repo.begleiter_der_haupt(knoten["id"])

    @staticmethod
    async def _frei_fuer_gruppe(repo, besitzer_id, parent_id, name, gruppe_ids, haupt_name) -> None:
        vorhanden = await repo.knoten_finden(besitzer_id, parent_id, name)
        if vorhanden and vorhanden["id"] not in gruppe_ids:
            raise GruppeKonflikt(f"{vorhanden['name']} gibt es dort schon, ein Begleiter von {haupt_name} braucht "
                                 f"diesen Namen; nichts wurde geändert")

    @staticmethod
    async def _freier_name(repo, besitzer_id, parent_id, name, ist_datei: bool) -> str:
        frei, n = name, 1
        while await repo.knoten_finden(besitzer_id, parent_id, frei):
            frei = name_mit_zusatz(name, "wiederhergestellt" if n == 1 else f"wiederhergestellt {n}", ist_datei)
            n += 1
        return frei

    async def _umbenennen_in(self, repo, besitzer_id, knoten, neuer_name) -> None:
        """Benennt um; ist der Knoten eine Hauptdatei, folgen ihre Begleiter (vorher geprüft, sonst gar nichts)."""
        plan = []
        if knoten["typ"] == "datei" and neuer_name != knoten["name"]:
            for b in await repo.begleiter_der_haupt(knoten["id"]):
                neu = begleiter.nachgezogen(knoten["name"], neuer_name, b["name"])
                if neu and neu != b["name"]:
                    await self._frei_fuer_gruppe(repo, besitzer_id, b["parent_id"], neu, {b["id"], knoten["id"]},
                                                 neuer_name)
                    plan.append((b, neu))
        await repo.knoten_umbenennen(besitzer_id, knoten["id"], neuer_name)
        await repo.journal_anhaengen(besitzer_id, knoten["id"], "verschoben")
        for b, neu in plan:
            await repo.knoten_umbenennen(besitzer_id, b["id"], neu)
            await repo.journal_anhaengen(besitzer_id, b["id"], "verschoben")

    async def _verschieben_in(self, repo, besitzer_id, knoten, neuer_parent) -> None:
        """Verschiebt; gehört der Knoten zu einer Gruppe, zieht die ganze Gruppe um (vorher geprüft)."""
        await self._ziel_pruefen(repo, besitzer_id, knoten["id"], neuer_parent)
        haupt, mit = await self._gruppe(repo, knoten)
        mitglieder = [haupt, *mit]
        andere = [m for m in mitglieder if m["id"] != knoten["id"] and m["parent_id"] != neuer_parent]
        ids = {m["id"] for m in mitglieder}
        for m in andere:
            await self._frei_fuer_gruppe(repo, besitzer_id, neuer_parent, m["name"], ids, haupt["name"])
        for m in [knoten, *andere]:
            await repo.knoten_verschieben(besitzer_id, m["id"], neuer_parent)
            await repo.journal_anhaengen(besitzer_id, m["id"], "verschoben", von_parent_id=m["parent_id"])

    async def umbenennen(self, besitzer_id, knoten_id, neuer_name):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    raise ZielUngueltig("Nicht gefunden")
                await self._umbenennen_in(repo, besitzer_id, knoten, neuer_name)
                return await repo.knoten_holen(knoten_id)

    async def _ziel_pruefen(self, repo, besitzer_id, knoten_id, neuer_parent) -> None:
        """Ziel eines Verschiebens: die Wurzel oder ein lebender eigener Ordner, nicht im eigenen Teilbaum."""
        if not await repo.ordner_lebt(besitzer_id, neuer_parent):
            raise ZielUngueltig("Ungültiges Ziel")
        if neuer_parent is not None and await repo.ist_im_teilbaum(knoten_id, neuer_parent):
            raise ZielUngueltig("Das Ziel liegt im eigenen Teilbaum")

    async def verschieben(self, besitzer_id, knoten_id, neuer_parent):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                alt = await repo.knoten_holen(knoten_id)
                if not alt or alt["besitzer_id"] != besitzer_id or alt["geloescht"]:
                    raise ZielUngueltig("Nicht gefunden")
                await self._verschieben_in(repo, besitzer_id, alt, neuer_parent)
                return await repo.knoten_holen(knoten_id)

    async def umziehen(self, besitzer_id, knoten_id, neuer_parent, neuer_name):
        """Verschieben und/oder Umbenennen atomar in EINER Transaktion (fuer
        WebDAV-MOVE), damit nie ein halb angewandter Zustand entsteht."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    return None
                await self._ziel_pruefen(repo, besitzer_id, knoten_id, neuer_parent)
                umbenannt = bool(neuer_name and neuer_name != knoten["name"])
                if umbenannt:
                    await self._umbenennen_in(repo, besitzer_id, knoten, neuer_name)
                    knoten = await repo.knoten_holen(knoten_id)
                if neuer_parent != knoten["parent_id"]:
                    await self._verschieben_in(repo, besitzer_id, knoten, neuer_parent)
                elif not umbenannt:
                    await repo.journal_anhaengen(besitzer_id, knoten_id, "verschoben", von_parent_id=knoten["parent_id"])
                return await repo.knoten_holen(knoten_id)

    async def loeschen(self, besitzer_id, knoten_id):
        """Legt einen lebenden Knoten samt Teilbaum in den Papierkorb, eine Hauptdatei samt Begleitern, dazu die
        Verweise auf alles, was dabei in den Papierkorb kommt; schon Gelöschtes bleibt unberührt. Ein Verweis geht
        allein (das Original bleibt)."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    return
                mit = await repo.begleiter_der_haupt(knoten_id) if knoten["typ"] == "datei" else []
                await repo.knoten_loeschen(besitzer_id, knoten_id)
                await repo.als_begleiter_loeschen([b["id"] for b in mit], knoten_id)
                mit += await repo.verweise_mitnehmen(knoten_id)
                for k in [knoten, *mit]:
                    await repo.journal_anhaengen(besitzer_id, k["id"], "geloescht")

    async def wiederherstellen(self, besitzer_id, knoten_id):
        """Holt eine Papierkorb-Wurzel samt Teilbaum zurück. Liegt der Elternordner selbst noch im Papierkorb (oder
        gibt es ihn nicht mehr), kommt sie nach "Meine Dateien"; ist der Name dort vergeben, mit Zusatz. Begleiter
        kommen neben ihre Hauptdatei: mit ihr gelöschte folgen ihr, ein allein gelöschter geht zu ihr zurück.
        Mitgenommene Verweise kommen an ihren Ort zurück (nach derselben Regel für Ordner und Namen)."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                # Nicht zugleich mit endgültigem Löschen: sonst ginge Zurückgeholtes doch noch weg (HELF-262).
                await repo.papierkorb_sperren(besitzer_id)
                knoten = await repo.knoten_holen(knoten_id)
                if (not knoten or knoten["besitzer_id"] != besitzer_id or not knoten["geloescht"]
                        or knoten["geloescht_wurzel"] != knoten["id"]):
                    return None
                ziel = knoten["parent_id"]
                eintrag = await repo.begleiter_eintrag(knoten_id) if knoten["typ"] == "datei" else None
                if eintrag:
                    haupt = await repo.knoten_holen(eintrag["haupt_id"])
                    if haupt and not haupt["geloescht"]:
                        ziel = haupt["parent_id"]
                    else:
                        await repo.begleiter_loesen(knoten_id)
                if ziel is not None:
                    eltern = await repo.knoten_holen(ziel)
                    if not eltern or eltern["geloescht"]:
                        ziel = None
                name = await self._freier_name(repo, besitzer_id, ziel, knoten["name"], knoten["typ"] == "datei")
                mit = await repo.begleiter_im_papierkorb([knoten_id])
                verweise_mit = await repo.mitgenommene_verweise([knoten_id])
                await repo.knoten_wiederherstellen(besitzer_id, knoten_id, name, ziel,
                                                   ausser=[m["id"] for m in [*mit, *verweise_mit]])
                await repo.journal_anhaengen(besitzer_id, knoten_id, "erstellt")
                for b in mit:
                    b_name = begleiter.nachgezogen(knoten["name"], name, b["name"]) or b["name"]
                    b_name = await self._freier_name(repo, besitzer_id, ziel, b_name, True)
                    await repo.knoten_wiederherstellen(besitzer_id, b["id"], b_name, ziel)
                    await repo.journal_anhaengen(besitzer_id, b["id"], "erstellt")
                for v in verweise_mit:
                    ort = v["parent_id"]
                    if ort is not None:
                        eltern = await repo.knoten_holen(ort)
                        if not eltern or eltern["geloescht"]:
                            ort = None
                    v_name = await self._freier_name(repo, besitzer_id, ort, v["name"], True)
                    await repo.knoten_wiederherstellen(besitzer_id, v["id"], v_name, ort)
                    await repo.journal_anhaengen(besitzer_id, v["id"], "erstellt")
                return await repo.knoten_holen(knoten_id)

    async def begleiter_anhaengen(self, besitzer_id, haupt_id, knoten_id, rolle: str, zusatz: str,
                                  app: str | None = None) -> dict:
        """Trägt eine Datei als Begleiter der Rolle zu einer Hauptdatei ein und bringt sie neben sie, unter dem Namen
        der Kellerwolke, wenn sie noch anders heißt oder woanders liegt. Ein Begleiter im Papierkorb, der die Rolle
        noch hält, verliert sie; ein lebender anderer wird nicht verdrängt. Rechte prüft der Aufrufer."""
        rolle = begleiter.rolle_pruefen(rolle)
        zusatz = begleiter.zusatz_pruefen(zusatz)
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                haupt = await repo.knoten_holen(haupt_id)
                datei = await repo.knoten_holen(knoten_id)
                for k in (haupt, datei):
                    if not k or k["besitzer_id"] != besitzer_id or k["geloescht"] or k["typ"] != "datei":
                        raise ZielUngueltig("Datei nicht gefunden")
                if haupt["id"] == datei["id"]:
                    raise ValueError("Eine Datei begleitet sich nicht selbst")
                if await repo.begleiter_eintrag(haupt_id):
                    raise ValueError(f"{haupt['name']} ist selbst ein Begleiter; Begleiter gehören an die Hauptdatei")
                if await repo.begleiter_der_haupt(knoten_id, nur_lebende=False):
                    raise ValueError(f"{datei['name']} hat selbst Begleiter")
                vorhanden = await repo.begleiter_fuer_rolle(haupt_id, rolle)
                if vorhanden and vorhanden["id"] != datei["id"]:
                    if not vorhanden["geloescht"]:
                        raise FileExistsError(f"{haupt['name']} hat schon einen Begleiter {rolle}: {vorhanden['name']}")
                    await repo.begleiter_loesen(vorhanden["id"])
                eintrag = await repo.begleiter_eintrag(knoten_id)
                if eintrag and eintrag["haupt_id"] != haupt["id"]:
                    await repo.begleiter_loesen(knoten_id)
                namen = begleiter.namen(haupt["name"], zusatz)
                if not (datei["parent_id"] == haupt["parent_id"] and datei["name"] in namen):
                    ziel_name = None
                    for name in namen:
                        belegt = await repo.knoten_finden(besitzer_id, haupt["parent_id"], name)
                        if not belegt or belegt["id"] == datei["id"]:
                            ziel_name = name
                            break
                    if ziel_name is None:
                        raise GruppeKonflikt(f"Neben {haupt['name']} sind {' und '.join(namen)} schon vergeben")
                    await repo.knoten_umziehen(besitzer_id, knoten_id, haupt["parent_id"], ziel_name)
                    await repo.journal_anhaengen(besitzer_id, knoten_id, "verschoben", von_parent_id=datei["parent_id"])
                await repo.begleiter_eintragen(haupt_id, knoten_id, rolle, app)
                return await repo.knoten_holen(knoten_id)

    async def aus_gruppe_loesen(self, besitzer_id, knoten_id) -> dict | None:
        """Ein Begleiter wird eine gewöhnliche Datei (die Herkunft bleibt); None, wenn er keiner ist."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                knoten = await repo.knoten_holen(knoten_id)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    return None
                if not await repo.begleiter_loesen(knoten_id):
                    return None
                await repo.journal_anhaengen(besitzer_id, knoten_id, "geaendert")
                return knoten

    async def journal_stand(self, besitzer_id) -> int:
        async with self.pool.connection() as conn:
            return (await PostgresMetadataRepository(conn).journal_grenzen(besitzer_id))[1]

    async def pfad_aufloesen(self, besitzer_id, pfad: str) -> tuple[list[dict], dict] | None:
        """Ein Pfad im eigenen Baum ("Apps/Probe/notiz.txt", Groß- und Kleinschreibung egal wie bei den Namen) zu
        (Ordnerkette darüber als {id, name}, Knoten). None, wenn ein Teil fehlt oder unterwegs kein Ordner ist."""
        teile = [t for t in pfad.split("/") if t]
        if not teile:
            return None
        kette: list[dict] = []
        eltern = None
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            for i, name in enumerate(teile):
                knoten = await repo.knoten_finden(besitzer_id, eltern, name)
                if knoten is None:
                    return None
                if i < len(teile) - 1:
                    if knoten["typ"] != "ordner":
                        return None
                    kette.append({"id": knoten["id"], "name": knoten["name"]})
                eltern = knoten["id"]
        return kette, knoten

    async def ahnen(self, besitzer_id, knoten_id) -> list[dict] | None:
        """Ordnerkette über einem eigenen Knoten, von oben bis zum Elternordner ({id, name}) - None, wenn er nicht
        dem Konto gehört."""
        if not await self.knoten_des_nutzers(besitzer_id, knoten_id):
            return None
        async with self.pool.connection() as conn:
            return await PostgresMetadataRepository(conn).ahnen(knoten_id)

    async def journal_seit(self, besitzer_id, seit_seq=0, anzahl: int = 1000):
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return await repo.journal_seit(besitzer_id, seit_seq, anzahl)

    async def journal_im_ordner(self, besitzer_id, ordner_id, seit_seq: int, anzahl: int) -> dict:
        """Änderungen unter einem Ordner seit seq, dazu bis (letzte gelieferte oder aktuelle seq) und luecke (das
        Journal reicht nicht mehr bis seit zurück: der Beobachter muss den Ordner neu lesen)."""
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            kleinste, groesste = await repo.journal_grenzen(besitzer_id)
            eintraege = await repo.journal_im_ordner(besitzer_id, ordner_id, seit_seq, anzahl)
        luecke = 0 < seit_seq < kleinste - 1
        bis = eintraege[-1]["seq"] if len(eintraege) == anzahl else max(seit_seq, groesste)
        return {"eintraege": eintraege, "bis": bis, "luecke": luecke}

    async def journal_aufraeumen(self, tage: int) -> int:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                return await PostgresMetadataRepository(conn).journal_aufraeumen(tage)

    # --- Verweise (Regeln in verweise.py) ---------------------------------------------------------------------

    async def verweis_anlegen(self, besitzer_id, parent_id, name, ziel_id) -> dict:
        """Legt im Ordner einen Verweis auf eine lebende Datei desselben Kontos an; zeigt das Ziel selbst auf etwas,
        gilt dessen Original. Gibt es unter dem Namen schon einen Verweis auf dasselbe Original, ist er das Ergebnis
        (ein wiederholter Aufruf legt nichts doppelt an); jeder andere Eintrag unter dem Namen weist ab. Rechte prüft
        der Aufrufer."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                repo = PostgresMetadataRepository(conn)
                if not await repo.ordner_lebt(besitzer_id, parent_id):
                    raise ZielUngueltig("Zielordner nicht gefunden")
                ziel = await repo.knoten_lesend_sperren(ziel_id)
                if not ziel or ziel["besitzer_id"] != besitzer_id or ziel["geloescht"]:
                    raise ZielUngueltig("Ziel nicht gefunden")
                if ziel["typ"] == verweise.TYP:
                    ziel = await self._original(repo, ziel)
                    if ziel is None:
                        raise VerweisUngueltig("Das Ziel ist ein verwaister Verweis")
                    ziel = await repo.knoten_lesend_sperren(ziel["id"])
                if ziel["typ"] != "datei":
                    raise VerweisUngueltig("Verweise gibt es nur auf Dateien")
                vorhanden = await repo.knoten_finden(besitzer_id, parent_id, name)
                if vorhanden:
                    if vorhanden["typ"] == verweise.TYP and vorhanden["ziel_id"] == ziel["id"]:
                        return vorhanden
                    raise NameBelegt(f"{vorhanden['name']} gibt es dort schon")
                knoten = await repo.verweis_anlegen(besitzer_id, parent_id, name, ziel["id"])
                await repo.journal_anhaengen(besitzer_id, knoten["id"], "erstellt")
                return knoten

    async def original(self, besitzer_id, knoten_id) -> dict | None:
        """Das lebende Original eines eigenen Verweises (oder die Datei selbst) - sonst None."""
        knoten = await self.knoten_des_nutzers(besitzer_id, knoten_id)
        if not knoten:
            return None
        async with self.pool.connection() as conn:
            return await self._original(PostgresMetadataRepository(conn), knoten)

    async def verweise_auf(self, besitzer_id, knoten_id) -> list[dict] | None:
        """Lebende Verweise auf eine eigene Datei, je mit Pfad ihres Ordners - None, wenn es die Datei nicht gibt."""
        if not await self.knoten_des_nutzers(besitzer_id, knoten_id):
            return None
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            return [{**v, "ort": "/".join(await repo.pfad_namen(v["parent_id"])) if v["parent_id"] else ""}
                    for v in await repo.verweise_auf(knoten_id)]

    async def loeschfolgen(self, besitzer_id, ids) -> list[dict]:
        """Was das Löschen dieser lebenden Knoten mitnähme: Begleiter einer Datei und Verweise von außerhalb auf eine
        Datei darin, je mit Art (begleiter, verweis), Pfad ihres Ordners und Original. Nur lesend; was selbst schon
        ausgewählt ist, zählt nicht doppelt."""
        gewaehlt = {str(i) for i in ids}
        folgen: dict[str, dict] = {}
        async with self.pool.connection() as conn:
            repo = PostgresMetadataRepository(conn)
            for kid in dict.fromkeys(gewaehlt):
                knoten = await repo.knoten_holen(kid)
                if not knoten or knoten["besitzer_id"] != besitzer_id or knoten["geloescht"]:
                    continue
                mit = []
                if knoten["typ"] == "datei":
                    mit += [{**b, "art": "begleiter", "zu_id": knoten["id"], "zu_name": knoten["name"]}
                            for b in await repo.begleiter_der_haupt(knoten["id"])]
                mit += [{**v, "art": "verweis", "zu_id": v["ziel_id"], "zu_name": v["ziel_name"]}
                        for v in await repo.verweise_in_folge(besitzer_id, knoten["id"])]
                for m in mit:
                    if str(m["id"]) not in gewaehlt and str(m["id"]) not in folgen:
                        m["ort"] = "/".join(await repo.pfad_namen(m["parent_id"])) if m["parent_id"] else ""
                        folgen[str(m["id"])] = m
        return list(folgen.values())

    async def dateien_mit_inhalt(self, besitzer_id, sha256: str) -> list[dict]:
        """Lebende Dateien des Kontos, deren aktuelle Version genau diesen Inhalt hat; Verweise zählen nicht (sie
        haben keinen eigenen Inhalt). Rechte (welche davon jemand sehen darf) prüft der Aufrufer."""
        async with self.pool.connection() as conn:
            return await PostgresMetadataRepository(conn).dateien_mit_inhalt(besitzer_id, sha256)
