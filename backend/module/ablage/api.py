"""Ablage-Schnittstelle für eigene Apps (ohne Browser). Anmeldung mit dem App-Schlüssel als
`Authorization: Bearer kw_app_...`; jede Anfrage wird gegen die Rechte des Zugangs geprüft."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field

from app.abhaengig import aktuelle_app, hole_ablage, hole_melder, hole_suche, hole_vorgaenge
from app.auslieferung import inhalt_antwort
from app.config import EINSTELLUNGEN
from app.ports import DateiZuGross
from module.ablage.dienst import TEXT_GRENZE, TEXT_VORGABE, KeinSchreibrecht, KeinVollzugriff, Unsichtbar, VorbedingungFehlt
from module.ablage.strom import aus_anfrage as strom_aus_anfrage
from module.speicher.begleiter import GruppeKonflikt
from module.speicher.verweise import VerweisNurLesbar
from module.speicher.dienst import Gesperrt, NameBelegt, VorbedingungVerletzt, ZielUngueltig
from module.suche.dienst import indizierung_starten
from module.appzugang.modelle import RechtAus

router = APIRouter(prefix="/api/v1/ablage", tags=["ablage"])


class SperreAus(BaseModel):
    app: str
    grund: str
    seit: datetime
    bis: datetime


class SperreEingabe(BaseModel):
    dauer_s: int = Field(ge=1, le=12 * 3600, description="so lange gilt die Sperre; erneuern, solange die Arbeit läuft")
    grund: str = Field("", max_length=200)


class AblageKnotenAus(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: UUID
    parent_id: UUID | None = None
    name: str
    typ: str
    pfad: str
    recht: Literal["lesen", "schreiben"]
    etag: str | None = None
    groesse: int | None = None
    inhaltstyp: str | None = None
    app: str | None = None                   # App, die zuletzt geschrieben hat
    felder: dict[str, Any] = Field(default_factory=dict)
    sperre: SperreAus | None = None          # gültige Bearbeitungssperre einer App
    haupt_id: UUID | None = None             # ein Begleiter: seine Hauptdatei
    rolle: str | None = None                 # ein Begleiter: seine Rolle (transkript, untertitel, sprache ...)
    ziel_id: UUID | None = None              # ein Verweis: sein Original (Größe, ETag, Inhalt sind dessen)
    verwaist: bool = False                   # ein Verweis ohne lebendes Original
    sha256: str | None = None                # Prüfsumme des Inhalts der aktuellen Version (beim Verweis: des Originals)
    erstellt_am: datetime
    geaendert_am: datetime


class PapierkorbAus(AblageKnotenAus):
    """Eine Papierkorb-Wurzel mit den Begleitern und Verweisen, die mit ihr gelöscht wurden (Verweise nur, soweit
    die App sie sehen darf)."""
    geloescht_am: datetime
    begleiter: list[AblageKnotenAus] = Field(default_factory=list)
    verweise: list[AblageKnotenAus] = Field(default_factory=list)


class VerweisEingabe(BaseModel):
    ziel_id: UUID = Field(description="die Datei, auf die der Verweis zeigt (ein Verweis zählt als sein Original)")
    pfad: str = Field(min_length=1, max_length=4000, description="Ordner und Name des Verweises, etwa Apps/Telegram/Familie/2026-11/Foto.jpg")


class FolgeAus(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: UUID
    name: str
    art: Literal["begleiter", "verweis"]
    pfad: str
    zu_id: UUID                              # die Datei, an der er hängt
    rolle: str | None = None


class LoeschfolgenAus(BaseModel):
    folgen: list[FolgeAus]
    verborgen: int                           # so viele weitere, die die App nicht sehen darf


class UmziehenEingabe(BaseModel):
    ordner_id: UUID
    name: str | None = Field(None, min_length=1, max_length=255, description="neuer Name; leer: bleibt")


class AnhaengenEingabe(BaseModel):
    knoten_id: UUID = Field(description="eine Datei der App, die Begleiter werden soll")
    zusatz: str = Field(min_length=2, max_length=40, description="Teil des Namens hinter dem Stamm der Hauptdatei")


class FelderEingabe(BaseModel):
    """Felder einmischen; ein Feld mit null wird entfernt."""

    felder: dict[str, Any]


class HerkunftEingabe(BaseModel):
    von_id: UUID
    art: str = Field(pattern=r"^[a-z][a-z_]{0,39}$", description="etwa abgeleitet_von, transkript_zu, quelltext_zu")


class HerkunftAus(BaseModel):
    von_id: UUID
    zu_id: UUID
    art: str
    app: str | None = None
    erstellt_am: datetime


class AenderungAus(BaseModel):
    seq: int
    knoten_id: UUID
    typ: str                                   # erstellt, geaendert, verschoben, geloescht, entfernt
    version_id: UUID | None = None
    von_parent_id: UUID | None = None          # beim Verschieben: der alte Elternordner
    zeit: datetime


class AenderungenAus(BaseModel):
    eintraege: list[AenderungAus]
    bis: int                                   # beim nächsten Mal als seit angeben
    luecke: bool                               # das Journal reicht nicht mehr so weit zurück: Ordner neu lesen


class VolltextEingabe(BaseModel):
    q: str = Field(min_length=1, max_length=200)
    anzahl: int = Field(30, ge=1, le=100)


class VolltextTrefferAus(AblageKnotenAus):
    im_namen: bool = False                   # der Name traf (sonst der Inhalt)


class TextAus(BaseModel):
    id: UUID
    name: str
    lesbar: bool                             # False: die Art hat keinen Text (Bild, Ton) oder die Datei ist zu groß
    text: str
    zeichen: int                             # Länge des ganzen Texts
    gekuerzt: bool


class SucheEingabe(BaseModel):
    felder: dict[str, Any] = Field(min_length=1)
    anzahl: int = Field(100, ge=1, le=500)


class IchAus(BaseModel):
    app: str
    konto: str
    konto_id: UUID
    rolle: str
    rechte: list[RechtAus]


class SpeicherAus(BaseModel):
    """Der Platz, auf den alles zählt, was eine App ablegt: der Datenträger des Bestands und das Konto. Ist der Datenträger weg,
    gibt es keine Zahlen (nie die einer anderen Platte); der Ort selbst geht Apps nichts an."""

    verfuegbar: bool
    gesamt: int | None = None
    frei: int | None = None
    benutzt: int
    quota: int | None = None
    # die größte Datei, die die Kellerwolke annimmt (KW-32): Apps prüfen davor und zeigen sie, statt still zu scheitern
    max_datei: int


class AppAus(BaseModel):
    """Ein App-Zugang desselben Kontos, nur Name und ob er aktiv ist (keine Kennung, keine Rechte, kein Schlüssel)."""

    app: str
    aktiv: bool


class VersionAus(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: UUID
    groesse: int
    sha256: str
    erstellt_am: datetime
    aktuell: bool


class OrdnerPfadEingabe(BaseModel):
    pfad: str = Field(min_length=1, max_length=4000)


def _fehler(f: Exception) -> HTTPException:
    if isinstance(f, Unsichtbar):
        return HTTPException(status_code=404, detail=str(f))
    if isinstance(f, (KeinSchreibrecht, KeinVollzugriff)):
        return HTTPException(status_code=403, detail=str(f))
    if isinstance(f, (FileExistsError, NameBelegt, GruppeKonflikt, VerweisNurLesbar)):
        return HTTPException(status_code=409, detail=str(f))
    if isinstance(f, ZielUngueltig):
        return HTTPException(status_code=404, detail=str(f))
    if isinstance(f, VorbedingungVerletzt):
        return HTTPException(status_code=412, detail=str(f))
    if isinstance(f, VorbedingungFehlt):
        return HTTPException(status_code=428, detail=str(f))
    if isinstance(f, Gesperrt):
        return HTTPException(status_code=423, detail=str(f))
    if isinstance(f, DateiZuGross):
        return HTTPException(status_code=413, detail="Datei zu groß")
    return HTTPException(status_code=422, detail=str(f))


_FEHLER = (Unsichtbar, KeinSchreibrecht, KeinVollzugriff, FileExistsError, ValueError, VorbedingungVerletzt, VorbedingungFehlt, DateiZuGross,
           Gesperrt, NameBelegt, VerweisNurLesbar)


def _bedingung(request: Request) -> tuple[str | None, bool]:
    """If-Match (genau dieser Stand) und If-None-Match: * (nur neu anlegen) aus den Köpfen."""
    etag = (request.headers.get("if-match") or "").strip().strip('"') or None
    nur_neu = (request.headers.get("if-none-match") or "").strip() == "*"
    return etag, nur_neu


async def _schreiben(request: Request, pfad: str, akteur, ablage, suche, vorgaenge) -> dict:
    etag, nur_neu = _bedingung(request)
    quelle = strom_aus_anfrage(request)
    knoten, _, _ = await ablage.datei_schreiben(akteur, pfad, quelle, EINSTELLUNGEN.max_upload, etag, nur_neu,
                                                              request.headers.get("content-type"))

    indizierung_starten(vorgaenge, suche, ablage.speicher, akteur.benutzer_id, knoten)
    return knoten


@router.get("/ich", response_model=IchAus)
async def ich(akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    return await ablage.ich(akteur)


@router.get("/speicher", response_model=SpeicherAus)
async def speicher(akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Freier und belegter Platz des Bestands und das Kontingent des Kontos, damit Apps ihn zeigen können."""
    return {**await ablage.speicher.speicher_status(akteur.benutzer_id), "max_datei": EINSTELLUNGEN.max_upload}


