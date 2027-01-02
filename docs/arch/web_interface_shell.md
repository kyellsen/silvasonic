# Web Interface — Shell and Interaction Model

> **Status:** TO-BE — decided with the owner on 2026-11-13 and 2026-11-25 on a click prototype; built in v0.11.0. Rests on [ADR-0036](../adr/0036-svelte-spa-frontend.md) (accepted on 2026-12-02).
>
> **References:** [ADR-0036](../adr/0036-svelte-spa-frontend.md), [Feature Catalog](frontend_features.md), [Web-Interface Service Spec](../services/web_interface.md), [Milestone v0.11.0](../development/milestones/milestone_0_11_0.md)

This document owns the frame every page of the web interface sits in: its regions, what each is for, and the rules that keep pages consistent. What a page shows is the [Feature Catalog](frontend_features.md)'s; colours and chart libraries are [ADR-0036](../adr/0036-svelte-spa-frontend.md)'s.

---

## 1. Regions

The layout follows an editor: a header across the top, a panel on each side that the user opens and closes, the page between them, and a bar along the bottom that appears only when it has something to say.

```text
┌───────────────────────────────────────────────────────────────────────┐
│ ▣ Logo  ● Station ▾      Search      Range ▾   🔔  DE  ☀  User    ▣  │
├───────┬─────────────────────────────────────────────┬─────────────────┤
│ Menu  │ Page title · filters of the page            │ Inspector       │
│       │                                             │                 │
│       │ Page                                        │                 │
├───────┴─────────────────────────────────────────────┴─────────────────┤
│ Player bar (only while something plays)                               │
└───────────────────────────────────────────────────────────────────────┘
```

| Region | Its one job | Never holds |
|---|---|---|
| Header | Where am I, and the tools that serve every page | content of a page |
| Menu | Navigation | status, actions |
| Page | The content | |
| Inspector | The selected thing: its details and what can be done with it | navigation, content unrelated to the selection |
| Player bar | What is sounding | system metrics, logs |

A region does one job on every page. That is the rule that replaces the footer status strip and the console panel of `web-mock`: system metrics and the log stream are content, so they live on a page (Station), not in the frame.

## 2. Header

Left to right:

| Element | Behaviour |
|---|---|
| Menu toggle | Folds the menu to a rail and opens it again (§3) |
| Logo | Goes to the overview |
| Station | The station's name with a status dot. Its menu shows the slug and host, and three rows that link to their pages: recording (n of n microphones), clock sync, upload queue. A list of other stations belongs here once a station can know of others (post-v1.0.0) |
| Search | Opens the command palette (`Ctrl+K`): pages, species, microphones, actions |
| Time range | One range for all pages (§5) |
| Notifications | Open alerts and recent events, with a count |
| Language | Switches the interface language |
| Theme | Switches light and dark in one click (§6) |
| User | Account, sign out |
| Inspector toggle | Hides and shows the inspector (§3) |

The header carries no status pills. Recording, clock and upload state are shown on the overview and on the Station page and are one click away in the station menu. The status dot stays, because a station that stopped recording must be visible from every page (Data Capture Integrity):

| Dot | Meaning |
|---|---|
| green | every expected microphone is recording, none is missing and the clock is synchronised |
| amber | a microphone is missing (even when none is expected yet), fewer expected microphones record than expected, or the clock is not synchronised |
| red | no microphone is recording (except when none is expected yet solely because an expected microphone is missing) |

The dot is a state colour and is always paired with words in the station menu and in the button's accessible name.

## 3. Panels and Their Toggles

| Panel | Toggle | Open | Closed |
|---|---|---|---|
| Menu | top-left corner of the header | groups with icon and label | a rail: icon with a small label |
| Inspector | top-right corner of the header | a column beside the page | hidden |

- Both states are remembered per browser. The toggle icon shows the open side filled.
- From 1280 px width the defaults are: menu open, inspector open. Below, the menu starts as a rail and the inspector is a drawer over the page that closes when the user leaves the page.
- When a panel opens or closes, the page column changes its width, and charts are drawn again at the new width (§8).

