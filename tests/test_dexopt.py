"""Ahead-of-time preparation: boot image, app code (dex2oat) and native libraries, like Android's install dexopt."""
import hashlib
import json
import os
import re
import struct
import threading
import time
import types
import zlib
from pathlib import Path

import pytest

from apk_starter import dexopt
from apk_starter.dexopt import DexoptError
from apk_starter.paths import Paths
from apkgen import axml_manifest, make_apk

FAKE = Path(__file__).with_name("fake_art.py")
PKG = "org.example.demo"
KIB = 1024


def _raw(size: int, seed: bytes = b"method") -> bytes:
    return (seed * (size // len(seed) + 1))[:size]


def _prof(raw: bytes) -> bytes:
    """A valid compressed ART v010 profile (17-byte header + zlib payload)."""
    payload = zlib.compress(raw)
    return b"pro\x00010\0" + bytes([1]) + struct.pack("<II", len(raw), len(payload)) + payload


def _prof_size(size: int, seed: bytes = b"method") -> bytes:
    return _prof(_raw(size, seed))


@pytest.fixture
def art(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for prog in ("dalvikvm", "dex2oat"):
        (bindir / prog).symlink_to(FAKE)
    info = tmp_path / "flatpak-info"
    info.write_text("[Application]\nname=x\n\n[Instance]\napp-commit=aaaa\n")
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", info)
    record = tmp_path / "art.jsonl"
    env = {"XDG_DATA_HOME": str(tmp_path / "data"), "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "APK_STARTER_PREFIX": "/app", "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_ART_RECORD": str(record)}
    paths = Paths.from_env(env)

    def calls():
        return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []
    return types.SimpleNamespace(env=env, paths=paths, calls=calls, info=info, tmp=tmp_path, record=record)


def arg(call, prefix):
    return next(a[len(prefix):] for a in call["args"] if a.startswith(prefix))


def test_cache_names_match_art():
    """Spelled exactly like ART logs them in the Flatpak (rundgang/startzeit-2026-11-01)."""
    p = Paths(Path("/d"), Path("/home/user/.var/app/X/cache"), Path("/app"))
    cache = "/home/user/.var/app/X/cache/art/x86_64/"
    assert str(dexopt.cache_file(p, dexopt.boot_image(p))) == cache + "app@lib@art@..@java@dex@art@oat@boot.art"
    assert str(dexopt.cache_file(p, dexopt.jar(p, "api-impl.jar"))) == \
        cache + "app@lib@art@..@java@dex@android_translation_layer@api-impl.jar@classes.dex"
    assert str(dexopt.cache_file(p, "/home/user/c/launch/org.jw.jwlibrary.mobile.apk")) == \
        cache + "home@user@c@launch@org.jw.jwlibrary.mobile.apk@classes.dex"
    assert dexopt.app_context(p) == "PCL[];PCL[/app/lib/art/../java/dex/android_translation_layer/api-impl.jar]"


def test_android_data_moves_the_cache(art):
    p = Paths.from_env(art.env)
    assert dexopt.dalvik_cache(p, {"ANDROID_DATA": "/x"}) == Path("/x/dalvik-cache/x86_64")


def test_aarch64_compiles_for_arm64(art, tmp_path, monkeypatch):
    """ART's names on aarch64: instruction set arm64 (also the dalvik-cache folder), the features of FromCppDefines()."""
    monkeypatch.setattr(dexopt, "_machine", lambda: "aarch64")
    assert dexopt.dalvik_cache(Paths.from_env(art.env), {"ANDROID_DATA": "/x"}) == Path("/x/dalvik-cache/arm64")
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest())
    dexopt.compile_app(art.paths, art.env, str(apk), "verify")
    call = art.calls()[-1]
    assert arg(call, "--instruction-set=") == "arm64"
    assert arg(call, "--instruction-set-features=") == "-a53,-crc,-lse,-fp16,-dotprod"


def test_runtime_key_follows_the_flatpak_commit(art):
    k1 = dexopt.runtime_key(art.paths)
    art.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert dexopt.runtime_key(art.paths) != k1


def test_runtime_key_prefers_build_info_over_the_flatpak_commit(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", art.info)
    prefix = tmp_path / "prefix"
    (prefix / "share/apk-starter").mkdir(parents=True)
    (prefix / "share/apk-starter/build-info").write_text("atl_commit=1\nart_commit=2\n")
    p = Paths(art.paths.data_home, art.paths.cache_home, prefix)
    k1 = dexopt.runtime_key(p)
    art.info.write_text("[Instance]\napp-commit=bbbb\n")          # starter-only Flatpak rebuild
    assert dexopt.runtime_key(p) == k1
    (prefix / "share/apk-starter/build-info").write_text("atl_commit=2\nart_commit=2\n")
    assert dexopt.runtime_key(p) != k1


def test_runtime_key_without_flatpak_uses_build_info(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", tmp_path / "missing")
    prefix = tmp_path / "prefix"
    (prefix / "share/apk-starter").mkdir(parents=True)
    (prefix / "share/apk-starter/build-info").write_text("atl_commit=1\n")
    p = Paths(art.paths.data_home, art.paths.cache_home, prefix)
    k1 = dexopt.runtime_key(p)
    (prefix / "share/apk-starter/build-info").write_text("atl_commit=2\n")
    assert dexopt.runtime_key(p) != k1


def test_runtime_key_sidecar_hits_across_prefix_change_and_rejects_corrupt_keys(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", tmp_path / "missing")
    raw = "atl_commit=1\nart_commit=2\n"
    prefix1 = tmp_path / "mount-a"
    (prefix1 / "share/apk-starter").mkdir(parents=True)
    (prefix1 / "share/apk-starter/build-info").write_text(raw)
    p1 = Paths(art.paths.data_home, art.paths.cache_home, prefix1)
    expected = "build-info-" + hashlib.sha256(raw.encode()).hexdigest()[:16]
    assert dexopt.runtime_key(p1) == expected
    cache = dexopt._state_dir(p1) / "runtime-key.json"
    saved = json.loads(cache.read_text())
    assert saved["key"] == expected
    assert len(saved["stamp"]) == 4 and all(type(x) is int for x in saved["stamp"])
    assert str(prefix1) not in json.dumps(saved)
    # AppImage: the same build mounted under a new prefix path has the same stat identity; the sidecar hits
    prefix2 = tmp_path / "mount-b"
    prefix1.rename(prefix2)
    p2 = Paths(art.paths.data_home, art.paths.cache_home, prefix2)
    saved["key"] = "build-info-0123456789abcdef"
    cache.write_text(json.dumps(saved))
    assert dexopt.runtime_key(p2) == "build-info-0123456789abcdef"
    # a corrupt/unexpected key format is never trusted: recompute and replace the sidecar
    for bad in ("build-info-XYZ", "app-0123456789abcdef", "build-info-0123456789abcde",
                "build-info-0123456789abcdef0", None, 123):
        saved["key"] = bad
        cache.write_text(json.dumps(saved))
        assert dexopt.runtime_key(p2) == expected
        saved = json.loads(cache.read_text())
        assert saved["key"] == expected
    # stale raw/stamp are rejected as well
    for field, bad in (("stamp", [1, 2, 3, 4]), ("raw", raw + "#old")):
        saved[field] = bad
        saved["key"] = "build-info-0123456789abcdef"
        cache.write_text(json.dumps(saved))
        assert dexopt.runtime_key(p2) == expected
        saved = json.loads(cache.read_text())
    cache.write_text("{kaputt")
    assert dexopt.runtime_key(p2) == expected


def test_app_key_sidecar_hits_across_prefix_change_and_rejects_corrupt_keys(art, tmp_path, monkeypatch):
    import zipfile
    monkeypatch.setattr(dexopt, "FLATPAK_INFO", tmp_path / "missing")
    raw = "atl_commit=1\nart_commit=2\nbionic_commit=3\n"
    prefix1 = tmp_path / "mount-a"
    bi = prefix1 / "share/apk-starter/build-info"
    bi.parent.mkdir(parents=True)
    bi.write_text(raw)
    jar_dir = prefix1 / "lib/java/dex/android_translation_layer"
    jar_dir.mkdir(parents=True)
    (prefix1 / "lib/art").mkdir(parents=True)
    with zipfile.ZipFile(jar_dir / "api-impl.jar", "w") as z:
        z.writestr("classes.dex", b"dex-v1")
    p1 = Paths(art.paths.data_home, art.paths.cache_home, prefix1)
    key = dexopt.app_key(p1)
    assert re.fullmatch(r"app-[0-9a-f]{16}", key)
    cache = dexopt._state_dir(p1) / "app-key.json"
    saved = json.loads(cache.read_text())
    assert saved["key"] == key and len(saved["stamp"]) == 4 and all(type(x) is int for x in saved["stamp"])
    prefix2 = tmp_path / "mount-b"
    prefix1.rename(prefix2)
    p2 = Paths(art.paths.data_home, art.paths.cache_home, prefix2)
    saved["key"] = "app-0123456789abcdef"
    cache.write_text(json.dumps(saved))
    assert dexopt.app_key(p2) == "app-0123456789abcdef"
    for bad in ("app-XYZ", "app-0123456789abcde", "build-info-0123456789abcdef", "", None):
        saved["key"] = bad
        cache.write_text(json.dumps(saved))
        assert dexopt.app_key(p2) == key
        saved = json.loads(cache.read_text())
        assert saved["key"] == key
    for field, bad in (("api_impl", "0" * 16), ("raw", raw + "#old"), ("stamp", [1, 2, 3, 4])):
        saved[field] = bad
        saved["key"] = "app-0123456789abcdef"
        cache.write_text(json.dumps(saved))
        assert dexopt.app_key(p2) == key
        saved = json.loads(cache.read_text())
    # corrupt digest cache and corrupt JSON are rejected too
    (dexopt._state_dir(p2) / "api-impl.json").write_text(json.dumps({"stamp": "x", "digest": "not-hex"}))
    cache.write_text("{kaputt")
    assert dexopt.app_key(p2) == key


def test_app_key_tracks_the_api_impl_jar_dex_and_art(art, tmp_path):
    import zipfile
    prefix = tmp_path / "prefix"
    bi = prefix / "share/apk-starter/build-info"
    bi.parent.mkdir(parents=True)
    bi.write_text("atl_commit=1\nart_commit=2\nbionic_commit=3\n")
    jar_dir = prefix / "lib/java/dex/android_translation_layer"
    jar_dir.mkdir(parents=True)
    (prefix / "lib/art").mkdir(parents=True)
    jar = jar_dir / "api-impl.jar"
    with zipfile.ZipFile(jar, "w") as z:
        z.writestr("classes.dex", b"dex-v1")
    p = Paths(art.paths.data_home, art.paths.cache_home, prefix)
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.compile_app(p, art.env, loc, "speed")
    assert dexopt.app_filter(p, loc) == "speed"
    key, runtime = dexopt.app_key(p), dexopt.runtime_key(p)
    # an ATL update that leaves api-impl.jar's dex files unchanged keeps the app's compiled code
    bi.write_text("atl_commit=2\nart_commit=2\nbionic_commit=3\n")
    assert dexopt.runtime_key(p) != runtime
    assert dexopt.app_key(p) == key and dexopt.app_filter(p, loc) == "speed"
    # changed framework classes (api-impl.jar) invalidate the app code, as ART's class path checksum does;
    # even when the new Flatpak file has the same size and mtime 0 (inode/ctime change)
    tmp_jar = jar_dir / "api-impl.jar.new"
    with zipfile.ZipFile(tmp_jar, "w") as z:
        z.writestr("classes.dex", b"dex-v2")
    os.utime(tmp_jar, ns=(0, 0))
    os.replace(tmp_jar, jar)
    os.utime(jar, ns=(0, 0))
    assert dexopt.app_key(p) != key and dexopt.app_filter(p, loc) is None
    key = dexopt.app_key(p)
    # an ART update invalidates the app code
    bi.write_text("atl_commit=2\nart_commit=3\nbionic_commit=3\n")
    assert dexopt.app_key(p) != key


def test_large_apps_are_not_background_full_compiled(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    assert not dexopt.background_full_allowed(loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)
    assert art.calls() == [] and dexopt.app_filter(art.paths, loc) is None
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    apk = apps / "org.example.big.apk"
    apk.write_bytes(Path(loc).read_bytes())
    (apps / "org.example.big.json").write_text(json.dumps({"package": "org.example.big"}))
    assert dexopt.stale_installed(art.paths) == []


def test_large_app_with_baseline_profile_gets_speed_profile(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": _prof(b"baseline"),
                          "assets/dexopt/baseline.profm": b"prm\x00002\x00"})
    loc = str(apk)
    assert dexopt.has_baseline_profile(loc) and dexopt.preferred_filter(loc) == "speed-profile"
    assert dexopt.background_eligible(loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    call = art.calls()[-1]
    assert arg(call, "--compiler-filter=") == "speed-profile"
    assert arg(call, "--profile-file=").endswith("/profile/baseline.prof")
    assert call["profile_exists"] and call["profile_files"] == ["baseline.prof", "baseline.profm"]
    assert call["sched_idle"]
    assert dexopt.app_filter(art.paths, loc) == "speed-profile"
    assert not [p for p in dexopt.cache_file(art.paths, loc).parent.iterdir() if p.is_dir()]
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    installed = apps / "org.example.big.apk"
    installed.write_bytes(apk.read_bytes())
    (apps / "org.example.big.json").write_text(json.dumps({"package": "org.example.big"}))
    dexopt.compile_app(art.paths, art.env, str(installed), "verify")
    assert dexopt.stale_installed(art.paths) == [str(installed)]
    dexopt.compile_app(art.paths, art.env, str(installed), "speed-profile")
    assert dexopt.stale_installed(art.paths) == []


def test_large_app_without_profile_stays_quick(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    loc = str(make_apk(tmp_path / "big.apk", manifest=axml_manifest()))
    assert dexopt.preferred_filter(loc) == "verify" and not dexopt.background_eligible(loc)
    dexopt.compile_app(art.paths, art.env, loc, "verify", idle=True)
    assert art.calls() == []


def test_profile_compile_waits_for_more_free_memory(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 200)
    loc = str(make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                       files={"assets/dexopt/baseline.prof": _prof(b"baseline")}))
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    assert art.calls() == []
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 400)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    assert dexopt.app_filter(art.paths, loc) == "speed-profile"


def test_idle_compile_waits_for_free_memory(art, tmp_path, monkeypatch):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 10)
    dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)
    assert art.calls() == []
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)
    assert dexopt.app_filter(art.paths, loc) == "speed"


def test_only_one_background_compile_at_a_time(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    with dexopt._flock(dexopt._background_lock(art.paths)):
        dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)
        assert art.calls() == []
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)
        assert dexopt.app_filter(art.paths, loc) == "verify"


def test_cleanup_removes_stale_compile_temp_dirs(art):
    cache = dexopt.dalvik_cache(art.paths, art.env)
    cache.mkdir(parents=True)
    old, fresh = cache / ".apk-starter-1-1", cache / ".apk-starter-1-2"
    old.mkdir()
    fresh.mkdir()
    os.utime(old, (0, 0))
    dexopt.clean_stale_tmp(art.paths, art.env)
    assert not old.exists() and fresh.exists()


def test_runtime_is_prepared_once_by_art_itself(art):
    msgs = []
    dexopt.ensure_runtime(art.paths, art.env, msgs.append)
    vm, ghax = art.calls()
    assert vm["prog"] == "dalvikvm"
    assert vm["args"][0] == "-Ximage:/app/lib/art/../java/dex/art/oat/boot.art"
    jobs = f"-j{len(os.sched_getaffinity(0))}"      # ART's own dex2oat runs get the usable CPUs too
    assert vm["args"][1:] == ["-Ximage-compiler-option", jobs, "-Xcompiler-option", jobs,
                              "-cp", "/app/lib/art/../java/dex/android_translation_layer/api-impl.jar:"
                                     "/app/lib/art/../java/dex/android_translation_layer/framework-res.apk"]
    assert arg(ghax, "--dex-file=") == "/app/lib/art/../java/dex/android_translation_layer/ghax.jar"
    assert arg(ghax, "--class-loader-context=") == "PCL[];PCL[/app/lib/art/../java/dex/android_translation_layer/api-impl.jar]"
    assert arg(ghax, "--compiler-filter=") == "speed"
    assert dexopt.cache_file(art.paths, dexopt.jar(art.paths, "ghax.jar")).is_file()
    assert msgs and dexopt.runtime_ready(art.paths)
    dexopt.ensure_runtime(art.paths, art.env, msgs.append)
    assert len(art.calls()) == 2 and len(msgs) == 1


def test_flatpak_update_lets_art_check_the_runtime_again(art):
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    art.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert not dexopt.runtime_ready(art.paths)
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    assert [c["prog"] for c in art.calls()] == ["dalvikvm", "dex2oat"] * 2


def test_runtime_not_ready_when_the_cache_was_cleaned(art):
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    dexopt.cache_file(art.paths, dexopt.boot_image(art.paths)).unlink()
    assert not dexopt.runtime_ready(art.paths)


def test_runtime_failure_is_reported_and_not_marked(art):
    art.env["FAKE_ART_FAIL"] = "dalvikvm"
    with pytest.raises(DexoptError, match="something went wrong"):
        dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    assert not dexopt.runtime_ready(art.paths)


def test_app_compile_replaces_files_and_remembers_the_filter(art, tmp_path):
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest())
    loc = str(apk)
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    assert dexopt.app_filter(art.paths, loc) is None
    dexopt.compile_app(art.paths, art.env, loc, "verify")
    call = art.calls()[-1]
    assert arg(call, "--dex-file=") == loc and arg(call, "--compiler-filter=") == "verify"
    assert arg(call, "--class-loader-context=") == dexopt.app_context(art.paths)
    assert arg(call, "--boot-image=") == "/app/lib/art/../java/dex/art/oat/boot.art"
    assert "--host" in call["args"] and arg(call, "--instruction-set=") == "x86_64"
    # as many threads as the process may use CPUs (taskset, cgroups), not as many as the computer has
    assert arg(call, "-j") == str(len(os.sched_getaffinity(0)))
    odex = dexopt.cache_file(art.paths, loc)
    assert odex.is_file() and odex.with_suffix(".vdex").is_file()
    assert sorted(p.name for p in odex.parent.iterdir() if p.is_dir()) == []      # no temp dir left
    assert dexopt.app_filter(art.paths, loc) == "verify"
    dexopt.compile_app(art.paths, art.env, loc, "speed")
    assert dexopt.app_filter(art.paths, loc) == "speed"
    os.utime(apk, ns=(time.time_ns(), time.time_ns() + 10**9))                   # APK replaced
    assert dexopt.app_filter(art.paths, loc) is None


def test_app_state_is_stale_after_a_flatpak_update(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    dexopt.compile_app(art.paths, art.env, loc, "speed")
    art.info.write_text("[Instance]\napp-commit=bbbb\n")
    assert dexopt.app_filter(art.paths, loc) is None


def test_failed_compile_keeps_the_old_code(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    dexopt.compile_app(art.paths, art.env, loc, "verify")
    old = dexopt.cache_file(art.paths, loc).read_bytes()
    art.env["FAKE_ART_FAIL"] = "dex2oat"
    with pytest.raises(DexoptError):
        dexopt.compile_app(art.paths, art.env, loc, "speed")
    assert dexopt.cache_file(art.paths, loc).read_bytes() == old
    assert dexopt.app_filter(art.paths, loc) == "verify"
    assert not [p for p in dexopt.cache_file(art.paths, loc).parent.iterdir() if p.is_dir()]


def test_missing_dex2oat_is_a_dexopt_error(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    art.env["PATH"] = str(tmp_path / "nowhere")
    with pytest.raises(DexoptError):
        dexopt.compile_app(art.paths, art.env, loc, "verify")


def test_background_compile_runs_idle(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)
    call = art.calls()[-1]
    assert call["sched_idle"]
    assert arg(call, "-j") == str(max(1, min(len(os.sched_getaffinity(0)), 2)))


def test_native_libraries_are_extracted_where_atl_looks(art, tmp_path):
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest(),
                   files={"lib/x86_64/libfoo.so": b"foo", "lib/arm64-v8a/libfoo.so": b"arm",
                          "lib/x86_64/../../evil.so": b"x", "assets/a": b"a"})
    lib = art.paths.data(PKG) / f"{PKG}.apk_" / "lib"
    dexopt.extract_natives(art.paths, PKG, apk)
    assert sorted(p.name for p in lib.iterdir()) == ["libfoo.so"]
    assert (lib / "libfoo.so").read_bytes() == b"foo"
    assert not (art.paths.data(PKG) / "evil.so").exists() and not (art.paths.data_home / "evil.so").exists()
    # newer than the APK: ATL keeps it, and so do we
    os.utime(lib / "libfoo.so", ns=(0, os.stat(apk).st_mtime_ns + 10**9))
    (lib / "libfoo.so").write_bytes(b"kept")
    os.utime(lib / "libfoo.so", ns=(0, os.stat(apk).st_mtime_ns + 10**9))
    dexopt.extract_natives(art.paths, PKG, apk)
    assert (lib / "libfoo.so").read_bytes() == b"kept"


def _natives_lib(art, pkg=PKG):
    return art.paths.data(pkg) / f"{pkg}.apk_" / "lib"


def test_natives_marker_written_after_extract_for_base_and_splits(art, tmp_path):
    from apk_starter import splits
    base = make_apk(tmp_path / "base.apk", manifest=axml_manifest(),
                    files={"lib/x86_64/libbase.so": b"base", "assets/a": b"a"})
    split = make_apk(tmp_path / "split.apk", manifest=axml_manifest(split="config.x86_64"),
                     files={"lib/x86_64/libsplit.so": b"split!"})
    dexopt.extract_natives(art.paths, PKG, base, [split])
    marker_path = dexopt._natives_marker(art.paths, PKG)
    assert marker_path == art.paths.data(PKG) / "apk-starter-natives.json"
    assert not list(marker_path.parent.glob("*.tmp"))
    marker = json.loads(marker_path.read_text())
    assert marker["version"] == dexopt.NATIVES_MARKER_VERSION and marker["package"] == PKG
    assert marker["abi"] == "x86_64"
    assert marker["supported_abis"] == list(splits.supported_abis())
    assert [p["path"] for p in marker["parts"]] == [str(base), str(split)]
    for saved, path in zip(marker["parts"], (base, split)):
        st = os.stat(path)
        assert saved["size"] == st.st_size and saved["mtime_ns"] == st.st_mtime_ns
        assert saved["abi"] == "x86_64"
    lib = _natives_lib(art)
    assert sorted(t["path"] for t in marker["targets"]) == ["libbase.so", "libsplit.so"]
    sizes = {t["path"]: t["size"] for t in marker["targets"]}
    assert sizes == {"libbase.so": 4, "libsplit.so": 6}
    for target in marker["targets"]:
        st = (lib / target["path"]).stat()
        assert target["mtime_ns"] == st.st_mtime_ns
    assert dexopt.natives_ready(art.paths, PKG, base, [split])
    assert dexopt.skip_natives_extraction(art.paths, PKG, base, [split])


def test_valid_natives_marker_makes_ensure_natives_a_noop(art, tmp_path, monkeypatch):
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest(),
                   files={"lib/x86_64/libfoo.so": b"foo"})
    dexopt.extract_natives(art.paths, PKG, apk)
    monkeypatch.setattr(dexopt, "extract_natives",
                        lambda *_a, **_k: pytest.fail("extracted although the marker is current"))
    dexopt.ensure_natives(art.paths, PKG, apk)
    assert dexopt.natives_ready(art.paths, PKG, apk)


def test_missing_or_corrupt_natives_marker_is_invalid_and_repaired(art, tmp_path):
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest(),
                   files={"lib/x86_64/libfoo.so": b"foo"})
    dexopt.extract_natives(art.paths, PKG, apk)
    marker_path = dexopt._natives_marker(art.paths, PKG)
    assert dexopt.skip_natives_extraction(art.paths, PKG, apk)
    for damage in ("missing", "corrupt", "malformed"):
        if damage == "missing":
            marker_path.unlink()
        elif damage == "corrupt":
            marker_path.write_text("{kaputt")
        else:
            marker_path.write_text(json.dumps({
                "version": dexopt.NATIVES_MARKER_VERSION, "package": PKG, "abi": "x86_64",
                "supported_abis": [], "parts": "not-a-list", "targets": []}))
        assert not dexopt.natives_ready(art.paths, PKG, apk)
        assert not dexopt.skip_natives_extraction(art.paths, PKG, apk)
        dexopt.ensure_natives(art.paths, PKG, apk)
        assert dexopt.natives_ready(art.paths, PKG, apk)
        assert dexopt.skip_natives_extraction(art.paths, PKG, apk)


def test_natives_marker_invalidated_by_missing_target_apk_or_split_change(art, tmp_path):
    base = make_apk(tmp_path / "base.apk", manifest=axml_manifest(),
                    files={"lib/x86_64/libbase.so": b"base"})
    split = make_apk(tmp_path / "split.apk", manifest=axml_manifest(split="config.x86_64"),
                     files={"lib/x86_64/libsplit.so": b"split"})
    lib = _natives_lib(art)
    dexopt.extract_natives(art.paths, PKG, base, [split])
    assert dexopt.skip_natives_extraction(art.paths, PKG, base, [split])

    # a missing extracted target file invalidates the marker; ensure_natives restores it
    (lib / "libbase.so").unlink()
    assert not dexopt.natives_ready(art.paths, PKG, base, [split])
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [split])
    dexopt.ensure_natives(art.paths, PKG, base, [split])
    assert (lib / "libbase.so").read_bytes() == b"base"
    assert dexopt.skip_natives_extraction(art.paths, PKG, base, [split])

    # a changed target size also invalidates the marker
    (lib / "libbase.so").write_bytes(b"changed-size")
    assert not dexopt.natives_ready(art.paths, PKG, base, [split])
    dexopt.extract_natives(art.paths, PKG, base, [split])

    # base APK changed (new size and mtime)
    old = os.stat(base)
    updated = make_apk(tmp_path / "updated.apk", manifest=axml_manifest(),
                       files={"lib/x86_64/libbase.so": b"updated"})
    base.write_bytes(updated.read_bytes())
    os.utime(base, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    assert not dexopt.natives_ready(art.paths, PKG, base, [split])
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [split])

    # split APK changed
    dexopt.extract_natives(art.paths, PKG, base, [split])
    old_split = os.stat(split)
    updated_split = make_apk(tmp_path / "updated-split.apk", manifest=axml_manifest(split="config.x86_64"),
                             files={"lib/x86_64/libsplit.so": b"different"})
    split.write_bytes(updated_split.read_bytes())
    os.utime(split, ns=(old_split.st_atime_ns, old_split.st_mtime_ns + 10**9))
    assert not dexopt.natives_ready(art.paths, PKG, base, [split])
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [split])

    # a split the marker does not cover (or one that is gone) invalidates it too
    dexopt.extract_natives(art.paths, PKG, base, [split])
    other = make_apk(tmp_path / "other.apk", manifest=axml_manifest(split="config.mdpi"))
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [split, other])
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [])
    split.unlink()
    assert not dexopt.natives_ready(art.paths, PKG, base, [split])
    dexopt.ensure_natives(art.paths, PKG, base, [])
    assert dexopt.skip_natives_extraction(art.paths, PKG, base, [])


