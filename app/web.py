"""Server-rendered browser UI: login, forced password change, tree, page view.

Plain Jinja2 templates, no SPA framework and no client-side routing. The
JSON-oriented routes in :mod:`app.web_auth` (``/auth/login``,
``/auth/change-password``, ``/auth/logout``) were built for a machine caller:
they return a JSON body and never redirect. A browser ``<form>`` submission
needs the opposite -- a redirect with the session cookie already set -- so
this module bridges the two by calling those routes' own handler functions
directly (as plain Python, not through FastAPI's dependency injection) with a
:class:`~fastapi.responses.RedirectResponse` standing in for the ``Response``
they write the cookie onto. This keeps every bit of credential verification,
CSRF validation, and session-cookie issuance in :mod:`app.web_auth`; nothing
here re-implements any of it. The alternative considered was a client-side
``fetch()`` call handling the JSON response in vanilla JS -- also defensible,
but this keeps the login/change-password flow working with JavaScript
disabled and avoids a second copy of "what does a successful login redirect
to" logic living in a template's inline script.

Every other route (tree, page view, logout) requires
``require_normal_web_user`` -- never the bare ``get_current_web_user`` -- so a
forced password change cannot be bypassed by simply not following the
redirect from ``/``.
"""

import difflib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlencode

import yaml
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markupsafe import Markup, escape
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import branding, mailer, smtp_config, theme, theme_config
from app.acl import AccessDenied, AuthorizationContext
from app.assets import AssetTooLarge, UnsupportedAsset, detect_image
from app.auth import client_identifier, hash_password, revoke_all_api_tokens
from app.card_data import CARD_DATA_KEYS, parse_link_name
from app.content import (
    SOURCE_WIDGET_TYPES,
    ContentConflict,
    ContentError,
    ContentExists,
    ContentMissing,
    ContentRepository,
    is_widget_source_path,
    widget_entries_for_location,
    widget_source_path,
)
from app.default_groups import sync_admin_membership
from app.export import ExportError, StaticExportRunner
from app.home_widgets import build_home_widgets, is_home_widget_source, parse_widget_entries
from app.invitations import read_invite_token
from app.mkdocs_import import MkDocsImportError, MkDocsImportService
from app.models import User
from app.nav import NavigationError, read_navigation
from app.paths import UnsafePath
from app.render import MarkdownRenderer, RenderConfigurationError
from app.search import SearchError, SearchTimeout
from app.web_auth import (
    FORM_CONTENT_TYPE,
    MAX_FORM_BYTES,
    LoginRequest,
    PasswordChangeRequest,
    get_current_web_user,
    read_session,
    require_csrf,
    require_normal_web_user,
)
from app.web_auth import change_password as auth_change_password
from app.web_auth import login as auth_login
from app.web_auth import logout as auth_logout

router = APIRouter(tags=["Web UI"])
logger = logging.getLogger("unstacked.web")

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
EDITOR_FORM_OVERHEAD = 16_384
PASSWORD_RESET_SALT = "unstacked.password-reset"
PASSWORD_RESET_MAX_AGE_SECONDS = 30 * 60


def _mkdocs_export_filename(request: Request) -> str:
    """Build a portable, header-safe archive name from the workspace brand."""

    name = branding.load(request.app.state.settings.branding_config_path).name
    compact_name = re.sub(r"[^A-Za-z0-9_-]+", "", name) or "workspace"
    timestamp = datetime.now().strftime("%d%m%Y-%H%M")
    return f"keybadger_{compact_name}{timestamp}.zip"


def _theme_style_tag(request: Request) -> Markup:
    """The admin-selected palette as an inline ``<style>`` override.

    Registered as a Jinja global (below) rather than threaded through every
    route's context: every page -- including the pre-login screens, which
    never call ``_base_context`` -- needs the same override, and reading a
    small JSON file per render keeps a saved change visible immediately, with
    no cache to invalidate.
    """

    settings = request.app.state.settings
    state = theme_config.load(settings.theme_config_path)
    return Markup(f"<style>{theme.css_block(state.palette)}</style>")


templates.env.globals["theme_style"] = _theme_style_tag


def _branding(request: Request) -> dict[str, str | None]:
    return branding.load(request.app.state.settings.branding_config_path).__dict__


templates.env.globals["branding"] = _branding


def _password_reset_serializer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(request.app.state.settings.token_secret, salt=PASSWORD_RESET_SALT)


def _read_reset_token(request: Request) -> User | None:
    try:
        payload = _password_reset_serializer(request).loads(
            request.query_params.get("token", ""), max_age=PASSWORD_RESET_MAX_AGE_SECONDS
        )
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("sub"), int):
        return None
    with Session(request.app.state.engine) as session:
        user = session.get(User, payload["sub"])
        if (
            user is None
            or not user.is_active
            or payload.get("generation") != user.api_token_generation
        ):
            return None
        session.expunge(user)
        return user


def _read_invite(request: Request) -> dict[str, object] | None:
    return read_invite_token(
        request.app.state.settings, request.query_params.get("token", "")
    )


@router.get("/branding/logo", include_in_schema=False)
def branding_logo(request: Request) -> Response:
    path = request.app.state.settings.branding_config_path.with_name("branding-logo")
    try:
        data = path.read_bytes()
        detected = detect_image(
            data,
            max_pixels=request.app.state.settings.max_upload_pixels,
            max_dimension=request.app.state.settings.max_upload_dimension,
        )
    except (OSError, AssetTooLarge, UnsupportedAsset):
        return RedirectResponse("/static/branding/badger-typewriter.png", status_code=307)
    return Response(
        data, media_type=detected.media_type, headers={"X-Content-Type-Options": "nosniff"}
    )


async def _read_form(request: Request, *, max_bytes: int = MAX_FORM_BYTES) -> dict[str, str]:
    """Parse a urlencoded form body without requiring ``python-multipart``.

    Mirrors ``app.web_auth._csrf_from_form``: Starlette's ``request.form()``
    needs ``python-multipart`` even for a plain urlencoded body, and that
    package is not one of this project's dependencies. Every form in this
    module is a handful of short fields, so a manual parse under the same
    byte cap used for the CSRF field is enough.
    """

    if not request.headers.get("content-type", "").startswith(FORM_CONTENT_TYPE):
        return {}
    body = await request.body()
    if len(body) > max_bytes:
        return {}
    return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))


def _authorization(session: Session, user: User) -> AuthorizationContext:
    return AuthorizationContext(session, user)


def _slug_title(slug: str) -> str:
    """Humanize a slug for display when no nicer title is available."""

    return slug.replace("-", " ").replace("_", " ").strip().title() or slug


def _container_title(docs: Path, *parts: str) -> str:
    """Read a book's display title from its ``.pages`` file.

    Falls back to a humanized slug when the file is missing or malformed --
    the tree must still render even if the container navigation file is
    hand-edited into something ``read_navigation`` cannot parse.
    """

    nav_path = docs.joinpath(*parts, ".pages")
    if nav_path.is_file():
        try:
            title = read_navigation(nav_path).title
        except NavigationError:
            title = None
        if title:
            return title
    return _slug_title(parts[-1])


def _container_tags(docs: Path, *parts: str) -> list[str]:
    try:
        return read_navigation(docs.joinpath(*parts, ".pages")).tags
    except NavigationError:
        return []


def _container_public(docs: Path, *parts: str) -> bool:
    try:
        return read_navigation(docs.joinpath(*parts, ".pages")).public
    except NavigationError:
        return False


def _optional_normal_web_user(request: Request) -> User | None:
    try:
        return require_normal_web_user(get_current_web_user(request))
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise


