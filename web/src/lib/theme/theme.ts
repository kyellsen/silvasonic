// The theme rule of web_interface_shell.md §6, pure so vitest tests it. The
// default is automatic: the interface follows the device. The header's button
// has two states; one click switches from what is shown to the other, and a
// result that equals what the device asks for is stored as automatic again,
// so nobody stays on a fixed theme without noticing.

export type Scheme = "light" | "dark";
/** What is stored: a fixed scheme, or automatic. */
export type ThemeChoice = Scheme | "auto";

/** The scheme on screen for a choice and the device's scheme. */
export function shownScheme(choice: ThemeChoice, device: Scheme): Scheme {
  return choice === "auto" ? device : choice;
}

/** The choice after one click on the header's button. */
export function toggledChoice(choice: ThemeChoice, device: Scheme): ThemeChoice {
  const next: Scheme = shownScheme(choice, device) === "dark" ? "light" : "dark";
  return next === device ? "auto" : next;
}

/** Reads a stored value; anything unknown is automatic. */
export function parseChoice(value: string | null | undefined): ThemeChoice {
  return value === "light" || value === "dark" ? value : "auto";
}
