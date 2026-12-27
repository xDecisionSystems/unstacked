"""Card widget source pages: authoring through the API and editor, and source paths."""

import json
import re

import pytest
from sqlmodel import Session

from app.acl import AuthorizationContext
from app.auth import create_api_token
from app.card_data import parse_card_data
from app.home_widgets import build_home_widgets
from app.models import User
from tests.conftest import bearer
from tests.test_web import _csrf_from, _grant, _login, _make_user

HIRING = {
    "widget": {
        "title": "Join us",
        "text": "Open **positions**.",
        "filters": [{"id": "phd", "label": "PhD"}],
    },
    "cards": [
        {"title": "PhD student", "date": "2026", "filters": ["phd"], "target": "website"},
    ],
}


@pytest.fixture
def env(app_env, client):
    """A ``website`` book, a ``private`` book, and a webmaster limited like production."""

    app, settings, admin, admin_token = app_env
    content = app.state.content
    content.create_book("Website", "website", admin)
    content.create_book("Private", "private", admin)
    content.create_page("private", "Secret", "secret", "Hidden.", [], False, admin)
    webmaster = _make_user(app, "webmaster")
    _grant(app, webmaster.id, "website", group_name="web", can_write=True)
    _grant(app, webmaster.id, "index.md", group_name="home", can_write=True)
    reader = _make_user(app, "reader")
    return {
        "app": app,
        "client": client,
        "content": content,
        "admin": admin,
        "webmaster": bearer(create_api_token(webmaster, settings)),
        "reader": bearer(create_api_token(reader, settings)),
    }


def _render(env, widgets, username_id=None):
    app = env["app"]
    with Session(app.state.engine) as session:
        user = session.get(User, username_id or env["admin"].id)
        return build_home_widgets(widgets, AuthorizationContext(session, user), env["content"])


def _cards_widget(source):
    return [{"id": "hiring", "type": "switching-cards", "config": {"source": source}}]


def _put(env, path, body, who="webmaster"):
    return env["client"].put(f"/api/ai/widget-sources/{path}", json=body, headers=env[who])


def _set_home(env, widgets):
    content = env["content"]
    content.update_home_page(
        "Welcome.", widgets, env["admin"], base_blob_sha=content.home_page_blob_sha()
    )


def _save_home(env, widgets, username="webmaster"):
    client = env["client"]
    _login(client, username)
    editor = client.get("/home/edit")
    sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
    return client.post(
        "/home/edit",
        data={
            "csrf_token": _csrf_from(editor.text),
            "base_blob_sha": sha,
            "markdown": "Welcome.",
            "widgets_json": json.dumps(widgets),
        },
        follow_redirects=False,
    )


def _home_sources(env):
    metadata, _markdown, _raw = env["content"].read_home_page()
    return [widget["config"].get("source") for widget in metadata["widgets"]]


# -- authoring through the API ----------------------------------------------


def test_put_creates_a_card_source_that_the_widget_renders(env):
    response = _put(env, "website/hiring-cards.md", HIRING)

    assert response.status_code == 201, response.text
    assert response.json()["path"] == "website/hiring-cards.md"
    result = _render(env, _cards_widget("website/hiring-cards.md"))
    assert result.errors == []
    assert result.rendered[0].title == "Join us"
    assert result.rendered[0].data["items"][0]["target_url"] == "/books/website"
    metadata, _markdown, _raw = env["content"].read_page("website/hiring-cards.md")
    assert metadata["draft"] is True


def test_get_then_put_updates_with_the_base_revision(env):
    _put(env, "website/hiring-cards.md", HIRING)
    current = env["client"].get(
        "/api/ai/widget-sources/website/hiring-cards.md", headers=env["webmaster"]
    )
    assert current.status_code == 200
    assert current.json()["cards"] == HIRING["cards"]
    assert current.json()["widget"] == HIRING["widget"]

    changed = {"cards": [{"title": "Postdoc"}], "base_blob_sha": current.json()["base_blob_sha"]}
    response = _put(env, "website/hiring-cards.md", changed)

    assert response.status_code == 200, response.text
    metadata, _markdown, _raw = env["content"].read_page("website/hiring-cards.md")
    assert metadata["cards"] == [{"title": "Postdoc"}]
    assert "widget" not in metadata
    stale = _put(env, "website/hiring-cards.md", changed)
    assert stale.status_code == 409


