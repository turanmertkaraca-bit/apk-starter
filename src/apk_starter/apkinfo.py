"""Read package, label, version, SDKs and icon from an APK without unpacking it."""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

from .errors import ApkError, StarterError
from .i18n import _

# The resource/manifest/icon parsers are only loaded when an APK actually has to be read: normal starts use the
# cached ApkInfo (launch.cached_apk_info), and loading arsc/axml/icons/zipfile/zlib for every start cost ~0.2 s.
# Their names stay module attributes/functions for compatibility.

def png_size(data: bytes) -> tuple[int, int] | None:
    from .icons import png_size as _png_size
    return _png_size(data)


PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+")
MAX_PACKAGE = 255
MAX_MANIFEST = 8 << 20
MAX_ARSC = 128 << 20

# The package files users can open: a plain APK and the split-APK bundle containers from bundletool/SAI (.apks),
# APKPure (.xapk), APKMirror (.apkm) and APKPure's newer .apkx bundles.
APK_SUFFIXES = (".apk", ".apks", ".xapk", ".apkm", ".apkx")
BUNDLE_SUFFIXES = APK_SUFFIXES[1:]


def is_apk_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in APK_SUFFIXES


def is_bundle(path: str | Path) -> bool:
    return Path(path).suffix.lower() in BUNDLE_SUFFIXES


class ApkInfo:
    """Parsed package data (immutable value; a plain class keeps `dataclasses`/`inspect` out of the start path)."""
    __slots__ = ("path", "package", "label", "version_name", "version_code", "min_sdk", "target_sdk", "icon",
                 "link_filters", "share_types", "permissions", "uses_gms", "gecko_gpu")

    def __init__(self, path: Path, package: str, label: str, version_name: str | None, version_code: int | None,
                 min_sdk: int | None, target_sdk: int | None, icon: bytes | None,
                 link_filters: tuple[LinkFilter, ...] = (),   # for the menu entry's MimeType (links opened in the app)
                 share_types: tuple[str, ...] = (),            # likewise: files it takes shared (ACTION_SEND)
                 permissions: tuple[str, ...] = (),            # <uses-permission>, for the switches in the window
                 uses_gms: bool = False,                       # built with Google Play Services (microG offered)
                 gecko_gpu: bool = False):                     # GeckoView app with a GPU process (Firefox): gecko.py
        object.__setattr__(self, "path", Path(path))
        object.__setattr__(self, "package", package)
        object.__setattr__(self, "label", label)
        object.__setattr__(self, "version_name", version_name)
        object.__setattr__(self, "version_code", version_code)
        object.__setattr__(self, "min_sdk", min_sdk)
        object.__setattr__(self, "target_sdk", target_sdk)
        object.__setattr__(self, "icon", icon)
        object.__setattr__(self, "link_filters", link_filters)
        object.__setattr__(self, "share_types", share_types)
        object.__setattr__(self, "permissions", permissions)
        object.__setattr__(self, "uses_gms", uses_gms)
        object.__setattr__(self, "gecko_gpu", gecko_gpu)

    def __setattr__(self, name, value):
        raise AttributeError(f"cannot assign to field {name!r}")

    def __delattr__(self, name):
        raise AttributeError(f"cannot delete field {name!r}")

    def __getstate__(self):
        return {name: getattr(self, name) for name in self.__slots__}

    def __setstate__(self, state):
        for name, value in state.items():
            object.__setattr__(self, name, value)

    def _key(self):
        return (self.path, self.package, self.label, self.version_name, self.version_code, self.min_sdk,
                self.target_sdk, self.icon, self.link_filters, self.share_types, self.permissions, self.uses_gms,
                self.gecko_gpu)

    def __eq__(self, other):
        return isinstance(other, ApkInfo) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return (f"ApkInfo(path={self.path!r}, package={self.package!r}, label={self.label!r}, "
                f"version_name={self.version_name!r}, version_code={self.version_code!r}, min_sdk={self.min_sdk!r}, "
                f"target_sdk={self.target_sdk!r}, icon={self.icon!r}, link_filters={self.link_filters!r}, "
                f"share_types={self.share_types!r}, permissions={self.permissions!r}, uses_gms={self.uses_gms!r}, "
                f"gecko_gpu={self.gecko_gpu!r})")

    def replace(self, **changes):
        """A copy with the given fields changed (dataclasses.replace without the dataclasses import)."""
        return ApkInfo(**{**dict(zip(self.__slots__, self._key())), **changes})

    def as_dict(self) -> dict:
        """The scalar fields kept in the APK info cache (no path/icon/link filters/share types)."""
        return {"package": self.package, "label": self.label, "version_name": self.version_name,
                "version_code": self.version_code, "min_sdk": self.min_sdk, "target_sdk": self.target_sdk,
                "permissions": self.permissions, "uses_gms": self.uses_gms, "gecko_gpu": self.gecko_gpu}


