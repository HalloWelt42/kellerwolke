"""tools/app_zugang.py (KW-29): Alles lesen schalten, ohne den Schlüssel anzufassen; Anlegen und Erneuern wie bisher,
der Schlüssel geht nur in die Datei (600). Gegen einen nachgestellten AppZugangDienst, ohne Datenbank."""

from __future__ import annotations

import importlib.util
import stat
import sys
from pathlib import Path

import pytest

_PFAD = Path(__file__).resolve().parents[2] / "tools" / "app_zugang.py"
_spec = importlib.util.spec_from_file_location("app_zugang_werkzeug", _PFAD)
werkzeug = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = werkzeug          # die Datenklassen des Werkzeugs suchen ihr Modul dort
_spec.loader.exec_module(werkzeug)


class ScheinDienst:
    def __init__(self, *apps: str) -> None:
        self.zugaenge = {f"z{i}": {"id": f"z{i}", "app": a, "alles_lesen": False} for i, a in enumerate(apps)}
        self.erneuert: list[str] = []

    async def liste(self, benutzer_id):
        return list(self.zugaenge.values())

    async def anlegen(self, benutzer_id, app):
        z = {"id": f"z{len(self.zugaenge)}", "app": app, "alles_lesen": False}
        self.zugaenge[z["id"]] = z
        return z, f"kw_app_neu_{app}"

    async def erneuern(self, benutzer_id, zugang_id):
        self.erneuert.append(zugang_id)
        return "kw_app_erneuert"

    async def alles_lesen_setzen(self, benutzer_id, zugang_id, an):
        self.zugaenge[zugang_id]["alles_lesen"] = an
        return self.zugaenge[zugang_id]


async def test_alles_lesen_schalten_ohne_schluessel():
    dienst = ScheinDienst("Klartext")
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "klartext", datei=False, erneuern=False, alles_lesen=True)
    assert e.code == 0 and e.schluessel is None and dienst.erneuert == []
    assert dienst.zugaenge["z0"]["alles_lesen"] is True and "darf alles lesen" in e.meldung
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "Klartext", datei=False, erneuern=False, alles_lesen=False)
    assert e.code == 0 and dienst.zugaenge["z0"]["alles_lesen"] is False


async def test_ohne_zugang_und_ohne_datei_kein_anlegen():
    dienst = ScheinDienst()
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "Klartext", datei=False, erneuern=False, alles_lesen=True)
    assert e.code == 1 and dienst.zugaenge == {} and "--datei" in e.meldung


async def test_anlegen_mit_alles_lesen_und_wie_bisher():
    dienst = ScheinDienst()
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "Klartext", datei=True, erneuern=False, alles_lesen=True)
    assert e.code == 0 and e.schluessel == "kw_app_neu_Klartext" and dienst.zugaenge["z0"]["alles_lesen"] is True
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "Klartext", datei=True, erneuern=False, alles_lesen=None)
    assert e.code == 1 and e.schluessel is None, "vorhanden ohne --erneuern bleibt alles"
    e = await werkzeug.ausfuehren(dienst, 1, "admin", "Klartext", datei=True, erneuern=True, alles_lesen=None)
    assert e.code == 0 and e.schluessel == "kw_app_erneuert" and dienst.erneuert == ["z0"]


def test_schluessel_nur_in_datei_mit_600(tmp_path: Path):
    datei = tmp_path / "schluessel"
    werkzeug.schluessel_ablegen(datei, "kw_app_x")
    assert datei.read_text() == "kw_app_x\n" and stat.S_IMODE(datei.stat().st_mode) == 0o600


def test_argumente():
    a = werkzeug.argumente(["--konto", "admin", "--app", "Klartext", "--alles-lesen", "an"])
    assert a.datei is None and a.alles_lesen == "an"
    for falsch in (["--konto", "a", "--app", "b"], ["--konto", "a", "--app", "b", "--erneuern", "--alles-lesen", "an"],
                   ["--konto", "a", "--app", "b", "--alles-lesen", "ja"]):
        with pytest.raises(SystemExit):
            werkzeug.argumente(falsch)
