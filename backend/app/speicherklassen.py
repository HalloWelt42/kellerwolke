"""Speicherklassen des Objekt-Pools (KW-17): wohin ein Block gehört, an genau einer Stelle.

Haupt sind die großen Platten (heute das NAS), Schnell ist ein zweiter Pool auf der SSD. Viele kleine Zugriffe
(Plakate, werk.json, NFO, Untertitel) sollen die Platten nicht belasten; große Dateien gehören auf Haupt. Die Regel
kennt nur Name und Größe, keine App: die Apps schreiben und lesen wie bisher.
"""

from __future__ import annotations

from dataclasses import dataclass

HAUPT = "haupt"
SCHNELL = "schnell"
KLASSEN = (HAUPT, SCHNELL)


def andere(klasse: str) -> str:
    return SCHNELL if klasse == HAUPT else HAUPT


def endung(name: str | None) -> str:
    return name.rsplit(".", 1)[-1].lower() if name and "." in name else ""


@dataclass(frozen=True)
class Klassenregel:
    """Kleiner als grenze oder eine der Endungen: Schnell. Alles andere: Haupt."""

    grenze: int
    endungen: frozenset[str]

    @classmethod
    def aus_einstellungen(cls, e) -> "Klassenregel":
        return cls(grenze=e.schnell_grenze, endungen=frozenset(e.schnell_endungen.lower().split()))

    def nach_typ(self, name: str | None) -> bool:
        """Gehört wegen seiner Art auf Schnell, gleich wie groß."""
        return endung(name) in self.endungen

    def klasse(self, name: str | None, groesse: int | None) -> str:
        """Ziel eines neuen Blocks. Ohne bekannte Größe beginnt er auf Schnell; wer beim Schreiben über die Grenze
        wächst, weicht auf Haupt aus (siehe KlassenBlobStore)."""
        if self.nach_typ(name):
            return SCHNELL
        if groesse is None or groesse < self.grenze:
            return SCHNELL
        return HAUPT

    def endungen_regex(self) -> str | None:
        """Für die Datenbank: passt auf Namen mit einer der Endungen (Groß und klein egal); None ohne Endungen."""
        teile = sorted(e for e in self.endungen if e.isalnum())
        return r"\.(" + "|".join(teile) + r")$" if teile else None
