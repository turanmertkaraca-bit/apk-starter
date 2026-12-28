"""Drive the real gui.run() headless: close with/without running apps, hidden-window activation, cleanup of a
failed/early-exiting start and a running window staying until the last child ends. Prints JSON.

Usage: gui_keepalive_probe.py DATA_HOME MODE (MODE: idle | busy)
"""
import json
import os
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from apk_starter import gui  # noqa: E402
from apk_starter.paths import Paths  # noqa: E402

data_home, mode = Path(sys.argv[1]), sys.argv[2]
paths = Paths(data_home=data_home, cache_home=data_home / "cache", prefix=data_home / "prefix")
env = {**os.environ, "XDG_DATA_HOME": str(data_home), "XDG_CACHE_HOME": str(data_home / "cache"),
       "APK_STARTER_PREFIX": str(data_home / "prefix")}
report: dict = {}
captured: dict = {}
state: dict = {}

original_make_app = gui.make_app


def make_app():
    app = original_make_app()
    captured["app"] = app
    return app


def wait(cond, then, tries=400) -> None:
    def tick() -> bool:
        try:
            if cond():
                then()
                return False
        except Exception as e:                      # never hang: report and stop
            report["error"] = repr(e)
            stop()
            return False
        if tries <= 1:
            report["timeout"] = then.__name__
            stop()
        else:
            wait(cond, then, tries - 1)
        return False
    GLib.timeout_add(50, tick)


def stop() -> None:
    app = captured.get("app")
    if app is not None:
        app.quit()


def find_window() -> gui.Window | None:
    app = captured.get("app")
    if app is None:
        return None
    return next((w for w in app.get_windows() if isinstance(w, gui.Window)), None)


def begin() -> bool:
    win = find_window()
    if win is None:
        return True
    state["win"] = win
    if mode == "idle":
        win.close()
        report["closed"] = True
        return False
    start_checks(win)
    return False


def start_checks(win: gui.Window) -> None:
    # early exit: the process is gone before its first window; it must leave no track and no «Starting…»
    win.launcher = ["sh", "-c", "exit 0"]
    win.start("org.test.quick", None)
    wait(lambda: not win.children and not win.starting, lambda: quick_ended(win))


def quick_ended(win: gui.Window) -> None:
    report["early_exit"] = [len(win.children), "org.test.quick" not in win.starting]
    # launch failure: no process, just the error dialog; no child to keep the window alive
    win.launcher = [str(data_home / "no-such-program")]
    win.start("org.test.fail", None)
    report["launch_failed"] = [len(win.children), win.dialog is not None]
    if win.dialog is not None:
        win.dialog.respond("close")
    start_two(win)


def start_two(win: gui.Window) -> None:
    for pkg in ("org.test.one", "org.test.two"):
        paths.data(pkg).mkdir(parents=True, exist_ok=True)
    win.launcher = ["sh", "-c", 'touch "$ATL_READY_FILE"; exec sleep 30']
    win.start("org.test.one", None)
    win.start("org.test.two", None)
    wait(lambda: len(win.children) == 2 and not win.starting, lambda: closed(win))


def closed(win: gui.Window) -> None:
    app = captured["app"]
    report["running"] = len(win.children)
    win.close()
    wait(lambda: not win.get_visible(), lambda: hidden(win, app))


def hidden(win: gui.Window, app: Gtk.Application) -> None:
    report["hidden"] = [win.get_visible(), win in app.get_windows(), len(win.children)]
    app.activate()                                  # like a second launch of APK Starter
    wait(lambda: win.get_visible(), lambda: activated(win, app))


def activated(win: gui.Window, app: Gtk.Application) -> None:
    report["reactivated"] = [win.get_visible(), win in app.get_windows()]
    win.close()
    wait(lambda: not win.get_visible(), lambda: hidden_again(win, app))


def hidden_again(win: gui.Window, app: Gtk.Application) -> None:
    report["hidden_again"] = [win.get_visible(), win in app.get_windows(), len(win.children)]
    first = next(iter(win.children))
    first.force_exit()
    wait(lambda: len(win.children) == 1, lambda: one_left(win, app))


def one_left(win: gui.Window, app: Gtk.Application) -> None:
    report["one_left"] = [len(win.children), win.get_visible(), win in app.get_windows()]
    last = next(iter(win.children))
    last.force_exit()
    # the hidden window quits the application after `ended`: gui.run() returns below


gui.make_app = make_app
GLib.timeout_add(50, begin)
GLib.timeout_add(10000, lambda: (report.__setitem__("watchdog", True), stop(), False)[-1])
returncode = gui.run(paths, env, launcher=["sleep", "30"])
report["rc"] = returncode
print(json.dumps(report))
