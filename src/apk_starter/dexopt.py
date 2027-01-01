"""Compile ahead of time, like Android's install dexopt (installd/dex2oat, NativeLibraryHelper).

Without this, ART does all of it inside the first start of an app (8.4 s for JW Library): it generates the
boot image, compiles ATL's jars and the app (filter speed), and ATL unpacks the native libraries.
Here the same files are put where ART and ATL look for them, so the first start only loads them:

- runtime (shared by all apps, once per Flatpak build): ART itself (`dalvikvm`, same image location and
  class path as ATL) checks the boot image and api-impl.jar and generates them if missing or invalid;
  ghax.jar is compiled with dex2oat.
- app: dex2oat with the class loader context ATL loads it with (its PathClassLoader, then api-impl.jar), written to a
  temporary directory and renamed into place, so a running app keeps its mapped files.
- native libraries: lib/<abi>/* to <data>/<pkg>/<pkg>.apk_/lib/, newer than the APK, so ATL skips them.

Every path and argument is spelled exactly as ART/ATL spell them (see rundgang/startzeit-2026-11-01):
ART only takes a file whose name and recorded class loader context match its own."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath

from .errors import StarterError
from .i18n import _
from .paths import Paths

FLATPAK_INFO = Path("/.flatpak-info")
# ART's instruction set for this computer's processor (os.uname().machine, like platform.machine()) and the features
# ART passes for it to dex2oat (Runtime::AddCurrentRuntimeFeaturesAsDex2OatArguments:
# InstructionSetFeatures::FromCppDefines() of its build)
ISAS = {"x86_64": ("x86_64", "-ssse3,-sse4.1,-sse4.2,-avx,-avx2,-popcnt"),
        "aarch64": ("arm64", "-a53,-crc,-lse,-fp16,-dotprod")}


def _machine() -> str:
    """This computer's processor name; replaces platform.machine() (~5 ms import saved on every start)."""
    return os.uname().machine


FULL = "speed"          # what ART uses without a filter, i.e. the code quality apps had so far
QUICK = "verify"        # Android's install filter without a profile: no AOT code, 6x faster to make
PROFILE = "speed-profile"  # Android's background filter for an app with an embedded baseline profile
PROFILE_ENTRY = "assets/dexopt/baseline.prof"
PROFILE_META_ENTRY = "assets/dexopt/baseline.profm"
PROFILE_MAGIC = b"pro\x00"     # every ART profile file starts with this (and the format version "010\0")
# ART's compressed profile format v010 (ProfileCompilationInfo::Save in Android 10) starts with a fixed header:
#   magic "pro\0" (4) | version "010\0" (4) | dex file count u8 (1) |
#   uncompressed payload size u32le (4) | compressed payload size u32le (4)
# followed by the zlib stream at byte 17 (the audit of real baseline/runtime profiles confirmed 78 01 there).
# Newer format versions (015+) have a different header layout; ART here writes v010 and we reject unknown layouts.
PROFILE_HEADER_SIZE = 17
# A runtime profile learned by ProfileSaver is folded into the compiled code in idle background dexopt after
# the app ends. Each WhatsApp compile takes ~80 s on the tablet even on two idle threads (its current profile:
# ~800 KB raw / ~160 KB compressed, baseline ~366 KB raw), so small rewrites must not trigger it:
# - the first learned profile is compiled only when it grew by at least 16 KB raw over the embedded baseline
#   (or the snapshot compiled last), skipping ProfileSaver's tiny churn and no-op rewrites;
# - later compiles are at least 6 h apart, and happen then only for another >= 16 KB raw of growth; a smaller
#   real change is still folded in once 48 h have passed (a bounded maximum age, as in Android's periodic
#   background dexopt). 16 KB is a meaningful fraction of a baseline profile (WhatsApp's is ~366 KB) while
#   well above a single session's usual noise; 6 h avoids starting an idle compile after each short session;
#   48 h bounds how long useful new hot code waits when the growth threshold is not reached.
LEARN_PROFILE_FIRST_RAW_DELTA = 16 * 1024
LEARN_PROFILE_RAW_DELTA = 16 * 1024
LEARN_PROFILE_MIN_INTERVAL_S = 6 * 3600
LEARN_PROFILE_MAX_INTERVAL_S = 48 * 3600
# ProfileSaver only ever adds methods, so a runtime profile grows without bound over months (and a larger
# profile makes speed-profile dex2oat slower and its odex larger). After a successful compile of a profile
# bigger than this (raw/decompressed bytes; the current WhatsApp profile is ~809 KB, its baseline ~366 KB),
# the runtime file is atomically reset to the APK's embedded baseline so learning starts fresh; the compiled
# profile is kept as the good-copy fallback. Configurable for tests and future tuning.
PROFILE_RAW_CAP_BYTES = 1_000_000
# microG Play Services packages loaded into another app's process: ATL registers their runtime profiles from
# ATL_PROFILE_DIR, one file per package (<package>.prof); GmsCore and Companion ship a baseline profile.
MICROG_PROFILE_PACKAGES = ("com.google.android.gms", "com.android.vending")
MICROG_PROFILE_ID_SUFFIX = ".apk-id"
STALE_TMP_S = 3600
PAUSE_POLL_S = 0.2      # how often a running compile looks whether an app is being started
_BUILD_INFO_KEY_RE = re.compile(r"build-info-[0-9a-f]{16}")
_APP_KEY_RE = re.compile(r"app-[0-9a-f]{16}")
_API_IMPL_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
# On the 1.9 GB tablet a FULL compile of a large APK (WhatsApp 177 MB: 6+ min, ~800 MB RSS and >1 GB swap on four
# threads) never finished while the app ran, and its memory pressure made the running app slower, not faster.
# Automatic background FULL compiles are only worth it for small apps; big apps keep QUICK (verify + ART's JIT)
# unless they ship a baseline profile, whose hot methods speed-profile compiles in the background (WhatsApp:
# ~85 s and ~250 MB on two idle threads) instead of ART's JIT compiling them again at every start.
BACKGROUND_FULL_MAX_BYTES = 32 << 20
BACKGROUND_MIN_AVAILABLE_MB = 150
BACKGROUND_PROFILE_MIN_AVAILABLE_MB = 300
MEMINFO = Path("/proc/meminfo")


class DexoptError(StarterError):
    pass


def _dex_dir(paths: Paths) -> str:
    # ATL and ART find their jars relative to libart.so: dladdr() path + "/../java/dex", not normalised
    return f"{paths.prefix}/lib/art/../java/dex"


def jar(paths: Paths, name: str) -> str:
    return f"{_dex_dir(paths)}/android_translation_layer/{name}"


def boot_image(paths: Paths) -> str:
    return f"{_dex_dir(paths)}/art/oat/boot.art"


def app_context(paths: Paths) -> str:
    """ATLLoadedApp: PathClassLoader(app.apk[:parts]) whose parent loads api-impl.jar; ghax.jar comes first only with
    ATL_GHAX=1 (ATLToggles, off since ATL 2ed45fdd), which the starter never sets. Another context makes ART reject
    the compiled code and compile the app again at its start."""
    return f"PCL[];PCL[{jar(paths, 'api-impl.jar')}]"


def dalvik_cache(paths: Paths, env: Mapping[str, str] | None = None) -> Path:
    """art_standalone GetDalvikCache(): $ANDROID_DATA/dalvik-cache, else $XDG_CACHE_HOME/art."""
    data = (env if env is not None else os.environ).get("ANDROID_DATA")
    return (Path(data) / "dalvik-cache" if data else paths.cache_home / "art") / ISAS[_machine()][0]


def cache_file(paths: Paths, location: str, env: Mapping[str, str] | None = None) -> Path:
    """GetDalvikCacheFilename()."""
    name = location[1:]
    if not name.endswith((".dex", ".art", ".oat")):
        name += "/classes.dex"
    return dalvik_cache(paths, env) / name.replace("/", "@")


def _vdex(oat: Path) -> Path:
    return oat.with_name(oat.name[:-len(oat.suffix)] + ".vdex")


def _build_info_bytes(paths: Paths) -> bytes:
    try:
        return paths.build_info().read_bytes()
    except OSError:
        return b""


