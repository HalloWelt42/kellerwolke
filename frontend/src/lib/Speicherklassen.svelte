<script lang="ts">
  // Speicherklassen (KW-17): Füllstand von Haupt und Schnell, dazu der Umzug zwischen ihnen.
  import { onMount } from "svelte";
  import * as api from "./api";
  import type { Speicherklasse, Speicherklassen } from "./types";
  import { groesseText, zeitText } from "./format";
  import { ladeSpeicher, zustand } from "./zustand.svelte";

  let stand = $state<Speicherklassen | null>(null);
  let fehler = $state("");
  let sendet = $state(false);
  let timer: ReturnType<typeof setTimeout> | null = null;

  // Name und Art je Speicher vom Server (KW-21: SSD und HDD statt Schnell und Haupt; später weitere SSDs)
  const SYMBOL: Record<string, string> = { ssd: "fa-microchip", hdd: "fa-hard-drive" };
  const NAMEN = $derived<Record<string, { name: string; symbol: string }>>(
    Object.fromEntries((zustand.speicher?.speicher ?? []).map((s) => [s.klasse, { name: s.name, symbol: SYMBOL[s.medium] ?? SYMBOL.hdd }])),
  );
  const name = (klasse: string, sonst: string) => NAMEN[klasse]?.name ?? sonst;

  const umzug = $derived(stand?.umzug ?? null);
  const hatSchnell = $derived(!!stand?.klassen.some((k) => k.klasse === "schnell"));
  const umzugProzent = $derived(
    umzug && umzug.erledigt + umzug.offen > 0
      ? Math.round((umzug.erledigt / (umzug.erledigt + umzug.offen)) * 100)
      : 0,
  );
  const drossel = $derived.by(() => {
    if (!umzug) return "";
    const teile = [
      umzug.bytes_pro_s ? `${groesseText(umzug.bytes_pro_s)}/s` : "",
      umzug.dateien_pro_s ? `${umzug.dateien_pro_s} Dateien/s` : "",
    ].filter(Boolean);
    return teile.length ? `Gedrosselt auf ${teile.join(" und ")}.` : "Ohne Drossel, eine Datei nach der anderen.";
  });
  const ZUSTAND: Record<string, string> = {
    ruht: "Bereit",
    laeuft: "Läuft",
    pausiert: "Pausiert",
    fertig: "Fertig",
    angehalten: "Angehalten",
  };

  function belegt(k: Speicherklasse): number {
    return k.gesamt && k.frei !== null ? Math.min(100, Math.round(((k.gesamt - k.frei) / k.gesamt) * 100)) : 0;
  }

  function knapp(k: Speicherklasse): boolean {
    return k.reserve !== null && k.frei !== null && k.frei < k.reserve * 2;
  }

  export async function laden() {
    try {
      stand = await api.speicherklassen();
      fehler = "";
    } catch (f) {
      fehler = (f as Error).message;
    }
    planen();
  }

  // Läuft der Umzug, alle zwei Sekunden nachsehen; sonst ruhen.
  function planen() {
    if (timer) clearTimeout(timer);
    timer = stand?.umzug.zustand === "laeuft" ? setTimeout(laden, 2000) : null;
  }

  async function steuern(aktion: "starten" | "pausieren") {
    sendet = true;
    try {
      stand = await api.umzugSteuern(aktion);
      fehler = "";
    } catch (f) {
      fehler = (f as Error).message;
    } finally {
      sendet = false;
    }
    planen();
  }

  onMount(() => {
    laden();
    if (!zustand.speicher) void ladeSpeicher();          // Namen und Art der Speicher (KW-21)
    return () => {
      if (timer) clearTimeout(timer);
      timer = null;
    };
  });
</script>