def test_failed_native_extraction_writes_no_marker(art, tmp_path):
    base = make_apk(tmp_path / "base.apk", manifest=axml_manifest(),
                    files={"lib/x86_64/libbase.so": b"base"})
    bad_split = tmp_path / "bad.apk"
    bad_split.write_bytes(b"not a zip")
    with pytest.raises(DexoptError):
        dexopt.extract_natives(art.paths, PKG, base, [bad_split])
    assert not dexopt._natives_marker(art.paths, PKG).exists()
    assert not dexopt.skip_natives_extraction(art.paths, PKG, base, [bad_split])
    # a missing split fails before any marker is written as well
    with pytest.raises(OSError):
        dexopt.extract_natives(art.paths, PKG, base, [tmp_path / "missing.apk"])
    assert not dexopt._natives_marker(art.paths, PKG).exists()


def test_no_native_libs_marker_is_valid_but_does_not_allow_skipping(art, tmp_path):
    apk = make_apk(tmp_path / "small.apk", manifest=axml_manifest(), files={"assets/a": b"a"})
    dexopt.extract_natives(art.paths, PKG, apk)
    marker = json.loads(dexopt._natives_marker(art.paths, PKG).read_text())
    assert marker["abi"] is None and marker["targets"] == []
    assert dexopt.natives_ready(art.paths, PKG, apk)
    assert not dexopt.skip_natives_extraction(art.paths, PKG, apk)


