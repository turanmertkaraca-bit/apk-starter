"""Command line: start an APK, install/list/remove menu entries."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from pathlib import Path

from .apkinfo import APK_SUFFIXES, PACKAGE_RE, ApkInfo, is_apk_file, is_bundle, read_apk_info, read_icon
from .errors import ApkError, NoMenuEntry, SignatureConflict, StarterError, UsageError, describe_error
from .i18n import _
from . import dexopt, i18n
from .launch import (DEFAULT_SIZE, build_command, build_env, cached_apk_info, parse_size, prepare_apk,
                     remember_size, remembered_size, sdk_for)
from .paths import PROFILE_RE, Paths, apply_profile
from .settings import load_settings
from .run import (read_build_info, run_atl)

VERSION = "0.9.7"
COMPILE_GRACE_S = 20.0      # how long the end of the app waits for the full compile that runs in the background
BACKGROUND_COMPILE_DELAY_S = 30.0   # leave the first seconds of an app to its own startup and first frames
RELAY_ENV = "APK_STARTER_RELAY"   # isolation.RELAY_ENV: keep this module free of the isolation/network imports
APP_ID = "io.github.Jimbambuli.ApkStarter"
# A test build's menu entries and windows are its own (profile), so they do not replace those of stable.
_PROFILE = os.environ.get("APK_STARTER_PROFILE", "")
ENTRY_PREFIX = f"{APP_ID}.{_PROFILE}" if PROFILE_RE.fullmatch(_PROFILE) else APP_ID
# The AppImage (packaging/appimage/apprun.py) sets APK_STARTER_ENTRY_SUFFIX: its menu entries, icons and window ids
# then differ from the Flatpak's, which keeps its own on the same desktop. Data folders are not affected.
_SUFFIX = os.environ.get("APK_STARTER_ENTRY_SUFFIX", "")
if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", _SUFFIX):
    ENTRY_PREFIX = f"{ENTRY_PREFIX}.{_SUFFIX}"
RUN_REF = f"{APP_ID}//{_PROFILE}" if PROFILE_RE.fullmatch(_PROFILE) else APP_ID     # its Flatpak branch
# The portal's menu entries run the current branch (no --branch), so a test build makes none: its apps start from
# its own window.
MENU_ENTRIES = RUN_REF == APP_ID
VALUE_OPTIONS = ("--sdk", "--size", "--uri", "--install", "--install-request", "--remove", "--uninstall-request", "--details")
DISPLAY_VARS = ("WAYLAND_DISPLAY", "DISPLAY")
SPLASH_TIMEOUT_S = 30.0
NO_SPLASH_ENV = "APK_STARTER_NO_SPLASH"


def __getattr__(name):
    if name in ("diag", "isolation", "splits"):
        import importlib
        module = importlib.import_module(f".{name}", __package__)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _scan(argv: list[str]) -> tuple[list[str], str | None, Path | None, int]:
    """Options before the first positional (or `--`): returns (kept options, diagnose level "debug", "debug-full" or
    None, its folder, index of the tail)."""
    kept: list[str] = []
    level: str | None = None
    target: Path | None = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--" or not tok.startswith("-"):
            break
        name, eq, value = tok[2:].partition("=")
        if name in ("debug", "debug-full") and tok.startswith("--"):
            if eq and not value:
                raise UsageError(_("--{option}= needs a folder name").format(option=name))
            level, target = name, Path(value) if value else None
        elif tok in VALUE_OPTIONS:
            kept += argv[i:i + 2]
            i += 1
        else:
            kept.append(tok)
        i += 1
    return kept, level, target, i


def split_diag_option(argv: list[str]) -> tuple[list[str], str | None, Path | None]:
    kept, level, target, i = _scan(argv)
    return kept + argv[i:], level, target


def resolve_target(paths: Paths, target: str) -> Path:
    if Path(target).is_file():
        return Path(target)
    if "/" not in target and PACKAGE_RE.fullmatch(target) and paths.apk(target).is_file():
        return paths.apk(target)
    if "/" in target or target.lower().endswith(APK_SUFFIXES):
        raise ApkError(
            _("cannot read {file}: no such file (inside the Flatpak sandbox only paths passed with "
              "--file-forwarding are visible: {command})").format(
                file=target, command=f"flatpak run --file-forwarding {RUN_REF} @@ FILE @@"))
    raise UsageError(_("not installed: {package}").format(package=target))


def native_notice(paths: Paths, env: Mapping[str, str]) -> str | None:
    """Once: a native build (native/, no Flatpak) says that the apps run without a sandbox."""
    marker = paths.data_home / "native-notice-shown"
    if env.get("APK_STARTER_NATIVE") != "1" or marker.exists():
        return None
    with contextlib.suppress(OSError):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    return _("This APK Starter is not a Flatpak: apps run without a sandbox, with all the rights of your user "
             "account (your files, the network, the devices). Install only apps you trust.")


def _desktop_id(pkg: str) -> str:
    return f"{ENTRY_PREFIX}.{pkg}.desktop"


def _write_atomic(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


@contextlib.contextmanager
def package_lock(paths: Paths, pkg: str) -> Iterator[None]:
    """Serialise install/remove/clear of one package across processes (command line and window)."""
    f = paths.lock(pkg)
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def _install_splits(paths: Paths, pkg: str, parts: tuple[tuple[str, Path], ...]) -> None:
    """The configuration parts as <pkg>.splits/split_<name>.apk; replaces the parts of an earlier install."""
    import shutil
    dest = paths.splits_dir(pkg)
    old = dest.with_name(f"{dest.name}.{os.getpid()}.old")
    if parts:
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        for name, src in parts:
            shutil.copyfile(src, tmp / paths.split_apk(pkg, name).name)
        if dest.exists():
            os.replace(dest, old)
        os.replace(tmp, dest)
    elif dest.exists():
        os.replace(dest, old)
    shutil.rmtree(old, ignore_errors=True)


def rename_old_splits(paths: Paths, pkg: str) -> list[Path]:
    """Parts an older starter (up to 0.9.6) stored as <name>.apk get Android's name split_<name>.apk; the split name
    comes from each part's manifest. A part that cannot be read stays as it is (ATL reports it at the start).
    Returns the installed split parts (so the caller needs no second directory scan)."""
    parts = paths.installed_splits(pkg)
    if not any(not f.name.startswith("split_") for f in parts):
        return parts                        # common case: do not import splits/axml/zipfile just to do nothing
    from . import splits
    with package_lock(paths, pkg):
        for f in paths.installed_splits(pkg):
            try:
                split = splits.read_part(f)[1]
            except ApkError:
                continue
            if split is not None and f != (new := paths.split_apk(pkg, split)) and not new.exists():
                os.replace(f, new)
    return paths.installed_splits(pkg)


def check_signer(paths: Paths, info: ApkInfo) -> None:
    """Like Android: an update must be signed like the installed app, whatever offers it (an app store, a file).
    An installed app without a readable signature is not compared."""
    from . import apksig
    installed = paths.apk(info.package)
    if not installed.is_file() or os.path.samefile(info.path, installed):
        return
    try:
        old = apksig.signers(installed)
    except ApkError:
        return
    if old and apksig.signers(info.path) != old:
        raise SignatureConflict(_("Different signature – not installed"))


def install_app(paths: Paths, info: ApkInfo, parts: tuple[tuple[str, Path], ...] = (),
                installer: str | None = None) -> None:
    """`installer`: the app store that installed the app through ATL (ATL_INSTALLER_PACKAGE); ATL reports it as
    the app's installer (PackageManager.getInstallSourceInfo), as Android does. Installed by the user: none."""
    import shutil
    dest = paths.apk(info.package)
    paths.apps_dir().mkdir(parents=True, exist_ok=True)
    if not (dest.exists() and os.path.samefile(info.path, dest)):
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        shutil.copyfile(info.path, tmp)
        os.replace(tmp, dest)
    _install_splits(paths, info.package, parts)
    if info.icon and info.icon.startswith(_PNG_MAGIC):      # the .png file holds PNG data, never an SVG
        _write_atomic(paths.icon(info.package), info.icon)
    else:
        paths.icon(info.package).unlink(missing_ok=True)
    meta = {"package": info.package, "label": info.label, "version_name": info.version_name,
            "version_code": info.version_code, "target_sdk": info.target_sdk, "desktop_id": _desktop_id(info.package),
            "icon_version": ICON_VERSION,
            "share_types": list(info.share_types)}  # ATL's share sheet offers the app for these (ATLLoadedAppManager)
    if installer:
        meta["installer"] = installer               # ATLLoadedAppManager.recordedInstaller()
    _write_atomic(paths.meta(info.package), json.dumps(meta).encode("utf-8"))


