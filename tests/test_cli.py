import gzip
import json
import struct
import tarfile
import time
import os
import re
import subprocess
import sys
import types
import zlib
from pathlib import Path

import pytest

from apk_starter.portal import desktop_entry as real_desktop_entry, link_mime_types as real_link_mime_types, \
    share_mime_types as real_share_mime_types, native_entry as real_native_entry

import apk_starter
from apk_starter.cli import main, split_diag_option
from apk_starter import dexopt, diag
from apk_starter.errors import StarterError
from apkgen import axml_manifest, make_apk

FAKE = Path(__file__).with_name("fake_atl.py")
FAKE_ART = Path(__file__).with_name("fake_art.py")
PKG = "org.example.demo"
# smallest valid DEX header (version 035, no classes): enough for atl-doctor's APK reader
DEX = b"dex\n035\0" + bytes(24) + (0x70).to_bytes(4, "little") + (0x70).to_bytes(4, "little") + \
    (0x12345678).to_bytes(4, "little") + bytes(0x70 - 44)
DEFAULT_ICON = b"<svg/>"
KIB = 1024


def _raw(size: int, seed: bytes = b"method") -> bytes:
    return (seed * (size // len(seed) + 1))[:size]


def _prof(raw: bytes) -> bytes:
    """A valid compressed ART v010 profile (17-byte header + zlib payload)."""
    payload = zlib.compress(raw)
    return b"pro\x00010\0" + bytes([1]) + struct.pack("<II", len(raw), len(payload)) + payload


def _prof_size(size: int, seed: bytes = b"method") -> bytes:
    return _prof(_raw(size, seed))


class PortalUnavailable(StarterError):
    pass


class LauncherCancelled(StarterError):
    pass


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Isolated XDG/prefix dirs, a PATH with the fake ATL, and a fake portal module."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "android-translation-layer").symlink_to(FAKE)
    for prog in ("dalvikvm", "dex2oat"):
        (bindir / prog).symlink_to(FAKE_ART)
    info = tmp_path / "flatpak-info"
    info.write_text("[Instance]\napp-commit=aaaa\n")
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", info)
    record = tmp_path / "record.json"
    calls = []
    links = {}
    fake = types.ModuleType("apk_starter.portal")
    fake.PortalUnavailable = PortalUnavailable
    fake.LauncherCancelled = LauncherCancelled
    fake.link_mime_types = real_link_mime_types
    fake.share_mime_types = real_share_mime_types
    fake.desktop_entry = real_desktop_entry
    fake.native_entry = lambda pkg, label, mime_types=(): None      # the Flatpak: entries through the portal
    fake.launcher_entry = lambda pkg: None
    def install_launcher(pkg, label, icon, mime_types=()):
        calls.append(("install", pkg, label, icon))
        links[pkg] = list(mime_types)
    fake.install_launcher = install_launcher
    fake.uninstall_launcher = lambda pkg: calls.append(("uninstall", pkg))
    fake.launch_launcher = lambda pkg: calls.append(("launch", pkg))
    monkeypatch.setitem(sys.modules, "apk_starter.portal", fake)
    monkeypatch.setattr(apk_starter, "portal", fake, raising=False)
    prefix = tmp_path / "prefix"
    (prefix / "share/icons/hicolor/scalable/apps").mkdir(parents=True)
    (prefix / "share/icons/hicolor/scalable/apps/io.github.Jimbambuli.ApkStarter.svg").write_bytes(DEFAULT_ICON)
    env = {"XDG_DATA_HOME": str(tmp_path / "data"), "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "APK_STARTER_PREFIX": str(prefix), "PATH": f"{bindir}:{os.environ['PATH']}",
           "FAKE_ATL_RECORD": str(record), "LANG": "de_CH.UTF-8", "FAKE_ART_RECORD": str(tmp_path / "art.jsonl")}
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest())
    def art():
        f = tmp_path / "art.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []
    return types.SimpleNamespace(env=env, record=record, calls=calls, apk=apk, tmp=tmp_path, fake=fake,
                                 data=tmp_path / "data", art=art, info=info, links=links)


def test_debug_flag_does_not_eat_apk():
    assert split_diag_option(["--debug", "app.apk", "--debug=x"]) == (["app.apk", "--debug=x"], "debug", None)
    assert split_diag_option(["--debug=d", "--", "app.apk"]) == (["--", "app.apk"], "debug", Path("d"))
    assert split_diag_option(["app.apk"]) == (["app.apk"], None, None)
    assert split_diag_option(["--debug-full", "app.apk"]) == (["app.apk"], "debug-full", None)
    assert split_diag_option(["--debug-full=d", "--", "app.apk"]) == (["--", "app.apk"], "debug-full", Path("d"))


@pytest.mark.parametrize("name", ["app.apk", "app.apks", "app.xapk", "app.apkm", "app.apkx"])
def test_missing_apk_path_exit_3_with_hint(box, capsys, name):
    assert main([f"/host/Downloads/{name}"], env=box.env) == 3
    assert "--file-forwarding" in capsys.readouterr().err


def test_unknown_package_exit_2(box):
    assert main(["org.nope.app"], env=box.env) == 2
    assert main(["xx..yy"], env=box.env) == 2


def test_invalid_apk_exit_4(box):
    bad = box.tmp / "text.apk"
    bad.write_text("not a zip")
    assert main([str(bad)], env=box.env) == 4
    assert not box.record.exists()


def test_start_passes_args_and_remembers_size(box):
    assert main(["--size", "800x600", str(box.apk), "-X", "-v"], env=box.env) == 0
    rec = json.loads(box.record.read_text())
    a = rec["argv"]
    assert a[a.index("-w") + 1] == "800" and a[a.index("-h") + 1] == "600"
    assert a[a.index("--sdk-int") + 1] == "34" and a[-2:] == ["-X", "-v"]
    assert a[a.index("--gapplication-app-id") + 1] == f"io.github.Jimbambuli.ApkStarter.{PKG}"
    assert rec["data_dir"] == str(box.data / "data" / PKG)
    assert main([PKG], env=box.env) == 0
    a = json.loads(box.record.read_text())["argv"]
    assert a[a.index("-w") + 1] == "800"


class _FakeSplashProc:
    def __init__(self, ready: Path, stubborn: bool = False):
        self.ready = ready
        self.stubborn = stubborn
        self.returncode = None
        self.waits = []
        self.terminated = False
        self.killed = False
        self.ready_when_waited = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.ready_when_waited is None:
            self.ready_when_waited = self.ready.exists()
        if self.returncode is not None:
            return self.returncode
        if self.stubborn:
            raise subprocess.TimeoutExpired("splash", timeout)
        self.returncode = 0
        return 0

    def terminate(self):
        self.terminated = True
        if not self.stubborn:
            self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9


def _fake_splash_popen(monkeypatch, *, stubborn=False):
    """Intercept only the splash helper's Popen; the fake ATL still runs for real."""
    real = subprocess.Popen
    seen = []

    def popen(cmd, **kw):
        if isinstance(cmd, (list, tuple)) and len(cmd) > 1 and str(cmd[1]).endswith("splash.py"):
            args = list(cmd)
            ready = Path(args[args.index("--ready-file") + 1])
            proc = _FakeSplashProc(ready, stubborn=stubborn)
            seen.append(types.SimpleNamespace(cmd=args, kw=kw, proc=proc,
                                              ready_existed_at_spawn=ready.exists()))
            return proc
        return real(cmd, **kw)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return seen


def test_start_with_display_shows_splash_until_atl_maps(box, monkeypatch):
    from apk_starter import cli
    assert main(["--install", str(box.apk)], env=box.env) == 0
    stale = box.tmp / "cache" / "apk-starter" / "splash" / f"{os.getpid()}-{PKG}.ready"
    stale.parent.mkdir(parents=True)
    stale.write_text("old")
    seen = _fake_splash_popen(monkeypatch)
    env = {**box.env, "WAYLAND_DISPLAY": "wayland-0"}
    assert main([PKG], env=env) == 0
    assert len(seen) == 1
    call = seen[0]
    cmd = call.cmd
    ready = stale
    assert cmd[:2] == [sys.executable, str(Path(cli.__file__).with_name("splash.py"))]
    assert cmd[cmd.index("--icon") + 1] == str(box.data / "apps" / f"{PKG}.png")
    assert cmd[cmd.index("--label") + 1] == "Demo"
    assert cmd[cmd.index("--ready-file") + 1] == str(ready)
    assert cmd[cmd.index("--timeout") + 1] == "30.0"
    assert call.ready_existed_at_spawn is False             # the stale file is removed first
    assert call.kw["env"] is env                            # the starter's env, without ATL's LD_LIBRARY_PATH
    assert "LD_LIBRARY_PATH" not in call.kw["env"]
    assert "ATL_UGLY_ENABLE_WEBVIEW" not in call.kw["env"]
    assert "ATL_READY_FILE" not in call.kw["env"]
    assert call.kw["stdin"] is subprocess.DEVNULL and call.kw["stdout"] is subprocess.DEVNULL
    assert call.kw["stderr"] is subprocess.DEVNULL
    assert json.loads(box.record.read_text())["ready_file"] == str(ready)
    assert call.proc.ready_when_waited is True              # cleanup touches the ready file so the helper ends
    assert not call.proc.terminated and not call.proc.killed
    assert not ready.exists() and not ready.parent.exists()


def test_start_without_display_starts_no_splash(box, monkeypatch):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = _fake_splash_popen(monkeypatch)
    assert main([PKG], env=box.env) == 0
    assert seen == []
    assert json.loads(box.record.read_text())["ready_file"] is None
    assert not (box.tmp / "cache" / "apk-starter" / "splash").exists()


def test_start_keeps_gui_provided_ready_file(box, monkeypatch):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = _fake_splash_popen(monkeypatch)
    gui_ready = box.tmp / "gui.ready"
    gui_ready.write_text("keep")
    env = {**box.env, "WAYLAND_DISPLAY": "wayland-0", "ATL_READY_FILE": str(gui_ready)}
    assert main([PKG], env=env) == 0
    assert seen == []
    assert json.loads(box.record.read_text())["ready_file"] == str(gui_ready)
    assert gui_ready.read_text() == "keep"


def test_no_splash_env_disables_splash(box, monkeypatch):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = _fake_splash_popen(monkeypatch)
    env = {**box.env, "DISPLAY": ":0", "APK_STARTER_NO_SPLASH": "1"}
    assert main([PKG], env=env) == 0
    assert seen == []
    assert json.loads(box.record.read_text())["ready_file"] is None


def test_debug_start_with_display_starts_no_splash(box, monkeypatch):
    from apk_starter import cli
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = _fake_splash_popen(monkeypatch)
    child_envs = []
    monkeypatch.setattr(cli.diag, "record_restarting",
                        lambda paths, cmd, env, out, pkg, shots: child_envs.append(dict(env)) or 0)
    monkeypatch.setattr(cli.diag, "pack", lambda paths, folder, full=False: None)
    monkeypatch.setattr(cli.diag, "prune", lambda paths, pkg: None)
    env = {**box.env, "WAYLAND_DISPLAY": "wayland-0"}
    assert main([f"--debug={box.tmp / 'rec'}", PKG], env=env) == 0
    assert seen == []
    assert len(child_envs) == 1 and "ATL_READY_FILE" not in child_envs[0]


def test_splash_is_terminated_and_cleaned_up_when_atl_ends_before_mapping(box, monkeypatch):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = _fake_splash_popen(monkeypatch, stubborn=True)
    env = {**box.env, "DISPLAY": ":99"}
    assert main([PKG], env=env) == 0
    assert len(seen) == 1
    call = seen[0]
    ready = Path(call.cmd[call.cmd.index("--ready-file") + 1])
    assert call.proc.ready_when_waited is True
    assert call.proc.terminated and call.proc.killed and len(call.proc.waits) == 3
    assert not ready.exists() and not ready.parent.exists()


def test_install_list_remove_purge(box, capsys):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert box.calls == [("install", PKG, "Demo", DEFAULT_ICON)]
    capsys.readouterr()
    assert main(["--list"], env=box.env) == 0
    assert capsys.readouterr().out == f"{PKG}\tDemo\t1.2\n"
    assert main([PKG, "-X", "-v"], env=box.env) == 0          # start by package name
    assert (box.data / "data" / PKG).is_dir()
    assert main(["--remove", PKG, "--purge"], env=box.env) == 0
    assert not (box.data / "apps" / f"{PKG}.apk").exists() and not (box.data / "data" / PKG).exists()
    assert box.calls[-1] == ("uninstall", PKG)
    assert main(["--remove", PKG], env=box.env) == 2


def test_install_without_portal_keeps_apk(box, capsys):
    def boom(*a, **kw):
        raise PortalUnavailable("x")
    box.fake.install_launcher = boom
    assert main(["--install", str(box.apk)], env=box.env) == 1
    assert (box.data / "apps" / f"{PKG}.apk").exists()
    assert f"flatpak run io.github.Jimbambuli.ApkStarter {PKG}" in capsys.readouterr().err


def test_version_line(box, capsys):
    assert main(["--version"], env=box.env) == 0
    assert capsys.readouterr().out == "apk-starter 0.9.7 (ATL unknown, ART unknown)\n"


def test_normal_start_writes_no_log(box):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main([PKG], env=box.env) == 0
    assert box.record.exists() and not (box.data / "logs").exists()


def test_file_errors_end_as_one_line_exit_1(box, capsys):
    box.data.write_text("not a directory")          # apps/ cannot be created below a file
    assert main(["--install", str(box.apk)], env=box.env) == 1
    err = capsys.readouterr().err
    assert err.startswith("apk-starter: ") and "Traceback" not in err


def test_install_keeps_icon_and_remove_deletes_it(box):
    from apkgen import Res, arsc_table, png_bytes
    arsc, ids = arsc_table(PKG, [Res("string", "app_name", {"": "Demo"}), Res("mipmap", "ic", {"": "res/a.png"})])
    apk = make_apk(box.tmp / "icon.apk", manifest=axml_manifest(label=ids["string/app_name"], icon=ids["mipmap/ic"]),
                   arsc=arsc, files={"res/a.png": png_bytes(96, 96)})
    assert main(["--install", str(apk)], env=box.env) == 0
    icon = box.data / "apps" / f"{PKG}.png"
    assert icon.read_bytes() == png_bytes(96, 96)
    assert main(["--remove", PKG], env=box.env) == 0
    assert not icon.exists()


def test_remove_all(box, capsys):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main([PKG], env=box.env) == 0
    assert main(["--remove-all", "--purge"], env=box.env) == 0
    assert box.calls[-1] == ("uninstall", PKG)
    assert not (box.data / "apps" / f"{PKG}.apk").exists() and not (box.data / "data" / PKG).exists()
    assert main(["--remove-all"], env=box.env) == 0          # nothing left: still fine


def test_no_arguments_without_display_is_usage_error(box, capsys):
    assert main([], env=box.env) == 2
    err = capsys.readouterr().err
    assert "usage: apk-starter" in err and "no display" in err


def test_no_arguments_with_display_opens_window(box, monkeypatch):
    fake = types.ModuleType("apk_starter.gui")
    seen = []
    fake.run = lambda paths, env: seen.append(paths.data_home) or 0
    monkeypatch.setitem(sys.modules, "apk_starter.gui", fake)
    monkeypatch.setattr(apk_starter, "gui", fake, raising=False)
    assert main([], env={**box.env, "WAYLAND_DISPLAY": "wayland-0"}) == 0
    assert seen == [box.data]


def test_remove_without_portal_removes_files_and_warns(box, capsys):
    assert main(["--install", str(box.apk)], env=box.env) == 0

    def gone(pkg):
        raise PortalUnavailable("x")
    box.fake.uninstall_launcher = gone
    capsys.readouterr()
    assert main(["--remove", PKG], env=box.env) == 0
    assert not (box.data / "apps" / f"{PKG}.apk").exists() and not (box.data / "apps" / f"{PKG}.json").exists()
    assert "menu entry was not removed" in capsys.readouterr().err


def test_portal_error_on_remove_does_not_leave_the_app_half_installed(box):
    from apk_starter.cli import remove_app
    from apk_starter.paths import Paths
    assert main(["--install", str(box.apk)], env=box.env) == 0

    def broken(pkg):
        raise StarterError("portal call Uninstall failed: boom")
    box.fake.uninstall_launcher = broken
    warnings = remove_app(Paths.from_env(box.env), PKG, purge=False)
    assert not (box.data / "apps" / f"{PKG}.apk").exists() and not (box.data / "apps" / f"{PKG}.json").exists()
    assert len(warnings) == 1 and "menu entry was not removed" in warnings[0] and "boom" in warnings[0]


def test_failed_menu_entry_names_the_installed_app(box):
    """The window takes it as a warning on an installed app, not as «Cannot install»."""
    from apk_starter.cli import install_files
    from apk_starter.errors import NoMenuEntry

    def boom(*a, **kw):
        raise PortalUnavailable("x")
    box.fake.install_launcher = boom
    with pytest.raises(NoMenuEntry) as e:
        install_files(apk_starter.paths.Paths.from_env(box.env), [box.apk], None, box.env, lambda _m: None,
                      lambda _w: None)
    assert e.value.info.package == PKG


def test_no_menu_entry_wanted_is_not_an_error(box, capsys):
    def cancel(*a, **kw):
        raise LauncherCancelled("menu entry not created (cancelled)")
    box.fake.install_launcher = cancel
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert (box.data / "apps" / f"{PKG}.apk").exists()
    assert "menu entry" not in capsys.readouterr().err


def test_menu_entry_added_later_and_removed_again(box):
    from apk_starter.cli import add_menu_entry, has_menu_entry, install_files, remove_menu_entry
    paths = apk_starter.paths.Paths.from_env(box.env)
    install_files(paths, [box.apk], None, box.env, lambda _m: None, lambda _w: None, label="Mein Demo")
    box.calls.clear()
    assert add_menu_entry(paths, PKG, None) is True
    assert box.calls == [("install", PKG, "Mein Demo", DEFAULT_ICON)]   # the name given when installing
    remove_menu_entry(PKG)
    assert box.calls[-1] == ("uninstall", PKG) and paths.apk(PKG).exists()     # the app stays
    box.fake.launcher_entry = {PKG: "[Desktop Entry]\n"}.get
    assert has_menu_entry(PKG) is True and has_menu_entry("org.example.other") is False


def test_menu_entry_added_later_can_be_cancelled(box):
    from apk_starter.cli import add_menu_entry
    assert main(["--install", str(box.apk)], env=box.env) == 0

    def cancel(*a, **kw):
        raise LauncherCancelled("menu entry not created (cancelled)")
    box.fake.install_launcher = cancel
    assert add_menu_entry(apk_starter.paths.Paths.from_env(box.env), PKG, None) is False


def test_menu_entry_added_later_surfaces_portal_errors(box):
    """A portal response 2 (not the user cancelling) must reach the window as an error, not look cancelled."""
    from apk_starter.cli import add_menu_entry
    assert main(["--install", str(box.apk)], env=box.env) == 0

    def broken(*a, **kw):
        raise StarterError("portal call PrepareInstall failed: response 2")
    box.fake.install_launcher = broken
    with pytest.raises(StarterError, match="response 2"):
        add_menu_entry(apk_starter.paths.Paths.from_env(box.env), PKG, None)


def test_without_the_portal_no_menu_entry_is_offered(box):
    from apk_starter.cli import has_menu_entry

    def gone(pkg):
        raise PortalUnavailable("x")
    box.fake.launcher_entry = gone
    assert has_menu_entry(PKG) is None


def test_remove_all_goes_on_after_a_failure(box, capsys, monkeypatch):
    from apk_starter import cli
    assert main(["--install", str(box.apk)], env=box.env) == 0
    (box.data / "apps" / "a.broken.apk").write_bytes(b"x")
    real = cli.remove_app

    def remove(paths, pkg, purge):
        if pkg == "a.broken":
            raise StarterError("cannot remove a.broken: busy")
        return real(paths, pkg, purge)
    monkeypatch.setattr(cli, "remove_app", remove)
    capsys.readouterr()
    assert main(["--remove-all"], env=box.env) == 1
    assert not (box.data / "apps" / f"{PKG}.apk").exists()          # the next app was still removed
    assert "cannot remove a.broken: busy" in capsys.readouterr().err


# -- ahead-of-time preparation (dexopt.py) ------------------------------------------------------------------
def _flt(call):
    return next(a.split("=", 1)[1] for a in call["args"] if a.startswith("--compiler-filter="))


def _dex(call):
    return next(a.split("=", 1)[1] for a in call["args"] if a.startswith("--dex-file="))


def test_install_prepares_runtime_app_and_natives_before_the_menu_entry(box, capsys):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    order = []
    box.fake.install_launcher = lambda *a, **kw: order.append(len(box.art()))
    assert main(["--install", str(apk)], env=box.env) == 0
    art = box.art()
    installed = str(box.data / "apps" / f"{PKG}.apk")
    assert [c["prog"] for c in art] == ["dalvikvm", "dex2oat", "dex2oat"]
    assert _dex(art[2]) == installed and _flt(art[2]) == "speed"
    assert order == [3]                                          # menu entry after the preparation
    assert (box.data / "data" / PKG / f"{PKG}.apk_" / "lib" / "libx.so").read_bytes() == b"x"
    assert "Preparing the Android runtime" in capsys.readouterr().err     # progress on stderr


def test_install_goes_on_when_preparing_fails(box, capsys):
    box.env["FAKE_ART_FAIL"] = "dex2oat"
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert (box.data / "apps" / f"{PKG}.apk").exists() and box.calls[-1][0] == "install"
    assert "something went wrong" in capsys.readouterr().err


def test_installed_app_starts_without_compiling(box):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    assert len(box.art()) == n
    assert json.loads(box.record.read_text())["argv"][0] == str(box.data / "apps" / f"{PKG}.apk")


def test_package_file_installs_headless_without_starting_then_package_starts(box, capsys):
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert main([str(box.apk)], env=box.env) == 0                # e.g. a double click on the file
    assert paths.meta(PKG).is_file() and not paths.started(PKG).exists() and not box.record.exists()
    assert "Demo installed" in capsys.readouterr().err
    assert main([PKG], env=box.env) == 0                         # Start (or the menu entry) starts it
    assert paths.started(PKG).is_file()
    assert json.loads(box.record.read_text())["argv"][0] == str(box.data / "apps" / f"{PKG}.apk")
    box.record.unlink()
    newer = make_apk(box.tmp / "newer.apk", manifest=axml_manifest(version_code=8, version_name="1.3"))
    assert main([str(newer)], env=box.env) == 0                  # another version: installed again, not started
    assert json.loads(paths.meta(PKG).read_text())["version_name"] == "1.3"
    assert not box.record.exists()


def test_package_file_installs_although_the_menu_entry_cannot_be_made(box, capsys):
    def boom(*a, **kw):
        raise PortalUnavailable("x")
    box.fake.install_launcher = boom                             # e.g. no DynamicLauncher portal (headless)
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert main([str(box.apk)], env=box.env) == 0
    assert paths.meta(PKG).is_file() and not box.record.exists()   # installed; no automatic start
    assert "installed without a menu entry" in capsys.readouterr().err
    assert main([PKG], env=box.env) == 0
    assert box.record.is_file()


def test_after_a_flatpak_update_runtime_and_started_app_are_rebuilt(box, monkeypatch):
    import apk_starter.cli as cli
    other = make_apk(box.tmp / "other.apk", manifest=axml_manifest(package="org.example.other"))
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main(["--install", str(other)], env=box.env) == 0
    n = len(box.art())
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 0.0)
    assert main([PKG], env={**box.env, "FAKE_ATL_MODE": "sleep:0.5"}) == 0
    new = box.art()[n:]
    assert [c["prog"] for c in new[:2]] == ["dalvikvm", "dex2oat"]   # ART checks the runtime again, ghax
    assert (_dex(new[2]).endswith(f"{PKG}.apk"), _flt(new[2]), new[2]["sched_idle"]) == (True, "verify", False)
    # only the started app is verified; no FULL compile runs while the app is open, the other stale app waits
    assert new[3:] == []