def test_stale_installed_apps(art):
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    for pkg in ("org.example.a", "org.example.b"):
        make_apk(apps / f"{pkg}.apk", manifest=axml_manifest(package=pkg))
        (apps / f"{pkg}.json").write_text(json.dumps({"package": pkg}))
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    dexopt.compile_app(art.paths, art.env, str(apps / "org.example.a.apk"), "speed")
    assert dexopt.stale_installed(art.paths) == [str(apps / "org.example.b.apk")]


def _in_thread(fn):
    import threading
    t = threading.Thread(target=fn)
    t.start()
    return t


def _wait_for(cond, seconds=5.0):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    assert cond()


def test_urgent_compile_is_not_paused_by_another_apps_urgent_mark(art, tmp_path):
    """MicroG packages are compiled inside the started app's urgent() mark, which belongs to another package."""
    other = str(make_apk(tmp_path / "other.apk", manifest=axml_manifest()))
    loc = str(make_apk(tmp_path / "service.apk", manifest=axml_manifest(package="org.example.svc")))
    art.env["FAKE_ART_TICKS"] = str(tmp_path / "ticks")
    with dexopt.urgent(art.paths, other):
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)
    assert dexopt.app_filter(art.paths, loc) == "verify"


def test_a_running_compile_pauses_while_an_app_is_started_and_goes_on_after(art, tmp_path):
    other = str(make_apk(tmp_path / "other.apk", manifest=axml_manifest()))
    started = str(make_apk(tmp_path / "started.apk", manifest=axml_manifest(package="org.example.s")))
    ticks = tmp_path / "ticks"
    art.env["FAKE_ART_TICKS"] = str(ticks)
    t = _in_thread(lambda: dexopt.compile_app(art.paths, art.env, other, "speed", idle=True))
    _wait_for(lambda: ticks.exists() and len(ticks.read_text()) >= 2)
    with dexopt.urgent(art.paths, started):
        time.sleep(0.5)                                 # the compile notices within PAUSE_POLL_S and stops
        frozen = len(ticks.read_text())
        time.sleep(0.6)
        assert len(ticks.read_text()) == frozen < 15
        assert t.is_alive()
    t.join(10)
    assert not t.is_alive() and len(ticks.read_text()) == 15
    assert dexopt.app_filter(art.paths, other) == "speed"