def test_put_on_an_existing_page_needs_the_base_revision_and_keeps_its_body(env):
    env["content"].create_page(
        "website", "Grants", "grants", "Keep me.", ["t"], False, env["admin"]
    )

    assert _put(env, "website/grants.md", HIRING).status_code == 409

    sha = env["content"].page_blob_sha("website/grants.md")
    assert _put(env, "website/grants.md", {**HIRING, "base_blob_sha": sha}).status_code == 200
    metadata, markdown, _raw = env["content"].read_page("website/grants.md")
    assert markdown.strip() == "Keep me."
    assert metadata["tags"] == ["t"]
    assert metadata["draft"] is False


def test_post_page_accepts_card_front_matter(env):
    response = env["client"].post(
        "/api/ai/books/website/pages",
        json={"title": "Grant cards", "slug": "grant-cards", **HIRING},
        headers=env["webmaster"],
    )

    assert response.status_code == 201, response.text
    assert _render(env, _cards_widget("website/grant-cards.md")).errors == []


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"cards": "no"}, "cards"),
        ({"cards": [{}]}, "each card needs a title"),
        ({"cards": [{"title": "A", "date": 2026}]}, "card date values must be text"),
        ({"cards": [{"title": "A", "url": "ftp://x"}]}, "http or https"),
        ({"cards": [{"title": "A", "filters": ["nope"]}]}, "unknown filter 'nope'"),
        ({"cards": [{"title": "A"}], "widget": {"filters": [{"id": "a b"}]}}, "unique letter"),
        ({"cards": [{"title": "A", "target": "website/absent.md"}]}, "could not be read"),
    ],
)
def test_invalid_card_data_is_refused_and_nothing_is_written(env, body, message):
    response = _put(env, "website/bad.md", body)

    assert response.status_code == 422, response.text
    assert message in response.text
    assert not (env["content"].docs / "website" / "bad.md").exists()


def test_a_writer_cannot_probe_unreadable_targets(env):
    hidden = _put(
        env, "website/a.md", {"cards": [{"title": "A", "target": "private/secret.md"}]}
    )
    absent = _put(
        env, "website/a.md", {"cards": [{"title": "A", "target": "private/absent.md"}]}
    )

    assert hidden.status_code == absent.status_code == 422
    assert hidden.json() == absent.json()


def test_oversized_card_data_is_refused(env):
    env["app"].state.content.settings.max_page_bytes = 2_000

    response = _put(env, "website/big.md", {"cards": [{"title": "A", "text": "x" * 3_000}]})

    assert response.status_code == 422
    assert not (env["content"].docs / "website" / "big.md").exists()


def test_permissions_are_unchanged_for_card_sources(env):
    for path in ("private/new.md", "private/secret.md"):
        assert _put(env, path, HIRING).status_code == 404
        read = env["client"].get(f"/api/ai/widget-sources/{path}", headers=env["webmaster"])
        assert read.status_code == 404
    assert _put(env, "website/x.md", HIRING, who="reader").status_code == 404
    response = env["client"].post(
        "/api/ai/books/private/pages",
        json={"title": "Nope", **HIRING},
        headers=env["webmaster"],
    )
    assert response.status_code == 404


def test_home_sources_follow_home_permission_and_cannot_be_created_by_path(env):
    env["content"].ensure_widget_sources(
        "index.md", [{"id": "hiring", "type": "data-cards", "config": {}}], env["admin"]
    )
    path = "widget-sources/home-hiring.md"
    current = env["client"].get(f"/api/ai/widget-sources/{path}", headers=env["webmaster"])
    assert current.status_code == 200, current.text
    body = {**HIRING, "base_blob_sha": current.json()["base_blob_sha"]}

    assert _put(env, path, body, who="reader").status_code == 404
    assert _put(env, path, body).status_code == 200
    assert _put(env, "widget-sources/home-new.md", HIRING).status_code == 404


# -- source paths -----------------------------------------------------------


def test_saving_home_keeps_the_source_a_widget_was_given(env):
    _put(env, "website/hiring-cards.md", HIRING)

    response = _save_home(env, _cards_widget("website/hiring-cards.md"))

    assert response.status_code == 303, response.text
    assert _home_sources(env) == ["website/hiring-cards.md"]
    assert not (env["content"].docs / "widget-sources" / "home-hiring.md").exists()


def test_saving_home_without_a_source_still_generates_one(env):
    response = _save_home(env, [{"id": "hiring", "type": "data-cards", "config": {}}])

    assert response.status_code == 303
    assert _home_sources(env) == ["widget-sources/home-hiring.md"]