def test_start_works_when_the_runtime_cannot_be_prepared(box, capsys):
    box.env["FAKE_ART_FAIL"] = "dalvikvm"
    assert main([str(box.apk)], env=box.env) == 0                 # Package Installer (headless): installs FULL
    assert main([PKG], env=box.env) == 0
    assert [c["prog"] for c in box.art()] == ["dalvikvm", "dalvikvm"]  # tried at the install and at the start
    assert box.record.exists() and "something went wrong" in capsys.readouterr().err


def test_apk_details_are_read_once_per_apk(box, monkeypatch):
    import apk_starter.cli as cli
    seen = []
    real = cli.read_apk_info
    monkeypatch.setattr(cli, "read_apk_info", lambda p, lang=None: seen.append(p) or real(p, lang))
    launch = ["--size", "800x600", str(box.apk)]
    assert main(launch, env=box.env) == 0                        # explicit launch: read, installed, started
    n = len(seen)
    assert main(launch, env=box.env) == 0
    assert len(seen) == n
    os.utime(box.apk, ns=(0, os.stat(box.apk).st_mtime_ns + 10**9))
    assert main(launch, env=box.env) == 0
    assert len(seen) == n + 1
    rec = json.loads(box.record.read_text())
    assert rec["argv"][rec["argv"].index("--sdk-int") + 1] == "34"


