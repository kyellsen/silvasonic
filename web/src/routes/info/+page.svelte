<script lang="ts">
// Info: which software and which version of the contract the station speaks.
import Facts from "#lib/components/Facts.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
</script>

<PageHead title={m.nav_info()} />

<div class="grid max-w-3xl gap-3.5">
  <Panel title="Silvasonic">
    <p class="mb-3 text-base">{m.info_about()}</p>
    <QueryView state={station.info.state} lines={3}>
      {#snippet children(data)}
        <Facts
          rows={[
            { term: m.identity_software(), value: data.software_version },
            { term: m.identity_api(), value: data.api_version },
            { term: m.info_capabilities(), value: data.capabilities.join(", ") || m.info_none() },
          ]}
        />
      {/snippet}
    </QueryView>
  </Panel>
</div>
