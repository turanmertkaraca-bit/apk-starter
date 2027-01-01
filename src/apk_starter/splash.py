#!/usr/bin/env python3
"""Small dark GTK4 splash shown while an app's ATL process starts.

Standalone on purpose (only the standard library and PyGObject/Gtk) so it can be started directly:

    python3 splash.py --icon PATH --label TEXT --ready-file PATH --timeout SECONDS

It closes as soon as READY_FILE exists (ATL creates it when its first window is mapped) or after TIMEOUT seconds.
Missing GTK, no display, a missing or broken icon and any other problem end quietly with status 0: a splash must
never keep an app from starting."""
from __future__ import annotations

import os
import sys

DEFAULT_TIMEOUT_S = 30.0
SHOW_DELAY_MS = 300          # a running app activates its window almost at once: no splash flash then
POLL_MS = 50
SPLASH_NICE = 10             # below ATL/JVM/ART: a splash must not take CPU from the app that is booting
WIDTH, HEIGHT = 360, 260
ICON_SIZE = 128

CSS = b"""
window.splash {
  background-color: transparent;
}
.splash-card {
  background-color: #1b1c21;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 18px;
}
.splash-icon {
  border-radius: 26px;
}
.splash-label {
  color: #f4f5f7;
  font-size: 17px;
  font-weight: 700;
}
.splash-spinner {
  color: #9ec1ff;
}
"""


def parse_args(argv: list[str]):
    import argparse
    import math
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--icon", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--ready-file", default="")
    parser.add_argument("--timeout", default=str(DEFAULT_TIMEOUT_S))
    try:
        ns, _unknown = parser.parse_known_args(argv)
    except SystemExit:
        ns = argparse.Namespace(icon="", label="", ready_file="", timeout=str(DEFAULT_TIMEOUT_S))
    try:
        timeout = float(ns.timeout)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_S
    if not math.isfinite(timeout) or timeout <= 0:
        timeout = DEFAULT_TIMEOUT_S
    return argparse.Namespace(icon=ns.icon or "", label=ns.label or "", ready_file=ns.ready_file or "",
                              timeout=timeout)