def test_window_rebuild_prepares_runtime_and_every_stale_app(box):
    from apk_starter.cli import prepare_all
    assert main(["--install", str(box.apk)], env=box.env) == 0
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    paths = apk_starter.paths.Paths.from_env(box.env)
    msgs = []
    prepare_all(paths, box.env, msgs.append)
    assert dexopt.runtime_ready(paths) and dexopt.stale_installed(paths) == []
    assert msgs == ["Preparing the Android runtime for this computer…", "Preparing apps for this computer…"]
    n = len(box.art())
    prepare_all(paths, box.env, msgs.append)
    assert len(box.art()) == n and len(msgs) == 2


def test_install_fills_the_apk_details_cache(box, monkeypatch):
    import apk_starter.cli as cli
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen = []
    monkeypatch.setattr(cli, "read_apk_info", lambda p, lang=None: seen.append(p))
    assert main([PKG], env=box.env) == 0
    assert seen == []


def test_direct_start_unpacks_native_libraries_before_atl(box):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    box.env["FAKE_ATL_CHECK"] = str(box.data / "data" / PKG / f"{PKG}.apk_" / "lib" / "libx.so")
    assert main(["--size", "800x600", str(apk)], env=box.env) == 0
    assert json.loads(box.record.read_text())["check"]


def test_install_and_start_writes_natives_marker_and_skips_atl_extraction(box):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    assert main(["--install", str(apk)], env=box.env) == 0
    marker = box.data / "data" / PKG / "apk-starter-natives.json"
    assert marker.is_file() and json.loads(marker.read_text())["package"] == PKG
    assert main([PKG], env=box.env) == 0
    assert json.loads(box.record.read_text())["skip_natives"] == "1"


def test_app_without_native_libraries_does_not_set_skip_natives_env(box):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main([PKG], env=box.env) == 0
    assert json.loads(box.record.read_text())["skip_natives"] is None
    marker = box.data / "data" / PKG / "apk-starter-natives.json"
    assert marker.is_file() and json.loads(marker.read_text())["abi"] is None


