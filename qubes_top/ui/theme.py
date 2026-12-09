"""The window's look: qubes-systemlist's, which is qubes-launcher's (D-23).
GTK3, dom0-only.

``is_theme_light``, ``load_stock_theme`` and ``prepare_transparency`` are the
same as in qubes-systemlist's frontend, which mirrors ``qubes_menu.appmenu``
(the Qubes OS Project, LGPL-2.1+): the stock Qubes menu's light or dark
stylesheet defines the colour names (``@outer-background``,
``@left-background``, ``@separator``, ``@buttons-bg``, ``@text-color``,
``@text-color-contrast``), and ``qubes-top.css`` is written against them. Off
dom0, where ``qubes_menu`` is not installed, ``fallback-theme.css`` defines the
same names with Nord values.

What is *not* taken from systemlist is the launcher behaviour: no
keep-above, no skip-taskbar, no hide on focus loss — qubes-top is a monitor
you leave open (D-8), so ``set_chrome`` only names the window and drops the
title bar.

The cairo series colours (``*_RGBA``) are the Nord tones the stylesheets use,
so the charts and the CSS cannot drift apart (D-22's revisit note). Chart
*text* and gridlines are not here: they take the theme's own text colour
(``charts._ink``), so they follow a light theme too.
"""
import importlib.resources

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402  (pin above is intentional)

from qubes_top.core import NORD8, NORD11, NORD12, NORD13, NORD14, NORD15

__all__ = [
    "WINDOW_NAME", "PANE_CLASS", "WINDOW_ALPHA",
    "CPU_RGBA", "MEM_RGBA", "ALLOC_RGBA", "MAX_RGBA", "IN_RGBA",
    "OUT_RGBA", "rgba", "set_chrome", "prepare_transparency", "apply",
]

#: The CSS name of the top-level window (``#qubes-top-window``).
WINDOW_NAME = "qubes-top-window"
#: The rounded inner panels the content sits on (systemlist's ``.systemlist-pane``).
PANE_CLASS = "qubes-top-pane"
#: Window background opacity on a compositing screen; systemlist's default.
WINDOW_ALPHA = 0.92
ALPHA_PLACEHOLDER = "@ALPHA@"

def rgba(color: str, alpha: float = 1.0) -> tuple:
    """``"#rrggbb"`` -> an ``(r, g, b, a)`` tuple for ``cr.set_source_rgba``."""
    value = color.lstrip("#")
    return (int(value[0:2], 16) / 255.0, int(value[2:4], 16) / 255.0,
            int(value[4:6], 16) / 255.0, alpha)


import os as _os
import re as _re
import sys as _sys

#: CDE desktop build: colours come from the CDE panel's palette (the same file
#: the GTK theme uses). It is read when the window opens, so after a palette
#: change the window takes the new colours at its next start.
CDECOLORS = _os.path.expanduser("~/.themes/cdetheme/gtk-3.20/cdecolors.css")
#: The packaged Neptune palette. It is loaded *before* CDECOLORS, so every
#: colour name the CDE stylesheets use stays defined when that file is
#: missing, unreadable or incomplete (undefined names drew a black window).
FALLBACK_COLORS = "cde-fallback-colors.css"
_PALETTE_RE = _re.compile(
    r"@define-color\s+(bg|fg|ts|bs|sel)_color_(\d)\s+(#[0-9a-fA-F]{6})")


