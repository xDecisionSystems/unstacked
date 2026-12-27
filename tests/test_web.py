"""The server-rendered browser UI must gate itself exactly like the JSON API.

The cases here are the ones a plausible implementation gets wrong: an
unauthenticated visitor reaching a real page instead of being bounced to
login, a forced-password-change session finding a way around the tree, two
users with different grants somehow seeing the same content, a bad path
leaking whether it exists via a 403 instead of a 404, and unsanitized page
content escaping into the rendered HTML.
"""

import json
import re
from urllib.parse import parse_qs, urlparse

import pytest
from sqlmodel import Session

from app.auth import hash_password
from app.content import HOME_LAYOUT_FILE
from app.models import Group, Permission, User, UserGroup

PASSWORD = "correct horse battery staple"


@pytest.fixture
def content(app_env):
    """A small real content tree with two independent books."""

    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Alice Book", "alice-book", admin)
    repository.create_page(
        "alice-book", "Secret", "secret", "# Secret\n\nAlice-only body.", [], False, admin
    )
    repository.create_book("Bob Book", "bob-book", admin)
    repository.create_page(
        "bob-book", "Other", "other", "# Other\n\nBob-only body.", [], False, admin
    )
    return repository


def _make_user(app, username, *, password=PASSWORD, must_change_password=False) -> User:
    with Session(app.state.engine) as session:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=hash_password(password),
            display_name=username.title(),
            must_change_password=must_change_password,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        session.expunge(user)
        return user


def _grant(
    app, user_id: int, path_prefix: str, *, group_name: str, can_write: bool = False
) -> None:
    with Session(app.state.engine) as session:
        group = Group(name=group_name)
        session.add(group)
        session.commit()
        session.refresh(group)
        session.add(UserGroup(user_id=user_id, group_id=group.id))
        session.add(
            Permission(
                group_id=group.id, path_prefix=path_prefix, can_read=True, can_write=can_write
            )
        )
        session.commit()


def _login(client, username, password=PASSWORD):
    return client.post(
        "/login", data={"username": username, "password": password}, follow_redirects=False
    )


def _csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "expected a csrf_token hidden field in the rendered form"
    return match.group(1)


# --------------------------------------------------------------------------
# Root route and login
# --------------------------------------------------------------------------


