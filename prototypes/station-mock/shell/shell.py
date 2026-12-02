"""Build the shell variant of the station mock from the chart-colour variant.

Reads webmock-designs/src/station-diagrammfarben.html (restyle.py --charts), applies a few exact
replacements, and injects shell.css and shell.js. Writes webmock-designs/src/station-geruest.html.
Run: python3 shell.py && python3 ../webmock-designs/build.py
"""
from pathlib import Path

HERE = Path(__file__).parent
SRC = HERE.parent / "webmock-designs" / "src" / "station-diagrammfarben.html"
OUT = HERE.parent / "webmock-designs" / "src" / "station-geruest.html"

PATCHES = [
    ("<title>Silvasonic Station Diagrammfarben</title>", "<title>Silvasonic Station Gerüst</title>"),
    # A range of its own may start and end at any time of day.
    ("if (k === 'eigen') { const b = RB('eigen'); return F.dm(b.t0) + ' – ' + F.dm(b.t1 - 1); }", "if (k === 'eigen') return ownLabel();"),
    # A selection belongs to its page: leaving the page closes the inspector.
    ("const changed = !ST.route || ST.route.v !== r.v || JSON.stringify(ST.route) !== JSON.stringify(r);",
     "const changed = !ST.route || ST.route.v !== r.v || JSON.stringify(ST.route) !== JSON.stringify(r); if (changed && !r.det && WIDE) { ST.sel = null; ST.inspDrawer = false; } if (r.det && ST.sel) { ST.inspOn = true; ST.inspDrawer = true; }"),
    # Heat map: a cell opens its hour in the inspector.
    ("""'" height="' + (ch - 2) + '" rx="3" style="fill:var(--seq-' + lv + ')"><title>'""",
     """'" height="' + (ch - 2) + '" rx="3"' + (o.days ? ' class="pick-cell" data-act="sel" data-sel="cell:' + o.days[r] + '-' + k + '"' : '') + ' style="fill:var(--seq-' + lv + ')"><title>'"""),
    ("heatSeq(mat, rows.map(dl), { cell: 22 })", "heatSeq(mat, rows.map(dl), { cell: 22, days: rows })"),
    # Day bars and weather points can be picked.
    ("highlight: 6, h: 170, label: t('stt.div') })", "highlight: 6, h: 170, label: t('stt.div'), pick: (i) => 'day:' + i })"),
    ("highlight: 6, h: 170, label: t('stt.effort') })", "highlight: 6, h: 170, label: t('stt.effort'), pick: (i) => 'day:' + i })"),
    ("every: 8, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°' })", "every: 8, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°', pick: (i) => 'wx:h' + i })"),
    ("every: days > 7 ? 5 : 1, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°' })", "every: days > 7 ? 5 : 1, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°', pick: (i) => 'wx:d' + (30 - days + i) })"),
    # Dawn chorus and arrival charts: a dot opens the species.
    ("""g += '<circle cx="' + x + '" cy="' + y + '" r="6" style="fill:' + c + '"/>' + '<text x="'""",
     """g += '<circle cx="' + x + '" cy="' + y + '" r="6" style="fill:' + c + '"/><circle class="pick-hit" data-act="sel" data-sel="sp:' + r.s.id + '" cx="' + x + '" cy="' + y + '" r="12"><title>' + esc(spName(r.s)) + '</title></circle>' + '<text x="'"""),
    ("""';stroke:var(--g-base);stroke-width:2"/>'; });""",
     """';stroke:var(--g-base);stroke-width:2"/><circle class="pick-hit" data-act="sel" data-sel="sp:' + s.id + '" cx="' + X(s.firstSeen) + '" cy="' + y + '" r="12"><title>' + esc(spName(s)) + '</title></circle>'; });"""),
    # Timeline: gaps and events can be selected; a click on them does not start a drag.
    ("""micGaps(m).forEach((gp) => { const a = Math.max(t0, gp.a), c = Math.min(t1, gp.b); if (c < a) return; g += '<rect x="'""",
     """micGaps(m).forEach((gp, gi) => { const a = Math.max(t0, gp.a), c = Math.min(t1, gp.b); if (c < a) return; g += '<rect class="pick-gap" data-act="sel" data-sel="gap:' + m.id + '~' + gi + '" x="'"""),
    ("if (e.button !== 0 || e.target.closest('.tl-ev')) return;", "if (e.button !== 0 || e.target.closest('.tl-ev,[data-sel]')) return;"),
    ("""data-act="tlEv" data-i="' + i + '\"""", """data-act="tlEv" data-i="' + i + '" data-sel="ev:' + i + '\""""),
    # Log lines open their fields.
    ("""const logLine = (l) => '<div class="ln ' + l.level + '"><span class="t">'""",
     """const logLine = (l) => '<div class="ln ' + l.level + ' pickable" data-act="sel" data-sel="log:' + logU(l) + '" tabindex="0" aria-selected="false"><span class="t">'"""),
]

text = SRC.read_text()
for old, new in PATCHES:
    assert text.count(old) == 1, (text.count(old), old)
    text = text.replace(old, new)

css, js = (HERE / "shell.css").read_text(), (HERE / "shell.js").read_text()
head_end = text.index("</style>")
text = text[:head_end] + css + text[head_end:]
boot = "/* ---------- 16. boot ---------- */"
assert text.count(boot) == 1
text = text.replace(boot, js + "\n" + boot)
OUT.write_text(text)
print("shell", len(text))
