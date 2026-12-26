"""MkDocs hook for the public build's lab theme: page layout.

This file is copied into the staged source and run by ``mkdocs build``, so it
must not import anything from ``app``. It only wraps what a page already holds:

* Home: a picture at the top, with the lines under it that start with a link,
  becomes a side column; ``###`` heading and list pairs that follow each other
  sit side by side; every ``##`` heading starts a section.
* Other pages: tags are listed, and a closing block that starts with a picture
  after a horizontal rule becomes an author card.
"""

from __future__ import annotations

import re
from html import escape

_PROFILE = re.compile(r"\s*<p><img [^>]*></p>(?:\s*<p><a [^>]*>(?:(?!</p>).)*</p>)*", re.S)
_PAIR = r"<h3[^>]*>(?:(?!</h3>).)*</h3>\s*<ul>(?:(?!<ul|</ul>).)*</ul>"
_COLUMNS = re.compile(rf"(?:{_PAIR}\s*){{2,}}", re.S)
_AUTHOR = re.compile(r"<hr />\s*<p><img ")


def on_nav(nav, config, files):
    """List the books for the header: MkDocs sections, linked to their first page."""

    def first_page(item):
        if item.is_page:
            return item
        return next(filter(None, map(first_page, item.children or [])), None)

    books = []
    for item in nav.items:
        if item.is_section and (page := first_page(item)):
            books.append({"title": item.title, "url": page.file.url})
    config.extra["unstacked_books"] = books
    return nav


def on_page_content(html, page, config, files):
    if page.file.src_uri == "index.md":
        return _home(html)
    return _page(html, page.meta.get("tags"))


def _columns(match):
    pairs = re.findall(_PAIR, match[0], re.S)
    columns = "".join(f"<div>\n{pair}\n</div>\n" for pair in pairs)
    return f'<div class="cols">\n{columns}</div>\n'


def _home(html):
    profile = _PROFILE.match(html)
    rest = html[profile.end() :] if profile else html
    intro, *sections = re.split(r"(?=<h2[ >])", _COLUMNS.sub(_columns, rest))
    parts = []
    if profile:
        parts.append(
            f'<section class="about">\n<div class="profile">\n{profile[0].strip()}\n</div>\n'
            f"<div>\n{intro.strip()}\n</div>\n</section>"
        )
    elif intro.strip():
        parts.append(f"<section>\n{intro.strip()}\n</section>")
    parts += [f"<section>\n{section.strip()}\n</section>" for section in sections]
    return "\n".join(parts)


def _page(html, tags):
    author = ""
    start = html.rfind("<hr />")
    if start >= 0 and _AUTHOR.match(html, start):
        html, author = html[:start], html[start + len("<hr />") :]
        author = f'\n<aside class="author">\n{author.strip()}\n</aside>'
    if isinstance(tags, list) and tags:
        items = "".join(f"<li>{escape(str(tag))}</li>" for tag in tags)
        html += f'\n<ul class="tags" aria-label="Tags">{items}</ul>'
    return html + author
