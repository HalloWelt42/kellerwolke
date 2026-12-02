---
zweck: "Die eigene Dateiwolke: legt Dateien mit allen Versionen ab, gibt sie über Oberfläche und WebDAV heraus und ist das Konto, mit dem man sich bei allen Apps des Verbunds anmeldet."
geraet: [pi]
abhaengigkeiten: []
daten:
  - "Pi: Datenbank (PostgreSQL in Docker, Volume pgdata des Projekts aus `COMPOSE_PROJECT_NAME` der .env, unter /var/lib/docker auf der Systemplatte)"
  - "Pi: Dateipool Haupt {{umgebung:KELLERWOLKE_OBJEKT_PFAD}} auf der externen Platte (inhaltsadressierte Blöcke aller Konten, große Dateien)"
  - "Pi: Dateipool Schnell {{umgebung:KELLERWOLKE_SCHNELL_PFAD}} auf der SSD (kleine Blöcke, Bilder, JSON, NFO, Untertitel; KW-17)"
  - "Pi: {{wurzel}}/data mit Vorschaubildern, Teilen laufender Uploads und dem Zertifikat (abgeleitet bzw. neu ausstellbar)"
sicherung:
  - "Datenbank: tools/pi/sichern.sh legt gepackte Auszüge `kellerwolke_db_backup_<Zeit>.sql.gz` in {{wurzel}}/sicherungen ab, wöchentlich (cron, Zeile unter Sicherung und Rückspielen) und vor jedem Ausrollen, wenn die jüngste älter als 24 Stunden ist; nie ohne Änderung, höchstens drei Stände. Das Werkzeug Sicherungen holt sie täglich nach ~/Sicherungen/kellerwolke/pi. Ältere Auszüge aus der Zeit davor liegen lose neben dem Ordner {{wurzel}} und werden nicht aufgeräumt"
  - "Dateipool: keine Sicherung (Stand 24.10.2026); fällt die externe Platte aus, sind die Dateien weg"
schluessel_orte:
  - "Pi: {{wurzel}}/.env, Modus 0600: KELLERWOLKE_DB_PASS, KELLERWOLKE_APP_SECRET, KELLERWOLKE_ADMIN_PASSWORT (erstes Konto)"
  - "Pi: `{{wurzel}}/data/zertifikate/kellerwolke-schluessel.pem`, Modus 0600 (Schlüssel des Blattzertifikats)"
  - "Datenbank: Konten, Geräteschlüssel und App-Schlüssel der Apps (angelegt unter Einstellungen, Zugänge; nur einmal sichtbar)"
einrichten: einrichten.sh
stand: af3a0dc
---

# Kellerwolke

## Zweck

Die Kellerwolke ist der Dateispeicher des Hauses und zugleich das Konto für alles: Man meldet sich mit dem
Kellerwolke-Konto bei jeder App des Verbunds an, und jede App bekommt hier ihren App-Schlüssel, mit dem sie Dateien
liest und Ergebnisse als Begleitdateien neben die Quelle legt (etwa Transkripte neben Aufnahmen). Jede Datei gibt es
genau einmal: braucht eine App eine vorhandene Datei, legt sie in ihrem Ordner einen Verweis darauf an (Pfeil am
Symbol, Kennzeichen "Verweis") statt einer Kopie; der Vertrag für Apps steht in `docs/APPS.md`. Dateien liegen mit
allen Versionen im Dateipool, Metadaten in PostgreSQL; die Oberfläche läuft im Browser und als Web-App auf dem iPhone,
WebDAV bindet die Ablage im Finder ein.

Ohne Kellerwolke kann sich niemand bei den Apps anmelden, und die Apps finden ihre Dateien nicht.