def test_the_started_app_is_not_paused_by_its_own_mark(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    art.env["FAKE_ART_TICKS"] = str(tmp_path / "ticks")
    with dexopt.urgent(art.paths, loc):
        began = time.monotonic()
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)
        assert time.monotonic() - began < 4
    assert dexopt.app_filter(art.paths, loc) == "verify"


def test_urgent_compile_does_not_stand_aside_for_another_process_on_the_same_app(art, tmp_path):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    with dexopt._flock(art.paths.cache_home / "apk-starter" / "locks" / (dexopt.cache_file(art.paths, loc).name + ".lock")):
        dexopt.compile_app(art.paths, art.env, loc, "speed", idle=True)         # an ordinary one waits for nobody: skipped
        assert dexopt.app_filter(art.paths, loc) is None
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)   # the started one has its code now
        assert dexopt.app_filter(art.paths, loc) == "verify"
        n = len(art.calls())
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)   # code is there: the holder improves it
        assert len(art.calls()) == n


def test_urgent_compile_keeps_better_code_that_arrived_meanwhile(art, tmp_path, monkeypatch):
    loc = str(make_apk(tmp_path / "demo.apk", manifest=axml_manifest()))
    dexopt.ensure_runtime(art.paths, art.env, lambda m: None)
    lock = art.paths.cache_home / "apk-starter" / "locks" / (dexopt.cache_file(art.paths, loc).name + ".lock")
    # the holder's FULL code arrives between the end of the quick compile and its rename
    state = {"n": 0}
    keep_real = dexopt._dex2oat

    def dex2oat(paths, env, location, context, flt, idle, keep=lambda: True, pausable=True):
        def keep_after_full():
            if state["n"] == 0:
                state["n"] = 1
                dexopt._write(dexopt._state_file(paths, location), json.dumps(
                    {"key": dexopt.runtime_key(paths), "apk": dexopt._apk_id(location), "filter": "speed"}))
                dexopt.cache_file(paths, location).write_bytes(b"full")
            return keep()
        return keep_real(paths, env, location, context, flt, idle, keep_after_full, pausable=pausable)
    monkeypatch.setattr(dexopt, "_dex2oat", dex2oat)
    with dexopt._flock(lock):
        dexopt.compile_app(art.paths, art.env, loc, "verify", is_urgent=True)
    assert dexopt.app_filter(art.paths, loc) == "speed"
    assert dexopt.cache_file(art.paths, loc).read_bytes() == b"full"


def test_the_runtime_is_not_paused_by_the_start_it_is_prepared_for(art, tmp_path):
    # the first start of an app holds its urgent mark while it prepares the runtime: ghax.jar must not stand aside
    started = str(make_apk(tmp_path / "started.apk", manifest=axml_manifest()))
    art.env["FAKE_ART_TICKS"] = str(tmp_path / "ticks")     # dex2oat runs longer than PAUSE_POLL_S
    with dexopt.urgent(art.paths, started):
        t = _in_thread(lambda: dexopt.ensure_runtime(art.paths, art.env, lambda _m: None))
        t.join(10)
        assert not t.is_alive()
    assert dexopt.runtime_ready(art.paths, art.env)


@pytest.mark.parametrize("files,expected", [
    ({"lib/x86_64/libfoo.so": b"x86", "lib/arm64-v8a/libfoo.so": b"arm"}, b"x86"),      # both: x86_64, no bridge
    ({"lib/arm64-v8a/libfoo.so": b"arm"}, b"arm"),                                      # ARM only: the bridge's ABI
    ({"lib/x86_64/libfoo.so": b"x86", **{f"lib/arm64-v8a/lib{i}.so": b"arm" for i in range(4)}}, b"x86"),  # list order, not count
])
def test_native_libraries_of_the_abi_atl_picks_with_the_bridge(art, tmp_path, monkeypatch, files, expected):
    from apk_starter import splits
    lib_bridge = tmp_path / "libberberis_arm64.so"
    lib_bridge.write_bytes(b"")
    monkeypatch.setattr(splits, "NATIVE_BRIDGE", lib_bridge)
    monkeypatch.setattr(splits, "_machine", lambda: "x86_64")
    apk = make_apk(tmp_path / "demo.apk", manifest=axml_manifest(), files=files)
    dexopt.extract_natives(art.paths, PKG, apk)
    lib = art.paths.data(PKG) / f"{PKG}.apk_" / "lib"
    assert (lib / "libfoo.so").read_bytes() == expected
    assert not (lib / "lib0.so").exists()                                          # nothing of the other ABI


def test_profile_summary_validates_compressed_v010_payload(tmp_path):
    raw = _raw(40 * KIB)
    data = _prof(raw)
    assert data[:4] == b"pro\x00" and data[4:8] == b"010\x00" and data[9:17] == struct.pack(
        "<II", len(raw), len(data) - 17)
    p = tmp_path / "runtime.prof"
    p.write_bytes(data)
    summary = dexopt._profile_summary(p)
    assert summary == {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "raw": len(raw)}
    assert dexopt._profile_summary_cache_file(p).is_file()
    dexopt._PROFILE_SUMMARY_CACHE.clear()                # a new process reads the sidecar
    assert dexopt._profile_summary(p) == summary
    # identical-content rewrite (new mtime/ctime, same bytes) keeps the summary; different content invalidates cache
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 10**9))
    assert dexopt._profile_summary(p) == summary
    other = _prof(_raw(40 * KIB, b"other"))
    p.write_bytes(other)
    assert dexopt._profile_summary(p)["sha256"] == hashlib.sha256(other).hexdigest()
    # invalid, truncated and corrupt streams that keep the magic are rejected
    for bad in (b"", b"pro\x00", data[:17], data[:40], data[:-3], data[:30] + b"\xff" * (len(data) - 30),
                b"pro\x00010\x00garbage", b"pro\x00010\x00" + b"\x00" * 9 + b"not zlib", data + b"junk",
                data[:4] + b"999\x00" + data[8:]):
        p.write_bytes(bad)
        assert dexopt._profile_summary(p) is None
    assert dexopt._profile_summary(tmp_path / "missing.prof") is None


