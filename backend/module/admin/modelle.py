"""Pydantic-Modelle der Admin-API (Konten-/Quota-Verwaltung, externe Quellen)."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

Rolle = Literal["admin", "mitglied"]


class ExternQuelleEingabe(BaseModel):
    besitzer_id: UUID
    name: str = Field(min_length=1, max_length=255)
    pfad: str = Field(min_length=1)
    parent_id: UUID | None = None


class BenutzerAnlegen(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    passwort: str = Field(min_length=1, max_length=1024)
    kuerzel: str | None = Field(default=None, max_length=64)
    rolle: Rolle = "mitglied"


class BenutzerUpdate(BaseModel):
    aktiv: bool | None = None
    quota_bytes: int | None = Field(default=None, ge=0)
    rolle: Rolle | None = None


class SpeicherortAus(BaseModel):
    pfad: str


class VerschiebenEingabe(BaseModel):
    ziel: str = Field(min_length=1)


class VerschiebungAus(BaseModel):
    status: str
    kopiert: int = 0
    gesamt: int = 0
    ziel: str | None = None
    fehler: str | None = None


class BlobRef(BaseModel):
    besitzer_id: str
    hash: str
    groesse: int


class PoolPruefungAus(BaseModel):
    verwaist: int           # auf der Platte, nicht in der DB (Platz zurueck)
    verwaist_bytes: int     # davon zurueckgewinnbarer Platz
    fehlend: int            # in der DB, nicht auf der Platte (echter Verlust)
    fehlend_liste: list[BlobRef]
    beschaedigt: int        # nur bei tief: Inhalt passt nicht zum Hash
    beschaedigt_liste: list[BlobRef]
    geprueft: int           # Anzahl gepruefter Pool-Dateien


class PoolAufraeumenAus(BaseModel):
    entfernt: int
    bytes: int


class SpeicherklasseAus(BaseModel):
    """Füllstand einer Speicherklasse (KW-17): Blöcke und Bytes laut Datenbank, Platz der Platte."""

    klasse: str  # haupt | schnell
    pfad: str
    verfuegbar: bool
    bloecke: int
    bytes: int
    gesamt: int | None = None
    frei: int | None = None
    reserve: int | None = None  # bleibt auf Schnell immer frei


class UmzugAus(BaseModel):
    zustand: str  # ruht | laeuft | pausiert | fertig | angehalten
    erledigt: int
    bytes: int
    offen: int
    offen_bytes: int
    fehler: int
    meldung: str | None = None
    letzter_fehler: str | None = None
    gestartet_am: str | None = None
    beendet_am: str | None = None
    bytes_pro_s: int
    dateien_pro_s: int
    restzeit_s: int | None = None


class SpeicherklassenAus(BaseModel):
    klassen: list[SpeicherklasseAus]
    grenze: int  # kleiner als das geht auf Schnell
    endungen: list[str]  # diese auf Schnell bis typ_grenze
    typ_grenze: int | None = None  # None: gleich wie groß (KW-19)
    haupt_endungen: list[str] = []  # diese immer auf Haupt
    umzug: UmzugAus


class UmzugEingabe(BaseModel):
    aktion: str = Field(pattern="^(starten|pausieren)$")