ICON_VERSION = 2          # 1 (no entry): SVG kept under the .png name; 2: a real PNG (06489cb, 3db6193)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def refresh_stored_icon(paths: Paths, pkg: str, meta: Mapping, apk_icon: Callable[[], bytes | None]) -> bytes | None:
    """An icon an older starter stored (older ICON_VERSION, or not PNG data under the .png name) is drawn again
    from the app. Returns the new icon when the file changed (a stale file nothing can replace is removed: the
    starter's own icon is used then); None when it was current."""
    f = paths.icon(pkg)
    try:
        data = f.read_bytes()
    except OSError:
        return None
    if meta.get("icon_version", 1) >= ICON_VERSION and data.startswith(_PNG_MAGIC):
        return None
    new = apk_icon()
    if new is not None and not new.startswith(_PNG_MAGIC):
        new = None                          # PNG only: no SVG under a .png name
    if new is not None:
        _write_atomic(f, new)
    else:
        f.unlink(missing_ok=True)
    _write_atomic(paths.meta(pkg), json.dumps({**meta, "icon_version": ICON_VERSION}).encode("utf-8"))
    return new if new is not None else b""


def _stderr(text: str) -> None:
    print(f"apk-starter: {text}", file=sys.stderr, flush=True)


def prepare_installed(paths: Paths, env: Mapping[str, str], info: ApkInfo, report: Callable[[str], None],
                      warn: Callable[[str], None], flt: str = dexopt.FULL) -> None:
    """Install dexopt: runtime, app code and native libraries (in parallel). Small apps get FULL; big APKs get
    speed-profile when they ship a baseline profile (its hot methods compiled once, no JIT at every start), else
    only QUICK (verify + JIT): their FULL compile takes minutes and hundreds of MB of RAM/swap on the tablet (see
    dexopt.preferred_filter). On failure the app still works: ART compiles at the start and ATL unpacks; the
    reason is reported."""
    try:
        dexopt.ensure_runtime(paths, env, report)
        report(_("Preparing {app} for this computer…").format(app=info.label))
        apk = paths.apk(info.package)
        if flt == dexopt.FULL and not dexopt.background_full_allowed(str(apk)):
            flt = dexopt.preferred_filter(str(apk))
        _compile_and_unpack(paths, env, info.package, apk, flt)
    except (StarterError, OSError) as e:
        warn(_("{app} could not be prepared in advance: {reason}").format(app=info.label,
                                                                            reason=describe_error(e)))


def _compile_and_unpack(paths: Paths, env: Mapping[str, str], pkg: str, apk: Path, flt: str,
                        is_urgent: bool = False) -> None:
    """dex2oat and unpacking the native libraries side by side (F181); raises the first failure. The natives
    marker covers the base APK and all its split APKs, and is written only after every part succeeded."""
    import threading
    failed: list[Exception] = []
    def natives() -> None:
        try:
            dexopt.ensure_natives(paths, pkg, apk)       # base + installed split APKs; no-op if marker valid
        except (StarterError, OSError) as e:
            failed.append(e)
    t = threading.Thread(target=natives)
    t.start()
    try:
        dexopt.compile_app(paths, env, str(apk), flt, is_urgent=is_urgent)
    finally:
        t.join()
    if failed:
        raise failed[0]


def install_apk(paths: Paths, apk: Path, lang: str | None, env: Mapping[str, str] | None = None,
                report: Callable[[str], None] = _stderr, warn: Callable[[str], None] = _stderr,
                label: str | None = None) -> ApkInfo:
    """Copy the APK into apps/, compile it for this computer and add a menu entry (DynamicLauncher portal)."""
    return install_files(paths, [apk], lang, env, report, warn, label)