def test_start_bootstraps_missing_natives_marker_once_for_existing_install(box, monkeypatch):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    assert main(["--install", str(apk)], env=box.env) == 0
    marker = box.data / "data" / PKG / "apk-starter-natives.json"
    marker.unlink()
    lib = box.data / "data" / PKG / f"{PKG}.apk_" / "lib" / "libx.so"
    mtime = lib.stat().st_mtime_ns
    calls = []
    real = dexopt.extract_natives

    def extract(paths, pkg, apk_path, *args, **kwargs):
        calls.append(pkg)
        return real(paths, pkg, apk_path, *args, **kwargs)
    monkeypatch.setattr(dexopt, "extract_natives", extract)
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    assert calls == [PKG] and marker.is_file() and lib.stat().st_mtime_ns == mtime
    assert json.loads(box.record.read_text())["skip_natives"] == "1"
    assert len(box.art()) == n
    assert main([PKG], env=box.env) == 0
    assert calls == [PKG] and json.loads(box.record.read_text())["skip_natives"] == "1"


def test_start_repairs_cleared_lib_dir_once_and_skips_atl_extraction(box, monkeypatch):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    assert main(["--install", str(apk)], env=box.env) == 0
    lib = box.data / "data" / PKG / f"{PKG}.apk_" / "lib" / "libx.so"
    lib.unlink()
    paths = apk_starter.paths.Paths.from_env(box.env)
    from apk_starter.launch import build_env
    assert "ATL_SKIP_NATIVES_EXTRACTION" not in build_env(paths, PKG, {})
    calls = []
    real = dexopt.extract_natives

    def extract(paths, pkg, apk_path, *args, **kwargs):
        calls.append(pkg)
        return real(paths, pkg, apk_path, *args, **kwargs)
    monkeypatch.setattr(dexopt, "extract_natives", extract)
    assert main([PKG], env=box.env) == 0
    assert lib.read_bytes() == b"x" and calls == [PKG]
    assert json.loads(box.record.read_text())["skip_natives"] == "1"
    assert main([PKG], env=box.env) == 0
    assert calls == [PKG] and json.loads(box.record.read_text())["skip_natives"] == "1"


def test_start_with_failed_native_bootstrap_leaves_skip_env_unset(box, monkeypatch):
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    assert main(["--install", str(apk)], env=box.env) == 0
    (box.data / "data" / PKG / "apk-starter-natives.json").unlink()
    monkeypatch.setattr(dexopt, "extract_natives",
                        lambda *_a, **_k: (_ for _ in ()).throw(dexopt.DexoptError("disk full")))
    assert main([PKG], env=box.env) == 0
    assert json.loads(box.record.read_text())["skip_natives"] is None