def test_profile_summary_sidecar_does_not_hide_corrupt_or_changed_profiles(tmp_path):
    raw = _raw(40 * KIB)
    data = _prof(raw)
    p = tmp_path / "runtime.prof"
    p.write_bytes(data)
    summary = dexopt._profile_summary(p)
    cache = dexopt._profile_summary_cache_file(p)
    assert summary is not None and cache.is_file()
    # corrupt same-size payload with a new mtime: the sidecar is stale and full validation rejects it
    corrupt = data[: len(data) // 2] + b"\xff" * (len(data) - len(data) // 2)
    p.write_bytes(corrupt)
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 10**9))
    dexopt._PROFILE_SUMMARY_CACHE.clear()
    assert dexopt._profile_summary(p) is None
    # truncated file likewise (new identity)
    p.write_bytes(data[:40])
    dexopt._PROFILE_SUMMARY_CACHE.clear()
    assert dexopt._profile_summary(p) is None
    # restored valid bytes are accepted again
    p.write_bytes(data)
    dexopt._PROFILE_SUMMARY_CACHE.clear()
    assert dexopt._profile_summary(p) == summary


def test_profile_summary_sidecar_key_and_corrupt_or_stale_sidecar(tmp_path):
    data = _prof(_raw(40 * KIB))
    p = tmp_path / "runtime.prof"
    p.write_bytes(data)
    summary = dexopt._profile_summary(p)
    cache = dexopt._profile_summary_cache_file(p)
    st = p.stat()
    key = dexopt._profile_summary_key(p, st)
    assert len(key) == 6 and key[1] == st.st_size and key[-1] == st.st_dev
    saved = json.loads(cache.read_text())
    assert saved["key"] == list(key) and saved["summary"] == summary
    # corrupt JSON sidecar: rejected by _load_summary_sidecar and repaired by the next summary
    cache.write_text("{kaputt")
    assert dexopt._load_summary_sidecar(p, key) is dexopt._NO_CACHE
    dexopt._PROFILE_SUMMARY_CACHE.clear()
    assert dexopt._profile_summary(p) == summary
    assert json.loads(cache.read_text())["key"] == list(key)
    # stale keys: old 5-element schema, wrong device/inode/of path, wrong size
    good = json.loads(cache.read_text())
    for bad_key in (list(key)[:5], [key[0], key[1], key[2], key[3], key[4], st.st_dev + 1],
                    [key[0] + ".old", *key[1:]], [key[0], key[1] + 1, *key[2:]]):
        saved = {**good, "key": bad_key}
        cache.write_text(json.dumps(saved))
        assert dexopt._load_summary_sidecar(p, key) is dexopt._NO_CACHE
        dexopt._PROFILE_SUMMARY_CACHE.clear()
        assert dexopt._profile_summary(p) == summary
        assert json.loads(cache.read_text())["key"] == list(key)
    # malformed summary payload is rejected as well
    for bad_summary in ({"sha256": "x", "size": len(data), "raw": 40 * KIB},
                        {"sha256": summary["sha256"], "size": len(data) + 1, "raw": summary["raw"]},
                        {"sha256": summary["sha256"], "size": len(data), "raw": -1}):
        cache.write_text(json.dumps({"key": list(key), "summary": bad_summary}))
        assert dexopt._load_summary_sidecar(p, key) is dexopt._NO_CACHE


def test_profile_summary_skips_cache_for_coarse_timestamps(tmp_path, monkeypatch):
    coarse = types.SimpleNamespace(st_mtime_ns=1_000_000_000, st_ctime_ns=2_000_000_000)
    fine = types.SimpleNamespace(st_mtime_ns=1_000_000_001, st_ctime_ns=2_000_000_000)
    assert dexopt._coarse_timestamps(coarse)
    assert not dexopt._coarse_timestamps(fine)
    data = _prof(_raw(40 * KIB))
    p = tmp_path / "runtime.prof"
    p.write_bytes(data)
    summary = dexopt._profile_summary(p)
    cache = dexopt._profile_summary_cache_file(p)
    dexopt._PROFILE_SUMMARY_CACHE.clear()
    cache.unlink()
    monkeypatch.setattr(dexopt, "_coarse_timestamps", lambda _st: True)
    assert dexopt._profile_summary(p) == summary
    assert not cache.exists() and not dexopt._PROFILE_SUMMARY_CACHE


def test_profile_summary_sidecar_concurrent_writes_stay_valid(tmp_path):
    data = _prof(_raw(40 * KIB))
    p = tmp_path / "runtime.prof"
    p.write_bytes(data)
    summary = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "raw": 40 * KIB}
    key = dexopt._profile_summary_key(p, p.stat())
    barrier = threading.Barrier(8)
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            for _ in range(10):
                dexopt._store_summary_sidecar(p, key, summary)
                assert dexopt._load_summary_sidecar(p, key) == summary
        except BaseException as e:
            errors.append(e)
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors and all(not t.is_alive() for t in threads)
    cache = dexopt._profile_summary_cache_file(p)
    saved = json.loads(cache.read_text())
    assert saved == {"key": list(key), "summary": summary}
    assert not [f for f in p.parent.iterdir() if f.name.endswith(".tmp")]


def test_replacing_or_removing_profiles_cleans_summary_sidecar(tmp_path):
    p = tmp_path / "runtime.prof"
    p.write_bytes(_prof(_raw(20 * KIB)))
    old_summary = dexopt._profile_summary(p)
    cache = dexopt._profile_summary_cache_file(p)
    assert old_summary is not None and cache.is_file()
    new_bytes = _prof(_raw(20 * KIB, b"new"))
    dexopt._replace_bytes(p, new_bytes)
    assert p.read_bytes() == new_bytes and not cache.exists()
    assert not dexopt._PROFILE_SUMMARY_CACHE
    assert dexopt._profile_summary(p)["sha256"] == hashlib.sha256(new_bytes).hexdigest()
    assert cache.is_file()
    dexopt._remove_profile_file(p)
    assert not p.exists() and not cache.exists() and not dexopt._PROFILE_SUMMARY_CACHE


def test_drop_stale_profile_removes_profile_sidecars(art, tmp_path):
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": _prof_size(20 * KIB, b"baseline")})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    good = dexopt.compiled_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_prof_size(40 * KIB, b"old-runtime"))
    good.write_bytes(_prof_size(40 * KIB, b"old-good"))
    assert dexopt._profile_summary(rp) is not None and dexopt._profile_summary(good) is not None
    rp_sidecar, good_sidecar = dexopt._profile_summary_cache_file(rp), dexopt._profile_summary_cache_file(good)
    assert rp_sidecar.is_file() and good_sidecar.is_file()
    state_file = dexopt._state_file(art.paths, loc)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"key": dexopt.app_key(art.paths), "apk": [0, 0],
                                      "filter": dexopt.PROFILE}))
    dexopt._drop_stale_profile(art.paths, loc)
    assert not rp.exists() and not good.exists()
    assert not rp_sidecar.exists() and not good_sidecar.exists()
    assert not [k for k in dexopt._PROFILE_SUMMARY_CACHE if k[0] in (str(rp), str(good))]


def test_seed_microg_profile_cleanup_removes_sidecars(art, tmp_path):
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    gms = apps / "com.google.android.gms.apk"
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"))
    profile = dexopt.microg_profile_path(art.paths, "com.google.android.gms")
    good = dexopt.compiled_profile_path(art.paths, str(gms))
    marker = dexopt._microg_profile_id_path(art.paths, "com.google.android.gms")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_bytes(_prof_size(20 * KIB, b"old-profile"))
    good.write_bytes(_prof_size(20 * KIB, b"old-good"))
    marker.write_text(json.dumps({"apk": [0, 0]}))
    assert dexopt._profile_summary(profile) is not None and dexopt._profile_summary(good) is not None
    profile_sidecar, good_sidecar = dexopt._profile_summary_cache_file(profile), dexopt._profile_summary_cache_file(good)
    assert profile_sidecar.is_file() and good_sidecar.is_file()
    assert dexopt.seed_microg_profiles(art.paths) == []
    assert not profile.exists() and not good.exists() and not marker.exists()
    assert not profile_sidecar.exists() and not good_sidecar.exists()
    # corrupt profile with a current marker and no baseline: removed together with its sidecar
    marker.write_text(json.dumps({"apk": dexopt._apk_id(str(gms))}))
    profile.write_bytes(b"corrupt")
    assert dexopt._profile_summary(profile) is None and profile_sidecar.is_file()
    assert dexopt.seed_microg_profiles(art.paths) == []
    assert not profile.exists() and not profile_sidecar.exists()