Auf dem Pi laufen drei Teile: die Datenbank in Docker, das Backend als Dienst (uvicorn) und vorne ein Caddy in Docker,
der die gebaute Oberfläche ausliefert, `/api` und `/webdav` ans Backend reicht und TLS mit dem Zertifikat der
Hausstelle spricht. Adresse für alle: {{adresse}}. Ohne TLS gibt es nichts mehr: Der frühere Port
ohne TLS leitet nur auf diese Adresse um, das Backend lauscht nur auf dem Pi selbst
(`KELLERWOLKE_BIND=127.0.0.1`), und die Datenbank ist ebenfalls nur dort erreichbar ({{port:datenbank}} an
127.0.0.1). Apps brauchen deshalb die Hausstelle als Zertifikatsstelle (bei Apps mit Appkern
`<KENNUNG>_CA_DATEI`).

Der Dateipool hat zwei Speicherklassen (KW-17): Haupt {{umgebung:KELLERWOLKE_OBJEKT_PFAD}} auf den großen Platten
und Schnell {{umgebung:KELLERWOLKE_SCHNELL_PFAD}} auf der SSD. Je Block steht in der Datenbank, wo er liegt
(`blob.ort`). Die Regel steht an einer Stelle (`backend/app/speicherklassen.py`) und nimmt ihre Werte aus der `.env`:
eine der `KELLERWOLKE_SCHNELL_ENDUNGEN` (Bilder, JSON, NFO, Untertitel) geht auf Schnell, mit
`KELLERWOLKE_SCHNELL_TYP_GRENZE` nur bis zu dieser Größe, größer (etwa ein großes Originalbild) auf Haupt (Vorgabe 0:
gleich wie groß); eine der `KELLERWOLKE_HAUPT_ENDUNGEN` (Videos und Stücke von Videoströmen wie m4s) immer auf Haupt;
sonst entscheidet die Größe: kleiner als `KELLERWOLKE_SCHNELL_GRENZE` (16 MiB) Schnell, alles andere Haupt.
Die verkleinerten Vorschauen der Kellerwolke liegen im Ordner vorschau auf der SSD. Ohne angekündigte Größe beginnt ein Upload auf Schnell und zieht
beim Überschreiten der Grenze nach Haupt um. Auf Schnell bleibt immer `KELLERWOLKE_SCHNELL_RESERVE` frei; darunter
oder ohne Schnell schreibt alles nach Haupt. Lesen sucht am vermerkten Ort, sonst in der anderen Klasse; die Apps
merken davon nichts. Füllstand je Klasse und den Umzug zwischen ihnen zeigt Einstellungen, Speicherorte: ein Block
nach dem anderen kopieren, Prüfsumme der Kopie bestätigen, `blob.ort` umstellen, erst dann die alte Kopie entfernen;
eine Datei nach der anderen, ohne Drossel (wahlweise `KELLERWOLKE_UMZUG_BYTES_PRO_S`,
`KELLERWOLKE_UMZUG_DATEIEN_PRO_S`; 0 heißt ohne), pausierbar, nach einem Neustart geht
er weiter.

## Was sie braucht

- Pi nach [[Grundlage Pi]], dazu dort Python mit `python3-venv` und Node.js mit npm (die Oberfläche wird auf dem Pi
  gebaut) und die externe Platte (Dateipool, siehe [[Grundlage Pi]]).
- Mac nach [[Grundlage Mac]] mit der Hausstelle: von dort kommen Zertifikat und Ausrollen.
- Sonst keine andere App; die Kellerwolke ist die erste im Verbund.

## Neu einrichten

Zwei Wege. Aus der Sicherung: `.env` und ein Auszug der Datenbank kommen zurück, der Dateipool auf der externen
Platte bleibt, wo er ist; dann sind Konten, App-Schlüssel und Geräte wie vorher. Frisch: neue `.env` mit neuen
Geheimnissen, leere Datenbank; danach bekommt jede App einen neuen App-Schlüssel und jedes Gerät koppelt neu.

### 1. Klon und .env auf dem Pi