@pytest.mark.parametrize("damage", ["apk", "lib"])
def test_natives_marker_is_revalidated_after_prepare_before_build_env(box, monkeypatch, damage):
    """A change between _prepare_start() and build_env() (here after launch_profile()) must not reuse the
    stale skip-natives decision: the marker is re-checked right before the environment is built."""
    apk = make_apk(box.tmp / "libs.apk", manifest=axml_manifest(), files={"lib/x86_64/libx.so": b"x"})
    assert main(["--install", str(apk)], env=box.env) == 0
    paths = apk_starter.paths.Paths.from_env(box.env)
    installed = paths.apk(PKG)
    lib = paths.data(PKG) / f"{PKG}.apk_" / "lib" / "libx.so"
    real = dexopt.launch_profile
    tampered = []

    def launch_profile(paths_arg, location):
        result = real(paths_arg, location)
        if not tampered:
            tampered.append(True)
            if damage == "lib":
                lib.unlink()
            else:
                old = installed.stat()
                updated = make_apk(box.tmp / "updated.apk", manifest=axml_manifest(),
                                   files={"lib/x86_64/libx.so": b"changed"})
                installed.write_bytes(updated.read_bytes())
                os.utime(installed, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
        return result
    monkeypatch.setattr(dexopt, "launch_profile", launch_profile)
    assert main([PKG], env=box.env) == 0
    assert tampered and json.loads(box.record.read_text())["skip_natives"] is None


@pytest.mark.parametrize("columns", [0, -1])
@pytest.mark.parametrize("env_columns", ["", "0"])
def test_terminal_columns_falls_back_to_80_for_non_positive_terminal(monkeypatch, columns, env_columns):
    import apk_starter.cli as cli
    monkeypatch.setenv("COLUMNS", env_columns)
    monkeypatch.setattr(sys, "__stdout__", types.SimpleNamespace(fileno=lambda: 1))
    monkeypatch.setattr(cli.os, "get_terminal_size", lambda _fd: os.terminal_size((columns, 24)))
    assert cli._terminal_columns() == 80
    assert cli._parser().format_help()


def test_normal_start_has_no_agent(box):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main([PKG], env=box.env) == 0
    assert not any(x.startswith("-agentpath") for x in json.loads(box.record.read_text())["argv"])


def test_remembered_debug_applies_to_every_start_of_the_app(box, monkeypatch):
    """«Debug» ticked in the window: also a start from the menu entry (`apk-starter PACKAGE`) is recorded."""
    from apk_starter import cli
    from apk_starter.paths import Paths
    from apk_starter.settings import Settings, save_settings
    assert main(["--install", str(box.apk)], env=box.env) == 0
    save_settings(Paths.from_env(box.env).settings(), Settings().with_app(PKG, debug=True))
    seen = []
    monkeypatch.setattr(cli.diag, "record_restarting", lambda paths, cmd, env, out, pkg, shots: seen.append((out, shots)) or 0)
    assert main([PKG], env=box.env) == 0
    assert [x[1] for x in seen] == [False] and not list((box.data / "logs").glob("*.log"))     # a recording folder instead of a log
    save_settings(Paths.from_env(box.env).settings(), Settings().with_app(PKG, debug=True, debug_full=True))
    packed = []
    monkeypatch.setattr(cli.diag, "pack", lambda paths, path, full=False: packed.append(full))
    assert main([PKG], env=box.env) == 0
    assert packed == [True] and [x[1] for x in seen] == [False, True]          # «Debug full» wins, only it takes images


def _unpacked(box, archive: Path) -> Path:
    """A Debug recording is packed when the app has ended: its folder, unpacked for the test."""
    out = box.tmp / "unpacked"
    with tarfile.open(archive) as t:
        t.extractall(out, filter="data")
    return out / archive.name.removesuffix(".tar.gz").removesuffix("-FULL")


def test_debug_level_records_a_folder_for_atl_doctor(box):
    pytest.importorskip("atl_doctor")
    make_apk(box.apk, manifest=axml_manifest(), files={"classes.dex": DEX})     # atl-doctor reads the code
    prefix = Path(box.env["APK_STARTER_PREFIX"])
    (prefix / "bin").mkdir()
    (prefix / "bin/android-translation-layer").symlink_to(FAKE)
    assert main(["--debug", str(box.apk)], env={**box.env, "FAKE_ATL_MODE": "exit:3"}) == 3
    rec = json.loads(box.record.read_text())
    assert rec["log_tags"] == "*:v [bionic_linker]:i" and rec["data_dir"] == str(box.data / "data" / PKG)
    assert rec["argv"][0] == str(box.data / "apps" / f"{PKG}.apk")
    folder = _unpacked(box, next((box.data / "logs").glob(f"{PKG}-*.tar.gz")))
    m = json.loads((folder / "manifest.json").read_text())
    assert m["exit_status"] == 3 and m["package"] == PKG and "fake atl output" in (folder / "atl.log").read_text()
    assert "stage: cleaned" in (folder / "SANITIZED.txt").read_text()     # «Debug»: cleaned, and it says so
    assert main(["--debug=" + str(box.tmp / "own"), str(box.apk)], env=box.env) == 0
    assert (box.tmp / "own/manifest.json").is_file()


def test_debug_full_archive_is_named_full_and_not_cleaned(box):
    pytest.importorskip("atl_doctor")
    make_apk(box.apk, manifest=axml_manifest(), files={"classes.dex": DEX})
    prefix = Path(box.env["APK_STARTER_PREFIX"])
    (prefix / "bin").mkdir()
    (prefix / "bin/android-translation-layer").symlink_to(FAKE)
    assert main(["--debug-full", str(box.apk)], env=box.env) == 0
    archives = list((box.data / "logs").iterdir())
    assert len(archives) == 1 and re.fullmatch(rf"{re.escape(PKG)}-\d{{8}}-\d{{6}}-FULL\.tar\.gz", archives[0].name)
    folder = _unpacked(box, archives[0])                          # the folder inside has the name without -FULL
    assert folder.name == archives[0].name.removesuffix("-FULL.tar.gz") and (folder / "manifest.json").is_file()
    assert "stage: full" in (folder / "SANITIZED.txt").read_text()


def test_failed_pack_leaves_the_folder_and_says_so(box, monkeypatch, capsys):
    pytest.importorskip("atl_doctor")
    make_apk(box.apk, manifest=axml_manifest(), files={"classes.dex": DEX})
    prefix = Path(box.env["APK_STARTER_PREFIX"])
    (prefix / "bin").mkdir()
    (prefix / "bin/android-translation-layer").symlink_to(FAKE)
    real = subprocess.run
    monkeypatch.setattr(diag.subprocess, "run", lambda cmd, **kw: real(
        [sys.executable, "-c", "import sys; print('no space left', file=sys.stderr); sys.exit(4)"], **kw))
    assert main(["--debug", str(box.apk)], env=box.env) == 0
    folders = list((box.data / "logs").iterdir())
    assert len(folders) == 1 and folders[0].is_dir() and (folders[0] / "manifest.json").is_file()
    assert f"the recording stays in {folders[0]}: no space left" in capsys.readouterr().err


def test_diag_usage_errors_and_no_report_option(box):
    assert main(["--log", str(box.apk)], env=box.env) == 2          # the option is gone
    assert main(["--debug=", str(box.apk)], env=box.env) == 2
    assert main(["--report"], env=box.env) == 2          # reports come from atl-doctor itself


@pytest.mark.parametrize("level", ["--debug", "--debug-full"])
def test_debug_asks_for_a_view_tree_while_the_app_runs(box, monkeypatch, level):
    pytest.importorskip("atl_doctor")
    make_apk(box.apk, manifest=axml_manifest(), files={"classes.dex": DEX})
    prefix = Path(box.env["APK_STARTER_PREFIX"])
    (prefix / "bin").mkdir()
    (prefix / "bin/android-translation-layer").symlink_to(FAKE)
    import zipfile
    from atl_doctor.env import lib_dir
    jars = lib_dir(prefix) / "java/dex/android_translation_layer"
    jars.mkdir(parents=True)
    with zipfile.ZipFile(jars / "api-impl.jar", "w") as z:      # ATL with ATLViewDump
        z.writestr("classes.dex", b"Landroid/atl/ATLViewDump;")
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", box.info)
    from apk_starter import diag
    monkeypatch.setattr(diag, "TREE_AFTER_S", 0.3)
    assert main([level, str(box.apk)], env={**box.env, "FAKE_ATL_MODE": "viewdump:2"}) == 0
    folder = _unpacked(box, next((box.data / "logs").glob(f"{PKG}-*.tar.gz")))
    assert [l.split("\t")[3] for l in (folder / "marks.tsv").read_text().splitlines()] == ["start", "running"]
    assert (folder / "trees/01-running.xml").is_file()                        # the tree is recorded at both levels
    if level == "--debug-full":
        assert (folder / "shots/01-running.png").read_bytes() == b"png"       # the window image ATL wrote; no portal
    else:                                                                      # «Debug»: no image made, none packed
        assert not (folder / "shots").exists() and not list(folder.rglob("*.png"))
        assert "screenshots: omitted" in (folder / "SANITIZED.txt").read_text()


def test_install_keeps_target_sdk_and_start_notes_the_time(box):
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert json.loads(paths.meta(PKG).read_text())["target_sdk"] == 34
    assert not paths.started(PKG).exists()
    assert main([PKG], env=box.env) == 0
    assert paths.started(PKG).is_file()
    assert main(["--remove", PKG], env=box.env) == 0
    assert not paths.started(PKG).exists()


def test_install_offers_the_app_for_its_links(box):
    view = {"actions": ["android.intent.action.VIEW"],
            "categories": ["android.intent.category.DEFAULT", "android.intent.category.BROWSABLE"]}
    apk = make_apk(box.tmp / "links.apk", manifest=axml_manifest(activities=[[
        dict(view, data=[{"scheme": "demo"}]),
        dict(view, data=[{"scheme": "https", "host": "www.example.net"}]),
        dict(view, autoVerify=True, data=[{"scheme": "https", "host": "example.com"}])]]))
    assert main(["--install", str(apk)], env=box.env) == 0
    assert box.links[PKG] == ["x-scheme-handler/demo", "x-scheme-handler/https"]
    web = make_apk(box.tmp / "web.apk", manifest=axml_manifest(activities=[[
        dict(view, data=[{"scheme": "http"}, {"scheme": "https"}, {"host": "www.example.net"}])]]))
    assert main(["--install", str(web)], env=box.env) == 0
    assert box.links[PKG] == ["x-scheme-handler/http", "x-scheme-handler/https"]
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert box.links[PKG] == []


def test_uri_goes_to_atl(box):
    assert main(["--uri", "demo://open?x=1&y=2", str(box.apk)], env=box.env) == 0
    assert "--uri=demo://open?x=1&y=2" in json.loads(box.record.read_text())["argv"]


def test_menu_entry_without_link_starts_the_app(box):
    """Exec "--uri %u PKG" without a link: the desktop removes %u, the package arrives as the value of --uri."""
    assert main(["--uri", str(box.apk)], env=box.env) == 0
    assert not any(a.startswith("--uri") for a in json.loads(box.record.read_text())["argv"])


def test_empty_uri_from_the_menu_starts_the_app(box):
    assert main(["--uri", "", str(box.apk)], env=box.env) == 0
    assert not any(a.startswith("--uri") for a in json.loads(box.record.read_text())["argv"])


OLD_ENTRY = """[Desktop Entry]
Type=Application
Name=Mein Demo
Exec=flatpak run --command=apk-starter io.github.Jimbambuli.ApkStarter org.example.demo
Icon=/x/io.github.Jimbambuli.ApkStarter.org.example.demo.png
Terminal=false
Categories=Utility;
StartupWMClass=io.github.Jimbambuli.ApkStarter.org.example.demo
X-ApkStarter-Package=org.example.demo
"""


def _links_apk(box):
    view = {"actions": ["android.intent.action.VIEW"],
            "categories": ["android.intent.category.DEFAULT", "android.intent.category.BROWSABLE"]}
    return make_apk(box.tmp / "links.apk", manifest=axml_manifest(activities=[[dict(view, data=[{"scheme": "demo"}])]]))


def test_starter_update_never_makes_portal_entries_again(box):
    """Flatpak: an entry from an older starter (no MimeType, an old icon) stays as it is: making it again would be
    a portal dialog per app. Its Exec starts the app with this starter too."""
    from apk_starter.cli import refresh_menu_entries
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    paths = apk_starter.paths.Paths.from_env(box.env)
    paths.icon(PKG).unlink(missing_ok=True)
    assert refresh_menu_entries(paths, "de") == []
    assert box.calls == []
    assert main([PKG], env=box.env) == 0                 # OLD_ENTRY's Exec: apk-starter <package>


def _native_box(box, monkeypatch):
    """A native build / AppImage: the starter writes its entries itself (no portal, no dialog)."""
    monkeypatch.setenv("APK_STARTER_MENU_DIR", str(box.tmp / "applications"))
    for k in ("XDG_DATA_HOME", "APK_STARTER_PREFIX"):
        monkeypatch.setenv(k, box.env[k])
    box.fake.native_entry = real_native_entry


def test_native_starter_update_renews_entries_without_new_fields(box, monkeypatch):
    """Native/AppImage: an entry from an older starter lacks MimeType: it is written again, with the user's name."""
    from apk_starter.cli import refresh_menu_entries
    _native_box(box, monkeypatch)
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    entries = {PKG: OLD_ENTRY}
    box.fake.launcher_entry = entries.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert refresh_menu_entries(paths, "de") == [PKG]
    assert box.calls == [("install", PKG, "Mein Demo", box.calls[0][3])] and box.calls[0][3]
    assert box.links[PKG] == ["x-scheme-handler/demo"]
    box.calls.clear()
    assert refresh_menu_entries(paths, "de") == []      # once per starter build
    assert box.calls == []


def test_native_starter_update_leaves_current_and_removed_entries(box, monkeypatch):
    from apk_starter.cli import refresh_menu_entries
    _native_box(box, monkeypatch)
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    paths = apk_starter.paths.Paths.from_env(box.env)
    box.calls.clear()
    current = real_native_entry(PKG, "Mein Name", ["x-scheme-handler/demo"])     # the user's Name is kept
    box.fake.launcher_entry = {PKG: current}.get
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert refresh_menu_entries(paths, "de") == []
    box.fake.launcher_entry = {}.get                     # the user removed the entry: not made again
    box.info.write_text("[Instance]\napp-commit=cccc\n")
    assert refresh_menu_entries(paths, "de") == []
    assert box.calls == []


def test_window_after_update_asks_no_portal_dialog(box):
    from apk_starter.cli import prepare_all
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert prepare_all(apk_starter.paths.Paths.from_env(box.env), box.env, lambda _m: None) == []
    assert box.calls == []


def test_native_window_after_update_renews_menu_entries(box, monkeypatch):
    from apk_starter.cli import prepare_all
    _native_box(box, monkeypatch)
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    prepare_all(apk_starter.paths.Paths.from_env(box.env), box.env, lambda _m: None)
    assert [c[:3] for c in box.calls] == [("install", PKG, "Mein Demo")]


def test_native_entry_of_a_moved_appimage_is_written_again(box, monkeypatch):
    """An AppImage under a new file name: the entries' Exec would start a file that is gone."""
    from apk_starter.cli import refresh_menu_entries
    _native_box(box, monkeypatch)
    monkeypatch.setenv("APK_STARTER_PROGRAM", "/home/u/APK_Starter-0.9.3.AppImage")
    assert main(["--install", str(box.apk)], env=box.env) == 0
    paths = apk_starter.paths.Paths.from_env(box.env)
    box.fake.launcher_entry = {PKG: real_native_entry(PKG, "Demo")}.get
    monkeypatch.setenv("APK_STARTER_PROGRAM", "/home/u/APK_Starter-0.9.4.AppImage")
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert refresh_menu_entries(paths, None) == [PKG]
    assert [c[:3] for c in box.calls] == [("install", PKG, "Demo")]


def test_app_update_keeps_the_portal_entry(box):
    """Installing an update of an app with a menu entry asks no portal dialog again (Android keeps the icon)."""
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert [c[0] for c in box.calls] == ["install"]
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    box.calls.clear()
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert box.calls == []


def test_window_rebuild_names_the_apps_it_works_on_and_always_ends(box, monkeypatch):
    """The window shows a spinner per app: every state reaches {} at the end."""
    from apk_starter.cli import prepare_all
    _native_box(box, monkeypatch)
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    seen = []
    problems = prepare_all(apk_starter.paths.Paths.from_env(box.env), box.env, lambda _m: None, seen.append)
    assert seen == [{PKG: "Preparing…"}, {PKG: "Updating the menu entry…"},
                    {PKG: "Preparing…"}, {}] and problems == []


def test_window_rebuild_failure_is_reported_per_app_and_ends(box):
    from apk_starter.cli import prepare_all
    assert main(["--install", str(box.apk)], env=box.env) == 0
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    box.env["FAKE_ART_FAIL"] = "dex2oat"
    seen = []
    problems = prepare_all(apk_starter.paths.Paths.from_env(box.env), box.env, lambda _m: None, seen.append)
    assert seen[-1] == {} and len(problems) == 1 and problems[0][0] is None


def test_menu_entry_kept_old_is_a_problem_of_that_app(box, monkeypatch):
    from apk_starter.cli import prepare_all
    _native_box(box, monkeypatch)
    assert main(["--install", str(_links_apk(box))], env=box.env) == 0
    box.fake.launcher_entry = {PKG: OLD_ENTRY}.get
    def refused(*_a, **_k):
        raise StarterError("menu entry not created (cancelled)")
    box.fake.install_launcher = refused
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    problems = prepare_all(apk_starter.paths.Paths.from_env(box.env), box.env, lambda _m: None, lambda _w: None)
    assert [p for p, _ in problems] == [PKG]


def test_update_with_another_signer_is_refused_like_android(box, capsys):
    """INSTALL_FAILED_UPDATE_INCOMPATIBLE: e.g. Google Play services from Aurora over microG."""
    from apkgen import fake_cert, sign_block
    a = sign_block(make_apk(box.tmp / "a.apk", manifest=axml_manifest(version_name="1.0")), fake_cert("microG"))
    b = sign_block(make_apk(box.tmp / "b.apk", manifest=axml_manifest(version_name="2.0")), fake_cert("Google"))
    assert main(["--install", str(a)], env=box.env) == 0
    before = (box.data / "apps" / f"{PKG}.apk").read_bytes()
    capsys.readouterr()
    assert main(["--install", str(b)], env=box.env) == 1
    assert "Different signature – not installed" in capsys.readouterr().err
    assert (box.data / "apps" / f"{PKG}.apk").read_bytes() == before
    same = sign_block(make_apk(box.tmp / "c.apk", manifest=axml_manifest(version_name="3.0")), fake_cert("microG"))
    assert main(["--install", str(same)], env=box.env) == 0


def test_starter_update_finds_the_icon_an_older_one_missed(box):
    """Apps from an app store had no icon (bitmaps in the density part): the update finds it; the portal entry
    stays (no dialog), the window and an entry made again use it."""
    from test_apkinfo import _split_app, _res
    from apkgen import Res, png_bytes
    from apk_starter.portal import desktop_entry
    from apk_starter.cli import refresh_menu_entries
    base, part, _ids = _split_app(box.tmp, _res({"anydpi-v26": "res/c.xml"}), {"res/c.xml": b"<x/>"},
                                  _res({"xxhdpi": "res/ic.png"}), {"res/ic.png": png_bytes(144, 144)})
    assert main(["--install", str(base), str(part)], env=box.env) == 0
    paths = apk_starter.paths.Paths.from_env(box.env)
    paths.icon(PKG).unlink()                            # as an older starter left it
    box.fake.launcher_entry = {PKG: desktop_entry(PKG, "Demo")}.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert refresh_menu_entries(paths, None) == []
    assert box.calls == [] and paths.icon(PKG).read_bytes() == png_bytes(144, 144)


def _old_svg_icon_app(box):
    """An app installed by a starter before the PNG fix: SVG data under the .png name, no icon_version."""
    from test_apkinfo import _split_app, _res
    from apkgen import png_bytes
    from apk_starter.portal import desktop_entry
    base, part, _ids = _split_app(box.tmp, _res({"anydpi-v26": "res/c.xml"}), {"res/c.xml": b"<x/>"},
                                  _res({"xxhdpi": "res/ic.png"}), {"res/ic.png": png_bytes(144, 144)})
    assert main(["--install", str(base), str(part)], env=box.env) == 0
    paths = apk_starter.paths.Paths.from_env(box.env)
    paths.icon(PKG).write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    meta = json.loads(paths.meta(PKG).read_text())
    meta.pop("icon_version")
    paths.meta(PKG).write_text(json.dumps(meta))
    box.fake.launcher_entry = {PKG: desktop_entry(PKG, "Demo")}.get
    box.calls.clear()
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    return paths, png_bytes(144, 144)


def test_starter_update_draws_an_old_svg_icon_again_without_a_dialog(box):
    from apk_starter.cli import refresh_menu_entries, ICON_VERSION
    paths, png = _old_svg_icon_app(box)
    assert refresh_menu_entries(paths, None) == []      # no portal dialog in bulk
    assert box.calls == []
    assert paths.icon(PKG).read_bytes() == png
    assert json.loads(paths.meta(PKG).read_text())["icon_version"] == ICON_VERSION


def test_adding_the_menu_entry_draws_a_stale_icon_again(box):
    from apk_starter.cli import add_menu_entry
    paths, png = _old_svg_icon_app(box)                 # SVG under the .png name, never refreshed
    assert add_menu_entry(paths, PKG, None) is True
    assert box.calls[-1][0] == "install" and box.calls[-1][3] == png == paths.icon(PKG).read_bytes()


def test_stale_icon_without_a_replacement_is_removed(box, monkeypatch):
    from apk_starter.cli import refresh_stored_icon
    paths, _png = _old_svg_icon_app(box)
    meta = json.loads(paths.meta(PKG).read_text())
    assert refresh_stored_icon(paths, PKG, meta, lambda: b"<svg/>") == b""     # SVG is no replacement
    assert not paths.icon(PKG).exists()


def test_install_never_stores_svg_under_the_png_name(box, monkeypatch):
    from test_apkinfo import _split_app, _res
    monkeypatch.setattr("apk_starter.icons.png_from_svg", lambda svg: None)   # no GdkPixbuf: the icon is an SVG
    base, part, _ids = _split_app(box.tmp, _res({"anydpi-v26": "res/c.xml"}), {"res/c.xml": b"<x/>"},
                                  _res({}), {})
    main(["--install", str(base), str(part)], env=box.env)
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert not paths.icon(PKG).exists() or paths.icon(PKG).read_bytes().startswith(b"\x89PNG")


def test_menu_entry_offers_the_app_for_files_it_takes_shared(box):
    """Desktop -> app: «Open with» for the types of its SEND filters; ATL hands the file over as ACTION_SEND."""
    send = {"actions": ["android.intent.action.SEND"], "categories": ["android.intent.category.DEFAULT"],
            "data": [{"mimeType": "image/*"}, {"mimeType": "*/*"}]}
    view = {"actions": ["android.intent.action.VIEW"],
            "categories": ["android.intent.category.DEFAULT", "android.intent.category.BROWSABLE"],
            "data": [{"scheme": "demo"}]}
    apk = make_apk(box.tmp / "share.apk", manifest=axml_manifest(activities=[[send, view]]))
    assert main(["--install", str(apk)], env=box.env) == 0
    assert box.links[PKG] == ["x-scheme-handler/demo", "image/*"]
    # for ATL's share sheet: every type, */* included (Android offers such an app for anything)
    meta = json.loads((box.data / "apps" / f"{PKG}.json").read_text())
    assert meta["share_types"] == ["image/*", "*/*"]


def test_start_ends_soon_after_the_app_even_when_the_background_compile_is_still_running(box, monkeypatch):
    import apk_starter.cli as cli
    monkeypatch.setattr(cli, "COMPILE_GRACE_S", 0.2)
    monkeypatch.setattr(cli, "_compile_later", lambda paths, env, locations, **kw: time.sleep(5))
    began = time.monotonic()
    assert main(["--size", "800x600", str(box.apk)], env=box.env) == 0
    assert time.monotonic() - began < 3


def test_start_marks_its_app_as_first_while_it_prepares(box, monkeypatch):
    """The app being started pauses every other compile from before the runtime check until its own code and
    libraries are there; the background FULL compile afterwards is not part of that."""
    from apk_starter import dexopt
    import apk_starter.cli as cli
    paths = apk_starter.paths.Paths.from_env(box.env)
    seen = {}
    real_runtime, real_compile = dexopt.ensure_runtime, dexopt.compile_app

    def runtime(*a, **k):
        seen["runtime"] = dexopt.urgent_active(paths)
        return real_runtime(*a, **k)

    def compile_app(p, e, loc, flt, idle=False, is_urgent=False):
        seen[flt] = (dexopt.urgent_active(paths), is_urgent, idle)
        return real_compile(p, e, loc, flt, idle=idle, is_urgent=is_urgent)
    monkeypatch.setattr(dexopt, "ensure_runtime", runtime)
    monkeypatch.setattr(dexopt, "compile_app", compile_app)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen.clear()
    dexopt._state_file(paths, str(paths.apk(PKG))).unlink()         # its code is not current: the start makes it
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 0.0)
    assert main([PKG], env={**box.env, "FAKE_ATL_MODE": "sleep:1"}) == 0
    assert seen["runtime"] is True
    assert seen[dexopt.QUICK] == (True, True, False)
    assert dexopt.FULL not in seen                                  # no FULL compile while the app runs
    assert not dexopt.urgent_active(paths)


