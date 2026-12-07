# Station Click Prototype (frozen reference)

> **Status:** AS-IS reference, not product code. Frozen on 2026-12-02. Nothing here is built, tested or shipped.

The click prototype on which Kyell decided the web interface's shell and interaction model on 2026-11-13 and 2026-11-25. The decisions themselves live in [Web Interface — Shell and Interaction Model](../../docs/arch/web_interface_shell.md); where this prototype and that document differ, the document holds. The interface is built from that specification in milestone v0.11.0 ([ADR-0036](../../docs/adr/0036-svelte-spa-frontend.md)), not from this code.

It lived only in `/var/tmp/silvasonic-mock/` before; the first version was lost with a session's temporary folder once and was rebuilt from that session's transcript.

## View it

```bash
python3 prototypes/station-mock/webmock-designs/build.py
```

The script inlines the shared kit and the photos into each page of `webmock-designs/src/` and writes standalone files to `webmock-designs/dist/` (not in the repository, ignored here). Open `dist/station-geruest.html` in a browser: it is the shell variant the specification was decided on. `station.html` and `station-diagrammfarben.html` are the two variants before it.

## How it was made

| Step | File | Needs |
| --- | --- | --- |
| Replay the lost first version from the session transcript | `replay.py`, `patch_1.sh`, `s0.js`, `s1.js` → `station.orig.html` | the transcript; paths point at the original machine |
| Move it to the shared design tokens | `restyle.py` (`--charts` for the chart-colour variant) → `webmock-designs/src/station*.html` | the `arbo_design` package; paths point at `/var/tmp/silvasonic-mock` |
| Add the shell (header, menu, inspector, player bar) | `shell/shell.py`, `shell.css`, `shell.js` → `webmock-designs/src/station-geruest.html` | Python 3 |
| Build standalone pages | `webmock-designs/build.py` | Python 3 |

`art/a-leitstand.html` is an earlier design direction. `webmock-designs/BRIEF-station.md` is the brief the mock was built to.

The scripts are kept as they ran. Ruff does not lint this folder (`pyproject.toml`), and nothing imports it.

## Why it is German

The mock's interface text and its brief are German because the owner reviewed and decided them in German. Translating them would change the reference; the product's own text comes from message catalogues (AGENTS.md §2).

## Changed when it was frozen

The mock data held a station location (`lat`, `lon`) and a Tailscale address. Because this repository is public, both were replaced with neutral values (central Hamburg, `100.64.0.10`) in `webmock-designs/shared/data.js`, `art/a-leitstand.html` and `s0.js`. Nothing else was changed.

## Photos

The photos are not under the repository's licence.

| File | Source, as the brief's credit line names it |
| --- | --- |
| `webmock-designs/assets/hero_light.jpg`, `hero_dark.jpg`, `eiche.jpg`; `art/img/nordlicht-light.jpg`, `nordlicht-dark.jpg` | aurora photos by Jonatan Pie on Unsplash, under the [Unsplash License](https://unsplash.com/license). `eiche.jpg` is the same file as `hero_light.jpg` |
| `webmock-designs/assets/habitat_buntspecht.jpg`; `art/img/arten-voegel.jpg` (same file) | Kyell Jensen Baumpflege |
| `webmock-designs/assets/erithacus_rubecula.jpg`, `parus_major.jpg`, `turdus_merula.jpg` | the same files as in `services/web-mock/src/silvasonic/web_mock/static/img/birds/` at tag `v0.9.0` (web-mock was retired on 2026-12-06) |
