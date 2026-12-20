"""Static asset cache-busting, HTML rendering, and zero-build visualizer bundling."""

from __future__ import annotations

import hashlib
import re

from plexcast.config import STATIC_DIR

_STATIC_REF_RE = re.compile(r'((?:src|href)="/car/(?:static/|visualizers\.bundle\.js)[^"?]*)(")')


def compute_asset_version() -> str:
    """Compute a short content hash across static CSS/JS assets for automatic cache-busting."""
    h = hashlib.sha256()
    if STATIC_DIR.exists():
        for p in sorted(STATIC_DIR.rglob("*")):
            if p.is_file() and p.suffix in (".css", ".js"):
                h.update(p.relative_to(STATIC_DIR).as_posix().encode("utf-8"))
                h.update(p.read_bytes())
    return h.hexdigest()[:8]


def build_visualizer_bundle() -> str:
    """Concatenate engine.js + all visualizer plugins into a single zero-build JS bundle."""
    viz_dir = STATIC_DIR / "js" / "visualizers"
    parts: list[str] = []
    engine = viz_dir / "engine.js"
    if engine.exists():
        parts.append(engine.read_text(encoding="utf-8").strip())
    if viz_dir.exists():
        for p in sorted(viz_dir.glob("*.js")):
            if p.name == "engine.js":
                continue
            parts.append(f"/* --- {p.name} --- */\n" + p.read_text(encoding="utf-8").strip())
    return "\n;\n".join(parts) + "\n"


def render_static_html(filename: str, *, include_diag: bool = False) -> str:
    ver = compute_asset_version()
    html = (STATIC_DIR / filename).read_text(encoding="utf-8")
    icons = STATIC_DIR / "icons.svg"
    if "{{INLINE_ICONS}}" in html and icons.exists():
        html = html.replace("{{INLINE_ICONS}}", icons.read_text(encoding="utf-8"))
    if "{{DIAG_SCRIPTS}}" in html:
        diag_tag = '<script defer src="/car/static/js/viz_diag.js"></script>' if include_diag else ""
        html = html.replace("{{DIAG_SCRIPTS}}", diag_tag)
    return _STATIC_REF_RE.sub(rf"\1?v={ver}\2", html)