def test_opening_an_apk_with_launch_options_compiles_quick_without_a_background_full(box, monkeypatch):
    """Explicit launch (--size etc.) on an APK file: QUICK for the start; no FULL compile while the app runs."""
    from apk_starter import dexopt
    paths = apk_starter.paths.Paths.from_env(box.env)
    calls = []
    real = dexopt.compile_app

    def compile_app(p, e, loc, flt, idle=False, is_urgent=False):
        calls.append((flt, idle, dexopt.urgent_active(paths)))
        return real(p, e, loc, flt, idle=idle, is_urgent=is_urgent)
    monkeypatch.setattr(dexopt, "compile_app", compile_app)
    import apk_starter.cli as cli
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 0.0)
    assert main(["--size", "800x600", str(box.apk)], env={**box.env, "FAKE_ATL_MODE": "sleep:1"}) == 0
    assert calls == [(dexopt.QUICK, False, True)]
    assert dexopt.app_filter(paths, str(paths.apk(PKG))) == dexopt.QUICK


def test_background_full_compile_is_cancelled_when_the_app_ends_first(box, monkeypatch):
    from apk_starter import dexopt
    import apk_starter.cli as cli
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    dexopt._state_file(paths, str(paths.apk(PKG))).unlink()
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 5.0)
    n = len(box.art())
    began = time.monotonic()
    assert main([PKG], env=box.env) == 0                         # fake ATL ends at once
    assert time.monotonic() - began < 3
    assert [_flt(c) for c in box.art()[n:]] == ["verify"]         # FULL never started