## 4. Inspector

**Places open as pages, things open in the inspector.** A species is a place: it has an address and enough content for a page. A detection, a microphone, an hour of a heat map, a service or a log line is a thing whose details fit a column.

- A selection always shows: it opens the inspector if it is hidden.
- With nothing selected, the inspector says what the current page lets the user select. It never shows filler.
- `Esc` clears the selection. Selecting the same thing again clears it. Leaving the page clears it.
- The same content appears as a bottom sheet on a phone (§7).

| Page | The user selects | The inspector shows and offers |
|---|---|---|
| Overview | detection, open warning, recording gap | spectrogram with player, confidence, microphone, review; cause and link for a warning or gap |
| Discover › Detections | detection | the same, plus review by keyboard (`Y` correct, `N` wrong, `A` another species) that moves on to the next unreviewed row |
| Discover › Species | nothing | a card leads to the species page; the inspector says so |
| Discover › Statistics | hour of the heat map, day bar | detections and species of that hour or day; *set as range* |
| Discover › Dawn chorus, Migration | dot of a species | photo, counts in the range, first and last record; link to the species page |
| Species page | detection of that species | as for a detection |
| Timeline | event, recording gap, detection in the window | what happened, when and why; link to diagnostics; *set as range* |
| Live | detection | as for a detection |
| Environment | point of the history, sensor | values of that day or hour with the detection count; source and age of a sensor |
| Station › Microphones | microphone | state, level, profile, placement, restarts, and its settings. The cards on the page show state only |
| Station › Storage and Sync | upload | file, size, attempts, error; retry |
| Station › Diagnostics | service, log line | state, load, restarts, latest lines, restart; the full structured entry |
| Station › Modules | nothing | the cards show each module's switch, state and work; the switch appears only while the station takes changes |
| Notifications | notification, detection | cause, time, link to the cause, mark as read |
| Settings, Info | nothing | the inspector says so |

Not in the prototype and left to the implementation: single recordings on the timeline (they need segment data from the API).

## 5. Time Range

- **One range for all pages**, set in the header, always in the same place. It survives a change of page.
- **Presets:** Today, 24 h, 7 days, 30 days, Season. **A range of its own** has a start and an end with date and time. While it is active, the header shows it with a control that returns to the last preset.
- **Pages without a time axis** (Live, Station › Microphones, Settings, Info) show *Now* in the same place instead of a disabled control: the page shows the present state.
- **Every card says what it follows:** a chip with the range, or *Now*.
- **Continuous selection:** the timeline has a window the user drags and resizes; *window as range* makes it the range. An hour, a day, an event, a gap or a weather point in the inspector offers *set as range*.
- **TO-BE beyond the prototype:** the range is part of the URL, so a link reproduces the view; history charts allow dragging a range directly (ECharts brush).

On a phone the range is a chip under the page title that opens the same menu as a sheet.

## 6. Theme and Language

- The default theme is *automatic*: the interface follows the device.
- The theme button in the header has two states. One click switches from what is shown to the other. If the result equals what the device asks for, the stored choice becomes *automatic* again, so nobody stays on a fixed theme without noticing.
- The three options (automatic, light, dark) are a setting under Settings › Language and appearance.
- **Every setting has one home in Settings.** The header of the wide shell offers shortcuts for theme and language; the phone shell has them in Settings only.
- Interface strings come from message catalogues and species names from the API (AGENTS.md §2); no string is hard-coded.

## 7. Player Bar and Phone Shell

The player bar appears along the bottom while a clip plays or live listening is on: what is playing, its progress, stop. Selecting it opens the detection in the inspector.

The wide shell applies from 768 px width (1024 px on touch devices). Below, every region has exactly one counterpart:

| Wide shell | Phone shell |
|---|---|
| Header | head with back, page title, search, notifications |
| Menu | tab bar (Today, Discover, Live, Station, More) |
| Inspector | bottom sheet with two heights |
| Player bar | mini player above the tab bar |
| Time range in the header | chip under the page title |

