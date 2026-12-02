"""Speicherklassen Haupt und Schnell (KW-17): Wahl beim Schreiben, Lesen am vermerkten oder am anderen Ort, Umzug
mit bestätigter Kopie und Anzeige für den Admin."""

import asyncio
import hashlib
import io

import httpx
import pytest

from app.adapters.postgres_metadata import PostgresMetadataRepository
from app.main import app_bauen
from app.speicherklassen import HAUPT, SCHNELL, Klassenregel
from module.auth.dienst import AuthDienst
from module.speicher.dienst import SpeicherDienst
from module.speicher.umzug import KlassenUmzug
from module.suche.dienst import SuchDienst
from module.vorgaenge.dienst import VorgangRegistry
from tests.hilfen import markierter_blobstore

REGEL = Klassenregel(grenze=1000, endungen=frozenset({"json", "jpg", "nfo"}), haupt_endungen=frozenset({"mkv", "mp4"}))


class Strom:
    """Quelle ohne bekannte Länge (wie der Körper einer Anfrage ohne Content-Length)."""

    def __init__(self, daten: bytes, stueck: int = 300) -> None:
        self._d, self._stueck = io.BytesIO(daten), stueck

    def read(self, n=-1):
        return self._d.read(min(n, self._stueck) if n and n > 0 else self._stueck)


@pytest.fixture
async def benutzer_id(pool):
    async with pool.connection() as conn:
        return (await PostgresMetadataRepository(conn).benutzer_anlegen("familie"))["id"]


def _dienst(pool, tmp_path, mit_schnell=True):
    schnell = markierter_blobstore(tmp_path / "schnell") if mit_schnell else None
    return SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"), schnell, REGEL, reserve=0)


@pytest.fixture
def dienst(pool, tmp_path):
    return _dienst(pool, tmp_path)


async def _ort(pool, benutzer_id, daten):
    async with pool.connection() as conn:
        b = await PostgresMetadataRepository(conn).blob_holen(benutzer_id, hashlib.sha256(daten).hexdigest())
    return b["ort"]


def _liegt(tmp_path, klasse, benutzer_id, daten) -> bool:
    h = hashlib.sha256(daten).hexdigest()
    return (tmp_path / klasse / str(benutzer_id) / h[:2] / h).exists()


def test_regel():
    assert REGEL.klasse("a.bin", 10) == SCHNELL
    assert REGEL.klasse("a.bin", 1000) == HAUPT
    assert REGEL.klasse("plakat.JPG", 10**9) == SCHNELL
    assert REGEL.klasse("a.bin", None) == SCHNELL  # unbekannt: beginnt auf Schnell, weicht beim Schreiben aus
    assert REGEL.klasse("probe.MKV", 10) == HAUPT  # Videos immer auf Haupt, auch kleine
    assert "mkv" in REGEL.haupt_endungen_regex()
    assert "jpg" in REGEL.endungen_regex() and Klassenregel(1, frozenset()).endungen_regex() is None


async def test_klein_auf_schnell_gross_auf_haupt(dienst, pool, tmp_path, benutzer_id):
    klein, gross = b"k" * 999, b"g" * 1000
    for name, daten in (("klein.bin", klein), ("gross.bin", gross)):
        knoten = await dienst.datei_hochladen(benutzer_id, None, name, daten)
        assert await dienst.datei_lesen(benutzer_id, knoten["id"]) == daten
    assert await _ort(pool, benutzer_id, klein) == SCHNELL and _liegt(tmp_path, SCHNELL, benutzer_id, klein)
    assert await _ort(pool, benutzer_id, gross) == HAUPT and _liegt(tmp_path, HAUPT, benutzer_id, gross)
    assert not _liegt(tmp_path, HAUPT, benutzer_id, klein) and not _liegt(tmp_path, SCHNELL, benutzer_id, gross)


async def test_ohne_laenge_weicht_beim_schreiben_auf_haupt_aus(dienst, pool, tmp_path, benutzer_id):
    daten = bytes(range(256)) * 20  # 5120 Bytes, kommt in Stücken zu 300
    knoten, _, groesse = await dienst.datei_hochladen_strom(benutzer_id, None, "film.bin", Strom(daten))
    assert groesse == len(daten)
    assert await _ort(pool, benutzer_id, daten) == HAUPT
    assert _liegt(tmp_path, HAUPT, benutzer_id, daten) and not _liegt(tmp_path, SCHNELL, benutzer_id, daten)
    assert not [p for p in (tmp_path / SCHNELL / str(benutzer_id)).rglob("*") if p.is_file()]  # kein Rest
    assert await dienst.datei_lesen(benutzer_id, knoten["id"]) == daten