def test_start_prepares_stale_microg_packages_for_an_app_that_uses_gms(box):
    """ATL loads the installed microG APKs into an app that uses Play Services; stale odex would be speed-compiled
    by ART there. A game without GMS does not pay for this."""
    from apk_starter.paths import Paths
    apk = make_apk(box.tmp / "gms.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    assert main(["--install", str(apk)], env=box.env) == 0
    apps = Paths.from_env(box.env).apps_dir()
    make_apk(apps / "com.android.vending.apk", manifest=axml_manifest(package="com.android.vending"))
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat"]
    vending = [c for c in calls if _dex(c).endswith("com.android.vending.apk")]
    assert len(vending) == 1 and _flt(vending[0]) == "verify"


def test_start_skips_microg_packages_for_an_app_without_gms(box):
    from apk_starter.paths import Paths
    assert main(["--install", str(box.apk)], env=box.env) == 0
    apps = Paths.from_env(box.env).apps_dir()
    make_apk(apps / "com.android.vending.apk", manifest=axml_manifest(package="com.android.vending"))
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    assert all(not _dex(c).endswith("com.android.vending.apk") for c in box.art()[n:])


def test_large_app_does_not_start_a_background_full_compile(box, monkeypatch):
    from apk_starter import dexopt
    import apk_starter.cli as cli
    paths = apk_starter.paths.Paths.from_env(box.env)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    dexopt._state_file(paths, str(paths.apk(PKG))).unlink()       # the start makes QUICK code
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 0.0)
    n = len(box.art())
    assert main([PKG], env={**box.env, "FAKE_ATL_MODE": "sleep:0.5"}) == 0
    assert [_flt(c) for c in box.art()[n:]] == ["verify"]         # no FULL afterwards


def test_installing_a_large_app_uses_quick_instead_of_full(box, monkeypatch):
    from apk_starter import dexopt
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    app_calls = [c for c in box.art() if c["prog"] == "dex2oat" and _dex(c).endswith(f"{PKG}.apk")]
    assert [_flt(c) for c in app_calls] == ["verify"]


def test_start_does_not_compile_other_stale_apps_in_the_background(box, monkeypatch):
    from apk_starter import dexopt
    import apk_starter.cli as cli
    paths = apk_starter.paths.Paths.from_env(box.env)
    other_pkg = "org.example.other"
    other = make_apk(box.tmp / "other.apk", manifest=axml_manifest(package=other_pkg))
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main(["--install", str(other)], env=box.env) == 0
    # the other app has no current code: it is stale, but starting demo must not compile it
    dexopt._state_file(paths, str(paths.apk(other_pkg))).unlink()
    monkeypatch.setattr(cli, "BACKGROUND_COMPILE_DELAY_S", 0.0)
    n = len(box.art())
    assert main([PKG], env={**box.env, "FAKE_ATL_MODE": "sleep:0.5"}) == 0
    assert all(str(paths.apk(other_pkg)) not in _dex(c) for c in box.art()[n:])


def test_crash_from_the_menu_entry_is_said_in_a_window(box, monkeypatch):
    """Started from the menu entry, nobody sees the exit code: a crash is said in a small window, as the starter's
    window does for the apps it starts (it sets APK_STARTER_FROM_WINDOW and says it itself)."""
    from apk_starter import install_request
    said = []
    monkeypatch.setattr(install_request, "_dialog", lambda env, heading, body, buttons: said.append((heading, body)))
    assert main(["--install", str(box.apk)], env=box.env) == 0
    env = {**box.env, "FAKE_ATL_MODE": "exit:10"}
    assert main([PKG], env=env) == 10
    assert len(said) == 1 and "Demo" in said[0][0] and "10" in said[0][1]
    assert main([PKG], env={**env, "APK_STARTER_FROM_WINDOW": "1"}) == 10
    assert main([PKG], env={**box.env, "FAKE_ATL_MODE": "exit:0"}) == 0
    assert len(said) == 1


def test_installing_a_large_app_with_baseline_profile_uses_speed_profile(box, monkeypatch):
    from apk_starter import dexopt
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    apk = make_apk(box.tmp / "profile.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": _prof_size(20 * KIB, b"baseline")})
    assert main(["--install", str(apk)], env=box.env) == 0
    app_calls = [c for c in box.art() if c["prog"] == "dex2oat" and _dex(c).endswith(f"{PKG}.apk")]
    assert [_flt(c) for c in app_calls] == ["speed-profile"]
    assert app_calls[0]["profile_exists"]


def test_start_learns_a_runtime_profile_and_compiles_it_idle_after_exit(box, monkeypatch, capsys):
    import hashlib
    from apk_starter.paths import Paths
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    learned = _prof_size(40 * KIB, b"baseline+used")
    apk = make_apk(box.tmp / "profile.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    assert main(["--install", str(apk)], env=box.env) == 0
    capsys.readouterr()
    paths = Paths.from_env(box.env)
    loc = str(paths.apk(PKG))
    rp = dexopt.runtime_profile_path(paths, loc)
    assert main([PKG], env=box.env) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_path"] == str(rp)
    argv = rec["argv"]
    assert "-Xjitsaveprofilinginfo" in argv and "-Xps-min-save-period-ms:15000" in argv
    assert argv[argv.index("-Xjitsaveprofilinginfo") - 1] == "-X"
    assert rp.read_bytes() == baseline
    assert "Preparing" not in capsys.readouterr().err      # seeded baseline, nothing learned: no recompile
    # ProfileSaver records what the session used: the next start leaves a changed profile, compiled after exit
    rp.write_bytes(learned)
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat"]
    assert len(calls) == 1
    assert "--compiler-filter=speed-profile" in calls[0]["args"]
    assert calls[0]["sched_idle"] and calls[0]["profile_sha256"] == hashlib.sha256(learned).hexdigest()
    assert not dexopt.profile_stale(paths, loc)
    assert "Preparing apps for this computer" in capsys.readouterr().err
    # an app without a baseline profile gets no profile path and no ProfileSaver arguments
    plain = make_apk(box.tmp / "plain.apk", manifest=axml_manifest(package="org.example.plain"))
    assert main(["--size", "800x600", str(plain)], env=box.env) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_path"] is None and "-Xjitsaveprofilinginfo" not in rec["argv"]


def test_window_rebuild_prepares_a_stale_large_profile_app_in_the_background(box, monkeypatch):
    from apk_starter import dexopt
    from apk_starter.cli import prepare_all
    from apk_starter.paths import Paths
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    apk = make_apk(box.tmp / "profile.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": _prof_size(20 * KIB, b"baseline")})
    assert main(["--install", str(apk)], env=box.env) == 0
    box.info.write_text("[Instance]\napp-commit=bbbb\n")
    n = len(box.art())
    prepare_all(Paths.from_env(box.env), box.env, lambda _t: None)
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat" and _dex(c).endswith(f"{PKG}.apk")]
    assert [_flt(c) for c in calls] == ["speed-profile"]
    assert calls[0]["sched_idle"] and calls[0]["profile_exists"]
    assert dexopt.app_filter(Paths.from_env(box.env), str(Paths.from_env(box.env).apk(PKG))) == "speed-profile"