```
git clone {{repo}} {{wurzel}}
```

Aus der Sicherung: die alte `.env` nach `{{wurzel}}/.env` legen. Frisch: `bash tools/setup-env.sh` schreibt eine `.env`
mit Ports und Projektnamen aus dem Ordner ({{port:backend}} bis {{port:datenbank}}) und zufälligen
Geheimnissen. Dazu die Werte des Hauses aus der privaten Wahrheit, die `handbuch ziel kellerwolke --env` am Mac ausgibt:
Bindung (`KELLERWOLKE_BIND`), Dateipool (`KELLERWOLKE_OBJEKT_PFAD`), Pool nur auf der externen Platte
(`KELLERWOLKE_POOL_MUSS_EXTERN`, nie ersatzweise auf die Systemplatte), Port mit TLS (`KELLERWOLKE_TLS_PORT`) und die
Hauptadresse (`KELLERWOLKE_HAUPTADRESSE`); dazu `KELLERWOLKE_ADMIN_NAME` und `KELLERWOLKE_ADMIN_PASSWORT` für das erste
Konto. Dann `chmod 600 .env`.

Probe: `stat -c %a {{wurzel}}/.env` meldet 600, und `grep -c '^KELLERWOLKE_TLS_PORT=' {{wurzel}}/.env` meldet 1.

### 2. Zertifikat vom Mac

Am Mac im Klon `tools/zertifikat.sh`: stellt aus der Hausstelle das Blattzertifikat für die Adresse und die Namen des
Pi aus und legt es mit der Hausstelle nach `{{wurzel}}/data/zertifikate`. Ziel, Ordner und Namen kommen aus der
privaten Wahrheit (`tools/ziel.sh` fragt `handbuch ziel kellerwolke`).

Probe: `tools/zertifikat.sh --pruefen` endet mit 0 (Zertifikat da und noch mindestens 60 Tage gültig).

### 3. Einrichten auf dem Pi

`./einrichten.sh` im Klon: Python-Umgebung, Oberfläche bauen, Datenbank starten, dann die systemd-Dienste
`kellerwolke-db`, `kellerwolke-backend` und `kellerwolke-web` unter `kellerwolke.target` einrichten und starten
(braucht sudo). Danach startet die Kellerwolke mit dem Pi von selbst und wird nach einem Absturz neu gestartet. Dazu
die regelmäßige Sicherung der Datenbank: die cron-Zeile aus Sicherung und Rückspielen mit `crontab -e` eintragen.

Probe: `curl -s http://127.0.0.1:{{port:backend}}/api/health` meldet `"version": "{{fassung}}"`, und vom Mac meldet
`curl -s --cacert "$(mkcert -CAROOT)/rootCA.pem" {{adresse}}/api/health` dasselbe; auf dem Pi meldet
`crontab -l | grep -c tools/pi/sichern.sh` 1, und `ss -tlnH 'sport = :{{port:datenbank}}'` zeigt nur 127.0.0.1.

### 4. Datenbank aus der Sicherung

Nur auf dem Weg aus der Sicherung, sofort nach Schritt 3 und bevor jemand etwas hochlädt: Backend anhalten, die frisch
angelegten Tabellen leeren, den Auszug einspielen, Backend starten.

```
sudo systemctl stop kellerwolke-backend
docker compose --env-file .env exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "drop schema public cascade; create schema public"'
gunzip -c <auszug>.sql.gz | docker compose --env-file .env exec -T db sh -c 'psql -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
sudo systemctl start kellerwolke-backend
```

Probe: `docker compose --env-file .env exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "select count(*) from knoten"'`
nennt die Zahl der Knoten wie vorher, und die Oberfläche zeigt die Dateien.

### 5. Konto, Geräte und Apps

