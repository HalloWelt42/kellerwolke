"""Anmeldung einer App am Rechner (KW-26): Name und Passwort ergeben einen Geräteschlüssel der Art app, immer an eine
App gebunden. Falsches Passwort, ohne App, gesperrtes Konto, Bremse, die Prüfung des Postens im Appkern, Trennen,
Abmelden und die Prüfregel des Schemas für vorhandene Geräte."""

import asyncio

import psycopg
import pytest

from app import db as dbmod
from module.geraete.dienst import ARTEN, Bremse, ZuVieleVersuche
from tests.test_geraete import _anmelden, _gekoppelt, umgebung  # noqa: F401 (Fixture)

POSTEN_APP = "Vorbau Pi"


async def _app_anmelden(client, kennung="chef", passwort="geheim", name="Klartext auf MacBook", fuer_app=POSTEN_APP):
    rumpf = {"kennung": kennung, "passwort": passwort, "name": name}
    if fuer_app is not None:
        rumpf["fuer_app"] = fuer_app
    return await client.post("/api/v1/geraete/anmelden", json=rumpf)


async def _posten_prueft(client, schluessel: str, app: str = POSTEN_APP) -> dict | None:
    """Wie der Posten des Appkerns (appkern/posten/kellerwolke.py, _sitzung_fragen): Status mit dem Schlüssel im Kopf,
    gilt nur, wenn die Anmeldung für genau seine App ausgestellt ist."""
    r = await client.get("/api/v1/auth/status", headers={"X-Kellerwolke-Sitzung": schluessel})
    assert r.status_code == 200
    daten = r.json()
    if not daten.get("angemeldet") or not daten.get("benutzer") or (daten.get("app") or "").lower() != app.lower():
        return None
    return daten["benutzer"]


async def _geraete(client, h) -> list[dict]:
    return (await client.get("/api/v1/geraete", headers=h)).json()


async def test_anmelden_ergibt_schluessel_der_art_app(umgebung):
    client, app = umgebung
    r = await _app_anmelden(client, kennung="CHEF")                       # Name ohne Rücksicht auf Groß und Klein
    assert r.status_code == 201, r.text
    antwort = r.json()
    assert antwort["schluessel"].startswith("kw_geraet_")
    assert antwort["benutzer"]["name"] == "chef" and antwort["benutzer"]["rolle"]
    g = antwort["geraet"]
    assert (g["name"], g["art"], g["app"], g["dieses"]) == ("Klartext auf MacBook", "app", POSTEN_APP, True)
    schluessel = antwort["schluessel"]
    # Der Posten lässt ihn durch; für eine andere App gilt er nicht.
    assert (await _posten_prueft(client, schluessel))["name"] == "chef"
    assert await _posten_prueft(client, schluessel, "Andere App") is None
    # Er ist eine Anmeldung an der App, kein Zugang zu den Dateien des Kontos.
    hs = {"X-Kellerwolke-Sitzung": schluessel}
    assert (await client.get("/api/v1/dateien", headers=hs)).status_code == 403
    assert (await client.get("/api/v1/geraete", headers=hs)).status_code == 403
    # Unter Einstellungen, Geräte steht er wie jedes gekoppelte Gerät.
    liste = await _geraete(client, await _anmelden(client))
    assert [(x["name"], x["art"], x["app"]) for x in liste] == [("Klartext auf MacBook", "app", POSTEN_APP)]


async def test_falsches_passwort_und_unbekanntes_konto(umgebung):
    client, app = umgebung
    for kennung, passwort in (("chef", "falsch"), ("niemand", "geheim"), ("chef", "")):
        r = await _app_anmelden(client, kennung=kennung, passwort=passwort)
        assert r.status_code == 401 and r.json()["detail"] == "Anmeldung fehlgeschlagen"
    assert await _geraete(client, await _anmelden(client)) == []


