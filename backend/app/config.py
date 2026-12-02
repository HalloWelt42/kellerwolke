"""Zentrale Konfiguration. Liest .env mit der Rangfolge: Umgebung > .env > Standard."""

import os
from dataclasses import dataclass
from pathlib import Path

WURZEL = Path(__file__).resolve().parents[2]
ENVDATEI = WURZEL / ".env"


def _lade_dotenv():
    if not ENVDATEI.exists():
        return
    for zeile in ENVDATEI.read_text(encoding="utf-8").splitlines():
        z = zeile.strip()
        if not z or z.startswith("#") or "=" not in z:
            continue
        schluessel, _, wert = z.partition("=")
        wert = wert.strip().strip('"').strip("'")
        os.environ.setdefault(schluessel.strip(), wert)


_lade_dotenv()


def _text(schluessel, standard=""):
    return os.environ.get(schluessel, standard)


def _zahl(schluessel, standard):
    try:
        return int(os.environ.get(schluessel, "") or standard)
    except ValueError:
        return standard


def _bool(schluessel, standard=False):
    wert = os.environ.get(schluessel)
    if wert is None or wert == "":
        return standard
    return wert.strip().lower() in ("1", "true", "ja", "yes", "on")


@dataclass(frozen=True)
class Einstellungen:
    bind: str = _text("KELLERWOLKE_BIND", "127.0.0.1")
    backend_port: int = _zahl("KELLERWOLKE_BACKEND_PORT", 8460)
    frontend_port: int = _zahl("KELLERWOLKE_FRONTEND_PORT", 5200)
    db_host: str = _text("KELLERWOLKE_DB_HOST", "127.0.0.1")
    db_port: int = _zahl("KELLERWOLKE_DB_PORT", 5460)
    db_name: str = _text("KELLERWOLKE_DB_NAME", "kellerwolke")
    db_user: str = _text("KELLERWOLKE_DB_USER", "kellerwolke")
    db_pass: str = _text("KELLERWOLKE_DB_PASS", "kellerwolke")
    objekt_pfad: str = _text("KELLERWOLKE_OBJEKT_PFAD", str(WURZEL / "data" / "objects"))
    app_secret: str = _text("KELLERWOLKE_APP_SECRET", "entwicklung-unsicher")
    admin_name: str = _text("KELLERWOLKE_ADMIN_NAME", "")
    admin_passwort: str = _text("KELLERWOLKE_ADMIN_PASSWORT", "")
    max_upload: int = _zahl("KELLERWOLKE_MAX_UPLOAD", 2_000_000_000)
    # ZIP wird im Speicher gebaut; Gesamtgroesse deckeln (Schutz vor OOM/DoS,
    # gerade auf dem Pi). Bei Bedarf hochsetzen.
    # Grosszuegig: das Archiv wird gestroemt, liegt also nicht mehr im Speicher.
    # Die Grenze ist nur noch eine Richtlinie gegen versehentlich riesige
    # Auswahlen - einstellbar ueber KELLERWOLKE_MAX_ZIP.
    max_zip: int = _zahl("KELLERWOLKE_MAX_ZIP", 50_000_000_000)
    # Blob-Ein-/Ausgabe laeuft in begrenzt vielen Threads, damit eine haengende
    # Platte den Event-Loop (und die ganze App) nie einfriert. io_timeout ist das
    # Grund-Zeitlimit (Sekunden) fuer kleine Operationen; bei put/get kommt
    # groesse / io_min_durchsatz hinzu, damit legitime grosse Transfers nicht
    # abgebrochen werden, ein echter Haenger aber irgendwann als nicht verfuegbar
    # zurueckkommt.
    io_threads: int = _zahl("KELLERWOLKE_IO_THREADS", 8)
    io_timeout: int = _zahl("KELLERWOLKE_IO_TIMEOUT", 60)
    io_min_durchsatz: int = _zahl("KELLERWOLKE_IO_MIN_DURCHSATZ", 1_000_000)
    # Muss der Objekt-Pool auf einer EIGENEN Platte liegen (Pi mit externem
    # Laufwerk)? Dann wird er beim Erststart NICHT eingerichtet, solange sein
    # Pfad noch auf der Systemplatte liegt (Mount fehlt) - schuetzt davor, den
    # Pool still auf die Root-Platte zu saeen. Auf dem Entwickler-Mac aus.
    pool_muss_extern: bool = _bool("KELLERWOLKE_POOL_MUSS_EXTERN", False)
    # So lange bleiben Einträge im Änderungs-Journal; wer länger nicht gefragt hat, bekommt "luecke" und liest neu.
    journal_tage: int = _zahl("KELLERWOLKE_JOURNAL_TAGE", 90)
    # Stufe der eigenen Meldungen (DEBUG, INFO, WARNING, ERROR); INFO protokolliert etwa jedes endgültige Löschen.
    protokoll_stufe: str = _text("KELLERWOLKE_PROTOKOLL", "INFO")
    # Abgelegte Vorschau- und Vollbilder (abgeleitet, jederzeit neu erzeugbar) und wie viele gleichzeitig entstehen.
    vorschau_pfad: str = _text("KELLERWOLKE_VORSCHAU_PFAD", str(WURZEL / "data" / "vorschau"))
    vorschau_gleichzeitig: int = _zahl("KELLERWOLKE_VORSCHAU_GLEICHZEITIG", 2)
    # Teile fortsetzbarer Uploads bis zum letzten Stück, und wie lange ein ruhender Upload liegen bleibt.
    teile_pfad: str = _text("KELLERWOLKE_TEILE_PFAD", str(WURZEL / "data" / "teile"))
    teile_tage: int = _zahl("KELLERWOLKE_TEILE_TAGE", 7)
    # ffmpeg für Standbilder aus Videos; leer heißt: im Suchpfad suchen, fehlt es, gibt es nur das Film-Symbol.
    ffmpeg: str = _text("KELLERWOLKE_FFMPEG", "")
    # Speicherklassen (KW-17): Haupt ist der Objekt-Pool oben (große Platten), Schnell ein zweiter Pool auf der SSD.
    # Leer heißt: keine Schnell-Klasse, alles liegt auf Haupt. Die Regel, was auf Schnell gehört, steht in
    # app/speicherklassen.py und nimmt ihre Werte von hier.
    schnell_pfad: str = _text("KELLERWOLKE_SCHNELL_PFAD", "")
    # Wie die Klassen heißen und auf welcher Art Platte sie liegen (KW-21; Nutzer: "in kellerwolke muss der
    # Speicherunterschied SSD HDD erkennbar sein"); Art ssd oder hdd bestimmt das Symbol an jeder Datei.
    haupt_name: str = _text("KELLERWOLKE_HAUPT_NAME", "HDD")
    haupt_medium: str = _text("KELLERWOLKE_HAUPT_MEDIUM", "hdd")
    schnell_name: str = _text("KELLERWOLKE_SCHNELL_NAME", "SSD")
    schnell_medium: str = _text("KELLERWOLKE_SCHNELL_MEDIUM", "ssd")
    # Kleiner als das (Bytes) geht auf Schnell.
    schnell_grenze: int = _zahl("KELLERWOLKE_SCHNELL_GRENZE", 16 * 1024 * 1024)
    # Dateien mit einer der Schnell-Endungen (Bilder, JSON, NFO, Untertitel) gehen bis zu dieser Größe auf Schnell,
    # größere (Originale) auf Haupt (KW-19); 0 heißt: gleich wie groß (Vorgabe, Nutzer 02.12.2026: "wir kümmern uns nur
    # erstmal um die Daten der Kinosaal-Anwendung"; eine Grenze träfe die Bilder aller Apps).
    schnell_typ_grenze: int = _zahl("KELLERWOLKE_SCHNELL_TYP_GRENZE", 0)
    schnell_endungen: str = _text(
        "KELLERWOLKE_SCHNELL_ENDUNGEN",
        "jpg jpeg png webp gif avif heic heif bmp tif tiff svg ico json nfo srt vtt ass ssa sub idx sup",
    )
    # Dateien mit diesen Endungen bleiben immer auf Haupt, auch kleine (Videos, Nutzer 29.11.2026; dazu die Stücke von
    # Videoströmen, m4s, KW-19: die vorbereitete Wiedergabe des Kinosaals lag mit 5,3 GB auf der SSD).
    haupt_endungen: str = _text("KELLERWOLKE_HAUPT_ENDUNGEN", "mp4 mkv avi webm m4v mov ts m2ts mpg mpeg wmv flv m4s")
    # So viel bleibt auf der Schnell-Platte immer frei; darunter schreibt alles nach Haupt und der Umzug hält an.
    schnell_reserve: int = _zahl("KELLERWOLKE_SCHNELL_RESERVE", 50_000_000_000)
    # Drossel des Umzugs zwischen den Klassen: höchstens so viele Bytes und Dateien je Sekunde, eine nach der anderen;
    # 0 heißt ohne Drossel (Vorgabe, Nutzer 29.11.2026: "möchte net ewig warten").
    umzug_bytes_pro_s: int = _zahl("KELLERWOLKE_UMZUG_BYTES_PRO_S", 0)
    umzug_dateien_pro_s: int = _zahl("KELLERWOLKE_UMZUG_DATEIEN_PRO_S", 0)

    @property
    def dsn(self) -> str:
        return (
            f"host={self.db_host} port={self.db_port} dbname={self.db_name} "
            f"user={self.db_user} password={self.db_pass}"
        )


EINSTELLUNGEN = Einstellungen()


def version() -> str:
    datei = WURZEL / "VERSION"
    return datei.read_text(encoding="utf-8").strip() if datei.exists() else "0.0.0"