def _file_stamp(path: Path) -> list:
    """Stat identity of a prefix file, without its absolute path: an AppImage mounts the same build at a new
    prefix on every run and its runtime-key.json/app-key.json cache must still hit (the content is compared as
    well)."""
    try:
        st = path.stat()
    except OSError:
        return [None]
    return [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino]


def runtime_key(paths: Paths) -> str:
    """Identity of the compiled runtime and jars, from the pinned component commits in build-info. A Flatpak
    rebuild that only changes the starter's Python code keeps the boot image and app caches; only a runtime
    change (ATL, ART, api-impl) invalidates them. Without build-info, fall back to the Flatpak commit."""
    raw = _build_info_bytes(paths)
    if raw.strip():
        stamp = _file_stamp(paths.build_info())
        text = raw.decode("utf-8", "replace")
        cache = _state_dir(paths) / "runtime-key.json"
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if (isinstance(saved, dict) and saved.get("stamp") == stamp and saved.get("raw") == text
                    and isinstance(saved.get("key"), str) and _BUILD_INFO_KEY_RE.fullmatch(saved["key"])):
                return saved["key"]
        except (OSError, ValueError, TypeError):
            pass
        import hashlib
        key = "build-info-" + hashlib.sha256(raw).hexdigest()[:16]
        with contextlib.suppress(OSError):
            _write(cache, json.dumps({"stamp": stamp, "raw": text, "key": key}))
        return key
    import configparser
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        cp.read(FLATPAK_INFO, encoding="utf-8")
        commit = cp.get("Instance", "app-commit", fallback="")
    except (OSError, configparser.Error, UnicodeError):
        commit = ""
    if commit:
        return commit
    import hashlib
    return "build-info-" + hashlib.sha256(raw).hexdigest()[:16]


def _api_impl_fingerprint(paths: Paths) -> str | None:
    """Hash of the dex files in api-impl.jar (not its zip metadata). ART validates an app odex against the dex
    checksums of the class path it was compiled with (ClassLoaderContext classpath element checksum), so this
    digest is what actually decides whether an app's compiled code is still valid; a native-only ATL rebuild
    with the same Java classes keeps it. Cached by jar size/mtime so normal starts only stat the file."""
    path = Path(jar(paths, "api-impl.jar"))
    try:
        st = path.stat()
    except OSError:
        return None
    # Flatpak deployment sets mtime 0; inode/ctime change when a new deployment replaces the jar
    stamp = f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}"
    cache = _state_dir(paths) / "api-impl.json"
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if (isinstance(saved, dict) and saved.get("stamp") == stamp
                and isinstance(saved.get("digest"), str) and _API_IMPL_DIGEST_RE.fullmatch(saved["digest"])):
            return saved["digest"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        import hashlib
        import zipfile
        digest = hashlib.sha256()
        with zipfile.ZipFile(path) as z:
            names = sorted(n for n in z.namelist() if n.startswith("classes") and n.endswith(".dex"))
            if not names:
                return None
            for name in names:
                digest.update(name.encode("utf-8"))
                digest.update(z.read(name))
        value = digest.hexdigest()[:16]
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError):
        return None
    with contextlib.suppress(OSError):
        _write(cache, json.dumps({"stamp": stamp, "digest": value}))
    return value


def app_key(paths: Paths) -> str:
    """Identity of an app's compiled code: ART's compiler/runtime version (art_commit, bionic_commit) and the
    actual api-impl.jar dex contents that ART checks against the odex class path. Unlike hashing all of build-info
    this keeps app odex files across ATL/Flatpak rebuilds that do not change the Java framework classes, while
    still invalidating them when ART would reject them anyway. Without build-info or api-impl.jar (native builds
    or tests), use the full runtime key."""
    raw = _build_info_bytes(paths)
    if raw.strip():
        fields: dict[str, str] = {}
        for line in raw.decode("utf-8", "replace").splitlines():
            name, sep, value = line.partition("=")
            if sep:
                fields[name.strip()] = value.strip()
        art, bionic = fields.get("art_commit", ""), fields.get("bionic_commit", "")
        api_impl = _api_impl_fingerprint(paths)
        if art and api_impl:
            stamp = _file_stamp(paths.build_info())
            text = raw.decode("utf-8", "replace")
            cache = _state_dir(paths) / "app-key.json"
            try:
                saved = json.loads(cache.read_text(encoding="utf-8"))
                if (isinstance(saved, dict) and saved.get("stamp") == stamp and saved.get("raw") == text
                        and saved.get("api_impl") == api_impl
                        and isinstance(saved.get("key"), str) and _APP_KEY_RE.fullmatch(saved["key"])):
                    return saved["key"]
            except (OSError, ValueError, TypeError):
                pass
            import hashlib
            key = "app-" + hashlib.sha256(f"{art}\n{bionic}\n{api_impl}".encode("utf-8")).hexdigest()[:16]
            with contextlib.suppress(OSError):
                _write(cache, json.dumps({"stamp": stamp, "raw": text, "api_impl": api_impl, "key": key}))
            return key
    return runtime_key(paths)


def memory_available_mb() -> int | None:
    """MemAvailable from /proc/meminfo, None if it cannot be read."""
    try:
        for line in MEMINFO.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def background_full_allowed(location: str) -> bool:
    """Whether an automatic (not user-requested) FULL compile of this app is worthwhile. Big APKs take minutes
    and hundreds of MB of RAM/swap on this tablet; they are kept at QUICK (verify + JIT) instead."""
    try:
        size = os.stat(location).st_size
    except OSError:
        return False
    return 0 < size <= BACKGROUND_FULL_MAX_BYTES


def has_baseline_profile(location: str) -> bool:
    """Whether the APK ships ART's baseline profile (assets/dexopt/baseline.prof)."""
    import zipfile
    try:
        with zipfile.ZipFile(location) as z:
            return PROFILE_ENTRY in z.namelist()
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, ValueError):
        return False


def preferred_filter(location: str) -> str:
    """The compile filter an automatic preparation should give this APK: FULL for small apps; large apps stay
    QUICK (verify + JIT) unless they carry a baseline profile, which makes speed-profile compile just their hot
    methods once instead of JITting them at every start."""
    if background_full_allowed(location):
        return FULL
    if has_baseline_profile(location):
        return PROFILE
    return QUICK


def background_eligible(location: str) -> bool:
    """Whether an automatic (background) compile should prepare this app: small (FULL) or a large app with a
    baseline profile (speed-profile)."""
    return preferred_filter(location) != QUICK


def _background_memory_ok(flt: str) -> bool:
    available = memory_available_mb()
    required = BACKGROUND_PROFILE_MIN_AVAILABLE_MB if flt == PROFILE else BACKGROUND_MIN_AVAILABLE_MB
    return available is None or available >= required


def _state_dir(paths: Paths) -> Path:
    return paths.cache_home / "apk-starter" / "dexopt"


def _marker(paths: Paths) -> Path:
    return _state_dir(paths) / "runtime"


def _state_file(paths: Paths, location: str) -> Path:
    return _state_dir(paths) / (cache_file(paths, location).name + ".json")


