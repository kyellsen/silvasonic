// The theme as the page holds it (web_interface_shell.md §6): the stored
// choice, the device's scheme, and the scheme on screen. A fixed choice sets
// `data-theme` on <html>, which the design tokens read; automatic removes it,
// and the tokens follow `prefers-color-scheme`. Charts draw on a canvas with
// colours fixed per scheme, so they read `theme.scheme` and redraw on change.
import { MediaQuery } from "svelte/reactivity";
import { parseChoice, type Scheme, shownScheme, type ThemeChoice, toggledChoice } from "./theme.ts";

/** The localStorage key of a fixed theme; absent while the theme is automatic. */
export const THEME_STORAGE_KEY = "silvasonic.theme";

function readStored(): ThemeChoice {
  try {
    return parseChoice(localStorage.getItem(THEME_STORAGE_KEY));
  } catch {
    return "auto";
  }
}

class Theme {
  #deviceDark = new MediaQuery("(prefers-color-scheme: dark)", false);
  choice = $state<ThemeChoice>(readStored());

  /** What the device asks for. */
  get device(): Scheme {
    return this.#deviceDark.current ? "dark" : "light";
  }

  /** The scheme on screen. */
  get scheme(): Scheme {
    return shownScheme(this.choice, this.device);
  }

  /** Stores a choice and applies it to the document. */
  choose(choice: ThemeChoice): void {
    this.choice = choice;
    try {
      if (choice === "auto") localStorage.removeItem(THEME_STORAGE_KEY);
      else localStorage.setItem(THEME_STORAGE_KEY, choice);
    } catch {
      // Storage refused (private mode): the choice holds for this page only.
    }
    if (choice === "auto") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = choice;
  }

  /** One click on the header's button. */
  toggle(): void {
    this.choose(toggledChoice(this.choice, this.device));
  }
}

/** The app's one theme state. */
export const theme = new Theme();
