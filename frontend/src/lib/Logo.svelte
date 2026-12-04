<script lang="ts">
  // Kellerwolke-Marke (KW-28): das App-Symbol "Dateiwolke" freigestellt (public/symbol-frei.svg), glänzende Wolke mit
  // bunten Dateien; trägt auf hellem wie dunklem Grund. Der Browser-Tab hat ein eigenes flaches Symbol (favicon.svg).
  interface Props {
    size?: number;
  }
  let { size = 20 }: Props = $props();
</script>

<img src="/symbol-frei.svg" width={size} height={size} alt="" aria-hidden="true" class="kw-logo" />

<style>
  .kw-logo {
    display: inline-block;
    object-fit: contain;
    vertical-align: -0.22em;
  }
</style>