@contextlib.contextmanager
def _flock(path: Path, blocking: bool = True) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def _tmp_file(path: Path) -> Path:
    """Atomic-write temp next to `path`; unique per process, call and (monotonic) time, so concurrent writers
    in threads of one process (the window's background work) never share a temp file."""
    return path.with_name(f"{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_file(path)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _urgent_dir(paths: Paths) -> Path:
    return paths.cache_home / "apk-starter" / "locks" / "urgent"


@contextlib.contextmanager
def urgent(paths: Paths, location: str) -> Iterator[None]:
    """The app at `location` is being started or is running: every idle background compile (also of other
    Flatpak instances, which see each other only through files) is paused while this is held, and goes on
    afterwards. A start's own urgent compile (is_urgent) is not paused by it."""
    with _flock(_urgent_dir(paths) / (cache_file(paths, location).name + ".lock"), blocking=False):
        yield


def urgent_active(paths: Paths, own: str | None = None) -> bool:
    """Is an app being started? Not counted: the one at `own` (its compile is the one that is wanted)."""
    for marker in _urgent_dir(paths).glob("*.lock"):
        if own is not None and marker.name == cache_file(paths, own).name + ".lock":
            continue
        with contextlib.suppress(OSError), open(marker, "a") as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    return False


def background_start_allowed(paths: Paths, flt: str = PROFILE) -> bool:
    """Whether an idle background compile may start now: no app is starting/running and enough memory is free."""
    return not urgent_active(paths) and _background_memory_ok(flt)


def _run(cmd: list[str], env: Mapping[str, str], idle: bool = False,
         paused: Callable[[], bool] | None = None,
         abort: Callable[[], bool] | None = None) -> subprocess.CompletedProcess | None:
    """`paused`: asked every PAUSE_POLL_S; while it says yes the program is stopped (SIGSTOP), see urgent().
    `abort`: asked every PAUSE_POLL_S; while it says yes the program is terminated instead of paused and
    None is returned (post-exit profile learning retries at the next exit, never lingering behind an app)."""
    import signal
    import subprocess
    def lower_priority() -> None:
        with contextlib.suppress(OSError, AttributeError):
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
        with contextlib.suppress(OSError):
            os.nice(19)
    if abort is not None and abort():
        return None
    try:
        proc = subprocess.Popen(cmd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, preexec_fn=lower_priority if idle else None)
    except OSError as e:
        raise DexoptError(_("cannot run {program}: {reason}").format(program=cmd[0], reason=e.strerror)) from None
    stopped = False
    poll = paused is not None or abort is not None
    try:
        while True:
            try:
                _out, err = proc.communicate(timeout=PAUSE_POLL_S if poll else None)
                break
            except subprocess.TimeoutExpired:
                if abort is not None and abort():
                    if stopped:
                        with contextlib.suppress(OSError):
                            proc.send_signal(signal.SIGCONT)
                        stopped = False
                    with contextlib.suppress(OSError):
                        proc.terminate()
                    try:
                        _out, err = proc.communicate(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(OSError):
                            proc.kill()
                        _out, err = proc.communicate()
                    return None
                if paused is not None and (want := paused()) != stopped:
                    with contextlib.suppress(OSError):
                        proc.send_signal(signal.SIGSTOP if want else signal.SIGCONT)
                    stopped = want
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, b"", err)


def _failure(proc) -> str:
    lines = [l for l in proc.stderr.decode("utf-8", "replace").splitlines() if l.strip()]
    return lines[-1].strip() if lines else f"exit {proc.returncode}"


def profiles_dir(paths: Paths) -> Path:
    """Directory of ART runtime profiles: primary app profiles keyed by APK location and microG packages by
    package name (<package>.prof, read by ATL from ATL_PROFILE_DIR)."""
    return paths.cache_home / "apk-starter" / "profiles"


def _microg_package_for_location(paths: Paths, location: str) -> str | None:
    path = Path(location)
    if path.parent != paths.apps_dir():
        return None
    for package in MICROG_PROFILE_PACKAGES:
        if path.name == f"{package}.apk":
            return package
    return None


def microg_profile_path(paths: Paths, package: str) -> Path:
    return profiles_dir(paths) / f"{package}.prof"


def _profile_identity_path(profile: Path) -> Path:
    """Sidecar recording which APK file a profile belongs to."""
    return profile.with_name(profile.name + MICROG_PROFILE_ID_SUFFIX)


def _microg_profile_id_path(paths: Paths, package: str) -> Path:
    return _profile_identity_path(microg_profile_path(paths, package))


def runtime_profile_path(paths: Paths, location: str) -> Path:
    """The profile recorded by ART's ProfileSaver for this APK: microG packages loaded into an app's process
    use the shared per-package file ATL registers from ATL_PROFILE_DIR, all others the cache-file key of their
    odex."""
    package = _microg_package_for_location(paths, location)
    if package is not None:
        return microg_profile_path(paths, package)
    return profiles_dir(paths) / (cache_file(paths, location).name + ".prof")


def compiled_profile_path(paths: Paths, location: str) -> Path:
    """Good copy of the profile last compiled successfully for this APK, used as a fallback if the runtime
    profile ProfileSaver writes is corrupt/truncated (its magic may still be intact after a crash)."""
    rp = runtime_profile_path(paths, location)
    return rp.with_name(rp.name + ".compiled")


def _apk_identity(location: str) -> dict | None:
    """Path, size and mtime of an APK, stored in profile sidecars to reject profiles of another APK version."""
    try:
        st = os.stat(location)
    except OSError:
        return None
    return {"path": os.fspath(Path(location)), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _identity_payload(location: str) -> dict | None:
    ident = _apk_identity(location)
    if ident is None:
        return None
    return {**ident, "apk": _apk_id(location)}


def _identity_matches(marker: object, location: str) -> bool:
    if not isinstance(marker, dict):
        return False
    current = _apk_id(location)
    if current is None:
        return False
    if any(k in marker for k in ("path", "size", "mtime_ns")):
        ident = _apk_identity(location)
        if ident is None or marker.get("path") != ident["path"] or marker.get("size") != ident["size"] \
                or marker.get("mtime_ns") != ident["mtime_ns"]:
            return False
        if "apk" in marker and marker.get("apk") != current:
            return False
        return True
    return marker.get("apk") == current          # legacy sidecar: [size, mtime_ns]


def _profile_identity_status(paths: Paths, location: str,
                             profile: Path | None = None) -> tuple[str, dict | None]:
    """("match"|"mismatch"|"missing"|"corrupt", marker) for the profile's APK identity sidecar."""
    path = _profile_identity_path(profile or runtime_profile_path(paths, location))
    try:
        marker = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError, TypeError, UnicodeError):
        return "corrupt", None
    if not isinstance(marker, dict):
        return "corrupt", None
    return ("match" if _identity_matches(marker, location) else "mismatch"), marker


def _write_profile_identity(paths: Paths, location: str, profile: Path | None = None) -> None:
    payload = _identity_payload(location)
    if payload is None:
        return
    path = _profile_identity_path(profile or runtime_profile_path(paths, location))
    with contextlib.suppress(OSError):
        _replace_bytes(path, json.dumps(payload).encode("utf-8"))


def _baseline_bytes(location: str) -> bytes | None:
    """The APK's embedded baseline profile, or None if it has no readable one."""
    import zipfile
    try:
        with zipfile.ZipFile(location) as z:
            if PROFILE_ENTRY not in z.namelist():
                return None
            data = z.read(PROFILE_ENTRY)
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, ValueError, KeyError):
        return None
    return data


# (path, size, mtime_ns, ctime_ns, inode, device)
_PROFILE_SUMMARY_KEY = tuple[str, int, int, int, int, int]
_PROFILE_SUMMARY_CACHE: dict[_PROFILE_SUMMARY_KEY, dict | None] = {}
_PROFILE_SUMMARY_CACHE_MAX = 32
_NO_CACHE = object()


def _profile_summary_cache_file(path: Path) -> Path:
    """Sidecar next to a runtime profile: its summary is recomputed whenever the profile's stat identity changes."""
    return path.with_name(f".{path.name}.summary")


