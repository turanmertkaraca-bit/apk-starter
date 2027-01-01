"""microG: GmsCore, GsfProxy and microG Companion, set up like Aurora Store: downloaded from the official microG F-Droid repository,
checked, installed (Spec 15).

ATL loads Play Services into the app's own process from its installed APKs, which the starter points to apps/
(ATL_INSTALLED_APKS_DIR, as for app stores), and gives them the data folder <ANDROID_APP_DATA_DIR>/<package>.apk_.
So the installed microG APKs sit in apps/ (as on Android, Play Services count as installed), and every app, which has
its own ANDROID_APP_DATA_DIR here, links to ONE shared data folder per microG package: the folder microG uses when
it is started itself (its settings), so a login or registration there is seen by every app."""
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from .apkinfo import ApkInfo, read_apk_info
from .errors import IncompleteDownload, StarterError
from .i18n import _
from .paths import Paths


def apksig_verify(path: Path):
    """Signature check without importing apksig (and zipfile/zlib) on normal app starts."""
    from . import apksig
    return apksig.verify(path)


def _get(url: str, limit: int, sink) -> None:
    """Default HTTP fetch: aurora (urllib, http.client, ssl) is only loaded when microG is downloaded."""
    from . import aurora
    return aurora._get(url, limit, sink)


def __getattr__(name):
    # tests and callers patch microg.apksig; keep that attribute available without paying its import at startup
    if name == "apksig":
        from . import apksig
        globals()[name] = apksig
        return apksig
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

GMS = "com.google.android.gms"
GSF = "com.google.android.gsf"
# microG Companion: microG's Play Store stand-in (licensing for Play apps, Play Integrity, installing for Aurora)
VENDING = "com.android.vending"
SERVICES = (GMS, GSF, VENDING)
INDEX = "https://microg.org/fdroid/repo/index-v1.json"
APK_URL = "https://microg.org/fdroid/repo/{apk}"
# GmsCore and Companion are signed (APK signature v2) by the NOGAPPS Project; checked 3.11.2026 for 0.3.17.252432
# (252432034), for Companion 22.11.2026 with 0.3.18.40226 (84022636).
SIGNER = "9bd06727e62796c0130eb6dab39b73157451582cbd138e86c468acc395d14165"
# GsfProxy 8 (2016, final) has only a v1 signature: its file checksum is pinned instead (same signer, per the index)
PINNED_SHA256 = {GSF: "86891b174301f06a1c84187b545a0a2a57044c6b768f3e84e865908743349692"}
MAX_SIZE = {GMS: 200 << 20, GSF: 1 << 20, VENDING: 32 << 20}
SIGNED = (GMS, VENDING)
APK_NAME = re.compile(r"[A-Za-z0-9._-]+\.apk")


def installed(paths: Paths) -> bool:
    """microG is set up: GmsCore as an app (list, menu entry), GsfProxy and Companion in apps/."""
    return paths.meta(GMS).is_file() and paths.apk(GSF).is_file() and paths.apk(VENDING).is_file()


def _entry(index: bytes, pkg: str) -> dict:
    try:
        versions = json.loads(index)["packages"][pkg]
        best = max(versions, key=lambda v: v["versionCode"])
        name, digest, code = best["apkName"], best["hash"], best["versionCode"]
        ok = best.get("hashType") == "sha256" and APK_NAME.fullmatch(name) and re.fullmatch(r"[0-9a-f]{64}", digest)
        if not ok or not isinstance(code, int):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise StarterError(_("the microG repository lists no usable version of {package}").format(package=pkg)) \
            from None
    return {"apk": name, "sha256": digest, "code": code}


INDEX_TRIES = 3


def _index(fetch: Callable[[str, int, Callable[[bytes], None]], None]) -> bytes:
    """The repository index, complete: a cut-off download (connection closed early, or JSON that does not parse) is
    fetched again, up to INDEX_TRIES times, and then reported as incomplete, not as a missing version."""
    for attempt in range(INDEX_TRIES):
        index = bytearray()
        try:
            fetch(INDEX, 8 << 20, index.extend)
            json.loads(index)
            return bytes(index)
        except (IncompleteDownload, ValueError):    # ValueError: JSON cut off (UnicodeDecodeError is one too)
            if attempt + 1 < INDEX_TRIES:
                time.sleep(attempt + 1)
    raise StarterError(_("the microG repository index was downloaded incompletely {tries} times; "
                         "check the connection and try again").format(tries=INDEX_TRIES))