async def test_ohne_oder_mit_ungueltiger_app(umgebung):
    client, app = umgebung
    for fuer_app in (None, "", "   ", "a/b", ".versteckt", "x" * 61):
        assert (await _app_anmelden(client, fuer_app=fuer_app)).status_code == 422, fuer_app
    for name in ("", "  ", "x" * 61):
        assert (await _app_anmelden(client, name=name)).status_code == 422, name
    assert (await client.post("/api/v1/geraete/anmelden", json={"kennung": "chef", "fuer_app": POSTEN_APP,
                                                                "name": "Mac"})).status_code == 422
    # Lesbare Meldung zum Feld, ohne die Eingabe (das Passwort) zurückzugeben.
    assert (await _app_anmelden(client, fuer_app=None)).json() == {"detail": "App: fehlt"}
    # Name und Passwort so lang wie beim Anlegen eines Kontos; überlange Namen landen nie in der Bremse.
    assert (await _app_anmelden(client, kennung="x" * 256)).status_code == 422
    assert (await _app_anmelden(client, passwort="x" * 1025)).status_code == 422
    assert app.state.geraete.passwort_bremse._fehler == {}
    assert await _geraete(client, await _anmelden(client)) == []
    # Mit Code koppelt keine App am Rechner: die Art gibt es nur über die Anmeldung.
    k = (await client.post("/api/v1/geraete/kopplung", headers=await _anmelden(client))).json()
    r = await client.post("/api/v1/geraete/koppeln", json={"code": k["code"], "name": "Mac", "art": "app"})
    assert r.status_code == 422


async def test_gesperrtes_konto(umgebung):
    client, app = umgebung
    schluessel = (await _app_anmelden(client)).json()["schluessel"]
    chef = next(b for b in await app.state.auth.liste_benutzer() if b["name"] == "chef")
    await app.state.auth.benutzer_aktualisieren(chef["id"], aktiv=False)
    r = await _app_anmelden(client)
    assert r.status_code == 401 and r.json()["detail"] == "Anmeldung fehlgeschlagen"   # wie ein falsches Passwort
    assert await _posten_prueft(client, schluessel) is None                            # der alte Schlüssel trägt nicht
    await app.state.auth.benutzer_aktualisieren(chef["id"], aktiv=True)
    assert (await _posten_prueft(client, schluessel))["name"] == "chef"                 # entsperrt gilt er wieder


async def test_bremse_nach_falschen_passwoertern(umgebung):
    client, app = umgebung
    for _ in range(Bremse.VERSUCHE):
        assert (await _app_anmelden(client, passwort="falsch")).status_code == 401
    r = await _app_anmelden(client, kennung="Chef")                     # auch das richtige Passwort wartet
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert "Anmeldungen" in r.json()["detail"]
    # Je Absender und Konto: ein anderes Konto vom selben Absender meldet sich weiter an.
    assert (await _app_anmelden(client, kennung="gast", passwort="geheim2")).status_code == 201
    # Getrennte Bremsen: falsche Passwörter sperren das Koppeln mit Code nicht.
    k = (await client.post("/api/v1/geraete/kopplung", headers=await _anmelden(client))).json()
    assert (await client.post("/api/v1/geraete/koppeln",
                              json={"code": k["code"], "name": "Telefon", "art": "webapp"})).status_code == 201
    app.state.geraete.passwort_bremse._gesperrt.clear()
    assert (await _app_anmelden(client)).status_code == 201


async def test_bremse_zaehlt_gleichzeitige_versuche(umgebung):
    """Die Prüfung des Passworts dauert; viele gleichzeitige Versuche kommen trotzdem nicht an der Bremse vorbei."""
    client, app = umgebung
    antworten = await asyncio.gather(*[_app_anmelden(client, passwort="falsch") for _ in range(4 * Bremse.VERSUCHE)])
    codes = [r.status_code for r in antworten]
    assert codes.count(401) == Bremse.VERSUCHE and codes.count(429) == 3 * Bremse.VERSUCHE
    assert (await _app_anmelden(client)).status_code == 429


async def test_erfolg_setzt_die_fehlversuche_zurueck(umgebung):
    client, app = umgebung
    for _ in range(Bremse.VERSUCHE - 1):
        assert (await _app_anmelden(client, passwort="falsch")).status_code == 401
    assert (await _app_anmelden(client)).status_code == 201
    for _ in range(Bremse.VERSUCHE - 1):
        assert (await _app_anmelden(client, passwort="falsch")).status_code == 401
    assert (await _app_anmelden(client)).status_code == 201
    # Der fünfte Versuch war richtig: keine Sperre bleibt zurück.
    assert app.state.geraete.passwort_bremse._gesperrt == {}


