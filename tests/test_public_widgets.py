"""Home widgets on the published public site."""

import hashlib
import re

import pytest

from app.public_site import PublicSiteBuilder, PublicSiteError

CARDS = {
    "widget": {
        "title": "Join the Lab",
        "text": "Open **positions**. [Apply](apply.md)",
        "filters": [{"id": "phd", "label": "PhD"}, {"id": "ug", "label": "Undergrad"}],
    },
    "cards": [
        {"title": "PhD student", "filters": ["phd"], "target": "website/apply.md"},
        {"title": "Helper", "filters": ["ug"], "url": "https://example.test/job"},
        {"title": "<b>Plain</b>", "text": "No link."},
        {"title": "Hidden project", "text": "Secret funding.", "target": "private/secret.md"},
        {"title": "Hidden book", "target": "private"},
        {"title": "Unfinished", "target": "website/draft.md"},
    ],
}


@pytest.fixture
def site(app_env):
    app, settings, admin, _token = app_env
    content = app.state.content
    content.create_book("Website", "website", admin)
    content.create_page("website", "Apply", "apply", "How to apply.", [], False, admin)
    content.create_page("website", "Draft", "draft", "Not yet.", [], True, admin)
    content.create_book("Private", "private", admin)
    content.create_page("private", "Secret", "secret", "Hidden.", [], False, admin)
    content.set_subtree_public("website", True, admin)
    content.set_home_public(True, admin)
    return Site(app, settings, admin)


class Site:
    def __init__(self, app, settings, admin):
        self.app, self.settings, self.admin = app, settings, admin
        self.content = app.state.content

    def source(self, slug, markdown="", book="website", **front_matter):
        path = f"{book}/{slug}.md"
        self.content.create_page(book, slug.title(), slug, markdown, [], True, self.admin)
        if front_matter:
            self.front_matter(path, **front_matter)
        return path

    def front_matter(self, path, **values):
        import frontmatter

        file = self.content.docs / path
        post = frontmatter.loads(file.read_text(encoding="utf-8"))
        post.metadata.update(values)
        file.write_text(frontmatter.dumps(post) + "\n", encoding="utf-8")

    def widgets(self, widgets, body="Welcome."):
        self.content.update_home_page(
            body, widgets, self.admin, base_blob_sha=self.content.home_page_blob_sha()
        )

    def build(self):
        self.destination = PublicSiteBuilder(self.settings, self.content).build()
        return (self.destination / "index.html").read_text(encoding="utf-8")


def widget(widget_id, widget_type, **config):
    return {"id": widget_id, "type": widget_type, "config": config}


def section(html, anchor):
    match = re.search(rf'<section[^>]* id="{anchor}".*?</section>', html, re.S)
    assert match, f"no section #{anchor}"
    return match.group(0)


def test_cards_render_with_filters_and_only_public_cards(site):
    source = site.source("hiring-cards", **CARDS)
    site.widgets([widget("hiring", "switching-cards", source=source)])

    html = site.build()
    hiring = section(html, "hiring")

    assert "<h2>Join the Lab</h2>" in hiring
    assert "<strong>positions</strong>" in hiring
    assert 'href="website/apply/"' in hiring
    assert 'data-card-filter="phd"' in hiring and 'data-card-filters="ug"' in hiring
    # Without script every card shows and the useless buttons stay hidden.
    assert re.search(r'class="data-card-filters"[^>]* hidden', hiring)
    assert 'href="https://example.test/job"' in hiring
    assert "&lt;b&gt;Plain&lt;/b&gt;" in hiring
    everything = html + (site.destination / "search" / "search_index.json").read_text("utf-8")
    for leaked in ("Hidden project", "Secret funding", "Hidden book", "Unfinished", "private/"):
        assert leaked not in everything
    assert (site.destination / "_unstacked" / "widgets.js").is_file()
    assert (site.destination / "_unstacked" / "widgets.css").is_file()
    assert "_unstacked/widgets.js" in html


def test_widget_script_address_changes_with_its_content(site):
    """A browser must not keep running the script of an earlier build."""
    source = site.source("hiring-cards", **CARDS)
    site.widgets([widget("hiring", "switching-cards", source=source)])

    html = site.build()

    script = (site.destination / "_unstacked" / "widgets.js").read_bytes()
    version = hashlib.sha256(script).hexdigest()[:12]
    assert f'src="_unstacked/widgets.js?v={version}"' in html


def test_public_site_loads_no_external_scripts_or_styles(site):
    html = site.build()

    assert not re.search(r"<script[^>]+src=\"(https?:)?//", html)
    assert not re.search(r"<link[^>]+href=\"(https?:)?//[^>]+stylesheet", html)
    assert not re.search(r"<link[^>]+stylesheet[^>]+href=\"(https?:)?//", html)