async def test_angekuendigte_laenge_entscheidet(dienst, pool, benutzer_id):
    daten = b"x" * 5000
    await dienst.datei_hochladen_strom(benutzer_id, None, "a.bin", Strom(daten), groesse=len(daten))
    assert await _ort(pool, benutzer_id, daten) == HAUPT


async def test_bild_und_json_immer_schnell(dienst, pool, benutzer_id):
    bild, werk = b"b" * 5000, b"{" * 3000
    await dienst.datei_hochladen_strom(benutzer_id, None, "plakat.jpg", Strom(bild))
    await dienst.datei_hochladen(benutzer_id, None, "werk.json", werk)
    assert await _ort(pool, benutzer_id, bild) == SCHNELL
    assert await _ort(pool, benutzer_id, werk) == SCHNELL


def test_regel_mit_typ_grenze():
    """KW-19: Bilder und Begleitdateien nur bis zur eigenen Grenze auf Schnell, große Originale auf Haupt."""
    regel = Klassenregel(grenze=1000, endungen=frozenset({"jpg"}), haupt_endungen=frozenset({"flac"}), typ_grenze=4000)
    assert regel.klasse("plakat.jpg", 3999) == SCHNELL and regel.klasse("original.jpg", 4000) == HAUPT
    assert regel.klasse("plakat.jpg", None) == SCHNELL and regel.wachs_grenze("plakat.jpg") == 4000
    assert regel.klasse("lied.flac", 10) == HAUPT and regel.wachs_grenze("a.bin") == 1000
    assert REGEL.wachs_grenze("plakat.jpg") is None             # ohne typ_grenze wie bisher: gleich wie groß


async def test_grosses_bild_weicht_beim_schreiben_auf_haupt_aus(pool, tmp_path, benutzer_id):
    regel = Klassenregel(grenze=1000, endungen=frozenset({"jpg"}), typ_grenze=4000)
    dienst = SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"), markierter_blobstore(tmp_path / "schnell"), regel, reserve=0)
    klein, gross = b"k" * 3000, b"g" * 6000
    await dienst.datei_hochladen_strom(benutzer_id, None, "klein.jpg", Strom(klein))
    knoten, _, _ = await dienst.datei_hochladen_strom(benutzer_id, None, "original.jpg", Strom(gross))
    assert await _ort(pool, benutzer_id, klein) == SCHNELL
    assert await _ort(pool, benutzer_id, gross) == HAUPT and not _liegt(tmp_path, SCHNELL, benutzer_id, gross)
    assert await dienst.datei_lesen(benutzer_id, knoten["id"]) == gross


async def test_umzug_bringt_grosses_bild_nach_haupt(pool, tmp_path, benutzer_id):
    """KW-19: der Bestand von vorher (Bilder gleich wie groß auf Schnell) zieht nach der neuen Regel um."""
    alt = SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"), markierter_blobstore(tmp_path / "schnell"), REGEL, reserve=0)
    gross, klein = b"O" * 6000, b"v" * 3000
    await alt.datei_hochladen(benutzer_id, None, "original.jpg", gross)
    await alt.datei_hochladen(benutzer_id, None, "vorschau.jpg", klein)
    assert await _ort(pool, benutzer_id, gross) == SCHNELL
    regel = Klassenregel(grenze=1000, endungen=frozenset({"jpg"}), typ_grenze=4000)
    dienst = SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"), markierter_blobstore(tmp_path / "schnell"), regel, reserve=0)
    umzug = KlassenUmzug(pool, dienst.blobstore, 10**9, 1000, 60, 1_000_000)
    await umzug.starten()
    await asyncio.wait_for(umzug._aufgabe, 30)
    assert umzug.ausgabe()["erledigt"] == 1
    assert await _ort(pool, benutzer_id, gross) == HAUPT and await _ort(pool, benutzer_id, klein) == SCHNELL


