"""Umzug zwischen den Speicherklassen im laufenden Betrieb (KW-17).

Bringt jeden Block in die Klasse, die ihm die Regel gibt. Blöcke sind inhaltsadressiert und unveränderlich, darum
geht das ohne Sperre der Apps, ein Block nach dem anderen:

1. in die Zielklasse kopieren und bestätigen (Quelle beim Lesen mitgehasht, Kopie danach ganz nachgelesen),
2. blob.ort in einer Transaktion umstellen, nur wenn der Block noch verwendet wird und noch am alten Ort steht,
3. erst dann die alte Kopie entfernen.

Bricht etwas dazwischen ab, liegt der Block höchstens doppelt da; Lesen findet ihn immer (vermerkter Ort, sonst der
andere). Wahlweise gedrosselt nach Bytes und Dateien je Sekunde (0 heißt ohne Drossel); pausierbar.
Der Wunsch "läuft" steht in der Datenbank, nach einem Neustart geht es weiter.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from app.adapters.klassen_blobstore import BlockBeschaedigt, KlassenBlobStore
from app.adapters.postgres_metadata import PostgresMetadataRepository
from app.io_pool import im_thread
from app.ports import SpeicherNichtVerfuegbar
from app.speicherklassen import SCHNELL

log = logging.getLogger("kellerwolke.umzug")

# So viele Fehler hintereinander, dann hält der Umzug an (die Ursache liegt dann eher am Speicher als am Block).
_FEHLER_IN_FOLGE = 20
_STAPEL = 200


@dataclass
class UmzugStand:
    zustand: str = "ruht"  # ruht | laeuft | pausiert | fertig | angehalten
    erledigt: int = 0  # umgezogene Blöcke in diesem Lauf
    bytes: int = 0
    offen: int = 0  # noch nicht in ihrer Klasse (zuletzt gezählt)
    offen_bytes: int = 0
    fehler: int = 0
    meldung: str | None = None
    letzter_fehler: str | None = None
    gestartet_am: str | None = None
    beendet_am: str | None = None
    bytes_pro_s: int = 0
    dateien_pro_s: int = 0
    _beginn: float = field(default=0.0, repr=False)

    def ausgabe(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if not k.startswith("_")}
        dauer = time.monotonic() - self._beginn if self._beginn and self.zustand == "laeuft" else 0
        d["restzeit_s"] = None
        if dauer > 5 and self.erledigt:
            je_block = dauer / self.erledigt
            d["restzeit_s"] = int(je_block * self.offen)
        return d


def _jetzt() -> str:
    return datetime.now(timezone.utc).isoformat()


class KlassenUmzug:
    def __init__(self, pool, blobstore: KlassenBlobStore, bytes_pro_s: int, dateien_pro_s: int,
                 io_timeout: float, io_min_durchsatz: int) -> None:
        self.pool = pool
        self.blobstore = blobstore
        # 0 heißt: ohne Drossel (eine Datei nach der anderen, so schnell die Platten können)
        self.bytes_pro_s = max(bytes_pro_s, 0)
        self.dateien_pro_s = max(dateien_pro_s, 0)
        self._io_timeout = io_timeout
        self._io_min_durchsatz = io_min_durchsatz
        self.stand = UmzugStand(bytes_pro_s=self.bytes_pro_s, dateien_pro_s=self.dateien_pro_s)
        self._aufgabe: asyncio.Task | None = None
        self._halt = asyncio.Event()

    # --- Steuerung ----------------------------------------------------------------------------------------------

    @property
    def laeuft(self) -> bool:
        return self._aufgabe is not None and not self._aufgabe.done()

    async def starten(self) -> None:
        if self.blobstore.schnell is None:
            raise UmzugNichtMoeglich("Es gibt keine Schnell-Klasse (KELLERWOLKE_SCHNELL_PFAD ist leer)")
        await self._wunsch("laeuft")
        if not self.laeuft:
            self._halt.clear()
            self._aufgabe = asyncio.create_task(self._lauf(), name="speicher-umzug")

    async def pausieren(self) -> None:
        await self._wunsch("pausiert")
        self._halt.set()
        if self._aufgabe is not None:
            await asyncio.wait({self._aufgabe})

    async def beim_start(self) -> None:
        """Nach einem Neustart weitermachen, wenn der Umzug laufen sollte."""
        async with self.pool.connection() as conn:
            wunsch = await PostgresMetadataRepository(conn).umzug_wunsch()
        if wunsch == "pausiert":
            self.stand.zustand = "pausiert"
        elif wunsch == "laeuft" and self.blobstore.schnell is not None:
            log.info("Umzug zwischen den Speicherklassen läuft nach dem Neustart weiter")
            await self.starten()

    async def stoppen(self) -> None:
        """Beim Herunterfahren: anhalten, ohne den Wunsch zu ändern (nach dem Neustart geht es weiter)."""
        self._halt.set()
        if self._aufgabe is not None:
            self._aufgabe.cancel()
            await asyncio.gather(self._aufgabe, return_exceptions=True)

    async def _wunsch(self, zustand: str | None) -> None:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await PostgresMetadataRepository(conn).umzug_wunsch_setzen(zustand)

    # --- Ablauf -------------------------------------------------------------------------------------------------

    async def _offen_holen(self, ausser):
        regel = self.blobstore.regel
        async with self.pool.connection() as conn:
            zeilen = await PostgresMetadataRepository(conn).umzug_offen(
                regel.grenze, regel.endungen_regex(), regel.haupt_endungen_regex(), ausser, _STAPEL, regel.typ_grenze)
        self.stand.offen = int(zeilen[0]["gesamt"]) if zeilen else 0
        self.stand.offen_bytes = int(zeilen[0]["gesamt_bytes"]) if zeilen else 0
        return zeilen

    async def _offen_zaehlen(self) -> None:
        await self._offen_holen(())

    async def _lauf(self) -> None:
        s = self.stand
        s.zustand, s.meldung, s.letzter_fehler = "laeuft", None, None
        s.erledigt = s.bytes = s.fehler = 0
        s.gestartet_am, s.beendet_am, s._beginn = _jetzt(), None, time.monotonic()
        uebersprungen: set[tuple[str, str]] = set()
        in_folge = 0
        try:
            while not self._halt.is_set():
                zeilen = await self._offen_holen(uebersprungen)
                if not zeilen:
                    s.zustand, s.meldung = "fertig", "Alle Blöcke liegen in ihrer Klasse"
                    await self._wunsch(None)
                    break
                for z in zeilen:
                    if self._halt.is_set():
                        break
                    if z["soll"] == SCHNELL and not self.blobstore.schnell_hat_platz(int(z["groesse"])):
                        s.zustand = "angehalten"
                        s.meldung = "Auf der Schnell-Platte ist nur noch die Reserve frei"
                        return
                    beginn = time.monotonic()
                    schluessel = (str(z["besitzer_id"]), z["hash"])
                    try:
                        groesse = await self._ein_block(schluessel[0], z["hash"], z["ort"], z["soll"],
                                                        int(z["groesse"]))
                        s.erledigt += 1
                        s.bytes += groesse
                        s.offen = max(s.offen - 1, 0)
                        in_folge = 0
                    except SpeicherNichtVerfuegbar as f:
                        s.zustand, s.meldung = "angehalten", f"Speicher nicht erreichbar: {f}"
                        log.warning("Umzug angehalten: %s", f)
                        return
                    except (FileNotFoundError, BlockBeschaedigt, OSError) as f:
                        uebersprungen.add(schluessel)
                        s.fehler += 1
                        in_folge += 1
                        s.letzter_fehler = f"{z['hash'][:12]}: {f}"
                        log.warning("Umzug: Block %s übersprungen: %s", z["hash"], f)
                        if in_folge >= _FEHLER_IN_FOLGE:
                            s.zustand, s.meldung = "angehalten", f"{in_folge} Fehler hintereinander"
                            return
                        groesse = 0
                    await self._drosseln(groesse, time.monotonic() - beginn)
            if s.zustand == "laeuft":
                s.zustand = "pausiert"
        finally:
            s.beendet_am = _jetzt()
            log.info("Umzug %s: %d Blöcke, %d Bytes, %d Fehler", s.zustand, s.erledigt, s.bytes, s.fehler)

    async def _ein_block(self, besitzer_id: str, blob_hash: str, von: str, nach: str, groesse: int) -> int:
        """Kopieren und bestätigen, Ort umstellen, erst dann die alte Kopie entfernen."""
        zeit = self._io_timeout + 2 * groesse / self._io_min_durchsatz
        groesse = await im_thread(self.blobstore.kopieren, besitzer_id, blob_hash, von, nach, timeout=zeit)
        async with self.pool.connection() as conn:
            async with conn.transaction():
                umgestellt = await PostgresMetadataRepository(conn).blob_ort_umstellen(besitzer_id, blob_hash, von,
                                                                                         nach)
        if umgestellt:
            await im_thread(self.blobstore.entfernen_aus, von, besitzer_id, blob_hash, timeout=self._io_timeout)
        # Nicht umgestellt (inzwischen gelöscht oder schon anders umgestellt): nichts entfernen; eine überzählige
        # Kopie findet die Konsistenzprüfung.
        return groesse

    async def _drosseln(self, groesse: int, gebraucht: float) -> None:
        """Wartet so lange, dass weder die Bytes noch die Dateien je Sekunde über der Drossel liegen; bricht bei
        Pause sofort ab."""
        soll = max(groesse / self.bytes_pro_s if self.bytes_pro_s else 0,
                   1 / self.dateien_pro_s if self.dateien_pro_s else 0)
        rest = soll - gebraucht
        if rest > 0:
            try:
                await asyncio.wait_for(self._halt.wait(), timeout=rest)
            except asyncio.TimeoutError:
                pass

    def ausgabe(self) -> dict:
        return self.stand.ausgabe()

    async def ausgabe_aktuell(self) -> dict:
        """Stand für die Anzeige; ruht der Umzug, wird vorher gezählt, was noch nicht in seiner Klasse liegt."""
        if not self.laeuft and self.blobstore.schnell is not None:
            await self._offen_zaehlen()
        return self.stand.ausgabe()


class UmzugNichtMoeglich(Exception):
    """Ohne Schnell-Klasse gibt es nichts umzuziehen."""