def _profile_summary_key(path: Path, st: os.stat_result) -> _PROFILE_SUMMARY_KEY:
    """Stat identity of a profile file: path, size, mtime, ctime, inode and device. The device guards against
    inode collisions across filesystems (e.g. the cache living on another mount after a move)."""
    return (os.fspath(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev)


def _coarse_timestamps(st: os.stat_result) -> bool:
    """Whole-second timestamps (FAT, some FUSE filesystems) cannot distinguish a fast, same-size in-place
    rewrite of the file by stat identity alone; do not trust a cached summary for such a file."""
    return st.st_mtime_ns % 1_000_000_000 == 0 and st.st_ctime_ns % 1_000_000_000 == 0


def _forget_summary(path: Path) -> None:
    """Drop in-process cached summaries of `path` (after it was deleted or atomically replaced)."""
    name = os.fspath(path)
    for key in [k for k in _PROFILE_SUMMARY_CACHE if k[0] == name]:
        del _PROFILE_SUMMARY_CACHE[key]


def _remove_profile_file(path: Path) -> None:
    """Delete a runtime/compiled/microG profile together with its summary and APK identity sidecars."""
    for f in (path, _profile_summary_cache_file(path), _profile_identity_path(path)):
        with contextlib.suppress(OSError):
            f.unlink()
    _forget_summary(path)


def _cached_summary(summary: object, size: int) -> dict | None:
    if summary is None:
        return None
    if (isinstance(summary, dict) and set(summary) == {"sha256", "size", "raw"}
            and isinstance(summary["sha256"], str) and len(summary["sha256"]) == 64
            and type(summary["size"]) is int and summary["size"] == size
            and type(summary["raw"]) is int and summary["raw"] >= 0):
        return summary
    return _NO_CACHE


def _load_summary_sidecar(path: Path, key: _PROFILE_SUMMARY_KEY) -> object:
    """The cached summary of `path` from its sidecar if it belongs to this exact file identity (size, mtime,
    ctime, inode and device); _NO_CACHE if not. A corrupt/truncated profile is only ever cached as None for its
    own stat identity; any rewrite (new size, mtime, ctime, inode or device) falls through to full validation."""
    cache = _profile_summary_cache_file(path)
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return _NO_CACHE
    if not isinstance(saved, dict) or saved.get("key") != list(key) or "summary" not in saved:
        return _NO_CACHE
    checked = _cached_summary(saved["summary"], key[1])
    if checked is _NO_CACHE:
        return _NO_CACHE
    return None if checked is None else dict(checked)


def _store_summary_sidecar(path: Path, key: _PROFILE_SUMMARY_KEY, summary: dict | None) -> None:
    try:
        _replace_bytes(_profile_summary_cache_file(path),
                       json.dumps({"key": list(key), "summary": summary}).encode("utf-8"))
    except OSError:
        pass


def _summarize_profile_bytes(data: bytes) -> dict | None:
    """Summary of a valid compressed ART v010 profile, else None. Validates the magic/version/header layout
    and that the zlib payload at PROFILE_HEADER_SIZE inflates completely (truncated or corrupt streams fail)."""
    import hashlib
    import struct
    import zlib
    if len(data) <= PROFILE_HEADER_SIZE or data[:len(PROFILE_MAGIC)] != PROFILE_MAGIC:
        return None
    version = data[4:8]
    if version not in (b"010\x00", b"500\x00"):
        return None
    try:
        raw_size, comp_size = struct.unpack_from("<II", data, 9)
    except struct.error:
        return None
    payload = data[PROFILE_HEADER_SIZE:]
    if comp_size and comp_size > len(payload):
        return None
    try:
        inflater = zlib.decompressobj()
        raw = inflater.decompress(payload)
        raw += inflater.flush()
    except zlib.error:
        return None
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        return None
    if raw_size and raw_size != len(raw):
        return None
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "raw": len(raw)}


def _profile_summary(path: Path) -> dict | None:
    """{"sha256", "size", "raw"} of a valid ART runtime profile, None if missing, empty, corrupt or
    truncated. Cached in-process and in a sidecar by the file's identity (size/mtime/ctime/inode/device): a
    launch then skips reading, inflating and hashing the ~160 KB compressed / ~800 KB raw profile (measured
    10.5 ms locally, more on the tablet); any rewrite has a new identity and is fully validated again. Files
    whose timestamps only have whole-second granularity are validated on every call (see _coarse_timestamps)."""
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            key = _profile_summary_key(path, st)
            cacheable = not _coarse_timestamps(st)
            if cacheable:
                if key in _PROFILE_SUMMARY_CACHE:
                    cached = _PROFILE_SUMMARY_CACHE[key]
                    return None if cached is None else dict(cached)
                cached = _load_summary_sidecar(path, key)
                if cached is not _NO_CACHE:
                    _remember_summary(key, cached)
                    return None if cached is None else dict(cached)
            data = f.read()
    except OSError:
        return None
    summary = _summarize_profile_bytes(data)
    if cacheable:
        _remember_summary(key, summary)
        _store_summary_sidecar(path, key, summary)
    return None if summary is None else dict(summary)


def _remember_summary(key: _PROFILE_SUMMARY_KEY, summary: dict | None) -> None:
    if key not in _PROFILE_SUMMARY_CACHE and len(_PROFILE_SUMMARY_CACHE) >= _PROFILE_SUMMARY_CACHE_MAX:
        _PROFILE_SUMMARY_CACHE.pop(next(iter(_PROFILE_SUMMARY_CACHE)))
    _PROFILE_SUMMARY_CACHE[key] = summary


def _fallback_summary(data: bytes) -> dict:
    """State summary for an embedded baseline that is not a valid compressed v010 profile (e.g. synthetic
    fixtures or a newer ART profile version): still identifies the bytes and their size for delta policy."""
    summary = _summarize_profile_bytes(data)
    if summary is not None:
        return summary
    import hashlib
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "raw": len(data)}


def _profile_id(path: Path) -> list[int] | None:
    """Legacy stat identity [size, mtime_ns] of a valid runtime profile, None if missing/invalid."""
    if _profile_summary(path) is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _runtime_profile_matches_baseline(path: Path, location: str) -> bool:
    try:
        return path.read_bytes() == _baseline_bytes(location)
    except OSError:
        return False


def _replace_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_file(path)
    tmp.write_bytes(data)
    os.replace(tmp, path)
    # A replaced profile's summary sidecar describes the old stat identity; drop it (the next summary writes a
    # fresh one). For non-profile files (markers) this is a cheap no-op.
    with contextlib.suppress(OSError):
        _profile_summary_cache_file(path).unlink()
    _forget_summary(path)


@contextlib.contextmanager
def _microg_profile_lock(paths: Paths, package: str) -> Iterator[None]:
    """Serialise operations on a shared microG package profile across starter processes and app starts."""
    with _flock(microg_profile_path(paths, package).with_name(package + ".lock")):
        yield


def _microg_profile_identity_matches(paths: Paths, location: str) -> bool:
    """Whether the microG profile of this location was already seeded/validated for the current APK (see
    seed_microg_profiles()); keeps _drop_stale_profile() from deleting a profile reseeded before the compile
    state of the updated APK was refreshed."""
    package = _microg_package_for_location(paths, location)
    if package is None:
        return False
    status, _marker = _profile_identity_status(paths, location, microg_profile_path(paths, package))
    return status == "match"


@contextlib.contextmanager
def _shared_profile_lock(paths: Paths, location: str) -> Iterator[None]:
    package = _microg_package_for_location(paths, location)
    if package is None:
        yield
    else:
        with _microg_profile_lock(paths, package):
            yield


