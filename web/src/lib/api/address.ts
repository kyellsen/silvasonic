// Reading a view's filters from the address. A value that cannot be read is
// no filter: an address typed by hand or kept from an older version still
// opens the view.

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The value if it is one of `values`, else `otherwise`. */
export function oneOf<T extends string>(
  values: readonly T[],
  value: string | null,
  otherwise: T,
): T {
  return (values as readonly string[]).includes(value ?? "") ? (value as T) : otherwise;
}

/** The value if it is an id of the contract (`Uuid`), else null. */
export function uuidOf(value: string | null): string | null {
  return value !== null && UUID.test(value) ? value : null;
}

/** Sets a parameter, or removes it where the value is null. */
export function put(params: URLSearchParams, name: string, value: string | null): void {
  if (value === null) params.delete(name);
  else params.set(name, value);
}