def test_write_temp_names_are_unique_across_threads(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    barrier = threading.Barrier(2)
    real_write_text = Path.write_text

    def synced_write_text(self, data, *args, **kwargs):
        result = real_write_text(self, data, *args, **kwargs)
        if self != target and self.name.endswith(".tmp"):
            barrier.wait(timeout=5)
        return result
    monkeypatch.setattr(Path, "write_text", synced_write_text)
    errors = []

    def worker(n):
        try:
            dexopt._write(target, json.dumps({"n": n}))
        except BaseException as e:
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors and all(not t.is_alive() for t in threads)
    assert json.loads(target.read_text()) in ({"n": 1}, {"n": 2})
    assert not [f for f in tmp_path.iterdir() if f.name.endswith(".tmp")]


def test_clean_stale_tmp_removes_old_atomic_temp_files(art):
    state, profiles = dexopt._state_dir(art.paths), dexopt.profiles_dir(art.paths)
    state.mkdir(parents=True, exist_ok=True)
    profiles.mkdir(parents=True, exist_ok=True)
    old = time.time() - dexopt.STALE_TMP_S - 10
    stale = [state / "state.json.1.2.tmp", profiles / ".runtime.prof.summary.1.2.tmp"]
    fresh = [state / "fresh.json.1.3.tmp", profiles / ".other.prof.summary.tmp"]
    for f in stale + fresh:
        f.write_text("partial")
    for f in stale:
        os.utime(f, (old, old))
    dexopt.clean_stale_tmp(art.paths, art.env)
    assert all(not f.exists() for f in stale)
    assert all(f.exists() for f in fresh)


def test_runtime_profile_overrides_embedded_baseline_profile(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"embedded-baseline")
    runtime = _prof_size(40 * KIB, b"runtime-profile-hot-methods")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True)
    rp.write_bytes(runtime)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    call = art.calls()[-1]
    assert arg(call, "--profile-file=").endswith("/profile/baseline.prof")
    assert call["profile_files"] == ["baseline.prof"]
    assert call["profile_sha256"] == hashlib.sha256(runtime).hexdigest()
    assert dexopt.app_filter(art.paths, loc) == "speed-profile"
    state = json.loads(dexopt._state_file(art.paths, loc).read_text())
    assert state["profile"] == dexopt._profile_summary(rp)
    assert dexopt.compiled_profile_path(art.paths, loc).read_bytes() == runtime


def test_empty_runtime_profile_falls_back_to_embedded_baseline_profile(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB)
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True)
    rp.write_bytes(b"")
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    call = art.calls()[-1]
    assert call["profile_files"] == ["baseline.prof"]
    assert call["profile_sha256"] == hashlib.sha256(baseline).hexdigest()
    assert rp.read_bytes() == baseline                 # corrupt/empty runtime profile repaired


