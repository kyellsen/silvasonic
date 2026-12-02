"""Rebuild the lost webmock-designs folder of session 84bc6dfe from its transcripts."""
import glob, json, sys
from pathlib import Path

PROJ = Path("/var/home/kyellsen/.claude/projects/-var-home-kyellsen-code-apps-silvasonic")
SID = "84bc6dfe-3104-4fe5-adc2-874456dfc35e"
OUT = Path("/var/tmp/silvasonic-mock/webmock-designs")
WANT = ("shared/", "build.py", "src/station.html", "src/kit.html", "BRIEF-station.md")

ops = []
files = [PROJ / f"{SID}.jsonl"] + sorted(PROJ.glob(f"{SID}/**/*.jsonl"))
for f in files:
    ts = ""
    for n, line in enumerate(open(f, errors="ignore")):
        if "webmock-designs" not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        ts = d.get("timestamp") or ts
        cont = d.get("message", {}).get("content")
        if not isinstance(cont, list):
            continue
        for c in cont:
            if c.get("type") != "tool_use":
                continue
            inp, name = c.get("input", {}), c.get("name")
            if name in ("Write", "Edit") and "webmock-designs/" in inp.get("file_path", ""):
                rel = inp["file_path"].split("webmock-designs/")[1]
                if rel.startswith(WANT):
                    ops.append((ts, f.name, n, name, rel, inp, c.get("id")))
            elif name == "Bash" and "webmock-designs" in inp.get("command", ""):
                cmd = inp["command"]
                if any(k in cmd for k in ("shared/data.js", "shared/viz.js", "shared/icons.js", "station.html")) and any(k in cmd for k in ("<<", "sed -i", ".write_text", "> ")):
                    ops.append((ts, f.name, n, "Bash", "", inp, c.get("id")))

# Drop tool calls whose result was an error (rejected edits).
errors = set()
for f in files:
    for line in open(f, errors="ignore"):
        if '"is_error":true' not in line and '"is_error": true' not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        cont = d.get("message", {}).get("content")
        if isinstance(cont, list):
            for c in cont:
                if c.get("type") == "tool_result" and c.get("is_error"):
                    errors.add(c.get("tool_use_id"))

ops.sort(key=lambda o: (o[0], o[1], o[2]))
mode = sys.argv[1] if len(sys.argv) > 1 else "list"
for ts, fname, n, name, rel, inp, tid in ops:
    bad = tid in errors
    if name == "Bash":
        print(f"{ts[:19]} BASH {'(errored) ' if bad else ''}{fname[-12:-6]} :: {inp['command'][:160]!r}")
        if mode == "bash":
            print(inp["command"][:3000]); print("-----")
        continue
    if bad:
        print(f"{ts[:19]} skip errored {name} {rel}")
        continue
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if name == "Write":
        p.write_text(inp["content"]); status = f"write {len(inp['content'])}"
    else:
        t = p.read_text() if p.exists() else ""
        old, new = inp["old_string"], inp["new_string"]
        k = t.count(old)
        if k == 0:
            status = "EDIT MISS"
        else:
            t = t.replace(old, new) if inp.get("replace_all") else t.replace(old, new, 1)
            p.write_text(t); status = f"edit ok ({k})"
    print(f"{ts[:19]} {name} {rel}: {status}")
