// A pure single-page app (ADR-0036): nothing renders on a server, and
// adapter-static writes only the fallback page.
export const ssr = false;
export const prerender = false;