def test_sections_follow_widget_order_with_text_rule_and_featured(site):
    about = site.source("about", "## About us\n\nWe [apply](apply.md) methods.")
    site.widgets(
        [
            widget("about", "text", source=about),
            widget("line", "horizontal-rule"),
            widget("picks", "featured", title="Highlights"),
        ]
    )
    for target in ("private/secret.md", "website/apply.md", "website/draft.md", "website"):
        site.content.feature_on_home(target, "picks", site.admin)

    html = site.build()

    assert [m for m in re.findall(r'<section[^>]* id="([^"]+)"', html)] == [
        "about",
        "line",
        "picks",
    ]
    assert 'href="website/apply/"' in section(html, "about")
    picks = section(html, "picks")
    assert "Highlights" in picks and "Apply" in picks and "Website" in picks
    assert "Secret" not in picks and "Draft" not in picks


def test_private_or_broken_sources_render_no_section(site):
    private = site.source("private-cards", book="private", **CARDS)
    hidden_text = site.source("notes", "Internal only.", book="private")
    site.widgets(
        [
            widget("a", "data-cards", source=private),
            widget("b", "text", source=hidden_text),
            widget("c", "data-cards", source="website/missing.md"),
            widget("d", "from-the-future"),
            widget("e", "featured", title="Nothing public"),
        ]
    )

    html = site.build()

    assert "<section" not in html
    assert "Internal only" not in html and "Join the Lab" not in html


def test_home_that_is_not_public_publishes_no_widgets(site):
    source = site.source("hiring-cards", **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])
    site.content.set_home_public(False, site.admin)

    assert "Join the Lab" not in site.build()


def test_widget_link_to_private_content_fails_the_build(site):
    about = site.source("about", "[Secret](../private/secret.md)")
    site.widgets([widget("about", "text", source=about)])

    with pytest.raises(PublicSiteError, match="non-public"):
        site.build()


def test_widget_anchor_wins_over_a_body_heading_with_the_same_id(site):
    source = site.source("hiring-cards", **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)], body="## Hiring\n\nText.")

    html = site.build()

    assert html.count('id="hiring"') == 1
    assert '<h2 id="hiring-text">' in html and 'href="#hiring-text"' in html


def menu(html):
    """The (link text, href) pairs of the widget menu in the page header."""

    match = re.search(r'<ul class="nav navbar-nav unstacked-menu">.*?</ul>', html, re.S)
    if not match:
        return []
    return [
        (text.strip(), href)
        for href, text in re.findall(r'href="([^"]*)">([^<]*)</a>', match.group(0))
    ]


def test_header_menu_follows_widget_order_and_names(site):
    join = site.source("hiring-cards", link_name="Join xDS", include_in_menu=True, **CARDS)
    about = site.source("about", "## About", link_name="About <us>", include_in_menu=True)
    unticked = site.source("news", "News.", link_name="News")
    broken = site.source("odd", "Odd.", include_in_menu="yes please")
    site.widgets(
        [
            widget("about", "text", source=about),
            widget("news", "text", source=unticked),
            widget("hiring", "switching-cards", source=join),
            widget("odd", "text", source=broken),
            widget("picks", "featured", title="Nothing public"),
        ]
    )

    html = site.build()

    assert menu(html) == [("About &lt;us&gt;", "#about"), ("Join xDS", "#hiring")]
    assert "<h2>Join the Lab</h2>" in section(html, "hiring")
    assert 'id="news"' in html and 'id="odd"' in html
    # Every page carries the menu, pointing back at the home page's sections.
    inner = (site.destination / "website" / "apply" / "index.html").read_text("utf-8")
    assert menu(inner)[1] == ("Join xDS", "../../#hiring")
    missing = (site.destination / "404.html").read_text("utf-8")
    assert menu(missing)[1] == ("Join xDS", "/#hiring")


def test_anchor_survives_new_title_and_link_name(site):
    source = site.source("hiring-cards", link_name="Join xDS", include_in_menu=True, **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])
    assert menu(site.build()) == [("Join xDS", "#hiring")]

    site.front_matter(source, link_name="Careers", widget={"title": "Work here"})
    site.front_matter(source, cards=[])

    html = site.build()
    assert menu(html) == [("Careers", "#hiring")]
    assert "Work here" in section(html, "hiring")


def test_without_ticked_widgets_the_theme_menu_is_unchanged(site):
    source = site.source("hiring-cards", link_name="Join xDS", **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])

    html = site.build()

    assert not menu(html)
    assert "dropdown-toggle" in html  # the theme's book menu


def test_widget_menu_replaces_book_menu_and_works_with_only_home(site):
    source = site.source("hiring-cards", link_name="Join xDS", include_in_menu=True, **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])
    assert "dropdown-toggle" not in site.build()

    # Home is the only public page: the phone menu button must still exist.
    site.content.set_subtree_public("website", False, site.admin)
    widgets = [widget("about", "text", source="widget-sources/home-about.md")]
    site.widgets(widgets)
    site.content.ensure_widget_sources("index.md", widgets, site.admin)
    site.front_matter(
        "widget-sources/home-about.md", link_name="About", include_in_menu=True
    )
    file = site.content.docs / "widget-sources" / "home-about.md"
    file.write_text(file.read_text("utf-8") + "Hello.\n", "utf-8")

    html = site.build()
    assert menu(html) == [("About", "#about")]
    assert html.count('data-bs-target="#navbar-collapse"') == 1


