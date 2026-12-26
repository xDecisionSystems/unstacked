"""Add the Home widgets to the staged source of the public site.

The wiki renders widgets per signed-in user. Here the reader is anonymous, so
only public books count, and anything pointing elsewhere is left out: a card or
featured item with a private, draft, or missing target disappears entirely.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit, urlunsplit

import yaml
from jinja2 import Environment, FileSystemLoader
from mkdocs.utils import yaml_load

from app import public_lab
from app.card_data import parse_include_in_menu, parse_link_name
from app.code_highlight import OPTIONS as CODE_OPTIONS
from app.code_highlight import configures_highlighting
from app.content import ASSETS_ROOT, HOME_PAGE_RELATIVE, ContentError, ContentRepository
from app.frontmatter_io import parse_page
from app.home_widgets import RenderedWidget, build_home_widgets
from app.paths import UnsafePath, make_slug, normalize_relative_path
from app.render import MarkdownRenderer, RenderConfigurationError, resolve_relative

logger = logging.getLogger("unstacked.public")

CONFIG_NAME = "mkdocs.public.yml"
_APP = Path(__file__).parent
_ASSET_DIR = "_unstacked"
_HOOK_NAME = "unstacked_public_hook.py"
_THEME_DIR = "unstacked_theme"
_PLACEHOLDER = "/__unstacked__/"
_WIDGETS_FILE = "public_widgets.html"


@dataclass(frozen=True)
class _PublicReader:
    """The anonymous visitor, in the shape widget rendering asks permission of."""

    books: frozenset[str]

    @property
    def policy(self) -> _PublicReader:
        return self

    def decide(self, path: str) -> SimpleNamespace:
        readable = path == HOME_PAGE_RELATIVE or path.split("/", 1)[0] in self.books
        return SimpleNamespace(can_read=readable)


class _Publication:
    """What the staged public tree holds, and how widgets may point into it."""

    def __init__(self, content: ContentRepository, docs: Path, books: list[str]):
        self.content = content
        self.docs = docs
        self.reader = _PublicReader(frozenset(books))
        self.renderer = MarkdownRenderer(content.root)

    def is_published_page(self, path: str) -> bool:
        file = self.docs / path
        if not path.endswith(".md") or not file.is_file():
            return False
        metadata = parse_page(file.read_text(encoding="utf-8"), default_title=file.stem).metadata
        return metadata.get("draft") is not True

    def href(self, target: str) -> str | None:
        """Placeholder address of a public book or page; ``None`` if not published."""

        if not self.reader.decide(target).can_read:
            return None
        if target.endswith(".md"):
            published = self.is_published_page(target)
        else:
            published = any(
                self.is_published_page(page.relative_to(self.docs).as_posix())
                for page in (self.docs / target).rglob("*.md")
                if "widget-sources" not in page.parts
            )
        return _PLACEHOLDER + quote(target) if published else None

    def rewrite_url(self, url: str, source_path: str) -> str:
        """Point a widget's Markdown link at the public site, or refuse to build."""

        parts = urlsplit(url)
        if parts.scheme or parts.netloc or not parts.path:
            return url
        if parts.path.startswith("/"):
            if parts.path.startswith(("/pages/", "/books/", "/admin", "/api", _PLACEHOLDER)):
                raise ValueError("Public content links to a management-only path")
            if not parts.path.startswith(f"/{ASSETS_ROOT}/"):
                return url
            target = resolve_relative(HOME_PAGE_RELATIVE, parts.path.lstrip("/"))
        else:
            target = resolve_relative(source_path, parts.path)
        if target is None:
            raise ValueError("Public content links outside the public site")
        published = (
            self.is_published_page(target)
            if target.endswith(".md")
            else (self.docs / target).is_file()
        )
        if not published:
            raise ValueError("Public content links to non-public content")
        return urlunsplit(("", "", _PLACEHOLDER + quote(target), parts.query, parts.fragment))

    def markdown(self, source: str, text: str | None) -> str:
        if not text:
            return ""
        try:
            return self.renderer.render(source, text, rewrite_url=self.rewrite_url)
        except RenderConfigurationError as exc:
            raise ValueError("Public content could not be rendered") from exc

    def image(self, card_image: str | None) -> str | None:
        if not card_image:
            return None
        try:
            path = normalize_relative_path(f"{ASSETS_ROOT}/{card_image}")
        except UnsafePath:
            return None
        return _PLACEHOLDER + quote(path) if (self.docs / path).is_file() else None

    def menu_label(self, widget: RenderedWidget, title: str) -> str | None:
        """The widget's header menu entry; ``None`` unless its source asks for one."""

        source = widget.data.get("source")
        if source is None:
            return None
        try:
            metadata, _markdown, _raw = self.content.read_page(source)
            if not parse_include_in_menu(metadata.get("include_in_menu")):
                return None
        except (ContentError, UnsafePath, ValueError) as exc:
            logger.warning("No menu entry for Home widget '%s': %s", widget.id, exc)
            return None
        try:
            label = parse_link_name(metadata.get("link_name"))
        except ValueError as exc:
            logger.warning("Home widget '%s' is listed under its title: %s", widget.id, exc)
            label = None
        # A text widget has no heading of its own, so its page's title serves;
        # a generated page is only called "Widget: <id>".
        page_title = str(metadata.get("title") or "")
        if page_title.startswith("Widget: "):
            page_title = widget.id.replace("-", " ").replace("_", " ").title()
        return label or title or page_title or widget.id

    def section(self, widget: RenderedWidget) -> dict | None:
        """One widget as template data; ``None`` if there is nothing public to show."""

        section: dict = {"type": widget.type, "title": widget.title}
        if widget.type == "text":
            html = self.markdown(widget.data.get("source", ""), widget.data.get("markdown"))
            return {**section, "html": html} if html.strip() else None
        if widget.type == "featured":
            items = []
            for item in widget.data["items"]:
                suffix = ".md" if item["kind"] == "page" else ""
                if href := self.href(item["target"] + suffix):
                    image = self.image(item["card_image"])
                    items.append({"title": item["title"], "href": href, "image": image})
            return {**section, "items": items} if items else None
        if widget.type in ("data-cards", "switching-cards"):
            source = widget.data.get("source")
            if source is None:  # the reader may not see the source page
                return None
            cards = []
            for card in widget.data["items"]:
                href = None
                if target := card["target_path"]:
                    if not (href := self.href(target)):
                        continue
                text_html = self.markdown(source, card["text"])
                cards.append({**card, "href": href, "text_html": text_html})
            return {
                **section,
                "items": cards,
                "filters": widget.data["filters"],
                "continuous_scroll": widget.data["continuous_scroll"],
                "text_html": self.markdown(source, widget.data["text"]),
            }
        return section