def _load_state(paths: Paths, location: str) -> dict | None:
    try:
        state = json.loads(_state_file(paths, location).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return state if isinstance(state, dict) else None


def _drop_stale_profile(paths: Paths, location: str) -> None:
    """An APK update makes a profile recorded for the previous version invalid (its dex checksums do not
    match): remove it (and its good copy) so the new version starts from its embedded baseline again. A
    missing/corrupt compile state no longer hides a stale APK: the profile's APK identity sidecar is checked
    as well."""
    state = _load_state(paths, location)
    stale = isinstance(state, dict) and state.get("apk") != _apk_id(location)
    if not stale and _profile_identity_status(paths, location)[0] == "mismatch":
        stale = True
    if not stale:
        return
    if _microg_profile_identity_matches(paths, location):
        return
    for path in (runtime_profile_path(paths, location), compiled_profile_path(paths, location)):
        _remove_profile_file(path)


def _profile_good_bytes(paths: Paths, location: str) -> bytes | None:
    good = compiled_profile_path(paths, location)
    try:
        good_bytes = good.read_bytes()
    except OSError:
        good_bytes = None
    if good_bytes is not None and _summarize_profile_bytes(good_bytes) is not None:
        return good_bytes
    return None


def launch_profile(paths: Paths, location: str) -> Path | None:
    """The runtime profile file ART's ProfileSaver should record into for this start, or None.
    Large apps with an embedded baseline profile start from a copy of that baseline, so ProfileSaver has a
    valid file from the APK's hot methods and only adds what is actually used; the file then accumulates
    across starts (and is folded into the compiled code, see profile_stale()). A corrupt/truncated runtime
    profile is replaced by the last good compiled copy, else the embedded baseline. An existing profile is
    only reused when its APK identity sidecar (or a legacy compile state for the exact current APK) proves it
    belongs to this APK; otherwise it is dropped and reseeded, and registration is gated on the current
    preferred_filter() being speed-profile. The fast path stays stats/JSON only (never opens the APK zip)."""
    with _shared_profile_lock(paths, location):
        return _launch_profile_locked(paths, location)


def _launch_profile_locked(paths: Paths, location: str) -> Path | None:
    _drop_stale_profile(paths, location)
    path = runtime_profile_path(paths, location)
    current = _apk_id(location)
    state = _load_state(paths, location)
    valid_state = isinstance(state, dict) and current is not None and state.get("apk") == current
    if _profile_summary(path) is not None:
        identity_status, _marker = _profile_identity_status(paths, location, path)
        if identity_status == "match":
            # A sidecar written for this exact APK path/size/mtime proves the profile identity. If a current
            # compile state says something other than speed-profile, verify the policy instead of trusting it.
            trusted = (preferred_filter(location) == PROFILE if valid_state
                       and state.get("filter") not in (None, PROFILE) else True)
        elif identity_status == "mismatch":
            trusted = False
        else:
            # Missing/corrupt sidecar: only a current legacy compile state with speed-profile vouches.
            trusted = valid_state and state.get("filter") == PROFILE
            if trusted:
                _write_profile_identity(paths, location, path)
        if trusted:
            # Fast path: already profile-managed and verified for this APK without parsing the APK zip.
            return path
        # Existing profile cannot be trusted for this APK/policy: drop it (the good copy for a changed APK
        # was already removed by _drop_stale_profile; otherwise it may still be reseeded below).
        with contextlib.suppress(OSError):
            _remove_profile_file(path)
    if preferred_filter(location) != PROFILE:
        with contextlib.suppress(OSError):
            _remove_profile_file(compiled_profile_path(paths, location))
        return None
    data = _profile_good_bytes(paths, location)
    if data is None:
        data = _baseline_bytes(location)
        if data is None:
            return None
    try:
        _replace_bytes(path, data)
    except OSError:
        return None
    if _profile_summary(path) is None:
        with contextlib.suppress(OSError):
            _remove_profile_file(path)
        return None
    _write_profile_identity(paths, location, path)
    return path


def _microg_profile_identity(paths: Paths, location: str, package: str) -> tuple[bool, dict | None]:
    """Whether the existing microG profile belongs to the current service APK, plus its identity marker.
    Without a marker the last compile state tells the APK identity; with neither identity information the
    profile is not trusted (it is reseeded from the current service APK's baseline)."""
    current = _apk_id(location)
    if current is None:
        return False, None
    status, marker = _profile_identity_status(paths, location, microg_profile_path(paths, package))
    if status != "missing":
        return status == "match", marker
    state = _load_state(paths, location)
    return (isinstance(state, dict) and state.get("apk") == current), None


def _seed_microg_profile_locked(paths: Paths, package: str, location: str) -> Path | None:
    profile = microg_profile_path(paths, package)
    marker = _microg_profile_id_path(paths, package)
    identity_ok, marker_state = _microg_profile_identity(paths, location, package)
    if not identity_ok:
        for stale in (profile, compiled_profile_path(paths, location)):
            _remove_profile_file(stale)
        with contextlib.suppress(OSError):
            marker.unlink()
    if _profile_summary(profile) is None:
        good = compiled_profile_path(paths, location)
        try:
            good_bytes = good.read_bytes()
        except OSError:
            good_bytes = None
        if good_bytes is not None and _summarize_profile_bytes(good_bytes) is not None:
            data = good_bytes
        else:
            data = _baseline_bytes(location)
        if data is None:
            _remove_profile_file(profile)
            return None
        try:
            _replace_bytes(profile, data)
        except OSError:
            return None
        if _profile_summary(profile) is None:      # e.g. an unreadable/unknown baseline format
            _remove_profile_file(profile)
            return None
    payload = _identity_payload(location)
    if payload is not None and marker_state != payload:
        with contextlib.suppress(OSError):
            _replace_bytes(marker, json.dumps(payload).encode("utf-8"))
    return profile


def _seed_microg_profile(paths: Paths, package: str, location: str) -> Path | None:
    if _apk_id(location) is None:
        return None
    with _microg_profile_lock(paths, package):
        return _seed_microg_profile_locked(paths, package, location)


def seed_microg_profiles(paths: Paths) -> list[Path]:
    """Seed/validate the runtime profiles ATL registers for microG service packages loaded into an app
    (ATL_PROFILE_DIR): each installed Play Services APK with an embedded baseline profile gets
    <profiles_dir>/<package>.prof seeded from it (atomic) once, keeps what ProfileSaver learned across starts,
    and is dropped/reseeded when the service APK changed. A corrupt/truncated profile is restored to the last
    good compiled copy or the baseline. Returns the active profile files; failures leave that package without a
    profile and never fail the launch."""
    active: list[Path] = []
    for package in MICROG_PROFILE_PACKAGES:
        location = paths.apk(package)
        if not location.is_file():
            continue
        try:
            path = _seed_microg_profile(paths, package, str(location))
        except (OSError, StarterError, ValueError, TypeError):
            path = None
        if path is not None:
            active.append(path)
    return active


def active_microg_profiles(paths: Paths) -> list[Path]:
    """Installed microG service profiles that are valid ART profiles belonging to the current service APK
    (without seeding; cheap stats/JSON only). Used to expose ATL_PROFILE_DIR only for validated profiles."""
    active: list[Path] = []
    for package in MICROG_PROFILE_PACKAGES:
        location = paths.apk(package)
        if not location.is_file():
            continue
        profile = microg_profile_path(paths, package)
        if _profile_summary(profile) is None:
            continue
        identity_ok, _marker = _microg_profile_identity(paths, str(location), package)
        if identity_ok:
            active.append(profile)
    return active


def microg_profiles_configured(paths: Paths) -> bool:
    """Whether any microG service package has a valid runtime profile for the current APK for ATL_PROFILE_DIR."""
    return bool(active_microg_profiles(paths))


def _copy_profile_meta(location: str, dest: Path) -> None:
    """Copy the APK's optional baseline.profm next to a materialized baseline profile."""
    import zipfile
    try:
        with zipfile.ZipFile(location) as z:
            if PROFILE_META_ENTRY in z.namelist():
                (dest / "baseline.profm").write_bytes(z.read(PROFILE_META_ENTRY))
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, ValueError, KeyError):
        pass


def _embedded_profile(location: str, dest: Path, data: bytes | None = None) -> Path | None:
    """Extract the APK's baseline profile (and its metadata, if present) into `dest` for dex2oat."""
    if data is None:
        data = _baseline_bytes(location)
    if data is None:
        return None
    try:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "baseline.prof").write_bytes(data)
    except OSError:
        return None
    _copy_profile_meta(location, dest)
    return dest / "baseline.prof"


def _select_profile(location: str, runtime_profile: Path | None,
                    compiled_profile: Path | None = None) -> dict | None:
    """Pick the profile to compile from: a valid runtime profile, else the last good compiled copy, else the
    APK's embedded baseline. Returns its bytes, summary and where it came from; None if there is none."""
    if compiled_profile is None and runtime_profile is not None:
        compiled_profile = runtime_profile.with_name(runtime_profile.name + ".compiled")
    baseline = _baseline_bytes(location)
    for path, source in ((runtime_profile, "runtime"), (compiled_profile, "compiled")):
        if path is None:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        summary = _summarize_profile_bytes(data)
        if summary is None:
            continue
        return {"data": data, "summary": summary, "source": source,
                "is_baseline": baseline is not None and data == baseline, "baseline": baseline}
    if baseline is None:
        return None
    return {"data": baseline, "summary": _fallback_summary(baseline), "source": "baseline",
            "is_baseline": True, "baseline": baseline}