def test_launch_profile_seeds_baseline_and_keeps_learned_data(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    baseline = _prof_size(20 * KIB, b"baseline-methods")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    assert dexopt.launch_profile(art.paths, loc) == rp and rp.read_bytes() == baseline
    learned = _prof_size(40 * KIB, b"learned-methods")
    rp.write_bytes(learned)
    assert dexopt.launch_profile(art.paths, loc) == rp and rp.read_bytes() == learned
    noprofile = make_apk(tmp_path / "big2.apk", manifest=axml_manifest())
    assert dexopt.launch_profile(art.paths, str(noprofile)) is None  # QUICK-compiled: no ProfileSaver
    corrupt = dexopt.runtime_profile_path(art.paths, loc)
    corrupt.write_bytes(b"not a profile")
    assert dexopt.launch_profile(art.paths, loc) == corrupt and corrupt.read_bytes() == baseline
    # truncated with valid magic is also repaired
    corrupt.write_bytes(learned[:30])
    assert dexopt.launch_profile(art.paths, loc) == corrupt and corrupt.read_bytes() == baseline


def test_learned_runtime_profile_triggers_idle_recompile_and_throttles(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    installed = apps / "org.example.big.apk"
    installed.write_bytes(apk.read_bytes())
    (apps / "org.example.big.json").write_text(json.dumps({"package": "org.example.big"}))
    loc = str(installed)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    state_file = dexopt._state_file(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    assert art.calls()[-1]["profile_sha256"] == hashlib.sha256(baseline).hexdigest()
    assert not dexopt.profile_stale(art.paths, loc)
    # a start seeds the file with the baseline: still the same code, no recompile
    assert dexopt.launch_profile(art.paths, loc) == rp
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    # small first-session growth is not worth an 86 s compile
    tiny = _prof_size(20 * KIB + 8 * KIB, b"tiny")
    rp.write_bytes(tiny)
    assert dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []
    # meaningful growth is compiled right away after the app ends
    learned = _prof_size(20 * KIB + 20 * KIB, b"learned")
    rp.write_bytes(learned)
    assert dexopt.profile_stale(art.paths, loc) and dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == [loc]
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    call = art.calls()[-1]
    assert call["sched_idle"] and call["profile_sha256"] == hashlib.sha256(learned).hexdigest()
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []
    state = json.loads(state_file.read_text())
    assert state["profile"] == dexopt._profile_summary(rp)
    assert state["snapshot"]["raw"] == 40 * KIB
    assert dexopt.compiled_profile_path(art.paths, loc).read_bytes() == learned
    # identical-content rewrite (new mtime) is not stale
    rp.write_bytes(learned)
    os.utime(rp, ns=(time.time_ns(), time.time_ns() + 10**9))
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    # a small real change waits: not before 6 h, and then until 48 h unless it grew by 16 KB raw
    small = _prof_size(40 * KIB + 2 * KIB, b"small-change")
    rp.write_bytes(small)
    assert dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    state = json.loads(state_file.read_text())
    state["profile_at"] -= dexopt.LEARN_PROFILE_MIN_INTERVAL_S + 1
    state_file.write_text(json.dumps(state))
    assert not dexopt.profile_learning_due(art.paths, loc)      # past min, below delta and max
    state["profile_at"] -= dexopt.LEARN_PROFILE_MAX_INTERVAL_S + 1
    state_file.write_text(json.dumps(state))
    assert dexopt.profile_learning_due(art.paths, loc)          # max age folds small changes
    # meaningful growth still respects the 6 h minimum interval
    bigger = _prof_size(40 * KIB + 20 * KIB, b"bigger")
    rp.write_bytes(bigger)
    state["profile_at"] = int(time.time())
    state_file.write_text(json.dumps(state))
    assert not dexopt.profile_learning_due(art.paths, loc)
    state["profile_at"] -= dexopt.LEARN_PROFILE_MIN_INTERVAL_S + 1
    state_file.write_text(json.dumps(state))
    assert dexopt.profile_learning_due(art.paths, loc)


def test_apk_update_drops_runtime_profile_and_compile_falls_back_to_baseline(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline-v1")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    assert dexopt.launch_profile(art.paths, loc) == rp
    rp.write_bytes(_prof_size(40 * KIB, b"learned-v1"))
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    assert dexopt.app_filter(art.paths, loc) == "speed-profile"
    assert dexopt.compiled_profile_path(art.paths, loc).is_file()
    # the APK is replaced: the runtime profile belongs to the old dex checksums
    time.sleep(0.01)
    baseline2 = _prof_size(20 * KIB, b"baseline-v2")
    updated = make_apk(tmp_path / "updated.apk", manifest=axml_manifest(),
                       files={"assets/dexopt/baseline.prof": baseline2})
    Path(loc).write_bytes(updated.read_bytes())
    os.utime(loc, ns=(time.time_ns(), time.time_ns()))
    n = len(art.calls())
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    calls = art.calls()[n:]
    assert len(calls) == 1 and calls[0]["profile_sha256"] == hashlib.sha256(baseline2).hexdigest()
    assert not rp.exists()                     # old runtime profile dropped before compiling (not resurrected)
    assert dexopt.compiled_profile_path(art.paths, loc).read_bytes() == baseline2
    assert dexopt.launch_profile(art.paths, loc) == rp
    assert rp.read_bytes() == baseline2


def test_corrupt_runtime_profile_falls_back_to_embedded_baseline(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True)
    rp.write_bytes(b"garbage")
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    assert art.calls()[-1]["profile_sha256"] == hashlib.sha256(baseline).hexdigest()
    assert rp.read_bytes() == baseline         # corrupt runtime profile repaired from baseline
    # truncated but still starting with the profile magic is rejected too
    rp.write_bytes(_prof_size(30 * KIB)[:30])
    assert dexopt._profile_summary(rp) is None
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    assert art.calls()[-1]["profile_sha256"] == hashlib.sha256(baseline).hexdigest()
    assert rp.read_bytes() == baseline


def test_corrupt_runtime_profile_falls_back_to_good_copy_and_restores_it(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    learned = _prof_size(40 * KIB, b"learned-good")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    good = dexopt.compiled_profile_path(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    rp.write_bytes(learned)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    assert good.read_bytes() == learned
    # corrupt runtime (still valid magic header prefix): launch restores the good compiled copy
    rp.write_bytes(learned[:30])
    assert dexopt.launch_profile(art.paths, loc) == rp and rp.read_bytes() == learned
    # and a compile falls back to the good copy instead of baseline, restoring the runtime file
    rp.write_bytes(learned[:30])
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    call = art.calls()[-1]
    assert call["profile_sha256"] == hashlib.sha256(learned).hexdigest()
    assert rp.read_bytes() == learned and good.read_bytes() == learned
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)


def test_oversized_runtime_profile_resets_to_baseline_after_compile(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    monkeypatch.setattr(dexopt, "PROFILE_RAW_CAP_BYTES", 50 * KIB)
    baseline = _prof_size(20 * KIB, b"baseline")
    oversized = _prof_size(80 * KIB, b"oversized")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    installed = apps / "org.example.big.apk"
    installed.write_bytes(apk.read_bytes())
    (apps / "org.example.big.json").write_text(json.dumps({"package": "org.example.big"}))
    loc = str(installed)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    good = dexopt.compiled_profile_path(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    rp.write_bytes(oversized)
    assert dexopt.profile_stale(art.paths, loc) and dexopt.profile_learning_due(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    assert art.calls()[-1]["profile_sha256"] == hashlib.sha256(oversized).hexdigest()
    assert good.read_bytes() == oversized              # good copy preserved
    assert rp.read_bytes() == baseline                 # runtime profile reset for natural decay
    state = json.loads(dexopt._state_file(art.paths, loc).read_text())
    assert state["profile"] is None
    assert state["snapshot"] == dexopt._profile_summary(rp)
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []
    assert dexopt.launch_profile(art.paths, loc) == rp and rp.read_bytes() == baseline
    # fresh learning after the reset must again cross the first-profile threshold
    rp.write_bytes(_prof_size(20 * KIB + 8 * KIB, b"tiny-after-reset"))
    assert dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)


def test_first_learned_profile_needs_meaningful_raw_growth(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    dexopt.launch_profile(art.paths, loc)
    # different content with the same raw size: stale, but zero growth is not worth compiling
    rp.write_bytes(_prof_size(20 * KIB, b"different-content"))
    assert dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    rp.write_bytes(_prof_size(20 * KIB + 16 * KIB - 1, b"nearly"))
    assert not dexopt.profile_learning_due(art.paths, loc)
    rp.write_bytes(_prof_size(20 * KIB + 16 * KIB, b"enough"))
    assert dexopt.profile_learning_due(art.paths, loc)


def test_legacy_state_profile_stat_is_up_to_date_until_rewrite(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    learned = _prof_size(40 * KIB, b"legacy-learned")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    rp.write_bytes(learned)
    st = rp.stat()
    state_file = dexopt._state_file(art.paths, loc)
    state = json.loads(state_file.read_text())
    state["profile"] = [st.st_size, st.st_mtime_ns]          # old schema: stat identity, no snapshot
    state.pop("snapshot", None)
    state_file.write_text(json.dumps(state))
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    # next rewrite invalidates the legacy stat identity; learning uses the embedded baseline snapshot
    os.utime(rp, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert dexopt.profile_stale(art.paths, loc)
    state["profile_at"] = int(time.time())
    state_file.write_text(json.dumps(state))
    assert not dexopt.profile_learning_due(art.paths, loc)


def test_profile_fast_paths_do_not_open_the_apk_zip(art, tmp_path, monkeypatch):
    """With an existing runtime profile neither launch_profile() nor profile_learning_due() may read the
    177 MB APK (parsing its 17k zip central directory entries costs ~1.1 s inside the Flatpak on the tablet)."""
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.launch_profile(art.paths, loc)             # seeds once (opens the APK)
    assert rp is not None
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile")
    rp.write_bytes(_prof_size(40 * KIB, b"learned"))
    real, real_baseline = dexopt.preferred_filter, dexopt.has_baseline_profile
    monkeypatch.setattr(dexopt, "preferred_filter", lambda _l: (_ for _ in ()).throw(AssertionError("zip")))
    monkeypatch.setattr(dexopt, "has_baseline_profile", lambda _l: (_ for _ in ()).throw(AssertionError("zip")))
    assert dexopt.launch_profile(art.paths, loc) == rp
    assert dexopt.profile_stale(art.paths, loc)
    assert dexopt.profile_learning_due(art.paths, loc)
    monkeypatch.setattr(dexopt, "preferred_filter", real)
    monkeypatch.setattr(dexopt, "has_baseline_profile", real_baseline)
    dexopt.compile_app(art.paths, art.env, loc, "speed-profile", idle=True)
    assert not dexopt.profile_learning_due(art.paths, loc)


def test_microg_profiles_seed_keeps_learned_and_reseeds_on_apk_update(art, tmp_path):
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    gms = apps / "com.google.android.gms.apk"
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"),
             files={"assets/dexopt/baseline.prof": baseline})
    # Companion without an embedded profile: nothing to seed for it
    make_apk(apps / "com.android.vending.apk", manifest=axml_manifest(package="com.android.vending"))
    profile = dexopt.microg_profile_path(art.paths, "com.google.android.gms")
    assert profile == dexopt.profiles_dir(art.paths) / "com.google.android.gms.prof"
    assert dexopt.runtime_profile_path(art.paths, str(gms)) == profile
    assert not dexopt.microg_profiles_configured(art.paths)
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == baseline and dexopt.microg_profiles_configured(art.paths)
    assert not dexopt.microg_profile_path(art.paths, "com.android.vending").exists()
    # a profile ProfileSaver already learned into is kept across starts
    learned = _prof_size(40 * KIB, b"learned-in-whatsapp")
    profile.write_bytes(learned)
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == learned
    # corrupt/truncated profile is reseeded from the baseline
    profile.write_bytes(learned[:30])
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == baseline
    # a valid good compiled copy is preferred over the baseline when the runtime file is corrupt
    good = dexopt.compiled_profile_path(art.paths, str(gms))
    good.write_bytes(learned)
    profile.write_bytes(b"garbage")
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == learned
    # a changed service APK drops its old profile/good copy and seeds the new baseline
    old = gms.stat()
    baseline2 = _prof_size(20 * KIB, b"gms-baseline-v2")
    updated = make_apk(tmp_path / "gms2.apk", manifest=axml_manifest(package="com.google.android.gms"),
                       files={"assets/dexopt/baseline.prof": baseline2})
    gms.write_bytes(updated.read_bytes())
    os.utime(gms, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == baseline2 and not good.exists()


def test_microg_profiles_absent_without_service_or_baseline(art):
    assert dexopt.seed_microg_profiles(art.paths) == []
    assert not dexopt.microg_profiles_configured(art.paths)
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    make_apk(apps / "com.google.android.gms.apk", manifest=axml_manifest(package="com.google.android.gms"))
    assert dexopt.seed_microg_profiles(art.paths) == []
    assert not dexopt.microg_profiles_configured(art.paths)


def test_microg_profile_learning_uses_package_profile_and_stale_gating(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    gms = apps / "com.google.android.gms.apk"
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"),
             files={"assets/dexopt/baseline.prof": baseline})
    (apps / "com.google.android.gms.json").write_text(json.dumps({"package": "com.google.android.gms"}))
    loc = str(gms)
    profile = dexopt.microg_profile_path(art.paths, "com.google.android.gms")
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True)
    assert dexopt.app_filter(art.paths, loc) == dexopt.PROFILE
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []
    # small first-session growth: stale content, but neither stale_installed nor learning_due compiles it
    profile.write_bytes(_prof_size(20 * KIB + 8 * KIB, b"tiny"))
    assert dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []
    # meaningful growth makes it due; the management window sees it too
    learned = _prof_size(20 * KIB + 20 * KIB, b"learned")
    profile.write_bytes(learned)
    assert dexopt.profile_stale(art.paths, loc) and dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == [loc]
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True)
    call = art.calls()[-1]
    assert call["sched_idle"] and call["profile_sha256"] == hashlib.sha256(learned).hexdigest()
    assert dexopt.compiled_profile_path(art.paths, loc).read_bytes() == learned
    assert not dexopt.profile_stale(art.paths, loc) and not dexopt.profile_learning_due(art.paths, loc)
    assert dexopt.stale_installed(art.paths) == []


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_launch_profile_drops_old_profile_when_state_damaged_and_apk_updated(art, tmp_path, monkeypatch, damage):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    baseline = _prof_size(20 * KIB, b"baseline-v1")
    learned = _prof_size(30 * KIB, b"learned-v1")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    assert dexopt.launch_profile(art.paths, loc) is not None
    rp = dexopt.runtime_profile_path(art.paths, loc)
    good = dexopt.compiled_profile_path(art.paths, loc)
    rp.write_bytes(learned)
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE)
    assert good.read_bytes() == learned
    state_file = dexopt._state_file(art.paths, loc)
    if damage == "missing":
        state_file.unlink()
    else:
        state_file.write_text("{kaputt")
    old = apk.stat()
    baseline2 = _prof_size(20 * KIB, b"baseline-v2")
    updated = make_apk(tmp_path / "updated.apk", manifest=axml_manifest(),
                       files={"assets/dexopt/baseline.prof": baseline2})
    apk.write_bytes(updated.read_bytes())
    os.utime(apk, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    assert dexopt.launch_profile(art.paths, loc) == rp
    assert rp.read_bytes() == baseline2
    assert not good.exists()


def test_launch_profile_does_not_register_when_preferred_filter_is_not_speed_profile(art, tmp_path, monkeypatch):
    small = make_apk(tmp_path / "small.apk", manifest=axml_manifest())
    loc = str(small)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_prof_size(20 * KIB))
    assert dexopt.launch_profile(art.paths, loc) is None
    assert not rp.exists()
    # a valid compile state with another filter does not open the profile gate either
    state_file = dexopt._state_file(art.paths, loc)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"key": dexopt.app_key(art.paths),
                                      "apk": dexopt._apk_id(loc), "filter": dexopt.QUICK}))
    rp.write_bytes(_prof_size(20 * KIB))
    assert dexopt.launch_profile(art.paths, loc) is None
    assert not rp.exists()
    # an APK update that removes the baseline profile (large -> QUICK) drops the old profile as well
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    baseline = _prof_size(20 * KIB, b"baseline")
    big = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    big_loc = str(big)
    assert dexopt.launch_profile(art.paths, big_loc) is not None
    dexopt.compile_app(art.paths, art.env, big_loc, dexopt.PROFILE)
    old = big.stat()
    updated = make_apk(tmp_path / "big-plain.apk", manifest=axml_manifest(),
                       files={"assets/other.bin": b"x" * 100})
    big.write_bytes(updated.read_bytes())
    os.utime(big, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    assert dexopt.preferred_filter(big_loc) != dexopt.PROFILE
    assert dexopt.launch_profile(art.paths, big_loc) is None
    assert not dexopt.runtime_profile_path(art.paths, big_loc).exists()
    assert not dexopt.compiled_profile_path(art.paths, big_loc).exists()


def test_microg_profiles_are_validated_by_summary_and_apk_identity(art, tmp_path):
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    gms = apps / "com.google.android.gms.apk"
    baseline = _prof_size(20 * KIB, b"gms-v1")
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"),
             files={"assets/dexopt/baseline.prof": baseline})
    profile = dexopt.microg_profile_path(art.paths, "com.google.android.gms")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_bytes(b"not-a-profile")
    assert dexopt.active_microg_profiles(art.paths) == []
    assert not dexopt.microg_profiles_configured(art.paths)
    # a valid profile with no APK identity is not exposed either
    profile.write_bytes(_prof_size(20 * KIB, b"unidentified"))
    assert dexopt.active_microg_profiles(art.paths) == []
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == baseline
    assert dexopt.active_microg_profiles(art.paths) == [profile]
    assert dexopt.microg_profiles_configured(art.paths)
    # a sidecar naming another APK hides a valid profile
    marker = dexopt._microg_profile_id_path(art.paths, "com.google.android.gms")
    marker.write_text(json.dumps({"apk": [0, 0]}))
    assert dexopt.active_microg_profiles(art.paths) == []
    assert not dexopt.microg_profiles_configured(art.paths)
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    # a service update is not exposed with the old APK's valid profile
    old = gms.stat()
    baseline2 = _prof_size(20 * KIB, b"gms-v2")
    updated = make_apk(tmp_path / "gms2.apk", manifest=axml_manifest(package="com.google.android.gms"),
                       files={"assets/dexopt/baseline.prof": baseline2})
    gms.write_bytes(updated.read_bytes())
    os.utime(gms, ns=(old.st_atime_ns, old.st_mtime_ns + 10**9))
    assert dexopt.active_microg_profiles(art.paths) == []
    assert dexopt.seed_microg_profiles(art.paths) == [profile]
    assert profile.read_bytes() == baseline2
    assert dexopt.active_microg_profiles(art.paths) == [profile]


def test_profile_compile_uses_selected_snapshot_not_reread(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    selected = _prof_size(30 * KIB, b"selected-snapshot")
    later = _prof_size(35 * KIB, b"concurrent-rewrite")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(selected)
    real = dexopt._select_profile
    rewrote = []

    def select(location, runtime_profile, compiled_profile=None):
        choice = real(location, runtime_profile, compiled_profile)
        if runtime_profile == rp and not rewrote:
            rewrote.append(True)
            rp.write_bytes(later)               # another app/ProfileSaver rewrites the shared file
        return choice

    monkeypatch.setattr(dexopt, "_select_profile", select)
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE)
    assert rewrote
    assert art.calls()[-1]["profile_sha256"] == hashlib.sha256(selected).hexdigest()
    state = json.loads(dexopt._state_file(art.paths, loc).read_text())
    assert state["profile"] == dexopt._summarize_profile_bytes(selected)
    assert dexopt.compiled_profile_path(art.paths, loc).read_bytes() == selected
    assert rp.read_bytes() == later


def test_shared_microg_profile_seed_takes_the_profile_lock(art):
    apps = art.paths.apps_dir()
    apps.mkdir(parents=True)
    baseline = _prof_size(20 * KIB, b"gms-baseline")
    gms = apps / "com.google.android.gms.apk"
    make_apk(gms, manifest=axml_manifest(package="com.google.android.gms"),
             files={"assets/dexopt/baseline.prof": baseline})
    profile = dexopt.microg_profile_path(art.paths, "com.google.android.gms")
    with dexopt._microg_profile_lock(art.paths, "com.google.android.gms"):
        t = _in_thread(lambda: dexopt.seed_microg_profiles(art.paths))
        time.sleep(0.2)
        assert t.is_alive()
    t.join(5)
    assert not t.is_alive()
    assert profile.read_bytes() == baseline


def test_legacy_state_without_valid_profile_at_does_not_compile_without_growth(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    baseline = _prof_size(20 * KIB, b"baseline")
    learned = _prof_size(40 * KIB, b"learned")
    apk = make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                   files={"assets/dexopt/baseline.prof": baseline})
    loc = str(apk)
    rp = dexopt.runtime_profile_path(art.paths, loc)
    state_file = dexopt._state_file(art.paths, loc)
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True)
    rp.write_bytes(learned)
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True)
    # legacy state: profile recorded, but profile_at missing or invalid. Small growth must not trigger the
    # 48 h max-age branch immediately just because 0 is treated as the epoch.
    rp.write_bytes(_prof_size(42 * KIB, b"small-change"))
    assert dexopt.profile_stale(art.paths, loc)
    for bad in ("missing", "garbage", None, 0, -5):
        state = json.loads(state_file.read_text())
        if bad == "missing":
            state.pop("profile_at", None)
        else:
            state["profile_at"] = bad
        state_file.write_text(json.dumps(state))
        assert not dexopt.profile_learning_due(art.paths, loc)
        migrated = json.loads(state_file.read_text())
        assert migrated["profile_at"] > 0                     # anchored at now, not the epoch
    # once the anchored interval really passed, the 48 h bounded-age policy still applies
    state = json.loads(state_file.read_text())
    state["profile_at"] -= dexopt.LEARN_PROFILE_MIN_INTERVAL_S + 1
    state_file.write_text(json.dumps(state))
    assert not dexopt.profile_learning_due(art.paths, loc)
    state["profile_at"] -= dexopt.LEARN_PROFILE_MAX_INTERVAL_S + 1
    state_file.write_text(json.dumps(state))
    assert dexopt.profile_learning_due(art.paths, loc)


def test_learning_compile_skips_when_another_app_is_active(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    loc = str(make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                       files={"assets/dexopt/baseline.prof": _prof_size(20 * KIB, b"baseline")}))
    other = str(make_apk(tmp_path / "other.apk", manifest=axml_manifest(package="org.example.other")))
    with dexopt.urgent(art.paths, other):
        dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True, abort_on_urgent=True)
    assert art.calls() == [] and dexopt.app_filter(art.paths, loc) is None
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True, abort_on_urgent=True)
    assert dexopt.app_filter(art.paths, loc) == dexopt.PROFILE


