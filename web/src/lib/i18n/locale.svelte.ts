// The active interface language (web_interface_shell.md §6). The order:
//   1. localStorage `silvasonic.locale`, which only a pick in the menu writes,
//   2. the browser's first language whose primary subtag is `en` or `de`,
//   3. `en`.
// Paraglide reads it through the custom strategy `custom-silvasonic`
// (paraglide.config.ts). Messages are plain functions, so the root layout
// re-renders under `{#key i18n.locale}` when the language changes. Species
// names are not messages: the API sends them in the language of
// `Accept-Language`, which the client sets from here (AGENTS.md §2).
import { m } from "#lib/paraglide/messages.js";
import {
  baseLocale,
  defineCustomClientStrategy,
  isLocale,
  type Locale,
  locales,
} from "#lib/paraglide/runtime.js";

/** The localStorage key of the language picked in the menu. */
export const LOCALE_STORAGE_KEY = "silvasonic.locale";

/** Each language's name in its own language, for the menu. */
export const LANGUAGE_NAMES: Record<Locale, () => string> = {
  en: () => m.shell_language_en(),
  de: () => m.shell_language_de(),
};

function readStored(): Locale | undefined {
  try {
    const value = localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocale(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

function writeStored(locale: Locale): void {
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  } catch {
    // Storage refused (private mode): the pick holds for this page only.
  }
}

/** The first browser language whose primary subtag names a locale of the app. */
export function localeFromLanguages(languages: readonly string[]): Locale | undefined {
  for (const tag of languages) {
    const primary = tag.split("-")[0]?.toLowerCase();
    if (isLocale(primary)) return primary;
  }
  return undefined;
}

/** The locale by the order above. */
export function resolveLocale(
  stored: string | null | undefined,
  languages: readonly string[],
): Locale {
  if (isLocale(stored)) return stored;
  return localeFromLanguages(languages) ?? baseLocale;
}

class I18n {
  /** The active locale; the root layout keys its content on it. */
  locale = $state<Locale>(baseLocale);
  readonly locales = locales;

  constructor() {
    this.locale = this.#resolve();
  }

  #resolve(): Locale {
    const languages = typeof navigator === "undefined" ? [] : navigator.languages;
    return resolveLocale(readStored(), languages);
  }

  #apply(): void {
    this.locale = this.#resolve();
    if (typeof document !== "undefined") document.documentElement.lang = this.locale;
  }

  /** Sets `<html lang>`; called once the shell mounts. */
  start(): void {
    this.#apply();
  }

  /** A pick in the language menu: written to `silvasonic.locale`. */
  choose(locale: Locale): void {
    writeStored(locale);
    this.#apply();
  }
}

/** The app's one language state. */
export const i18n = new I18n();

defineCustomClientStrategy("custom-silvasonic", {
  getLocale: () => i18n.locale,
  // Paraglide calls this with the locale it read on its first read; the app
  // changes the language only through `i18n.choose`, so it writes nothing.
  setLocale: () => {},
});

type MessageFn = (inputs?: Record<string, never>) => string;

/** The text of a message key, or undefined when the key does not exist. */
export function messageByKey(key: string): string | undefined {
  const fn = (m as unknown as Record<string, MessageFn | undefined>)[key];
  return typeof fn === "function" ? fn() : undefined;
}

/**
 * A problem's text for a person: `error_<code>` for a known code, else the
 * problem's own `title`.
 */
export function problemText(problem: { code: string; title: string }): string {
  return messageByKey(`error_${problem.code}`) ?? problem.title;
}