def test_menu_label_falls_back_to_the_widget_title(site):
    cards = site.source("hiring-cards", include_in_menu=True, **CARDS)
    about = site.source("about", "About.", include_in_menu=True)
    widgets = [
        widget("hiring", "data-cards", source=cards),
        widget("about", "text", source=about),
        widget("mission-statement", "text", source="widget-sources/home-mission-statement.md"),
        widget("line", "horizontal-rule"),
        widget("picks", "featured", title="Highlights"),
    ]
    site.widgets(widgets)
    site.content.ensure_widget_sources("index.md", widgets, site.admin)
    generated = "widget-sources/home-mission-statement.md"
    site.front_matter(generated, include_in_menu=True)
    file = site.content.docs / generated
    file.write_text(file.read_text("utf-8") + "Our mission.\n", "utf-8")
    site.content.feature_on_home("website", "picks", site.admin)

    html = site.build()

    assert menu(html) == [
        ("Join the Lab", "#hiring"),
        ("About", "#about"),
        ("Mission Statement", "#mission-statement"),
    ]


def menu_site(site, mode):
    source = site.source("hiring-cards", link_name="Join xDS", include_in_menu=True, **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])
    if mode:
        site.content.set_home_menu_mode(mode, site.admin)
    html = site.build()
    navbar = html[html.index('id="navbar-collapse"') : html.index('class="modal')]
    return html, navbar


@pytest.mark.parametrize(
    ("mode", "widgets", "books"),
    [(None, True, False), ("widgets", True, False), ("books", False, True), ("both", True, True)],
)
def test_menu_mode_chooses_the_header_menu(site, mode, widgets, books):
    html, navbar = menu_site(site, mode)

    assert bool(menu(html)) is widgets
    assert ("dropdown-toggle" in navbar) is books
    if widgets and books:
        assert navbar.index("unstacked-menu") < navbar.index("dropdown-toggle")


def test_saving_home_keeps_the_menu_mode(site):
    site.content.set_home_menu_mode("both", site.admin)
    site.widgets([])

    assert site.content.read_home_page()[0]["public_menu"] == "both"


CODE = "```python\ndef add(a):\n    return a + 1\n```\n"


def test_fenced_code_is_coloured_on_public_pages_and_widgets(site):
    site.content.create_page("website", "Code", "code", CODE, [], False, site.admin)
    source = site.source("snippet", CODE)
    site.widgets([widget("snippet", "text", source=source)])

    html = site.build()
    page = (site.destination / "website" / "code" / "index.html").read_text("utf-8")

    for document in (page, section(html, "snippet")):
        assert 'class="codehilite"' in document
        assert '<span class="k">def</span>' in document
    assert "_unstacked/code.css" in page
    css = (site.destination / "_unstacked" / "code.css").read_text("utf-8")
    assert ".codehilite .k" in css and '[data-bs-theme="dark"]' in css


def test_published_pages_reference_nothing_external(site):
    site.content.create_page("website", "Code", "code", CODE, [], False, site.admin)
    site.build()

    external = re.compile(
        r"<(?:script[^>]+src|link[^>]+href)=[\"'](?:https?:)?//(?![^>]*rel=[\"']canonical)"
    )
    for page in site.destination.rglob("*.html"):
        assert not external.search(page.read_text("utf-8")), page
    for sheet in site.destination.rglob("*.css"):
        text = re.sub(r"/\*.*?\*/", "", sheet.read_text("utf-8"), flags=re.S)
        assert not re.search(r"(?:url\(|@import\s)\s*[\"']?(?:https?:)?//", text), sheet


def test_switching_cards_are_one_scrolling_row_and_data_cards_stay_a_grid(site):
    source = site.source("hiring-cards", **CARDS)
    site.widgets(
        [
            widget("hiring", "switching-cards", source=source),
            widget("grants", "data-cards", source=source),
        ]
    )

    html = site.build()

    assert "data-scroll-row" in section(html, "hiring")
    assert "data-scroll-row" not in section(html, "grants")
    # Continuous scrolling is off unless the source page asks for it.
    assert "data-continuous" not in html
    assert (site.destination / "_unstacked" / "widgets.js").is_file()


def test_switching_cards_continuous_scroll_is_set_on_the_source_page(site):
    cards = {**CARDS, "widget": {**CARDS["widget"], "continuous_scroll": True}}
    source = site.source("hiring-cards", **cards)
    site.widgets(
        [
            widget("hiring", "switching-cards", source=source),
            widget("grants", "data-cards", source=source),
        ]
    )

    html = site.build()

    assert "data-continuous" in section(html, "hiring")
    assert "data-continuous" not in section(html, "grants")
