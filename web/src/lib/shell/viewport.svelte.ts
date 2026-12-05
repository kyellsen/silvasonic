// Which shell the window gets (web_interface_shell.md §3, §7). The wide shell
// applies from 768 px width, 1024 px on touch devices; from 1280 px the menu
// starts open and the inspector is a column beside the page.
import { MediaQuery } from "svelte/reactivity";

const wide = new MediaQuery(
  "(min-width: 1024px), ((min-width: 768px) and (not (pointer: coarse)))",
  true,
);
const roomy = new MediaQuery("(min-width: 1280px)", true);

export const viewport = {
  /** The wide shell; otherwise the phone shell. */
  get wide(): boolean {
    return wide.current;
  },
  /** Room for an open menu and the inspector as a column. */
  get roomy(): boolean {
    return roomy.current;
  },
};