def _anchor(widget_id: str, taken: set[str]) -> str:
    """The section id: from the widget id only, so it survives retitling."""

    try:
        base = make_slug(widget_id)
    except ValueError:
        base = "widget"
    anchor, number = base, 1
    while anchor in taken:
        number += 1
        anchor = f"{base}-{number}"
    taken.add(anchor)
    return anchor


def _public_sections(publication: _Publication) -> list[dict]:
    metadata, _markdown, _raw = publication.content.read_home_page()
    result = build_home_widgets(metadata.get("widgets"), publication.reader, publication.content)
    for error in result.errors:
        logger.warning("Public site leaves out a Home widget: %s", error.message)
    taken: set[str] = set()
    sections = []
    for widget in result.rendered:
        anchor = _anchor(widget.id, taken)
        if section := publication.section(widget):
            label = publication.menu_label(widget, section["title"])
            sections.append({**section, "anchor": anchor, "menu_label": label})
    return sections


def stage_public_site(
    content: ContentRepository,
    source: Path,
    public_books: list[str] | None,
    look: public_lab.LabLook | None = None,
) -> None:
    """Write the public build's MkDocs config and, for a public Home, its widgets.

    ``public_books`` is ``None`` when Home itself is not public.  The content
    repository's own ``mkdocs.yml`` is inherited unchanged.  ``look`` is the lab
    theme's settings, or ``None`` for the default theme.
    """

    with (source / "mkdocs.yml").open("rb") as handle:
        parent = yaml_load(handle)
    theme = parent.get("theme")
    theme_name = theme.get("name") if isinstance(theme, dict) else theme
    config: dict = {
        "INHERIT": "mkdocs.yml",
        # The default theme would load highlight.js from a public CDN.
        "theme": {"name": theme_name or "mkdocs", "highlightjs": False},
    }
    assets = source / "docs" / _ASSET_DIR
    assets.mkdir()
    shutil.copy2(_APP / "static" / "code.css", assets / "code.css")
    config["extra_css"] = [*parent.get("extra_css", []), f"{_ASSET_DIR}/code.css"]
    extensions = parent.get("markdown_extensions", [])
    names = [next(iter(item)) if isinstance(item, dict) else item for item in extensions]
    if not configures_highlighting(names):
        config["markdown_extensions"] = [*extensions, {"codehilite": dict(CODE_OPTIONS)}]
    sections: list[dict] = []
    if public_books is not None:
        publication = _Publication(content, source / "docs", public_books)
        sections = _public_sections(publication)
    if sections:
        environment = Environment(
            loader=FileSystemLoader(_APP / "templates" / "public"),
            autoescape=True,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        html = environment.get_template("widgets.html").render(sections=sections)
        (source / _WIDGETS_FILE).write_text(html, encoding="utf-8")
        shutil.copy2(_APP / "public_hook.py", source / _HOOK_NAME)
        script = (_APP / "static" / "widget_filters.js").read_bytes()
        (assets / "widgets.js").write_bytes(script)
        # A new address for new content, so no browser keeps running an old copy.
        version = hashlib.sha256(script).hexdigest()[:12]
        config["hooks"] = [*parent.get("hooks", []), _HOOK_NAME]
        if look is None:  # the lab theme styles widgets itself
            shutil.copy2(_APP / "public_assets" / "widgets.css", assets / "widgets.css")
            config["extra_css"].append(f"{_ASSET_DIR}/widgets.css")
        config["extra_javascript"] = [
            *parent.get("extra_javascript", []),
            f"{_ASSET_DIR}/widgets.js?v={version}",
        ]
    mode = content.home_menu_mode() if public_books is not None else "books"
    menu = [
        {"name": section["menu_label"], "anchor": section["anchor"]}
        for section in sections
        if section["menu_label"] and mode != "books"
    ]
    if look is not None:
        book_menu = mode != "widgets" or not menu
        public_lab.apply(config, parent, source, look, menu, book_menu, before=_HOOK_NAME)
    # The override fills blocks of the default theme, so no other theme gets it.
    elif menu and config["theme"]["name"] == "mkdocs":
        theme_dir = source / _THEME_DIR
        theme_dir.mkdir()
        for name in ("main.html", "404.html"):
            shutil.copy2(_APP / "public_theme" / name, theme_dir / name)
        shutil.copy2(_APP / "public_assets" / "menu.js", source / "docs" / _ASSET_DIR / "menu.js")
        config["theme"]["custom_dir"] = _THEME_DIR
        config["extra"] = {
            **parent.get("extra", {}),
            "unstacked_menu": menu,
            "unstacked_book_menu": mode == "both",
        }
        config["extra_javascript"].append(f"{_ASSET_DIR}/menu.js")
    (source / CONFIG_NAME).write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
