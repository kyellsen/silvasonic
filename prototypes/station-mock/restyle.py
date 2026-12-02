"""Move the restored station mock from its Nordlicht tokens to arbo_design's."""
import re
import sys
from pathlib import Path

from arbo_design.color import oklch
from arbo_design.tokens import DARK, LIGHT, RAMP_STEPS, SERIES, Theme

SRC = Path("/var/tmp/silvasonic-mock/station.orig.html")
#: --charts: the variant with arbo_design's chart series and sequential ramp, for comparison.
CHARTS = "--charts" in sys.argv[1:]
OUT = Path("/var/tmp/silvasonic-mock/webmock-designs/src") / ("station-diagrammfarben.html" if CHARTS else "station.html")
SERIES_OF = {name: index for index, (name, _, _) in enumerate(SERIES, start=1)}

GROUPS = {  # species group -> data colour
    "voegel": "cornflower", "fledermaeuse": "violet", "insekten": "gold", "amphibien": "emerald",
    "saeuger": "amber", "anthropophonie": "slate", "geophonie": "teal",
}
#: Area of a screen -> data colour it wears (arbo_design AREAS, confirmed 2026-11-12).
AREAS = {"silvasonic": "magenta", "umwelt": "teal", "station": "slate"}


def mapping(t: Theme) -> dict[str, str]:
    dark = t.name == "dark"
    m = {
        "bg": t["bg"], "surface-1": t["surface"], "surface-2": t["surface-2"], "surface-3": t["surface-3"],
        "text": t["text"], "text-muted": t["text-muted"], "line": t["border"], "line-strong": t["border-strong"],
        "brand": t["primary"], "brand-ink": t["primary-ink"], "brand-soft": t["primary-soft"], "brand-text": t["primary-text"],
        "good": t["success-text"], "good-soft": t["success-soft"], "warn": t["warning-text"], "warn-soft": t["warning-soft"],
        "warn-fill": t["warning"], "warn-ink": t["warning-ink"], "bad": t["danger-text"], "bad-soft": t["danger-soft"],
        "info": t["info-text"], "info-soft": t["info-soft"], "focus": t["focus"],
    }
    m["accent-3"] = t["primary"]; m["accent-3-ink"] = t["primary-ink"]
    m["accent-3-soft"] = t["primary-soft"]; m["accent-3-text"] = t["primary-text"]
    for group, cat in GROUPS.items():
        m[f"grp-{group}-base"] = t[f"cat-{cat}-text"]; m[f"grp-{group}-ink"] = t["surface"]
        m[f"grp-{group}-soft"] = t[f"cat-{cat}-soft"]; m[f"grp-{group}-text"] = t[f"cat-{cat}-text"]
    if CHARTS:  # species groups wear the chart series of their hue; noise from people is the rest series
        for group, cat in GROUPS.items():
            m[f"grp-{group}-base"] = t["chart-other"] if cat == "slate" else t[f"chart-{SERIES_OF[cat]}"]
    # Sequential ramp for heat maps: step 0 sits next to the surface, step 8 is the strongest.
    for i in range(0 if not CHARTS else 9, 9):
        f = i / 8
        light = (0.22 + 0.71 * f) if dark else (0.95 - 0.67 * f)
        chroma = 0.03 + 0.13 * (1 - abs(2 * f - 1) ** 2) * 0.9
        m[f"seq-{i}"] = oklch(light, chroma, 245 + 14 * (f if not dark else 1 - f))
    # Spectrogram scale, monotonic in lightness. Dark: night to cornflower to pink, the family's aurora.
    spectro = (
        [(0.06, 0.02, 259), (0.25, 0.10, 262), (0.50, 0.16, 255), (0.68, 0.17, 300), (0.84, 0.13, 335), (0.97, 0.02, 335)]
        if dark else
        [(0.985, 0.005, 250), (0.86, 0.06, 245), (0.66, 0.14, 247), (0.44, 0.17, 258), (0.20, 0.06, 259), (0.20, 0.06, 259)]
    )
    for i, (lightness, chroma, hue) in enumerate(spectro):
        m[f"spectro-{i}"] = oklch(lightness, chroma, hue)
    if CHARTS:  # seq-0 is "nothing recorded"; seq-1 to seq-7 are arbo_design's ramp
        m["seq-0"] = t["surface-2"]
        for i in range(1, 9):
            m[f"seq-{i}"] = t[f"seq-{min(i, RAMP_STEPS)}"]
    out = {k: v.css() for k, v in m.items()}
    for n in ("accent-1", "accent-2"):  # both accents follow the one area colour of the screen
        out[n] = "var(--area-text)"; out[f"{n}-ink"] = t["surface"].css()
        out[f"{n}-soft"] = "var(--area-soft)"; out[f"{n}-text"] = "var(--area-text)"
    for key, cat in AREAS.items():
        out[f"area-{key}"] = t[f"cat-{cat}"].css()
        out[f"area-{key}-soft"] = t[f"cat-{cat}-soft"].css(); out[f"area-{key}-text"] = t[f"cat-{cat}-text"].css()
    out["brand-from"] = t["brand-from"].css(); out["brand-to"] = t["brand-to"].css()
    return out