def _page_view(content, path: str) -> dict[str, str | bool]:
    slug = path.rsplit("/", 1)[-1].removesuffix(".md")
    try:
        metadata, _markdown, _raw = content.read_page(path)
        draft = bool(metadata.get("draft"))
        label = metadata.get("title") or _slug_title(slug)
        card_image = metadata.get("card_image")
    except (ContentError, UnsafePath):
        # A hand-edited broken page must not make every authenticated view
        # fail.  The page route will present the actual error when opened.
        draft, label, card_image = False, _slug_title(slug), None
    return {
        "path": path.removesuffix(".md"),
        "label": label,
        "draft": draft,
        "public": bool(metadata.get("public")) if "metadata" in locals() else False,
        "card_image": card_image if isinstance(card_image, str) else None,
    }


def _tree_view_model(
    content, authorization: AuthorizationContext, raw_tree: list[dict]
) -> list[dict]:
    """Turn ``AIContentService.tree()``'s raw dicts into a display-ready shape.

    Book titles come from each book's ``.pages`` file rather than a per-page
    front-matter read.  Page labels use their front matter where available.
    A book's write decision controls its single add-page control.
    """

    books = []
    for book in raw_tree:
        pages = [_page_view(content, p) for p in book["pages"]]
        book_tags: set[str] = set(_container_tags(content.docs, book["slug"]))
        for page in book["pages"]:
            try:
                metadata, _body, _raw = content.read_page(page)
            except (ContentError, UnsafePath):
                continue
            book_tags.update(
                tag for tag in metadata.get("tags", []) if isinstance(tag, str) and tag
            )
        books.append(
            {
                "slug": book["slug"],
                "title": _container_title(content.docs, book["slug"]),
                "pages": pages,
                "page_count": len(pages),
                "tags": sorted(book_tags, key=str.casefold),
                "can_read_book": authorization.policy.decide(book["slug"]).can_read,
                "can_write": authorization.policy.decide(book["slug"]).can_write,
                "public": _container_public(content.docs, book["slug"]),
                "visibility": "public"
                if _container_public(content.docs, book["slug"])
                else "private",
            }
        )
    return books


def _breadcrumbs(docs: Path, path: str, metadata: dict) -> list[str]:
    parts = path.split("/")
    crumbs = [_container_title(docs, parts[0])]
    title = metadata.get("title") if isinstance(metadata, dict) else None
    crumbs.append(title or _slug_title(parts[-1].removesuffix(".md")))
    return crumbs


def _featured_grid_entries(content) -> list:
    """The configured ``featured``-type widgets on Home, in authored order.

    Shared by the card-popover context builder below and
    :func:`_require_featured_grid_id`, which both need the same "what grid
    ids currently exist" answer -- reading ``index.md``'s ``widgets`` front
    matter through :func:`parse_widget_entries`, the same source of truth
    the widget tray itself edits.
    """

    metadata, _markdown, _raw = content.read_home_page()
    entries, _errors = parse_widget_entries(metadata.get("widgets"))
    return [entry for entry in entries if entry.type == "featured"]


def _base_context(request: Request, session: Session, user: User) -> dict:
    content = request.app.state.content
    authorization = _authorization(session, user)
    raw_tree = request.app.state.ai_service.tree(authorization)
    display_tree = _tree_view_model(content, authorization, raw_tree)
    featured_entries = _featured_grid_entries(content)
    featured_grids = [
        {
            "id": entry.id,
            "title": entry.config.get("title").strip()
            if isinstance(entry.config.get("title"), str)
            else "",
        }
        for entry in featured_entries
    ]
    grid_targets = {entry.id: set(content.home_items(entry.id)) for entry in featured_entries}
    home_targets = content.home_items()
    for book in display_tree:
        book["featured_grid_ids"] = {
            grid_id for grid_id, targets in grid_targets.items() if book["slug"] in targets
        }
        book["featured"] = bool(book["featured_grid_ids"])
        for page in book["pages"]:
            page_target = f"{page['path']}.md"
            page["featured_grid_ids"] = {
                grid_id for grid_id, targets in grid_targets.items() if page_target in targets
            }
            page["featured"] = bool(page["featured_grid_ids"])
    books_by_slug = {book["slug"]: book for book in display_tree}
    pages_by_path = {
        page["path"] + ".md": {**page, "book_title": book["title"]}
        for book in display_tree
        for page in book["pages"]
    }
    home_items = []
    for target in home_targets:
        if target.endswith(".md") and target in pages_by_path:
            home_items.append({"kind": "page", "target": target, **pages_by_path[target]})
        elif target in books_by_slug:
            home_items.append({"kind": "book", "target": target, **books_by_slug[target]})
    pages = sorted(
        pages_by_path.values(), key=lambda page: (page["label"].casefold(), page["path"])
    )
    return {
        "request": request,
        "current_user": user,
        "csrf_token": read_session(request, user).csrf_token,
        "tree": [book for book in display_tree if book["can_read_book"]],
        "pages": pages,
        "home_items": home_items,
        "featured_grids": featured_grids,
        "is_admin": user.is_admin,
    }


def _home_context(request: Request, session: Session, user: User) -> dict:
    """Augment the base context with the rendered, editable Home page.

    ``index.md`` replaces the old fixed dashboard heading: its Markdown body
    renders through the same :class:`MarkdownRenderer` a normal page uses,
    and its ``widgets`` front matter renders in one fixed slot below the
    body (v1 simplification -- see ``plan_editable_widget_home.md``). A
    broken or unreadable home page must not take down every authenticated
    view, so a read failure falls back to an empty body rather than 500ing.
    """

    content = request.app.state.content
    authorization = _authorization(session, user)
    context = _base_context(request, session, user)
    try:
        metadata, markdown, _raw = content.read_home_page()
    except (ContentError, UnsafePath):
        metadata, markdown = {}, ""
    try:
        body_html = MarkdownRenderer(content.root).render("index.md", markdown)
    except RenderConfigurationError:
        body_html = ""
    home_widgets, widget_errors = _render_content_widgets(
        content, authorization, metadata.get("widgets")
    )
    context.update(
        {
            "home_title": metadata.get("title") or "Home",
            "home_body": body_html,
            "home_widgets": home_widgets,
            "home_widget_errors": widget_errors,
            "can_write_home": authorization.policy.decide("index.md").can_write,
        }
    )
    return context


def _render_content_widgets(
    content: ContentRepository, authorization: AuthorizationContext, raw_widgets: object
) -> tuple[list, list[str]]:
    """Render portable widgets and turn Markdown-bearing fields into safe HTML."""

    result = build_home_widgets(raw_widgets, authorization, content)
    renderer = MarkdownRenderer(content.root)
    for widget in result.rendered:
        if widget.type == "text" and widget.data.get("markdown"):
            try:
                widget.data["html"] = renderer.render(
                    widget.data["source"], widget.data["markdown"]
                )
            except RenderConfigurationError:
                widget.data["html"] = ""
        elif widget.type in ("data-cards", "switching-cards"):
            try:
                if widget.data.get("text"):
                    widget.data["text_html"] = renderer.render(
                        widget.data["source"], widget.data["text"]
                    )
                for card in widget.data["items"]:
                    if card.get("text"):
                        card["text_html"] = renderer.render(
                            widget.data["source"], card["text"]
                        )
            except RenderConfigurationError:
                widget.data["text_html"] = ""
                for card in widget.data["items"]:
                    card["text_html"] = ""
    return result.rendered, [error.message for error in result.errors]