def read_parts(paths: Paths, files: list[Path], lang: str | None, tmp: Path) -> tuple[ApkInfo, splits.SplitSet]:
    """The app of one APK, of a base with its configuration parts, or of a bundle (.apks/.xapk/.apkm/.apkx); only
    the parts for this computer (refused with IncompatibleError if there is no code for it)."""
    from . import splits
    parts = splits.expand(files, tmp)
    if len(parts) == 1:
        info = read_apk_info(parts[0], lang)
        return info, splits.select(splits.SplitSet(info.package, parts[0], ()), info.label)
    s = splits.collect(parts)
    info = read_apk_info(s.base, lang)
    chosen = splits.select(s, info.label)
    if chosen.splits:                               # an app store puts the bitmaps into the density parts
        info = info.replace(icon=read_icon(s.base, [p for _n, p in chosen.splits]) or info.icon)
    return info, chosen


def parts_dir(paths: Paths) -> tempfile.TemporaryDirectory:
    """Where bundles are unpacked while installing (next to the cache, not in a small /tmp)."""
    import tempfile
    paths.cache_home.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="apk-starter-", dir=paths.cache_home)


def install_files(paths: Paths, files: list[Path], lang: str | None, env: Mapping[str, str] | None = None,
                  report: Callable[[str], None] = _stderr, warn: Callable[[str], None] = _stderr,
                  label: str | None = None, flt: str = dexopt.FULL) -> ApkInfo:
    """Install an APK, a split APK (base and parts) or a bundle; `label` replaces the app's own name; `flt` is
    the compiler filter of the install (QUICK when the app is started right after: FULL then follows)."""
    from . import splits
    with parts_dir(paths) as tmp:
        info, parts = read_parts(paths, files, lang, Path(tmp))
        if label:
            info = info.replace(label=label)
        if splits.translated(splits.primary_abi(splits.abis(parts))):
            report(_("{app} contains program code only for ARM processors: it runs translated, which is slower."
                     ).format(app=info.label))
        return install_parts(paths, info, parts.splits, lang, env, report, warn, flt)


def install_parts(paths: Paths, info: ApkInfo, parts: tuple[tuple[str, Path], ...], lang: str | None,
                  env: Mapping[str, str] | None, report: Callable[[str], None] = _stderr,
                  warn: Callable[[str], None] = _stderr, flt: str = dexopt.FULL,
                  installer: str | None = None) -> ApkInfo:
    from . import portal
    with package_lock(paths, info.package):
        check_signer(paths, info)
        install_app(paths, info, parts, installer)
        with contextlib.suppress(OSError):          # the first start then needs not parse the APK (F182)
            cached_apk_info(paths, paths.apk(info.package), lang, lambda p, _l: info.replace(path=p))
        prepare_installed(paths, os.environ if env is None else env, info, report, warn, flt)
        if not MENU_ENTRIES:
            return info
        try:
            if portal.native_entry(info.package, info.label) is None and portal.launcher_entry(info.package):
                return info                         # an update: the portal would ask again, the entry stays
            portal.install_launcher(info.package, info.label, _menu_icon(paths, info.package),
                                    mime_types=menu_mime_types(portal, info))
        except portal.LauncherCancelled:
            pass                                    # no menu entry wanted: it can be added later in the app info
        except portal.PortalUnavailable:
            raise NoMenuEntry(
                _("{app} is installed without a menu entry: the DynamicLauncher portal is not available; "
                  "start the app with: {command}").format(app=info.label,
                                                         command=f"flatpak run {RUN_REF} {info.package}"),
                info) from None
        except StarterError as e:
            raise NoMenuEntry(_("{app} is installed without a menu entry: {reason}").format(
                app=info.label, reason=e), info) from None
    return info


def _menu_icon(paths: Paths, pkg: str) -> bytes:
    """The app's icon as install_app keeps it, else the starter's own."""
    for f in (paths.icon(pkg), paths.default_icon()):
        try:
            return f.read_bytes()
        except OSError:
            continue
    return b""


def has_menu_entry(pkg: str) -> bool | None:
    """Whether the app has a menu entry; None: menu entries cannot be made here (no portal)."""
    from . import portal
    if not MENU_ENTRIES:
        return None
    try:
        return portal.launcher_entry(pkg) is not None
    except StarterError:
        return None


def add_menu_entry(paths: Paths, pkg: str, lang: str | None) -> bool:
    """The menu entry of an installed app, made later (no entry was wanted when it was installed, or it was
    removed); False: cancelled in the portal's dialog."""
    from . import portal
    with package_lock(paths, pkg):
        meta = json.loads(paths.meta(pkg).read_text(encoding="utf-8"))
        info = cached_apk_info(paths, paths.apk(pkg), lang, read_apk_info)
        refresh_stored_icon(paths, pkg, meta,           # an icon an older starter stored is drawn again now
                            lambda: read_icon(paths.apk(pkg), paths.installed_splits(pkg)) or info.icon)
        try:
            portal.install_launcher(pkg, meta.get("label") or info.label, _menu_icon(paths, pkg),
                                    mime_types=menu_mime_types(portal, info))
        except portal.LauncherCancelled:
            return False
    return True


def remove_menu_entry(pkg: str) -> None:
    """Only the menu entry: the app stays installed and starts from the starter's window."""
    from . import portal
    portal.uninstall_launcher(pkg)


def microg_hint() -> str:
    return _("In «microG settings» switch on «Google device registration» and «Cloud Messaging». "
             "To sign in: Accounts → Add Google account.")


def setup_microg(paths: Paths, lang: str | None, env: Mapping[str, str] | None = None,
                 report: Callable[[str], None] = _stderr, warn: Callable[[str], None] = _stderr) -> ApkInfo:
    """Download microG from its official repository, check it and install it («microG settings» in the list)."""
    from . import microg
    return microg.setup(paths, os.environ if env is None else env, lang, report, warn)


def list_installed(paths: Paths) -> list[dict]:
    out = []
    for f in paths.apps_dir().glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("package"), str):
                out.append(d)
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda d: d["package"])


