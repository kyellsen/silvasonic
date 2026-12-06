# arbo-design (vendored copy)

The design tokens of the Station app: colours, type and chart colours as
stylesheets and JSON (`css/`), from `arbo-design`, Kyell Jensen's design
repository for his environmental products. The app imports them as the
package `arbo-design`, which `web/package.json` links to this directory
([ADR-0036](../../../docs/adr/0036-svelte-spa-frontend.md)).

## A frozen copy

The files are one tagged release of that repository, copied unchanged.
[`RELEASE.json`](RELEASE.json) records which: the tag, the commit and a
SHA-256 checksum per file. They are never edited here.

- `pnpm run design:check` (part of `pnpm run gate`) fails when a file
  differs from the recorded release.
- A new release is taken by raising the tag in
  [`web/scripts/sync-design.mjs`](../../scripts/sync-design.mjs) and running
  `pnpm run design:sync`, which fetches it, replaces the copy and writes
  `RELEASE.json` anew. That needs read access to the design repository,
  which is not public; building the app needs only this copy.

This note is not part of the release: the sync keeps it and the check
leaves it out.

## Licence

As a part of this repository the copy is licensed like the rest of it,
under the Creative Commons Attribution-NonCommercial-ShareAlike 4.0
International licence (CC BY-NC-SA 4.0), © Kyell Jensen; see
[`LICENCE`](../../../LICENCE).
