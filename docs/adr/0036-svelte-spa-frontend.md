# ADR-0036: Svelte Single-Page Application on the Station API

> **Status:** Accepted (accepted by Kyell on 2026-12-02) • **Date:** 2026-11-10 (stack aligned with Arbosphere on 2026-11-12) • **Supersedes:** [ADR-0003](0003-frontend-architecture.md) • **Amends:** [ADR-0021](0021-frontend-design-system.md)

## 1. Context & Problem

ADR-0003 chose server-rendered pages (FastAPI, Jinja2, HTMX) and rejected single-page applications, because their hydration would burden a Raspberry Pi. Two things have changed that picture:

*   **The premise does not hold.** Hydration runs in the browser of the phone or laptop, not on the station. A single-page application asks the station for static files and JSON; rendering HTML for every view is the costlier job for the Pi.
*   **The station gets a JSON API anyway** ([ADR-0032](0032-api-first-station-contract.md)), because the fleet and other services need one. Pages rendered on the server would be a second kind of consumer that no other client exercises.

The dashboard is also meant to be installed on a phone and to open without a network round trip. That needs an application shell a service worker can cache, which pages assembled on the server do not have.

Silvasonic is one of two products of the same hand. Arbosphere, Kyell's tree-data platform, builds the same kind of application, a SvelteKit single-page app on a generated API client, and fixed its parts on 2026-11-12 (`adr-web-frontend` and `adr-web-styling-and-lint` in the `arbosphere` repository). Both are to read as one design family. ADR-0021 chose DaisyUI because it is pure CSS and does not collide with HTMX swapping the DOM; without HTMX that reason is gone.

## 2. Decision

**We chose:** a single-page application built with SvelteKit (Svelte 5, TypeScript) in static mode, which talks to the station through `/api/v1` and nothing else.

**Reasoning:**

*   **Static build, no runtime.** `adapter-static` produces HTML, CSS and JavaScript at image build time. The Gateway serves the files. There is no web container, no Python process rendering pages and no Node on the station.
*   **The API client is generated** from the OpenAPI document, so a change to the contract that the dashboard does not follow fails the type check.
*   **Installable.** A web app manifest and a service worker cache the application shell; data always comes live from the API. The app works wherever the station presents a trusted certificate ([ADR-0035](0035-https-and-certificates.md)).
*   **Svelte, not React.** It compiles to small bundles without a runtime library, which suits a phone on a weak connection in the field, and it asks for less ceremony from a single developer. SvelteKit adds routing, the static build and the service worker hook.
*   **One frontend stack with Arbosphere.** The dashboard takes the parts Arbosphere decided, so components, tooling and habits carry from one product to the other:

    | Need | Part |
    | --- | --- |
    | Styling | Tailwind CSS 4 |
    | Components | shadcn-svelte on `bits-ui`, copied into the app |
    | Lint and format | Biome; `svelte-check` in runes-only mode covers the components |
    | Translations | Paraglide JS |
    | API access | a TypeScript client generated from the OpenAPI document |

    DaisyUI leaves the application. It stays a fit for the static Astro websites.