def test_management_window_and_compile_later_respect_profile_learning_policy(box, monkeypatch):
    from apk_starter import dexopt
    from apk_starter.cli import _compile_later, prepare_all
    from apk_starter.paths import Paths
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    apk = make_apk(box.tmp / "profile.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    assert main(["--install", str(apk)], env=box.env) == 0
    paths = Paths.from_env(box.env)
    loc = str(paths.apk(PKG))
    rp = dexopt.runtime_profile_path(paths, loc)
    assert dexopt.app_filter(paths, loc) == "speed-profile"
    # tiny runtime growth: stale content, but neither stale_installed nor _compile_later/window may compile it
    rp.write_bytes(_prof_size(20 * KIB + 8 * KIB, b"small-change"))
    assert dexopt.profile_stale(paths, loc) and not dexopt.profile_learning_due(paths, loc)
    assert dexopt.stale_installed(paths) == []
    n = len(box.art())
    _compile_later(paths, box.env, [loc])
    prepare_all(paths, box.env, lambda _t: None)
    assert [c for c in box.art()[n:] if c["prog"] == "dex2oat"] == []
    # meaningful growth: both the window preparation and explicit background compile run speed-profile
    rp.write_bytes(_prof_size(40 * KIB, b"meaningful"))
    assert dexopt.stale_installed(paths) == [loc]
    prepare_all(paths, box.env, lambda _t: None)
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat" and _dex(c).endswith(f"{PKG}.apk")]
    assert [_flt(c) for c in calls] == ["speed-profile"] and calls[0]["sched_idle"]
    assert dexopt.compiled_profile_path(paths, loc).is_file()
    # after the compile small rewrites are throttled again
    rp.write_bytes(_prof_size(40 * KIB + 2 * KIB, b"after-compile"))
    assert dexopt.profile_stale(paths, loc) and not dexopt.profile_learning_due(paths, loc)
    m = len(box.art())
    _compile_later(paths, box.env, [loc])
    assert [c for c in box.art()[m:] if c["prog"] == "dex2oat"] == []


def _install_microg_gms(box, baseline=None):
    from apk_starter.paths import Paths
    paths = Paths.from_env(box.env)
    apps = paths.apps_dir()
    apps.mkdir(parents=True, exist_ok=True)
    files = {"assets/dexopt/baseline.prof": baseline} if baseline is not None else None
    gms = make_apk(apps / "com.google.android.gms.apk",
                   manifest=axml_manifest(package="com.google.android.gms"), files=files)
    return paths, gms


def test_start_seeds_microg_profile_and_enables_profile_saver_without_primary_profile(box):
    """A game/app with GMS and no baseline of its own still gets ProfileSaver arguments for the microG profile,
    and the GMS runtime profile is seeded atomically from its embedded baseline before ATL loads it."""
    from apk_starter.paths import Paths
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    paths, _gms = _install_microg_gms(box, baseline)
    apk = make_apk(box.tmp / "gmsapp.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    assert main(["--install", str(apk)], env=box.env) == 0
    profile = dexopt.profiles_dir(paths) / "com.google.android.gms.prof"
    assert not profile.exists()
    assert main([PKG], env={**box.env, "ATL_PROFILE_DIR": "/leak"}) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_path"] is None
    assert rec["profile_dir"] == str(dexopt.profiles_dir(paths))
    assert "-Xjitsaveprofilinginfo" in rec["argv"] and "-Xps-min-save-period-ms:15000" in rec["argv"]
    assert rec["argv"][rec["argv"].index("-Xjitsaveprofilinginfo") - 1] == "-X"
    assert profile.read_bytes() == baseline


def test_start_without_microg_profiles_removes_inherited_profile_dir(box):
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert main([PKG], env={**box.env, "ATL_PROFILE_DIR": "/leak"}) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_path"] is None and rec["profile_dir"] is None
    assert "-Xjitsaveprofilinginfo" not in rec["argv"]


def test_after_exit_compiles_due_microg_profile_idle(box, monkeypatch, capsys):
    import hashlib
    from apk_starter.paths import Paths
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    paths, gms = _install_microg_gms(box, baseline)
    apk = make_apk(box.tmp / "gmsapp.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    assert main(["--install", str(apk)], env=box.env) == 0
    # the service was prepared with speed-profile (as microG setup does for a large GMS APK with baseline)
    profile = dexopt.microg_profile_path(paths, "com.google.android.gms")
    assert dexopt.seed_microg_profiles(paths) == [profile]
    dexopt.compile_app(paths, box.env, str(gms), dexopt.PROFILE, idle=True)
    assert dexopt.app_filter(paths, str(gms)) == dexopt.PROFILE
    learned = _prof_size(40 * KIB, b"gms-learned")
    profile.write_bytes(learned)
    assert dexopt.profile_learning_due(paths, str(gms))
    capsys.readouterr()
    n = len(box.art())
    assert main([PKG], env=box.env) == 0
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat" and _dex(c).endswith("com.google.android.gms.apk")]
    assert len(calls) == 1
    assert "--compiler-filter=speed-profile" in calls[0]["args"]
    assert calls[0]["sched_idle"] and calls[0]["profile_sha256"] == hashlib.sha256(learned).hexdigest()
    assert next(a for a in calls[0]["args"] if a.startswith("-j")) in ("-j1", "-j2")
    assert "Preparing apps for this computer" in capsys.readouterr().err
    assert not dexopt.profile_learning_due(paths, str(gms))


def test_after_exit_microg_compile_failure_is_ignored(box, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    paths, gms = _install_microg_gms(box, baseline)
    apk = make_apk(box.tmp / "gmsapp.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    assert main(["--install", str(apk)], env=box.env) == 0
    profile = dexopt.microg_profile_path(paths, "com.google.android.gms")
    assert dexopt.seed_microg_profiles(paths) == [profile]
    dexopt.compile_app(paths, box.env, str(gms), dexopt.PROFILE, idle=True)
    profile.write_bytes(_prof_size(40 * KIB, b"gms-learned"))
    assert dexopt.profile_learning_due(paths, str(gms))
    assert main([PKG], env={**box.env, "FAKE_ART_FAIL": "dex2oat"}) == 0
    assert dexopt.profile_learning_due(paths, str(gms))      # code stays as it was; tried again later


def test_non_gms_start_exposes_only_validated_microg_profiles_with_profile_args(box):
    from apk_starter.paths import Paths
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    paths, _gms = _install_microg_gms(box, baseline)
    assert main(["--install", str(box.apk)], env=box.env) == 0
    assert dexopt.seed_microg_profiles(paths)
    assert main([PKG], env={**box.env, "ATL_PROFILE_DIR": "/leak"}) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_path"] is None
    assert rec["profile_dir"] == str(dexopt.profiles_dir(paths))
    assert "-Xjitsaveprofilinginfo" in rec["argv"]
    # a corrupt profile file is never exposed, and no ProfileSaver flags are passed either
    dexopt.microg_profile_path(paths, "com.google.android.gms").write_bytes(b"corrupt")
    assert main([PKG], env={**box.env, "ATL_PROFILE_DIR": "/leak"}) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_dir"] is None and "-Xjitsaveprofilinginfo" not in rec["argv"]


def test_gms_start_seed_failure_does_not_expose_existing_microg_profiles(box, monkeypatch):
    from apk_starter.paths import Paths
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    paths, _gms = _install_microg_gms(box, baseline)
    assert dexopt.seed_microg_profiles(paths)
    apk = make_apk(box.tmp / "gmsapp.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    assert main(["--install", str(apk)], env=box.env) == 0

    def fail(_paths):
        raise OSError("boom")
    monkeypatch.setattr(dexopt, "seed_microg_profiles", fail)
    assert main([PKG], env={**box.env, "ATL_PROFILE_DIR": "/leak"}) == 0
    rec = json.loads(box.record.read_text())
    assert rec["profile_dir"] is None and "-Xjitsaveprofilinginfo" not in rec["argv"]


def test_post_exit_learning_skips_while_another_app_is_active_or_memory_is_low(box, monkeypatch, capsys):
    import apk_starter.cli as cli
    from apk_starter.paths import Paths
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    learned = _prof_size(40 * KIB, b"learned")
    apk = make_apk(box.tmp / "profile.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    assert main(["--install", str(apk)], env=box.env) == 0
    paths = Paths.from_env(box.env)
    loc = str(paths.apk(PKG))
    rp = dexopt.runtime_profile_path(paths, loc)
    rp.write_bytes(learned)
    assert dexopt.profile_learning_due(paths, loc)
    other = str(make_apk(box.tmp / "other.apk", manifest=axml_manifest(package="org.example.other")))
    n = len(box.art())
    capsys.readouterr()
    with dexopt.urgent(paths, other):
        cli._learn_profile(paths, box.env, loc)
    assert [c for c in box.art()[n:] if c["prog"] == "dex2oat"] == []
    assert dexopt.profile_learning_due(paths, loc)          # deferred to the next exit
    assert "Preparing apps" not in capsys.readouterr().err
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 50)
    cli._learn_profile(paths, box.env, loc)
    assert [c for c in box.art()[n:] if c["prog"] == "dex2oat"] == []
    assert dexopt.profile_learning_due(paths, loc)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    cli._learn_profile(paths, box.env, loc)
    calls = [c for c in box.art()[n:] if c["prog"] == "dex2oat"]
    assert len(calls) == 1 and "--compiler-filter=speed-profile" in calls[0]["args"]
    assert not dexopt.profile_learning_due(paths, loc)
