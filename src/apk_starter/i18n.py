"""Translations: gettext domain `apk-starter`, catalogs in <prefix>/share/locale (/app/share/locale in the Flatpak).

The language follows LANGUAGE, LC_ALL, LC_MESSAGES and LANG; English is the source language and the fallback."""
import gettext
import os
from pathlib import Path

DOMAIN = "apk-starter"
_CATALOG_KEY = None
_CATALOG = None


def setup(prefix: Path) -> None:
    """Make our catalog the default domain; argparse's own texts ("usage: ", ...) are looked up there too."""
    global _CATALOG_KEY, _CATALOG
    gettext.bindtextdomain(DOMAIN, str(prefix / "share" / "locale"))
    gettext.textdomain(DOMAIN)
    _CATALOG_KEY = _CATALOG = None


def _catalog():
    """The catalog for the current domain binding and environment, looked up once instead of on every message
    (gettext.dgettext() calls find() and stats locale folders on each call: ~1 ms per string, 20+ on a start)."""
    global _CATALOG_KEY, _CATALOG
    key = (gettext.bindtextdomain(DOMAIN), os.environ.get("LANGUAGE", ""), os.environ.get("LC_ALL", ""),
           os.environ.get("LC_MESSAGES", ""), os.environ.get("LANG", ""))
    if key != _CATALOG_KEY:
        try:
            catalog = gettext.translation(DOMAIN, key[0], fallback=True)
        except OSError:
            # A transient failure (e.g. the locale folder momentarily unreadable) must not be cached as "no
            # catalog" forever: keep the old key and retry on the next translated string.
            _CATALOG = None
            return None
        _CATALOG = catalog
        _CATALOG_KEY = key
    return _CATALOG


def follow_desktop(env) -> None:
    """Called back by an app (install from an app store, «Open»): ATL has set LC_ALL=C.UTF-8 for the apps; the
    desktop's locale came along in APK_STARTER_LOCALE (launch.build_env)."""
    saved = env.get("APK_STARTER_LOCALE")
    if saved and env.get("LC_ALL", "").split(".")[0] in ("C", "POSIX"):
        env["LC_ALL"] = saved


def _(message: str) -> str:
    catalog = _catalog()
    return message if catalog is None else catalog.gettext(message)


def N_(message: str) -> str:
    """Mark for extraction only."""
    return message


# argparse texts the user sees; listed here only so that xgettext puts them into the catalog.
ARGPARSE_TEXTS = (
    N_("usage: "), N_("options"), N_("show this help message and exit"), N_("%(prog)s: error: %(message)s\n"),
    N_("unrecognized arguments: %s"), N_("expected one argument"), N_("argument %(argument_name)s: %(message)s"),
    N_("not allowed with argument %s"), N_("invalid %(type)s value: %(value)r"),
)
