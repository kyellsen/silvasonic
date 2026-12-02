#!/usr/bin/env python3
"""Inline the shared kit into every page in src/ and write standalone pages to dist/.

Each src/*.html contains one marker line:  <!--@@SHARED@@-->
It is replaced by a single <script> holding assets (photos as data URIs), data.js,
viz.js and icons.js, in that order. Run:  python3 build.py
"""
import base64
import pathlib

ROOT = pathlib.Path(__file__).parent
MARK = "<!--@@SHARED@@-->"


def assets_js() -> str:
    imgs = {}
    for p in sorted((ROOT / "assets").glob("*.jpg")):
        imgs[p.stem] = "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()
    body = ",".join(f'"{k}":"{v}"' for k, v in imgs.items())
    return "window.SILVA_IMG={" + body + "};"


def main() -> None:
    parts = [assets_js()] + [(ROOT / "shared" / n).read_text() for n in ("data.js", "viz.js", "icons.js")]
    block = "<script>\n" + "\n".join(parts).replace("</script", "<\\/script") + "\n</script>"
    (ROOT / "dist").mkdir(exist_ok=True)
    for src in sorted((ROOT / "src").glob("*.html")):
        text = src.read_text()
        if MARK not in text:
            print(f"!! {src.name}: marker {MARK} missing")
            continue
        out = ROOT / "dist" / src.name
        out.write_text(text.replace(MARK, block))
        print(f"ok {src.name} -> dist/{src.name} ({out.stat().st_size // 1024} kB)")


if __name__ == "__main__":
    main()
