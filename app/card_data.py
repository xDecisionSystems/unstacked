"""The card source format, validated once for reading and writing.

A ``data-cards`` or ``switching-cards`` widget takes its content from two
front-matter keys of a Markdown page: ``widget`` (title, text, filters) and
``cards``. The renderer, the API, and the page editor all call this module, so
data that saves is data that renders.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.content import ContentError, ContentRepository
from app.nav import NavigationError, read_navigation
from app.paths import UnsafePath, normalize_relative_path, path_depth

CARD_DATA_KEYS = ("widget", "cards")
MAX_CARDS = 100
MAX_FILTERS = 20
MAX_LINK_NAME = 40


@dataclass(frozen=True)
class CardData:
    title: str | None
    text: str | None
    filters: list[dict[str, str]]
    cards: list[dict[str, Any]]
    continuous_scroll: bool = False


def parse_link_name(value: Any) -> str | None:
    """A source page's ``link_name``: its widget's optional label in the public menu.

    Returns ``None`` when absent and ``""`` when blank; raises ``ValueError``.
    """

    if value is None:
        return None
    if not isinstance(value, str) or not (value.strip() == "" or value.strip().isprintable()):
        raise ValueError("link_name must be one line of text")
    if len(value.strip()) > MAX_LINK_NAME:
        raise ValueError(f"link_name may be at most {MAX_LINK_NAME} characters")
    return value.strip()


def parse_include_in_menu(value: Any) -> bool | None:
    """A source page's ``include_in_menu``: whether its widget is in the public menu.

    Returns ``None`` when absent (which means no); raises ``ValueError``.
    """

    if value is None or isinstance(value, bool):
        return value
    raise ValueError("include_in_menu must be true or false")


def parse_card_data(widget: Any, cards: Any) -> CardData:
    """Check the shape of ``widget`` and ``cards``; raise ``ValueError`` if wrong.

    Card targets are returned normalized but are not looked up here; see
    :func:`resolve_card_target`.
    """

    if not isinstance(cards, list):
        raise ValueError("source page needs a 'cards' front-matter list")
    if len(cards) > MAX_CARDS:
        raise ValueError(f"source page may list at most {MAX_CARDS} cards")
    if widget is None:
        widget = {}
    if not isinstance(widget, dict):
        raise ValueError("source page 'widget' must be a mapping")
    title, text = widget.get("title"), widget.get("text")
    for name, value in (("title", title), ("text", text)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"widget {name} must be text")
    continuous = widget.get("continuous_scroll")
    if continuous is not None and not isinstance(continuous, bool):
        raise ValueError("widget continuous_scroll must be true or false")
    raw_filters = widget.get("filters", [])
    if not isinstance(raw_filters, list):
        raise ValueError("widget filters must be a list")
    if len(raw_filters) > MAX_FILTERS:
        raise ValueError(f"widget may have at most {MAX_FILTERS} filters")
    filters: list[dict[str, str]] = []
    filter_ids: set[str] = set()
    for item in raw_filters:
        if not isinstance(item, dict):
            raise ValueError("each widget filter must be a mapping")
        filter_id, filter_label = item.get("id"), item.get("label")
        if (
            not isinstance(filter_id, str)
            or not filter_id
            or not filter_id.replace("-", "").replace("_", "").isalnum()
            or filter_id in filter_ids
        ):
            raise ValueError("widget filters need unique letter, number, dash, or underscore ids")
        if not isinstance(filter_label, str) or not filter_label.strip():
            raise ValueError("widget filters need labels")
        filter_ids.add(filter_id)
        filters.append({"id": filter_id, "label": filter_label.strip()})
    parsed = [_parse_card(card, filter_ids) for card in cards]
    return CardData(title, text, filters, parsed, bool(continuous))


def _parse_card(card: Any, filter_ids: set[str]) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("each card must be a mapping")
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("each card needs a title")
    parsed: dict[str, Any] = {"title": title.strip()}
    for name in ("text", "label", "date"):
        value = card.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"card {name} values must be text")
        parsed[name] = value.strip() if value is not None else None
    card_filters = card.get("filters", [])
    if not isinstance(card_filters, list) or not all(
        isinstance(value, str) for value in card_filters
    ):
        raise ValueError("card filters must be a list of filter ids")
    if unknown := set(card_filters) - filter_ids:
        raise ValueError(f"card uses unknown filter '{sorted(unknown)[0]}'")
    url = card.get("url")
    if url is not None and (
        not isinstance(url, str) or not url.startswith(("https://", "http://"))
    ):
        raise ValueError("card links must use http or https")
    target = card.get("target")
    if target is not None:
        if not isinstance(target, str):
            raise ValueError("card targets must be book or page paths")
        try:
            target = normalize_relative_path(target)
        except UnsafePath as exc:
            raise ValueError("card targets must be book or page paths") from exc
    return {**parsed, "filters": card_filters, "url": url, "target": target}


def resolve_card_target(content: ContentRepository, target: str) -> str:
    """Return the app URL of a card's book or page target, which must exist."""

    if target.endswith(".md"):
        if path_depth(target) != 2:
            raise ValueError("page targets must look like research/project.md")
        try:
            content.read_page(target)
        except (ContentError, UnsafePath):
            raise ValueError("card target page could not be read") from None
        return f"/pages/{target.removesuffix('.md')}"
    if path_depth(target) != 1:
        raise ValueError("book targets must be a book path")
    try:
        read_navigation(content.docs / target / ".pages")
    except NavigationError:
        raise ValueError("card target book could not be read") from None
    return f"/books/{target}"
