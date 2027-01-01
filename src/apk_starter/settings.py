"""Settings of the starter that apply to every start of an app, also from the menu (settings.json): per app, the
title bar of its window, whether it always starts with Debug or Debug full (Spec 14) the permissions switched off, the Android version (SDK level) it runs as and whether the mouse acts as a finger. An old «log» value is ignored."""
import json
import os
from pathlib import Path

# ATL_TITLEBAR: ATL's title bar with the back button (default), the desktop's, the desktop's + navigation bar
TITLEBARS = ("atl", "system", "system-navigation")
SDK_CHOICES = (36, 35, 34)              # the Android versions to pin an app to (anything else is ignored)


class AppSettings:
    """Per-app settings (immutable value; a plain class keeps `dataclasses`/`inspect` out of the start path)."""
    __slots__ = ("titlebar", "debug", "debug_full", "denied", "sdk", "mouse_as_touch")

    def __init__(self, titlebar: str = "atl", debug: bool = False, debug_full: bool = False,
                 denied: tuple[str, ...] = (), sdk: int | None = None, mouse_as_touch: bool = False):
        object.__setattr__(self, "titlebar", titlebar)
        object.__setattr__(self, "debug", debug)            # «Debug» ticked: every start of the app is recorded
        object.__setattr__(self, "debug_full", debug_full)  # «Debug full»: keeps everything (wins over debug)
        object.__setattr__(self, "denied", denied)          # permission groups switched off (permissions.GROUPS)
        object.__setattr__(self, "sdk", sdk)                # pinned Android version; None = targetSdk (launch.sdk_for)
        object.__setattr__(self, "mouse_as_touch", mouse_as_touch)  # ATL_MOUSE_AS_TOUCH: the left button is a finger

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
        return (self.titlebar, self.debug, self.debug_full, self.denied, self.sdk, self.mouse_as_touch)

    def __eq__(self, other):
        return isinstance(other, AppSettings) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return (f"AppSettings(titlebar={self.titlebar!r}, debug={self.debug!r}, debug_full={self.debug_full!r}, "
                f"denied={self.denied!r}, sdk={self.sdk!r}, mouse_as_touch={self.mouse_as_touch!r})")

    def replace(self, **changes):
        return AppSettings(**{**dict(zip(self.__slots__, self._key())), **changes})


class Settings:
    """Settings that apply to every start of an app (immutable value)."""
    __slots__ = ("apps", "default_titlebar", "aurora_updates")

    def __init__(self, apps: dict[str, AppSettings] | None = None, default_titlebar: str = "atl",
                 aurora_updates: bool = False):
        object.__setattr__(self, "apps", {} if apps is None else apps)
        object.__setattr__(self, "default_titlebar", default_titlebar)  # old global «Title bar from the system»
        object.__setattr__(self, "aurora_updates", aurora_updates)      # the window tells Aurora Store updates

    def __setattr__(self, name, value):
        raise AttributeError(f"cannot assign to field {name!r}")

    def __delattr__(self, name):
        raise AttributeError(f"cannot delete field {name!r}")

    def __getstate__(self):
        return {name: getattr(self, name) for name in self.__slots__}

    def __setstate__(self, state):
        for name, value in state.items():
            object.__setattr__(self, name, value)

    def __eq__(self, other):
        return (isinstance(other, Settings) and self.apps == other.apps
                and self.default_titlebar == other.default_titlebar and self.aurora_updates == other.aurora_updates)

    def __repr__(self):
        return (f"Settings(apps={self.apps!r}, default_titlebar={self.default_titlebar!r}, "
                f"aurora_updates={self.aurora_updates!r})")

    def app(self, pkg: str) -> AppSettings:
        return self.apps.get(pkg, AppSettings(titlebar=self.default_titlebar))

    def replace(self, **changes):
        return Settings(apps=changes.pop("apps", self.apps),
                        default_titlebar=changes.pop("default_titlebar", self.default_titlebar),
                        aurora_updates=changes.pop("aurora_updates", self.aurora_updates), **changes)

    def with_app(self, pkg: str, **changes) -> "Settings":
        return Settings(apps={**self.apps, pkg: self.app(pkg).replace(**changes)},
                        default_titlebar=self.default_titlebar, aurora_updates=self.aurora_updates)


def _app(d: object, default_titlebar: str) -> AppSettings:
    if not isinstance(d, dict):
        return AppSettings(titlebar=default_titlebar)
    titlebar = d.get("titlebar") if d.get("titlebar") in TITLEBARS else default_titlebar
    denied = d.get("denied") if isinstance(d.get("denied"), list) else []
    return AppSettings(titlebar=titlebar, debug=d.get("debug") is True,
                       debug_full=d.get("debug_full") is True,
                       denied=tuple(x for x in denied if isinstance(x, str)),
                       sdk=d["sdk"] if type(d.get("sdk")) is int and d["sdk"] in SDK_CHOICES else None,
                       mouse_as_touch=d.get("mouse_as_touch") is True)


def load_settings(path: Path) -> Settings:
    """Every value that is missing or wrong falls back to its default."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(d, dict):
        return Settings()
    default = "system" if d.get("system_titlebar") is True else "atl"
    apps = d.get("apps") if isinstance(d.get("apps"), dict) else {}
    return Settings(apps={str(k): _app(v, default) for k, v in apps.items()}, default_titlebar=default,
                    aurora_updates=d.get("aurora_updates") is True)


def save_settings(path: Path, settings: Settings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    d = {"apps": {k: {"titlebar": v.titlebar, "debug": v.debug, **({"debug_full": True} if v.debug_full else {}),
                     **({"denied": list(v.denied)} if v.denied else {}),
                     **({"sdk": v.sdk} if v.sdk is not None else {}),
                     **({"mouse_as_touch": True} if v.mouse_as_touch else {})}
                  for k, v in settings.apps.items()}}
    if settings.default_titlebar == "system":
        d["system_titlebar"] = True
    if settings.aurora_updates:
        d["aurora_updates"] = True
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, path)