def test_unauthenticated_root_redirects_to_login(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_unauthenticated_settings_redirects_to_login(client):
    """The management hostname never exposes Settings to an anonymous visit."""

    response = client.get("/settings", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_page_renders_a_form_for_an_unauthenticated_visitor(client):
    response = client.get("/login")
    assert response.status_code == 200
    assert 'name="username"' in response.text
    assert 'name="password"' in response.text
    assert 'id="username"' in response.text
    assert 'autocomplete="username"' in response.text
    assert 'id="password"' in response.text
    assert 'autocomplete="current-password"' in response.text


def test_successful_login_reaches_the_tree(client):
    """Logging in via the HTML form sets a cookie and lands on the tree."""

    login = _login(client, "admin")
    assert login.status_code == 303
    assert login.headers["location"] == "/tree"

    root = client.get("/", follow_redirects=False)
    assert root.headers["location"] == "/tree"

    tree = client.get("/tree")
    assert tree.status_code == 200
    assert 'aria-label="Settings"' in tree.text


def test_failed_login_shows_an_inline_error_without_a_redirect(client):
    response = _login(client, "admin", password="not the right password")
    assert response.status_code == 401
    assert "Invalid username or password" in response.text
    # No session was established.
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


# --------------------------------------------------------------------------
# Mandatory first password change
# --------------------------------------------------------------------------


def test_forced_password_change_session_cannot_reach_the_tree(app_env, client):
    app, _settings, _admin, _token = app_env
    _make_user(app, "newhire", must_change_password=True)

    login = _login(client, "newhire")
    assert login.headers["location"] == "/change-password"

    assert client.get("/tree", follow_redirects=False).status_code == 403
    assert client.get("/", follow_redirects=False).headers["location"] == "/change-password"


def test_change_password_flow_unblocks_the_tree(app_env, client):
    app, _settings, _admin, _token = app_env
    _make_user(app, "newhire", must_change_password=True)
    _login(client, "newhire")

    form_page = client.get("/change-password")
    assert form_page.status_code == 200
    csrf_token = _csrf_from(form_page.text)

    wrong = client.post(
        "/change-password",
        data={
            "csrf_token": csrf_token,
            "current_password": "definitely wrong",
            "new_password": "a whole new passphrase",
        },
    )
    assert wrong.status_code == 400
    assert "incorrect" in wrong.text

    changed = client.post(
        "/change-password",
        data={
            "csrf_token": csrf_token,
            "current_password": PASSWORD,
            "new_password": "a whole new passphrase",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert changed.headers["location"] == "/tree"
    assert client.get("/tree").status_code == 200


def test_regular_user_can_open_their_own_password_change_page(app_env, client):
    app, _settings, _admin, _token = app_env
    _make_user(app, "newhire")
    _login(client, "newhire")

    page = client.get("/change-password")
    assert page.status_code == 200
    assert "Choose a new password for your account." in page.text
    tree = client.get("/tree").text
    assert 'class="account-menu"' in tree
    assert 'href="/change-password"' in tree
    assert 'action="/logout"' in tree


def test_forgot_password_sends_a_reset_only_for_an_active_matching_email(
    app_env, client, monkeypatch
):
    app, settings, _admin, _token = app_env
    user = _make_user(app, "reset-user")
    settings.public_base_url = "https://wiki.example.test"
    delivered = []
    def capture_reset(_config, recipient, url):
        delivered.append((recipient, url))

    monkeypatch.setattr("app.web.mailer.send_password_reset", capture_reset)

    known = client.post("/forgot-password", data={"email": user.email})
    unknown = client.post("/forgot-password", data={"email": "missing@example.com"})
    assert "If that email belongs" in known.text
    assert known.text == unknown.text
    assert [recipient for recipient, _url in delivered] == [user.email]

    token = parse_qs(urlparse(delivered[0][1]).query)["token"][0]
    reset = client.post(
        f"/reset-password?token={token}",
        data={"password": "a fresh secure password"},
        follow_redirects=False,
    )
    assert reset.headers["location"] == "/login"
    assert _login(client, "reset-user", password="a fresh secure password").status_code == 303


def test_accepting_an_invite_creates_the_account_and_lets_the_user_sign_in(
    app_env, client, monkeypatch
):
    _app, settings, _admin, token = app_env
    settings.public_base_url = "https://wiki.example.test"
    smtp_path = settings.smtp_config_path
    smtp_path.parent.mkdir(parents=True, exist_ok=True)
    smtp_path.write_text(
        '{"host":"smtp.example.test","from_email":"no-reply@example.com"}', encoding="utf-8"
    )
    delivered = []
    monkeypatch.setattr(
        "app.admin_api.mailer.send_user_invite",
        lambda _config, recipient, url: delivered.append((recipient, url)),
    )
    monkeypatch.setattr("app.web.mailer.send_account_created_notification", lambda *a, **k: None)

    invited = client.post(
        "/api/admin/users/invite",
        json={"email": "newhire@example.com", "display_name": "New Hire"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert invited.status_code == 200

    token_value = parse_qs(urlparse(delivered[0][1]).query)["token"][0]
    page = client.get(f"/accept-invite?token={token_value}")
    assert page.status_code == 200
    assert "newhire@example.com" in page.text
    assert "New Hire" in page.text

    too_short = client.post(
        f"/accept-invite?token={token_value}",
        data={"username": "newhire", "password": "too short"},
    )
    assert too_short.status_code == 400
    assert "at least 12 characters" in too_short.text

    accepted = client.post(
        f"/accept-invite?token={token_value}",
        data={"username": "newhire", "password": "a fresh secure password"},
        follow_redirects=False,
    )
    assert accepted.headers["location"] == "/login"

    signed_in = client.post(
        "/auth/login",
        json={"username": "newhire", "password": "a fresh secure password"},
    )
    assert signed_in.status_code == 200
    assert signed_in.json()["must_change_password"] is False
    assert signed_in.json()["display_name"] == "New Hire"

    reused = client.post(
        f"/accept-invite?token={token_value}",
        data={"username": "someone-else", "password": "second attempt password"},
        follow_redirects=False,
    )
    assert reused.status_code == 409
    assert "already been used" in reused.text


def test_accept_invite_rejects_an_unknown_or_tampered_token(client):
    page = client.get("/accept-invite?token=not-a-real-token")
    assert page.status_code == 200
    assert "invalid or has expired" in page.text


def test_accepting_an_admin_invite_grants_admin_access(app_env, client, monkeypatch):
    _app, settings, _admin, token = app_env
    settings.public_base_url = "https://wiki.example.test"
    smtp_path = settings.smtp_config_path
    smtp_path.parent.mkdir(parents=True, exist_ok=True)
    smtp_path.write_text(
        '{"host":"smtp.example.test","from_email":"no-reply@example.com"}', encoding="utf-8"
    )
    delivered = []
    monkeypatch.setattr(
        "app.admin_api.mailer.send_user_invite",
        lambda _config, recipient, url: delivered.append((recipient, url)),
    )
    monkeypatch.setattr("app.web.mailer.send_account_created_notification", lambda *a, **k: None)
    invited = client.post(
        "/api/admin/users/invite",
        json={"email": "newadmin@example.com", "display_name": "New Admin", "is_admin": True},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert invited.status_code == 200

    token_value = parse_qs(urlparse(delivered[0][1]).query)["token"][0]
    client.post(
        f"/accept-invite?token={token_value}",
        data={"username": "newadmin", "password": PASSWORD},
        follow_redirects=False,
    )

    signed_in = client.post("/auth/login", json={"username": "newadmin", "password": PASSWORD})
    assert signed_in.status_code == 200
    assert signed_in.json()["is_admin"] is True


def test_accepting_an_invite_notifies_active_admins_to_assign_groups(
    app_env, client, monkeypatch
):
    """Every active admin is told, the new account is not, and a deactivated
    or non-admin account never hears about it."""

    app, settings, _admin, token = app_env
    settings.public_base_url = "https://wiki.example.test"
    smtp_path = settings.smtp_config_path
    smtp_path.parent.mkdir(parents=True, exist_ok=True)
    smtp_path.write_text(
        '{"host":"smtp.example.test","from_email":"no-reply@example.com"}', encoding="utf-8"
    )
    second_admin = _make_user(app, "second-admin")
    with Session(app.state.engine) as session:
        persisted = session.get(User, second_admin.id)
        persisted.is_admin = True
        session.add(persisted)
        session.commit()
    inactive_admin = _make_user(app, "retired-admin")
    with Session(app.state.engine) as session:
        persisted = session.get(User, inactive_admin.id)
        persisted.is_admin = True
        persisted.is_active = False
        session.add(persisted)
        session.commit()
    _make_user(app, "regular-user")

    invited_delivered = []
    monkeypatch.setattr(
        "app.admin_api.mailer.send_user_invite",
        lambda _config, recipient, url: invited_delivered.append((recipient, url)),
    )
    notified = []
    monkeypatch.setattr(
        "app.web.mailer.send_account_created_notification",
        lambda _config, recipient, **kwargs: notified.append((recipient, kwargs)),
    )

    client.post(
        "/api/admin/users/invite",
        json={"email": "newhire2@example.com", "display_name": "New Hire Two"},
        headers={"Authorization": f"Bearer {token}"},
    )
    token_value = parse_qs(urlparse(invited_delivered[0][1]).query)["token"][0]
    client.post(
        f"/accept-invite?token={token_value}",
        data={"username": "newhire2", "password": PASSWORD},
        follow_redirects=False,
    )

    recipients = {recipient for recipient, _kwargs in notified}
    assert recipients == {"admin@example.com", "second-admin@example.com"}
    assert "retired-admin@example.com" not in recipients
    assert "newhire2@example.com" not in recipients
    _recipient, kwargs = notified[0]
    assert kwargs["username"] == "newhire2"
    assert kwargs["display_name"] == "New Hire Two"
    assert kwargs["settings_url"] == "https://wiki.example.test/settings#users-section"


# --------------------------------------------------------------------------
# ACL-filtered tree and page view
# --------------------------------------------------------------------------


def test_two_users_with_different_grants_see_different_trees(app_env, client, content):
    app, _settings, _admin, _token = app_env
    alice = _make_user(app, "alice")
    bob = _make_user(app, "bob")
    _grant(app, alice.id, "alice-book", group_name="alice-group")
    _grant(app, bob.id, "bob-book", group_name="bob-group")

    _login(client, "alice")
    alice_tree = client.get("/books")
    assert "Alice Book" in alice_tree.text
    assert "Bob Book" not in alice_tree.text
    client.cookies.clear()

    _login(client, "bob")
    bob_tree = client.get("/books")
    assert "Bob Book" in bob_tree.text
    assert "Alice Book" not in bob_tree.text


# --------------------------------------------------------------------------
# Book dashboard (cards)
# --------------------------------------------------------------------------


def test_dashboard_renders_a_card_per_book_linked_to_its_book_page(client, content):
    _login(client, "admin")
    page = client.get("/books")
    assert page.status_code == 200
    assert 'data-key="alice-book"' in page.text
    assert 'data-key="bob-book"' in page.text
    assert 'href="/books/alice-book"' in page.text
    assert 'href="/books/bob-book"' in page.text


def test_home_only_shows_featured_content_and_navigation_exposes_libraries(client, content):
    _login(client, "admin")

    home = client.get("/tree")
    assert 'href="/books"' in home.text
    assert 'href="/pages"' in home.text
    assert "Alice Book" not in home.text
    assert "Secret" not in home.text

    csrf = _csrf_from(home.text)
    assert client.post(
        "/home/feature",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "featured",
            "return_to": "/tree",
        },
        follow_redirects=False,
    ).status_code == 303
    home = client.get("/tree")
    assert "Secret" in home.text
    assert "Bob Book" not in home.text


def test_pages_view_lists_only_pages_the_user_can_read(app_env, client, content):
    app, _settings, _admin, _token = app_env
    alice = _make_user(app, "alice")
    _grant(app, alice.id, "alice-book", group_name="alice-pages")

    _login(client, "alice")
    pages = client.get("/pages")
    assert pages.status_code == 200
    assert "Secret" in pages.text
    assert "Other" not in pages.text
    assert 'href="/pages/alice-book/secret"' in pages.text


def test_admin_can_feature_a_page_or_book_on_home(client, content):
    _login(client, "admin")
    csrf = _csrf_from(client.get("/tree").text)
    assert client.post(
        "/home/feature",
        data={"csrf_token": csrf, "target": "alice-book", "grid_id": "featured"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/home/feature",
        data={"csrf_token": csrf, "target": "alice-book/secret.md", "grid_id": "featured"},
        follow_redirects=False,
    ).status_code == 303

    page = client.get("/tree")

    assert "Featured" in page.text
    assert 'href="/books/alice-book"' in page.text
    assert 'href="/pages/alice-book/secret"' in page.text


# --------------------------------------------------------------------------
# Editable, widget-based Home (Phase 3 of plan_editable_widget_home.md)
# --------------------------------------------------------------------------


def test_home_renders_the_index_page_body_and_the_featured_widget(client, content):
    _login(client, "admin")
    csrf = _csrf_from(client.get("/tree").text)
    client.post(
        "/home/feature",
        data={"csrf_token": csrf, "target": "alice-book/secret.md", "grid_id": "featured"},
        follow_redirects=False,
    )

    home = client.get("/tree")
    assert home.status_code == 200
    # The starter body written by ContentRepository's bootstrap, rendered as
    # actual Markdown -- not the old fixed Branding-sourced heading.
    assert "Your featured books and pages." in home.text
    # The featured widget, rendered below the body in its own fixed slot.
    assert "Featured" in home.text
    assert 'href="/pages/alice-book/secret"' in home.text
    assert "Secret" in home.text


def test_home_renders_a_generic_data_cards_widget(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Research", "research", admin)
    content.create_page("research", "Card data", "cards", "Internal data", [], True, admin)
    source = content.docs / "research" / "cards.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "title: Card data\n",
            "title: Card data\nwidget:\n"
            "  title: Funded Projects & Grants\n"
            "  text: Current and **recent** work.\n"
            "  filters:\n"
            "    - id: research\n"
            "      label: Research\n"
            "cards:\n"
            "  - title: Human-AI Collaboration\n"
            "    text: Safer *autonomous* systems.\n"
            "    label: Office of Naval Research\n"
            "    date: Aug 2021\n"
            "    target: research\n"
            "    filters: [research]\n",
        ),
        encoding="utf-8",
    )
    content.update_home_page(
        "",
        [
            {
                "id": "projects",
                "type": "data-cards",
                "config": {"source": "research/cards.md"},
            }
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )

    _login(client, "admin")
    home = client.get("/tree")
    assert 'class="data-card-grid"' in home.text
    assert "Human-AI Collaboration" in home.text
    assert "Office of Naval Research" in home.text
    assert 'href="/books/research"' in home.text
    assert 'class="data-cards-widget"' in home.text
    assert "Current and <strong>recent</strong> work." in home.text
    assert "Safer <em>autonomous</em> systems." in home.text
    assert 'data-card-filter="research"' in home.text
    assert 'data-card-filters="research"' in home.text


def test_home_renders_switching_cards_text_as_markdown_like_data_cards(app_env, client):
    """``switching-cards`` shares ``data-cards``'s renderer and template.

    Before this fix, ``_render_content_widgets`` only Markdown-rendered text
    for the literal type ``"data-cards"``, so a ``switching-cards`` widget's
    intro and card text were passed through raw instead of as HTML, and the
    template's ``text_html`` guard silently dropped them entirely.
    """

    app, _settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Research", "research", admin)
    content.create_page("research", "Card data", "cards", "Internal data", [], True, admin)
    source = content.docs / "research" / "cards.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "title: Card data\n",
            "title: Card data\nwidget:\n"
            "  text: Current and **recent** work.\n"
            "cards:\n"
            "  - title: Human-AI Collaboration\n"
            "    text: Safer *autonomous* systems.\n",
        ),
        encoding="utf-8",
    )
    content.update_home_page(
        "",
        [
            {
                "id": "projects",
                "type": "switching-cards",
                "config": {"source": "research/cards.md"},
            }
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )

    _login(client, "admin")
    home = client.get("/tree")
    assert "Current and <strong>recent</strong> work." in home.text
    assert "Safer <em>autonomous</em> systems." in home.text
    assert "data-scroll-row" in home.text
    assert "data-continuous" not in home.text


def test_a_non_admin_reader_sees_a_home_widgets_generated_source_content(app_env, client):
    """A generated Home widget source must inherit Home's own read permission.

    ``widget-sources/home-<id>.md`` has no ACL rows of its own -- before this
    fix, checking its literal path against the ACL (rather than substituting
    ``index.md``, the same substitution the write path already made) meant
    every non-admin viewer saw an empty widget on a page they could otherwise
    read in full, including the default-open Home page every active user can
    read regardless of group membership.
    """

    app, _settings, admin, _token = app_env
    content = app.state.content
    entries = content.ensure_widget_sources(
        "index.md", [{"id": "notice", "type": "text", "config": {}}], admin
    )
    source = content.docs / entries[0]
    source.write_text(
        "---\ntitle: Home notice\ndraft: true\nwidget_source: true\n---\n\n"
        "Reachable by every reader.\n",
        encoding="utf-8",
    )
    content.update_home_page(
        "",
        [{"id": "notice", "type": "text", "config": {"source": entries[0]}}],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    _make_user(app, "reader")

    _login(client, "reader")
    home = client.get("/tree")
    assert home.status_code == 200
    assert "Reachable by every reader." in home.text


def test_page_renders_a_text_widget_from_an_authorized_markdown_source(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Handbook", "handbook", admin)
    content.create_page(
        "handbook", "Reusable", "reusable", "A **shared** notice.", [], False, admin
    )
    content.create_page("handbook", "Overview", "overview", "Page body.", [], False, admin)
    path = content.docs / "handbook" / "overview.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "title: Overview\n",
            "title: Overview\nwidgets:\n"
            "  - id: notice\n"
            "    type: text\n"
            "    config:\n"
            "      source: handbook/reusable.md\n",
        ),
        encoding="utf-8",
    )

    _login(client, "admin")
    page = client.get("/pages/handbook/overview")
    assert page.status_code == 200
    assert "A <strong>shared</strong> notice." in page.text
    assert 'class="page-body widget-text"' in page.text


def test_home_renders_multiple_featured_widgets_with_disjoint_grids_and_titles(app_env, client):
    """Two ``featured`` widgets on one Home page each show only their own grid.

    Exercises multiple widget instances the way the editor UI will once
    phase 4 lands: ``update_home_page`` with two ``featured`` entries, each
    fed via ``feature_on_home(..., grid_id=<its own id>, ...)``. Only the
    widget with a non-empty ``config.title`` renders a visible ``<h2>``.
    """

    app, _settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Research Book", "research-book", admin)
    content.create_book("News Book", "news-book", admin)
    content.update_home_page(
        "Multiple grids.",
        [
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
            {"id": "news", "type": "featured", "config": {}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    content.feature_on_home("research-book", "research", admin)
    content.feature_on_home("news-book", "news", admin)

    _login(client, "admin")
    home = client.get("/tree")
    assert home.status_code == 200

    sections = re.findall(r'<section class="main-pages home-widget".*?</section>', home.text, re.S)
    assert len(sections) == 2
    research_section = next(s for s in sections if "Research Book" in s)
    news_section = next(s for s in sections if s is not research_section)

    assert 'href="/books/research-book"' in research_section
    assert "News Book" not in research_section
    assert "<h2>Research</h2>" in research_section

    assert 'href="/books/news-book"' in news_section
    assert "Research Book" not in news_section
    assert "<h2>" not in news_section
    # No visible title -> aria-label falls back to a non-empty derived label.
    assert 'aria-label=""' not in news_section


def test_home_edit_button_visibility_follows_write_access_not_admin_status(app_env, client):
    app, _settings, _admin, _token = app_env
    writer = _make_user(app, "writer")
    _grant(app, writer.id, "index.md", group_name="home-writers", can_write=True)
    _make_user(app, "reader")

    _login(client, "writer")
    home = client.get("/tree")
    assert 'href="/home/edit"' in home.text
    assert client.get("/home/edit").status_code == 200

    _login(client, "reader")
    home = client.get("/tree")
    assert 'href="/home/edit"' not in home.text
    assert client.get("/home/edit").status_code == 404


def test_home_edit_round_trip_updates_markdown_and_title(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    _login(client, "admin")

    editor = client.get("/home/edit")
    assert editor.status_code == 200
    assert "Your featured books and pages." in editor.text
    assert "toastui-editor-all.min.js" in editor.text
    assert 'name="widgets_json"' in editor.text
    assert 'data-id="featured"' in editor.text
    csrf_token = _csrf_from(editor.text)
    blob_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)

    saved = client.post(
        "/home/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": blob_sha,
            "title": "Welcome",
            "markdown": "# Welcome\n\nUpdated home copy.",
            "widgets_json": json.dumps([{"id": "featured", "type": "featured", "config": {}}]),
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/tree"

    metadata, markdown, _raw = content.read_home_page()
    assert markdown == "# Welcome\n\nUpdated home copy."
    assert metadata["title"] == "Welcome"
    home = client.get("/tree")
    assert "Updated home copy." in home.text


def test_home_edit_rejects_a_stale_save_without_overwriting(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    _login(client, "admin")

    editor = client.get("/home/edit")
    csrf_token = _csrf_from(editor.text)
    stale_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
    content.update_home_page(
        "Changed elsewhere",
        [{"id": "featured", "type": "featured", "config": {}}],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )

    response = client.post(
        "/home/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": stale_sha,
            "title": "Home",
            "markdown": "Would overwrite",
            "widgets_json": json.dumps([{"id": "featured", "type": "featured", "config": {}}]),
        },
    )
    assert response.status_code == 409
    assert "changed since you opened it" in response.text
    assert content.read_home_page()[1] == "Changed elsewhere"


def test_page_save_succeeds_even_when_widget_source_creation_fails_afterward(
    app_env, client, monkeypatch
):
    """A page save must not be reported as failed once its content commit lands.

    ``ensure_widget_sources`` runs as a second, independent git operation
    after the page's own content is already committed. Before this fix, a
    failure there routed the response through the editor's error path --
    which claims nothing was saved -- even though the page's markdown had
    already landed. The affected widget still surfaces its own error on the
    next render via the existing widget_errors mechanism; this test only
    covers that the save itself is reported (and behaves) as the success it
    is.
    """

    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Leave", "leave", "Original", [], False, admin)
    monkeypatch.setattr(
        "app.content.ContentRepository.ensure_widget_sources",
        lambda self, location, widgets, actor: (_ for _ in ()).throw(OSError("disk full")),
    )
    _login(client, "admin")
    editor = client.get("/pages/handbook/leave/edit")
    csrf_token = _csrf_from(editor.text)
    stale_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)

    response = client.post(
        "/pages/handbook/leave/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": stale_sha,
            "markdown": "Saved despite the widget-source failure",
            "tags": "",
            "widgets_json": json.dumps([{"id": "notice", "type": "text", "config": {}}]),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert repository.read_page("handbook/leave.md")[1] == (
        "Saved despite the widget-source failure"
    )


def test_home_edit_widget_validation_error_redisplays_the_submitted_widgets_not_empty(
    app_env, client
):
    """A widget-list validation error must not empty the widget tray.

    Two widget ids that would generate the same source filename make
    ``_generated_widget_entries`` raise before ``save_home`` ever computes a
    usable ``widgets`` list. Before this fix, that left ``widgets`` at its
    ``[]`` default and the redisplayed editor showed an empty tray -- a user
    who didn't notice and saved again would resubmit ``widgets_json=[]`` and
    silently delete every widget already on Home.
    """

    app, _settings, admin, _token = app_env
    content = app.state.content
    _login(client, "admin")

    editor = client.get("/home/edit")
    csrf_token = _csrf_from(editor.text)

    response = client.post(
        "/home/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": content.home_page_blob_sha(),
            "title": "Home",
            "markdown": "Body",
            "widgets_json": json.dumps(
                [
                    {"id": "Announcement", "type": "text", "config": {}},
                    {"id": "announcement", "type": "text", "config": {}},
                ]
            ),
        },
    )
    assert response.status_code == 422
    assert 'data-id="Announcement"' in response.text
    assert 'data-id="announcement"' in response.text


def test_home_edit_reorders_widgets_and_persists_the_new_order(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    content.update_home_page(
        "Body",
        [
            {"id": "featured", "type": "featured", "config": {}},
            {"id": "extra", "type": "featured", "config": {"note": "second"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    _login(client, "admin")

    editor = client.get("/home/edit")
    assert editor.status_code == 200
    # Both widgets appear in the tray, in their stored order.
    assert editor.text.index('data-id="featured"') < editor.text.index('data-id="extra"')
    csrf_token = _csrf_from(editor.text)
    blob_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)

    saved = client.post(
        "/home/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": blob_sha,
            "title": "Home",
            "markdown": "Body",
            "widgets_json": json.dumps(
                [
                    {"id": "extra", "type": "featured", "config": {"note": "second"}},
                    {"id": "featured", "type": "featured", "config": {}},
                ]
            ),
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303

    metadata, _markdown, _raw = content.read_home_page()
    assert [entry["id"] for entry in metadata["widgets"]] == ["extra", "featured"]


def test_home_edit_renders_multiple_featured_grids_with_their_titles(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    content.update_home_page(
        "Body",
        [
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
            {"id": "it", "type": "featured", "config": {}},
            {"id": "news", "type": "featured", "config": {"title": "News Desk"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    _login(client, "admin")

    editor = client.get("/home/edit")
    assert editor.status_code == 200
    text = editor.text
    assert 'data-id="research"' in text
    assert 'data-id="it"' in text
    assert 'data-id="news"' in text
    # Each row's title input is pre-filled from that widget's own config.
    assert 'value="Research" aria-label="Title for the research widget"' in text
    assert 'value="News Desk" aria-label="Title for the news widget"' in text
    # The "it" grid has no title configured -> its input starts empty.
    assert 'value="" aria-label="Title for the it widget"' in text


def test_home_editor_widget_tray_includes_add_edit_remove_markup(app_env, client):
    # This UI is pure client-side JS wired to the widget tray's DOM -- this
    # test guards the server-rendered markup/attributes that JS depends on
    # (see app/templates/home_editor.html), since browser interaction itself
    # is out of scope for the FastAPI TestClient.
    app, _settings, _admin, _token = app_env
    _login(client, "admin")

    editor = client.get("/home/edit")
    assert editor.status_code == 200
    text = editor.text

    # Add-widget control. A nested <form> here would be invalid HTML --
    # browsers silently drop it, breaking the JS wiring and letting the
    # button fall through to submit the outer Home-edit form instead.
    assert '<div id="add-widget-form" class="widget-add-form">' in text
    assert '<button type="button" id="add-widget-submit">Add widget</button>' in text
    assert 'id="add-widget-id"' in text
    assert 'id="add-widget-type"' in text
    assert '<option value="text">Text</option>' in text
    assert 'id="add-widget-title"' in text
    assert 'Source created when saved' in text
    assert '<p class="error-message" id="add-widget-error" hidden></p>' in text

    # Every rendered row carries a title input and a remove button.
    assert 'class="widget-title-input"' in text
    assert 'class="widget-remove danger"' in text
    assert 'aria-label="Delete the featured widget"' in text


def test_feature_star_toggles_in_place_on_a_book_page(client, content):
    _login(client, "admin")
    book = client.get("/books/alice-book")
    csrf = _csrf_from(book.text)
    assert 'class="feature-star"' in book.text
    assert "☆" in book.text

    featured = client.post(
        "/home/feature",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "featured",
            "return_to": "/books/alice-book",
        },
        follow_redirects=False,
    )
    assert featured.status_code == 303
    assert featured.headers["location"] == "/books/alice-book"
    selected = client.get("/books/alice-book")
    assert 'class="feature-star is-featured"' in selected.text
    assert "★" in selected.text

    removed = client.post(
        "/home/remove",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "featured",
            "return_to": "/books/alice-book",
        },
        follow_redirects=False,
    )
    assert removed.headers["location"] == "/books/alice-book"


def _read_home_layout_text(content) -> str | None:
    path = content.root / HOME_LAYOUT_FILE
    return path.read_text(encoding="utf-8") if path.exists() else None


def test_feature_and_remove_reject_an_unconfigured_grid_id_without_touching_home_layout(
    client, content
):
    """A ``grid_id`` that isn't a configured ``featured`` widget is rejected outright.

    Mirrors the widget registry's own posture toward an unknown widget
    ``type``: the request is a 400, not a silent write that would leave an
    orphaned grid nothing ever renders.
    """

    _login(client, "admin")
    csrf = _csrf_from(client.get("/tree").text)
    before = _read_home_layout_text(content)

    feature_response = client.post(
        "/home/feature",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "not-a-configured-grid",
            "return_to": "/tree",
        },
        follow_redirects=False,
    )
    assert feature_response.status_code == 400
    assert _read_home_layout_text(content) == before

    remove_response = client.post(
        "/home/remove",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "not-a-configured-grid",
            "return_to": "/tree",
        },
        follow_redirects=False,
    )
    assert remove_response.status_code == 400
    assert _read_home_layout_text(content) == before


def test_feature_home_targets_exactly_the_submitted_non_default_grid(app_env, client, content):
    """Toggling into a second, non-default ``featured`` grid only writes that grid.

    Sets up a second ``featured`` widget (``research``) alongside the
    starter ``featured`` widget the same way the future editor UI will, then
    confirms ``/home/feature`` with ``grid_id=research`` lands the target in
    ``research`` and leaves ``featured`` untouched.
    """

    app, _settings, admin, _token = app_env
    content.update_home_page(
        "Multiple grids.",
        [
            {"id": "featured", "type": "featured", "config": {}},
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )

    _login(client, "admin")
    csrf = _csrf_from(client.get("/tree").text)
    response = client.post(
        "/home/feature",
        data={
            "csrf_token": csrf,
            "target": "alice-book/secret.md",
            "grid_id": "research",
            "return_to": "/tree",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert content.home_items("research") == ["alice-book/secret.md"]
    assert content.home_items("featured") == []


def test_feature_home_toggles_the_same_target_into_two_grids_independently(
    app_env, client, content
):
    app, _settings, admin, _token = app_env
    content.update_home_page(
        "Multiple grids.",
        [
            {"id": "featured", "type": "featured", "config": {}},
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )

    _login(client, "admin")
    csrf = _csrf_from(client.get("/tree").text)
    for grid_id in ("featured", "research"):
        response = client.post(
            "/home/feature",
            data={
                "csrf_token": csrf,
                "target": "alice-book/secret.md",
                "grid_id": grid_id,
                "return_to": "/tree",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    assert content.home_items("featured") == ["alice-book/secret.md"]
    assert content.home_items("research") == ["alice-book/secret.md"]


# --------------------------------------------------------------------------
# Card popover (Phase 5 of plan_multiple_featured_grids.md)
# --------------------------------------------------------------------------


def test_card_popover_lists_every_configured_grid_with_correct_checked_state(
    app_env, client, content
):
    """The card popover's checkboxes reflect real per-grid membership.

    Configures three grids (two with titles, one without) and features one
    page into two of them but not the third, then confirms
    ``/books/<slug>``'s rendered popover shows exactly the right
    checked/unchecked state per grid, labeled by title where set and by id
    otherwise.
    """

    app, _settings, admin, _token = app_env
    content.update_home_page(
        "Multiple grids.",
        [
            {"id": "featured", "type": "featured", "config": {}},
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
            {"id": "news", "type": "featured", "config": {"title": "News"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    content.feature_on_home("alice-book/secret.md", "featured", admin)
    content.feature_on_home("alice-book/secret.md", "research", admin)

    _login(client, "admin")
    page = client.get("/books/alice-book")
    assert page.status_code == 200
    popover = re.search(r'<details class="feature-popover"[^>]*>.*?</details>', page.text, re.S)
    assert popover, "expected the page card's feature popover to render"
    panel = popover.group(0)

    def checked(grid_id: str) -> bool:
        match = re.search(rf'data-grid-id="{grid_id}"([^>]*)>', panel)
        assert match, f"expected a checkbox for grid '{grid_id}'"
        return "checked" in match.group(1)

    assert checked("featured")
    assert checked("research")
    assert not checked("news")
    assert "Research" in panel
    assert "News" in panel


def test_card_popover_shows_empty_state_with_zero_grids_configured(app_env, client, content):
    """A fresh repo with every ``featured`` grid removed must not show an empty checkbox list."""

    app, _settings, admin, _token = app_env
    content.update_home_page(
        "No grids.", [], admin, base_blob_sha=content.home_page_blob_sha()
    )

    _login(client, "admin")
    page = client.get("/books/alice-book")
    assert page.status_code == 200
    assert "No featured grids yet" in page.text
    assert 'href="/home/edit"' in page.text
    assert "feature-grid-checkbox" not in page.text
    # The closed-state star still renders sensibly with nothing to feature.
    assert 'class="feature-star"' in page.text


def test_card_feature_popover_is_admin_only_across_book_books_and_pages(app_env, client, content):
    app, _settings, _admin, _token = app_env
    reader = _make_user(app, "reader")
    _grant(app, reader.id, "alice-book", group_name="reader-group")

    _login(client, "admin")
    assert 'class="feature-popover"' in client.get("/books/alice-book").text
    assert 'class="feature-popover"' in client.get("/books").text
    assert 'class="feature-popover"' in client.get("/pages").text
    client.cookies.clear()

    _login(client, "reader")
    assert 'class="feature-popover"' not in client.get("/books/alice-book").text
    assert 'class="feature-popover"' not in client.get("/books").text
    assert 'class="feature-popover"' not in client.get("/pages").text


def test_tree_widget_remove_control_targets_its_own_grid_id_not_a_hardcoded_default(
    app_env, client, content
):
    """``tree.html``'s own remove form must target the widget it is actually rendering.

    Before this fix, every widget's remove form hardcoded ``grid_id=featured``
    regardless of which grid the card belonged to -- a real bug once more
    than one grid can exist.
    """

    app, _settings, admin, _token = app_env
    content.update_home_page(
        "Multiple grids.",
        [
            {"id": "featured", "type": "featured", "config": {}},
            {"id": "research", "type": "featured", "config": {"title": "Research"}},
        ],
        admin,
        base_blob_sha=content.home_page_blob_sha(),
    )
    content.feature_on_home("alice-book/secret.md", "research", admin)

    _login(client, "admin")
    home = client.get("/tree")
    assert home.status_code == 200
    match = re.search(r'<input type="hidden" name="grid_id" value="([^"]+)">', home.text)
    assert match, "expected the widget card's remove form to carry a grid_id"
    assert match.group(1) == "research"


def test_the_add_book_button_is_admin_only(app_env, client, content):
    app, _settings, _admin, _token = app_env
    _make_user(app, "reader")

    _login(client, "admin")
    admin_page = client.get("/books")
    assert "new-book-popover" in admin_page.text
    client.cookies.clear()

    _login(client, "reader")
    reader_page = client.get("/books")
    assert "new-book-popover" not in reader_page.text


def test_dashboard_empty_state_when_no_books_are_visible(app_env, client):
    app, _settings, _admin, _token = app_env
    _make_user(app, "reader")

    _login(client, "reader")
    page = client.get("/books")
    assert "Nothing here yet" in page.text
    assert 'id="book-cards"' not in page.text


# --------------------------------------------------------------------------
# Book overview page (one grid of page cards)
# --------------------------------------------------------------------------


@pytest.fixture
def book_with_pages(app_env):
    """A book whose pages all live directly in the book."""

    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Overview", "overview", "# Overview", [], False, admin)
    repository.create_page("handbook", "Leave", "leave", "# Leave", [], False, admin)
    repository.create_page("handbook", "Travel", "travel", "# Travel", [], True, admin)
    return repository


def test_book_page_renders_one_grid_of_page_cards(client, book_with_pages):
    _login(client, "admin")
    page = client.get("/books/handbook")
    assert page.status_code == 200
    assert 'href="/pages/handbook/leave"' in page.text
    assert 'href="/pages/handbook/travel"' in page.text
    assert 'class="page-cards book-page-grid"' in page.text
    assert "chapter-row" not in page.text


def test_book_page_shows_direct_pages(client, book_with_pages):
    _login(client, "admin")
    page = client.get("/books/handbook")
    assert 'href="/pages/handbook/overview"' in page.text


def test_book_page_renders_an_optional_page_card_image(client, book_with_pages):
    page_file = book_with_pages.docs / "handbook" / "overview.md"
    page_file.write_text(
        page_file.read_text(encoding="utf-8").replace(
            "draft: false", "draft: false\ncard_image: assets/handbook/cover.png"
        ),
        encoding="utf-8",
    )
    _login(client, "admin")

    page = client.get("/books/handbook")
    assert 'class="page-card-image" src="/assets/assets/handbook/cover.png"' in page.text


def test_book_page_carries_page_drag_reorder_markup(client, book_with_pages):
    """Page cards are draggable with a stable key and load the shared script."""

    _login(client, "admin")
    page = client.get("/books/handbook")
    assert '<script src="/static/reorder.js?v=' in page.text
    assert "initDragReorder(document.querySelector('#book-page-cards')" in page.text
    assert 'class="drag-handle"' not in page.text
    assert 'class="page-card" draggable="true" data-key="handbook/leave"' in page.text
    assert 'data-parent="handbook"' in page.text
    assert 'aria-label="Scroll pages left"' not in page.text
    assert 'aria-label="Scroll pages right"' not in page.text


def test_book_page_has_no_chapter_collapse_controls(client, book_with_pages):
    _login(client, "admin")
    page = client.get("/books/handbook")
    assert 'class="row-toggle"' not in page.text
    assert 'id="book-page-cards"' in page.text


def test_creation_popovers_have_no_slug_field(client, book_with_pages):
    """Slug is always derived from the title now -- see make_slug."""

    _login(client, "admin")
    dashboard = client.get("/books")
    assert 'name="slug"' not in dashboard.text
    book_page = client.get("/books/handbook")
    assert 'name="slug"' not in book_page.text


def test_book_page_marks_drafts(client, book_with_pages):
    _login(client, "admin")
    page = client.get("/books/handbook")
    assert "Draft" in page.text


def test_book_page_404s_for_an_unknown_book(client):
    _login(client, "admin")
    assert client.get("/books/no-such-book").status_code == 404


def test_book_page_404s_rather_than_leaking_an_inaccessible_book(app_env, client, content):
    app, _settings, _admin, _token = app_env
    _make_user(app, "reader")

    _login(client, "reader")
    assert client.get("/books/alice-book").status_code == 404


def test_add_page_control_follows_write_access(app_env, client, book_with_pages):
    """A writer can add pages directly to a book; a reader cannot."""

    app, _settings, _admin, _token = app_env

    _login(client, "admin")
    admin_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' in admin_page.text
    client.cookies.clear()

    reader = _make_user(app, "handbook-reader")
    _grant(app, reader.id, "handbook", group_name="handbook-reader-group")
    _login(client, "handbook-reader")
    reader_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' not in reader_page.text
    client.cookies.clear()

    editor = _make_user(app, "handbook-editor")
    _grant(app, editor.id, "handbook", group_name="handbook-editor-group", can_write=True)
    _login(client, "handbook-editor")
    editor_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' in editor_page.text


def test_the_topbar_has_no_manage_content_link(client):
    _login(client, "admin")
    page = client.get("/tree")
    assert "Manage content" not in page.text
    assert 'href="/settings"' in page.text


def test_creating_a_page_quick_redirects_to_the_book_page_with_its_new_card(
    client, book_with_pages
):
    """The quick-create popover makes a blank page (no markdown editor step)
    and lands back where its card is now visible, rather than the full editor's
    separate page-writing route."""

    _login(client, "admin")
    page = client.get("/books/handbook")
    csrf_token = _csrf_from(page.text)
    response = client.post(
        "/manage/page",
        data={"csrf_token": csrf_token, "parent": "handbook", "title": "Holidays"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/books/handbook"

    book_page = client.get("/books/handbook")
    assert 'href="/pages/handbook/holidays"' in book_page.text


def test_add_page_form_targets_the_current_book(
    app_env, client, book_with_pages
):
    """Page creation only needs a write grant (see AIContentService.create_page),
    unlike book creation which is admin-only -- the button must track
    that, not just is_admin, or a non-admin editor with a real write grant
    would never see it."""

    app, _settings, _admin, _token = app_env
    read_only = _make_user(app, "read-only")
    _grant(app, read_only.id, "handbook", group_name="read-only-group")
    editor = _make_user(app, "editor")
    _grant(app, editor.id, "handbook", group_name="editor-group", can_write=True)

    _login(client, "admin")
    admin_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' in admin_page.text
    client.cookies.clear()

    _login(client, "read-only")
    reader_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' not in reader_page.text
    client.cookies.clear()

    _login(client, "editor")
    editor_page = client.get("/books/handbook")
    assert 'name="parent" value="handbook"' in editor_page.text


def test_book_page_empty_state_for_a_book_with_nothing_in_it(app_env, client):
    app, _settings, admin, _token = app_env
    app.state.content.create_book("Empty Book", "empty-book", admin)

    _login(client, "admin")
    page = client.get("/books/empty-book")
    assert "Nothing here yet" in page.text


def test_book_view_never_queries_the_database_after_closing_its_session(
    app_env, client, monkeypatch, content
):
    """``book_view`` must not run a query on a session outside its own ``with`` block.

    Before this fix, ``_authorization(session, user)`` was called twice
    after the ``with Session(...) as session:`` block that owned ``session``
    had already exited -- SQLAlchemy silently reopens a connection for the
    reuse rather than raising, so this survives a normal request as long as
    the response still renders. A session that raises the moment it's
    queried post-close is the only way to actually catch that.
    """

    # An admin's AuthorizationContext short-circuits in load_policy() before
    # ever touching the database (app.acl.load_policy: `if ... user.is_admin:
    # return ...`), so a non-admin reader is required to actually exercise
    # the query this bug reused a closed session for.
    app, _settings, _admin, _token = app_env
    reader = _make_user(app, "reader")
    _grant(app, reader.id, "alice-book", group_name="reader-group")

    closed_sessions: set[Session] = set()
    real_exec = Session.exec
    real_close = Session.close

    def guarded_close(self):
        closed_sessions.add(self)
        return real_close(self)

    def guarded_exec(self, *args, **kwargs):
        assert self not in closed_sessions, "queried a session after it was closed"
        return real_exec(self, *args, **kwargs)

    monkeypatch.setattr(Session, "close", guarded_close)
    monkeypatch.setattr(Session, "exec", guarded_exec)
    _login(client, "reader")

    response = client.get("/books/alice-book")
    assert response.status_code == 200


def test_page_view_renders_sanitized_html_with_the_front_matter_title(app_env, client):
    app, _settings, admin, _token = app_env
    app.state.content.create_book("Handbook", "handbook", admin)
    app.state.content.create_page(
        "handbook",
        "Leave policy",
        "leave",
        "# Body\n\nSafe text. <script>alert('xss')</script>",
        [],
        False,
        admin,
    )
    _login(client, "admin")

    response = client.get("/pages/handbook/leave")
    assert response.status_code == 200
    assert "Leave policy" in response.text
    assert "Safe text." in response.text
    assert "<script>alert('xss')</script>" not in response.text
    assert "handbook" in response.text.lower()
    assert 'id="editable-title"' in response.text
    assert 'id="title-editor"' not in response.text
    assert "Move or rename" not in response.text
    assert 'id="edit-toggle"' in response.text
    assert 'id="inline-editor" hidden' in response.text
    assert 'class="form-actions inline-editor-actions"' in response.text
    assert '<section id="inline-editor" hidden>' in response.text
    assert 'id="draft-toggle" class="draft-toggle" hidden' in response.text
    assert "Draft — exclude from the published site" not in response.text
    assert 'href="/books/handbook" title="Back to book"' in response.text
    assert "toastui-editor-all.min.js" in response.text
    assert "editor-plugin-table-merged-cell" in response.text
    assert "editor-plugin-uml" in response.text
    assert 'aria-label="Breadcrumb"' not in response.text

    changed = client.post(
        "/pages/handbook/leave/title",
        data={"csrf_token": _csrf_from(response.text), "title": "Updated title"},
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert app.state.content.read_page("handbook/leave.md")[0]["title"] == "Updated title"


def test_page_view_404s_for_a_missing_or_unreadable_path_never_403(app_env, client, content):
    app, _settings, _admin, _token = app_env
    reader = _make_user(app, "reader")
    _grant(app, reader.id, "alice-book", group_name="reader-group")
    _login(client, "reader")

    missing = client.get("/pages/alice-book/does-not-exist")
    assert missing.status_code == 404

    unreadable = client.get("/pages/bob-book/other")
    assert unreadable.status_code == 404


def test_web_routes_require_a_session(client):
    """No session still gates access -- redirected to login, Home not being public."""

    tree = client.get("/tree", follow_redirects=False)
    assert tree.status_code == 303
    assert tree.headers["location"] == "/login"

    page = client.get("/pages/alice-book/secret", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login"


# --------------------------------------------------------------------------
# Editor and browser mutations
# --------------------------------------------------------------------------


def test_editor_saves_through_the_acl_service_and_marks_drafts(app_env, client):
    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Leave", "leave", "Old body", [], False, admin)
    _login(client, "admin")

    editor = client.get("/pages/handbook/leave/edit")
    assert editor.status_code == 200
    assert "toastui-editor-all.min.js" in editor.text
    assert "getMarkdown" in editor.text
    # The chart plugin has a real, separate library dependency (toastui-chart);
    # without it, the plugin throws inside the editor's own constructor and
    # silently breaks its toolbar state tracking. Must load before the plugin.
    assert editor.text.index("toastui-chart.min.js") < editor.text.index(
        "editor-plugin-chart.min.js"
    )
    assert "editor-plugin-chart" in editor.text
    # Despite the "-all" name, this plugin references window.Prism directly
    # and does not bundle it -- the same missing-dependency shape as chart.
    assert editor.text.index("prism.min.js") < editor.text.index(
        "editor-plugin-code-syntax-highlight-all.min.js"
    )
    assert "editor-plugin-code-syntax-highlight" in editor.text
    # Unlike the other plugins, color-syntax has no "-all" bundle variant --
    # that filename 404s. It also has its own separate library dependency
    # (tui-color-picker), the same shape as the chart plugin's.
    assert "toastui-editor-plugin-color-syntax.min.js" in editor.text
    assert "toastui-editor-plugin-color-syntax-all.min.js" not in editor.text
    assert editor.text.index("tui-color-picker.min.js") < editor.text.index(
        "toastui-editor-plugin-color-syntax.min.js"
    )
    assert "editor-plugin-table-merged-cell" in editor.text
    assert "editor-plugin-uml" in editor.text
    assert 'name="card_image"' in editor.text
    csrf_token = _csrf_from(editor.text)
    blob_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)

    saved = client.post(
        "/pages/handbook/leave/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": blob_sha,
            "markdown": "# Updated\n\nNew body",
            "tags": "hr, policy",
            "draft": "on",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/pages/handbook/leave"
    metadata, markdown, _raw = repository.read_page("handbook/leave.md")
    assert markdown == "# Updated\n\nNew body"
    assert metadata["tags"] == ["hr", "policy"]
    assert metadata["draft"] is True
    assert "Draft" in client.get("/books/handbook").text
    assert 'class="page-draft-status">(Draft)</em>' in client.get(
        "/pages/handbook/leave"
    ).text

    preview = client.post(
        "/pages/handbook/leave/preview",
        data={"csrf_token": csrf_token, "markdown": "# Rendered preview"},
    )
    assert preview.status_code == 200
    assert "Rendered preview" in preview.json()["html"]


def test_editor_rejects_a_stale_save_without_overwriting(app_env, client):
    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Leave", "leave", "Original", [], False, admin)
    _login(client, "admin")
    editor = client.get("/pages/handbook/leave/edit")
    csrf_token = _csrf_from(editor.text)
    stale_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
    repository.update_page(
        "handbook/leave.md",
        "Changed elsewhere",
        [],
        False,
        admin,
        base_blob_sha=repository.page_blob_sha("handbook/leave.md"),
    )

    response = client.post(
        "/pages/handbook/leave/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": stale_sha,
            "markdown": "Would overwrite",
            "tags": "",
        },
    )
    assert response.status_code == 409
    assert "changed since you opened it" in response.text
    assert repository.read_page("handbook/leave.md")[1] == "Changed elsewhere"


def test_page_edit_conflict_redisplays_the_submitted_widgets_not_empty(app_env, client):
    """A rejected page save must not empty the widget tray (see the Home
    equivalent, test_home_edit_conflict_redisplays_the_submitted_widgets_not_empty,
    for why: an unnoticed resubmission of an emptied tray deletes every
    widget on the page)."""

    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Leave", "leave", "Original", [], False, admin)
    _login(client, "admin")
    editor = client.get("/pages/handbook/leave/edit")
    csrf_token = _csrf_from(editor.text)
    stale_sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
    repository.update_page(
        "handbook/leave.md",
        "Changed elsewhere",
        [],
        False,
        admin,
        base_blob_sha=repository.page_blob_sha("handbook/leave.md"),
    )

    response = client.post(
        "/pages/handbook/leave/edit",
        data={
            "csrf_token": csrf_token,
            "base_blob_sha": stale_sha,
            "markdown": "Would overwrite",
            "tags": "",
            "widgets_json": json.dumps([{"id": "notice", "type": "text", "config": {}}]),
        },
    )
    assert response.status_code == 409
    assert 'class="widget-id">notice<' in response.text


def test_editor_preview_is_csrf_and_write_gated(app_env, client, content):
    app, _settings, _admin, _token = app_env
    reader = _make_user(app, "reader")
    _grant(app, reader.id, "alice-book", group_name="reader-group")
    _login(client, "reader")

    denied = client.post("/pages/alice-book/secret/preview", data={"markdown": "# Nope"})
    assert denied.status_code == 403
    form = client.get("/pages/alice-book/secret/edit")
    assert form.status_code == 404


def test_browser_create_move_and_delete_use_the_existing_acl_rules(app_env, client):
    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Source", "source", admin)
    repository.create_book("Destination", "destination", admin)
    _login(client, "admin")
    manage = client.get("/manage")
    csrf_token = _csrf_from(manage.text)
    book = client.post(
        "/manage/book",
        data={"csrf_token": csrf_token, "title": "New book"},
        follow_redirects=False,
    )
    assert book.headers["location"] == "/books"
    created = client.post(
        "/pages/new",
        data={
            "csrf_token": csrf_token,
            "parent": "source",
            "title": "A page",
            "markdown": "Body",
            "tags": "",
        },
        follow_redirects=False,
    )
    assert created.headers["location"] == "/pages/source/a-page"

    move_form = client.get("/pages/source/a-page/move")
    moved = client.post(
        "/pages/source/a-page/move",
        data={
            "csrf_token": _csrf_from(move_form.text),
            "parent": "destination",
            "slug": "moved-page",
        },
        follow_redirects=False,
    )
    assert moved.headers["location"] == "/pages/destination/moved-page"
    page = client.get("/pages/destination/moved-page")
    deleted = client.post(
        "/pages/destination/moved-page/delete",
        data={"csrf_token": _csrf_from(page.text)},
        follow_redirects=False,
    )
    assert deleted.headers["location"] == "/tree"
    assert not (repository.docs / "destination" / "moved-page.md").exists()


def test_manage_content_is_admin_only_and_csrf_protected(app_env, client):
    app, _settings, _admin, _token = app_env
    _make_user(app, "editor")
    _login(client, "editor")
    assert client.get("/manage").status_code == 404
    assert client.post("/manage/book", data={"title": "Nope"}).status_code == 403


def test_admin_console_is_admin_only_and_exposes_existing_api_controls(app_env, client):
    app, _settings, _admin, _token = app_env
    _login(client, "admin")
    response = client.get("/admin")
    assert response.status_code == 200
    assert "Settings · Unstacked" in response.text
    assert "Back to workspace" not in response.text
    assert 'data-admin-panel="users"' in response.text
    assert "/api/admin/users" in response.text
    assert "/api/admin/backup/config" in response.text
    assert "/api/admin/ssh-archive/host-key" in response.text
    assert "Known-hosts path" not in response.text
    assert "Check SSH server fingerprint" in response.text
    assert "/api/admin/smtp" in response.text
    assert "data-smtp" in response.text
    assert "data-smtp-test" in response.text
    assert "data-smtp-test-status" in response.text
    assert "test_recipient" in response.text
    assert 'data-title="SMTP"' in response.text
    assert 'data-admin-panel="git-backup"' in response.text
    assert 'id="git-backup-section"' in response.text
    assert 'data-admin-panel="ssh-backup"' in response.text
    assert 'id="ssh-backup-section"' in response.text
    assert "SSH archive backup" in response.text
    assert "/api/admin/ssh-archive/restore/prepare" in response.text
    assert "GitHub repository" not in response.text
    assert "synchronized to its <code>main</code> branch" in response.text
    assert 'data-title="Import / Export"' in response.text
    assert 'data-admin-panel="branding"' not in response.text
    assert 'id="branding-section"' not in response.text
    assert 'data-branding' in response.text
    assert 'data-backup-restore' in response.text
    assert "/api/admin/backup/restore" in response.text
    assert 'data-mkdocs-import' in response.text
    assert "/admin/import/mkdocs" in response.text
    assert 'data-admin-panel="groups"' in response.text
    assert 'data-admin-panel="book-permissions"' in response.text
    assert 'data-title="Permissions"' in response.text
    assert "Book Permissions" not in response.text
    assert 'id="home-public-toggle"' in response.text
    assert "Publish the Home page publicly" in response.text
    assert "/api/admin/home/visibility" in response.text
    assert "Groups &amp; Assignments" in response.text
    assert 'data-admin-section="groups"' in response.text
    assert 'data-admin-section="users"' in response.text
    assert "selectPanel" in response.text
    assert client.get("/settings").status_code == 200
    # Live rows delegate their destructive actions to the established CSRF
    # guarded APIs; confirmation happens before each state-changing request.
    for control in (
        "data-user-deactivate",
        "data-user-reactivate",
        "data-user-delete",
        "data-password-reset",
        "Temporary password",
        "Reset password",
        "primary Admin account cannot be deleted",
        "data-group-delete",
        "group-heading",
        "aria-label=\"Delete ${escape(group.name)}\"",
        "group-create-form",
        "data-group-membership",
        "data-book-permission",
        "data-book-select-all",
        "data-book-default",
        "data-book-level",
        "data-permission-delete",
    ):
        assert control in response.text
    assert "confirmAction" in response.text
    assert "/members/${user}`,'DELETE'" in response.text
    assert "/users/${userId}/password`,'POST'" in response.text
    assert "/permissions/${b.dataset.permissionDelete}`,'DELETE'" in response.text
    client.cookies.clear()
    _make_user(app, "reader")
    _login(client, "reader")
    assert client.get("/admin").status_code == 404


def test_settings_has_no_home_panel_and_never_shows_retired_copy_fields(app_env, client):
    """Home's copy/layout editing -- and, since 76d3e7e, its reset action too
    -- lives entirely on the Home page itself (index.md), not in Settings.

    Settings previously kept a dedicated "home" panel as a pointer to Home
    editing, plus a reset-to-starter action; both were removed once the
    reset action moved into the Home editor directly (see
    test_home_editor_has_the_reset_to_starter_action_admins_use). This test
    now guards the negative: Settings must not resurrect that panel, or the
    even older retired copy-editing form fields from before either move.
    """

    _app, _settings, _admin, _token = app_env
    _login(client, "admin")
    response = client.get("/settings")
    assert response.status_code == 200
    assert 'data-admin-panel="home"' not in response.text
    assert 'data-admin-section="home"' not in response.text

    # The Branding form no longer carries Home's retired copy fields.
    assert 'name="home_eyebrow"' not in response.text
    assert 'name="home_title"' not in response.text
    assert 'name="home_description"' not in response.text
    assert 'name="featured_label"' not in response.text
    assert "home_eyebrow" not in response.text
    assert "home_title" not in response.text
    assert "home_description" not in response.text
    assert "featured_label" not in response.text


def test_home_editor_has_the_reset_to_starter_action_admins_use(app_env, client):
    """The reset-to-starter control lives in the Home editor for an admin.

    Moved here from Settings by 76d3e7e ("Move home reset into home
    editor"); tests/test_admin_api.py separately covers the
    POST /api/admin/home/reset endpoint's own success/403 behavior -- this
    covers that the admin-only UI control to reach it still exists.
    """

    _app, _settings, _admin, _token = app_env
    _login(client, "admin")
    response = client.get("/home/edit")
    assert response.status_code == 200
    assert 'id="home-reset"' in response.text
    assert "Reset Home to starter content" in response.text


def test_public_content_routes_redirect_to_login_on_management_site(app_env, client):
    """Public content is served by the static public host, never this app."""

    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Public handbook", "public-handbook", admin)
    repository.create_page(
        "public-handbook", "Welcome", "welcome", "# Welcome", [], False, admin
    )
    repository.set_subtree_public("public-handbook", True, admin)

    client.cookies.clear()
    for path in (
        "/tree",
        "/books",
        "/pages",
        "/books/public-handbook",
        "/pages/public-handbook/welcome",
    ):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"


def test_book_has_an_editable_markdown_introduction(app_env, client):
    app, _settings, admin, _token = app_env
    app.state.content.create_book("Handbook", "handbook", admin)
    _login(client, "admin")

    editor = client.get("/books/handbook/edit")
    assert editor.status_code == 200
    assert "Edit Handbook" in editor.text
    assert "toastui-editor-all.min.js" in editor.text
    assert 'data-widget-id' in editor.text

    saved = client.post(
        "/books/handbook/edit",
        data={"csrf_token": _csrf_from(editor.text), "markdown": "Welcome to **Handbook**."},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/books/handbook"
    assert "description: Welcome to **Handbook**." in (
        app.state.content.docs / "handbook" / ".pages"
    ).read_text(encoding="utf-8")

    book = client.get("/books/handbook")
    assert 'class="page-body book-description"' in book.text
    assert "Welcome to <strong>Handbook</strong>." in book.text


def test_home_not_public_keeps_tree_behind_login(client):
    client.cookies.clear()
    response = client.get("/tree", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_management_routes_redirect_to_login_even_when_home_is_public(app_env, client, content):
    app, _settings, admin, _token = app_env
    app.state.content.set_home_public(True, admin)

    client.cookies.clear()
    page = client.get("/pages/alice-book/secret", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login"
    book = client.get("/books/alice-book", follow_redirects=False)
    assert book.status_code == 303
    assert book.headers["location"] == "/login"
    root = client.get("/", follow_redirects=False)
    assert root.headers["location"] == "/login"


# --------------------------------------------------------------------------
# History UI
# --------------------------------------------------------------------------


def test_history_ui_renders_escaped_side_by_side_diff_and_restores(app_env, client):
    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page(
        "handbook", "Leave", "leave", "first <img src=x onerror=alert(1)>", [], False, admin
    )
    initial = repository.page_history("handbook/leave.md")[0].sha
    repository.update_page(
        "handbook/leave.md",
        "second version",
        [],
        False,
        admin,
        base_blob_sha=repository.page_blob_sha("handbook/leave.md"),
    )
    _login(client, "admin")

    page = client.get("/pages/handbook/leave")
    assert "/pages/handbook/leave/history" in page.text
    history = client.get("/pages/handbook/leave/history")
    assert history.status_code == 200
    assert "Side-by-side diff" in history.text
    assert "&lt;img" in history.text
    assert "onerror=alert" in history.text
    assert "<img src=x" not in history.text

    restored = client.post(
        "/pages/handbook/leave/history/restore",
        data={"csrf_token": _csrf_from(history.text), "revision": initial},
        follow_redirects=False,
    )
    assert restored.status_code == 303
    assert restored.headers["location"] == "/pages/handbook/leave"
    assert "first <img" in repository.read_page("handbook/leave.md")[1]


def test_read_only_user_can_view_history_but_cannot_restore(app_env, client, content):
    app, _settings, _admin, _token = app_env
    reader = _make_user(app, "reader")
    _grant(app, reader.id, "alice-book", group_name="reader-group")
    _login(client, "reader")

    history = client.get("/pages/alice-book/secret/history")
    assert history.status_code == 200
    assert "Side-by-side diff" in history.text
    assert ">Restore<" not in history.text
    revision = app.state.content.page_history("alice-book/secret.md")[0].sha
    denied = client.post(
        "/pages/alice-book/secret/history/restore",
        data={"csrf_token": _csrf_from(history.text), "revision": revision},
    )
    assert denied.status_code == 404


def test_history_ui_can_restore_a_deleted_page(app_env, client):
    app, _settings, admin, _token = app_env
    repository = app.state.content
    repository.create_book("Handbook", "handbook", admin)
    repository.create_page("handbook", "Leave", "leave", "recover me", [], False, admin)
    original = repository.page_history("handbook/leave.md")[0].sha
    repository.delete_page("handbook/leave.md", admin)
    _login(client, "admin")

    history = client.get("/pages/handbook/leave/history")
    assert history.status_code == 200
    restored = client.post(
        "/pages/handbook/leave/history/restore",
        data={"csrf_token": _csrf_from(history.text), "revision": original},
        follow_redirects=False,
    )
    assert restored.headers["location"] == "/pages/handbook/leave"
    assert repository.read_page("handbook/leave.md")[1] == "recover me"


# --------------------------------------------------------------------------
# Search UI
# --------------------------------------------------------------------------


def test_search_ui_uses_acl_filtered_results_and_escapes_literal_highlights(app_env, client):
    app, _settings, _admin, _token = app_env
    repository = app.state.content
    repository.create_book("Visible", "visible", _admin)
    repository.create_page(
        "visible",
        "Safe result",
        "safe-result",
        "before <img src=x onerror=alert(1)> needle after",
        ["guide"],
        False,
        _admin,
    )
    repository.create_book("Hidden", "hidden", _admin)
    repository.create_page(
        "hidden", "Private result", "private", "needle secret", [], False, _admin
    )
    reader = _make_user(app, "search-reader")
    _grant(app, reader.id, "visible", group_name="visible-search-group")
    _login(client, "search-reader")

    response = client.get("/search", params={"q": "needle"})

    assert response.status_code == 200
    assert "Safe result" in response.text
    assert "/pages/visible/safe-result" in response.text
    assert "<mark>needle</mark>" in response.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
    assert "<img src=x" not in response.text
    assert "Private result" not in response.text
    assert "needle secret" not in response.text


def test_search_ui_paginates_the_already_filtered_result_set(app_env, client):
    app, settings, admin, _token = app_env
    docs = settings.content_repo_path / "docs" / "search-book"
    docs.mkdir(parents=True)
    for number in range(21):
        (docs / f"result-{number:02}.md").write_text(
            f"---\ntitle: Result {number:02}\ntags: []\n---\nneedle {number:02}", encoding="utf-8"
        )
    _login(client, "admin")

    first = client.get("/search", params={"q": "needle"})
    second = client.get("/search", params={"q": "needle", "page": 2})

    assert '<h2><a href="/pages/search-book/result-00">Result 00</a></h2>' in first.text
    assert '<h2><a href="/pages/search-book/result-20">Result 20</a></h2>' not in first.text
    assert "page=2" in first.text
    assert '<h2><a href="/pages/search-book/result-20">Result 20</a></h2>' in second.text
    assert '<h2><a href="/pages/search-book/result-00">Result 00</a></h2>' not in second.text
    assert "page=1" in second.text


def test_wiki_page_view_colours_fenced_code(app_env, client):
    app, _settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Website", "website", admin)
    code = "```python\ndef add(a):\n    return a + 1\n```\n"
    content.create_page("website", "Code", "code", code, [], False, admin)
    coder = _make_user(app, "coder")
    _grant(app, coder.id, "website", group_name="coders", can_write=False)
    _login(client, "coder")

    html = client.get("/pages/website/code").text

    assert '<span class="k">def</span>' in html
    assert "/static/code.css" in html