def _read(z, name: str, limit: int) -> bytes:
    info = z.getinfo(name)
    if info.file_size > limit:
        raise ApkError(_("{file} is too large ({size} bytes)").format(file=name, size=info.file_size))
    return z.read(info)


def _pick(values: list[tuple[Config, str]], lang: str | None) -> str | None:
    for want in ((lang,) if lang else ()) + ("",):
        for cfg, v in values:
            if cfg.language == want:
                return v
    return values[0][1] if values else None


def _text(value, table, lang: str | None) -> str | None:
    from .axml import ResRef
    if isinstance(value, str):
        return value
    if isinstance(value, ResRef) and table is not None:
        return _pick(table.resolve_strings(value.id), lang)
    return None


def read_icon(base: Path, parts: list[Path]) -> bytes | None:
    """The icon looked up in the base and its configuration parts (an app store puts the bitmaps into density
    parts); None if there is none or a file cannot be read."""
    import struct
    import zipfile
    import zlib
    from . import icons
    from .axml import parse_manifest
    try:
        with contextlib.ExitStack() as stack:
            sources = []
            icon_id = None
            for i, p in enumerate([base, *parts]):
                z = stack.enter_context(zipfile.ZipFile(p))
                if i == 0:
                    icon_id = parse_manifest(_read(z, "AndroidManifest.xml", MAX_MANIFEST)).icon
                sources.append((z, _table(z)))
            return icons.app_icon(sources, icon_id)
    except (StarterError, KeyError, OSError, zipfile.BadZipFile, zlib.error, EOFError, ValueError, RuntimeError,
            struct.error):
        return None


def _table(z):
    from .arsc import parse_table
    try:
        return parse_table(_read(z, "resources.arsc", MAX_ARSC))
    except (KeyError, ApkError):
        return None


def read_apk_info(path: Path, lang: str | None = None) -> ApkInfo:
    import struct
    import zipfile
    import zlib
    from . import icons
    from .arsc import parse_table
    from .axml import parse_manifest
    path = Path(path)
    if is_bundle(path):
        raise ApkError(_("split APK bundles (.apks/.xapk/.apkm/.apkx) are not supported yet: {file}").format(file=path))
    try:
        with zipfile.ZipFile(path) as z:
            try:
                raw = _read(z, "AndroidManifest.xml", MAX_MANIFEST)
            except KeyError:
                raise ApkError(_("not an APK (no AndroidManifest.xml): {file}").format(file=path)) from None
            m = parse_manifest(raw)
            pkg = m.package
            if pkg is None or len(pkg) > MAX_PACKAGE or not PACKAGE_RE.fullmatch(pkg):
                raise ApkError(_("invalid package name in manifest: {package}").format(package=repr(pkg)))
            try:
                table = parse_table(_read(z, "resources.arsc", MAX_ARSC))
            except KeyError:
                table = None
            try:
                icon = icons.app_icon([(z, table)], m.icon)
            except (ApkError, KeyError, zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError):
                icon = None
            return ApkInfo(
                path=path,
                package=pkg,
                label=_text(m.label, table, lang) or pkg,
                version_name=_text(m.version_name, table, lang),
                version_code=m.version_code,
                min_sdk=m.min_sdk,
                target_sdk=m.target_sdk,
                icon=icon,
                link_filters=m.link_filters,
                share_types=m.share_types,
                permissions=m.permissions,
                uses_gms=m.uses_gms,
                gecko_gpu=m.gecko_gpu,
            )
    except zipfile.BadZipFile:
        raise ApkError(_("not an APK (no AndroidManifest.xml): {file}").format(file=path)) from None
    except (zipfile.LargeZipFile, RuntimeError, EOFError, zlib.error, ValueError, struct.error) as e:
        raise ApkError(_("cannot read {file}: {reason}").format(file=path, reason=e)) from None
    except OSError as e:
        raise ApkError(_("cannot read {file}: {reason}").format(file=path, reason=e.strerror)) from None


def main(argv: list[str]) -> int:
    import sys
    for name in argv:
        try:
            i = read_apk_info(Path(name))
            print("\t".join([i.package, i.label, str(i.version_name or ""), str(i.version_code if i.version_code is not None else ""),
                             str(i.min_sdk or ""), str(i.target_sdk or ""), str(len(i.icon) if i.icon else 0)]))
        except ApkError as e:
            print(f"{name}\tERROR\t{e}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
