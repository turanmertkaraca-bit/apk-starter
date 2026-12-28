import pytest

from apk_starter.portal import (PortalUnavailable, desktop_entry, desktop_file_id, install_launcher,
                                request_path)

EXPECTED = """[Desktop Entry]
Type=Application
Name=Demo
Exec=apk-starter org.x.y
Terminal=false
StartupNotify=true
Categories=Utility;
StartupWMClass=io.github.Jimbambuli.ApkStarter.org.x.y
X-ApkStarter-Package=org.x.y
"""


def test_desktop_file_id():
    assert desktop_file_id("org.x.y") == "io.github.Jimbambuli.ApkStarter.org.x.y.desktop"


def test_desktop_entry_exact():
    assert desktop_entry("org.x.y", "Demo") == EXPECTED


def test_desktop_entry_sanitizes_label():
    assert "Name=a b\n" in desktop_entry("org.x.y", "a\nb\x07")
    assert desktop_entry("org.x.y", "x" * 300).splitlines()[2] == "Name=" + "x" * 100
    with pytest.raises(Exception, match="invalid package"):
        desktop_entry("org.x.y\nExec=evil", "Demo")


def test_request_path():
    assert request_path(":1.42", "tok") == "/org/freedesktop/portal/desktop/request/1_42/tok"


def test_no_session_bus_is_portal_unavailable(monkeypatch):
    from apk_starter import portal

    class _GLib:
        class Error(Exception):
            def __init__(self, message):
                self.message = message

    class _Gio:
        class BusType:
            SESSION = 0

        @staticmethod
        def bus_get_sync(*_args):
            raise _GLib.Error("Could not connect: No such file or directory")

    monkeypatch.setattr(portal, "_gi", lambda: (_Gio, _GLib))
    with pytest.raises(PortalUnavailable):
        install_launcher("org.x.y", "Demo", b"")


CLIENT = """
import threading
from gi.repository import GLib
from apk_starter import portal
loop, result = GLib.MainLoop(), []
def work():
    try:
        portal.install_launcher("org.x.y", "Demo", b"")
        result.append("ok")
    except Exception as e:
        result.append(repr(e))
    GLib.idle_add(loop.quit)
threading.Thread(target=work, daemon=True).start()
GLib.timeout_add_seconds(10, loop.quit)
loop.run()
print(result)
"""


def test_install_from_worker_thread_while_main_loop_runs(tmp_path):
    """The window calls the portal from a worker thread while GTK's main loop owns the default context."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    pytest.importorskip("gi")
    if not shutil.which("dbus-daemon"):
        pytest.skip("dbus-daemon not installed")
    here = Path(__file__).parent
    bus = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address"], stdout=subprocess.PIPE,
                           text=True)
    try:
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": bus.stdout.readline().strip(),
               "PYTHONPATH": str(here.parent / "src")}
        record = tmp_path / "calls"
        svc = subprocess.Popen([sys.executable, str(here / "fake_portal.py"), str(record)], env=env,
                               stdout=subprocess.PIPE, text=True)
        try:
            assert svc.stdout.readline().strip() == "ready"
            out = subprocess.run([sys.executable, "-c", CLIENT], env=env, capture_output=True, text=True,
                                 timeout=30).stdout
            assert out.strip() == "['ok']"
            assert record.read_text() == '["t1", "io.github.Jimbambuli.ApkStarter.org.x.y.desktop"]\n'
        finally:
            svc.kill()
    finally:
        bus.kill()


def test_link_mime_types_own_schemes_and_verified_web():
    from apk_starter.axml import LinkFilter
    from apk_starter.portal import link_mime_types
    jw = (LinkFilter(("jwlibrary",), (), False), LinkFilter(("jwlplaylist",), (), False),
          LinkFilter(("content", "file"), (), False), LinkFilter(("https",), ("www.jw.org",), True))
    assert link_mime_types(jw) == [
        "x-scheme-handler/https", "x-scheme-handler/jwlibrary", "x-scheme-handler/jwlplaylist"]


def test_link_mime_types_web_links_of_any_host():
    """A web link filter offers the app for http(s) under «Open with» (MimeType only lists a handler, the default
    stays with mimeapps.list, i.e. the browser), like Android's chooser for unverified links."""
    from apk_starter.axml import LinkFilter
    from apk_starter.portal import link_mime_types
    newpipe = (LinkFilter(("http", "https"), ("youtube.com", "youtu.be"), False),
               LinkFilter(("vnd.youtube",), (), False))
    assert link_mime_types(newpipe) == [
        "x-scheme-handler/http", "x-scheme-handler/https", "x-scheme-handler/vnd.youtube"]


