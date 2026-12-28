"""Opening a package file (.apk, .apks, .xapk, .apkm, .apkx): a small Package Installer dialog.

It inspects the package through read_parts() (so bundles and split parts work like in --install and an app store
request), asks Install/Update, prepares it with FULL dexopt in a worker thread, and shows a result view with
warnings, Start and Close. Start goes through the DynamicLauncher portal (a proper top-level Flatpak instance),
not as a child of this short-lived installer window. Without a display the same install runs non-interactively
and reports on stderr with the PackageInstaller status codes of install_request.
"""
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

from . import splits
from .errors import ApkError, NoMenuEntry, SignatureConflict, StarterError, describe_error
from .i18n import _
from .paths import Paths
from . import install_request
from .install_request import (STATUS_ABORTED, STATUS_CONFLICT, STATUS_FAILURE, STATUS_INCOMPATIBLE, STATUS_INVALID,
                              STATUS_SUCCESS, offer_microg, setup_microg_in_window, tell, wants_microg)


def _say(text: str) -> None:
    print(f"apk-starter: {text}", file=sys.stderr, flush=True)


def _has_display(env: Mapping[str, str]) -> bool:
    return any(env.get(v) for v in ("WAYLAND_DISPLAY", "DISPLAY"))


def question(info, source: str, update: bool) -> tuple[str, str, str, str]:
    """Heading, body (package and source/version), cancel and confirm text of the package installer question."""
    heading, line, cancel, verb = install_request.question(info, source, update)
    return heading, f"{info.package}\n{line}", cancel, verb


def _status_for(error: BaseException) -> int:
    if isinstance(error, splits.IncompatibleError):
        return STATUS_INCOMPATIBLE
    if isinstance(error, SignatureConflict):
        return STATUS_CONFLICT
    if isinstance(error, ApkError):
        return STATUS_INVALID
    return STATUS_FAILURE


def _report_error(error: BaseException, env: Mapping[str, str]) -> int:
    text = describe_error(error)
    _say(text)
    tell(text, env)
    return _status_for(error)


def _do_install(paths: Paths, env: Mapping[str, str], info, parts, lang: str | None,
                report, warn):
    """FULL dexopt like the management window's install, on the parts already inspected for the question."""
    from . import dexopt
    from .cli import install_parts
    if splits.translated(splits.primary_abi(splits.abis(parts))):
        report(_("{app} contains program code only for ARM processors: it runs translated, which is slower."
                 ).format(app=info.label))
    return install_parts(paths, info, parts.splits, lang, env, report, warn, flt=dexopt.FULL)


def _install_headless(paths: Paths, env: Mapping[str, str], info, parts, lang: str | None,
                      update: bool) -> int:
    def report(text: str) -> None:
        _say(text)

    def warn(text: str) -> None:
        _say(text)

    try:
        installed = _do_install(paths, env, info, parts, lang, report, warn)
    except NoMenuEntry as e:                     # installed; only its menu entry is missing
        installed = e.info or info
        _say(str(e))
    except (StarterError, OSError) as e:
        return _report_error(e, env)
    _say(_("{app} installed").format(app=installed.label))
    if not update and wants_microg(paths, installed) and offer_microg(env):
        setup_microg_in_window()
    return STATUS_SUCCESS


