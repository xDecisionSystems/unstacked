"""The opt-in "lab" theme of the public site."""

# ruff: noqa: F811  (the imported ``site`` fixture is used as a parameter name)

import re

import pytest

from app import branding, theme, theme_config
from app.public_lab import dark_link, light_link
from tests.conftest import bearer
from tests.test_public_widgets import CARDS, section, site, widget  # noqa: F401

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff"
    b"\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)


def use_lab(site, **values):
    branding.save(
        site.settings.branding_config_path,
        name=values.pop("name", "Example Lab"),
        public_theme="lab",
        **values,
    )


def read(site, path):
    return (site.destination / path).read_text(encoding="utf-8")


def test_default_theme_is_unchanged_until_the_lab_theme_is_picked(site):
    branding.save(site.settings.branding_config_path, name="Example Lab", footer_text="Foot")

    html = site.build()

    assert "bootstrap" in html
    assert "Foot" not in html and "lab.css" not in html


def test_lab_theme_takes_title_subtitle_footer_and_links_from_branding(site):
    use_lab(
        site,
        subtitle="Decisions <&> systems",
        footer_text="All rights <reserved>",
        links=[{"label": "GitHub", "url": "https://github.com/example"}],
    )

    html = site.build()

    assert "bootstrap" not in html
    assert "<title>Example Lab</title>" in html
    assert re.search(r'class="brand"[^>]*>Example Lab</a>', html)
    assert "Decisions &lt;&amp;&gt; systems" in html
    assert "<footer>All rights &lt;reserved&gt;</footer>" in html
    assert 'href="https://github.com/example">GitHub</a>' in html
    assert '<a class="skip" href="#main">' in html and 'id="main"' in html
    page = read(site, "website/apply/index.html")
    assert "<title>Apply | Example Lab</title>" in page
    assert re.search(r"<h1[^>]*>Apply</h1>", page)
    assert "All rights" in read(site, "404.html")


def test_lab_theme_has_theme_switch_and_search_hidden_without_script(site):
    use_lab(site)

    html = site.build()

    assert re.search(r'<label class="theme" hidden>', html)
    for choice in ("auto", "light", "dark"):
        assert f'<option value="{choice}">' in html
    assert re.search(r'<button[^>]+class="search-open"[^>]* hidden', html)
    assert 'id="mkdocs-search-query"' in html and 'id="mkdocs-search-results"' in html
    assert "search/main.js" in html
    # Without script nothing selects the dark colours, so the page stays light.
    assert "data-bs-theme" not in html.split(">", 2)[1]
    assert "prefers-color-scheme" not in read(site, "_unstacked/lab.css")
    assert "localStorage" in read(site, "_unstacked/lab.js")
    assert (site.destination / "search" / "search_index.json").is_file()


def test_lab_accent_comes_from_the_colour_settings(site):
    theme_config.save_custom(
        site.settings.theme_config_path,
        theme.Palette("#1565c0", "#000000", "#000000", "#000000", "#000000", "#000000"),
    )
    use_lab(site)

    site.build()

    colours = read(site, "_unstacked/lab-colors.css")
    assert "--link:#1565c0" in colours
    assert f"--link:{dark_link('#1565c0')}" in colours


@pytest.mark.parametrize("accent", ["#1565c0", "#ffc904", "#e76f25", "#000000", "#ffffff"])
def test_link_colours_keep_readable_contrast(accent):
    def contrast(one, other):
        high, low = sorted(
            (theme.relative_luminance(one), theme.relative_luminance(other)), reverse=True
        )
        return (high + 0.05) / (low + 0.05)

    assert contrast(light_link(accent), "#f6f7f9") >= 4.5
    assert contrast(dark_link(accent), "#323443") >= 4.5


def test_lab_theme_header_menu_uses_widget_link_names(site):
    source = site.source("hiring-cards", include_in_menu=True, link_name="Join us", **CARDS)
    site.widgets([widget("hiring", "data-cards", source=source)])
    use_lab(site)

    html = site.build()
    nav = re.search(r"<nav.*?</nav>", html, re.S).group(0)

    assert '>Home</a>' in nav and 'href="#hiring">Join us</a>' in nav
    assert ">Website</a>" not in nav
    hiring = section(html, "hiring")
    assert 'data-card-filter="phd"' in hiring
    assert "_unstacked/widgets.js" in html and "widgets.css" not in html
    page = read(site, "website/apply/index.html")
    assert 'href="../../#hiring">Join us</a>' in page


def test_lab_theme_lists_books_when_no_widget_is_in_the_menu(site):
    use_lab(site)

    nav = re.search(r"<nav.*?</nav>", site.build(), re.S).group(0)

    assert re.search(r'href="website/[^"]*">Website</a>', nav)