async def test_gleicher_inhalt_bleibt_in_seiner_klasse(dienst, pool, tmp_path, benutzer_id):
    daten = b"z" * 5000
    await dienst.datei_hochladen(benutzer_id, None, "gross.bin", daten)  # Haupt
    await dienst.datei_hochladen(benutzer_id, None, "kopie.json", daten)  # nach Regel Schnell, liegt aber schon
    assert await _ort(pool, benutzer_id, daten) == HAUPT
    assert not _liegt(tmp_path, SCHNELL, benutzer_id, daten)


async def test_lesen_findet_den_block_am_anderen_ort(dienst, pool, tmp_path, benutzer_id):
    daten = b"verlegt" * 10
    knoten = await dienst.datei_hochladen(benutzer_id, None, "a.txt", daten)  # Schnell
    async with pool.connection() as conn:
        await conn.execute("UPDATE blob SET ort='haupt'")  # Vermerk zeigt falsch
    assert await dienst.datei_lesen(benutzer_id, knoten["id"]) == daten
    stand = await dienst.eigene_datei(benutzer_id, knoten["id"])
    assert str(await dienst.stand_pfad(stand)).startswith(str(tmp_path / SCHNELL))


async def test_ohne_schnell_alles_auf_haupt(pool, tmp_path, benutzer_id):
    dienst = _dienst(pool, tmp_path, mit_schnell=False)
    await dienst.datei_hochladen(benutzer_id, None, "a.json", b"{}")
    assert await _ort(pool, benutzer_id, b"{}") == HAUPT


async def test_umzug_bringt_bestand_in_seine_klasse(pool, tmp_path, benutzer_id):
    # Bestand wie heute: alles auf Haupt (Dienst ohne Schnell), danach kommt Schnell dazu.
    alt = _dienst(pool, tmp_path, mit_schnell=False)
    kleine = [f"klein-{i}".encode() * 10 for i in range(5)]
    gross, bild = b"G" * 5000, b"B" * 5000
    knoten = [await alt.datei_hochladen(benutzer_id, None, f"k{i}.bin", d) for i, d in enumerate(kleine)]
    knoten.append(await alt.datei_hochladen(benutzer_id, None, "film.mkv", gross))
    knoten.append(await alt.datei_hochladen(benutzer_id, None, "plakat.jpg", bild))

    dienst = _dienst(pool, tmp_path)
    umzug = KlassenUmzug(pool, dienst.blobstore, 10**9, 1000, 60, 1_000_000)
    await umzug.starten()
    await asyncio.wait_for(umzug._aufgabe, 30)
    stand = umzug.ausgabe()
    assert stand["zustand"] == "fertig" and stand["erledigt"] == 6 and stand["fehler"] == 0, stand
    for d in kleine + [bild]:
        assert await _ort(pool, benutzer_id, d) == SCHNELL
        assert _liegt(tmp_path, SCHNELL, benutzer_id, d) and not _liegt(tmp_path, HAUPT, benutzer_id, d)
    assert await _ort(pool, benutzer_id, gross) == HAUPT
    for k, d in zip(knoten, kleine + [gross, bild]):
        assert await dienst.datei_lesen(benutzer_id, k["id"]) == d
    bericht = await dienst.pool_pruefen(tief=True)
    assert (len(bericht["fehlend"]), len(bericht["verwaist"]), len(bericht["beschaedigt"])) == (0, 0, 0)
    async with pool.connection() as conn:
        assert await PostgresMetadataRepository(conn).umzug_wunsch() is None


async def test_umzug_entfernt_nichts_bei_falscher_quelle(pool, tmp_path, benutzer_id):
    alt = _dienst(pool, tmp_path, mit_schnell=False)
    daten = b"heil" * 10
    await alt.datei_hochladen(benutzer_id, None, "a.txt", daten)
    h = hashlib.sha256(daten).hexdigest()
    quelle = tmp_path / HAUPT / str(benutzer_id) / h[:2] / h
    quelle.write_bytes(b"kaputt")  # Bitfäule: Inhalt passt nicht mehr zum Hash
    dienst = _dienst(pool, tmp_path)
    umzug = KlassenUmzug(pool, dienst.blobstore, 10**9, 1000, 60, 1_000_000)
    await umzug.starten()
    await asyncio.wait_for(umzug._aufgabe, 30)
    assert umzug.ausgabe()["fehler"] == 1
    assert quelle.read_bytes() == b"kaputt"  # Quelle unberührt
    assert await _ort(pool, benutzer_id, daten) == HAUPT
    assert not _liegt(tmp_path, SCHNELL, benutzer_id, daten)