def _run_window(paths: Paths, env: Mapping[str, str], files: list[Path], info, parts, update: bool,
                lang: str | None) -> int:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk, Gio, GLib, Gtk
    except (ImportError, ValueError) as e:
        raise StarterError(_("the window needs GTK 4: {reason}").format(reason=e)) from None
    from . import portal
    from .cli import add_menu_entry, has_menu_entry
    from .gui import APP_ID, install_styles, label as make_label

    source = files[0].name
    outcome: dict = {"status": STATUS_ABORTED}
    state = {"phase": "question"}
    status_widget: dict[str, Gtk.Label | None] = {"label": None}
    app = Gtk.Application(application_id="io.github.Jimbambuli.ApkStarter.PackageInstaller",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)

    def offload(work, done) -> None:
        def run_work() -> None:
            try:
                result, error = work(), None
            except Exception as e:               # shown in the window, never a traceback
                result, error = None, e
            GLib.idle_add(lambda: done(result, error) or False)
        threading.Thread(target=run_work, daemon=True).start()

    def activate(a: Gtk.Application) -> None:
        install_styles(Gdk.Display.get_default())
        win = Gtk.ApplicationWindow(application=a, title="Package Installer", resizable=False,
                                    default_width=420, icon_name=APP_ID)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=24, margin_bottom=20,
                      margin_start=24, margin_end=24)
        win.set_child(box)

        def clear() -> None:
            while (child := box.get_first_child()) is not None:
                box.remove(child)

        def app_icon(size: int) -> Gtk.Image:
            image = Gtk.Image(pixel_size=size, icon_name=APP_ID)
            if info.icon and info.icon.startswith(b"\x89PNG\r\n\x1a\n"):
                try:
                    image.set_from_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(info.icon)))
                except (GLib.Error, TypeError, AttributeError):
                    pass
            return image

        def progress_view(text: str) -> None:
            state["phase"] = "progress"
            clear()
            box.append(Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER, margin_top=18))
            label = make_label(text, wrap=True, max_width_chars=48, xalign=0.5, halign=Gtk.Align.CENTER)
            box.append(label)
            status_widget["label"] = label

        def progress_update(text: str) -> None:
            def apply() -> bool:
                if status_widget["label"] is not None:
                    status_widget["label"].set_text(text)
                return False
            GLib.idle_add(apply)

        def show_question() -> None:
            state["phase"] = "question"
            status_widget["label"] = None
            clear()
            box.append(app_icon(64))
            heading, body, cancel, verb = question(info, source, update)
            box.append(make_label(heading, "section-title", wrap=True, max_width_chars=48))
            for i, line in enumerate(body.splitlines()):
                box.append(make_label(line, *(() if i == 0 else ("dim-label",)), wrap=True, max_width_chars=56,
                                      selectable=True))
            cancel_btn = Gtk.Button(label=cancel)
            cancel_btn.connect("clicked", lambda _b: cancel_question())
            verb_btn = Gtk.Button(label=verb)
            verb_btn.add_css_class("suggested-action")
            verb_btn.connect("clicked", lambda _b: start_install())
            row = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=12)
            row.append(cancel_btn)
            row.append(verb_btn)
            box.append(row)
            win.set_default_widget(cancel_btn)
            cancel_btn.grab_focus()

        def cancel_question() -> None:
            outcome["status"] = STATUS_ABORTED
            _say(_("Installation of {app} cancelled").format(app=info.label))
            a.quit()

        def show_error(error: BaseException) -> None:
            state["phase"] = "result"
            status_widget["label"] = None
            clear()
            box.append(make_label(_("Cannot install {file}").format(file=source), "section-title", wrap=True,
                                  max_width_chars=48))
            box.append(make_label(describe_error(error), wrap=True, max_width_chars=56, selectable=True))
            close = Gtk.Button(label=_("Close"))
            close.connect("clicked", lambda _b: a.quit())
            row = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=12)
            row.append(close)
            box.append(row)
            win.set_default_widget(close)
            close.grab_focus()

        def show_result(installed, warnings: list[str], entry_present: bool | None, menu_note: str | None,
                        extra_note: str | None = None) -> None:
            state["phase"] = "result"
            status_widget["label"] = None
            clear()
            box.append(app_icon(64))
            box.append(make_label(_("{app} installed").format(app=installed.label), "section-title", wrap=True,
                                  max_width_chars=48))
            box.append(make_label(f"{installed.package} · {installed.version_name or '–'}", "dim-label", "caption",
                                  selectable=True, wrap=True))
            notes = list(warnings)
            if entry_present is not True:
                notes.append(menu_note or _("No menu entry was created. Add it to start the app from the app grid."))
            if extra_note:
                notes.append(extra_note)
            for text in notes:
                box.append(make_label(text, wrap=True, max_width_chars=56, selectable=True))
            close = Gtk.Button(label=_("Close"))
            close.connect("clicked", lambda _b: a.quit())
            row = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=12)
            row.append(close)
            if entry_present is True:
                start = Gtk.Button(label=_("Start"))
                start.add_css_class("suggested-action")
                start.connect("clicked", lambda _b: start_app(installed, warnings, menu_note))
                row.append(start)
            else:
                add = Gtk.Button(label=_("Add to menu"))
                add.add_css_class("suggested-action")
                add.connect("clicked", lambda _b: retry_menu(installed, warnings, menu_note))
                row.append(add)
            box.append(row)
            win.set_default_widget(close)
            close.grab_focus()

        def start_install() -> None:
            warnings: list[str] = []
            progress_view(_("Installing…"))

            def report(text: str) -> None:
                progress_update(text)

            def warn(text: str) -> None:
                warnings.append(text)
                progress_update(text)

            def work():
                try:
                    installed = _do_install(paths, env, info, parts, lang, report, warn) or info
                    return installed, warnings, has_menu_entry(installed.package), None
                except NoMenuEntry as e:
                    return e.info or info, warnings, False, str(e)

            def done(result, error) -> None:
                if error is not None:
                    outcome["status"] = _status_for(error)
                    _say(describe_error(error))
                    show_error(error)
                    return
                installed, warns, entry_present, menu_note = result
                outcome["status"] = STATUS_SUCCESS
                outcome["new"] = not update
                outcome["installed"] = installed
                show_result(installed, warns, entry_present, menu_note)

            offload(work, done)

        def retry_menu(installed, warnings: list[str], menu_note: str | None) -> None:
            progress_view(_("Updating the menu entry…"))

            def work():
                return add_menu_entry(paths, installed.package, lang)

            def done(ok, error) -> None:
                if error is not None:
                    _say(describe_error(error))
                    show_result(installed, warnings, False, menu_note, describe_error(error))
                    return
                if ok:
                    show_result(installed, warnings, True, menu_note)
                else:
                    show_result(installed, warnings, False, menu_note)

            offload(work, done)

        def start_app(installed, warnings: list[str], menu_note: str | None) -> None:
            progress_view(_("Starting…"))

            def work():
                portal.launch_launcher(installed.package)

            def done(_result, error) -> None:
                if error is not None:
                    _say(describe_error(error))
                    show_result(installed, warnings, True, menu_note, describe_error(error))
                    return
                outcome["started"] = True
                a.quit()

            offload(work, done)

        def closed(_win) -> bool:
            if state["phase"] == "progress":
                return True                       # an install/start is running: wait for it
            if state["phase"] == "question":
                outcome["status"] = STATUS_ABORTED
                _say(_("Installation of {app} cancelled").format(app=info.label))
            a.quit()
            return False

        win.connect("close-request", closed)
        win.present()
        show_question()

    app.connect("activate", activate)
    app.run([sys.argv[0]])
    status = outcome.get("status", STATUS_ABORTED)
    installed = outcome.get("installed")
    if status == STATUS_SUCCESS and outcome.get("new") and installed is not None:
        if wants_microg(paths, installed) and offer_microg(env):
            setup_microg_in_window()
    return status


def run(paths: Paths, env: Mapping[str, str], files: list[Path]) -> int:
    """Open package file(s) as a package installer; exits with the PackageInstaller status of install_request."""
    from .cli import check_signer, lang_from_env, parts_dir, read_parts
    lang = lang_from_env(env)
    with parts_dir(paths) as tmp:
        try:
            info, parts = read_parts(paths, files, lang, Path(tmp))
            update = paths.meta(info.package).is_file()
            check_signer(paths, info)            # refused before asking, like Android's installer
        except (StarterError, OSError) as e:
            return _report_error(e, env)
        if not _has_display(env):
            return _install_headless(paths, env, info, parts, lang, update)
        return _run_window(paths, env, files, info, parts, update, lang)
