// The two panels of the wide shell (web_interface_shell.md §3): the menu,
// which folds to a rail, and the inspector, which hides. Both states are
// remembered per browser. Until the user has chosen, the defaults follow the
// width: from 1280 px both are open; below, the menu is a rail and the
// inspector, a drawer over the page, is closed.
import { viewport } from "./viewport.svelte.ts";

const MENU_KEY = "silvasonic.menu";
const INSPECTOR_KEY = "silvasonic.inspector";

function read(key: string): boolean | null {
  try {
    const value = localStorage.getItem(key);
    return value === "open" ? true : value === "closed" ? false : null;
  } catch {
    return null;
  }
}

function write(key: string, open: boolean): void {
  try {
    localStorage.setItem(key, open ? "open" : "closed");
  } catch {
    // Storage refused (private mode): the state holds for this page only.
  }
}

class Panels {
  #menu = $state<boolean | null>(read(MENU_KEY));
  #inspector = $state<boolean | null>(read(INSPECTOR_KEY));
  /** The drawer below 1280 px: open only while something asked for it. */
  #drawer = $state(false);

  /** The menu with labels; otherwise the rail. */
  get menuOpen(): boolean {
    return this.#menu ?? viewport.roomy;
  }

  /** The inspector on screen: the column from 1280 px, the drawer below. */
  get inspectorOpen(): boolean {
    return viewport.roomy ? (this.#inspector ?? true) : this.#drawer;
  }

  toggleMenu(): void {
    this.#menu = !this.menuOpen;
    write(MENU_KEY, this.#menu);
  }

  toggleInspector(): void {
    if (viewport.roomy) {
      this.#inspector = !this.inspectorOpen;
      write(INSPECTOR_KEY, this.#inspector);
    } else {
      this.#drawer = !this.#drawer;
    }
  }

  /** A selection always shows: it opens the inspector if it is hidden (§4). */
  showInspector(): void {
    if (viewport.roomy) this.#inspector = true;
    else this.#drawer = true;
  }

  /** The drawer closes when the user leaves the page (§3). */
  closeDrawer(): void {
    this.#drawer = false;
  }
}

/** The app's one panel state. */
export const panels = new Panels();