Im Browser {{adresse}} öffnen und mit dem ersten Konto anmelden (frisch: Name und Passwort aus der `.env`, danach das
Passwort in der Oberfläche ändern). Das iPhone vertraut der Hausstelle (siehe [[Grundlage Mac]]) und koppelt sich mit
einem Code (Einstellungen, Geräte). Jede App bekommt ihren App-Schlüssel unter Einstellungen, Zugänge, wenn sie
eingerichtet wird; der Schlüssel ist nur einmal sichtbar und geht direkt in die Einrichtung der App.

Probe: Anmeldung im Browser gelingt, unter Einstellungen, Zugänge stehen die Apps (frisch: noch keine).

## Sicherung und Rückspielen

Datenbank: `tools/pi/sichern.sh` legt geprüfte, gepackte Auszüge (`pg_dump`) als `kellerwolke_db_backup_<Zeit>.sql.gz`
in `{{wurzel}}/sicherungen` ab, nach der Regel des Hauses:

- einmal je Woche: cron ruft das Skript täglich, eine neue Sicherung entsteht aber erst, wenn die jüngste 7 Tage alt
  ist (`SICHERUNG_ABSTAND_TAGE`);
- vor dem Ausrollen: `tools/ausrollen.sh` ruft `tools/pi/sichern.sh --vor-ausrollen`, eine neue entsteht nur, wenn die
  jüngste älter als 24 Stunden ist (`SICHERUNG_VOR_AUSROLLEN_AB_STUNDEN`);
- nie ohne Änderung: gleicht der Auszug inhaltlich der jüngsten Sicherung, wird er verworfen;
- höchstens 3 Stände (`SICHERUNG_BEHALTEN`): jeder Lauf räumt ältere ab, nur Dateien nach diesem Muster im Ordner.

Die Vorgaben stehen nur in `tools/pi/sichern.sh`; abweichende Werte gehören in die `.env` (etwa
`SICHERUNG_BEHALTEN=5`). In den Ordner gehört nichts anderes: das Werkzeug Sicherungen am Mac holt von dort täglich die
neuesten Auszüge nach `~/Sicherungen/kellerwolke/pi`; den Stand zeigt `~/Sicherungen/LIESMICH.md`. Auszüge aus der
Zeit vor dieser Regel liegen lose neben dem Ordner {{wurzel}} (`kellerwolke_db_backup_*.sql.gz`) und werden nicht
aufgeräumt. Zurückspielen wie in Schritt 4.

cron-Zeile für den Pi, eingetragen mit `crontab -e` als Benutzer der Dienste (Meldungen im Journal unter
`kellerwolke-sicherung`):

```
15 4 * * * {{wurzel}}/tools/pi/sichern.sh 2>&1 | logger -t kellerwolke-sicherung
```

Probe: nach dem ersten Lauf nennt `ls {{wurzel}}/sicherungen` einen Auszug, und `journalctl -t kellerwolke-sicherung`
zeigt die Meldung des Laufs.

Dateipool: keine Sicherung (Stand 24.10.2026). Die Blöcke liegen unter {{umgebung:KELLERWOLKE_OBJEKT_PFAD}} nach ihrer Prüfsumme;
solange Platte und ein Auszug der Datenbank da sind, holt `python3 tools/recovery.py --ausgabe <ordner>` den Dateibaum
jedes Kontos auch ohne laufende App heraus (sucht in Haupt und Schnell aus der `.env`, sonst `--objekte` je Pool). Ohne die Platte sind die Dateien verloren.

Zertifikat und `.env`: das Zertifikat stellt `tools/zertifikat.sh` jederzeit neu aus; die `.env` gehört in die
Sicherung des Pi (siehe [[Grundlage Pi]]).

## Wenn etwas klemmt

