<script lang="ts">
// Shown inside a form when a write receives `401 unauthenticated`: the page
// and draft stay mounted, and moving to `/login` happens only on this button.
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { auth } from "./session.svelte.ts";
</script>

<div
  class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger-text"
  role="alert"
  data-testid="write-session-expired"
>
  <p>{m.auth_write_session_expired()}</p>
  <Button
    type="button"
    variant="outline"
    size="sm"
    onclick={() => auth.beginReauth()}
    data-testid="write-session-signin"
  >
    {m.auth_login_button()}
  </Button>
</div>