async def test_umzug_pausieren_und_fortsetzen(pool, tmp_path, benutzer_id):
    alt = _dienst(pool, tmp_path, mit_schnell=False)
    for i in range(4):
        await alt.datei_hochladen(benutzer_id, None, f"{i}.txt", f"inhalt {i}".encode())
    dienst = _dienst(pool, tmp_path)
    umzug = KlassenUmzug(pool, dienst.blobstore, 10**9, 2, 60, 1_000_000)  # zwei Dateien je Sekunde
    await umzug.starten()
    await asyncio.sleep(0.1)
    await umzug.pausieren()
    assert umzug.ausgabe()["zustand"] == "pausiert" and umzug.ausgabe()["offen"] >= 1
    async with pool.connection() as conn:
        assert await PostgresMetadataRepository(conn).umzug_wunsch() == "pausiert"
    nach_neustart = KlassenUmzug(pool, dienst.blobstore, 10**9, 1000, 60, 1_000_000)
    await nach_neustart.beim_start()
    assert nach_neustart.ausgabe()["zustand"] == "pausiert"
    await nach_neustart.starten()
    await asyncio.wait_for(nach_neustart._aufgabe, 30)
    assert nach_neustart.ausgabe()["zustand"] == "fertig"


async def test_admin_sieht_fuellstand_und_steuert_umzug(pool, tmp_path):
    app = app_bauen()
    app.state.pool = pool
    app.state.auth = AuthDienst(pool)
    app.state.speicher = _dienst(pool, tmp_path)
    app.state.umzug = KlassenUmzug(pool, app.state.speicher.blobstore, 10**9, 1000, 60, 1_000_000)
    app.state.suche = SuchDienst(pool)
    app.state.vorgaenge = VorgangRegistry()
    await app.state.auth.benutzer_anlegen("chef", "geheim", rolle="admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        token = (await client.post("/api/v1/auth/login", json={"kennung": "chef", "passwort": "geheim"})).json()["token"]
        kopf = {"X-Kellerwolke-Sitzung": token}
        a = await client.post("/api/v1/dateien/upload", headers=kopf, files={"datei": ("a.nfo", b"<nfo/>")})
        assert a.status_code == 200, a.text
        r = (await client.get("/api/v1/admin/speicherklassen", headers=kopf)).json()
        klassen = {k["klasse"]: k for k in r["klassen"]}
        assert klassen["schnell"]["bloecke"] == 1 and klassen["haupt"]["bloecke"] == 0
        assert klassen["schnell"]["verfuegbar"] and klassen["schnell"]["frei"] > 0
        assert r["grenze"] == 1000 and "nfo" in r["endungen"] and r["umzug"]["zustand"] == "ruht"
        assert r["umzug"]["offen"] == 0  # das Hochgeladene liegt schon richtig
        r = await client.post("/api/v1/admin/speicherklassen/umzug", headers=kopf, json={"aktion": "starten"})
        assert r.status_code == 200
        await asyncio.wait_for(app.state.umzug._aufgabe, 30)
        assert app.state.umzug.ausgabe()["zustand"] == "fertig"


async def test_schnell_weg_oder_voll_schreibt_nach_haupt(pool, tmp_path, benutzer_id):
    dienst = _dienst(pool, tmp_path)
    (tmp_path / SCHNELL / ".kellerwolke_pool").unlink()  # Schnell-Platte fehlt
    await dienst.datei_hochladen(benutzer_id, None, "a.txt", b"eins")
    assert await _ort(pool, benutzer_id, b"eins") == HAUPT
    voll = SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"), markierter_blobstore(tmp_path / "s2"),
                          REGEL, reserve=10**18)
    await voll.datei_hochladen(benutzer_id, None, "b.txt", b"zwei")
    assert await _ort(pool, benutzer_id, b"zwei") == HAUPT