def _materialize_profile(location: str, dest: Path, choice: Mapping) -> Path | None:
    """Write already-selected profile bytes into `dest` for dex2oat's --profile-file (no re-read race)."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / "baseline.prof"
        target.write_bytes(choice["data"])
    except OSError:
        return None
    if choice["source"] == "baseline":
        _copy_profile_meta(location, dest)
    return target


def _extract_profile(location: str, dest: Path, runtime_profile: Path | None = None,
                     compiled_profile: Path | None = None) -> Path | None:
    """Write a profile into `dest` for dex2oat's --profile-file. A valid runtime profile recorded by ART's
    ProfileSaver (runtime_profile_path()) takes precedence, then the good compiled copy, then the APK's
    embedded baseline profile (and its metadata, if present), which dex2oat reads next to it. None if there
    is no readable profile."""
    choice = _select_profile(location, runtime_profile, compiled_profile)
    if choice is None:
        return None
    return _materialize_profile(location, dest, choice)


def _state_snapshot_raw(location: str, state: Mapping) -> int:
    """Raw size of the profile compiled last (baseline or runtime), for the growth delta policy. New state
    carries a snapshot summary; legacy state without one falls back to the profile summary or embedded baseline."""
    snapshot = state.get("snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("raw"), int):
        return snapshot["raw"]
    stored = state.get("profile")
    if isinstance(stored, dict) and isinstance(stored.get("raw"), int):
        return stored["raw"]
    baseline = _baseline_bytes(location)
    if baseline is not None:
        summary = _summarize_profile_bytes(baseline)
        return summary["raw"] if summary is not None else len(baseline)
    return 0


def profile_stale(paths: Paths, location: str) -> bool:
    """Whether the app's compiled speed-profile code does not yet include the runtime profile ProfileSaver has
    recorded since. Compares the profile content (SHA-256 summary), so identical-content rewrites with a new
    mtime are not stale; legacy state holding [size, mtime_ns] is accepted as up-to-date while the file still
    has that stat. Corrupt/truncated runtime profiles are not counted as a learned profile (launch/compile
    replace them from the good copy or baseline)."""
    try:
        state = json.loads(_state_file(paths, location).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if (state.get("key") != app_key(paths) or state.get("apk") != _apk_id(location)
            or state.get("filter") != PROFILE or not cache_file(paths, location).is_file()):
        return False
    rp = runtime_profile_path(paths, location)
    summary = _profile_summary(rp)
    if summary is None:
        return False
    stored = state.get("profile")
    if isinstance(stored, list):
        try:
            st = rp.stat()
        except OSError:
            return False
        return stored != [st.st_size, st.st_mtime_ns]
    if isinstance(stored, dict):
        return stored.get("sha256") != summary["sha256"]
    if stored is None:
        snapshot = state.get("snapshot")
        if isinstance(snapshot, dict):
            return snapshot.get("sha256") != summary["sha256"]
        return not _runtime_profile_matches_baseline(rp, location)
    return True


def profile_learning_due(paths: Paths, location: str) -> bool:
    """Whether an idle compile should fold a newly learned runtime profile into the app's compiled code now.
    First learned profile (state profile None): only when the decompressed size grew by at least
    LEARN_PROFILE_FIRST_RAW_DELTA over the baseline snapshot, so small first sessions do not trigger an 86 s
    compile. Later: never more often than LEARN_PROFILE_MIN_INTERVAL_S; after that, meaningful growth
    (LEARN_PROFILE_RAW_DELTA) compiles, otherwise wait for LEARN_PROFILE_MAX_INTERVAL_S to fold small changes."""
    if not profile_stale(paths, location):        # also checks the state is a current speed-profile compile
        return False
    try:
        state = json.loads(_state_file(paths, location).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    rp = runtime_profile_path(paths, location)
    summary = _profile_summary(rp)
    if summary is None:
        return False
    delta = summary["raw"] - _state_snapshot_raw(location, state)
    if state.get("profile") is None:
        return delta >= LEARN_PROFILE_FIRST_RAW_DELTA
    now = time.time()
    raw_last = state.get("profile_at")
    try:
        if isinstance(raw_last, bool):
            raise ValueError
        last = float(raw_last)
        if not (0 < last < float("inf")):
            raise ValueError
    except (TypeError, ValueError):
        # Legacy state without a valid profile_at must not treat 0 (epoch) as decades-old and compile
        # immediately without growth. Anchor the interval policy at now and persist the migration.
        last = now
        migrated = dict(state)
        migrated["profile_at"] = int(now)
        with contextlib.suppress(OSError):
            _write(_state_file(paths, location), json.dumps(migrated))
    elapsed = now - last
    if elapsed < LEARN_PROFILE_MIN_INTERVAL_S:
        return False
    if delta >= LEARN_PROFILE_RAW_DELTA:
        return True
    return elapsed >= LEARN_PROFILE_MAX_INTERVAL_S


_PROFILE_UNSET = object()


def _dex2oat(paths: Paths, env: Mapping[str, str], location: str, context: str, flt: str, idle: bool,
             keep: Callable[[], bool] = lambda: True, pausable: bool = True,
             profile_choice: Mapping | None | object = _PROFILE_UNSET,
             abort_on_urgent: bool = False) -> bool:
    """Compile into a private directory next to the target, then rename: never rewrite a mapped file.
    False if `keep()` said no after the compile (somebody else was faster): nothing is replaced.
    `pausable`: stopped while another app is being started (urgent()); not for the runtime, which every start needs.
    `profile_choice`: profile bytes selected once by the caller (no runtime-file re-read race); for a learn
    compile `abort_on_urgent` terminates dex2oat instead of pausing indefinitely when another app starts."""
    out = cache_file(paths, location, env)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f".apk-starter-{os.getpid()}-{time.monotonic_ns()}"
    tmp.mkdir()
    isa, features = ISAS[_machine()]
    cpus = len(os.sched_getaffinity(0))
    # Idle background compiles take at most 2 threads: on a low-RAM tablet dex2oat's per-thread compiler
    # state is what pushes the running app into swap, while two idle threads still finish small apps quickly.
    jobs = max(1, min(cpus, 2)) if idle else cpus
    try:
        args = ["dex2oat", f"--dex-file={location}", f"--oat-file={tmp / out.name}",
                f"--instruction-set={isa}", f"--instruction-set-features={features}", "--host",
                f"--boot-image={boot_image(paths)}", f"--class-loader-context={context}",
                f"--compiler-filter={flt}"]
        if flt == PROFILE:
            if profile_choice is _PROFILE_UNSET:
                profile_choice = _select_profile(location, runtime_profile_path(paths, location))
            profile = (_materialize_profile(location, tmp / "profile", profile_choice)
                       if isinstance(profile_choice, Mapping) else None)
            if profile is None:
                raise DexoptError(_("no baseline profile in {file}").format(file=location))
            args.append(f"--profile-file={profile}")
        args.append(f"-j{jobs}")
        # an urgent compile runs inside the starting app's own urgent() mark and must not pause itself; an
        # idle background compile must pause whenever any app starts, including the one it compiles for
        abort = (lambda: urgent_active(paths, own=None)) if abort_on_urgent else None
        paused = None if abort_on_urgent else (
            (lambda: urgent_active(paths, own=None if idle else location)) if pausable else None)
        proc = _run(args, env, idle, paused, abort=abort)
        if proc is None:
            return False
        if proc.returncode != 0 or not (tmp / out.name).is_file():
            raise DexoptError(_failure(proc))
        if not keep():
            return False
        if _vdex(tmp / out.name).is_file():
            os.replace(_vdex(tmp / out.name), _vdex(out))
        os.replace(tmp / out.name, out)
        return True
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _clean_tmp(cache: Path) -> None:
    """Temp dirs of compiles that were killed (Flatpak ends all processes of an instance with its main one)."""
    with contextlib.suppress(OSError):
        for d in cache.glob(".apk-starter-*"):
            with contextlib.suppress(OSError):
                if time.time() - d.stat().st_mtime > STALE_TMP_S:
                    import shutil
                    shutil.rmtree(d, ignore_errors=True)


def _clean_tmp_files(directory: Path) -> None:
    """Stale atomic-write temp files (``*.tmp``) left behind by a killed process."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for f in entries:
        if not f.name.endswith(".tmp"):
            continue
        with contextlib.suppress(OSError):
            if time.time() - f.lstat().st_mtime > STALE_TMP_S:
                f.unlink()