@router.get("/apps", response_model=list[AppAus])
async def apps(akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Die Apps des Kontos (Namen seiner App-Zugänge), etwa für eine Auswahl in den Einstellungen einer App."""
    return await ablage.apps(akteur)


@router.get("/knoten/{knoten_id}", response_model=AblageKnotenAus)
async def knoten(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        return await ablage.knoten(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/pfad", response_model=AblageKnotenAus)
async def pfad(pfad: str = Query(min_length=1, max_length=4000), akteur=Depends(aktuelle_app),
               ablage=Depends(hole_ablage)):
    try:
        return await ablage.pfad_aufloesen(akteur, pfad)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/kinder", response_model=list[AblageKnotenAus])
async def kinder(knoten_id: UUID, ab: int = Query(0, ge=0), anzahl: int = Query(200, ge=1, le=500),
                 akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        return await ablage.kinder(akteur, knoten_id, ab, anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/ordner", response_model=AblageKnotenAus)
async def ordner(eingabe: OrdnerPfadEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        return await ablage.ordner_anlegen(akteur, eingabe.pfad)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/inhalt")
async def inhalt(knoten_id: UUID, request: Request, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        knoten, stand = await ablage.datei_kopf(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None
    return inhalt_antwort(request, gesamt=stand.groesse, inhaltstyp=knoten["inhaltstyp"], dateiname=knoten["name"],
                          etag=stand.etag, strom=lambda start, laenge: ablage.stand_stroemen(stand, start, laenge))


@router.get("/knoten/{knoten_id}/versionen", response_model=list[VersionAus])
async def versionen(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Versionen einer Datei, neueste zuerst. Zurückholen heißt: alten Inhalt lesen und als neue Version schreiben."""
    try:
        return await ablage.versionen(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/versionen/{version_id}/inhalt")
async def version_inhalt(knoten_id: UUID, version_id: UUID, request: Request, akteur=Depends(aktuelle_app),
                         ablage=Depends(hole_ablage)):
    try:
        knoten, stand = await ablage.version_kopf(akteur, knoten_id, version_id)
    except _FEHLER as f:
        raise _fehler(f) from None
    return inhalt_antwort(request, gesamt=stand.groesse, inhaltstyp=knoten["inhaltstyp"], dateiname=knoten["name"],
                          etag=stand.etag, strom=lambda start, laenge: ablage.stand_stroemen(stand, start, laenge))


@router.put("/datei", response_model=AblageKnotenAus)
async def datei_schreiben(request: Request, pfad: str = Query(min_length=1, max_length=4000), akteur=Depends(aktuelle_app),
                          ablage=Depends(hole_ablage), suche=Depends(hole_suche), vorgaenge=Depends(hole_vorgaenge)):
    """Datei anlegen oder neue Version schreiben; der Körper ist der Inhalt (roh, gestreamt). Vorhandene Dateien nur
    mit If-Match (zuletzt gelesener ETag); If-None-Match: * legt nur neu an."""
    try:
        return await _schreiben(request, pfad, akteur, ablage, suche, vorgaenge)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.put("/knoten/{knoten_id}/inhalt", response_model=AblageKnotenAus)
async def inhalt_schreiben(knoten_id: UUID, request: Request, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage),
                           suche=Depends(hole_suche), vorgaenge=Depends(hole_vorgaenge)):
    """Neue Version einer vorhandenen Datei per Kennung; braucht If-Match."""
    try:
        etag, _ = _bedingung(request)
        if not etag:
            raise VorbedingungFehlt("Überschreiben nur mit If-Match (zuletzt gelesener ETag)")
        quelle = strom_aus_anfrage(request)
        knoten, _, _ = await ablage.neue_version(akteur, knoten_id, quelle, EINSTELLUNGEN.max_upload, etag,
                                                 request.headers.get("content-type"))
        indizierung_starten(vorgaenge, suche, ablage.speicher, akteur.benutzer_id, knoten)
        return knoten
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/knoten/{knoten_id}/ort", response_model=AblageKnotenAus)
async def umziehen(knoten_id: UUID, eingabe: UmziehenEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Verschieben und auf Wunsch umbenennen, innerhalb der Schreibrechte; Begleiter ziehen mit (eine Gruppe zieht
    gemeinsam um), ein belegter Name ändert nichts (409)."""
    try:
        return await ablage.umziehen(akteur, knoten_id, eingabe.ordner_id, eingabe.name)
    except UniqueViolation:
        raise HTTPException(status_code=409, detail="Name im Zielordner bereits vergeben") from None
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/knoten/{knoten_id}/loesen", response_model=AblageKnotenAus)
async def begleiter_loesen(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Ein Begleiter wird eine gewöhnliche Datei: er zieht nicht mehr mit seiner Hauptdatei um (die Herkunft bleibt)."""
    try:
        return await ablage.begleiter_loesen(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/begleiter", response_model=list[AblageKnotenAus])
async def begleiter(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Begleitdateien einer Hauptdatei (Transkript, Untertitel, Sprachausgabe ...), nach Rolle."""
    try:
        return await ablage.begleiter(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.put("/knoten/{knoten_id}/begleiter/{rolle}", response_model=AblageKnotenAus)
async def begleiter_schreiben(knoten_id: UUID, rolle: str, request: Request,
                              zusatz: str = Query(min_length=2, max_length=40,
                                                  description="Teil des Namens hinter dem Stamm der Hauptdatei, "
                                                              "etwa .transkript.json, .srt, .sprache.mp3"),
                              akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage), suche=Depends(hole_suche),
                              vorgaenge=Depends(hole_vorgaenge)):
    """Begleiter einer Rolle schreiben; den Namen neben der Hauptdatei vergibt die Kellerwolke. Gibt es ihn schon,
    entsteht eine neue Version (nur mit If-Match); If-None-Match: * legt nur neu an."""
    try:
        etag, nur_neu = _bedingung(request)
        quelle = strom_aus_anfrage(request)
        knoten, _, _ = await ablage.begleiter_schreiben(akteur, knoten_id, rolle, zusatz, quelle, EINSTELLUNGEN.max_upload,
                                                        etag, nur_neu, request.headers.get("content-type"))
        indizierung_starten(vorgaenge, suche, ablage.speicher, akteur.benutzer_id, knoten)
        return knoten
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/knoten/{knoten_id}/begleiter/{rolle}", response_model=AblageKnotenAus)
async def begleiter_anhaengen(knoten_id: UUID, rolle: str, eingabe: AnhaengenEingabe, akteur=Depends(aktuelle_app),
                              ablage=Depends(hole_ablage)):
    """Eine vorhandene Datei der App wird Begleiter dieser Rolle und kommt neben die Hauptdatei."""
    try:
        return await ablage.begleiter_anhaengen(akteur, knoten_id, rolle, eingabe.knoten_id, eingabe.zusatz)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/verweis", response_model=AblageKnotenAus)
async def verweis(eingabe: VerweisEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Verweis anlegen statt einer Kopie: Schreibrecht im Ordner, Leserecht auf das Original. Derselbe Aufruf noch
    einmal liefert den vorhandenen Verweis; ein anderer Eintrag unter dem Namen weist ab (409)."""
    try:
        return await ablage.verweis_anlegen(akteur, eingabe.ziel_id, eingabe.pfad)
    except UniqueViolation:
        raise HTTPException(status_code=409, detail="Name im Ordner bereits vergeben") from None
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/verweise", response_model=list[AblageKnotenAus])
async def verweise(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Lebende Verweise auf eine Datei, soweit die App sie sehen darf."""
    try:
        return await ablage.verweise(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/pruefsumme/{sha256}", response_model=list[AblageKnotenAus])
async def pruefsumme(sha256: str = Path(pattern=r"^[0-9a-f]{64}$"), akteur=Depends(aktuelle_app),
                     ablage=Depends(hole_ablage)):
    """Gibt es diesen Inhalt schon? Dateien, deren aktuelle Version genau diesen sha256 hat, soweit die App sie lesen
    darf (Verweise zählen nicht); leer heißt: nichts Lesbares."""
    return await ablage.pruefsumme(akteur, sha256)


@router.get("/knoten/{knoten_id}/loeschfolgen", response_model=LoeschfolgenAus)
async def loeschfolgen(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Was Löschen mitnähme (Begleiter, Verweise von anderswo), bevor die App löscht."""
    try:
        return await ablage.loeschfolgen(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.delete("/knoten/{knoten_id}", status_code=204)
async def loeschen(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """In den Papierkorb (wiederherstellbar); endgültig löscht nur das Konto. Ein Verweis geht allein; eine Datei
    nimmt ihre Begleiter und alle Verweise darauf mit (vorher zeigt `loeschfolgen`, welche)."""
    try:
        await ablage.loeschen(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/papierkorb", response_model=list[PapierkorbAus])
async def papierkorb(ordner: UUID, ab: int = Query(0, ge=0), anzahl: int = Query(200, ge=1, le=500),
                     akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Was unter einem lesbaren Ordner im Papierkorb liegt, zuletzt gelöschtes zuerst (IMG-13)."""
    try:
        return await ablage.papierkorb(akteur, ordner, ab, anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/papierkorb/{knoten_id}/inhalt")
async def papierkorb_inhalt(knoten_id: UUID, request: Request, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Inhalt einer Datei im Papierkorb (Wurzel oder mitgelöschter Begleiter), nur lesen."""
    try:
        knoten, stand = await ablage.papierkorb_kopf(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None
    return inhalt_antwort(request, gesamt=stand.groesse, inhaltstyp=knoten["inhaltstyp"], dateiname=knoten["name"],
                          etag=stand.etag, strom=lambda start, laenge: ablage.stand_stroemen(stand, start, laenge))


@router.post("/knoten/{knoten_id}/wiederherstellen", response_model=AblageKnotenAus)
async def wiederherstellen(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Aus dem Papierkorb an den alten Ort zurück, Begleiter mit; ein vergebener Name bekommt einen Zusatz."""
    try:
        return await ablage.wiederherstellen(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.patch("/knoten/{knoten_id}/felder", response_model=AblageKnotenAus)
async def felder(knoten_id: UUID, eingabe: FelderEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        return await ablage.felder_setzen(akteur, knoten_id, eingabe.felder)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/herkunft", response_model=list[HerkunftAus])
async def herkunft(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        return await ablage.herkunft(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/knoten/{knoten_id}/herkunft", response_model=list[HerkunftAus])
async def herkunft_setzen(knoten_id: UUID, eingabe: HerkunftEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Diese Datei (knoten_id) entstand aus von_id."""
    try:
        return await ablage.herkunft_setzen(akteur, knoten_id, eingabe.von_id, eingabe.art)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.delete("/knoten/{knoten_id}/herkunft", status_code=204)
async def herkunft_entfernen(knoten_id: UUID, von_id: UUID, art: str = Query(pattern=r"^[a-z][a-z_]{0,39}$"),
                             akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        await ablage.herkunft_entfernen(akteur, knoten_id, von_id, art)
    except _FEHLER as f:
        raise _fehler(f) from None


# --- Alles lesen (KW-3): nur für Apps mit dieser Freigabe ----------------------------------------------------------

@router.get("/wurzel/kinder", response_model=list[AblageKnotenAus])
async def wurzel_kinder(ab: int = Query(0, ge=0), anzahl: int = Query(200, ge=1, le=500), akteur=Depends(aktuelle_app),
                        ablage=Depends(hole_ablage)):
    """Die oberste Ebene des Kontos."""
    try:
        return await ablage.wurzel_kinder(akteur, ab, anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/volltext", response_model=list[VolltextTrefferAus])
async def volltext(eingabe: VolltextEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Dateien und Ordner der ganzen Wolke, deren Name oder Inhalt passt (Suche wie in der Oberfläche)."""
    try:
        return await ablage.volltext(akteur, eingabe.q, eingabe.anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/knoten/{knoten_id}/text", response_model=TextAus)
async def text(knoten_id: UUID, grenze: int = Query(TEXT_VORGABE, ge=1, le=TEXT_GRENZE), akteur=Depends(aktuelle_app),
               ablage=Depends(hole_ablage)):
    """Der Text einer lesbaren Datei (Klartext, Code, PDF, docx), gekürzt auf `grenze` Zeichen."""
    try:
        return await ablage.text(akteur, knoten_id, grenze)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/suche", response_model=list[AblageKnotenAus])
async def suche(eingabe: SucheEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Dateien, deren Felder alle angegebenen Werte enthalten (soweit die App sie sehen darf)."""
    try:
        return await ablage.suchen(akteur, eingabe.felder, eingabe.anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.post("/knoten/{knoten_id}/sperre", response_model=SperreAus)
async def sperren(knoten_id: UUID, eingabe: SperreEingabe, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Bearbeitungssperre setzen oder verlängern; andere Apps schreiben solange nicht (423), lesen bleibt frei."""
    try:
        return await ablage.sperren(akteur, knoten_id, eingabe.dauer_s, eingabe.grund)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.delete("/knoten/{knoten_id}/sperre", status_code=204)
async def entsperren(knoten_id: UUID, akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    try:
        await ablage.entsperren(akteur, knoten_id)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/aenderungen", response_model=AenderungenAus)
async def aenderungen(ordner: UUID, seit: int = Query(0, ge=0), anzahl: int = Query(500, ge=1, le=500),
                      akteur=Depends(aktuelle_app), ablage=Depends(hole_ablage)):
    """Änderungen unter einem Ordner seit einer Journal-Nummer (seit=0: alles, was das Journal noch kennt)."""
    try:
        return await ablage.aenderungen(akteur, ordner, seit, anzahl)
    except _FEHLER as f:
        raise _fehler(f) from None


@router.get("/ereignisse")
async def ereignisse(request: Request, ordner: UUID, seit: int = Query(0, ge=0), akteur=Depends(aktuelle_app),
                     ablage=Depends(hole_ablage), melder=Depends(hole_melder)):
    """Ereignisstrom (text/event-stream): ein Ereignis "aenderungen" je neuem Stand, sonst alle 15 s ein Lebenszeichen."""
    try:
        await ablage.aenderungen(akteur, ordner, seit, 1)          # Recht und Ordner vorab prüfen: Fehler als echter Status
    except _FEHLER as f:
        raise _fehler(f) from None

    async def verbunden() -> bool:
        return not await request.is_disconnected()

    async def strom():
        try:
            async for stand in ablage.ereignisse(akteur, ordner, seit, melder, verbunden):
                if stand is None:
                    yield ": lebt\n\n"
                else:
                    daten = AenderungenAus.model_validate(stand).model_dump_json()
                    yield f"id: {stand['bis']}\nevent: aenderungen\ndata: {daten}\n\n"
        except _FEHLER as f:
            yield f"event: ende\ndata: {str(f)}\n\n"

    return StreamingResponse(strom(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