<div class="karte">
  <h2><i class="fa-solid fa-layer-group"></i> Speicherklassen</h2>
  {#if stand}
    <p class="karte-unter">
      {name("schnell", "Schnell")}: kleiner als {groesseText(stand.grenze)}; {stand.endungen.join(", ")}{#if stand.typ_grenze} bis {groesseText(stand.typ_grenze)}{/if}.
      Immer {name("haupt", "Haupt")}: {stand.haupt_endungen.join(", ")}. Alles andere: {name("haupt", "Haupt")}.
    </p>
    {#each stand.klassen as k (k.klasse)}
      <div class="speicherort">
        <div class="so-icon"><i class="fa-solid {NAMEN[k.klasse]?.symbol ?? 'fa-hard-drive'}"></i></div>
        <div class="so-haupt">
          <div class="so-kopf">
            <span class="so-name">{NAMEN[k.klasse]?.name ?? k.klasse}</span>
            {#if !k.verfuegbar}<span class="marke-fehlt">Nicht erreichbar</span>{/if}
            {#if knapp(k)}<span class="marke-fehlt">Fast voll</span>{/if}
          </div>
          <div class="so-pfad">{k.pfad}</div>
          <div class="so-bar klasse-bar">
            <div class="balken"><span style="width: {belegt(k)}%"></span></div>
            <span class="text">
              {k.bloecke.toLocaleString("de-DE")} Blöcke · {groesseText(k.bytes)}{k.gesamt
                ? ` · ${groesseText(k.frei ?? 0)} frei von ${groesseText(k.gesamt)}`
                : ""}
            </span>
          </div>
        </div>
      </div>
    {/each}
  {:else if !fehler}
    <p class="karte-unter">Lädt ...</p>
  {/if}
  {#if fehler}<div class="fehler">{fehler}</div>{/if}
</div>

{#if stand && umzug && hatSchnell}
  <div class="karte">
    <h2><i class="fa-solid fa-truck-ramp-box"></i> Umzug zwischen den Klassen</h2>
    <p class="karte-unter">
      Kopiert jeden Block in seine Klasse, prüft die Kopie und entfernt erst dann die alte.
      {drossel}
    </p>
    <div class="umzug-kopf">
      <span class="so-name">{ZUSTAND[umzug.zustand] ?? umzug.zustand}</span>
      <span class="text">
        {umzug.offen.toLocaleString("de-DE")} offen ({groesseText(umzug.offen_bytes)}){umzug.erledigt
          ? ` · ${umzug.erledigt.toLocaleString("de-DE")} umgezogen (${groesseText(umzug.bytes)})`
          : ""}{umzug.fehler ? ` · ${umzug.fehler} Fehler` : ""}{umzug.zustand === "laeuft" &&
        umzug.restzeit_s !== null
          ? ` · ${zeitText(umzug.restzeit_s)}`
          : ""}
      </span>
    </div>
    {#if umzug.zustand === "laeuft" || umzug.erledigt > 0}
      <div class="fortschritt"><span style="width: {umzugProzent}%"></span></div>
    {/if}
    {#if umzug.meldung}<div class={umzug.zustand === "angehalten" ? "fehler" : "meldung"}>{umzug.meldung}</div>{/if}
    {#if umzug.letzter_fehler}<p class="karte-unter umzug-fehler">Zuletzt: {umzug.letzter_fehler}</p>{/if}
    <div class="einst-reihe umzug-tasten">
      {#if umzug.zustand === "laeuft"}
        <button class="knopf" onclick={() => steuern("pausieren")} disabled={sendet}>
          <i class="fa-solid fa-pause"></i> Pausieren
        </button>
      {:else}
        <button class="knopf primaer" onclick={() => steuern("starten")} disabled={sendet || umzug.offen === 0}>
          <i class="fa-solid fa-play"></i>
          {umzug.zustand === "pausiert" || umzug.zustand === "angehalten" ? "Fortsetzen" : "Starten"}
        </button>
      {/if}
    </div>
  </div>
{/if}

<style>
  .klasse-bar {
    flex-wrap: wrap;
  }
  .klasse-bar .text {
    white-space: normal;
  }
  .marke-fehlt {
    font-size: 0.66rem;
    color: var(--warn);
    border: 1px solid currentColor;
    border-radius: var(--r1);
    padding: 0 var(--a2);
  }
  .umzug-kopf {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--a3);
    margin-bottom: var(--a2);
  }
  .umzug-kopf .text {
    font-size: 0.85rem;
    color: var(--text-2);
    font-variant-numeric: tabular-nums;
  }
  .umzug-tasten {
    margin-top: var(--a3);
  }
  .umzug-fehler {
    word-break: break-all;
  }
</style>