@pytest.mark.parametrize(
    "source", ["private/secret.md", "private/absent.md", "website/absent.md", "ignored.md"]
)
def test_a_new_source_must_be_a_page_the_editor_can_read(env, source):
    before = env["content"].home_page_blob_sha()

    response = _save_home(env, _cards_widget(source))

    assert response.status_code == 422
    assert "source" in response.text
    assert env["content"].home_page_blob_sha() == before


def test_an_unchanged_source_does_not_block_another_editor(env):
    _set_home(env, _cards_widget("private/secret.md"))

    response = _save_home(env, _cards_widget("private/secret.md"))

    assert response.status_code == 303, response.text


def test_a_vanished_generated_source_is_regenerated(env):
    """A renamed book or page leaves the stored generated path behind."""

    _set_home(env, _cards_widget("oldname/widget-sources/book-hiring.md"))

    response = _save_home(env, _cards_widget("oldname/widget-sources/book-hiring.md"))

    assert response.status_code == 303
    assert _home_sources(env) == ["widget-sources/home-hiring.md"]


def test_removing_a_widget_keeps_a_generated_source_that_holds_card_data(env):
    content = env["content"]
    widgets = [{"id": "hiring", "type": "data-cards", "config": {}}]
    content.ensure_widget_sources("index.md", widgets, env["admin"])
    path = "widget-sources/home-hiring.md"
    sha = content.page_blob_sha(path)
    assert _put(env, path, {**HIRING, "base_blob_sha": sha}).status_code == 200

    content.ensure_widget_sources("index.md", [], env["admin"])

    assert (content.docs / path).exists()


def test_the_starter_explains_that_cards_live_in_front_matter(env):
    env["content"].ensure_widget_sources(
        "index.md", [{"id": "hiring", "type": "data-cards", "config": {}}], env["admin"]
    )

    _metadata, markdown, _raw = env["content"].read_page("widget-sources/home-hiring.md")

    assert "front matter" in markdown
    assert 'date: "2026"' in markdown


# -- the editor -------------------------------------------------------------


def _save_page(env, path, **fields):
    client = env["client"]
    _login(client, "webmaster")
    editor = client.get(f"/pages/{path}/edit")
    sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
    return client.post(
        f"/pages/{path}/edit",
        data={
            "csrf_token": _csrf_from(editor.text),
            "base_blob_sha": sha,
            "markdown": "",
            "tags": "",
            "widgets_json": "[]",
            **fields,
        },
        follow_redirects=False,
    )


def test_the_page_editor_reads_and_writes_card_data(env):
    _put(env, "website/hiring-cards.md", HIRING)
    _login(env["client"], "webmaster")
    editor = env["client"].get("/pages/website/hiring-cards/edit")
    assert 'name="card_data"' in editor.text
    assert "PhD student" in editor.text

    response = _save_page(env, "website/hiring-cards", card_data="cards:\n- title: Postdoc\n")

    assert response.status_code == 303, response.text
    metadata, _markdown, _raw = env["content"].read_page("website/hiring-cards.md")
    assert metadata["cards"] == [{"title": "Postdoc"}]
    assert "widget" not in metadata


@pytest.mark.parametrize(
    ("card_data", "message"),
    [
        ("cards: [", "not valid YAML"),
        ("- title: A", "widget"),
        ("author: someone", "widget"),
        ("cards:\n- text: no title\n", "each card needs a title"),
    ],
)
def test_the_page_editor_reports_bad_card_data_and_keeps_the_text(env, card_data, message):
    _put(env, "website/hiring-cards.md", HIRING)

    response = _save_page(env, "website/hiring-cards", card_data=card_data)

    assert response.status_code == 422
    assert message in response.text
    metadata, _markdown, _raw = env["content"].read_page("website/hiring-cards.md")
    assert metadata["cards"] == HIRING["cards"]


def test_a_page_save_without_the_card_field_keeps_card_data(env):
    _put(env, "website/hiring-cards.md", HIRING)

    assert _save_page(env, "website/hiring-cards").status_code == 303

    metadata, _markdown, _raw = env["content"].read_page("website/hiring-cards.md")
    assert metadata["cards"] == HIRING["cards"]


# -- the Home page through the API ------------------------------------------


def test_the_api_returns_home_with_its_widgets(env):
    _set_home(env, _cards_widget("website/hiring-cards.md"))

    response = env["client"].get("/api/ai/content/index.md", headers=env["webmaster"])

    assert response.status_code == 200, response.text
    assert response.json()["path"] == "index.md"
    assert response.json()["markdown"].strip() == "Welcome."
    assert response.json()["metadata"]["widgets"] == _cards_widget("website/hiring-cards.md")


