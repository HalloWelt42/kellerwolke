<script lang="ts">
  // Wo eine Datei liegt (KW-21; Nutzer: "in kellerwolke muss der Speicherunterschied SSD HDD erkennbar sein"):
  // je Speicher ihrer Blöcke ein kleines Symbol, mit `namen` auch der Name. Name und Art kommen vom Server, so
  // erscheinen später weitere SSDs ohne Änderung hier.
  import { zustand } from "./zustand.svelte";

  let { speicher, namen = false }: { speicher: string[] | null | undefined; namen?: boolean } = $props();

  const SYMBOL: Record<string, string> = { ssd: "fa-microchip", hdd: "fa-hard-drive" };
  const arten = $derived(
    (speicher ?? []).map((klasse) => {
      const b = zustand.speicher?.speicher?.find((s) => s.klasse === klasse);
      return { klasse, name: b?.name ?? klasse, symbol: SYMBOL[b?.medium ?? "hdd"] ?? SYMBOL.hdd };
    }),
  );
  const titel = $derived(arten.length ? `Liegt auf ${arten.map((a) => a.name).join(" und ")}` : "");
</script>

{#if arten.length}
  <span class="speicher-zeichen" title={titel} aria-label={titel}>
    {#each arten as a (a.klasse)}<i class="fa-solid {a.symbol}"></i>{#if namen}<span class="sz-name">{a.name}</span>{/if}{/each}
  </span>
{/if}

<style>
  .speicher-zeichen { display: inline-flex; align-items: center; gap: 4px; margin-inline-end: 6px; color: var(--text-3, currentColor); }
  .speicher-zeichen i { font-size: 1em; inline-size: 1.1em; text-align: center; }
  .sz-name { margin-inline-end: 4px; }
</style>
