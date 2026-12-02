export interface Benutzer {
  id: string;
  name: string;
  kuerzel?: string | null;
  rolle: string;
  aktiv: boolean;
}

export type Knotentyp = "ordner" | "datei" | "extern" | "verweis";

export interface Knoten {
  id: string;
  besitzer_id: string;
  parent_id: string | null;
  name: string;
  typ: Knotentyp;
  etag: string | null;
  geloescht: boolean;
  erstellt_am: string;
  geaendert_am: string;
  // Größe der aktuellen Version in Bytes; bei Ordnern/Externen null.
  groesse?: number | null;
  // Anzahl nicht gelöschter Kinder (für den Ordner-Zähler).
  kinder_anzahl?: number | null;
  // Vom Nutzer als Favorit markiert.
  favorit?: boolean;
  // Mit mindestens einer anderen Person geteilt (Kennzeichen in der Liste).
  geteilt?: boolean;
  // Name des Eigentümers (nur in der Geteilt-Liste gesetzt).
  besitzer_name?: string | null;
  // Bild, Audio oder Video (vom Server bestimmt), sonst null.
  medienart?: Medienart | null;
  // Nur in Suchergebnissen: Ordnerkette über dem Treffer und ob der Name traf (sonst der Inhalt).
  ort?: string[] | null;
  im_namen?: boolean | null;
  // Begleitdateien: ein Begleiter nennt Hauptdatei und Rolle, eine Hauptdatei die Zahl ihrer Begleiter. Im Papierkorb
  // zählt begleiter_anzahl die mitgelöschten, haupt_name nennt bei einem allein gelöschten Begleiter seine Hauptdatei.
  haupt_id?: string | null;
  rolle?: string | null;
  begleiter_app?: string | null; // App, die den Begleiter angelegt hat
  begleiter_anzahl?: number;
  haupt_name?: string | null;
  // Verweise (KW-10): ein Verweis nennt sein Original (Größe, ETag und Medienart sind dessen); verwaist heißt, das
  // Original fehlt oder liegt im Papierkorb. Eine Datei zählt die lebenden Verweise darauf (im Papierkorb: die mit ihr
  // gelöschten). Regeln in knoten.ts.
  ziel_id?: string | null;
  ziel_name?: string | null;
  verwaist?: boolean;
  verweis_anzahl?: number;
  verweis_app?: string | null; // App, die den Verweis angelegt hat
  sha256?: string | null; // Prüfsumme des Inhalts der aktuellen Version
  speicher?: string[] | null; // Speicher der Blöcke (KW-21); null bei Ordnern und Externen
}

// Was das Löschen mitnähme (Folgenvorschau): ein Begleiter oder ein Verweis von anderswo, mit Ordnerpfad.
export interface Folge {
  id: string;
  name: string;
  art: "begleiter" | "verweis";
  ort: string;
  parent_id: string | null;
  rolle: string | null;
  zu_id: string;
  zu_name: string;
}

// Ein Verweis auf eine Datei (Detail des Originals).
export interface VerweisEintrag {
  id: string;
  name: string;
  parent_id: string | null;
  ort: string;
  app: string | null;
  erstellt_am: string;
}

// Was eine App mit einer Datei kann (Dateimenü, Abschnitt "Mit Apps").
export interface AppAktion {
  zugang_id: string;
  app: string;
  kennung: string;
  titel: string;
  symbol: string;
  art: "hintergrund" | "oeffnen";
  erreichbar: boolean;
  knoten_id: string; // die Datei, für die die Anfrage gilt (bei einem Begleiter seine Hauptdatei)
  erneut: boolean;
}

export type AnfrageZustand = "wartet" | "laeuft" | "fertig" | "fehler" | "abgebrochen";

// Eine Anfrage an eine App: App X, Aktion A, Datei D.
export interface Anfrage {
  id: string;
  app: string;
  zugang_id: string;
  aktion: string;
  titel: string;
  symbol: string;
  art: "hintergrund" | "oeffnen";
  knoten_id: string;
  knoten_name: string;
  von: string;
  zustand: AnfrageZustand;
  fortschritt: number | null;
  meldung: string | null;
  ergebnis_id: string | null;
  ergebnis_name: string | null;
  erstellt_am: string;
  geaendert_am: string;
  erreichbar: boolean;
}

export type Medienart = "bild" | "audio" | "video";

export interface Pfadteil {
  id: string | null;
  name: string;
}

export interface Konto {
  id: string;
  name: string;
}