- Der Umzug zwischen den Speicherklassen steht auf "Angehalten": die Meldung nennt den Grund (Speicher nicht
  erreichbar, Schnell bis auf die Reserve voll, viele Fehler hintereinander). Ursache beheben, dann Fortsetzen;
  übersprungene Blöcke nennt `journalctl -u kellerwolke-backend | grep kellerwolke.umzug`. Probe:
  `curl -s -H "X-Kellerwolke-Sitzung: <Sitzung eines Admins>" {{adresse}}/api/v1/admin/speicherklassen` nennt beide
  Klassen mit `verfuegbar: true`, und `umzug.offen` ist 0, wenn alles in seiner Klasse liegt.
- Die Kellerwolke startet nicht und meldet den Pool: die externe Platte ist nicht eingehängt. Mit
  `KELLERWOLKE_POOL_MUSS_EXTERN` legt sie den Pool nie ersatzweise auf die Systemplatte; Platte einhängen
  (siehe [[Grundlage Pi]]), dann `sudo systemctl restart kellerwolke-backend`.
- Die Kellerwolke startet nicht und meldet "liegt schon ein Pool ..., aber die Datenbank kennt keinen Speicherort": die
  Datenbank ist leer oder falsch angebunden (etwa ein neues Postgres-Volume). Sie richtet den Speicher dann bewusst nicht
  neu ein; die Datenbank zurückspielen wie in Schritt 4, dann `sudo systemctl restart kellerwolke-backend`.
- Konsistenz prüfen meldet sehr viele verwaiste Blöcke und Aufräumen verweigert (409): die Datenbank passt nicht zum
  Speicher; nicht aufräumen, sondern die Datenbank prüfen bzw. zurückspielen.
- Ein Eintrag zeigt "verwaist": er ist ein Verweis, dessen Original endgültig gelöscht ist oder im Papierkorb liegt.
  Das Original aus dem Papierkorb holen (dann ist der Verweis wieder heil) oder den Verweis entfernen. Löschen eines
  Originals nimmt seine Verweise mit; vorher zeigt die Oberfläche, welche.
- Das Backend ist abgestürzt: systemd startet es neu (`sudo systemctl status kellerwolke-backend`,
  `journalctl -u kellerwolke-backend`).
- Endgültig löschen oder Papierkorb leeren scheint nicht zu wirken: jedes endgültige Löschen steht mit Anzahl der
  Einträge, freien Bytes und Dauer im Protokoll (`journalctl -u kellerwolke-backend | grep kellerwolke.papierkorb`),
  ebenso ein Eintrag, der schon weg war. Großes Leeren dauert; ein Ordner nimmt auch mit, was vorher einzeln
  gelöscht in ihm lag. Wie viel gemeldet wird, steuert `KELLERWOLKE_PROTOKOLL` (Standard INFO).
- Das iPhone meldet ein ungültiges Zertifikat: es vertraut der Hausstelle nicht, oder das Zertifikat ist abgelaufen
  (`tools/zertifikat.sh --pruefen`, dann `tools/zertifikat.sh` und `sudo systemctl restart kellerwolke-web`).
- Ein Code zum Koppeln "gilt nicht": er stammt aus einer anderen Kellerwolke (etwa der Entwicklung am Mac); die Apps
  hängen an {{adresse}}.
- Eine App am Rechner soll nicht mehr angemeldet sein (Rechner weg, verkauft): unter Einstellungen, Geräte den Eintrag
  der Art "App am Rechner" trennen; in der Kellerwolke gilt sein Schlüssel sofort nicht mehr, am Posten des Vorbaus
  nach höchstens einer Minute.
- Die Anmeldung einer App am Rechner meldet "Zu viele falsche Anmeldungen": nach fünf falschen Passwörtern für ein
  Konto nimmt sie fünf Minuten lang keine Anmeldung für dieses Konto an (je Absender und Konto, andere Konten nicht).
- Das Ausrollen bricht am Ende mit "meldet ... statt ..." ab: Adresse oder Port im Ziel (`handbuch ziel kellerwolke`)
  passen nicht zur `.env` auf dem Pi, oder der Dienst `kellerwolke-web` läuft nicht.
