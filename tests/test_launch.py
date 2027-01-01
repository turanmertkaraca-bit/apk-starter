import os
import struct
import zlib
from pathlib import Path

import pytest

from apk_starter import dexopt
from apk_starter.apkinfo import ApkInfo
from apk_starter.errors import UsageError
from apk_starter.settings import Settings, save_settings
from apk_starter.launch import (build_command, build_env, parse_size, prepare_apk, remember_size,
                                remembered_size, sdk_for)
from apk_starter.paths import Paths
from apkgen import axml_manifest, make_apk

P = Paths(Path("/nonexistent"), Path("/nonexistent"), Path("/app"))


def _prof(raw: bytes) -> bytes:
    payload = zlib.compress(raw)
    return b"pro\x00010\x00" + bytes([1]) + struct.pack("<II", len(raw), len(payload)) + payload


def info(path=Path("/x/a.apk"), target_sdk=34):
    return ApkInfo(path, "org.example.demo", "Demo", "1.2", 7, 21, target_sdk, None)


def test_sdk_default_clamped_and_override():
    assert sdk_for(info(target_sdk=36), None) == 36
    assert sdk_for(info(target_sdk=40), None) == 36         # above ATL's maximum
    assert sdk_for(info(target_sdk=28), None) == 28
    assert sdk_for(info(target_sdk=10), None) == 21         # not below the floor
    assert sdk_for(info(target_sdk=None), None) == 36       # unknown: ATL's maximum
    m = ApkInfo(Path("/x/a.apk"), "org.example.demo", "Demo", "1.2", 7, 30, 28, None)
    assert sdk_for(m, None) == 30                           # not below the app's minSdk
    assert sdk_for(info(target_sdk=35), 34) == 34           # the override wins
    assert sdk_for(info(target_sdk=None), 35) == 35


@pytest.mark.parametrize("bad", ["1200", "0x0", "12x10", "1200x850x1", "abc"])
def test_parse_size_rejects(bad):
    with pytest.raises(UsageError):
        parse_size(bad)