export interface Freigabe {
  ziel_benutzer_id: string;
  ziel_name: string;
  rechte: string;
}

export interface SpeicherStatus {
  benutzt: number;
  quota: number | null;
  gesamt?: number | null;
  frei?: number | null;
  ort?: string | null;
  verfuegbar?: boolean;
  speicher?: SpeicherArt[];  // die eingerichteten Speicher (KW-21)
}

/** Ein Speicher, wie die Oberfläche ihn zeigt (KW-21): Klasse, Name (SSD, HDD) und Art der Platte */
export interface SpeicherArt {
  klasse: string;
  name: string;
  medium: "ssd" | "hdd";
}

export interface Verschiebung {
  status: string; // leer | läuft | fertig | fehler
  kopiert: number;
  gesamt: number;
  ziel: string | null;
  fehler: string | null;
}

// Speicherklassen des Objekt-Pools (KW-17): Haupt (große Platten) und Schnell (SSD).
export interface Speicherklasse {
  klasse: "haupt" | "schnell";
  pfad: string;
  verfuegbar: boolean;
  bloecke: number;
  bytes: number;
  gesamt: number | null;
  frei: number | null;
  reserve: number | null;
}

export interface KlassenUmzug {
  zustand: "ruht" | "laeuft" | "pausiert" | "fertig" | "angehalten";
  erledigt: number;
  bytes: number;
  offen: number;
  offen_bytes: number;
  fehler: number;
  meldung: string | null;
  letzter_fehler: string | null;
  gestartet_am: string | null;
  beendet_am: string | null;
  bytes_pro_s: number;
  dateien_pro_s: number;
  restzeit_s: number | null;
}

export interface Speicherklassen {
  klassen: Speicherklasse[];
  grenze: number;
  endungen: string[];             // bis typ_grenze auf Schnell
  typ_grenze: number | null;      // null: gleich wie groß (KW-19)
  haupt_endungen: string[];       // immer auf Haupt
  umzug: KlassenUmzug;
}

export interface BlobRef {
  besitzer_id: string;
  hash: string;
  groesse: number;
}

export interface PoolPruefung {
  verwaist: number;
  verwaist_bytes: number;
  fehlend: number;
  fehlend_liste: BlobRef[];
  beschaedigt: number;
  beschaedigt_liste: BlobRef[];
  geprueft: number;
}

export interface PoolAufraeumen {
  entfernt: number;
  bytes: number;
}

export interface Version {
  id: string;
  groesse: number;
  inhalt_hash: string;
  sha256: string;
  erstellt_am: string;
}

export interface AuthStatus {
  angemeldet: boolean;
  benutzer?: Benutzer | null;
}

export interface ExternEintrag {
  name: string;
  ist_ordner: boolean;
  groesse: number;
  geaendert_am: string | null;
}

export interface Vorgang {
  id: string;
  art: string; // z.B. "indizierung"
  titel: string;
  status: string; // läuft | fertig | fehler | abgebrochen
  erledigt: number;
  gesamt: number; // 0 = unbestimmt
  fehler?: string | null;
}

// --- Zugänge für eigene Apps ----------------------------------------------------
export type Recht = "lesen" | "schreiben";

export interface AppRecht {
  knoten_id: string;
  pfad: string;
  recht: Recht;
}

export interface AppZugang {
  id: string;
  app: string;
  aktiv: boolean;
  alles_lesen: boolean; // darf jede Datei des Kontos lesen (KW-3)
  erstellt_am: string;
  zuletzt_genutzt: string | null;
  rechte: AppRecht[];
}

export interface AppZugangNeu {
  zugang: AppZugang;
  schluessel: string;
}

// Gekoppelte Geräte (Einstellungen, Geräte; Anmeldung mit Code, eine App am Rechner mit Passwort)
export type KoppelArt = "webapp" | "browser";
export type GeraeteArt = KoppelArt | "app";

export interface Geraet {
  id: string;
  name: string;
  art: GeraeteArt;
  gekoppelt_am: string;
  zuletzt_am: string | null;
  zuletzt_adresse: string | null;
  app: string | null; // gekoppelt für eine eigene App: gilt nur dort zur Anmeldung, nicht für die Dateien
  dieses: boolean;
}

export type KopplungStand = "wartet" | "gekoppelt" | "abgelaufen";

export interface Kopplung {
  id: string;
  code: string | null;
  ablauf: string;
  stand: KopplungStand;
  geraet: Geraet | null;
}