def download(pkg: str, dest: Path, fetch: Callable[[str, int, Callable[[bytes], None]], None] | None = None,
             signer: str = SIGNER) -> ApkInfo:
    """The newest APK of `pkg` from the microG repository into dest, checked: SHA-256 of the file (from the index,
    and pinned for GsfProxy), for GmsCore and Companion also the v2 signature by the NOGAPPS certificate, package name and version."""
    import hashlib
    import urllib.error
    fetch = fetch or _get
    try:
        entry = _entry(_index(fetch), pkg)
        digest = hashlib.sha256()

        def sink(chunk: bytes) -> None:
            digest.update(chunk)
            f.write(chunk)
        with open(dest, "wb") as f:
            fetch(APK_URL.format(apk=entry["apk"]), MAX_SIZE[pkg], sink)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise StarterError(_("cannot download microG from the microG repository: {reason}").format(
            reason=getattr(e, "reason", e))) from None
    if digest.hexdigest() != entry["sha256"] or digest.hexdigest() != PINNED_SHA256.get(pkg, entry["sha256"]):
        raise StarterError(_("the downloaded {package} does not match its checksum; it was not installed").format(
            package=pkg))
    if pkg in SIGNED:
        found = apksig_verify(dest).cert_sha256
        if found != signer:
            raise StarterError(_("the downloaded microG is not signed by the NOGAPPS Project (certificate {found}); "
                                 "it was not installed").format(found=found))
    info = read_apk_info(dest)
    if info.package != pkg or info.version_code != entry["code"]:
        raise StarterError(_("the downloaded file is not {package} {code}").format(package=pkg, code=entry["code"]))
    return info


def setup(paths: Paths, env: Mapping[str, str], lang: str | None, report: Callable[[str], None],
          warn: Callable[[str], None],
          fetch: Callable[[str, int, Callable[[bytes], None]], None] | None = None) -> ApkInfo:
    """Download and install what is missing: GmsCore as «microG settings» (list and menu entry), GsfProxy and
    Companion into apps/ only (Companion's own launcher activity is disabled; its settings are in «microG settings»).
    Returns GmsCore's app."""
    from .cli import install_files, parts_dir
    info = None
    with parts_dir(paths) as tmp:
        if not installed(paths):
            report(_("Downloading microG…"))
        # GsfProxy and Companion first: installing GmsCore fails at its menu entry when the launcher portal is
        # missing or refused
        for pkg in (GSF, VENDING):
            if not paths.apk(pkg).is_file():
                apk = Path(tmp) / f"{pkg}.apk"
                download(pkg, apk, fetch)
                paths.apps_dir().mkdir(parents=True, exist_ok=True)
                part = paths.apk(pkg).with_name(f"{pkg}.apk.{os.getpid()}.tmp")
                part.write_bytes(apk.read_bytes())
                os.replace(part, paths.apk(pkg))    # a dangling link from an older build is replaced, not followed
        if not paths.meta(GMS).is_file():
            apk = Path(tmp) / f"{GMS}.apk"
            download(GMS, apk, fetch)
            info = install_files(paths, [apk], lang, env, report, warn, label=_("microG settings"))
    # GsfProxy and Companion were copied into apps/ above without going through install_files: compile them too,
    # so ART does not auto-compile them with the speed filter inside the first app that loads Play Services.
    from . import dexopt
    from .cli import _compile_and_unpack
    for service in (GSF, VENDING):
        service_apk = paths.apk(service)
        if not service_apk.is_file():
            continue
        compiled = dexopt.app_filter(paths, str(service_apk)) is not None
        natives = dexopt.natives_ready(paths, service, service_apk)
        if compiled and natives:
            continue
        try:
            if compiled:
                dexopt.ensure_natives(paths, service, service_apk)
            else:
                dexopt.ensure_runtime(paths, env, report)
                _compile_and_unpack(paths, env, service, service_apk, dexopt.QUICK)
        except (StarterError, OSError) as e:
            warn(_("{app} could not be prepared in advance: {reason}").format(
                app=service_apk.name, reason=e))
    return info or read_apk_info(paths.apk(GMS), lang)


def _symlink(link: Path, target: Path) -> None:
    try:
        if link.is_symlink():
            if link.readlink() == target:
                return
            link.unlink()
        elif link.exists():
            return                  # a real file or folder: leave it alone
    except OSError:
        pass                        # e.g. unreadable parent/link: try to create the link below
    try:
        link.symlink_to(target)
    except FileExistsError:
        pass


def link_into(paths: Paths, pkg: str) -> None:
    """Make microG visible to `pkg` (before ATL starts it): the data folders of the installed microG packages."""
    base = paths.data(pkg)
    for mpkg in SERVICES:
        if mpkg == pkg or not paths.apk(mpkg).is_file():
            continue
        name = f"{mpkg}.apk_"
        shared = paths.data(mpkg) / name
        link = base / name
        try:
            if link.is_symlink() and link.readlink() == shared and shared.is_dir():
                continue                            # already linked: no mkdir per start
        except OSError:
            pass                                    # unreadable link info: fall through and (re)create it
        shared.mkdir(parents=True, exist_ok=True)
        _symlink(link, shared)