async def test_trennen_und_abmelden_machen_den_schluessel_ungueltig(umgebung):
    client, app = umgebung
    h = await _anmelden(client)
    eins = (await _app_anmelden(client, name="Klartext auf MacBook")).json()
    zwei = (await _app_anmelden(client, name="Klartext auf iMac")).json()
    assert len(await _geraete(client, h)) == 2
    # Trennen unter Einstellungen, Geräte: sofort ungültig, das andere bleibt.
    assert (await client.delete(f"/api/v1/geraete/{eins['geraet']['id']}", headers=h)).status_code == 204
    assert await _posten_prueft(client, eins["schluessel"]) is None
    assert (await _posten_prueft(client, zwei["schluessel"]))["name"] == "chef"
    # Abmelden in der App mit dem Schlüssel trennt das Gerät ebenso.
    assert (await client.post("/api/v1/auth/logout",
                              headers={"X-Kellerwolke-Sitzung": zwei["schluessel"]})).status_code == 204
    assert await _posten_prueft(client, zwei["schluessel"]) is None
    assert await _geraete(client, h) == []


async def test_pruefregel_laesst_app_zu_und_behaelt_vorhandene_geraete(umgebung):
    """Bestand vor KW-26: die alte Prüfregel kennt nur webapp und browser. Das Schema ersetzt sie ohne Verlust, ein
    zweiter Lauf ändert nichts mehr, Unbekanntes bleibt verboten."""
    client, app = umgebung
    h = await _anmelden(client)
    _, vorher, hgeraet = await _gekoppelt(client, h)
    async with app.state.pool.connection() as conn:
        await conn.execute("ALTER TABLE geraet DROP CONSTRAINT geraet_art_check")
        await conn.execute("ALTER TABLE geraet ADD CONSTRAINT geraet_art_check CHECK (art IN ('webapp', 'browser'))")
    async with app.state.pool.connection() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            async with conn.transaction():
                await conn.execute("UPDATE geraet SET art='app' WHERE id=%s", (vorher["geraet"]["id"],))
        for _ in range(2):
            await dbmod.schema_aus_ordner_anwenden(conn, dbmod.SCHEMA_DIR)
        async with conn.cursor() as cur:
            await cur.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                              "WHERE conrelid='geraet'::regclass AND conname='geraet_art_check'")
            (regel,) = await cur.fetchone()
        assert all(f"'{art}'" in regel for art in ARTEN)
        with pytest.raises(psycopg.errors.CheckViolation):
            async with conn.transaction():
                await conn.execute("UPDATE geraet SET art='toaster' WHERE id=%s", (vorher["geraet"]["id"],))
    nachher = await _geraete(client, h)
    assert [(g["id"], g["name"], g["art"]) for g in nachher] == [(vorher["geraet"]["id"], "Telefon", "webapp")]
    assert (await client.get("/api/v1/dateien", headers=hgeraet)).status_code == 200    # das Telefon arbeitet weiter
    assert (await _app_anmelden(client)).status_code == 201


def test_bremse_bleibt_begrenzt(monkeypatch):
    """Viele verschiedene Namen lassen die Bremse nicht wachsen; das jüngste Merkmal bleibt gezählt."""
    monkeypatch.setattr(Bremse, "HOECHSTENS", 3)
    bremse = Bremse("zu viele")
    for i in range(10):
        bremse.fehlschlag(f"adresse\x00name{i}")
    assert len(bremse._fehler) == 3 and "adresse\x00name9" in bremse._fehler
    for _ in range(Bremse.VERSUCHE):
        bremse.fehlschlag("adresse\x00chef")
    with pytest.raises(ZuVieleVersuche):
        bremse.pruefen("adresse\x00chef")
    assert "adresse\x00chef" not in bremse._fehler and len(bremse._gesperrt) == 1