def restyle(block: str, t: Theme, *, first: bool) -> str:
    for name, value in mapping(t).items():
        pattern = re.compile(rf"--{re.escape(name)}:[^;]*;")
        if pattern.search(block):
            block = pattern.sub(f"--{name}:{value};", block, count=1)
        elif name in ("brand-from", "brand-to") or name.startswith("area-"):
            block = block.replace("--bg:", f"--{name}:{value};--bg:", 1)
        else:
            raise SystemExit(f"token --{name} not found in the {t.name} block")
    block = re.sub(r"(oklch\([0-9.]+% [0-9.]+) 200( ?/)", r"\1 255\2", block)  # glass tints: cool, not teal
    if first:
        block, n = re.subn(r"--grad-marke-display:[^;]*;", "--grad-marke-display:linear-gradient(90deg in oklch, var(--brand-from), var(--brand-to));", block)
        assert n == 1
        block, n = re.subn(r"--grad-aurora-feld:[^;]*;", "--grad-aurora-feld:none;", block)
        assert n == 1
    return block


AREA_RULES = "".join(
    f'{sel}{{--area:var(--area-{key});--area-soft:var(--area-{key}-soft);--area-text:var(--area-{key}-text)}}\n'
    for sel, key in [(":root", "silvasonic"), (':root[data-area="umwelt"]', "umwelt"), (':root[data-area="station"]', "station")]
)

text = SRC.read_text()
a = text.index(":root{\n")
b = text.index("@media (prefers-color-scheme:dark){:root:not(")
c = text.index(':root[data-theme="dark"]{')
d = text.index("@media (pointer:coarse)")
text = (text[:a] + restyle(text[a:b], LIGHT, first=True) + restyle(text[b:c], DARK, first=False)
        + restyle(text[c:d], DARK, first=False) + AREA_RULES + text[d:])
text = text.replace("/* ===== 1. Tokens: Nordlicht (ds-data.json → nordlicht.themes) ===== */",
                    "/* ===== 1. Tokens: arbo_design (generated values; area colour of Silvasonic: magenta) ===== */")
VZ_JS = r"""/* Charts are drawn at the width of their container: a first pass at the default width, a second at the measured one. */
let VZ_I = 0, VZ_FIT = null, VZ_LAST = '';
function vzw(def) { const i = VZ_I++, w = (VZ_FIT && VZ_FIT[i]) || def; VZ_LAST = 'data-vz="' + i + '" data-vw="' + w + '"'; return w; }
function vzt() { return VZ_LAST; }
function tkn(step, need) { return Math.max(1, Math.ceil(need / Math.max(1, step))); }
function vzFit(m, v) {
  const fit = {}; let need = false;
  m.querySelectorAll('svg[data-vz]').forEach((s) => { const rw = s.getBoundingClientRect().width, w0 = +s.dataset.vw; if (rw > 40 && Math.abs(rw - w0) / w0 > 0.1) { fit[s.dataset.vz] = Math.max(180, Math.min(1100, Math.round(rw))); need = true; } });
  if (need) { VZ_I = 0; VZ_FIT = fit; m.innerHTML = v.render(); VZ_FIT = null; }
}
(function () {
  const lw = (ls) => 10 + 6.4 * Math.max.apply(null, [1].concat((ls || []).map((x) => String(x).length)));
  const wrap = (k, def, tune) => { const f = V[k]; V[k] = (o) => { const own = !o.w, w = own ? vzw(def) : o.w, tag = own ? vzt() : '', p = Object.assign({}, o, { w }); tune(p, w); const s = f(p); return tag ? s.replace('<svg ', '<svg ' + tag + ' ') : s; }; };
  wrap('line', 640, (p, w) => { const n = p.series[0].values.length; p.every = Math.max(p.every || Math.ceil(n / 6), tkn((w - 66) / Math.max(1, n - 1), lw(p.labels))); });
  wrap('bars', 640, (p, w) => { const n = p.values.length; if (!p.labels) p.labels = p.values.map((_, i) => String(i)); p.every = Math.max(p.every || 1, tkn((w - 34) / n, lw(p.labels))); });
  wrap('heat', 640, (p, w) => { const cols = p.matrix[0].length, L = p.left == null ? 64 : p.left; p.colEvery = Math.max(p.colEvery || 3, tkn((w - L - 4) / cols, 22)); });
})();
"""