def test_learning_compile_aborts_when_another_app_starts_and_retries_next_time(art, tmp_path, monkeypatch):
    monkeypatch.setattr(dexopt, "BACKGROUND_FULL_MAX_BYTES", 10)
    monkeypatch.setattr(dexopt, "memory_available_mb", lambda: 1000)
    loc = str(make_apk(tmp_path / "big.apk", manifest=axml_manifest(),
                       files={"assets/dexopt/baseline.prof": _prof_size(20 * KIB, b"baseline")}))
    other = str(make_apk(tmp_path / "other.apk", manifest=axml_manifest(package="org.example.other")))
    ticks = tmp_path / "ticks"
    art.env["FAKE_ART_TICKS"] = str(ticks)
    t = _in_thread(lambda: dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE,
                                              idle=True, abort_on_urgent=True))
    _wait_for(lambda: ticks.exists() and len(ticks.read_text()) >= 2)
    began = time.monotonic()
    with dexopt.urgent(art.paths, other):
        t.join(3)
        assert not t.is_alive(), "learn compile lingered paused behind another app"
        assert time.monotonic() - began < 2
    assert len(ticks.read_text()) < 15
    assert dexopt.app_filter(art.paths, loc) is None
    cache = dexopt.cache_file(art.paths, loc).parent
    assert not [p for p in cache.iterdir() if p.is_dir()]      # aborted temp dir cleaned up
    art.env.pop("FAKE_ART_TICKS")
    dexopt.compile_app(art.paths, art.env, loc, dexopt.PROFILE, idle=True, abort_on_urgent=True)
    assert dexopt.app_filter(art.paths, loc) == dexopt.PROFILE
