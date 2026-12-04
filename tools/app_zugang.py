#!/usr/bin/env python3
"""App-Zugang für ein Konto auf dem Rechner der Kellerwolke anlegen, ohne den Schlüssel anzuzeigen: er geht nur in eine
Datei mit den Rechten 600 (für die Einrichtung einer App, die neben der Kellerwolke läuft). Gibt es den Zugang schon,
bekommt er mit `--erneuern` einen neuen Schlüssel (der alte gilt sofort nicht mehr), sonst bleibt alles.

Mit `--alles-lesen an|aus` schaltet das Werkzeug die Freigabe "Alles lesen" (KW-3) eines Zugangs, ohne den Schlüssel
anzufassen (KW-29): Freigaben zwischen eigenen Apps setzt der Helfer, ohne Passwort. Mit `--datei` legt es den Zugang
dabei an, falls es ihn noch nicht gibt; ohne `--datei` muss er schon bestehen.

    backend/.venv/bin/python tools/app_zugang.py --konto admin --app Vertonung --datei /srv/vertonung/.kellerwolke
    backend/.venv/bin/python tools/app_zugang.py --konto admin --app Klartext --alles-lesen an
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

WURZEL = Path(__file__).resolve().parents[1]


class Zugaenge(Protocol):
    """Was das Werkzeug vom AppZugangDienst braucht (einzige Wahrheit: backend/module/appzugang/dienst.py)."""

    async def liste(self, benutzer_id) -> list[dict]: ...
    async def anlegen(self, benutzer_id, app: str) -> tuple[dict, str]: ...
    async def erneuern(self, benutzer_id, zugang_id) -> str: ...
    async def alles_lesen_setzen(self, benutzer_id, zugang_id, an: bool) -> dict: ...


@dataclass
class Ergebnis:
    code: int
    meldung: str
    schluessel: str | None = None     # nur, wenn er in die Datei gehen soll; nie ausgeben


async def ausfuehren(dienst: Zugaenge, benutzer, konto: str, app: str, *, datei: bool, erneuern: bool,
                     alles_lesen: bool | None) -> Ergebnis:
    """Legt an, erneuert und schaltet "Alles lesen" in dieser Reihenfolge; ohne Datei nur den Schalter eines bestehenden
    Zugangs."""
    vorhanden = next((z for z in await dienst.liste(benutzer) if z["app"].lower() == app.lower()), None)
    schluessel, teile = None, []
    if datei:
        if vorhanden is None:
            vorhanden, schluessel = await dienst.anlegen(benutzer, app)
            teile.append("angelegt")
        elif erneuern:
            schluessel = await dienst.erneuern(benutzer, vorhanden["id"])
            teile.append("erneuert")
        elif alles_lesen is None:
            return Ergebnis(1, f"Zugang {app} gibt es schon für {konto}; mit --erneuern bekommt er einen neuen Schlüssel")
    elif vorhanden is None:
        return Ergebnis(1, f"Zugang {app} gibt es für {konto} nicht; mit --datei wird er angelegt")
    if alles_lesen is not None:
        await dienst.alles_lesen_setzen(benutzer, vorhanden["id"], alles_lesen)
        teile.append(f"darf {'alles lesen' if alles_lesen else 'nur seine Ordner lesen'}")
    return Ergebnis(0, f"Zugang {app} für {konto}: {', '.join(teile)}", schluessel)


def schluessel_ablegen(datei: Path, schluessel: str) -> None:
    alt = os.umask(0o077)
    try:
        datei.write_text(schluessel + "\n", encoding="utf-8")
    finally:
        os.umask(alt)
    os.chmod(datei, 0o600)


async def laufen(konto: str, app: str, datei: Path | None, erneuern: bool, alles_lesen: bool | None) -> int:
    sys.path.insert(0, str(WURZEL / "backend"))
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from app.config import EINSTELLUNGEN
    from module.appzugang.dienst import AppZugangDienst
    from module.speicher.dienst import speicher_aus_einstellungen

    pool = AsyncConnectionPool(EINSTELLUNGEN.dsn, min_size=1, max_size=2, open=False)
    await pool.open()
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT id FROM benutzer WHERE lower(name)=lower(%s) OR lower(kuerzel)=lower(%s)",
                                  (konto, konto))
                zeile = await cur.fetchone()
        if zeile is None:
            raise SystemExit(f"Konto {konto} gibt es nicht")
        dienst = AppZugangDienst(pool, speicher_aus_einstellungen(pool))
        ergebnis = await ausfuehren(dienst, zeile["id"], konto, app, datei=datei is not None, erneuern=erneuern,
                                    alles_lesen=alles_lesen)
    finally:
        await pool.close()
    if ergebnis.schluessel is not None and datei is not None:
        schluessel_ablegen(datei, ergebnis.schluessel)
        ergebnis.meldung += f"; Schlüssel in {datei} (600)"
    print(ergebnis.meldung)
    return ergebnis.code


def argumente(argv: list[str] | None = None) -> argparse.Namespace:
    teiler = argparse.ArgumentParser(description="App-Zugang anlegen (Schlüssel nur in eine Datei) oder Alles lesen schalten")
    teiler.add_argument("--konto", required=True)
    teiler.add_argument("--app", required=True)
    teiler.add_argument("--datei", type=Path, help="Datei für den Schlüssel (600); nötig zum Anlegen und Erneuern")
    teiler.add_argument("--erneuern", action="store_true")
    teiler.add_argument("--alles-lesen", choices=("an", "aus"), help="Freigabe Alles lesen schalten (KW-3)")
    a = teiler.parse_args(argv)
    if a.datei is None and a.alles_lesen is None:
        teiler.error("--datei (anlegen, erneuern) oder --alles-lesen nötig")
    if a.erneuern and a.datei is None:
        teiler.error("--erneuern braucht --datei")
    return a


def main() -> None:
    a = argumente()
    schalter = None if a.alles_lesen is None else a.alles_lesen == "an"
    sys.exit(asyncio.run(laufen(a.konto, a.app, a.datei, a.erneuern, schalter)))


if __name__ == "__main__":
    main()