def _read_palette(report: bool = False):
    """CDECOLORS' text, or None if it cannot be read (missing, unreadable,
    not UTF-8); the fallback palette then stands alone. ``report`` says why
    on stderr, unless the file simply does not exist."""
    try:
        with open(CDECOLORS, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if report:
            _sys.stderr.write("qubes-top: palette %s not used: %s\n"
                              % (CDECOLORS, exc))
        return None


def _palette() -> dict:
    """The fallback palette overlaid with CDECOLORS: ``{"bg5": "#637e95"}``."""
    try:
        fallback = (importlib.resources.files("qubes_top.ui")
                    / FALLBACK_COLORS).read_text(encoding="utf-8")
    except (OSError, ValueError):
        fallback = ""
    sets = {}
    for css in (fallback, _read_palette() or ""):
        for kind, n, val in _PALETTE_RE.findall(css):
            sets["%s%s" % (kind, n)] = val
    return sets


_P = _palette()
_p = lambda key, default: _P.get(key, default)
CPU_RGBA = rgba(_p("ts1", "#d8f4e7"))            # CPU: the active-window set's light tone
MEM_RGBA = rgba(_p("ts6", "#a7bec9"))            # memory: the selection set's light tone
ALLOC_RGBA = rgba("#edd400", 0.9)                # live allocation: Qubes yellow
MAX_RGBA = rgba("#cc0000", 0.9)                  # configured max: Qubes red
IN_RGBA = rgba(_p("ts3", "#9dacbf"))             # disk read / network in
OUT_RGBA = rgba(_p("bg1", "#a2e5c6"))            # disk written / network out


def is_theme_light(widget: Gtk.Widget) -> bool:
    """Is the current system theme light? (mirrors qubes_menu.appmenu)"""
    context = widget.get_style_context()
    background = context.get_background_color(Gtk.StateFlags.NORMAL)
    text = context.get_color(Gtk.StateFlags.NORMAL)
    background_intensity = background.red + background.blue + background.green
    text_intensity = text.red + text.blue + text.green
    return text_intensity < background_intensity


def _add_provider(provider) -> None:
    # GTK3 has no ``Gtk.StyleContext.get_default()`` — providers attach to a
    # *screen* (the target raised AttributeError on exactly that once).
    screen = Gdk.Screen.get_default()
    if screen is not None:
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def _add_css(css: str) -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(css.encode("utf-8"))
    _add_provider(provider)


def load_stock_theme(widget: Gtk.Widget) -> bool:
    """Apply the stock menu's light or dark stylesheet; False if not installed.

    The light/dark files ``@import`` qubes-menu-base.css and define the colour
    names qubes-top.css is written against.
    """
    try:
        package = importlib.resources.files("qubes_menu")
    except ImportError:
        return False
    name = "qubes-menu-light.css" if is_theme_light(widget) else "qubes-menu-dark.css"
    resource = package / name
    if not resource.is_file():
        return False
    with importlib.resources.as_file(resource) as path:
        provider = Gtk.CssProvider()
        provider.load_from_path(str(path))
    _add_provider(provider)
    return True


def _own_css(name: str) -> str:
    return (importlib.resources.files("qubes_top.ui") / name).read_text(
        encoding="utf-8")


def prepare_transparency(window: Gtk.Window) -> bool:
    return False        # CDE desktop build: opaque, like every CDE window


def _prepare_transparency_unused(window: Gtk.Window) -> bool:
    """Give the window an RGBA visual so CSS alpha is honoured.

    Must run before the window is first realised, or it stays opaque for good.
    """
    screen = window.get_screen()
    visual = screen.get_rgba_visual() if screen.is_composited() else None
    if visual is None:
        return False
    window.set_visual(visual)
    window.set_app_paintable(True)
    return True


def set_chrome(window: Gtk.Window) -> None:
    """systemlist's undecorated chrome, minus the launcher behaviour: the
    window stays in the taskbar and the pager and is not kept above."""
    window.set_name(WINDOW_NAME)
    # CDE desktop build: an ordinary window with the window manager's frame
    window.set_decorated(True)
    window.set_title("Qubes Top")


def apply(window: Gtk.Window, translucent: bool) -> None:
    """CDE desktop build: the palette's colours under qubes-top's colour names,
    then qubes-top.css, then the CDE look (bevels, square corners) on top.

    The packaged Neptune palette goes first and the real one over it, so a
    missing, unreadable or unparsable palette file leaves Neptune's colours
    instead of undefined names or a startup crash (GTK raises on bad CSS)."""
    _add_css(_own_css(FALLBACK_COLORS))
    palette = _read_palette(report=True)
    if palette is not None:
        try:
            _add_css(palette)
        except GLib.Error as exc:
            _sys.stderr.write("qubes-top: palette %s not used: %s\n"
                              % (CDECOLORS, exc.message))
    _add_css(_own_css("cde-names.css"))
    _add_css(_own_css("qubes-top.css").replace(ALPHA_PLACEHOLDER, "1.000"))
    _add_css(_own_css("cde-qubes-top.css"))
