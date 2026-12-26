"""Colour fenced code blocks while the page is rendered.

Pygments adds the colour classes on the server, so neither the wiki nor the
public site loads a highlighter from anywhere; ``static/code.css`` styles them.
An operator who configures a highlighter in ``mkdocs.yml`` keeps their own.
"""

from __future__ import annotations

from collections.abc import Iterable

_OWN_HIGHLIGHTERS = ("codehilite", "pymdownx.highlight", "pymdownx.superfences")
# No guessing: a block that names no language stays plain.
OPTIONS = {"guess_lang": False}


def configures_highlighting(names: Iterable[object]) -> bool:
    return any(
        str(name).endswith(highlighter) or str(name).startswith("markdown.extensions.codehilite")
        for name in names
        for highlighter in _OWN_HIGHLIGHTERS
    )
