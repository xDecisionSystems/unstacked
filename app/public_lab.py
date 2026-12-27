"""Settings and staging for the public site's opt-in "lab" theme.

The theme is generic: the name, subtitle, footer, header links and icon come
from the branding settings, and the accent colour from the colour settings.
"""

from __future__ import annotations

import colorsys
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

from app import branding
from app.assets import AssetTooLarge, UnsupportedAsset, detect_image
from app.theme import relative_luminance

_APP = Path(__file__).parent
_THEME = _APP / "public_lab_theme"
_HOOK_NAME = "unstacked_lab_hook.py"
_THEME_DIR = "unstacked_theme"
_ASSET_DIR = "_unstacked"

# The card backgrounds: the least contrasting surface a link sits on. They must
# match --card in public_lab_theme/lab.css.
_LIGHT_CARD = "#f6f7f9"
_DARK_CARD = "#323443"


@dataclass(frozen=True)
class LabLook:
    name: str
    subtitle: str
    footer_text: str
    links: list[dict[str, str]]
    accent: str
    icon: tuple[str, bytes] | None  # file name and content


def load_look(branding_path: Path, accent: str) -> LabLook | None:
    """The lab theme's settings, or ``None`` if another theme is selected."""

    state = branding.load(branding_path)
    if state.public_theme != "lab":
        return None
    icon = None
    if state.logo_url != branding.DEFAULT_LOGO_URL:
        logo = branding_path.with_name("branding-logo")
        try:
            if logo.is_file() and not logo.is_symlink():
                data = logo.read_bytes()
                # Already size-checked on upload; only the type is needed here.
                detected = detect_image(data, max_pixels=10**9, max_dimension=10**6)
                icon = (f"site-icon.{detected.extension.lstrip('.')}", data)
        except (OSError, UnsupportedAsset, AssetTooLarge):
            icon = None
    return LabLook(state.name, state.subtitle, state.footer_text, state.links, accent, icon)


def _contrast(one: str, other: str) -> float:
    high, low = sorted((relative_luminance(one), relative_luminance(other)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _shade(accent: str, background: str, minimum: float, step: float) -> str:
    """``accent`` with its lightness moved until it reads on ``background``."""

    red, green, blue = (int(accent[i : i + 2], 16) / 255 for i in (1, 3, 5))
    hue, lightness, saturation = colorsys.rgb_to_hls(red, green, blue)
    colour = accent
    while _contrast(colour, background) < minimum and 0 <= lightness <= 1:
        lightness += step
        channels = colorsys.hls_to_rgb(hue, min(1.0, max(0.0, lightness)), saturation)
        colour = "#" + "".join(f"{round(channel * 255):02x}" for channel in channels)
    return colour


def light_link(accent: str) -> str:
    return _shade(accent, _LIGHT_CARD, 4.5, -0.01)


def dark_link(accent: str) -> str:
    return _shade(accent, _DARK_CARD, 5.5, 0.01)


def apply(
    config: dict,
    parent: dict,
    source: Path,
    look: LabLook,
    menu: list[dict[str, str]],
    book_menu: bool,
    *,
    before: str,
) -> None:
    """Switch the staged build ``config`` to the lab theme.

    ``before`` names the widgets hook: the lab hook has to see Home's own text
    before the widgets are added to it.
    """

    theme_dir = source / _THEME_DIR
    theme_dir.mkdir()
    for name in ("main.html", "404.html"):
        shutil.copy2(_THEME / name, theme_dir / name)
    shutil.copy2(_APP / "public_lab_hook.py", source / _HOOK_NAME)
    assets = source / "docs" / _ASSET_DIR
    for name in ("lab.css", "lab.js"):
        shutil.copy2(_THEME / name, assets / name)
    colours = (
        f":root{{--link:{light_link(look.accent)}}}\n"
        f":root[data-bs-theme=dark]{{--link:{dark_link(look.accent)}}}\n"
    )
    (assets / "lab-colors.css").write_text(colours, encoding="utf-8")
    icon = None
    if look.icon:
        icon = f"{_ASSET_DIR}/{look.icon[0]}"
        (assets / look.icon[0]).write_bytes(look.icon[1])
    digest = hashlib.sha256(colours.encode())
    for name in ("lab.css", "lab.js"):
        digest.update((assets / name).read_bytes())

    config["site_name"] = look.name
    config["theme"] = {"name": None, "custom_dir": _THEME_DIR, "static_templates": ["404.html"]}
    config["extra_css"] += [f"{_ASSET_DIR}/lab.css", f"{_ASSET_DIR}/lab-colors.css"]
    hooks = list(config.get("hooks", parent.get("hooks", [])))
    hooks.insert(hooks.index(before) if before in hooks else len(hooks), _HOOK_NAME)
    config["hooks"] = hooks
    config["extra"] = {
        **parent.get("extra", {}),
        "unstacked_menu": menu,
        "unstacked_book_menu": book_menu,
        "unstacked_lab": {
            "subtitle": look.subtitle,
            "footer": look.footer_text,
            "links": look.links,
            "icon": icon,
            "version": digest.hexdigest()[:12],
        },
    }