def data_size(paths: Paths, pkg: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(paths.data(pkg)):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _delete_data(paths: Paths, pkg: str) -> None:
    import shutil
    try:
        shutil.rmtree(paths.data(pkg), ignore_errors=False)
    except FileNotFoundError:
        pass
    except OSError as e:
        raise StarterError(_("cannot remove {folder}: {reason}").format(folder=paths.data(pkg),
                                                                         reason=e.strerror)) from None


def clear_data(paths: Paths, pkg: str) -> None:
    """Delete the app data; the app stays installed."""
    with package_lock(paths, pkg):
        _delete_data(paths, pkg)


def remove_app(paths: Paths, pkg: str, purge: bool) -> list[str]:
    """Remove the app even when the portal fails (else it could never be removed); returns warnings."""
    import shutil
    from . import portal
    warnings = []
    with package_lock(paths, pkg):
        if not paths.meta(pkg).exists() and not paths.apk(pkg).exists():
            raise UsageError(_("not installed: {package}").format(package=pkg))
        try:
            if MENU_ENTRIES:
                portal.uninstall_launcher(pkg)
        except portal.PortalUnavailable:
            warnings.append(_("the DynamicLauncher portal is not available; the menu entry was not removed"))
        except StarterError as e:
            warnings.append(_("the menu entry was not removed: {reason}").format(reason=e))
        for f in (paths.apk(pkg), paths.meta(pkg), paths.icon(pkg), paths.started(pkg), paths.launch_dir() / f"{pkg}.apk"):
            f.unlink(missing_ok=True)
        shutil.rmtree(paths.splits_dir(pkg), ignore_errors=True)
        if purge:
            _delete_data(paths, pkg)
    return warnings


def remove_all(paths: Paths, purge: bool) -> tuple[list[str], list[str]]:
    """Remove every app, going on after a failure; returns (warnings, errors)."""
    pkgs = {d["package"] for d in list_installed(paths)} | {f.stem for f in paths.apps_dir().glob("*.apk")}
    warnings, errors = [], []
    for pkg in sorted(pkgs):
        if PACKAGE_RE.fullmatch(pkg):
            try:
                warnings += remove_app(paths, pkg, purge)
            except (StarterError, OSError) as e:
                errors.append(describe_error(e))
    return warnings, errors


def lang_from_env(env: Mapping[str, str]) -> str | None:
    raw = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or ""
    lang = raw.replace("@", ".").split(".")[0].split("_")[0]
    return lang.lower() if lang.isalpha() and lang not in ("C", "POSIX") else None


def _terminal_columns() -> int:
    """shutil.get_terminal_size().columns without importing shutil (argparse imports it for every formatter;
    on a start with an interactive terminal that is ~20 ms of stdlib imports before ATL)."""
    try:
        columns = int(os.environ.get("COLUMNS", ""))
        if columns > 0:
            return columns
    except ValueError:
        pass
    try:
        columns = os.get_terminal_size(sys.__stdout__.fileno()).columns
        if columns > 0:
            return columns
    except (OSError, ValueError, AttributeError):
        pass
    return 80


def _parser():
    import argparse
    argparse._ = _               # argparse's own strings through the cached catalog (gettext.gettext re-searches per call)

    class _Formatter(argparse.HelpFormatter):
        def __init__(self, prog, indent_increment=2, max_help_position=24, width=None):
            if width is None:
                width = _terminal_columns() - 2
            super().__init__(prog, indent_increment, max_help_position, width)

    p = argparse.ArgumentParser(
        prog="apk-starter", allow_abbrev=False, formatter_class=_Formatter,
        usage="%(prog)s [--debug[=DIR] | --debug-full[=DIR]] [--sdk N] [--size WxH] [--] [APK|PACKAGE] [ATL-ARGS...]\n"
              "       %(prog)s --install APK | --list | --remove PACKAGE [--purge] | --remove-all [--purge]\n"
              "       %(prog)s --version\n"
              "       %(prog)s            " + _("(no arguments: open the management window)"),
        description=_("Start Android apps (APK) with Android Translation Layer."))
    p.add_argument("--debug", nargs="?", const=True, metavar="DIR",
                   help=_("record the app for atl-doctor: exceptions, ATL stub calls, time line, view trees, "
                          "clicks and typed text, verbose log; afterwards one archive "
                          "cleaned of personal data (default: logs/<package>-<time>.tar.gz); use --debug=DIR"))
    p.add_argument("--debug-full", nargs="?", const=True, metavar="DIR",
                   help=_("like --debug, but the archive keeps everything in plain text, passwords and personal "
                          "data and screenshots included (name ends in -FULL): do not pass it on"))
    p.add_argument("--sdk", type=int, metavar="N", help=_("override the SDK level passed to ATL"))
    p.add_argument("--size", metavar="WxH", help=_("window size (remembered per app)"))
    p.add_argument("--uri", metavar="URI", help=_("open a link in the app (the menu entry passes it)"))
    p.add_argument("--purge", action="store_true", help=_("with --remove/--remove-all: also delete the app data"))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--install", metavar="APK", help=_("install the APK and add a menu entry; a split APK: the base "
                                                      "and its parts, or one .apks/.xapk/.apkm/.apkx file"))
    g.add_argument("--install-request", metavar="APK", help=argparse.SUPPRESS)  # from an app store, via ATL
    g.add_argument("--uninstall-request", metavar="PACKAGE", help=argparse.SUPPRESS)  # likewise
    g.add_argument("--details", metavar="PACKAGE", help=argparse.SUPPRESS)  # an app's settings: the window
    g.add_argument("--setup-microg-window", action="store_true", help=argparse.SUPPRESS)  # microG offered: the window
    g.add_argument("--setup-aurora", action="store_true",
                   help=_("download Aurora Store from F-Droid, check its signature and install it"))
    g.add_argument("--list", action="store_true", help=_("list installed apps"))
    g.add_argument("--remove", metavar="PACKAGE", help=_("remove an installed app"))
    g.add_argument("--remove-all", action="store_true",
                   help=_("remove all installed apps and their menu entries (before uninstalling the Flatpak)"))
    g.add_argument("--version", action="store_true", help=_("show the version and exit"))
    g.add_argument("--setup-microg", action="store_true", help=_("download microG from its repository, check it and install it (Google services for the apps)"))
    return p


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    if env.get(RELAY_ENV):                          # in an app's sandbox: ATL's request goes to the Starter
        from . import isolation
        try:
            return isolation.relay(argv, env)
        except OSError as e:
            print(f"apk-starter: {describe_error(e)}", file=sys.stderr)
            return 1
    if isinstance(env, MutableMapping):
        apply_profile(env)
        i18n.follow_desktop(env)
    i18n.setup(Paths.from_env(env).prefix)
    try:
        return _main(argv, env)
    except StarterError as e:
        print(f"apk-starter: {describe_error(e)}", file=sys.stderr)
        return e.code
    except OSError as e:
        print(f"apk-starter: {describe_error(e)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except SystemExit as e:                     # parser.error() after parsing
        return e.code if isinstance(e.code, int) else 1


def _main(argv: list[str], env: Mapping[str, str]) -> int:
    kept, level, target, i = _scan(argv)
    tail = argv[i:]
    if tail[:1] == ["--"]:
        tail = tail[1:]
    parser = _parser()
    try:
        args = parser.parse_args([a for a in kept if a != "--"])
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 0
    uri_option = args.uri is not None
    if args.uri and not tail and ":" not in args.uri:
        # a menu entry started without a link: the desktop drops its %u, so "--uri %u PKG" arrives as "--uri PKG"
        # (GLib, KDE). As Android's launcher intent (no data), that starts the app itself.
        tail, args.uri = [args.uri], None
    mode = (args.install or args.install_request or args.setup_aurora or args.setup_microg or args.list or args.remove
            or args.remove_all or args.version)
    more = tail if (args.install or args.install_request) else []       # the further parts of a split APK
    if mode and ((tail and not more) or level is not None or args.sdk is not None or args.size or args.uri):
        parser.error(_("--install, --list, --remove, --remove-all and --version take no other arguments"))
    if args.purge and not (args.remove or args.remove_all):
        parser.error(_("--purge only works with --remove or --remove-all"))
    paths = Paths.from_env(env)

    if args.version:
        b = read_build_info(paths.build_info())
        print(f"apk-starter {VERSION} (ATL {b['atl_commit'][:12]}, ART {b['art_commit'][:12]})")
        return 0
    if args.list:
        for d in list_installed(paths):
            print("\t".join(" ".join(str(d.get(k) or "").split()) for k in ("package", "label", "version_name")))
        return 0
    if args.remove:
        for w in remove_app(paths, args.remove, args.purge):
            print(f"apk-starter: {w}", file=sys.stderr)
        return 0
    if args.remove_all:
        warnings, errors = remove_all(paths, args.purge)
        for line in warnings + errors:
            print(f"apk-starter: {line}", file=sys.stderr)
        return 1 if errors else 0
    if args.install:
        install_files(paths, [Path(args.install), *map(Path, more)], lang_from_env(env), env)
        return 0
    if args.setup_microg:
        setup_microg(paths, lang_from_env(env), env)
        print(microg_hint())
        return 0
    if args.setup_aurora:
        from . import aurora
        aurora.setup(paths, env, _stderr, _stderr)
        return 0
    if args.install_request:
        from . import install_request
        return install_request.run(paths, env, [Path(args.install_request), *map(Path, more)])
    if args.uninstall_request:
        from . import install_request
        return install_request.run_uninstall(paths, env, args.uninstall_request)
    if args.details:
        from . import gui
        return gui.run(paths, env, show=args.details)
    if args.setup_microg_window:
        from . import gui
        return gui.run(paths, env, setup_microg=True)
    if not tail and level is None and args.sdk is None and not args.size:
        if not any(env.get(v) for v in DISPLAY_VARS):
            parser.error(_("no APK given and no display for the window"))
        from . import gui
        return gui.run(paths, env)
    if not tail:
        parser.error(_("no APK given"))
    if (level is None and target is None and args.sdk is None and not args.size and not uri_option
            and len(tail) == 1 and Path(tail[0]).is_file() and is_apk_file(tail[0])):
        # clicking/opening a package file: the focused package-installer flow, not a launcher
        from . import package_installer
        return package_installer.run(paths, env, [Path(tail[0])])
    return _start(paths, args, level, target, tail, env)


class _Splash:
    """The splash helper of one start. close() tells it to end (ready file), waits briefly, terminates it if
    needed and removes the temporary ready file."""

    def __init__(self, ready: Path, proc: subprocess.Popen):
        self.ready = ready
        self.proc = proc
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):
            self.ready.touch(exist_ok=True)
        proc = self.proc
        try:
            running = proc.poll() is None
        except Exception:
            running = False
        if running:
            try:
                proc.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=0.5)
                except Exception:
                    pass
            except Exception:
                pass
        with contextlib.suppress(OSError):
            self.ready.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            self.ready.parent.rmdir()


