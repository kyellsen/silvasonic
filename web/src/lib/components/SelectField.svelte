<script lang="ts">
// A filter as a labelled select. The native control: a phone opens its own
// picker for it, and it works by keyboard without anything added.
let {
  label,
  value,
  none = null,
  options,
  onchange,
  testid,
}: {
  label: string;
  value: string;
  /** The words of the option that sets no filter; null where one must be chosen. */
  none?: string | null;
  options: { value: string; label: string }[];
  onchange: (value: string) => void;
  testid?: string;
} = $props();
</script>

<label class="block min-w-0 text-sm">
  <span class="text-muted-foreground">{label}</span>
  <select
    class="mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 text-base"
    {value}
    onchange={(event) => onchange(event.currentTarget.value)}
    data-testid={testid}
  >
    {#if none !== null}<option value="">{none}</option>{/if}
    {#each options as option (option.value)}
      <option value={option.value}>{option.label}</option>
    {/each}
  </select>
</label>