Switching between the shells keeps page, range, group and selection.

## 8. Navigation, Colour and Charts

| Group | Entries | Area colour |
|---|---|---|
| Observe | Overview, Discover (dynamic group switch from heard categories, sound classes apart; tabs per group), Timeline, Live | magenta |
| Observe | Environment | teal |
| Operate | Station (Microphones, Storage and Sync, Diagnostics, Modules), Settings, Info | slate |

- An entry that belongs to a module appears only while the module is enabled.
- The area colour marks where the user is (logo tile, active entry, active tab); it never fills a control. Colours come from the shared token package named in ADR-0036; the interface defines none of its own.
- Charts are drawn at the width of their card, so their labels keep their size on a narrow card and on a phone. A bar, a heat-map cell or a point that stands for something selectable opens it in the inspector.

The navigation above is the prototype's. The page sections of the [Feature Catalog](frontend_features.md) still list the pages of `web-mock`; this is how they map:

| `web-mock` page | Becomes |
|---|---|
| Dashboard | Overview |
| Recorders | Station › Microphones |
| Processor, Cloud Sync | Station › Storage and Sync |
| Birds, Bats | Discover, with the group switch |
| Weather | Environment |
| Livesound | Live |
| Console panel, footer metrics | Station › Diagnostics |
| About | Info |

## 9. Accessibility

- Contrast: every text reaches 7:1, marks and control edges 3:1 (the token package's gate).
- Keyboard: every selectable row is focusable and opens with `Enter` or `Space`; `Esc` closes menus, then clears the selection.
- **Open in the prototype:** bars, heat-map cells and dots can only be selected with a pointer. The implementation gives them keyboard access.
- Touch targets are at least 44 px.

## 10. Console (AS-IS)

The fleet Console (`web/src/routes/(fleet)/**`, [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md)) is built from the same SvelteKit application and shared shell components, narrowed to what applies to a fleet server:

- **§2 Header (wide shell):** Shows the shared logo tile and app name (linking to `/stations`), followed on the right by the Station app's language menu and theme button. Station-scoped elements (menu toggle, station menu, search, time range, notifications, inspector toggle) do not appear. The rule that every status dot is paired with words applies to every station card and station detail header.
- **§3 Panels, §4 Inspector, §5 Time range:** Do not apply; the Console has no side menu, no inspector, no global time range and no player bar.
- **§6 Theme and language:** Applies in full (automatic theme by default, one-click toggle returning to automatic when matching the device; Paraglide catalogues in English and German). Because the Console has no Settings page, the language menu and theme button stay directly in the wide header and in the phone head (one tap away in both shells).
- **§7 Phone shell:** Uses the same wide-shell threshold (`768 px`, `1024 px` on touch devices). Below it, the wide header becomes a phone head with a back link where a page has a parent (station detail → `/stations`) or the logo tile on `/stations`, the current page title, and the language menu and theme button. There is no tab bar, bottom sheet or mini player.
- **§8 Area colour and content width:** Uses the `silvasonic-station` (slate) area colour and the Station app's maximum content width (`1280 px`), with multi-column card and detail grids on desktop viewports.
- **§9 Accessibility:** Applies in full — `arbo_design` contrast tokens, keyboard navigation with visible focus, skip-to-content link, state dots paired with words, no horizontal scroll at `360 px`, and `44 px` minimum touch targets on coarse pointers.

## 11. Open Points

| Point | Needs |
|---|---|
| Range in the URL | a routing decision in v0.11.0 Phase 2 |
| Dragging a range in history charts | ECharts brush on the first such chart |
| Single recordings on the timeline | segment data in the Station API |
| Switching between stations | a station that knows of others (post-v1.0.0) |
| Resizing the panels by dragging | a decision; not in the prototype |

The click prototype's sources are frozen in [`prototypes/station-mock/`](https://github.com/kyellsen/silvasonic/tree/main/prototypes/station-mock) since 2026-12-02; its README says how to build the standalone page. Where the prototype and this document differ, this document holds.
