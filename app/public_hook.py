"""MkDocs hook for the public build: put the Home widgets on the home page.

This file is copied into the staged source and run by ``mkdocs build``, so it
must not import anything from ``app``.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

WIDGETS_FILE = "public_widgets.html"
_PLACEHOLDER = re.compile(r'(href|src)="/__unstacked__/([^"#?]*)([^"]*)"')
_ANCHOR = re.compile(r'<section class="public-widget [^"]*" id="([^"]+)"')

_book_pages: list[str] = []


def on_nav(nav, config, files):
    _book_pages[:] = [page.file.src_uri for page in nav.pages]
    return nav


def on_page_content(html, page, config, files):
    if page.file.src_uri != "index.md":
        return None
    widgets = (Path(config.config_file_path).parent / WIDGETS_FILE).read_text(encoding="utf-8")

    def resolve(match):
        attribute, target, suffix = match[1], unquote(match[2]), match[3]
        if files.get_file_from_path(target) is None:
            # A book: its index page, else its first page in menu order.
            pages = [f"{target}/index.md", *_book_pages]
            target = next(
                (
                    path
                    for path in pages
                    if path.startswith(f"{target}/") and files.get_file_from_path(path)
                ),
                target,
            )
        found = files.get_file_from_path(target)
        return f'{attribute}="{found.url if found else "."}{suffix}"'

    # A widget's anchor is fixed, so a body heading with the same id gives way.
    anchors = set(_ANCHOR.findall(widgets))
    for anchor in anchors:
        html = re.sub(rf'(<h[1-6] id="){re.escape(anchor)}"', rf'\g<1>{anchor}-text"', html)
    pending = list(page.toc)
    while pending:
        item = pending.pop()
        if item.id in anchors:
            item.id = f"{item.id}-text"
        pending.extend(item.children)
    return html + _PLACEHOLDER.sub(resolve, widgets)