def test_lab_home_puts_the_picture_beside_the_text_and_sections_apart(site):
    (site.content.docs / "assets" / "website").mkdir(parents=True)
    (site.content.docs / "assets" / "website" / "logo.png").write_bytes(PNG)
    site.widgets(
        [],
        body=(
            "![Logo](assets/website/logo.png)\n\n[Department](https://example.test/)\n\n"
            "We study things.\n\n### Study\n\n- Air\n\n### Use\n\n- Maths\n\n"
            "## Hiring\n\nApply."
        ),
    )
    use_lab(site)

    html = site.build()

    profile = re.search(r'<div class="profile">(.*?)</div>', html, re.S).group(1)
    assert "logo.png" in profile and "Department" in profile and "We study" not in profile
    assert html.count("<div>\n<h3") == 2 and '<div class="cols">' in html
    assert re.search(r"<section>\s*<h2[^>]*>Hiring</h2>", html)


def test_lab_page_shows_tags_and_a_closing_author_card(site):
    (site.content.docs / "assets" / "website").mkdir(parents=True)
    (site.content.docs / "assets" / "website" / "me.png").write_bytes(PNG)
    site.content.create_page(
        "website",
        "Post",
        "post",
        "Text.\n\n---\n\n![Me](../assets/website/me.png)\n\n**Name**",
        ["post<doc>"],
        False,
        site.admin,
    )
    use_lab(site)

    site.build()
    html = read(site, "website/post/index.html")

    assert '<ul class="tags" aria-label="Tags"><li>post&lt;doc&gt;</li></ul>' in html
    assert re.search(r'<aside class="author">\s*<p><img[^>]+me\.png.*?Name.*?</aside>', html, re.S)
    assert html.index('class="tags"') < html.index('class="author"')


def test_lab_theme_uses_the_uploaded_logo_as_icon(site):
    branding.store_logo(
        site.settings.branding_config_path, PNG, max_pixels=100, max_dimension=10
    )
    use_lab(site)

    html = site.build()

    assert re.search(r'<link rel="icon" href="_unstacked/site-icon\.png">', html)
    assert (site.destination / "_unstacked" / "site-icon.png").read_bytes() == PNG


def test_lab_pages_cannot_request_anything_from_outside(site):
    source = site.source("hiring-cards", **CARDS)
    site.widgets(
        [widget("hiring", "data-cards", source=source)],
        body="![Tracker](https://tracker.example.test/pixel.png)\n\n```python\nx = 1\n```",
    )
    use_lab(site, links=[{"label": "GitHub", "url": "https://github.com/example"}])

    site.build()

    outside = r"(?:https?:)?//"
    for path in site.destination.rglob("*.html"):
        html = path.read_text(encoding="utf-8")
        policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html)
        assert policy, path
        assert "default-src 'self'" in policy[1] and "img-src 'self' data:" in policy[1]
        assert "http" not in policy[1] and "*" not in policy[1]
        assert html.index("Content-Security-Policy") < html.index("<link")
        assert not re.search(rf'<(?:script|iframe|source)[^>]+src="{outside}', html), path
        assert not re.search(rf'<link[^>]+href="{outside}', html), path
    for path in site.destination.rglob("*.css"):
        assert not re.search(
            rf"(?:url\(\s*['\"]?|@import\s+['\"]){outside}", path.read_text(encoding="utf-8")
        ), path


def test_branding_api_sets_the_public_appearance_and_keeps_what_is_omitted(app_env, client):
    _app, _settings, _admin, token = app_env
    values = {
        "subtitle": "Sub",
        "footer_text": "Foot",
        "links": [{"label": "GitHub", "url": "https://github.com/example"}],
        "public_theme": "lab",
    }
    first = client.put(
        "/api/admin/branding", json={"name": "Lab", **values}, headers=bearer(token)
    )
    second = client.put("/api/admin/branding", json={"name": "Lab 2"}, headers=bearer(token))

    assert first.status_code == 200
    body = second.json()
    assert body["name"] == "Lab 2"
    assert {key: body[key] for key in values} == values


@pytest.mark.parametrize(
    "values",
    [
        {"links": [{"label": "Bad", "url": "javascript:alert(1)"}]},
        {"links": [{"label": "Bad", "url": "//example.test"}]},
        {"links": [{"label": "", "url": "https://example.test"}]},
        {"public_theme": "other"},
        {"subtitle": "x" * 201},
    ],
)
def test_branding_api_refuses_unsafe_or_unknown_values(app_env, client, values):
    _app, _settings, _admin, token = app_env

    response = client.put(
        "/api/admin/branding", json={"name": "Lab", **values}, headers=bearer(token)
    )

    assert response.status_code == 422


@pytest.mark.parametrize("path", ["/api/admin/branding", "/api/admin/theme"])
def test_saving_appearance_rebuilds_the_public_site(app_env, client, monkeypatch, path):
    app, _settings, _admin, token = app_env
    requests = []
    monkeypatch.setattr(
        app.state.public_site_worker, "request_build", lambda: requests.append(1)
    )
    body = {"mode": "preset", "preset": "ocean-blue"}
    if path.endswith("branding"):
        body = {"name": "Lab"}

    assert client.put(path, json=body, headers=bearer(token)).status_code == 200

    assert requests
