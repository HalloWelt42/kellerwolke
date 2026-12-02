"""Speicherklassen des Objekt-Pools (KW-17): wohin ein Block gehört, an genau einer Stelle.

Haupt sind die großen Platten (heute das NAS), Schnell ist ein zweiter Pool auf der SSD. Viele kleine Zugriffe
(Plakate, werk.json, NFO, Untertitel) sollen die Platten nicht belasten; große Dateien gehören auf Haupt. Die Regel
kennt nur Name und Größe, keine App: die Apps schreiben und lesen wie bisher.

Auf Wunsch bleibt Schnell für Kleines (KW-19, aus KINO-198; Nutzer: "separat verkleinerte Bildausschnitte im
schnellen Speicher, große originale Bilder nur im langsamen HDD"): mit `typ_grenze` gehen auch Bilder und
Begleitdateien nur bis zu dieser Größe auf Schnell, ein großes Original auf Haupt; die verkleinerten Vorschauen der
Kellerwolke liegen ohnehin auf der SSD (Ordner vorschau). Vorgabe ist ohne Grenze (siehe config).
"""

from __future__ import annotations

from dataclasses import dataclass

HAUPT = "haupt"
SCHNELL = "schnell"
KLASSEN = (HAUPT, SCHNELL)


MEDIEN = ("ssd", "hdd")


@dataclass(frozen=True)
class Speicherbeschreibung:
    """Ein Speicher, wie die Oberfläche ihn zeigt (KW-21): Klasse, Name und Art der Platte. Heute zwei; weitere SSDs
    kommen später als weitere Einträge dazu (in Planung), die Anzeige nimmt, was hier steht."""

    klasse: str
    name: str
    medium: str


def beschreibungen(e) -> list[Speicherbeschreibung]:
    """Die eingerichteten Speicher; Schnell nur, wenn ein Pfad dafür gesetzt ist."""
    def art(m: str) -> str:
        return m.lower() if m.lower() in MEDIEN else "hdd"
    aus = [Speicherbeschreibung(HAUPT, e.haupt_name, art(e.haupt_medium))]
    if e.schnell_pfad:
        aus.append(Speicherbeschreibung(SCHNELL, e.schnell_name, art(e.schnell_medium)))
    return aus


def andere(klasse: str) -> str:
    return SCHNELL if klasse == HAUPT else HAUPT


def endung(name: str | None) -> str:
    return name.rsplit(".", 1)[-1].lower() if name and "." in name else ""


@dataclass(frozen=True)
class Klassenregel:
    """Eine der endungen: Schnell bis typ_grenze (None: gleich wie groß), darüber Haupt. Eine der haupt_endungen
    (Videos, Musik): Haupt, auch klein. Sonst nach Größe: kleiner als grenze Schnell, alles andere Haupt."""

    grenze: int
    endungen: frozenset[str]
    haupt_endungen: frozenset[str] = frozenset()
    typ_grenze: int | None = None

    @classmethod
    def aus_einstellungen(cls, e) -> "Klassenregel":
        return cls(grenze=e.schnell_grenze, endungen=frozenset(e.schnell_endungen.lower().split()),
                   haupt_endungen=frozenset(e.haupt_endungen.lower().split()), typ_grenze=e.schnell_typ_grenze or None)

    def nach_typ(self, name: str | None) -> bool:
        """Gehört wegen seiner Art auf Schnell, gleich wie groß."""
        return endung(name) in self.endungen

    def nach_typ_haupt(self, name: str | None) -> bool:
        """Gehört wegen seiner Art auf Haupt, gleich wie klein (Videos)."""
        return not self.nach_typ(name) and endung(name) in self.haupt_endungen

    def klasse(self, name: str | None, groesse: int | None) -> str:
        """Ziel eines neuen Blocks. Ohne bekannte Größe beginnt er auf Schnell; wer beim Schreiben über die Grenze
        wächst, weicht auf Haupt aus (siehe KlassenBlobStore)."""
        if self.nach_typ(name):
            return SCHNELL if groesse is None or self.typ_grenze is None or groesse < self.typ_grenze else HAUPT
        if self.nach_typ_haupt(name):
            return HAUPT
        if groesse is None or groesse < self.grenze:
            return SCHNELL
        return HAUPT

    def wachs_grenze(self, name: str | None) -> int | None:
        """Ab so vielen Bytes weicht ein Block ohne bekannte Größe beim Schreiben von Schnell auf Haupt aus; None: nie
        (eine Schnell-Endung ohne typ_grenze)."""
        return self.typ_grenze if self.nach_typ(name) else self.grenze

    @staticmethod
    def _regex(endungen) -> str | None:
        teile = sorted(e for e in endungen if e.isalnum())
        return r"\.(" + "|".join(teile) + r")$" if teile else None

    def endungen_regex(self) -> str | None:
        """Für die Datenbank: passt auf Namen mit einer der Schnell-Endungen (Groß und klein egal); None ohne."""
        return self._regex(self.endungen)

    def haupt_endungen_regex(self) -> str | None:
        """Für die Datenbank: passt auf Namen mit einer der Haupt-Endungen; None ohne."""
        return self._regex(self.haupt_endungen - self.endungen)