def test_home_hides_source_paths_the_reader_may_not_read(env):
    _set_home(env, _cards_widget("private/secret.md"))

    for suffix in ("", "?download=true"):
        response = env["client"].get(
            f"/api/ai/content/index.md{suffix}", headers=env["reader"]
        )
        assert response.status_code == 200
        assert "private/secret" not in response.text
        assert "hiring" in response.text


# -- header menu link names --------------------------------------------------


def _metadata(env, path):
    metadata, _markdown, _raw = env["content"].read_page(path)
    return metadata


def test_webmaster_sets_keeps_and_removes_a_link_name_through_the_api(env):
    path = "website/hiring-cards.md"
    created = _put(env, path, {**HIRING, "link_name": "  Join xDS  "})
    assert created.status_code == 201
    assert _metadata(env, path)["link_name"] == "Join xDS"

    # A client that does not know the key leaves it alone.
    sha = env["client"].get(f"/api/ai/widget-sources/{path}", headers=env["webmaster"]).json()
    assert sha["link_name"] == "Join xDS"
    updated = _put(env, path, {**HIRING, "base_blob_sha": sha["base_blob_sha"]})
    assert updated.status_code == 200
    assert _metadata(env, path)["link_name"] == "Join xDS"

    sha = env["content"].page_blob_sha(path)
    assert _put(env, path, {"link_name": "", "base_blob_sha": sha}).status_code == 200
    metadata = _metadata(env, path)
    assert "link_name" not in metadata
    assert metadata["cards"] == HIRING["cards"]


def test_link_name_can_be_set_on_a_text_source_without_card_data(env):
    path = "website/about.md"
    response = _put(env, path, {"markdown": "About.", "link_name": "About"})

    assert response.status_code == 201
    metadata = _metadata(env, path)
    assert metadata["link_name"] == "About"
    assert "cards" not in metadata


@pytest.mark.parametrize("bad", ["x" * 41, "two\nlines", ["list"]])
def test_invalid_link_names_are_refused(env, bad):
    response = _put(env, "website/hiring-cards.md", {**HIRING, "link_name": bad})

    assert response.status_code in {400, 422}
    assert not (env["content"].docs / "website" / "hiring-cards.md").exists()


def test_a_reader_cannot_set_a_link_name(env):
    _put(env, "website/hiring-cards.md", HIRING)
    sha = env["content"].page_blob_sha("website/hiring-cards.md")

    body = {"link_name": "Mine", "base_blob_sha": sha}
    assert _put(env, "website/hiring-cards.md", body, who="reader").status_code in {403, 404}
    assert "link_name" not in _metadata(env, "website/hiring-cards.md")


def test_page_create_accepts_a_link_name(env):
    response = env["client"].post(
        "/api/ai/books/website/pages",
        json={"title": "News", "slug": "news", "markdown": "News.", "link_name": "News"},
        headers=env["webmaster"],
    )

    assert response.status_code == 201
    assert _metadata(env, "website/news.md")["link_name"] == "News"


def test_webmaster_edits_the_link_name_in_the_page_editor(env):
    path = "website/hiring-cards.md"
    _put(env, path, {**HIRING, "link_name": "Join"})
    client = env["client"]
    _login(client, "webmaster")

    def save(**fields):
        editor = client.get("/pages/website/hiring-cards/edit")
        sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
        data = {"csrf_token": _csrf_from(editor.text), "base_blob_sha": sha, "markdown": "Body."}
        return editor, client.post(
            "/pages/website/hiring-cards/edit",
            data={**data, **fields},
            follow_redirects=False,
        )

    editor, response = save(link_name="Careers")
    assert re.search(r'name="link_name"[^>]*value="Join"', editor.text)
    assert response.status_code == 303
    assert _metadata(env, path)["link_name"] == "Careers"

    _editor, response = save(link_name="x" * 41)
    assert response.status_code != 303
    assert _metadata(env, path)["link_name"] == "Careers"

    _editor, response = save(link_name="")
    assert response.status_code == 303
    assert "link_name" not in _metadata(env, path)
    assert _metadata(env, path)["cards"] == HIRING["cards"]


# -- include in menu ---------------------------------------------------------