def _center_on_x11(win) -> None:
    """GTK4 has no window positioning API; on X11 move the mapped surface to the monitor's center (best effort).
    On Wayland the compositor places the window; clients cannot choose a position there."""
    try:
        display = win.get_display()
        if not str(display.get_name()).startswith("x11"):
            return
        import ctypes
        import ctypes.util
        import gi
        gi.require_version("GdkX11", "4.0")
        from gi.repository import GdkX11
        surface = win.get_surface()
        if surface is None or not isinstance(surface, GdkX11.X11Surface):
            return
        monitor = display.get_monitor_at_surface(surface) or display.get_primary_monitor() \
            or display.get_monitor(0)
        if monitor is None:
            return
        geo = monitor.get_geometry()
        scale = monitor.get_scale_factor() or 1
        w = win.get_width() or WIDTH
        h = win.get_height() or HEIGHT
        x = geo.x + max(0, (geo.width - w) // 2)
        y = geo.y + max(0, (geo.height - h) // 2)
        name = ctypes.util.find_library("X11")
        if not name:
            return
        x11 = ctypes.CDLL(name)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
        x11.XMoveWindow.restype = ctypes.c_int
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XFlush.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return
        try:
            x11.XMoveWindow(dpy, GdkX11.X11Surface.get_xid(surface), int(x * scale), int(y * scale))
            x11.XFlush(dpy)
        finally:
            x11.XCloseDisplay(dpy)
    except Exception:
        pass


def _build_window(app, args, Gtk, Gdk, Pango):
    win = Gtk.ApplicationWindow(application=app)
    win.add_css_class("splash")
    win.set_decorated(False)
    win.set_resizable(False)
    win.set_default_size(WIDTH, HEIGHT)
    win.set_title(args.label or "Starting")

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    card.add_css_class("splash-card")
    card.set_halign(Gtk.Align.FILL)
    card.set_valign(Gtk.Align.FILL)
    card.set_hexpand(True)
    card.set_vexpand(True)

    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    content.set_halign(Gtk.Align.CENTER)
    content.set_valign(Gtk.Align.CENTER)
    content.set_margin_top(20)
    content.set_margin_bottom(20)
    content.set_margin_start(24)
    content.set_margin_end(24)

    if args.icon:
        try:
            texture = Gdk.Texture.new_from_filename(args.icon)
            picture = Gtk.Picture.new_for_paintable(texture)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_size_request(ICON_SIZE, ICON_SIZE)
            picture.set_halign(Gtk.Align.CENTER)
            picture.set_overflow(Gtk.Overflow.HIDDEN)
            picture.add_css_class("splash-icon")
            content.append(picture)
        except Exception:
            pass                                    # no icon: the label still identifies the app

    name = args.label.strip() or "Starting"
    label = Gtk.Label(label=name)
    label.add_css_class("splash-label")
    label.set_halign(Gtk.Align.CENTER)
    label.set_justify(Gtk.Justification.CENTER)
    label.set_wrap(True)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_max_width_chars(28)
    label.set_lines(2)
    label.set_ellipsize(Pango.EllipsizeMode.END)
    content.append(label)

    spinner = Gtk.Spinner()
    spinner.add_css_class("splash-spinner")
    spinner.set_size_request(24, 24)
    spinner.set_halign(Gtk.Align.CENTER)
    content.append(spinner)

    card.append(content)
    win.set_child(card)
    win.connect("map", lambda *_args: _center_on_x11(win))
    return win, spinner


def run(argv: list[str]) -> int:
    import time
    args = parse_args(argv)
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("Pango", "1.0")
        from gi.repository import Gdk, Gio, GLib, Gtk, Pango
    except (ImportError, ValueError):
        return 0                                    # no Gtk: nothing to show
    try:
        Gtk.init_check()
        display = Gdk.Display.get_default()
    except Exception:
        return 0
    if display is None:
        return 0                                    # headless: no display to show on

    ready_file = args.ready_file
    deadline = time.monotonic() + args.timeout
    parent_pid = os.getppid()

    def finished() -> bool:
        if os.getppid() != parent_pid:
            return True                             # the starter is gone (e.g. killed before it could clean up)
        if ready_file:
            try:
                if os.path.exists(ready_file):
                    return True
            except OSError:
                pass
        return time.monotonic() >= deadline

    if finished():
        return 0

    try:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    except Exception:
        pass                                        # unstyled is better than not starting

    try:
        app = Gtk.Application(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)
    except Exception:
        return 0
    state: dict[str, object] = {"window": None, "spinner": None}

    def poll() -> bool:
        try:
            if finished():
                app.quit()
                return False
        except Exception:
            try:
                app.quit()
            except Exception:
                pass
            return False
        return True

    def reveal() -> bool:
        try:
            if finished():
                app.quit()
                return False
            win = state["window"]
            if win is None:
                app.quit()
                return False
            spinner = state["spinner"]
            if spinner is not None:
                spinner.start()
            win.present()
        except Exception:
            try:
                app.quit()
            except Exception:
                pass
        return False

    def activate(application) -> None:
        try:
            win, spinner = _build_window(application, args, Gtk, Gdk, Pango)
            state["window"], state["spinner"] = win, spinner
            GLib.timeout_add(POLL_MS, poll)
            GLib.timeout_add(SHOW_DELAY_MS, reveal)
        except Exception:
            try:
                application.quit()
            except Exception:
                pass

    app.connect("activate", activate)
    try:
        app.run([])
    except Exception:
        pass
    return 0


def lower_priority() -> None:
    """Run the splash below ATL/JVM/ART so it does not compete for the CPU on a 2 GB tablet."""
    try:
        os.nice(SPLASH_NICE)
    except (AttributeError, OSError):
        pass


def main(argv: list[str] | None = None) -> int:
    lower_priority()                             # before argparse, GTK and ctypes are imported
    try:
        return run(list(sys.argv[1:] if argv is None else argv))
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
