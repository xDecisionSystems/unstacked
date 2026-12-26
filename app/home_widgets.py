"""A small, explicit widget registry for the Home page.

``docs/index.md``'s front matter carries a ``widgets`` list; each entry is
``{"id": str, "type": str, "config": dict}`` (see
``plans/plan_editable_widget_home.md``).  This module renders only the
handful of widget types it explicitly knows about -- it is never an
arbitrary-code executor.  An entry with an unrecognized ``type`` renders
nothing, but it is never silently dropped: it is preserved byte-for-byte by
``ContentRepository.update_home_page`` (this module does no writing) and
surfaced here as an editor-visible :class:`WidgetError` instead of raising,
so one malformed or unknown entry never takes down the whole Home page.

This module deliberately does not import ``app.web``: it is a content/ACL
concern, reusable by any transport (web UI, a future API), not a
web-templating one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.acl import AuthorizationContext
from app.card_data import parse_card_data, resolve_card_target
from app.content import ContentError, ContentRepository
from app.nav import NavigationError, read_navigation
from app.paths import UnsafePath, normalize_relative_path, path_depth


def is_home_widget_source(path: str) -> bool:
    """Home widget sources inherit Home's permission, not a fake book ACL.

    ``ensure_widget_sources`` generates these under ``widget-sources/home-``
    when a Home widget has no author-chosen source page; they are Home's own
    content in every sense except path shape, so both the write path
    (``app.web``'s ``is_home_widget_source`` callers) and this read path
    must decide access against ``index.md`` rather than the literal path --
    which has no ACL rows of its own and would otherwise default-deny even a
    viewer who can read Home itself.
    """

    return path.startswith("widget-sources/home-") and path.endswith(".md")


@dataclass(frozen=True)
class WidgetEntry:
    """One validated, well-shaped ``widgets`` front-matter entry."""

    id: str
    type: str
    config: dict[str, Any]


@dataclass(frozen=True)
class RenderedWidget:
    """JSON/template-friendly output of one rendered widget slot.

    ``data`` is intentionally plain data (lists/dicts/strings/bools), never
    markup, so the UI layer can render it with whatever templates fit --
    this module has no opinion on HTML.
    """

    id: str
    type: str
    title: str
    data: dict[str, Any]


@dataclass(frozen=True)
class WidgetError:
    """One ``widgets`` entry this module could not render.

    ``entry_id`` is ``None`` when the entry was too malformed to even have a
    usable id (e.g. not a mapping, or missing ``id`` itself). Callers are
    expected to surface ``message`` to an editor rather than fail the page.
    """

    entry_id: str | None
    message: str


@dataclass(frozen=True)
class HomeWidgetsResult:
    """Everything a Home page render needs from one ``widgets`` value."""

    rendered: list[RenderedWidget]
    errors: list[WidgetError]


def parse_widget_entries(raw: Any) -> tuple[list[WidgetEntry], list[WidgetError]]:
    """Validate a page's raw ``widgets`` front-matter value.

    Never raises. ``raw`` is whatever ``ContentRepository.read_home_page``
    returned for the ``widgets`` metadata key -- possibly ``None`` (no
    widgets configured), possibly something malformed a hand-edit produced.
    A malformed list, a non-mapping entry, or a missing field each produce
    one :class:`WidgetError` rather than stopping the well-formed entries
    from parsing.
    """

    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [WidgetError(None, "'widgets' front matter must be a list")]
    entries: list[WidgetEntry] = []
    errors: list[WidgetError] = []
    for item in raw:
        if not isinstance(item, dict):
            errors.append(WidgetError(None, "a widget entry must be a mapping"))
            continue
        entry_id = item.get("id")
        entry_type = item.get("type")
        config = item.get("config", {})
        if not isinstance(entry_id, str) or not entry_id.strip():
            errors.append(WidgetError(None, "a widget entry is missing a string 'id'"))
            continue
        if not isinstance(entry_type, str) or not entry_type.strip():
            errors.append(WidgetError(entry_id, f"widget '{entry_id}' is missing a string 'type'"))
            continue
        if not isinstance(config, dict):
            errors.append(WidgetError(entry_id, f"widget '{entry_id}' has a non-mapping 'config'"))
            continue
        entries.append(WidgetEntry(id=entry_id, type=entry_type, config=config))
    return entries, errors


WidgetRenderer = Callable[[WidgetEntry, AuthorizationContext, ContentRepository], RenderedWidget]


def _humanize_slug(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").strip().title() or slug


def _describe_target(content: ContentRepository, target: str) -> dict[str, Any]:
    """Resolve one ``home_items()`` target's display shape.

    Mirrors the minimal lookup ``app/web.py``'s ``_container_title`` and
    ``_page_view`` already do for the tree/book views (a book's title comes
    from its ``.pages`` file, a page's from its own front matter) without
    importing anything from the web layer.
    """

    if target.endswith(".md"):
        slug = target.rsplit("/", 1)[-1].removesuffix(".md")
        try:
            metadata, _body, _raw = content.read_page(target)
        except (ContentError, UnsafePath):
            metadata = {}
        title = metadata.get("title")
        if not isinstance(title, str) or not title.strip():
            title = _humanize_slug(slug)
        card_image = metadata.get("card_image")
        return {
            "kind": "page",
            "target": target.removesuffix(".md"),
            "title": title,
            "card_image": card_image if isinstance(card_image, str) else None,
        }
    try:
        title = read_navigation(content.docs / target / ".pages").title
    except NavigationError:
        title = None
    return {
        "kind": "book",
        "target": target,
        "title": title if title else _humanize_slug(target),
        "card_image": None,
    }


def _render_featured(
    entry: WidgetEntry, authorization: AuthorizationContext, content: ContentRepository
) -> RenderedWidget:
    """Render one widget instance's own curated grid, filtered to what this user may read.

    Each ``featured`` widget instance curates its own grid, keyed by its own
    ``entry.id`` -- order matches ``content.home_items(entry.id)``'s stored
    order; a target the viewer cannot read is filtered out entirely rather
    than shown redacted. ``title`` comes from this instance's own
    ``config['title']`` (default ``""``, meaning no visible header) rather
    than a shared constant, since independent grids may each be named
    differently or left untitled.
    """

    items = [
        _describe_target(content, target)
        for target in content.home_items(entry.id)
        if authorization.policy.decide(target).can_read
    ]
    title = entry.config.get("title")
    return RenderedWidget(
        id=entry.id,
        type=entry.type,
        title=title.strip() if isinstance(title, str) else "",
        data={"items": items},
    )


def _render_data_cards(
    entry: WidgetEntry, authorization: AuthorizationContext, content: ContentRepository
) -> RenderedWidget:
    """Render generic cards declared in one permission-checked Markdown page.

    The source page uses front matter rather than an application table. Its
    ``widget`` mapping supplies the title, introductory text, and optional
    filters, while ``cards`` supplies the cards themselves. It can be a draft
    helper page; its book ACL still governs whether a Home viewer may see the
    card data.
    """

    source = entry.config.get("source")
    if not isinstance(source, str):
        raise ValueError("requires a Markdown source page")
    try:
        source = normalize_relative_path(source)
    except UnsafePath as exc:
        raise ValueError("has an invalid source page") from exc
    if not source.endswith(".md") or path_depth(source) not in {2, 3}:
        raise ValueError("source must be a Markdown page")
    read_target = "index.md" if is_home_widget_source(source) else source
    if not authorization.policy.decide(read_target).can_read:
        return RenderedWidget(id=entry.id, type=entry.type, title="", data={"items": []})
    try:
        metadata, _body, _raw = content.read_page(source)
    except (ContentError, UnsafePath):
        raise ValueError("source page could not be read") from None
    data = parse_card_data(metadata.get("widget"), metadata.get("cards"))
    items: list[dict[str, str | list[str] | None]] = []
    for card in data.cards:
        target = card.pop("target")
        card["target_url"] = None
        # The stored path, so the public build can drop cards it must not show.
        card["target_path"] = target
        if target is not None:
            url = resolve_card_target(content, target)
            if authorization.policy.decide(target).can_read:
                card["target_url"] = url
        items.append(card)
    widget_title, intro_text, filters = data.title, data.text, data.filters
    # Old layouts stored the heading and text on the widget entry itself.
    # Keep that small fallback so existing Home pages remain readable, but
    # newly-authored data-card widgets place all display data in this source.
    if widget_title is None:
        widget_title = entry.config.get("title")
    if intro_text is None:
        intro_text = entry.config.get("text")
    return RenderedWidget(
        id=entry.id,
        type=entry.type,
        title=widget_title.strip() if isinstance(widget_title, str) else "",
        data={
            "items": items,
            "source": source,
            "text": intro_text.strip() if isinstance(intro_text, str) else None,
            "filters": filters,
            "continuous_scroll": data.continuous_scroll,
        },
    )


def _render_text(
    entry: WidgetEntry, authorization: AuthorizationContext, content: ContentRepository
) -> RenderedWidget:
    """Load a permission-checked Markdown page for a reusable text widget."""

    source = entry.config.get("source")
    if not isinstance(source, str):
        raise ValueError("requires a Markdown source page")
    try:
        source = normalize_relative_path(source)
    except UnsafePath as exc:
        raise ValueError("has an invalid source page") from exc
    if not source.endswith(".md") or path_depth(source) not in {2, 3}:
        raise ValueError("source must be a Markdown page")
    read_target = "index.md" if is_home_widget_source(source) else source
    if not authorization.policy.decide(read_target).can_read:
        return RenderedWidget(id=entry.id, type=entry.type, title="", data={"html": ""})
    try:
        _metadata, markdown, _raw = content.read_page(source)
    except (ContentError, UnsafePath):
        raise ValueError("source page could not be read") from None
    return RenderedWidget(
        id=entry.id,
        type=entry.type,
        title="",
        data={"source": source, "markdown": markdown},
    )


def _render_horizontal_rule(
    entry: WidgetEntry, authorization: AuthorizationContext, content: ContentRepository
) -> RenderedWidget:
    """Render a layout-only separator without adding any content state."""

    return RenderedWidget(id=entry.id, type=entry.type, title="", data={})


WIDGET_REGISTRY: dict[str, WidgetRenderer] = {
    "featured": _render_featured,
    "data-cards": _render_data_cards,
    # This is intentionally a named variant rather than a front-end-only
    # label: authors can select it directly when they want ADC Lab-style
    # category switches, while it shares the same portable source schema.
    "switching-cards": _render_data_cards,
    "text": _render_text,
    "horizontal-rule": _render_horizontal_rule,
}


def render_widgets(
    entries: list[WidgetEntry], authorization: AuthorizationContext, content: ContentRepository
) -> tuple[list[RenderedWidget], list[WidgetError]]:
    """Render every known widget entry, in its authored order.

    An entry whose ``type`` is not in :data:`WIDGET_REGISTRY` renders
    nothing; it is reported as a :class:`WidgetError` instead of raising, so
    a widget type from a newer version (or a hand-edited front matter)
    never takes down the rest of the page.
    """

    rendered: list[RenderedWidget] = []
    errors: list[WidgetError] = []
    for entry in entries:
        renderer = WIDGET_REGISTRY.get(entry.type)
        if renderer is None:
            errors.append(WidgetError(entry.id, f"unknown widget type '{entry.type}'"))
            continue
        try:
            rendered.append(renderer(entry, authorization, content))
        except ValueError as exc:
            errors.append(WidgetError(entry.id, f"widget '{entry.id}' {exc}"))
    return rendered, errors


def build_home_widgets(
    raw_widgets: Any, authorization: AuthorizationContext, content: ContentRepository
) -> HomeWidgetsResult:
    """Parse and render a Home page's ``widgets`` front matter in one call.

    This is the one entry point the editor/UI layer needs: it never raises.
    A malformed ``widgets`` value or an unknown widget type shows up in
    ``HomeWidgetsResult.errors`` instead of stopping Home from rendering the
    entries that are well-formed and known.
    """

    entries, parse_errors = parse_widget_entries(raw_widgets)
    rendered, render_errors = render_widgets(entries, authorization, content)
    return HomeWidgetsResult(rendered=rendered, errors=[*parse_errors, *render_errors])