def test_include_in_menu_defaults_to_false_and_is_set_through_the_api(env):
    path = "website/hiring-cards.md"
    assert _put(env, path, HIRING).status_code == 201
    assert _metadata(env, path)["include_in_menu"] is False

    sha = env["content"].page_blob_sha(path)
    assert _put(env, path, {"include_in_menu": True, "base_blob_sha": sha}).status_code == 200
    metadata = _metadata(env, path)
    assert metadata["include_in_menu"] is True
    assert metadata["cards"] == HIRING["cards"]

    got = env["client"].get(f"/api/ai/widget-sources/{path}", headers=env["webmaster"]).json()
    assert got["include_in_menu"] is True
    # A client that does not know the key leaves it alone.
    updated = _put(env, path, {**HIRING, "base_blob_sha": got["base_blob_sha"]})
    assert updated.status_code == 200
    assert _metadata(env, path)["include_in_menu"] is True


@pytest.mark.parametrize("bad", ["yes", "false", 1, ["true"]])
def test_include_in_menu_must_be_a_boolean(env, bad):
    response = _put(env, "website/hiring-cards.md", {**HIRING, "include_in_menu": bad})

    assert response.status_code == 422
    assert not (env["content"].docs / "website" / "hiring-cards.md").exists()


def test_a_reader_cannot_set_include_in_menu(env):
    _put(env, "website/hiring-cards.md", HIRING)
    sha = env["content"].page_blob_sha("website/hiring-cards.md")

    body = {"include_in_menu": True, "base_blob_sha": sha}
    assert _put(env, "website/hiring-cards.md", body, who="reader").status_code in {403, 404}
    assert _metadata(env, "website/hiring-cards.md")["include_in_menu"] is False


def test_webmaster_cannot_set_include_in_menu_outside_their_books(env):
    sha = env["content"].page_blob_sha("private/secret.md")

    body = {"include_in_menu": True, "base_blob_sha": sha}
    assert _put(env, "private/secret.md", body).status_code in {403, 404}
    assert "include_in_menu" not in _metadata(env, "private/secret.md")


def test_page_create_accepts_include_in_menu(env):
    response = env["client"].post(
        "/api/ai/books/website/pages",
        json={"title": "News", "slug": "news", "markdown": "News.", "include_in_menu": True},
        headers=env["webmaster"],
    )

    assert response.status_code == 201
    assert _metadata(env, "website/news.md")["include_in_menu"] is True


def test_generated_widget_sources_state_include_in_menu(env):
    widgets = [{"id": "about", "type": "text", "config": {}}]
    assert _save_home(env, widgets).status_code == 303

    (source,) = _home_sources(env)
    assert _metadata(env, source)["include_in_menu"] is False


def test_webmaster_ticks_include_in_menu_in_the_page_editor(env):
    path = "website/hiring-cards.md"
    _put(env, path, HIRING)
    client = env["client"]
    _login(client, "webmaster")
    box = r'<input[^>]*type="checkbox"[^>]*name="include_in_menu"[^>]*>'

    def save(value):
        editor = client.get("/pages/website/hiring-cards/edit")
        sha = re.search(r'name="base_blob_sha" value="([0-9a-f]+)"', editor.text).group(1)
        data = {"csrf_token": _csrf_from(editor.text), "base_blob_sha": sha, "markdown": "Body."}
        # A browser sends the hidden "off", then "on" when the box is ticked.
        if value is not None:
            data["include_in_menu"] = value
        response = client.post(
            "/pages/website/hiring-cards/edit", data=data, follow_redirects=False
        )
        assert response.status_code == 303
        return client.get("/pages/website/hiring-cards/edit").text

    editor = client.get("/pages/website/hiring-cards/edit").text
    assert "Include in menu" in editor
    assert "checked" not in re.search(box, editor).group(0)

    editor = save("on")
    assert _metadata(env, path)["include_in_menu"] is True
    assert "checked" in re.search(box, editor).group(0)

    save(None)  # a form without the field changes nothing
    assert _metadata(env, path)["include_in_menu"] is True

    save("off")
    assert _metadata(env, path)["include_in_menu"] is False
    assert _metadata(env, path)["cards"] == HIRING["cards"]


@pytest.mark.parametrize("value", [True, False, None])
def test_continuous_scroll_accepts_true_or_false(value):
    widget = {} if value is None else {"continuous_scroll": value}

    assert parse_card_data(widget, []).continuous_scroll is bool(value)


@pytest.mark.parametrize("value", ["yes", 1, "false"])
def test_continuous_scroll_refuses_anything_else(value):
    with pytest.raises(ValueError, match="continuous_scroll"):
        parse_card_data({"continuous_scroll": value}, [])