def test_size_is_remembered(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", tmp_path / "p")
    assert remembered_size(p, "org.example.demo") is None
    remember_size(p, "org.example.demo", (800, 600))
    assert remembered_size(p, "org.example.demo") == (800, 600)
    (p.data("org.example.demo") / "apk-starter.json").write_text("{kaputt")
    assert remembered_size(p, "org.example.demo") is None


def test_same_package_same_data_dir_regardless_of_filename(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", tmp_path / "p")
    a = prepare_apk(p, info(path=tmp_path / "app-v1.apk"))
    b = prepare_apk(p, info(path=tmp_path / "x.apk"))
    assert a == b == p.launch_dir() / "org.example.demo.apk" and b.resolve() == (tmp_path / "x.apk").resolve()


def test_command_with_the_systems_trust_store(tmp_path):
    """AppImage: Java trusts the system's CA bundle (APK_STARTER_TRUST_STORE) through ATL's AndroidCAStore."""
    p = Paths.from_env({"HOME": str(tmp_path), "APK_STARTER_PREFIX": "/m/lib/apk-starter",
                        "APK_STARTER_TRUST_STORE": "/etc/pki/tls/certs/ca-bundle.crt"})
    cmd = build_command(p, Path("/a/x.apk"), size=(800, 600), sdk=None, atl_args=[], app_id="a.b")
    assert cmd[-4:] == ["-X", "-Djavax.net.ssl.trustStore=/etc/pki/tls/certs/ca-bundle.crt",
                        "-X", "-Djavax.net.ssl.trustStoreType=AndroidCAStore"]


def test_command_and_env(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    cmd = build_command(p, Path("/a/org.example.demo.apk"), size=(1200, 850), sdk=34, atl_args=["-X", "-verbose:jni"],
                        app_id="io.github.Jimbambuli.ApkStarter.org.example.demo")
    assert cmd == ["android-translation-layer", "/a/org.example.demo.apk", "-w", "1200", "-h", "850", "--sdk-int", "34",
                   "--gapplication-app-id", "io.github.Jimbambuli.ApkStarter.org.example.demo",
                   "-X", f"-Djavax.net.ssl.trustStore={p.prefix}/share/apk-starter/cacerts", "-X", "-verbose:jni"]
    env = build_env(p, "org.example.demo", {"LD_LIBRARY_PATH": "/x", "LANG": "de_CH.UTF-8"})
    assert env["LD_LIBRARY_PATH"] == f"{p.prefix}/lib/art:/x" and env["LANG"] == "de_CH.UTF-8"
    assert env["ANDROID_APP_DATA_DIR"] == str(p.data("org.example.demo")) and env["ATL_UGLY_ENABLE_WEBVIEW"] == "1"
    assert p.data("org.example.demo").is_dir()
    assert "ATL_SYSTEM_TITLEBAR" not in env and env["ATL_TITLEBAR"] == "atl"
    assert env["ATL_NAVIGATION_TOOLTIPS"] == "Back\nStart page of the app\nOpen pages of the app"
    program = str(p.program())                      # what an app store and «App info» hand back to the starter
    assert env["ATL_UNINSTALL_COMMAND"] == f"{program} --uninstall-request"
    assert env["ATL_APP_DETAILS_COMMAND"] == f"{program} --details"


def test_build_env_uses_preloaded_settings_and_optional_natives_hint(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    settings = Settings().with_app("org.a", titlebar="system-navigation", mouse_as_touch=True)
    env = build_env(p, "org.a", {}, settings=settings, skip_natives=True)
    assert env["ATL_TITLEBAR"] == "system-navigation" and env["ATL_MOUSE_AS_TOUCH"] == "1"
    assert env["ATL_SKIP_NATIVES_EXTRACTION"] == "1"
    assert build_env(p, "org.a", {}, settings=settings, skip_natives=False).get("ATL_SKIP_NATIVES_EXTRACTION") is None


def test_build_env_defaults_quiet_log_tags_without_overriding_the_user(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    env = build_env(p, "org.example.demo", {})
    assert env["ATL_QUIET_LOG_TAGS"] == "Billing" and "ANDROID_LOG_TAGS" not in env
    custom = build_env(p, "org.example.demo", {"ATL_QUIET_LOG_TAGS": "Billing:Foo"})
    assert custom["ATL_QUIET_LOG_TAGS"] == "Billing:Foo"
    cleared = build_env(p, "org.example.demo", {"ATL_QUIET_LOG_TAGS": ""})
    assert cleared["ATL_QUIET_LOG_TAGS"] == ""


def test_deprecated_ngl_gsk_renderer_is_mapped_to_gl(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    assert build_env(p, "org.example.demo", {"GSK_RENDERER": "ngl"})["GSK_RENDERER"] == "gl"
    assert build_env(p, "org.example.demo", {"GSK_RENDERER": "cairo"})["GSK_RENDERER"] == "cairo"
    assert "GSK_RENDERER" not in build_env(p, "org.example.demo", {})


def test_titlebar_of_the_app_reaches_atl(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    save_settings(p.settings(), Settings().with_app("org.a", titlebar="system").with_app("org.b", titlebar="system-navigation"))
    assert build_env(p, "org.a", {})["ATL_TITLEBAR"] == "system"
    assert build_env(p, "org.b", {})["ATL_TITLEBAR"] == "system-navigation"
    env = build_env(p, "org.c", {"ATL_SYSTEM_TITLEBAR": "1", "ATL_TITLEBAR": "system"})
    assert env["ATL_TITLEBAR"] == "atl" and "ATL_SYSTEM_TITLEBAR" not in env
    assert "ATL_APP_ICON" not in env
    p.icon("org.c").parent.mkdir(parents=True, exist_ok=True)
    p.icon("org.c").write_bytes(b"png")
    assert build_env(p, "org.c", {})["ATL_APP_ICON"] == str(p.icon("org.c"))


def test_mouse_as_touch_of_the_app_reaches_atl(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    save_settings(p.settings(), Settings().with_app("org.a", mouse_as_touch=True))
    assert build_env(p, "org.a", {})["ATL_MOUSE_AS_TOUCH"] == "1"
    assert "ATL_MOUSE_AS_TOUCH" not in build_env(p, "org.b", {"ATL_MOUSE_AS_TOUCH": "1"})


PKG = "org.example.demo"


def _installed_native_app(tmp_path, *, base_files=None, splits=()):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    p.apps_dir().mkdir(parents=True, exist_ok=True)
    base = make_apk(p.apk(PKG), manifest=axml_manifest(),
                    files={"lib/x86_64/liba.so": b"aaa"} if base_files is None else base_files)
    split_paths = []
    if splits:
        p.splits_dir(PKG).mkdir(parents=True, exist_ok=True)
        for name, files in splits:
            split_paths.append(make_apk(p.split_apk(PKG, name),
                                        manifest=axml_manifest(split=name), files=files))
    return p, base, split_paths


def test_valid_natives_marker_sets_skip_env(tmp_path):
    p, base, splits = _installed_native_app(
        tmp_path, splits=[("config.x86_64", {"lib/x86_64/libb.so": b"bb"})])
    assert "ATL_SKIP_NATIVES_EXTRACTION" not in build_env(p, PKG, {})
    dexopt.extract_natives(p, PKG, base, splits)
    env = build_env(p, PKG, {"ATL_SKIP_NATIVES_EXTRACTION": "0"})
    assert env["ATL_SKIP_NATIVES_EXTRACTION"] == "1"


@pytest.mark.parametrize("damage", ["missing", "corrupt", "apk", "missing_lib", "missing_split", "changed_split"])
def test_stale_or_missing_natives_marker_does_not_set_skip_env(tmp_path, damage):
    p, base, splits = _installed_native_app(
        tmp_path, splits=[("config.x86_64", {"lib/x86_64/libb.so": b"bb"})])
    marker = dexopt._natives_marker(p, PKG)
    dexopt.extract_natives(p, PKG, base, splits)
    assert build_env(p, PKG, {})["ATL_SKIP_NATIVES_EXTRACTION"] == "1"
    lib = p.data(PKG) / f"{PKG}.apk_" / "lib"
    if damage == "missing":
        marker.unlink()
    elif damage == "corrupt":
        marker.write_text("{kaputt")
    elif damage == "apk":
        old = base.stat()
        updated = make_apk(tmp_path / "updated.apk", manifest=axml_manifest(),
                           files={"lib/x86_64/liba.so": b"changed"})
        base.write_bytes(updated.read_bytes())
        os.utime(base, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    elif damage == "missing_lib":
        (lib / "liba.so").unlink()
    elif damage == "missing_split":
        splits[0].unlink()
    elif damage == "changed_split":
        old = splits[0].stat()
        updated = make_apk(tmp_path / "updated-split.apk",
                           manifest=axml_manifest(split="config.x86_64"),
                           files={"lib/x86_64/libb.so": b"new"})
        splits[0].write_bytes(updated.read_bytes())
        os.utime(splits[0], ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    env = build_env(p, PKG, {"ATL_SKIP_NATIVES_EXTRACTION": "1"})
    assert "ATL_SKIP_NATIVES_EXTRACTION" not in env
    dexopt.ensure_natives(p, PKG, base, [] if damage == "missing_split" else splits)
    assert build_env(p, PKG, {})["ATL_SKIP_NATIVES_EXTRACTION"] == "1"


def test_new_split_invalidates_base_only_natives_marker(tmp_path):
    p, base, _splits = _installed_native_app(tmp_path)
    dexopt.extract_natives(p, PKG, base, [])
    assert build_env(p, PKG, {})["ATL_SKIP_NATIVES_EXTRACTION"] == "1"
    p.splits_dir(PKG).mkdir(parents=True, exist_ok=True)
    make_apk(p.split_apk(PKG, "config.x86_64"), manifest=axml_manifest(split="config.x86_64"),
             files={"lib/x86_64/libb.so": b"bb"})
    assert "ATL_SKIP_NATIVES_EXTRACTION" not in build_env(p, PKG, {})


def test_no_native_libs_does_not_set_skip_env(tmp_path):
    p, base, _splits = _installed_native_app(tmp_path, base_files={"assets/a": b"a"})
    dexopt.extract_natives(p, PKG, base, [])
    assert dexopt.natives_ready(p, PKG, base)
    assert "ATL_SKIP_NATIVES_EXTRACTION" not in build_env(p, PKG, {})


def test_command_and_env_with_profile(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    profile = tmp_path / "cache" / "profiles" / "app.prof"
    cmd = build_command(p, Path("/a/org.example.demo.apk"), size=(1200, 850), sdk=34, atl_args=["-X", "-v"],
                        app_id="a.b", profile=profile)
    i = cmd.index("-Xjitsaveprofilinginfo")
    assert cmd[i - 1] == "-X" and "-Xps-min-save-period-ms:15000" in cmd
    assert "-Xps-min-methods-to-save:1" in cmd and "-Xps-min-classes-to-save:1" in cmd
    assert cmd[cmd.index("-Xjitsaveprofilinginfo") + 1] == "-X"
    assert cmd[-2:] == ["-X", "-v"]
    env = build_env(p, "org.example.demo", {"ATL_PROFILE_PATH": "/leak"}, profile=profile)
    assert env["ATL_PROFILE_PATH"] == str(profile)
    assert "ATL_PROFILE_PATH" not in build_env(p, "org.example.demo", {"ATL_PROFILE_PATH": "/leak"})


def test_profile_args_without_a_primary_profile(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    cmd = build_command(p, Path("/a/org.example.demo.apk"), size=(800, 600), sdk=None, atl_args=[],
                        app_id="a.b", profile=None, profile_args=True)
    assert "-Xjitsaveprofilinginfo" in cmd and "-Xps-min-save-period-ms:15000" in cmd
    plain = build_command(p, Path("/a/org.example.demo.apk"), size=(800, 600), sdk=None, atl_args=[],
                          app_id="a.b", profile=None, profile_args=False)
    assert "-Xjitsaveprofilinginfo" not in plain


def test_atl_profile_dir_env_for_microg_profiles_and_cleanup(tmp_path):
    p = Paths(tmp_path / "d", tmp_path / "c", Path("/app"))
    assert "ATL_PROFILE_DIR" not in build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"})
    p.apps_dir().mkdir(parents=True, exist_ok=True)
    gms = p.apps_dir() / "com.google.android.gms.apk"
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"),
             files={"assets/dexopt/baseline.prof": _prof(b"gms-baseline")})
    profile = dexopt.microg_profile_path(p, "com.google.android.gms")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_bytes(b"")
    assert "ATL_PROFILE_DIR" not in build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"})
    profile.write_bytes(b"profile-data")          # non-empty but not a valid ART profile: not exposed
    assert "ATL_PROFILE_DIR" not in build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"})
    profile.write_bytes(_prof(b"learned-without-identity"))
    assert "ATL_PROFILE_DIR" not in build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"})
    assert dexopt.seed_microg_profiles(p) == [profile]
    env = build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"})
    assert env["ATL_PROFILE_DIR"] == str(dexopt.profiles_dir(p))
    # an explicitly validated empty list (seeding skipped/failed) suppresses stale files as well
    assert "ATL_PROFILE_DIR" not in build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"},
                                               microg_profiles=[])
    # a primary profile alone does not set the microG directory
    profile.unlink()
    env = build_env(p, "org.example.demo", {"ATL_PROFILE_DIR": "/leak"},
                    profile=dexopt.runtime_profile_path(p, "/a/org.example.demo.apk"))
    assert "ATL_PROFILE_DIR" not in env and env["ATL_PROFILE_PATH"].endswith(".prof")
