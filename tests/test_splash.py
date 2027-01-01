import os
import subprocess
import sys
import time
from pathlib import Path

from apk_starter import splash

SPLASH = Path(__file__).resolve().parents[1] / "src" / "apk_starter" / "splash.py"


def _headless_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "GDK_BACKEND", "PYTHONPATH")}
    env["GDK_BACKEND"] = "x11"          # no X display below: GTK cannot open one
    env["XDG_RUNTIME_DIR"] = str(tmp_path / "runtime")
    (tmp_path / "runtime").mkdir()
    return env


def test_splash_exits_quietly_without_display_and_missing_icon(tmp_path):
    ready = tmp_path / "ready"
    began = time.monotonic()
    out = subprocess.run(
        [sys.executable, str(SPLASH), "--icon", str(tmp_path / "missing.png"), "--label", "Demo",
         "--ready-file", str(ready), "--timeout", "30"],
        env=_headless_env(tmp_path), capture_output=True, text=True, timeout=10)
    assert out.returncode == 0
    assert out.stdout == "" and out.stderr == ""
    assert not ready.exists()
    assert time.monotonic() - began < 5


def test_splash_lowers_priority_before_gtk_work(monkeypatch):
    calls = []
    monkeypatch.setattr(splash.os, "nice", lambda n: calls.append(("nice", n)))
    monkeypatch.setattr(splash, "run", lambda argv: calls.append(("run", argv)) or 0)
    assert splash.main(["--label", "Demo"]) == 0
    assert calls == [("nice", splash.SPLASH_NICE), ("run", ["--label", "Demo"])]
    assert splash.SPLASH_NICE > 0