def _env_truthy(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _start_splash(paths: Paths, env: Mapping[str, str], info: ApkInfo,
                  child_env: MutableMapping[str, str]) -> _Splash | None:
    """Show the splash while ATL boots (desktop/CLI start on a display). GUI starts already pass ATL_READY_FILE
    (the window shows «Starting…» in the app row), so they keep their path and get no second splash."""
    if env.get("ATL_READY_FILE") or not any(env.get(v) for v in DISPLAY_VARS) \
            or _env_truthy(env, NO_SPLASH_ENV):
        return None
    ready = paths.cache_home / "apk-starter" / "splash" / f"{os.getpid()}-{info.package}.ready"
    try:
        ready.unlink(missing_ok=True)
        ready.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    cmd = [sys.executable, str(Path(__file__).with_name("splash.py")),
           "--icon", str(paths.icon(info.package)),
           "--label", info.label or info.package,
           "--ready-file", str(ready),
           "--timeout", str(SPLASH_TIMEOUT_S)]
    try:                                            # the starter's own env: the helper needs no ATL libraries
        proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            ready.unlink(missing_ok=True)
        return None
    child_env["ATL_READY_FILE"] = str(ready)
    return _Splash(ready, proc)


def _start(paths: Paths, args, level: str | None, into: Path | None, tail: list[str],
           env: Mapping[str, str]) -> int:
    target, atl_args = tail[0], tail[1:]
    if notice := native_notice(paths, env):
        _stderr(notice)
    if args.uri:                                    # empty: the menu entry started without a link
        atl_args = [f"--uri={args.uri}", *atl_args]
    apk = resolve_target(paths, target)
    lang = lang_from_env(env)
    if is_bundle(apk):
        # a bundle passed with launch options (--size, --debug, ...): inspect it through its parts, never as a raw
        # zip (read_apk_info rejects bundles); then install like any other package file and start the app
        from . import splits
        try:
            with parts_dir(paths) as tmp:
                info, _parts = read_parts(paths, [apk], lang, Path(tmp))
        except splits.IncompatibleError as e:
            from . import install_request
            install_request.tell(describe_error(e), env)
            raise
    else:
        info = cached_apk_info(paths, apk, lang, read_apk_info)
    if apk != paths.apk(info.package):
        # no start without an install: a package file is installed the first time and again when it is another
        # version than the installed one; otherwise the installed app starts
        from . import splits
        own = paths.apk(info.package)
        mine = cached_apk_info(paths, own, lang, read_apk_info) \
            if paths.meta(info.package).is_file() and own.is_file() else None
        if mine is None or (mine.version_code, mine.version_name) != (info.version_code, info.version_name):
            try:                                    # this app first: QUICK is all the start needs, FULL follows
                with dexopt.urgent(paths, str(paths.apk(info.package))):
                    install_files(paths, [apk], lang, env, flt=dexopt.QUICK)
            except NoMenuEntry as e:                # installed all the same: start it, the menu entry is optional
                _stderr(str(e))
            except splits.IncompatibleError as e:   # a double click has no terminal: say it in a window
                from . import install_request
                install_request.tell(describe_error(e), env)
                raise
        apk = paths.apk(info.package)
        info = cached_apk_info(paths, apk, lang, read_apk_info)
    if args.size:
        size = parse_size(args.size)
    else:
        size = remembered_size(paths, info.package) or DEFAULT_SIZE
    settings = load_settings(paths.settings())
    mine = settings.app(info.package)
    if level is None:                               # «Debug» / «Debug full» ticked for this app in the window: every start
        level = "debug-full" if mine.debug_full else "debug" if mine.debug else None
    debug_dir = None
    if level is not None:                           # a normal start writes no log
        from datetime import datetime
        from . import diag
        debug_dir = into or diag.default_debug_dir(paths, info.package, datetime.now().astimezone())
    apk_path = prepare_apk(paths, info)
    if apk_path == paths.apk(info.package):
        parts = rename_old_splits(paths, info.package)
    else:
        parts = []
    app_id = f"{ENTRY_PREFIX}.{info.package}"
    if info.gecko_gpu:                              # Firefox & Co.: pages only without Gecko's GPU process
        from . import gecko
        try:
            gecko.no_gpu_process(paths.data(info.package) / f"{info.package}.apk_")
        except OSError as e:
            _stderr(_("cannot write {file}: {reason}").format(file=e.filename, reason=e.strerror or e))
    if args.size:
        remember_size(paths, info.package, size)
    uses_gms = info.uses_gms or info.package in ("com.google.android.gms", "com.google.android.gsf",
                                                   "com.android.vending")
    ended: dict = {}
    splash: _Splash | None = None
    profile: Path | None = None
    microg_profiles: list[Path] = []
    try:
        # Hold the urgent mark for the whole app run, not only its preparation: while an Android app is open
        # on the low-RAM tablet no background dex2oat competes with it (running idle compiles are SIGSTOPped
        # and resume after it closes).
        with dexopt.urgent(paths, str(apk_path)):
            _prepare_start(paths, env, info.package, apk_path, prepare_microg=uses_gms, urgent_held=True)
            try:                                    # after preparation: an APK update drops the old profile first
                profile = dexopt.launch_profile(paths, str(apk_path))
            except (StarterError, OSError):
                profile = None
            try:
                if uses_gms:                        # seed/validate microG profiles loaded into the app's process
                    microg_profiles = dexopt.seed_microg_profiles(paths)
                else:                               # only already validated profiles; never expose unseeded files
                    microg_profiles = dexopt.active_microg_profiles(paths)
            except (StarterError, OSError):
                microg_profiles = []
            # Re-validate the natives marker now, after profile seeding: the APK, a split or an extracted
            # library may have changed since _prepare_start, and a stale skip flag would make ATL reuse
            # outdated native libraries. The check is only stats, never opens the APK.
            natives_skip = (dexopt.skip_natives_extraction(paths, info.package, apk_path)
                            if apk_path == paths.apk(info.package) else None)
            cmd = build_command(paths, apk_path, size=size, sdk=sdk_for(info, args.sdk if args.sdk is not None else mine.sdk), atl_args=atl_args,
                                app_id=app_id, splits=parts, profile=profile,
                                profile_args=bool(microg_profiles))
            child_env = build_env(paths, info.package, env, profile=profile, settings=settings,
                                  skip_natives=natives_skip, microg_profiles=microg_profiles)
            if paths.meta(info.package).is_file():  # «last started» in the window
                with contextlib.suppress(OSError):
                    paths.started(info.package).touch()
            if debug_dir is None:                   # normal CLI/desktop start, not a Debug recording
                splash = _start_splash(paths, env, info, child_env)
            if debug_dir is not None:
                rc = diag.record_restarting(paths, cmd, child_env, debug_dir, info.package,
                                            shots=level == "debug-full")
            else:
                isolated = False
                if env.get("APK_STARTER_ISOLATION") == "1":
                    from . import isolation
                    if isolation.enabled(env):      # a sandbox of its own, as Android's user ID per app
                        with isolation.Sandbox(paths, info.package, app_id, env) as sandbox:
                            rc = run_atl(sandbox.command(cmd, child_env), dict(env), None, {}, ended)
                        isolated = True
                if not isolated:
                    rc = run_atl(cmd, child_env, None, {}, ended)
        _tell_crash(env, info.label, rc, ended.get("gpu_lost", False))
        return rc
    finally:
        if splash is not None:
            splash.close()
        if debug_dir is not None:                   # one archive, as soon as the app has ended
            try:
                diag.pack(paths, debug_dir, full=level == "debug-full")
            except StarterError as e:               # the folder stays
                _stderr(str(e))
            diag.prune(paths, info.package)
        elif profile is not None or microg_profiles:  # idle background dexopt with what ProfileSaver learned
            _learn_profile(paths, env, str(apk_path))


def _learn_profile(paths: Paths, env: Mapping[str, str], location: str) -> None:
    """Fold a newly learned runtime profile into the app's speed-profile code after the app ended (idle
    priority, skipped while another app is active or memory is low, aborted if another app starts meanwhile,
    at most every LEARN_PROFILE_MIN_INTERVAL_S after the first; the next exit retries). microG service packages
    loaded into the app's process are compiled the same way when their runtime profile (ATL_PROFILE_DIR) is
    due; each failure is ignored and leaves that package's code as it was."""
    try:
        due = []
        if dexopt.profile_learning_due(paths, location):
            due.append(location)
        for package in dexopt.MICROG_PROFILE_PACKAGES:
            service = str(paths.apk(package))
            if service != location and Path(service).is_file() and dexopt.profile_learning_due(paths, service):
                due.append(service)
        if not due or not dexopt.background_start_allowed(paths, dexopt.PROFILE):
            return
        _stderr(_("Preparing apps for this computer…"))
        for loc in due:
            if not dexopt.background_start_allowed(paths, dexopt.PROFILE):
                break
            try:
                dexopt.compile_app(paths, env, loc, dexopt.PROFILE, idle=True, abort_on_urgent=True)
            except (StarterError, OSError):
                pass
    except (StarterError, OSError):
        pass


def _prepare_start(paths: Paths, env: Mapping[str, str], pkg: str, apk: Path,
                   prepare_microg: bool = True, urgent_held: bool = False) -> bool:
    """Before ATL: runtime if needed (e.g. after a Flatpak update), the app with QUICK if it has no current
    code (direct start, F180), and its native libraries. No FULL compile runs while the app is opening/running:
    on the 1.9 GB tablet a background dex2oat of even a small app competes with the foreground app (games!).
    The management window prepares stale apps when opened (FULL for small apps, speed-profile for large apps with
    a baseline profile); explicit installs compile them the same way. Returns whether ATL may skip native
    extraction (the natives marker was just validated)."""
    location = str(apk)
    dexopt.clean_stale_tmp(paths, env)
    if urgent_held:
        return _prepare_start_urgent(paths, env, pkg, apk, location, prepare_microg)
    with dexopt.urgent(paths, location):
        return _prepare_start_urgent(paths, env, pkg, apk, location, prepare_microg)


def _microg_services(paths: Paths) -> list[tuple[str, Path]]:
    """Installed microG packages (GmsCore, GsfProxy, Companion) that ATL loads into an app process."""
    from . import microg
    out = []
    for service in microg.SERVICES:
        service_apk = paths.apk(service)
        if service_apk.is_file():
            out.append((service, service_apk))
    return out


def _ensure_natives_quietly(paths: Paths, pkg: str, apk: Path) -> bool:
    """One extract_natives pass (skipping files newer than their APK) when the marker is missing or stale:
    bootstraps installs made by an older starter (no marker yet) and repairs a cleared lib dir; cheap no-op once
    the marker is valid. Returns whether ATL may skip native extraction."""
    try:
        return dexopt.ensure_natives(paths, pkg, apk)
    except (StarterError, OSError):
        return False            # ATL extracts on its own when the marker cannot be written


def _prepare_start_urgent(paths: Paths, env: Mapping[str, str], pkg: str, apk: Path, location: str,
                          prepare_microg: bool = True) -> bool:
    try:
        dexopt.ensure_runtime(paths, env, _stderr)
    except (StarterError, OSError) as e:
        _stderr(_("the Android runtime could not be prepared in advance: {reason}").format(reason=describe_error(e)))
        return _ensure_natives_quietly(paths, pkg, apk)
    flt = dexopt.app_filter(paths, location)
    if flt is None:
        try:
            _compile_and_unpack(paths, env, pkg, apk, dexopt.QUICK, is_urgent=True)
        except (StarterError, OSError):
            pass                # ART compiles it at the start and ATL unpacks, as before
        skip_natives = _ensure_natives_quietly(paths, pkg, apk)
    else:
        skip_natives = _ensure_natives_quietly(paths, pkg, apk)
    # ATL loads the installed microG packages into this app's process; if their odex is stale after an ATL
    # update, ART auto-compiles each of them with its default speed filter during startup. Verify them once,
    # before an app that actually uses Google Play services opens; games without GMS skip this entirely.
    if prepare_microg:
        for service, service_apk in _microg_services(paths):
            service_location = str(service_apk)
            if service_location == location:
                continue
            if dexopt.app_filter(paths, service_location) is not None:
                _ensure_natives_quietly(paths, service, service_apk)
                continue
            try:
                _compile_and_unpack(paths, env, service, service_apk, dexopt.QUICK, is_urgent=True)
            except (StarterError, OSError):
                pass
    return skip_natives


def prepare_all(paths: Paths, env: Mapping[str, str], report: Callable[[str], None],
                working: Callable[[dict[str, str]], None] = lambda _w: None) -> list[tuple[str | None, str]]:
    """Window opened after a Flatpak update (or before anything was prepared): runtime and all apps, once;
    then the menu entries get what this starter writes. `working` gets the apps worked on with a short text
    whenever that changes, and {} at the end on every path. Returns the problems (package or None for all,
    text); they are also noted on stderr: ART then compiles at the start, as before."""
    problems: list[tuple[str | None, str]] = []
    try:
        installed = [m["package"] for m in list_installed(paths)]
        if not dexopt.runtime_ready(paths, env):
            working(dict.fromkeys(installed, _("Preparing…")))
        try:
            dexopt.ensure_runtime(paths, env, report)
        except (StarterError, OSError) as e:
            text = _("the Android runtime could not be prepared in advance: {reason}").format(
                reason=describe_error(e))
            _stderr(text)
            problems.append((None, text))
            return problems
        refresh_menu_entries(paths, lang_from_env(env),
                             lambda pkg: working({pkg: _("Updating the menu entry…")}), problems)
        stale = dexopt.stale_installed(paths)
        if stale:
            report(_("Preparing apps for this computer…"))
        _compile_later(paths, env, stale, working)
        return problems
    finally:
        working({})


def menu_mime_types(portal, info: ApkInfo) -> list[str]:
    """MimeType of the menu entry: the links the app opens and the files it takes shared («Open with»)."""
    return portal.link_mime_types(info.link_filters) + portal.share_mime_types(info.share_types)


def _entry_fields(entry: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in entry.splitlines() if "=" in line and not line.startswith("#"))


def refresh_menu_entries(paths: Paths, lang: str | None, renewing: Callable[[str], None] = lambda _p: None,
                         problems: list[tuple[str | None, str]] | None = None) -> list[str]:
    """Once per starter build. Flatpak: entries made through the portal are never made again, each would be a
    portal dialog (PrepareInstall) per app; their Exec (apk-starter [--uri %u] <package>) starts the app with every
    starter, a new icon or MimeType reaches the entry when the user makes it again. Only the stored icon is drawn
    again on disk. Native build and AppImage (entries written directly, no dialog): an entry that differs from
    what this starter writes (MimeType, Exec, e.g. an AppImage under a new file name) is written again with the
    user's Name; removed entries stay removed."""
    from . import portal
    marker = paths.cache_home / "apk-starter" / "menu-entries"
    key = dexopt.runtime_key(paths)
    try:
        if not MENU_ENTRIES or marker.read_text(encoding="utf-8") == key:
            return []
    except OSError:
        pass
    renewed = []
    for meta in list_installed(paths):
        pkg = meta["package"]
        try:
            current = portal.launcher_entry(pkg)
            if current is None:
                continue
            have = _entry_fields(current)
            info = read_apk_info(paths.apk(pkg), lang)
            mime = menu_mime_types(portal, info)
            native = portal.native_entry(pkg, have.get("Name", info.label), mime)
            # an icon an older starter did not find (density parts, adaptive icons)
            def drawn():
                icon = read_icon(paths.apk(pkg), paths.installed_splits(pkg)) or info.icon
                return icon if icon and icon.startswith(_PNG_MAGIC) else None
            new_icon = refresh_stored_icon(paths, pkg, meta, drawn)
            if new_icon is not None:
                new_icon = new_icon or None     # b"": the stale file was removed, the entry gets the default icon
                stale = True
            else:
                stale = False
                new_icon = None if paths.icon(pkg).is_file() else drawn()
            if native is None:                  # portal: on disk only, the entry stays as it is (no dialog)
                if new_icon is not None and not stale:
                    with package_lock(paths, pkg):
                        _write_atomic(paths.icon(pkg), new_icon)
                continue
            if all(have.get(k) == v for k, v in _entry_fields(native).items() if k != "Name") \
                    and new_icon is None and not stale:
                continue
            renewing(pkg)
            with package_lock(paths, pkg):
                if new_icon is not None:
                    _write_atomic(paths.icon(pkg), new_icon)
                icon = paths.icon(pkg).read_bytes() if paths.icon(pkg).is_file() else paths.default_icon().read_bytes()
                portal.install_launcher(pkg, have.get("Name", info.label), icon, mime_types=mime)
            renewed.append(pkg)
        except portal.PortalUnavailable:
            return renewed              # no menu entries without the portal; tried again next time
        except (StarterError, OSError) as e:
            text = _("{app} keeps its old menu entry: {reason}").format(app=meta.get("label", pkg),
                                                                       reason=describe_error(e))
            _stderr(text)
            if problems is not None:
                problems.append((pkg, text))
    with contextlib.suppress(OSError):
        marker.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(marker, key.encode("utf-8"))
    return renewed


def _tell_crash(env: Mapping[str, str], label: str, rc: int, gpu_lost: bool = False) -> None:
    """Started from the menu entry, a crash ends the window without a word: say it in a small window. The
    starter's window says it itself for the apps it starts (APK_STARTER_FROM_WINDOW)."""
    if rc == 0 or env.get("APK_STARTER_FROM_WINDOW"):
        return                                  # normal end: do not load gui_model on every start
    from .gui_model import crash_meaning
    meaning = crash_meaning(True, rc, gpu_lost)
    if meaning is None:
        return
    from . import install_request
    install_request._dialog(env, _("{app} ended unexpectedly.").format(app=label), meaning, [("close", _("Close"))])


def _compile_later(paths: Paths, env: Mapping[str, str], locations: list[str],
                   working: Callable[[dict[str, str]], None] = lambda _w: None,
                   cancel: threading.Event | None = None, delay: float = 0.0) -> None:
    """Like Android's background dexopt: idle priority, renamed into place, a running app keeps its files.
    When an app was just started, wait `delay` seconds first (and give up if it already ended) so the app
    gets the tablet to itself while it starts."""
    if delay > 0:
        if cancel is not None:
            if cancel.wait(delay):
                return
        else:
            import threading
            threading.Event().wait(delay)
    eligible = [loc for loc in locations if dexopt.background_eligible(loc)]
    for i, loc in enumerate(eligible):
        if cancel is not None and cancel.is_set():
            return
        if Path(loc).parent == paths.apps_dir():    # an installed app: its row in the window
            working({Path(l).stem: _("Preparing…") for l in eligible[i:] if Path(l).parent == paths.apps_dir()})
        target = dexopt.preferred_filter(loc)
        if target == dexopt.QUICK or (dexopt.app_filter(paths, loc) == target
                                      and not (target == dexopt.PROFILE and dexopt.profile_learning_due(paths, loc))):
            continue
        try:
            dexopt.compile_app(paths, env, loc, target, idle=True)
        except (StarterError, OSError):
            pass                # stays QUICK (or ART's own); tried again at the next start