def test_link_mime_types_skips_odd_schemes():
    from apk_starter.axml import LinkFilter
    from apk_starter.portal import link_mime_types
    odd = (LinkFilter(("javascript", "data", "intent", "about", "Bad Scheme", "x;y", "MAILTO"), (), False),)
    assert link_mime_types(odd) == ["x-scheme-handler/mailto"]


def test_desktop_entry_with_links_takes_the_uri():
    entry = desktop_entry("org.x.y", "Demo", ["x-scheme-handler/demo", "x-scheme-handler/https"])
    assert "Exec=apk-starter --uri %u org.x.y\n" in entry
    assert "MimeType=x-scheme-handler/demo;x-scheme-handler/https;\n" in entry
    assert desktop_entry("org.x.y", "Demo", []) == EXPECTED


ENTRY_CLIENT = """
from apk_starter import portal
print(repr((portal.launcher_entry("org.x.y"), portal.launcher_entry("org.x.z"))))
"""


def test_launcher_entry_reads_the_entry_or_none(tmp_path):
    """GetDesktopEntry: the entry the portal keeps; a missing file (removed entry) is None."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    pytest.importorskip("gi")
    if not shutil.which("dbus-daemon"):
        pytest.skip("dbus-daemon not installed")
    here = Path(__file__).parent
    bus = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address"], stdout=subprocess.PIPE,
                           text=True)
    try:
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": bus.stdout.readline().strip(),
               "PYTHONPATH": str(here.parent / "src")}
        svc = subprocess.Popen([sys.executable, str(here / "fake_portal.py"), str(tmp_path / "calls")], env=env,
                               stdout=subprocess.PIPE, text=True)
        try:
            assert svc.stdout.readline().strip() == "ready"
            out = subprocess.run([sys.executable, "-c", ENTRY_CLIENT], env=env, capture_output=True, text=True,
                                 timeout=30)
            assert out.stdout.strip() == repr(("[Desktop Entry]\nName=Demo\n", None)), out.stderr
        finally:
            svc.kill()
    finally:
        bus.kill()


def test_share_mime_types_offer_the_app_under_open_with():
    """ACTION_SEND/SEND_MULTIPLE: the app is offered for those files; */* would put it on
    every file, it is left out."""
    from apk_starter.portal import share_mime_types
    assert share_mime_types(("image/*", "text/plain", "video/*", "*/*", "image/*", "bad type", "IMAGE/PNG")) == [
        "image/*", "image/png", "text/plain", "video/*"]


def test_share_mime_types_leave_out_unregistered_media_types():
    """OsmAnd takes binary/octet-stream: desktop-file-validate calls the whole entry invalid for it."""
    from apk_starter.portal import share_mime_types
    assert share_mime_types(("binary/octet-stream", "application/octet-stream", "x-content/foo")) == [
        "application/octet-stream", "x-content/foo"]


def _fake_launcher_portal(monkeypatch, response, results, calls):
    """Fake Gio/GLib pieces for install_launcher/launch_launcher without a bus."""
    from apk_starter import portal

    class _BytesIcon:
        def __init__(self, data):
            self.data = data

        @staticmethod
        def new(data):
            return _BytesIcon(data)

        def serialize(self):
            return self.data

    class Gio:
        BytesIcon = _BytesIcon

    class _Variant:
        def __init__(self, signature, value):
            self.signature, self.value = signature, value

    class _Bytes:
        def __init__(self, data):
            self.data = data

        @staticmethod
        def new(data):
            return _Bytes(data)

    class GLib:
        Bytes = _Bytes
        Variant = _Variant

    def request(conn, Gio_, GLib_, iface, method, prepare):
        return response, results

    def call(conn, Gio_, GLib_, iface, method, params):
        calls.append((iface, method, params.signature, params.value))

    monkeypatch.setattr(portal, "_gi", lambda: (Gio, GLib))
    monkeypatch.setattr(portal, "_connect", lambda Gio_, GLib_: object())
    monkeypatch.setattr(portal, "_request", request)
    monkeypatch.setattr(portal, "_call", call)


def test_install_launcher_cancel_is_launcher_cancelled(monkeypatch):
    from apk_starter import portal
    calls = []
    _fake_launcher_portal(monkeypatch, 1, {}, calls)
    with pytest.raises(portal.LauncherCancelled):
        portal.install_launcher("org.x.y", "Demo", b"icon")
    assert calls == []


def test_install_launcher_portal_error_is_not_cancelled(monkeypatch):
    from apk_starter import portal
    from apk_starter.errors import StarterError
    calls = []
    _fake_launcher_portal(monkeypatch, 2, {"error": "cannot write the desktop file"}, calls)
    with pytest.raises(StarterError, match="cannot write the desktop file") as e:
        portal.install_launcher("org.x.y", "Demo", b"icon")
    assert not isinstance(e.value, portal.LauncherCancelled)
    assert calls == []


def test_install_launcher_missing_token_is_an_error(monkeypatch):
    from apk_starter import portal
    from apk_starter.errors import StarterError
    calls = []
    _fake_launcher_portal(monkeypatch, 0, {}, calls)
    with pytest.raises(StarterError, match="no token"):
        portal.install_launcher("org.x.y", "Demo", b"icon")
    assert calls == []


def test_install_launcher_calls_install_with_desktop_file_id(monkeypatch):
    from apk_starter import portal
    calls = []
    _fake_launcher_portal(monkeypatch, 0, {"token": "tok"}, calls)
    portal.install_launcher("org.x.y", "Demo", b"icon", mime_types=["x-scheme-handler/demo"])
    assert len(calls) == 1
    iface, method, _sig, value = calls[0]
    assert iface == "org.freedesktop.portal.DynamicLauncher" and method == "Install"
    assert value[0] == "tok"
    assert value[1] == desktop_file_id("org.x.y") == "io.github.Jimbambuli.ApkStarter.org.x.y.desktop"
    assert "Name=Demo\n" in value[2] and "MimeType=x-scheme-handler/demo;\n" in value[2]


def test_launch_launcher_uses_dynamic_launcher_portal(monkeypatch):
    from apk_starter import portal
    monkeypatch.delenv("APK_STARTER_MENU_DIR", raising=False)
    calls = []
    _fake_launcher_portal(monkeypatch, 0, {}, calls)
    portal.launch_launcher("org.a.b")
    assert calls == [("org.freedesktop.portal.DynamicLauncher", "Launch", "(sa{sv})",
                      ("io.github.Jimbambuli.ApkStarter.org.a.b.desktop", {}))]


def test_launch_launcher_native_spawns_the_starter_detached(monkeypatch, tmp_path):
    from apk_starter import portal
    monkeypatch.setenv("APK_STARTER_MENU_DIR", str(tmp_path / "applications"))
    monkeypatch.setenv("APK_STARTER_PREFIX", "/opt/apk-starter")
    monkeypatch.setenv("APK_STARTER_PROGRAM", str(tmp_path / "APK Starter.AppImage"))
    started = []
    monkeypatch.setattr(portal.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)))
    monkeypatch.setattr(portal, "_gi", lambda: pytest.fail("portal asked in native mode"))
    portal.launch_launcher("org.a.b")
    assert started == [([str(tmp_path / "APK Starter.AppImage"), "org.a.b"],
                        {"stdin": portal.subprocess.DEVNULL, "stdout": portal.subprocess.DEVNULL,
                         "stderr": portal.subprocess.DEVNULL, "start_new_session": True})]


def test_uninstall_missing_entry_is_no_error_in_any_language(monkeypatch):
    """The portal answers a missing menu entry with GIO's NOT_FOUND, its text in the session's language."""
    from apk_starter import portal
    from apk_starter.errors import StarterError

    def call(*_args):
        raise StarterError("portal call Uninstall failed: GDBus.Error:org.gtk.GDBus.UnmappedGError.Quark."
                           "_g_2dio_2derror_2dquark.Code1: Fehler beim Entfernen der Datei »/x/y.desktop«: "
                           "Datei oder Verzeichnis nicht gefunden")
    fake_glib = type("GLib", (), {"Variant": staticmethod(lambda *a: a)})
    monkeypatch.setattr(portal, "_gi", lambda: (None, fake_glib))
    monkeypatch.setattr(portal, "_connect", lambda Gio, GLib: None)
    monkeypatch.setattr(portal, "_call", call)
    portal.uninstall_launcher("org.x.y")
