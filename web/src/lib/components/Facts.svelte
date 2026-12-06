<script lang="ts">
// A short list of facts about one thing: a term and its value per row. A row
// without a value is left out, so a list never shows an empty line. A row
// keyed by `key` may share its term with another (two fields, one label).
let {
  rows,
}: { rows: { key?: string; term: string; value: string | null | undefined; mono?: boolean }[] } =
  $props();
</script>

<dl class="divide-y text-sm">
  {#each rows.filter((row) => row.value !== null && row.value !== undefined && row.value !== "") as row (row.key ?? row.term)}
    <div class="flex items-baseline justify-between gap-4 py-2">
      <dt class="shrink-0 text-muted-foreground">{row.term}</dt>
      <dd class="num min-w-0 text-right break-words {row.mono ? 'font-mono text-xs' : ''}">
        {row.value}
      </dd>
    </div>
  {/each}
</dl>
