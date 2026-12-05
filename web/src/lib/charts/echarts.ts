// Apache ECharts as the app loads it (ADR-0036: dashboard and statistics
// charts): the parts its charts use, imported from `echarts/core` on the
// first chart, and the two themes of the design tokens, one per colour
// scheme. A canvas resolves no custom property, so the token package ships
// the colours as values; no chart file holds a colour of its own.
import themes from "arbo-design/echarts.json";
import type { Scheme } from "#lib/theme/theme.ts";

type Core = typeof import("echarts/core");
export type EChart = import("echarts/core").EChartsType;
export type ChartOption = import("echarts/core").EChartsCoreOption;

const THEME_NAMES: Record<Scheme, string> = { light: "arbo-light", dark: "arbo-dark" };

let loading: Promise<Core> | null = null;

function load(): Promise<Core> {
  loading ??= Promise.all([
    import("echarts/core"),
    import("echarts/charts"),
    import("echarts/components"),
    import("echarts/renderers"),
  ]).then(([core, charts, components, renderers]) => {
    core.use([
      charts.BarChart,
      charts.HeatmapChart,
      components.GridComponent,
      components.TooltipComponent,
      components.VisualMapComponent,
      renderers.SVGRenderer,
    ]);
    core.registerTheme(THEME_NAMES.light, themes.light);
    core.registerTheme(THEME_NAMES.dark, themes.dark);
    return core;
  });
  return loading;
}

/** Makes a chart in an element, in the theme of a colour scheme. */
export async function makeChart(element: HTMLElement, scheme: Scheme): Promise<EChart> {
  const core = await load();
  return core.init(element, THEME_NAMES[scheme], { renderer: "svg" });
}

/** The colour scale of the token package for a scheme, lowest value first (`seq-1` to `seq-7`). */
export function sequentialColours(scheme: Scheme): string[] {
  return themes[scheme].visualMap.inRange.color;
}
