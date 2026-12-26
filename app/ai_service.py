from app.acl import AccessDenied, AuthorizationContext
from app.card_data import (
    parse_card_data,
    parse_include_in_menu,
    parse_link_name,
    resolve_card_target,
)
from app.content import (
    ASSETS_ROOT,
    AssetContent,
    ContentConflict,
    ContentError,
    ContentMissing,
    ContentRepository,
    CreatedContent,
    MovedContent,
    StoredAsset,
    is_card_source_path,
    is_widget_source_path,
)
from app.frontmatter_io import parse_page, serialize_page
from app.git_backend import Revision
from app.home_widgets import is_home_widget_source
from app.paths import make_slug, normalize_relative_path
from app.search import ContentSearch, SearchPage


class AIContentService:
    """The shared, bounded AI-facing content contract.

    Transports deliberately receive only this service.  In particular, search
    keeps using :class:`ContentSearch` rather than reproducing its ACL-first
    filesystem walk or its deterministic item/snippet budgets in each client.
    """

    def __init__(self, content: ContentRepository, *, search: ContentSearch | None = None):
        self.content = content
        self.search_engine = search or ContentSearch(content)

    def tree(self, authorization: AuthorizationContext) -> list[dict]:
        return self.content.tree(authorization.session, authorization.user)

    def export(self, authorization: AuthorizationContext) -> bytes:
        return self.content.export_zip(authorization.session, authorization.user)

    def get_page(self, authorization: AuthorizationContext, path: str) -> tuple[dict, str, str]:
        # The service contract is intentionally no more informative than a
        # missing page.  Transports therefore cannot accidentally expose an
        # authorization oracle by treating these two failures differently.
        try:
            path = authorization.require_read(path)
        except AccessDenied as exc:
            raise ContentMissing("page not found") from exc
        return self.content.read_page(path)

    def search(
        self,
        authorization: AuthorizationContext,
        query: str,
        *,
        page: int = 1,
        page_size: int | None = None,
    ) -> SearchPage:
        """Search only content readable by ``authorization``.

        ``ContentSearch`` validates all inputs and applies the configured
        fixed item, file, byte, timeout, and snippet-character budgets.  The
        structured ``SearchPage`` is returned unchanged so every future
        transport sees identical pagination and truncation semantics.
        """

        # Keep the transport-neutral default usable when an operator lowers
        # the global item cap below the normal 20-item page size.
        effective_page_size = min(20, self.content.settings.max_search_results)
        return self.search_engine.search(
            authorization.session,
            authorization.user,
            query,
            page=page,
            page_size=effective_page_size if page_size is None else page_size,
        )

    def create_book(
        self,
        authorization: AuthorizationContext,
        *,
        title: str,
        slug: str | None,
    ) -> CreatedContent:
        authorization.require_admin()
        target = make_slug(title, slug)
        # Let the content layer report an ordinary duplicate before checking
        # stale grants. Creating a book also installs the built-in Admin grant,
        # so checking it first would turn a duplicate-book 409 into a 403.
        if (self.content.docs / target).exists():
            return self.content.create_book(title, slug, authorization.user)
        authorization.reject_orphaned_exact_grant(target)
        return self.content.create_book(title, slug, authorization.user)

    def create_page(
        self,
        authorization: AuthorizationContext,
        *,
        parent: str,
        title: str,
        slug: str | None,
        markdown: str,
        tags: list[str],
        draft: bool,
        card_image: str | None = None,
        widget: object = None,
        cards: object = None,
        link_name: object = None,
        include_in_menu: object = None,
    ) -> CreatedContent:
        parent = authorization.require_write(parent)
        target = f"{parent}/{make_slug(title, slug)}.md"
        authorization.reject_orphaned_exact_grant(target)
        card_data = None
        include_in_menu = self.check_include_in_menu(include_in_menu)
        if widget is not None or cards is not None:
            # A card page is a widget source, so it states the option outright.
            include_in_menu = bool(include_in_menu)
            card_data = self.check_card_data(authorization, widget, cards)
        return self.content.create_page(
            parent,
            title,
            slug,
            markdown,
            tags,
            draft,
            authorization.user,
            card_image=card_image,
            card_data=card_data,
            link_name=self.check_link_name(link_name),
            include_in_menu=include_in_menu,
        )

    @staticmethod
    def check_link_name(value: object) -> str | None:
        try:
            return parse_link_name(value)
        except ValueError as exc:
            raise ContentError(str(exc)) from exc

    @staticmethod
    def check_include_in_menu(value: object) -> bool | None:
        try:
            return parse_include_in_menu(value)
        except ValueError as exc:
            raise ContentError(str(exc)) from exc

    def check_card_data(
        self, authorization: AuthorizationContext, widget: object, cards: object
    ) -> dict:
        """Validate card data to be written and return its front-matter mapping.

        A target the caller cannot read is refused exactly like a missing one,
        so writing cards cannot be used to discover which paths exist.
        """

        try:
            for card in parse_card_data(widget, cards).cards:
                target = card["target"]
                if target is None:
                    continue
                if not authorization.policy.decide(target).can_read:
                    kind = "page" if target.endswith(".md") else "book"
                    raise ValueError(f"card target {kind} could not be read")
                resolve_card_target(self.content, target)
        except ValueError as exc:
            raise ContentError(str(exc)) from exc
        data = {"cards": cards}
        if widget is not None:
            data["widget"] = widget
        return data

    def read_card_source(self, authorization: AuthorizationContext, path: str) -> dict:
        path = normalize_relative_path(path)
        permission_path = "index.md" if is_home_widget_source(path) else path
        if not authorization.policy.decide(permission_path).can_write:
            raise ContentMissing("page not found")
        if not is_card_source_path(path):
            raise ContentMissing("page not found")
        metadata, markdown, _raw = self.content.read_page(path)
        return {
            "path": path,
            "title": metadata.get("title"),
            "draft": metadata.get("draft"),
            "link_name": metadata.get("link_name"),
            "include_in_menu": metadata.get("include_in_menu") is True,
            "widget": metadata.get("widget"),
            "cards": metadata.get("cards"),
            "markdown": markdown,
            "base_blob_sha": self.content.page_blob_sha(path),
        }

    def write_card_source(
        self,
        authorization: AuthorizationContext,
        path: str,
        *,
        widget: object,
        cards: object,
        markdown: str | None,
        title: str | None,
        draft: bool | None,
        base_blob_sha: str | None,
        link_name: object = None,
        include_in_menu: object = None,
    ) -> tuple[bool, str]:
        """Create or update one widget source; return (created, commit).

        Without ``widget`` and ``cards`` (a text source, or only changing the
        menu settings) any card data already on the page is left alone.

        Home's generated sources take Home's write permission and can only be
        updated, since saving Home is what creates them.
        """

        path = normalize_relative_path(path)
        home_source = is_home_widget_source(path)
        authorization.require_write("index.md" if home_source else path)
        if not is_card_source_path(path):
            raise ContentError("a card source looks like website/hiring-cards.md")
        card_data = None
        only_settings = any(value is not None for value in (link_name, include_in_menu, markdown))
        if widget is not None or cards is not None or not only_settings:
            card_data = self.check_card_data(authorization, widget, cards)
        link_name = self.check_link_name(link_name)
        include_in_menu = self.check_include_in_menu(include_in_menu)
        try:
            metadata, body, _raw = self.content.read_page(path)
        except ContentMissing:
            if home_source or is_widget_source_path(path) or base_blob_sha is not None:
                raise
            parent, _, name = path.rpartition("/")
            slug = name.removesuffix(".md")
            make_slug(slug, slug)
            authorization.require_write(parent)
            authorization.reject_orphaned_exact_grant(path)
            created = self.content.create_page(
                parent,
                title or slug.replace("-", " ").title(),
                slug,
                markdown or "",
                [],
                True if draft is None else draft,
                authorization.user,
                card_data=card_data,
                link_name=link_name,
                include_in_menu=bool(include_in_menu),
            )
            return True, created.commit
        if base_blob_sha is None:
            raise ContentConflict("page exists; send its base_blob_sha to update it")
        if title is not None and title != metadata["title"]:
            raise ContentError("title can only be set when creating a card source")
        commit = self.content.update_page(
            path,
            body if markdown is None else markdown,
            metadata["tags"],
            metadata["draft"] if draft is None else draft,
            authorization.user,
            base_blob_sha=base_blob_sha,
            card_data=card_data,
            link_name=link_name,
            include_in_menu=include_in_menu,
        )
        return False, commit

    def get_home(self, authorization: AuthorizationContext) -> tuple[dict, str, str]:
        """Read Home, leaving out widget source paths the caller may not read."""

        if not authorization.policy.decide("index.md").can_read:
            raise ContentMissing("page not found")
        metadata, markdown, raw = self.content.read_home_page()
        widgets = metadata.get("widgets")
        if not isinstance(widgets, list):
            return metadata, markdown, raw
        visible = []
        for widget in widgets:
            config = widget.get("config") if isinstance(widget, dict) else None
            source = config.get("source") if isinstance(config, dict) else None
            if isinstance(source, str) and not is_home_widget_source(source):
                if not authorization.policy.decide(source).can_read:
                    config = {k: v for k, v in config.items() if k != "source"}
                    widget = {**widget, "config": config}
            visible.append(widget)
        if visible != widgets:
            metadata = {**metadata, "widgets": visible}
            document = parse_page(raw)
            raw = serialize_page(document, metadata={"widgets": visible})
        return metadata, markdown, raw

    def set_container_tags(
        self, authorization: AuthorizationContext, *, path: str, tags: list[str]
    ) -> str:
        writable_path = authorization.require_write(path)
        return self.content.set_container_tags(writable_path, tags, authorization.user)

    def set_book_description(
        self,
        authorization: AuthorizationContext,
        *,
        path: str,
        markdown: str,
        widgets: list[dict] | None = None,
    ) -> str:
        return self.content.set_container_description(
            authorization.require_write(path), markdown, authorization.user, widgets=widgets
        )

    def set_container_public(
        self, authorization: AuthorizationContext, *, path: str, public: bool
    ) -> str:
        return self.content.set_container_public(
            authorization.require_write(path), public, authorization.user
        )

    def set_subtree_public(
        self, authorization: AuthorizationContext, *, path: str, public: bool
    ) -> str:
        return self.content.set_subtree_public(
            authorization.require_write(path), public, authorization.user
        )

    def upload_asset(
        self,
        authorization: AuthorizationContext,
        *,
        book_slug: str,
        filename: str,
        data: bytes,
    ) -> StoredAsset:
        """Store an image for a book the caller may write to.

        Assets are authorized by the book that owns them, not by their own
        ``assets/...`` path: an asset is part of that book's content, so
        uploading one requires exactly what creating a page in it requires.
        """

        book_slug = make_slug(book_slug, book_slug)
        authorization.require_write(book_slug)
        return self.content.store_asset(book_slug, filename, data, authorization.user)

    def get_asset(self, authorization: AuthorizationContext, path: str) -> AssetContent:
        try:
            normalized = normalize_relative_path(path)
            parts = normalized.split("/")
            if len(parts) != 3 or parts[0] != ASSETS_ROOT:
                raise ContentMissing("asset not found")
            authorization.require_read(parts[1])
        except AccessDenied as exc:
            # Indistinguishable from a missing asset, as elsewhere: the reply
            # must not tell an unauthorized caller which books exist.
            raise ContentMissing("asset not found") from exc
        return self.content.read_asset(normalized)

    def delete_asset(
        self, authorization: AuthorizationContext, *, book_slug: str, filename: str
    ) -> str:
        book_slug = make_slug(book_slug, book_slug)
        authorization.require_write(book_slug)
        return self.content.delete_asset(book_slug, filename, authorization.user)

    def list_assets(self, authorization: AuthorizationContext, book_slug: str) -> list[str]:
        try:
            book = authorization.require_read(make_slug(book_slug, book_slug))
        except AccessDenied as exc:
            raise ContentMissing("book not found") from exc
        return self.content.list_assets(book)

    def page_history(self, authorization: AuthorizationContext, path: str) -> list[Revision]:
        path = authorization.require_read(path)
        return self.content.page_history(path)

    def page_diff(
        self,
        authorization: AuthorizationContext,
        path: str,
        from_revision: str,
        to_revision: str,
    ) -> str:
        path = authorization.require_read(path)
        return self.content.page_diff(path, from_revision, to_revision)

    def page_revision_source(
        self, authorization: AuthorizationContext, path: str, revision: str
    ) -> str:
        return self.content.page_revision_source(authorization.require_read(path), revision)

    def restore_page(self, authorization: AuthorizationContext, path: str, revision: str) -> str:
        path = authorization.require_write(path)
        return self.content.restore_page(path, revision, authorization.user)

    # These methods are intentionally present even before a browser transport
    # exposes them.  Future routes must use this service rather than calling
    # ContentRepository directly, keeping the ACL boundary in one place.
    def update_page(self, authorization: AuthorizationContext, path: str, *args, **kwargs) -> str:
        return self.content.update_page(
            authorization.require_write(path), *args, authorization.user, **kwargs
        )

    def set_page_title(self, authorization: AuthorizationContext, path: str, title: str) -> str:
        return self.content.set_page_title(
            authorization.require_write(path), title, authorization.user
        )

    def delete_page(self, authorization: AuthorizationContext, path: str) -> str:
        return self.content.delete_page(
            authorization.require_ungranted_subtree(path), authorization.user
        )

    def delete_book(self, authorization: AuthorizationContext, slug: str) -> str:
        path = authorization.require_ungranted_subtree(make_slug(slug, slug))
        return self.content.delete_book(path, authorization.user)

    def move_page(
        self,
        authorization: AuthorizationContext,
        path: str,
        new_parent: str | None,
        new_slug: str | None,
    ) -> MovedContent:
        authorization.require_admin()
        source = normalize_relative_path(path)
        authorization.require_ungranted_subtree(source)
        parent = normalize_relative_path(new_parent) if new_parent else source.rsplit("/", 1)[0]
        old_slug = source.rsplit("/", 1)[-1].removesuffix(".md")
        target = f"{parent}/{make_slug(old_slug, new_slug or old_slug)}.md"
        authorization.reject_orphaned_exact_grant(target)
        return self.content.move_page(source, parent, new_slug, authorization.user)

    def rename_book(
        self, authorization: AuthorizationContext, slug: str, new_slug: str
    ) -> MovedContent:
        authorization.require_admin()
        source = make_slug(slug, slug)
        authorization.require_ungranted_subtree(source)
        authorization.reject_orphaned_exact_grant(make_slug(source, new_slug))
        return self.content.rename_book(source, new_slug, authorization.user)
