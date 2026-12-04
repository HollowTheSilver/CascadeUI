"""Build hooks for the docs site.

Every image after a page's first loads lazily, as it nears the viewport, so the animations further down a
page do not load with it. A page whose local images total more than PAGE_IMAGE_BUDGET bytes logs a
warning, which fails a strict build.
"""

import logging
import os
import posixpath
import re
from urllib.parse import unquote

log = logging.getLogger("mkdocs.hooks.images")

# The heaviest page loaded 1.36 MB of images when this was set (Files and Media, 2026-11-25).
PAGE_IMAGE_BUDGET = 2_000_000

_IMG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SRC = re.compile(r'\bsrc="([^"]+)"', re.IGNORECASE)
_by_dest = {}


def on_files(files, config):
    _by_dest.clear()
    _by_dest.update((f.dest_uri, f) for f in files)
    return files


def on_page_content(html, page, config, files):
    base = posixpath.dirname(page.file.dest_uri)
    seen, total, first = set(), 0, True

    def tag(match):
        nonlocal total, first
        img = match.group(0)
        src = _SRC.search(img)
        if src and not src.group(1).startswith(("http:", "https:", "data:", "//")):
            dest = posixpath.normpath(posixpath.join(base, unquote(src.group(1))))
            found = _by_dest.get(dest)
            if found is not None and dest not in seen:
                seen.add(dest)
                total += os.path.getsize(found.abs_src_path)
        if first or "loading=" in img.lower():
            first = False
            return img
        return img[:4] + ' loading="lazy"' + img[4:]

    html = _IMG.sub(tag, html)
    if total > PAGE_IMAGE_BUDGET:
        log.warning(
            f"{page.file.src_uri} loads {total / 1e6:.2f} MB of images, over the "
            f"{PAGE_IMAGE_BUDGET / 1e6:g} MB budget in docs/hooks.py"
        )
    return html
