"""Leitet aus den Quellen in frontend/public den Symbolsatz der Kellerwolke ab (KW-28).

Quellen (Entwurf "Dateiwolke", Herkunft 00_Private/Entwürfe/App-Symbole/Kellerwolke 2026-12-04):
  app-symbol.svg               Grund und Motiv randlos (Startbildschirm, installierte App)
  app-symbol-maskierbar.svg    dasselbe, Motiv in der sicheren Zone (purpose maskable)
  symbol-frei.svg              das App-Symbol freigestellt, für die Marke in der App (lib/Logo.svelte) und die
                               Symbolauswahl von Favoriten
  favicon.svg                  flaches Tab-Symbol, randlos auf 64er-Raster
  favicon-16.svg               dasselbe pixelgenau auf das 16er-Raster gezeichnet
Erzeugt in ZIEL:
  favicon.ico (16, 32, 48), favicon-16.png, favicon-32.png   Tab, 16 aus favicon-16.svg
  favicon-192.png, symbol-192.png, symbol-512.png            aus app-symbol.svg (purpose any)
  symbol-maskable-192.png, symbol-maskable-512.png           aus app-symbol-maskierbar.svg (purpose maskable)
  symbol-frei-512.png                                        aus symbol-frei.svg, durchsichtig, mittig auf Quadrat
  apple-touch-icon.png                                       180, aus app-symbol.svg, ohne Durchsichtigkeit

Die Ergebnisse liegen im Repo; neu erzeugen nur, wenn sich eine Quelle ändert (braucht cairosvg und Pillow):

    /opt/homebrew/bin/python3.13 tools/symbole_erzeugen.py
"""

from __future__ import annotations

import io
from pathlib import Path

import cairosvg
from PIL import Image

ZIEL = Path(__file__).resolve().parents[1] / "frontend" / "public"


def rastern(svg: bytes, breite: int, hoehe: int | None = None) -> Image.Image:
    png = cairosvg.svg2png(bytestring=svg, output_width=breite, output_height=hoehe or breite)
    return Image.open(io.BytesIO(png)).convert("RGBA")


def quadratisch(svg: bytes, groesse: int) -> Image.Image:
    """Freigestelltes Bild in seinem Seitenverhältnis mittig auf eine durchsichtige quadratische Fläche."""
    probe = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=svg)))   # natürliche Größe aus width und height
    massstab = groesse / max(probe.size)
    bild = rastern(svg, round(probe.width * massstab), round(probe.height * massstab))
    flaeche = Image.new("RGBA", (groesse, groesse), (0, 0, 0, 0))
    flaeche.alpha_composite(bild, ((groesse - bild.width) // 2, (groesse - bild.height) // 2))
    return flaeche


def speichern(bild: Image.Image, name: str) -> None:
    bild.save(ZIEL / name, optimize=True)


def main() -> None:
    lies = lambda name: (ZIEL / name).read_bytes()  # noqa: E731
    symbol, maskierbar, tab, tab16 = lies("app-symbol.svg"), lies("app-symbol-maskierbar.svg"), lies("favicon.svg"), lies("favicon-16.svg")

    ico = [rastern(tab, 48), rastern(tab, 32), rastern(tab16, 16)]
    ico[0].save(ZIEL / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)], append_images=ico[1:])
    speichern(ico[1], "favicon-32.png")
    speichern(ico[2], "favicon-16.png")
    speichern(rastern(symbol, 192).convert("RGB"), "favicon-192.png")
    for groesse in (192, 512):
        speichern(rastern(symbol, groesse).convert("RGB"), f"symbol-{groesse}.png")
        speichern(rastern(maskierbar, groesse).convert("RGB"), f"symbol-maskable-{groesse}.png")
    speichern(quadratisch(lies("symbol-frei.svg"), 512), "symbol-frei-512.png")
    speichern(rastern(symbol, 180).convert("RGB"), "apple-touch-icon.png")   # iOS füllt Durchsichtiges sonst schwarz
    print(f"Symbolsatz erzeugt in {ZIEL}")


if __name__ == "__main__":
    main()