async def test_umzug_bringt_kleines_video_nach_haupt(pool, tmp_path, benutzer_id):
    ohne_video_regel = SpeicherDienst(pool, markierter_blobstore(tmp_path / "haupt"),
                                      markierter_blobstore(tmp_path / "schnell"),
                                      Klassenregel(grenze=1000, endungen=frozenset()), reserve=0)
    video = b"V" * 100
    await ohne_video_regel.datei_hochladen(benutzer_id, None, "probe.mp4", video)  # nach alter Regel Schnell
    assert await _ort(pool, benutzer_id, video) == SCHNELL
    dienst = _dienst(pool, tmp_path)
    umzug = KlassenUmzug(pool, dienst.blobstore, 0, 0, 60, 1_000_000)  # ohne Drossel
    await umzug.starten()
    await asyncio.wait_for(umzug._aufgabe, 30)
    assert umzug.ausgabe()["zustand"] == "fertig"
    assert await _ort(pool, benutzer_id, video) == HAUPT and _liegt(tmp_path, HAUPT, benutzer_id, video)
    assert not _liegt(tmp_path, SCHNELL, benutzer_id, video)


async def test_haenger_wird_wiederholt_und_sonst_503(dienst, pool, benutzer_id, monkeypatch):
    """KW-16: hakt das Laufwerk kurz (EAGAIN beim Umbenennen), klappt es beim nächsten Versuch; bleibt es, meldet
    die Kellerwolke "nicht verfügbar" (503) statt eines Fehlers."""
    import errno
    import os as os_mod

    from app.adapters import filesystem_blobstore as fsmod
    from app.ports import SpeicherNichtVerfuegbar

    monkeypatch.setattr(fsmod, "WIEDERHOLEN_PAUSEN", (0.01, 0.01))
    echt = os_mod.replace
    fehlschlaege = {"n": 1}

    def hakend(a, b):
        if fehlschlaege["n"] > 0:
            fehlschlaege["n"] -= 1
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return echt(a, b)

    monkeypatch.setattr(fsmod.os, "replace", hakend)
    knoten = await dienst.datei_hochladen(benutzer_id, None, "a.txt", b"einmal gehakt")
    assert await dienst.datei_lesen(benutzer_id, knoten["id"]) == b"einmal gehakt"

    fehlschlaege["n"] = 99
    with pytest.raises(SpeicherNichtVerfuegbar):
        await dienst.datei_hochladen(benutzer_id, None, "b.txt", b"haengt weiter")


async def test_alte_zwischendateien_werden_aufgeraeumt(dienst, tmp_path, benutzer_id):
    import os as os_mod
    import time as time_mod

    ordner = tmp_path / HAUPT / str(benutzer_id)
    ordner.mkdir(parents=True, exist_ok=True)
    alt, frisch = ordner / "tmp3kivifms", ordner / ".kw-schreibt-laeuft"
    alt.write_bytes(b"")
    frisch.write_bytes(b"x")
    vor_zwei_tagen = time_mod.time() - 2 * 86400
    os_mod.utime(alt, (vor_zwei_tagen, vor_zwei_tagen))
    assert await dienst.zwischendateien_aufraeumen() == 1
    assert not alt.exists() and frisch.exists()
    # Konsistenz-Aufräumen lässt die laufende Zwischendatei ebenfalls liegen
    await dienst.pool_aufraeumen()
    assert frisch.exists()


async def test_datei_nennt_ihren_speicher(dienst, pool, tmp_path, benutzer_id):
    """KW-21: jede Datei nennt, auf welchem Speicher ihre Blöcke liegen; ein Verweis den seines Originals."""
    from app.adapters.postgres_metadata import PostgresMetadataRepository
    klein = await dienst.datei_hochladen(benutzer_id, None, "klein.txt", b"k" * 10)
    gross = await dienst.datei_hochladen(benutzer_id, None, "gross.bin", b"g" * 5000)
    async with pool.connection() as conn:
        liste = {k["name"]: k for k in await PostgresMetadataRepository(conn).kinder(benutzer_id, None)}
    assert liste["klein.txt"]["speicher"] == [SCHNELL] and liste["gross.bin"]["speicher"] == [HAUPT]
    assert klein["id"] and gross["id"]


def test_beschreibungen_nur_eingerichtete_speicher():
    from types import SimpleNamespace
    from app.speicherklassen import beschreibungen
    e = SimpleNamespace(haupt_name="HDD", haupt_medium="hdd", schnell_name="SSD", schnell_medium="SSD", schnell_pfad="/ssd")
    assert [(b.klasse, b.name, b.medium) for b in beschreibungen(e)] == [(HAUPT, "HDD", "hdd"), (SCHNELL, "SSD", "ssd")]
    assert [b.klasse for b in beschreibungen(SimpleNamespace(**{**vars(e), "schnell_pfad": ""}))] == [HAUPT]