*   **The look comes from shared design tokens.** Colours, type, radii and spacing are CSS variables from one token package of the product family, `arbo_design`, in its own repository. It generates the stylesheets every product imports, among them one that maps the tokens onto shadcn-svelte's theme variables, and its gate measures the contrast of every text colour. The theme follows the system.
*   **Colour follows the family's budget** (`arbo_design`, Kyell, 2026-11-12). A screen shows neutrals, one action blue for everything that can be clicked, exactly one area colour that says where the user is, the shared state colours where there is a state, and data colours inside charts and maps only. Every text reaches 7 : 1. Silvasonic's area colour is magenta, the end of the family's brand gradient opposite Arbosphere's cornflower; its technical screens are slate. The gradient itself belongs on the landing page and the sign-in screen, not in the application's chrome. The emerald-led `silvalight` / `silvadark` palette of ADR-0021 ends with `web-mock`.
*   **The frame follows an editor** (Kyell, 2026-11-13 and 2026-11-25, on a click prototype): a header with the tools of every page, a menu and an inspector the user opens and closes from the header's corners, and a player bar instead of a footer. The inspector shows the selected thing; places open as pages. One time range serves all pages. [Shell and Interaction Model](../arch/web_interface_shell.md) specifies it.
*   **What stays of ADR-0021:** Geist, Lucide, ECharts and Wavesurfer.js. Spectrograms of ordinary recordings are drawn in the browser from the audio; the station renders none.
*   **Chart libraries are chosen by job, the same in both products** (Kyell, 2026-11-12; Arbosphere records it as `docs/adr/adr-charts-by-job.md`). Apache ECharts draws dashboard and statistics charts: heat maps, top lists, diversity over time, metrics over a day, a week or a month. uPlot draws long raw series only; Silvasonic has none in the browser today and adds uPlot when it first shows one. Audio stays with Wavesurfer.js. A further chart library needs a change of this decision first. Every chart takes its colours from `arbo_design`: its ECharts theme, its uPlot palette and its series colours, which stay apart for red-green colour-blind viewers. No chart file holds a colour of its own.
*   **Interface text lives in the frontend** as Paraglide message catalogues (English, German). Names of species come from the API in the requested language (AGENTS.md §2).
*   **The same code serves the fleet.** A dashboard written against the station contract shows a station viewed through a fleet server, which serves the same resources.

`web-mock` remains the reference for views and flows until the application has caught up, then it is retired. It is no longer the reference for the look: it is built on DaisyUI. `webtest` is not continued.

## 3. Options Considered

*   **HTMX on server-rendered pages (ADR-0003):** Rejected, for the reasons in §1.
*   **React (Next.js) or Vue (Nuxt):** Rejected. Either would work; both ship a larger runtime and neither offers something this dashboard needs that Svelte lacks.
*   **SvelteKit with server-side rendering:** Rejected. It would put a Node server on the station for a dashboard that has no need of search engines or a first paint without JavaScript.
*   **A native or Flutter app:** Rejected. A second code base and app-store distribution, to reach what an installed web app already reaches.
*   **DaisyUI as the component layer (ADR-0021):** Rejected for the application. Its class-only components bring no keyboard handling or focus management for dialogs, menus and comboboxes, which `bits-ui` does, and a second component vocabulary beside Arbosphere's would have to be learned and kept alike by hand.
*   **One component library shared by both products:** Not now. shadcn-svelte copies its components into each application, so the shared look rests on the tokens. A shared library is worth its release cycle once both applications run and components really repeat.
*   **A chart library per product:** Rejected. Both products draw the same kinds of dashboard charts; two libraries for one job would double what has to be kept in mind and in the design tokens.
*   **Design tokens kept in this repository:** Rejected. Two copies of one palette drift; a package each product fetches keeps one owner.

## 4. Consequences

*   **Positive:**
    *   The station does less work per view, and one process fewer runs on it than ADR-0003 planned.
    *   The dashboard depends on the contract alone and survives changes behind it.
    *   Phone, tablet and desktop get one application that can be installed.
*   **Negative:**
    *   Frontend development and the image build need Node. ADR-0003 had already accepted Node at build time for the stylesheet; developing without a local Node is no longer possible.
    *   Two languages in the repository, and end-to-end tests (Playwright, already in the stack) carry more weight.
    *   The migration path of `docs/services/web_interface.md` — clone `web-mock`, replace mock data route by route — is void.
    *   The look depends on a package outside this repository. The application pins a tagged release of it.
    *   Silvasonic no longer has a brand colour that fills buttons: it shares the family's action blue and is told apart by its area colour. `web-mock` gave each service module an accent hue; the application shows one area colour per screen, and species groups appear as data colours in charts and legends.
    *   A stack change in one product now raises the question for the other.
*   **On acceptance these documents changed:** ADR-0003 (status), ADR-0021 (component layer, HTMX notes), `docs/arch/frontend_design_system.md` (DaisyUI themes become tokens), `AGENTS.md` §5 (Web and Frontend rows), `docs/services/web_interface.md`, `docs/arch/frontend_features.md` (HTMX and SSE wording), US-WI02, `docs/glossary.md` (Web-Interface, Web-Mock).