def clean_stale_tmp(paths: Paths, env: Mapping[str, str]) -> None:
    """Called on app starts so leftover temp dirs/files are cleaned even when the runtime is already prepared."""
    _clean_tmp(dalvik_cache(paths, env))
    _clean_tmp_files(_state_dir(paths))
    _clean_tmp_files(profiles_dir(paths))


def runtime_ready(paths: Paths, env: Mapping[str, str] | None = None) -> bool:
    try:
        ready = _marker(paths).read_text(encoding="utf-8") == runtime_key(paths)
    except OSError:
        return False
    return ready and all(cache_file(paths, loc, env).is_file()
                         for loc in (boot_image(paths), jar(paths, "api-impl.jar"), jar(paths, "ghax.jar")))


def ensure_runtime(paths: Paths, env: Mapping[str, str], report: Callable[[str], None]) -> None:
    """Boot image + ATL's jars for this computer, once per Flatpak build; waits while another process does it."""
    if runtime_ready(paths, env):
        return
    with _flock(paths.cache_home / "apk-starter" / "locks" / "runtime.lock"):
        if runtime_ready(paths, env):
            return
        report(_("Preparing the Android runtime for this computer…"))
        _clean_tmp(dalvik_cache(paths, env))
        # ART checks what is there (checksums against the jars of this build) and generates what is missing
        # or invalid; dalvikvm then stops with "Class name required", so success is judged by the files.
        jobs = f"-j{len(os.sched_getaffinity(0))}"   # ART's dex2oat would take every CPU of the computer
        proc = _run(["dalvikvm", f"-Ximage:{boot_image(paths)}", "-Ximage-compiler-option", jobs,
                     "-Xcompiler-option", jobs,
                     "-cp", f"{jar(paths, 'api-impl.jar')}:{jar(paths, 'framework-res.apk')}"], env)
        if not (cache_file(paths, boot_image(paths), env).is_file()
                and cache_file(paths, jar(paths, "api-impl.jar"), env).is_file()):
            raise DexoptError(_failure(proc))
        # not pausable: the start that holds urgent() waits for this (before, the start stopped its own runtime compile for good)
        _dex2oat(paths, env, jar(paths, "ghax.jar"), f"PCL[];PCL[{jar(paths, 'api-impl.jar')}]", FULL, False,
                 pausable=False)
        _write(_marker(paths), runtime_key(paths))