# Optimisations on top of the token swap. Each is an exact replacement that must hit once.
PATCHES = [
    # Top bar: status pills never shrink; the search field gives way first and collapses to its icon.
    (".pills{display:flex;gap:6px;min-width:0}", ".pills{display:flex;gap:6px;flex:none}"),
    (".brand{display:flex;align-items:center;gap:10px;min-width:0;color:var(--text);flex:0 1 auto}",
     ".brand{display:flex;align-items:center;gap:10px;min-width:0;max-width:300px;color:var(--text);flex:none}\n.brand .bt{min-width:0}"),
    ("min-width:0;flex:0 1 260px;color:var(--text);font-size:14px}", "min-width:44px;overflow:hidden;flex:0 400 260px;color:var(--text);font-size:14px}"),
    (".searchbtn span{flex:1;text-align:left;", ".searchbtn span{flex:1 1 auto;min-width:0;text-align:left;"),
    ("@media (max-width:1359px){.pill .pt{display:none}.pill{padding:0 9px}.pill.rec .pt{display:inline}}",
     "@media (max-width:1519px){.pill .pt{display:none}.pill{padding:0 9px}.pill.rec .pt{display:inline}.searchbtn kbd{display:none}}\n"
     "@media (max-width:1279px){.searchbtn{flex:0 0 auto}.searchbtn span{display:none}}"),
    # The area colour says where the user is: logo tile, active entry of the navigation, active tab.
    (".mark{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:var(--brand-soft);color:var(--brand-text);flex:none}",
     ".mark{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:var(--area-soft);color:var(--area-text);flex:none}"),
    ("width:3px;border-radius:0 3px 3px 0;background:var(--brand)}", "width:3px;border-radius:0 3px 3px 0;background:var(--area)}"),
    (".tab .tdot{", ".tab[aria-current=\"page\"] .ico{color:var(--area-text)}\n.tab .tdot{"),
    ("  const v = VIEWS[ST.route.v], bare = !!v.bare, w = isWide();\n  if (w !== WIDE",
     "  const v = VIEWS[ST.route.v], bare = !!v.bare, w = isWide();\n"
     "  document.documentElement.dataset.area = { umwelt: 'umwelt', station: 'station', einstellungen: 'station', info: 'station' }[ST.route.v] || 'silvasonic';\n"
     "  if (w !== WIDE"),
    ('consolidated click prototype · direction "Nordlicht"', 'consolidated click prototype · colours from arbo_design'),
    # The area colour marks, it never acts: playing a clip is an action, so it wears the action blue.
    ("background:var(--accent-1-soft);color:var(--accent-1-text);flex:none;transition", "background:var(--brand-soft);color:var(--brand-text);flex:none;transition"),
    (".play:hover{background:oklch(from var(--accent-1-soft) calc(l - .04) c h)}", ".play:hover{background:oklch(from var(--brand-soft) calc(l - .04) c h)}"),
    # Charts are drawn at the width of the card they sit in, so their labels keep their size.
    ("const S = window.SILVA, V = window.VIZ, I = window.ICON;\n", "const S = window.SILVA, V = window.VIZ, I = window.ICON;\n" + VZ_JS),
    ("  m.innerHTML = v.render(); if (!WIDE && v.back", "  VZ_I = 0; VZ_FIT = null; m.innerHTML = v.render(); vzFit(m, v);\n  if (!WIDE && v.back"),
    ("const cols = m[0].length, w = 720, L0 = 70,", "const cols = m[0].length, w = vzw(720), vzA = vzt(), L0 = 86,"),
    ("""  return '<svg viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || t('stt.heat'))""",
     """  return '<svg ' + vzA + ' viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || t('stt.heat'))"""),
    ("const w = 680, rh = o.rh || 28, L0 = 170, R0 = 24,", "const w = vzw(680), vzA = vzt(), rh = o.rh || 28, L0 = w < 480 ? 128 : 170, R0 = 24,"),
    ("""y2="' + (h - 4) + '" style="stroke:var(--line)"/><text x="' + X(v) + '" y="14\"""",
     """y2="' + (h - 4) + '" style="stroke:var(--line)"/>' + ((Math.abs(v) / 30) % tkn((w - L0 - R0) / 9, 36) ? '' : '<text x="' + X(v) + '" y="14\""""),
    ("""(v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v) + '</text>';""", """(v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v) + '</text>');"""),
    ("""'<svg class="chorus" viewBox="0 0 '""", """'<svg class="chorus" ' + vzA + ' viewBox="0 0 '"""),
    ("t1 = S.now(), w = 680, L0 = 170, rh = 26,", "t1 = S.now(), w = vzw(680), vzA = vzt(), L0 = w < 480 ? 128 : 170, rh = 26,"),
    ("""y1="20" y2="' + h + '" style="stroke:var(--line)"/><text x="' + X(ts) + '" y="13\"""",
     """y1="20" y2="' + h + '" style="stroke:var(--line)"/>' + (Math.round((ts - t0) / (7 * D)) % tkn(X(t0 + 7 * D) - X(t0), 54) ? '' : '<text x="' + X(ts) + '" y="13\""""),
    ("""esc(F.dm(ts)) + '</text>';\n  birds.forEach""", """esc(F.dm(ts)) + '</text>');\n  birds.forEach"""),
    ("""'<svg viewBox="0 0 ' + w + ' ' + (h + 6) + '\"""", """'<svg ' + vzA + ' viewBox="0 0 ' + w + ' ' + (h + 6) + '\""""),
    ("const bats = pool('bat'), w = 680, L0 = 190, rh = 34,", "const bats = pool('bat'), w = vzw(680), vzA = vzt(), L0 = w < 480 ? 150 : 190, rh = 34,"),
    ("""y1="22" y2="' + h + '" style="stroke:var(--line)"/><text x="' + X(k) + '" y="14\"""",
     """y1="22" y2="' + h + '" style="stroke:var(--line)"/>' + ((k / 10 - 1) % tkn(X(20) - X(10), 30) ? '' : '<text x="' + X(k) + '" y="14\""""),
    ("""">' + k + '</text>';\n  bats.forEach""", """">' + k + '</text>');\n  bats.forEach"""),
    ("""'<svg viewBox="0 0 ' + w + ' ' + (h + 8) + '\"""", """'<svg ' + vzA + ' viewBox="0 0 ' + w + ' ' + (h + 8) + '\""""),
    # A value label that would leave the chart on the right stands left of its dot.
    ("""'<text x="' + (x + 10) + '" y="' + (y + 4) + '\"""", """'<text x="' + (x > w - 100 ? x - 10 : x + 10) + '"' + (x > w - 100 ? ' text-anchor="end"' : '') + ' y="' + (y + 4) + '\""""),
    ("""<text x="390" y="208" text-anchor="end" style="font:11px var(--font-data)""", """<text x="390" y="210" text-anchor="end" style="font:13px var(--font-data)"""),
    ("""<text x="44" y="18" style="font:11px var(--font-data)""", """<text x="46" y="20" style="font:13px var(--font-data)"""),
    # Phone shell: two-column card rows stack, long file names wrap, the slide-in never widens the page.
    (".g2{grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr))}",
     ".g2{grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr))}\n"
     '#app.c .grid[style*="grid-template-columns:minmax(0"]{grid-template-columns:minmax(0,1fr)!important}\n'
     "#app.c #main{overflow-x:clip}\n.li .tx{min-width:0}\n.li .tx b.mono{overflow-wrap:anywhere}"),
    # A list never grows wider than its card: long rows shorten with an ellipsis.
    ('.lst{display:grid}', '.lst{display:grid;grid-template-columns:minmax(0,1fr)}'),
] + ([
    # Seven levels instead of eight: the ramp of arbo_design has seven steps.
    ("const lv = v ? 1 + Math.min(7, Math.floor(Math.pow(v / mx, 0.7) * 8)) : 0;",
     "const lv = v ? 1 + Math.min(6, Math.floor(Math.pow(v / mx, 0.7) * 7)) : 0;"),
    ("[0, 1, 2, 3, 4, 5, 6, 7, 8].map((i) => '<span class=\"sq\" style=\"background:var(--seq-' + i + ')\"></span>')",
     "[0, 1, 2, 3, 4, 5, 6, 7].map((i) => '<span class=\"sq\" style=\"background:var(--seq-' + i + ')\"></span>')"),
    # A chart colour marks; where a surface carries text, the group's deep text colour stays.
    (".gswitch .seg button[aria-pressed=\"true\"]{background:var(--g-base,var(--text));",
     ".gswitch .seg button[aria-pressed=\"true\"]{background:var(--g-text,var(--text));"),
    ("linear-gradient(165deg, oklch(from var(--g-base) l c h / 0.72) 0%, oklch(from var(--g-base) l c h / 0.28) 45%",
     "linear-gradient(165deg, oklch(from var(--g-text) l c h / 0.72) 0%, oklch(from var(--g-text) l c h / 0.28) 45%"),
    ("<title>Silvasonic Station</title>", "<title>Silvasonic Station Diagrammfarben</title>"),
] if CHARTS else [])
for old, new in PATCHES:
    assert text.count(old) == 1, old
    text = text.replace(old, new)
OUT.write_text(text)
print("restyled", len(text))
