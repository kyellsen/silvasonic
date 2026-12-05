<script lang="ts">
// The toggle icon of a side panel (web_interface_shell.md §3): a frame with a
// divider, the panel's side filled while the panel is open.
let { side, filled }: { side: "left" | "right"; filled: boolean } = $props();
</script>

<svg
  xmlns="http://www.w3.org/2000/svg"
  width="24"
  height="24"
  viewBox="0 0 24 24"
  fill="none"
  stroke="currentColor"
  stroke-width="2"
  stroke-linecap="round"
  stroke-linejoin="round"
  aria-hidden="true"
  focusable="false"
  class="size-5"
>
  <rect x="3" y="3" width="18" height="18" rx="2" />
  {#if side === "left"}
    <path d="M9 3v18" />
    {#if filled}<path d="M5 3h4v18H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z" fill="currentColor" />{/if}
  {:else}
    <path d="M15 3v18" />
    {#if filled}<path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4z" fill="currentColor" />{/if}
  {/if}
</svg>
