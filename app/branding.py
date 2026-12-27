"""Small, operator-owned branding configuration for the web header."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.assets import detect_image
from app.backup_config import write_private_bytes

DEFAULT_NAME = "Unstacked"
DEFAULT_LOGO_URL = "/static/branding/badger-typewriter.png"
PUBLIC_THEMES = ("default", "lab")
MAX_SUBTITLE = 200
MAX_FOOTER = 500
MAX_LINKS = 8
MAX_LINK_LABEL = 50
MAX_LINK_URL = 500


@dataclass(frozen=True)
class Branding:
    name: str = DEFAULT_NAME
    logo_url: str = DEFAULT_LOGO_URL
    updated_at: str | None = None
    # The rest describes the public site only (see app/public_lab.py).
    subtitle: str = ""
    footer_text: str = ""
    links: list[dict[str, str]] = field(default_factory=list)
    public_theme: str = "default"


def _text(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ValueError(f"{label} must be text of at most {limit} characters")
    return value.strip()


def _link(value: object) -> dict[str, str]:
    """A header link: a label and an http(s) or mailto address, nothing else."""

    if not isinstance(value, dict):
        raise ValueError("Each header link needs a label and a URL")
    label = _text(value.get("label"), "Link label", MAX_LINK_LABEL)
    url = _text(value.get("url"), "Link URL", MAX_LINK_URL)
    parts = urlsplit(url)
    web = parts.scheme in ("http", "https") and parts.netloc
    mail = parts.scheme == "mailto" and parts.path
    if not label or not (web or mail) or any(c.isspace() or not c.isprintable() for c in url):
        raise ValueError("Each header link needs a label and an http(s) or mailto URL")
    return {"label": label, "url": url}


def _links(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_LINKS:
        raise ValueError(f"Header links must be a list of at most {MAX_LINKS}")
    return [_link(item) for item in value]


def _theme(value: object) -> str:
    if value not in PUBLIC_THEMES:
        raise ValueError(f"Public theme must be one of: {', '.join(PUBLIC_THEMES)}")
    return str(value)


def _appearance(values: dict) -> dict:
    """The public-site fields of ``values``, validated."""

    checks = {
        "subtitle": lambda v: _text(v, "Subtitle", MAX_SUBTITLE),
        "footer_text": lambda v: _text(v, "Footer text", MAX_FOOTER),
        "links": _links,
        "public_theme": _theme,
    }
    return {key: check(values[key]) for key, check in checks.items() if values.get(key) is not None}


def load(path: Path) -> Branding:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Branding()
    name = data.get("name") if isinstance(data, dict) else None
    logo_url = data.get("logo_url") if isinstance(data, dict) else None
    updated_at = data.get("updated_at") if isinstance(data, dict) else None
    appearance = {}
    for key in ("subtitle", "footer_text", "links", "public_theme"):
        try:
            appearance.update(_appearance({key: data.get(key)} if isinstance(data, dict) else {}))
        except ValueError:
            continue  # a hand-edited bad value must not break the site
    return Branding(
        **appearance,
        name=name.strip() if isinstance(name, str) and name.strip() else DEFAULT_NAME,
        logo_url=(
            logo_url if isinstance(logo_url, str) and logo_url.startswith("/") else DEFAULT_LOGO_URL
        ),
        updated_at=updated_at if isinstance(updated_at, str) else None,
    )


def save(
    path: Path, *, name: str, logo_url: str | None = None, **appearance: object
) -> Branding:
    """Save the name; ``logo_url`` and appearance fields left ``None`` are kept."""

    current = load(path)
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 100:
        raise ValueError("Brand name must be between 1 and 100 characters")
    unknown = set(appearance) - {"subtitle", "footer_text", "links", "public_theme"}
    if unknown:
        raise TypeError(f"Unknown branding fields: {sorted(unknown)}")
    state = replace(
        current,
        name=cleaned,
        logo_url=logo_url or current.logo_url,
        updated_at=datetime.now(timezone.utc).isoformat(),
        **_appearance(appearance),
    )
    write_private_bytes(path, (json.dumps(state.__dict__, indent=2) + "\n").encode())
    return state


def store_logo(path: Path, data: bytes, *, max_pixels: int, max_dimension: int) -> Branding:
    detect_image(data, max_pixels=max_pixels, max_dimension=max_dimension)
    logo_path = path.with_name("branding-logo")
    write_private_bytes(logo_path, data)
    return save(path, name=load(path).name, logo_url="/branding/logo")
