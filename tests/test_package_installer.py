"""Opening package files with the focused Package Installer flow (headless and routing)."""
import zipfile
from pathlib import Path

import pytest

from apk_starter import install_request, package_installer
from apk_starter.apkinfo import read_apk_info
from apk_starter.cli import main
from apkgen import axml_manifest, fake_cert, make_apk, sign_block
from test_cli import PKG, box  # noqa: F401  (fixture)


def _bundle(tmp_path, suffix):
    d = tmp_path / "bundle-parts"
    d.mkdir(exist_ok=True)
    base = make_apk(d / "base.apk", manifest=axml_manifest())
    part = make_apk(d / "mdpi.apk", manifest=axml_manifest(split="config.mdpi"))
    bundle = tmp_path / f"demo{suffix}"
    with zipfile.ZipFile(bundle, "w") as z:
        z.write(base, "splits/base.apk")
        z.write(part, "splits/config.mdpi.apk")
        z.writestr("toc.pb", b"")
    return bundle


@pytest.mark.parametrize("suffix", [".apks", ".xapk", ".apkm", ".apkx"])
def test_bundle_suffixes_install_headless_through_package_installer(box, capsys, suffix):
    bundle = _bundle(box.tmp, suffix)
    assert main([str(bundle)], env=box.env) == 0
    assert (box.data / "apps" / f"{PKG}.apk").is_file()
    assert (box.data / "apps" / f"{PKG}.splits" / "split_config.mdpi.apk").is_file()
    assert not box.record.exists()                              # installed, not auto-started
    assert "Demo installed" in capsys.readouterr().err


def test_package_installer_uses_full_dexopt_like_the_window(box):
    assert main([str(box.apk)], env=box.env) == 0
    art = box.art()
    filters = [next((a.split("=", 1)[1] for a in c["args"] if a.startswith("--compiler-filter=")), None)
               for c in art if c["prog"] == "dex2oat"]
    assert "speed" in filters


def test_bundle_with_launch_options_installs_and_starts(box):
    bundle = _bundle(box.tmp, ".apkx")
    assert main(["--size", "800x600", str(bundle)], env=box.env) == 0
    assert (box.data / "apps" / f"{PKG}.apk").is_file()
    assert (box.data / "apps" / f"{PKG}.splits" / "split_config.mdpi.apk").is_file()
    assert box.record.is_file() and "argv" in box.record.read_text()


def test_question_shows_app_package_version_and_source(tmp_path):
    apk = make_apk(Path(tmp_path) / "demo.apk", manifest=axml_manifest())
    info = read_apk_info(apk)
    heading, body, cancel, verb = package_installer.question(info, "demo.apks", False)
    assert (heading, cancel, verb) == ("Install Demo?", "Cancel", "Install")
    assert body.splitlines()[0] == PKG
    assert "From demo.apks · Version 1.2" in body
    heading, _body, _cancel, verb = package_installer.question(info, "demo.apks", True)
    assert (heading, verb) == ("Update Demo?", "Update")


def test_invalid_signature_and_incompatible_exit_codes(box, monkeypatch, capsys):
    bad = box.tmp / "broken.apk"
    bad.write_text("not a zip")
    assert main([str(bad)], env=box.env) == 4
    assert "not an APK" in capsys.readouterr().err

    told = []
    monkeypatch.setattr(install_request, "_dialog", lambda env, heading, body, buttons: told.append(heading))
    arm = make_apk(box.tmp / "arm.apk", manifest=axml_manifest(), files={"lib/armeabi-v7a/l.so": b"a"})
    assert main([str(arm)], env=box.env) == 7
    assert told and "only for 32-bit x86 or ARM processors" in told[-1]
    assert not (box.data / "apps" / f"{PKG}.apk").exists()

    old = sign_block(make_apk(box.tmp / "old.apk", manifest=axml_manifest(version_name="1.0")), fake_cert("microG"))
    assert main(["--install", str(old)], env=box.env) == 0
    told.clear()
    new = sign_block(make_apk(box.tmp / "new.apk", manifest=axml_manifest(version_name="2.0")), fake_cert("Google"))
    assert main([str(new)], env=box.env) == 5
    assert told and told[-1] == "Different signature – not installed"


def test_package_file_with_display_uses_the_window_and_update_flag(box, monkeypatch):
    seen = []

    def fake_window(paths, env, files, info, parts, update, lang):
        seen.append((files, info.package, info.label, update, [n for n, _p in parts.splits]))
        return 17

    monkeypatch.setattr(package_installer, "_run_window", fake_window)
    monkeypatch.setattr(package_installer, "_has_display", lambda env: True)
    assert main([str(box.apk)], env={**box.env, "WAYLAND_DISPLAY": "wayland-0"}) == 17
    assert seen == [([box.apk], PKG, "Demo", False, [])]
    assert not (box.data / "apps" / f"{PKG}.apk").exists()       # the window owns the install
    assert main(["--install", str(box.apk)], env=box.env) == 0
    seen.clear()
    assert main([str(box.apk)], env={**box.env, "WAYLAND_DISPLAY": "wayland-0"}) == 17
    assert seen[0][3] is True


def test_headless_install_prompts_for_microg_once(box, monkeypatch):
    apk = make_apk(box.tmp / "g.apk", manifest=axml_manifest(meta_data=["com.google.android.gms.version"]))
    asked, opened = [], []
    monkeypatch.setattr(package_installer, "offer_microg", lambda env: asked.append(True) or True)
    monkeypatch.setattr(package_installer, "setup_microg_in_window", lambda: opened.append(True))
    assert main([str(apk)], env=box.env) == 0
    assert asked == [True] and opened == [True]
    asked.clear()
    assert main([str(apk)], env=box.env) == 0                    # update: not asked again
    assert asked == []


def test_bundle_with_missing_parts_is_incompatible(box, monkeypatch):
    d = box.tmp / "need-parts"
    d.mkdir()
    base = make_apk(d / "base.apk", manifest=axml_manifest(required_split_types="base__abi"))
    bundle = box.tmp / "need.apkm"
    with zipfile.ZipFile(bundle, "w") as z:
        z.write(base, "base.apk")
    told = []
    monkeypatch.setattr(install_request, "_dialog", lambda env, heading, body, buttons: told.append(heading))
    assert main([str(bundle)], env=box.env) == 7
    assert told and "additional parts" in told[0]