def _widgets_from_form(form: dict[str, str]) -> list[dict]:
    """Accept the editor's small JSON widget layout without trusting its shape."""

    try:
        widgets = json.loads(form.get("widgets_json") or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError("Widgets must be valid JSON") from exc
    if not isinstance(widgets, list):
        raise ValueError("Widgets must be a list")
    return widgets


def _redisplay_widgets(form: dict[str, str]) -> list[dict]:
    """Recover a widget tray's contents for redisplay after a failed save.

    ``form`` here is the raw submission, not a page's stored front matter --
    its ``widgets_json`` is the client's pre-canonicalization list (source
    paths not yet rewritten to their generated form). That's fine for
    redisplay: showing the tray as the user left it, rather than empty, is
    what prevents an unnoticed resubmission from wiping every widget on the
    page. Never raises -- a malformed submission already has its own error
    message; the tray just falls back to empty rather than compounding it.
    """

    try:
        return [entry for entry in _widgets_from_form(form) if isinstance(entry, dict)]
    except ValueError:
        return []


def _submitted_widget_entries(
    content: ContentRepository,
    authorization: AuthorizationContext,
    location: str,
    form: dict[str, str],
    previous: object,
) -> list[dict]:
    """Canonicalize a submitted widget layout, keeping the sources it names.

    A source that is new to this widget must be a page the editor can read. An
    unchanged one is left alone, so one editor's choice never blocks another's
    save -- except a generated source that no longer exists (its book or page
    was renamed), which is generated again.
    """

    stored = {
        entry.id: entry.config.get("source") for entry in parse_widget_entries(previous)[0]
    }
    requested = _widgets_from_form(form)
    for index, entry in enumerate(requested):
        config = entry.get("config") if isinstance(entry, dict) else None
        if not isinstance(config, dict):
            continue
        source = config.get("source")
        if (
            source
            and isinstance(source, str)
            and source == stored.get(entry.get("id"))
            and is_widget_source_path(source)
            and not (content.docs / source).is_file()
        ):
            requested[index] = {
                **entry,
                "config": {k: v for k, v in config.items() if k != "source"},
            }
    widgets = widget_entries_for_location(location, requested)
    for widget in widgets:
        if widget["type"] not in SOURCE_WIDGET_TYPES:
            continue
        source = widget["config"]["source"]
        if source in (stored.get(widget["id"]), widget_source_path(location, widget["id"])):
            continue
        permission_path = "index.md" if is_home_widget_source(source) else source
        readable = authorization.policy.decide(permission_path).can_read
        if not readable or not (content.docs / source).is_file():
            raise ContentError(f"widget '{widget['id']}' source page {source} could not be read")
    return widgets


def _submitted_card_data(
    request: Request, authorization: AuthorizationContext, path: str, form: dict[str, str]
) -> dict | None:
    """The editor's card data field as front matter; ``None`` leaves it unchanged."""

    submitted = form.get("card_data")
    if submitted is None:
        return None
    submitted = submitted.replace("\r\n", "\n")
    metadata, _markdown, _raw = request.app.state.content.read_page(path)
    if submitted.strip() == _card_data_yaml(metadata).strip():
        return None
    try:
        data = yaml.safe_load(submitted) if submitted.strip() else {}
    except yaml.YAMLError as exc:
        raise ContentError(f"card widget data is not valid YAML: {exc}") from exc
    if data == {}:
        return {}
    if not isinstance(data, dict) or set(data) - set(CARD_DATA_KEYS):
        raise ContentError("card widget data may only hold 'widget' and 'cards'")
    return request.app.state.ai_service.check_card_data(
        authorization, data.get("widget"), data.get("cards")
    )


def _link_name_field(metadata: dict) -> str:
    value = metadata.get("link_name")
    return value if isinstance(value, str) else ""


def _submitted_link_name(form: dict[str, str], metadata: dict) -> str | None:
    """The editor's link name field; ``None`` leaves it unchanged."""

    submitted = form.get("link_name")
    if submitted is None or submitted == _link_name_field(metadata):
        return None
    return parse_link_name(submitted)


def _include_in_menu_field(metadata: dict) -> str:
    return "on" if metadata.get("include_in_menu") is True else "off"


def _submitted_include_in_menu(form: dict[str, str], metadata: dict) -> bool | None:
    """The "Include in menu" checkbox; ``None`` leaves it unchanged."""

    submitted = form.get("include_in_menu")
    if submitted is None or submitted == _include_in_menu_field(metadata):
        return None
    return submitted == "on"


def _card_data_yaml(metadata: dict) -> str:
    data = {key: metadata[key] for key in CARD_DATA_KEYS if key in metadata}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True) if data else ""


def _ensure_widget_sources_best_effort(
    content: ContentRepository, location: str, widgets: list[dict], user: User
) -> None:
    """Create/prune this location's widget sources without failing its save.

    Called only after the location's own content commit has already
    succeeded -- ``widgets`` was already validated to build that commit, so
    a failure here is a second, independent git operation (disk, git, or
    filesystem trouble) rather than a validation problem. Letting it
    propagate would route the response through the editor's error-redisplay
    path, which claims nothing was saved even though it was: the content
    commit already landed. Catching broadly is deliberate here for exactly
    that reason; the affected widget will show its own "source page could
    not be read" error on the next render via the existing widget_errors
    mechanism; that page-render-time detection is the actual mitigation.
    """

    try:
        content.ensure_widget_sources(location, widgets, user)
    except Exception:
        logger.warning(
            "widget sources for %r could not be created/pruned after a successful save",
            location,
            exc_info=True,
        )