def _apk_id(location: str) -> list[int] | None:
    try:
        st = os.stat(location)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def app_filter(paths: Paths, location: str) -> str | None:
    """Filter of the app's compiled code if it is current (same ART runtime and APK), else None."""
    try:
        state = json.loads(_state_file(paths, location).read_text(encoding="utf-8"))
        if (state["key"] == app_key(paths) and state["apk"] == _apk_id(location)
                and cache_file(paths, location).is_file()):
            return state["filter"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _background_lock(paths: Paths) -> Path:
    return paths.cache_home / "apk-starter" / "locks" / "background.lock"


def compile_app(paths: Paths, env: Mapping[str, str], location: str, flt: str, idle: bool = False,
                is_urgent: bool = False, abort_on_urgent: bool = False) -> None:
    """dex2oat for the APK at `location` (the path ATL is given). Skipped if another process compiles it,
    unless `is_urgent` (the app is being started, inside urgent()): then the app gets its code now if it has
    none, whoever else works on it. While an app is being started, the compile of every other app is paused.
    Idle (background) compiles also need the single background slot, enough free memory and an app eligible for
    automatic preparation (small, or large with a baseline profile): on the tablet concurrent dex2oat processes
    or a large FULL compile push the running app into swap. `abort_on_urgent` (post-exit profile learning)
    skips when another app is already active and aborts instead of pausing if one starts meanwhile."""
    if idle and not is_urgent:
        if abort_on_urgent and urgent_active(paths):
            return
        if not background_eligible(location) or not _background_memory_ok(flt):
            return
        with _flock(_background_lock(paths), blocking=False) as slot:
            if not slot:
                return
            _compile_app_now(paths, env, location, flt, idle, is_urgent, abort_on_urgent)
    else:
        _compile_app_now(paths, env, location, flt, idle, is_urgent, abort_on_urgent)


def _compile_app_now(paths: Paths, env: Mapping[str, str], location: str, flt: str, idle: bool,
                     is_urgent: bool, abort_on_urgent: bool = False) -> None:
    if abort_on_urgent and urgent_active(paths):
        return
    lock = paths.cache_home / "apk-starter" / "locks" / (cache_file(paths, location).name + ".lock")
    with _flock(lock, blocking=False) as got:
        if not got and (not is_urgent or app_filter(paths, location) is not None):
            return
        if abort_on_urgent and urgent_active(paths):
            return
        apk = None
        choice = None
        runtime_present = False
        # One snapshot of the profile per compile: select its bytes once (under the shared microG profile
        # lock for shared profiles), then pass those exact bytes to dex2oat and the state/good-copy update.
        with _shared_profile_lock(paths, location):
            _drop_stale_profile(paths, location)
            apk = _apk_id(location)
            if flt == PROFILE:
                rp = runtime_profile_path(paths, location)
                runtime_present = rp.exists()
                good = compiled_profile_path(paths, location)
                choice = _select_profile(location, rp, good)
                if choice is not None and runtime_present and choice["source"] != "runtime":
                    # Replace a corrupt/truncated runtime profile with the fallback before dex2oat, so an
                    # already invalid file cannot be passed on even if the compile itself fails.
                    with contextlib.suppress(OSError):
                        _replace_bytes(rp, choice["data"])
        call_kw: dict = {"keep": (lambda: True) if got else (lambda: app_filter(paths, location) is None),
                         # an urgent compile happens inside the start's urgent() mark (primary app and the
                         # microG packages it loads); it must never pause itself on that mark
                         "pausable": not is_urgent}
        if flt == PROFILE:
            call_kw["profile_choice"] = choice
        if abort_on_urgent:
            call_kw["abort_on_urgent"] = True
        if _dex2oat(paths, env, location, app_context(paths), flt, idle, **call_kw):
            state = {"key": app_key(paths), "apk": apk, "filter": flt}
            with _shared_profile_lock(paths, location):
                if flt == PROFILE and choice is not None:
                    data, summary = choice["data"], choice["summary"]
                    baseline = choice["baseline"]
                    rp = runtime_profile_path(paths, location)
                    good = compiled_profile_path(paths, location)
                    # Keep the profile that was actually compiled as the good-copy fallback (atomic rename).
                    with contextlib.suppress(OSError):
                        _replace_bytes(good, data)
                    if choice["is_baseline"]:
                        state["profile"] = None
                        state["profile_at"] = 0
                        state["snapshot"] = dict(summary)
                        # Repair a corrupt/invalid runtime profile that was already there (a missing one is
                        # seeded at the next launch, not resurrected here); keep a valid profile another app
                        # or ProfileSaver wrote meanwhile.
                        if runtime_present and choice["source"] != "runtime" \
                                and _profile_summary(rp) is None:
                            with contextlib.suppress(OSError):
                                _replace_bytes(rp, data)
                    elif summary["raw"] > PROFILE_RAW_CAP_BYTES and baseline is not None:
                        # Bound growth: after this successful compile, reset ProfileSaver's file to the
                        # embedded baseline (natural decay) and record that baseline as the compiled snapshot.
                        state["profile"] = None
                        state["profile_at"] = 0
                        state["snapshot"] = _fallback_summary(baseline)
                        if _profile_summary(rp) == summary:
                            with contextlib.suppress(OSError):
                                _replace_bytes(rp, baseline)
                    else:
                        state["profile"] = dict(summary)
                        state["profile_at"] = int(time.time())
                        state["snapshot"] = dict(summary)
                        if runtime_present and choice["source"] == "compiled" \
                                and _profile_summary(rp) is None:
                            with contextlib.suppress(OSError):
                                _replace_bytes(rp, data)
                    _write_profile_identity(paths, location)
                _write(_state_file(paths, location), json.dumps(state))


NATIVES_MARKER_VERSION = 1
NATIVES_MARKER = "apk-starter-natives.json"


def _natives_marker(paths: Paths, pkg: str) -> Path:
    return paths.data(pkg) / NATIVES_MARKER


def _native_parts(paths: Paths, pkg: str, apk: Path | None = None,
                  splits: Sequence[Path] | None = None) -> list[Path]:
    """The app's APK and its installed split APKs (unless the caller names the parts explicitly)."""
    base = Path(apk) if apk is not None else paths.apk(pkg)
    if splits is None:
        splits = paths.installed_splits(pkg) if base == paths.apk(pkg) else ()
    return [base, *map(Path, splits)]


def _target_stamp(path: Path, rel: str) -> dict:
    st = path.stat()
    return {"path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def extract_natives(paths: Paths, pkg: str, apk: Path, splits: Sequence[Path] | None = None) -> None:
    """ATL's extractFromAPK("lib/<abi>/", "lib/") for the ABI ATL picks (splits.primary_abi): same target, and a
    file newer than the APK is kept. Extracts the base APK and its `splits` (default: the installed split APKs)
    into <data>/<pkg>.apk_/lib/ and, only after every part succeeded, atomically writes the marker that
    skip_natives_extraction() validates on later launches."""
    import shutil
    import zipfile
    from . import splits as splits_module
    parts = _native_parts(paths, pkg, apk, splits)
    lib = paths.data(pkg) / f"{pkg}.apk_" / "lib"
    part_stats = [(part, os.stat(part)) for part in parts]
    targets: dict[str, dict] = {}
    all_native: set[str] = set()
    part_info: list[dict] = []
    for part, st in part_stats:
        try:
            with zipfile.ZipFile(part) as z:
                native = {n.split("/")[1] for n in z.namelist()
                          if n.startswith("lib/") and n.endswith(".so") and n.count("/") == 2}
                all_native |= native
                abi = splits_module.primary_abi(native)
                if abi is not None:
                    prefix = f"lib/{abi}/"
                    for entry in z.infolist():
                        rel = PurePosixPath(entry.filename[len(prefix):])
                        if (not entry.filename.startswith(prefix) or entry.is_dir() or not rel.parts
                                or rel.is_absolute() or ".." in rel.parts):
                            continue
                        dest = lib.joinpath(*rel.parts)
                        keep = False
                        with contextlib.suppress(OSError):
                            if dest.stat().st_mtime_ns >= st.st_mtime_ns:
                                keep = True
                        if not keep:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            tmp = _tmp_file(dest)
                            with z.open(entry) as src, open(tmp, "wb") as dst:
                                shutil.copyfileobj(src, dst, 1 << 20)
                            os.replace(tmp, dest)
                        targets[rel.as_posix()] = _target_stamp(dest, rel.as_posix())
        except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, ValueError) as e:
            raise DexoptError(str(e)) from None
        part_info.append({"path": str(part), "size": st.st_size, "mtime_ns": st.st_mtime_ns, "abi": abi})
    marker = {
        "version": NATIVES_MARKER_VERSION,
        "package": pkg,
        "abi": splits_module.primary_abi(all_native),
        "supported_abis": list(splits_module.supported_abis()),
        "parts": part_info,
        "targets": [targets[name] for name in sorted(targets)],
    }
    _write(_natives_marker(paths, pkg), json.dumps(marker))


def _validated_natives_marker(paths: Paths, pkg: str, parts: list[Path]) -> dict | None:
    """The natives marker if it matches `parts`, this computer's supported ABIs, and all recorded files exist
    with their recorded sizes and mtimes; None if missing, malformed or stale. Never opens the APK zips."""
    from . import splits as splits_module
    try:
        marker = json.loads(_natives_marker(paths, pkg).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(marker, dict) or marker.get("version") != NATIVES_MARKER_VERSION:
        return None
    if marker.get("package") != pkg:
        return None
    supported = list(splits_module.supported_abis())
    if marker.get("supported_abis") != supported:
        return None
    abi = marker.get("abi")
    if abi is not None and (not isinstance(abi, str) or abi not in supported):
        return None
    saved_parts = marker.get("parts")
    if not isinstance(saved_parts, list) or len(saved_parts) != len(parts):
        return None
    for saved, part in zip(saved_parts, parts):
        if not isinstance(saved, dict):
            return None
        try:
            st = os.stat(part)
        except OSError:
            return None
        if (saved.get("path") != str(part)
                or type(saved.get("size")) is not int or saved.get("size") != st.st_size
                or type(saved.get("mtime_ns")) is not int or saved.get("mtime_ns") != st.st_mtime_ns):
            return None
        part_abi = saved.get("abi")
        if part_abi is not None and (not isinstance(part_abi, str) or part_abi not in supported):
            return None
    targets = marker.get("targets")
    if not isinstance(targets, list) or (abi is None) != (not targets):
        return None
    lib = paths.data(pkg) / f"{pkg}.apk_" / "lib"
    for target in targets:
        if not isinstance(target, dict):
            return None
        rel, size, mtime = target.get("path"), target.get("size"), target.get("mtime_ns")
        if not isinstance(rel, str) or not rel or type(size) is not int or type(mtime) is not int:
            return None
        rel_path = PurePosixPath(rel)
        if (rel_path.is_absolute() or not rel_path.parts or ".." in rel_path.parts
                or rel_path.as_posix() != rel):
            return None
        try:
            st = (lib.joinpath(*rel_path.parts)).stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size != size or st.st_mtime_ns != mtime:
            return None
    return marker


def natives_ready(paths: Paths, pkg: str, apk: Path | None = None,
                  splits: Sequence[Path] | None = None) -> bool:
    """Whether the natives marker is current for this app's APK and split APKs and all its extracted files are
    still there unchanged (cheap: only stats files, never opens an APK)."""
    parts = _native_parts(paths, pkg, apk, splits)
    return _validated_natives_marker(paths, pkg, parts) is not None


def skip_natives_extraction(paths: Paths, pkg: str, apk: Path | None = None,
                            splits: Sequence[Path] | None = None) -> bool:
    """Whether ATL may skip extracting native libraries for this app: the marker is current and records native
    libraries (an app without native code gets no ATL_SKIP_NATIVES_EXTRACTION: ATL has nothing to extract)."""
    marker = _validated_natives_marker(paths, pkg, _native_parts(paths, pkg, apk, splits))
    return marker is not None and marker.get("abi") is not None and bool(marker.get("targets"))


def ensure_natives(paths: Paths, pkg: str, apk: Path | None = None,
                   splits: Sequence[Path] | None = None) -> bool:
    """No-op when the natives marker is current; otherwise one extract_natives pass (existing files newer than
    their APK are kept) rewrites the marker. Used by preparation and to bootstrap installs made by an older
    starter that had no marker yet. Returns whether ATL may skip native extraction (the marker is current and
    records native libraries), so callers need not validate it again."""
    parts = _native_parts(paths, pkg, apk, splits)
    marker = _validated_natives_marker(paths, pkg, parts)
    if marker is None:
        if splits is None:
            extract_natives(paths, pkg, parts[0])
        else:
            extract_natives(paths, pkg, parts[0], splits)
        marker = _validated_natives_marker(paths, pkg, parts)
    return marker is not None and marker.get("abi") is not None and bool(marker.get("targets"))


def stale_installed(paths: Paths) -> list[str]:
    """Installed apps whose compiled code is missing or not of the filter automatic preparation wants (FULL for
    small apps, speed-profile for large apps with a baseline profile; big apps without one stay QUICK)."""
    out = []
    for meta in sorted(paths.apps_dir().glob("*.json")):
        loc = str(paths.apps_dir() / f"{meta.stem}.apk")
        if os.path.isfile(loc):
            target = preferred_filter(loc)
            if target != QUICK and (app_filter(paths, loc) != target
                                    or (target == PROFILE and profile_learning_due(paths, loc))):
                out.append(loc)
    return out