def _home_editor_context(
    request: Request,
    session: Session,
    user: User,
    *,
    form: dict[str, object] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    """Mirror ``_editor_context`` for the single, fixed Home page path.

    The widget tray needs the current front-matter ``widgets`` list (a list
    of plain dicts) alongside the usual title/markdown/blob-sha fields a
    text edit needs.
    """

    content = request.app.state.content
    context = _base_context(request, session, user)
    if form is None:
        metadata, markdown, _raw = content.read_home_page()
        raw_widgets = metadata.get("widgets")
        widgets = [entry for entry in raw_widgets if isinstance(entry, dict)] if isinstance(
            raw_widgets, list
        ) else []
        form = {
            "title": str(metadata.get("title") or "Home"),
            "markdown": markdown,
            "base_blob_sha": content.home_page_blob_sha(),
            "widgets": widgets,
        }
    context.update(
        {
            "form": form,
            "error": error,
            # Single source of truth for which widget types need a generated
            # Markdown source, so the template doesn't hardcode this list
            # (in Jinja and again, separately, in its inline script).
            "source_widget_types": sorted(SOURCE_WIDGET_TYPES),
        }
    )
    return templates.TemplateResponse(request, "home_editor.html", context, status_code=status_code)


def _home_return_path(value: str | None) -> str:
    """Keep home-toggle forms on a local page without permitting redirects elsewhere."""

    if isinstance(value, str) and value.startswith("/") and not value.startswith("//"):
        return value
    return "/tree"


def _highlight_search_snippet(snippet: str, query: str) -> Markup:
    """Escape a literal snippet, adding markup only around literal matches.

    Search text is content supplied by wiki editors.  It must never be handed
    to the template as safe HTML merely to draw the match highlight.  Splitting
    before escaping preserves the fixed-string search contract (including
    punctuation) while making both the surrounding text and the query safe.
    """

    pieces = snippet.split(query)
    if len(pieces) == 1:
        return escape(snippet)
    rendered: list[Markup] = []
    for index, piece in enumerate(pieces):
        rendered.append(escape(piece))
        if index != len(pieces) - 1:
            rendered.append(Markup("<mark>") + escape(query) + Markup("</mark>"))
    return Markup("").join(rendered)


def _search_breadcrumbs(content, path: str) -> list[str]:
    """Return display breadcrumbs without opening the matched page again."""

    parts = path.removesuffix(".md").split("/")
    breadcrumbs = [_container_title(content.docs, parts[0])]
    return breadcrumbs


@router.get("/", include_in_schema=False)
def index(request: Request) -> RedirectResponse:
    """Route the management site's root by session state.

    Anonymous readers use the separately deployed filtered static site.  The
    management hostname must never become a second public entrance merely
    because Home was marked public, so it always starts with the login page.
    """

    try:
        user = get_current_web_user(request)
    except HTTPException:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    if user.must_change_password:
        return RedirectResponse("/change-password", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse("/tree", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login", include_in_schema=False)
async def login_submit(request: Request) -> Response:
    form = await _read_form(request)
    try:
        payload = LoginRequest(username=form.get("username", ""), password=form.get("password", ""))
    except Exception:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Username and password are required"},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    redirect = RedirectResponse("/tree", status_code=status.HTTP_303_SEE_OTHER)
    try:
        result = auth_login(payload, request, redirect)
    except HTTPException as exc:
        message = (
            "Too many attempts. Try again shortly."
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            else "Invalid username or password"
        )
        return templates.TemplateResponse(
            request, "login.html", {"error": message}, status_code=exc.status_code
        )
    if result.must_change_password:
        redirect.headers["location"] = "/change-password"
    return redirect


@router.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
def forgot_password_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "forgot_password.html", {"sent": False})


@router.post("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
async def forgot_password_submit(request: Request) -> Response:
    form = await _read_form(request)
    email = form.get("email", "").strip().casefold()
    settings = request.app.state.settings
    # Rate-limit delivery attempts too, but keep the response identical for
    # unknown addresses so this endpoint cannot be used to enumerate users.
    try:
        request.app.state.login_limiter.check(
            f"password-reset:{client_identifier(request, settings.trusted_proxy_hops)}:{email}"
        )
    except HTTPException:
        return templates.TemplateResponse(request, "forgot_password.html", {"sent": True})
    with Session(request.app.state.engine) as session:
        user = session.exec(
            select(User).where(User.email == email).where(User.is_active.is_(True))
        ).first()
        if user is not None and settings.public_base_url:
            token = _password_reset_serializer(request).dumps(
                {"sub": user.id, "generation": user.api_token_generation}
            )
            url = (
                f"{settings.public_base_url.rstrip('/')}/reset-password?"
                f"{urlencode({'token': token})}"
            )
            try:
                mailer.send_password_reset(
                    smtp_config.load(settings.smtp_config_path), user.email, url
                )
            except mailer.MailDeliveryError:
                pass
    return templates.TemplateResponse(request, "forgot_password.html", {"sent": True})


@router.get("/reset-password", response_class=HTMLResponse, include_in_schema=False)
def reset_password_page(request: Request) -> Response:
    return templates.TemplateResponse(
        request,
        "reset_password.html",
        {"valid": _read_reset_token(request) is not None, "error": None},
    )


@router.post("/reset-password", include_in_schema=False)
async def reset_password_submit(request: Request) -> Response:
    user = _read_reset_token(request)
    if user is None:
        return templates.TemplateResponse(
            request,
            "reset_password.html",
            {"valid": False, "error": "This reset link is invalid or expired."},
            status_code=400,
        )
    form = await _read_form(request)
    password = form.get("password", "")
    if len(password) < 12:
        return templates.TemplateResponse(
            request,
            "reset_password.html",
            {"valid": True, "error": "New password must be at least 12 characters"},
            status_code=400,
        )
    with Session(request.app.state.engine) as session:
        persisted = session.get(User, user.id)
        if persisted is None or persisted.api_token_generation != user.api_token_generation:
            return templates.TemplateResponse(
                request,
                "reset_password.html",
                {"valid": False, "error": "This reset link is invalid or expired."},
                status_code=400,
            )
        persisted.password_hash = hash_password(password)
        persisted.must_change_password = False
        persisted.session_generation += 1
        revoke_all_api_tokens(session, persisted)
        session.add(persisted)
        session.commit()
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


INVALID_INVITE_ERROR = "This invitation link is invalid or has already been used."


def _notify_admins_of_new_account(request: Request, session: Session, user: User) -> None:
    """Best-effort nudge to assign the new account's group memberships.

    A self-serve account starts in no groups, so an administrator would
    otherwise only discover it by opening Settings. Delivery is never
    required for account creation to succeed, so any failure here -- SMTP
    unconfigured included -- is swallowed the same way a failed
    password-reset send is in :func:`forgot_password_submit`.
    """

    settings = request.app.state.settings
    smtp_state = smtp_config.load(settings.smtp_config_path)
    if not smtp_state.configured or not settings.public_base_url:
        return
    settings_url = f"{settings.public_base_url.rstrip('/')}/settings#users-section"
    admins = session.exec(
        select(User)
        .where(User.is_admin.is_(True))
        .where(User.is_active.is_(True))
        .where(User.id != user.id)
    ).all()
    for admin in admins:
        try:
            mailer.send_account_created_notification(
                smtp_state,
                admin.email,
                username=user.username,
                display_name=user.display_name,
                settings_url=settings_url,
            )
        except mailer.MailDeliveryError:
            pass


@router.get("/accept-invite", response_class=HTMLResponse, include_in_schema=False)
def accept_invite_page(request: Request) -> Response:
    invite = _read_invite(request)
    return templates.TemplateResponse(
        request,
        "accept_invite.html",
        {
            "valid": invite is not None,
            "email": invite["email"] if invite else None,
            "display_name": invite["display_name"] if invite else None,
            "error": None,
        },
    )


@router.post("/accept-invite", include_in_schema=False)
async def accept_invite_submit(request: Request) -> Response:
    invite = _read_invite(request)
    if invite is None:
        return templates.TemplateResponse(
            request,
            "accept_invite.html",
            {"valid": False, "email": None, "display_name": None, "error": INVALID_INVITE_ERROR},
            status_code=400,
        )
    form = await _read_form(request)
    username = form.get("username", "").strip()
    password = form.get("password", "")
    error = None
    if not username or len(username) > 200:
        error = "Choose a username between 1 and 200 characters"
    elif len(password) < 12:
        error = "Password must be at least 12 characters"
    if error:
        return templates.TemplateResponse(
            request,
            "accept_invite.html",
            {
                "valid": True,
                "email": invite["email"],
                "display_name": invite["display_name"],
                "error": error,
            },
            status_code=400,
        )
    with Session(request.app.state.engine) as session:
        user = User(
            username=username,
            email=invite["email"],
            password_hash=hash_password(password),
            display_name=invite["display_name"],
            is_admin=bool(invite["is_admin"]),
        )
        session.add(user)
        try:
            session.flush()
            sync_admin_membership(session, user)
            session.commit()
        except IntegrityError:
            session.rollback()
            return templates.TemplateResponse(
                request,
                "accept_invite.html",
                {
                    "valid": True,
                    "email": invite["email"],
                    "display_name": invite["display_name"],
                    "error": "That username is taken, or this invitation has already been used.",
                },
                status_code=409,
            )
        session.refresh(user)
        _notify_admins_of_new_account(request, session, user)
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/change-password", response_class=HTMLResponse, include_in_schema=False)
def change_password_page(
    request: Request,
    user: Annotated[User, Depends(get_current_web_user)],
) -> Response:
    """Reachable by a forced-change session -- this is its only way out."""

    session_info = read_session(request, user)
    return templates.TemplateResponse(
        request,
        "change_password.html",
        {
            "error": None,
            "csrf_token": session_info.csrf_token,
            "must_change_password": user.must_change_password,
        },
    )


@router.post(
    "/change-password",
    include_in_schema=False,
    dependencies=[Depends(require_csrf)],
)
async def change_password_submit(
    request: Request,
    user: Annotated[User, Depends(get_current_web_user)],
) -> Response:
    form = await _read_form(request)
    try:
        payload = PasswordChangeRequest(
            current_password=form.get("current_password", ""),
            new_password=form.get("new_password", ""),
        )
    except Exception:
        return templates.TemplateResponse(
            request,
            "change_password.html",
            {
                "error": "New password must be at least 12 characters",
                "csrf_token": read_session(request, user).csrf_token,
                "must_change_password": user.must_change_password,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    redirect = RedirectResponse("/tree", status_code=status.HTTP_303_SEE_OTHER)
    try:
        auth_change_password(payload, request, redirect, user)
    except HTTPException as exc:
        return templates.TemplateResponse(
            request,
            "change_password.html",
            {
                "error": "Current password is incorrect",
                "csrf_token": read_session(request, user).csrf_token,
                "must_change_password": user.must_change_password,
            },
            status_code=exc.status_code,
        )
    return redirect


@router.post("/logout", include_in_schema=False, dependencies=[Depends(require_csrf)])
def logout_submit(
    request: Request,
    user: Annotated[User, Depends(get_current_web_user)],
) -> Response:
    redirect = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    auth_logout(request, redirect, user)
    return redirect


@router.get("/tree", response_class=HTMLResponse, include_in_schema=False)
def tree_view(
    request: Request,
    user: Annotated[User | None, Depends(_optional_normal_web_user)],
) -> Response:
    """Render the authenticated management dashboard.

    Anonymous readers use the separate filtered static public site; this
    route deliberately never renders Home without an Unstacked session.
    """

    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    with Session(request.app.state.engine) as session:
        context = _home_context(request, session, user)
    return templates.TemplateResponse(request, "tree.html", context)


@router.get("/books", response_class=HTMLResponse, include_in_schema=False)
def books_view(
    request: Request,
    user: Annotated[User | None, Depends(_optional_normal_web_user)],
) -> Response:
    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    with Session(request.app.state.engine) as session:
        context = _base_context(request, session, user)
    return templates.TemplateResponse(request, "books.html", context)


@router.get("/pages", response_class=HTMLResponse, include_in_schema=False)
def pages_view(
    request: Request,
    user: Annotated[User | None, Depends(_optional_normal_web_user)],
) -> Response:
    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    with Session(request.app.state.engine) as session:
        context = _base_context(request, session, user)
    return templates.TemplateResponse(request, "pages.html", context)


@router.get("/books/{book_slug}", response_class=HTMLResponse, include_in_schema=False)
def book_view(
    request: Request,
    book_slug: str,
    user: Annotated[User | None, Depends(_optional_normal_web_user)],
) -> Response:
    """Show a book's reorderable page grid to an authenticated user only."""

    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    content = request.app.state.content
    with Session(request.app.state.engine) as session:
        context = _base_context(request, session, user)
        book = next((entry for entry in context["tree"] if entry["slug"] == book_slug), None)
        if book is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
        context["book"] = book
        # One read_navigation() covers both the description and the widget
        # layout below -- they live in the same .pages file, so a second,
        # independent parse moments later gained nothing but a chance for
        # the two to disagree if the file changed in between.
        try:
            navigation = read_navigation(content.docs / book_slug / ".pages")
        except NavigationError:
            navigation = None
        description = navigation.description if navigation else ""
        try:
            description_html = MarkdownRenderer(content.root).render(
                f"{book_slug}/description.md", description
            )
        except RenderConfigurationError:
            description_html = ""
        context["book"]["description"] = description
        context["book"]["description_html"] = description_html
        # Built once and reused below rather than re-querying the database
        # for the same user's ACL rules a second time in one request.
        authorization = _authorization(session, user)
        if navigation is not None:
            book_widgets, widget_errors = _render_content_widgets(
                content, authorization, navigation.values.get("widgets")
            )
        else:
            book_widgets, widget_errors = [], []
        context.update(
            {
                "content_widgets": book_widgets,
                "widget_errors": widget_errors,
                "can_write_widgets": authorization.policy.decide(book_slug).can_write,
            }
        )
    return templates.TemplateResponse(request, "book.html", context)


def _book_editor_context(
    request: Request,
    session: Session,
    user: User,
    book_slug: str,
    *,
    markdown: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    try:
        navigation = read_navigation(request.app.state.content.docs / book_slug / ".pages")
    except NavigationError:
        context = _base_context(request, session, user)
        return templates.TemplateResponse(request, "404.html", context, status_code=404)
    context = _base_context(request, session, user)
    context.update(
        {
            "book": {"slug": book_slug, "title": navigation.title or _slug_title(book_slug)},
            "form": {
                "markdown": navigation.description if markdown is None else markdown,
                "widgets": (
                    navigation.values.get("widgets")
                    if isinstance(navigation.values.get("widgets"), list)
                    else []
                ),
            },
            "error": error,
        }
    )
    return templates.TemplateResponse(request, "book_editor.html", context, status_code=status_code)


@router.get("/books/{book_slug}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_book_description(
    request: Request,
    book_slug: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_write(book_slug)
        except AccessDenied:
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        return _book_editor_context(request, session, user, book_slug)


@router.post(
    "/books/{book_slug}/edit", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def save_book_description(
    request: Request,
    book_slug: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    form = await _read_form(request, max_bytes=request.app.state.settings.max_page_bytes + 16_384)
    with Session(request.app.state.engine) as session:
        try:
            authorization = _authorization(session, user)
            authorization.require_write(book_slug)
            content = request.app.state.content
            widgets = _submitted_widget_entries(
                content,
                authorization,
                book_slug,
                form,
                read_navigation(content.docs / book_slug / ".pages").values.get("widgets"),
            )
            request.app.state.ai_service.set_book_description(
                authorization,
                path=book_slug,
                markdown=form.get("markdown", ""),
                widgets=widgets,
            )
        except (AccessDenied, ContentError, NavigationError, UnsafePath, ValueError) as exc:
            return _book_editor_context(
                request,
                session,
                user,
                book_slug,
                markdown=form.get("markdown", ""),
                error=_web_error(exc),
                status_code=422,
            )
        _ensure_widget_sources_best_effort(request.app.state.content, book_slug, widgets, user)
    return RedirectResponse(f"/books/{book_slug}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/search", response_class=HTMLResponse, include_in_schema=False)
def search_view(
    request: Request,
    user: Annotated[User, Depends(require_normal_web_user)],
    q: str = "",
    page: int = 1,
) -> Response:
    """Render bounded, ACL-filtered literal search results for browser users."""

    with Session(request.app.state.engine) as session:
        context = _base_context(request, session, user)
        context.update({"query": q, "results": None, "error": None})
        if not q:
            return templates.TemplateResponse(request, "search.html", context)
        try:
            results = request.app.state.ai_service.search(
                _authorization(session, user), q, page=page
            )
        except SearchTimeout:
            context["error"] = "Search timed out. Please try a narrower query."
        except SearchError as exc:
            # SearchError messages describe only caller-controlled validation
            # and configured budgets; no filesystem or ACL detail is exposed.
            context["error"] = str(exc)
        else:
            context["results"] = {
                "entries": [
                    {
                        "path": item.path.removesuffix(".md"),
                        "title": item.title,
                        "tags": item.tags,
                        "breadcrumbs": _search_breadcrumbs(request.app.state.content, item.path),
                        "snippet": _highlight_search_snippet(item.snippet, q),
                    }
                    for item in results.items
                ],
                "page": results.page,
                "has_previous": results.page > 1,
                "has_next": results.page * results.page_size < results.total,
                "previous_page": results.page - 1,
                "next_page": results.page + 1,
                "total": results.total,
                "truncated": results.truncated,
            }
    return templates.TemplateResponse(request, "search.html", context)


def _tags(value: str) -> list[str]:
    """Parse the compact comma-separated field used by the HTML editor."""

    tags = [tag.strip() for tag in value.split(",") if tag.strip()]
    if len(tags) > 100 or any(len(tag) > 100 for tag in tags):
        raise ValueError("Use at most 100 tags of 100 characters each")
    return tags


def _web_error(exc: Exception) -> str:
    if isinstance(exc, ContentConflict):
        return "This page changed since you opened it. Reload it before saving."
    if isinstance(exc, ContentExists):
        return "That location is already in use."
    if isinstance(exc, AccessDenied):
        return "That content does not exist, or you do not have access to it."
    if isinstance(exc, (ContentError, UnsafePath, ValueError)):
        return str(exc) or "The requested change is not valid."
    return "The requested change could not be completed."


def _editor_context(
    request: Request,
    session: Session,
    user: User,
    *,
    path: str | None = None,
    form: dict[str, str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    context = _base_context(request, session, user)
    content = request.app.state.content
    if path is not None and form is None:
        authorization = _authorization(session, user)
        if is_home_widget_source(path):
            authorization.require_write("index.md")
            metadata, markdown, _raw = content.read_page(path)
        else:
            metadata, markdown, _raw = request.app.state.ai_service.get_page(authorization, path)
        form = {
            "title": str(metadata.get("title") or _slug_title(path.rsplit("/", 1)[-1])),
            "markdown": markdown,
            "tags": ", ".join(str(tag) for tag in metadata.get("tags", [])),
            "draft": "on" if metadata.get("draft") else "",
            "base_blob_sha": content.page_blob_sha(path),
            "parent": path.rsplit("/", 1)[0],
            "card_image": str(metadata.get("card_image") or ""),
            "card_data": _card_data_yaml(metadata),
            "link_name": _link_name_field(metadata),
            "include_in_menu": _include_in_menu_field(metadata),
            "widgets": metadata.get("widgets") if isinstance(metadata.get("widgets"), list) else [],
        }
    elif form is not None and "widgets" not in form:
        # A failed save redisplays the raw submission (its widgets live in
        # widgets_json, not a "widgets" list) -- recover it so the tray shows
        # what the user had rather than empty. See _redisplay_widgets.
        form = {**form, "widgets": _redisplay_widgets(form)}
    context.update({"form": form or {}, "error": error, "editing_path": path})
    return templates.TemplateResponse(request, "editor.html", context, status_code=status_code)


def _history_context(
    request: Request,
    session: Session,
    user: User,
    path: str,
    *,
    from_revision: str | None = None,
    to_revision: str | None = None,
    error: str | None = None,
) -> dict:
    """Build a history view solely from the ACL-aware service contract."""

    authorization = _authorization(session, user)
    revisions = request.app.state.ai_service.page_history(authorization, path)
    known = {revision.sha for revision in revisions}
    if from_revision is not None and from_revision not in known:
        raise ContentMissing("revision not found")
    if to_revision is not None and to_revision not in known:
        raise ContentMissing("revision not found")
    if to_revision is None:
        to_revision = revisions[0].sha
    if from_revision is None:
        from_revision = revisions[1].sha if len(revisions) > 1 else revisions[0].sha
    before = request.app.state.ai_service.page_revision_source(authorization, path, from_revision)
    after = request.app.state.ai_service.page_revision_source(authorization, path, to_revision)
    context = _base_context(request, session, user)
    context.update(
        {
            "history_path": path.removesuffix(".md"),
            "revisions": revisions,
            "from_revision": from_revision,
            "to_revision": to_revision,
            # HtmlDiff escapes source lines before creating its table.  The
            # template may therefore render this one generated fragment safe.
            "diff_table": difflib.HtmlDiff(wrapcolumn=100).make_table(
                before.splitlines(),
                after.splitlines(),
                fromdesc=from_revision[:12],
                todesc=to_revision[:12],
                context=True,
                numlines=3,
            ),
            "can_restore": authorization.policy.decide(path).can_write,
            "error": error,
        }
    )
    return context


@router.get("/settings", response_class=HTMLResponse, include_in_schema=False)
@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
def admin_view(
    request: Request, user: Annotated[User | None, Depends(_optional_normal_web_user)]
) -> Response:
    """Administrative console; mutations stay in the established admin APIs."""

    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    if not user.is_admin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
    with Session(request.app.state.engine) as session:
        context = _base_context(request, session, user)
    return templates.TemplateResponse(request, "admin.html", context)


@router.post("/admin/export", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def download_static_export(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    """Return a portable MkDocs source archive after explicit ACL warning."""

    if not user.is_admin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
    form = await _read_form(request)
    if form.get("acknowledge_no_acl") != "on":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Acknowledge that this export includes all content without ACLs",
        )
    try:
        archive = StaticExportRunner(
            request.app.state.settings, request.app.state.content
        ).package_for(user)
    except ExportError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{_mkdocs_export_filename(request)}"'
        },
    )


def _mkdocs_import_service(request: Request) -> MkDocsImportService:
    service = getattr(request.app.state, "mkdocs_import", None)
    if service is None:
        service = MkDocsImportService(request.app.state.content)
        request.app.state.mkdocs_import = service
    return service


@router.post("/admin/import/mkdocs", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def import_mkdocs_archive(
    request: Request,
    archive: UploadFile = File(...),
    user: Annotated[User, Depends(require_normal_web_user)] = None,
) -> JSONResponse:
    """Stage a portable source ZIP and require confirmation before replacement."""

    if not user.is_admin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
    if archive.content_type not in {"application/zip", "application/x-zip-compressed"}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose a ZIP file")
    data = await archive.read(request.app.state.settings.max_upload_bytes + 1)
    if len(data) > request.app.state.settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, "Import ZIP exceeds the configured size limit"
        )
    try:
        result = _mkdocs_import_service(request).prepare(data, user)
    except MkDocsImportError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return JSONResponse(result.__dict__)


@router.post(
    "/admin/import/mkdocs/confirm", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def confirm_mkdocs_import(
    request: Request,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> JSONResponse:
    """Complete a previously staged MkDocs ZIP import."""

    if not user.is_admin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
    payload = await request.json()
    confirmation_id = payload.get("confirmation_id") if isinstance(payload, dict) else None
    if not isinstance(confirmation_id, str):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Import confirmation is required")
    try:
        result = _mkdocs_import_service(request).confirm(confirmation_id)
    except MkDocsImportError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return JSONResponse(result.__dict__)


@router.get("/pages/{page_path:path}/history", response_class=HTMLResponse, include_in_schema=False)
def page_history_view(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
    from_revision: str | None = None,
    to_revision: str | None = None,
) -> Response:
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            context = _history_context(
                request,
                session,
                user,
                target,
                from_revision=from_revision,
                to_revision=to_revision,
            )
        except (AccessDenied, ContentError, UnsafePath):
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
    return templates.TemplateResponse(request, "history.html", context)


@router.post(
    "/pages/{page_path:path}/history/restore",
    include_in_schema=False,
    dependencies=[Depends(require_csrf)],
)
async def restore_page_revision_submit(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    form = await _read_form(request)
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    revision = form.get("revision", "")
    with Session(request.app.state.engine) as session:
        try:
            # Only a revision which actually touched this page may be restored
            # through this form.  Besides making the UI predictable, this
            # avoids using Git's path lookup as a cross-page revision oracle.
            history = request.app.state.ai_service.page_history(
                _authorization(session, user), target
            )
            if revision not in {entry.sha for entry in history}:
                raise ContentMissing("revision not found")
            request.app.state.ai_service.restore_page(
                _authorization(session, user), target, revision
            )
        except AccessDenied:
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        except (ContentError, UnsafePath) as exc:
            try:
                context = _history_context(request, session, user, target, error=_web_error(exc))
            except (AccessDenied, ContentError, UnsafePath):
                context = _base_context(request, session, user)
                return templates.TemplateResponse(request, "404.html", context, status_code=404)
            return templates.TemplateResponse(request, "history.html", context, status_code=422)
    return RedirectResponse(f"/pages/{target.removesuffix('.md')}", status_code=303)


@router.get("/pages/{page_path:path}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_page(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            authorization = _authorization(session, user)
            authorization.require_write("index.md" if is_home_widget_source(target) else target)
            return _editor_context(request, session, user, path=target)
        except (AccessDenied, ContentError, UnsafePath):
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)


@router.post(
    "/pages/{page_path:path}/edit", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def save_page(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    form = await _read_form(
        request, max_bytes=request.app.state.settings.max_page_bytes + EDITOR_FORM_OVERHEAD
    )
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            authorization = _authorization(session, user)
            home_source = is_home_widget_source(target)
            authorization.require_write("index.md" if home_source else target)
            content = request.app.state.content
            metadata, _markdown, _raw = content.read_page(target)
            widgets = _submitted_widget_entries(
                content, authorization, target, form, metadata.get("widgets")
            )
            changes = {
                "base_blob_sha": form.get("base_blob_sha", ""),
                "card_image": form.get("card_image") or None,
                "widgets": widgets,
                "card_data": _submitted_card_data(request, authorization, target, form),
                "link_name": _submitted_link_name(form, metadata),
                "include_in_menu": _submitted_include_in_menu(form, metadata),
            }
            fields = (
                form.get("markdown", ""),
                _tags(form.get("tags", "")),
                form.get("draft") == "on",
            )
            if home_source:
                content.update_page(target, *fields, user, **changes)
            else:
                request.app.state.ai_service.update_page(authorization, target, *fields, **changes)
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            return _editor_context(
                request,
                session,
                user,
                path=target,
                form=form,
                error=_web_error(exc),
                status_code=409 if isinstance(exc, ContentConflict) else 422,
            )
        _ensure_widget_sources_best_effort(request.app.state.content, target, widgets, user)
    return RedirectResponse(f"/pages/{target.removesuffix('.md')}", status_code=303)


@router.get("/home/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_home(
    request: Request,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    """Home's own editor: same shape as ``/pages/{path}/edit`` but fixed to
    the single ``index.md`` path, plus a widget-order tray alongside the
    Markdown body.
    """

    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_write("index.md")
        except AccessDenied:
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        return _home_editor_context(request, session, user)


@router.post("/home/edit", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def save_home(
    request: Request,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    """Save Home's Markdown body, title, and widget order in one commit.

    Front matter and body share one file, and therefore one conflict
    domain: ``base_blob_sha`` is sent (and checked by
    ``ContentRepository.update_home_page``) even when only the widget order
    changed, exactly like a text edit -- see the hidden ``widgets_json``
    field the editor template rebuilds from the tray's current DOM order
    right before submit.
    """

    form = await _read_form(
        request, max_bytes=request.app.state.settings.max_page_bytes + EDITOR_FORM_OVERHEAD
    )
    widgets: list = []
    with Session(request.app.state.engine) as session:
        try:
            authorization = _authorization(session, user)
            authorization.require_write("index.md")
            content = request.app.state.content
            try:
                widgets = _submitted_widget_entries(
                    content,
                    authorization,
                    "index.md",
                    form,
                    content.read_home_page()[0].get("widgets"),
                )
            except ValueError as exc:
                raise ContentError("widget order could not be read") from exc
            request.app.state.content.update_home_page(
                form.get("markdown", ""),
                widgets,
                user,
                base_blob_sha=form.get("base_blob_sha", ""),
                title=form.get("title") or None,
            )
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            display_form = {
                "title": form.get("title", ""),
                "markdown": form.get("markdown", ""),
                "base_blob_sha": form.get("base_blob_sha", ""),
                # Falls back to the raw submission when canonicalizing it is
                # what failed (widgets stayed at its [] default in that
                # case) -- otherwise the tray would redisplay empty and an
                # unnoticed resubmission would wipe every widget on Home.
                "widgets": widgets or _redisplay_widgets(form),
            }
            return _home_editor_context(
                request,
                session,
                user,
                form=display_form,
                error=_web_error(exc),
                status_code=409 if isinstance(exc, ContentConflict) else 422,
            )
        _ensure_widget_sources_best_effort(request.app.state.content, "index.md", widgets, user)
    return RedirectResponse("/tree", status_code=303)


@router.post(
    "/pages/{page_path:path}/title", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def save_page_title(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    """Retitle a page without leaving its reader view."""

    form = await _read_form(request)
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            request.app.state.ai_service.set_page_title(
                _authorization(session, user), target, form.get("title", "")
            )
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _web_error(exc)) from exc
    return RedirectResponse(f"/pages/{target.removesuffix('.md')}", status_code=303)


@router.post(
    "/pages/{page_path:path}/preview", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def preview_page(
    request: Request,
    page_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    form = await _read_form(
        request, max_bytes=request.app.state.settings.max_page_bytes + EDITOR_FORM_OVERHEAD
    )
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_write(target)
            html = MarkdownRenderer(request.app.state.content.root).render(
                target, form.get("markdown", "")
            )
        except (AccessDenied, UnsafePath):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found") from None
        except RenderConfigurationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Preview is unavailable"
            ) from exc
    return JSONResponse({"html": html})


@router.post("/pages/preview", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def preview_new_page(
    request: Request,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    """Render an unsaved page in a writable parent with the normal renderer."""

    form = await _read_form(
        request, max_bytes=request.app.state.settings.max_page_bytes + EDITOR_FORM_OVERHEAD
    )
    with Session(request.app.state.engine) as session:
        try:
            parent = _authorization(session, user).require_write(form.get("parent", ""))
            html = MarkdownRenderer(request.app.state.content.root).render(
                f"{parent}/preview.md", form.get("markdown", "")
            )
        except (AccessDenied, UnsafePath):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found") from None
        except RenderConfigurationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Preview is unavailable"
            ) from exc
    return JSONResponse({"html": html})


@router.get("/pages/new", response_class=HTMLResponse, include_in_schema=False)
def new_page(
    request: Request, parent: str, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    with Session(request.app.state.engine) as session:
        try:
            parent = _authorization(session, user).require_write(parent)
        except (AccessDenied, UnsafePath):
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        return _editor_context(
            request,
            session,
            user,
            form={
                "title": "",
                "markdown": "",
                "tags": "",
                "draft": "",
                "parent": parent,
                "card_image": "",
            },
        )


@router.post("/pages/new", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def create_page_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(
        request, max_bytes=request.app.state.settings.max_page_bytes + EDITOR_FORM_OVERHEAD
    )
    with Session(request.app.state.engine) as session:
        try:
            created = request.app.state.ai_service.create_page(
                _authorization(session, user),
                parent=form.get("parent", ""),
                title=form.get("title", ""),
                slug=form.get("slug") or None,
                markdown=form.get("markdown", ""),
                tags=_tags(form.get("tags", "")),
                draft=form.get("draft") == "on",
                card_image=form.get("card_image") or None,
            )
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            return _editor_context(
                request, session, user, form=form, error=_web_error(exc), status_code=422
            )
    return RedirectResponse(f"/pages/{created.path.removesuffix('.md')}", status_code=303)


@router.get("/pages/{page_path:path}/move", response_class=HTMLResponse, include_in_schema=False)
def move_page_form(
    request: Request, page_path: str, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_admin()
            _authorization(session, user).require_ungranted_subtree(target)
        except (AccessDenied, UnsafePath):
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        context = _base_context(request, session, user)
        context.update({"moving_path": target.removesuffix(".md"), "error": None})
        return templates.TemplateResponse(request, "move_page.html", context)


@router.post(
    "/pages/{page_path:path}/move", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
async def move_page_submit(
    request: Request, page_path: str, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            moved = request.app.state.ai_service.move_page(
                _authorization(session, user),
                target,
                form.get("parent") or None,
                form.get("slug") or None,
            )
        except (AccessDenied, ContentError, UnsafePath) as exc:
            context = _base_context(request, session, user)
            context.update({"moving_path": target.removesuffix(".md"), "error": _web_error(exc)})
            return templates.TemplateResponse(request, "move_page.html", context, status_code=422)
    return RedirectResponse(f"/pages/{moved.path.removesuffix('.md')}", status_code=303)


@router.post(
    "/pages/{page_path:path}/delete", include_in_schema=False, dependencies=[Depends(require_csrf)]
)
def delete_page_submit(
    request: Request, page_path: str, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    with Session(request.app.state.engine) as session:
        try:
            request.app.state.ai_service.delete_page(_authorization(session, user), target)
        except (AccessDenied, ContentError, UnsafePath) as exc:
            context = _base_context(request, session, user)
            context.update({"error": _web_error(exc)})
            return templates.TemplateResponse(request, "page_error.html", context, status_code=422)
    return RedirectResponse("/tree", status_code=303)


def _manage_error_response(
    request: Request, session: Session, user: User, exc: Exception
) -> Response:
    context = _base_context(request, session, user)
    context.update({"error": _web_error(exc)})
    return templates.TemplateResponse(request, "manage.html", context, status_code=422)


@router.get("/manage", response_class=HTMLResponse, include_in_schema=False)
def manage_content(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_admin()
        except AccessDenied:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found") from None
        context = _base_context(request, session, user)
    context.update({"error": None})
    return templates.TemplateResponse(request, "manage.html", context)


@router.post("/manage/book", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def create_book_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        try:
            request.app.state.ai_service.create_book(
                _authorization(session, user),
                title=form.get("title", ""),
                slug=form.get("slug") or None,
            )
        except (AccessDenied, ContentError, UnsafePath) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse("/books", status_code=303)


def _require_featured_grid_id(content, grid_id: str) -> None:
    """Reject a ``grid_id`` that isn't one of Home's configured ``featured`` widgets.

    Mirrors the widget registry's own "reject rather than silently create an
    orphaned grid" posture for an unknown widget ``type``: toggling a target
    into a grid id nobody configured would otherwise write an entry into
    ``.unstacked-home.json`` with no widget left to ever render it.
    """

    known_ids = {entry.id for entry in _featured_grid_entries(content)}
    if grid_id not in known_ids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"'{grid_id}' is not a configured featured grid",
        )


@router.post("/home/feature", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def feature_home_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    grid_id = form.get("grid_id", "")
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_admin()
            _require_featured_grid_id(request.app.state.content, grid_id)
            request.app.state.content.feature_on_home(form.get("target", ""), grid_id, user)
        except (AccessDenied, ContentError, UnsafePath) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse(_home_return_path(form.get("return_to")), status_code=303)


@router.post("/home/remove", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def remove_home_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    grid_id = form.get("grid_id", "")
    with Session(request.app.state.engine) as session:
        try:
            _authorization(session, user).require_admin()
            _require_featured_grid_id(request.app.state.content, grid_id)
            request.app.state.content.remove_from_home(form.get("target", ""), grid_id, user)
        except (AccessDenied, ContentError, UnsafePath) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse(_home_return_path(form.get("return_to")), status_code=303)


@router.post(
    "/containers/{container_path:path}/tags",
    include_in_schema=False,
    dependencies=[Depends(require_csrf)],
)
async def set_container_tags_submit(
    request: Request,
    container_path: str,
    user: Annotated[User, Depends(require_normal_web_user)],
) -> Response:
    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        try:
            request.app.state.ai_service.set_container_tags(
                _authorization(session, user), path=container_path, tags=_tags(form.get("tags", ""))
            )
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse(f"/books/{container_path.split('/')[0]}", status_code=303)


@router.post(
    "/containers/{container_path:path}/visibility",
    include_in_schema=False,
    dependencies=[Depends(require_csrf)],
)
async def set_container_public_submit(
    request: Request, container_path: str, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        request.app.state.ai_service.set_subtree_public(
            _authorization(session, user), path=container_path, public=form.get("public") == "on"
        )
    return RedirectResponse(f"/books/{container_path.split('/')[0]}", status_code=303)


@router.post("/manage/page", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def create_page_quick_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    """A blank page, the same "create empty, fill in later" shape as a new
    book -- unlike ``POST /pages/new``, which carries a full
    markdown body from the editor and belongs to that flow alone. Lands back
    on the book page so the new card is right there to click into, rather
    than opening the editor immediately.
    """

    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        try:
            created = request.app.state.ai_service.create_page(
                _authorization(session, user),
                parent=form.get("parent", ""),
                title=form.get("title", ""),
                slug=form.get("slug") or None,
                markdown="",
                tags=[],
                draft=False,
            )
        except (AccessDenied, ContentError, UnsafePath, ValueError) as exc:
            return _manage_error_response(request, session, user, exc)
    book_slug = created.path.split("/", 1)[0]
    return RedirectResponse(f"/books/{book_slug}", status_code=303)


@router.post("/manage/book/rename", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def rename_book_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        try:
            moved = request.app.state.ai_service.rename_book(
                _authorization(session, user), form.get("book_slug", ""), form.get("new_slug", "")
            )
        except (AccessDenied, ContentError, UnsafePath) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse(f"/pages/new?parent={moved.path}", status_code=303)


@router.post("/manage/book/delete", include_in_schema=False, dependencies=[Depends(require_csrf)])
async def delete_book_submit(
    request: Request, user: Annotated[User, Depends(require_normal_web_user)]
) -> Response:
    form = await _read_form(request)
    with Session(request.app.state.engine) as session:
        try:
            request.app.state.ai_service.delete_book(
                _authorization(session, user), form.get("book_slug", "")
            )
        except (AccessDenied, ContentError, UnsafePath) as exc:
            return _manage_error_response(request, session, user, exc)
    return RedirectResponse("/tree", status_code=303)


@router.get("/pages/{page_path:path}", response_class=HTMLResponse, include_in_schema=False)
def page_view(
    request: Request,
    page_path: str,
    user: Annotated[User | None, Depends(_optional_normal_web_user)],
) -> Response:
    content = request.app.state.content
    target = page_path if page_path.endswith(".md") else f"{page_path}.md"
    if user is None:
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    with Session(request.app.state.engine) as session:
        authorization = _authorization(session, user)
        try:
            metadata, markdown_source, _raw = request.app.state.ai_service.get_page(
                authorization, target
            )
        except (ContentMissing, UnsafePath):
            # Deliberately the same response whether the page never existed
            # or the caller just cannot read it -- see AIContentService.get_page.
            context = _base_context(request, session, user)
            return templates.TemplateResponse(request, "404.html", context, status_code=404)
        try:
            html = MarkdownRenderer(content.root).render(target, markdown_source)
        except RenderConfigurationError:
            context = _base_context(request, session, user)
            context.update(
                {
                    "error": "This page cannot be previewed due to the site's Markdown "
                    "configuration.",
                }
            )
            return templates.TemplateResponse(request, "page_error.html", context, status_code=500)
        context = _base_context(request, session, user)
        available_tags: set[str] = set()
        if authorization.policy.decide(target).can_write:
            for readable_path in content.authorized_pages(session, user):
                try:
                    page_metadata, _body, _raw = content.read_page(readable_path)
                except (ContentError, UnsafePath):
                    continue
                available_tags.update(
                    tag for tag in page_metadata.get("tags", []) if isinstance(tag, str) and tag
                )
        context.update(
            {
                "page_title": metadata.get("title") if isinstance(metadata, dict) else None,
                "body": html,
                "breadcrumbs": _breadcrumbs(content.docs, target, metadata),
                "current_path": target.removesuffix(".md"),
                "draft": bool(metadata.get("draft")) if isinstance(metadata, dict) else False,
                "can_write": authorization.policy.decide(target).can_write,
                "edit_form": {
                    "markdown": markdown_source,
                    "tags": ", ".join(str(tag) for tag in metadata.get("tags", [])),
                    "draft": bool(metadata.get("draft")),
                    "public": bool(metadata.get("public")),
                    "base_blob_sha": content.page_blob_sha(target),
                    "card_image": str(metadata.get("card_image") or ""),
                    "widgets": (
                        metadata.get("widgets")
                        if isinstance(metadata.get("widgets"), list)
                        else []
                    ),
                },
                "available_tags": sorted(available_tags, key=str.casefold),
            }
        )
        page_widgets, widget_errors = _render_content_widgets(
            content, authorization, metadata.get("widgets")
        )
        context.update({"content_widgets": page_widgets, "widget_errors": widget_errors})
    return templates.TemplateResponse(request, "page.html", context)
