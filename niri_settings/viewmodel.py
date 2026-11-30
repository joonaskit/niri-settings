"""Backend: the one object QML talks to. QML never touches files or niri."""

from __future__ import annotations

import math
import os
import platform
import shlex
import time

import PySide6
from PySide6.QtCore import (Property, QFileSystemWatcher, QObject, QTimer, QUrl, Signal, Slot, qVersion)
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QJSValue

from . import __version__, gradients, idle, ipc, niri_core
from .config import FILE, MANAGED, RULES, Config, ReadOnlyError
from .schema import layout as layout_schema
from .schema import pages as page_schema

# (group, [(page id, title)]) in sidebar order, from the concept screens.
SECTIONS = [
    ("Desktop", [("displays", "Displays"), ("layout", "Layout"),
                 ("appearance", "Appearance & blur"), ("animations", "Animations"),
                 ("workspaces", "Workspaces"), ("overview", "Overview & Alt-Tab")]),
    ("Input", [("keyboard", "Keyboard"), ("pointer", "Touchpad & mouse"),
               ("tablet", "Tablet & touch"), ("binds", "Key bindings"),
               ("gestures", "Gestures & hot corners")]),
    ("Rules & session", [("window-rules", "Window rules"), ("layer-rules", "Layer rules"),
                         ("startup", "Startup apps"), ("idle", "Idle & power"), ("environment", "Environment"),
                         ("misc", "Miscellaneous"), ("files", "Config files")]),
]

# Setting kinds by how many config paths a card edits (see SettingCard.qml).
_LEAF_KINDS = {"slider", "segmented", "flag", "number", "decimal", "text", "color", "select", "bool"}
_SWITCH_KINDS = {"onoff", "offflag"}
# Idle & power cards edit fields of the swayidle startup command (idle.py).
_IDLE_KINDS = {"idle", "idletimer", "idlelocker", "idleflag"}
# The kinds whose card has a Reset link; Reset group removes only these.
_RESETTABLE_KINDS = {"slider", "segmented", "number", "decimal", "text", "color", "select", "bool", "xy"}

REPO_URL = "https://github.com/joonaskit/niri-settings"
APP_ID = "io.github.joonaskit.NiriSettings"


def _icon_url() -> str:
    """The app icon: from a source checkout, else the installed theme icon, else ""."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, os.pardir, "icons", "niri-settings.svg"),
                 os.path.join("/usr/share/icons/hicolor/scalable/apps", APP_ID + ".svg")):
        if os.path.isfile(path):
            return QUrl.fromLocalFile(os.path.normpath(path)).toString()
    return ""


SAMPLE_COLUMNS =[("Terminal", 1 / 3), ("Firefox", None), ("Editor", None), ("Files", 1 / 3)]


def _props_text(node) -> str:
    """A node's arguments and props as written after its name."""
    if not isinstance(node, dict):
        return niri_core.format_value(node)
    parts = [niri_core.format_value(a) for a in node.get("args", [])]
    parts += [f"{k}={niri_core.format_value(v)}" for k, v in node.get("props", {}).items()]
    return " ".join(parts)


def _show(value) -> str:
    """A config value as the user would read it in the file."""
    if value is None:
        return "not set"
    if isinstance(value, list):
        return f"{len(value)} rule{'s' if len(value) != 1 else ''}"
    if value is True:
        return "on"
    if isinstance(value, dict):
        return niri_core.format_node("x", value)[2:]
    return niri_core.format_value(value)


def _when(stamp: float) -> str:
    then, now = time.localtime(stamp), time.localtime()
    clock = time.strftime("%H:%M", then)
    if then[:3] == now[:3]:
        return "today " + clock
    if time.time() - stamp < 6 * 86400:
        return time.strftime("%a ", then) + clock
    return time.strftime("%-d %b ", then) + clock


def _fraction_label(p: float) -> str:
    for den in (2, 3, 4, 5, 6, 8):
        for num in range(1, den):
            if abs(p - num / den) < 0.002:
                return f"{num}/{den}"
    return f"{round(p * 100)}%"


class Backend(QObject):
    sourceRequested = Signal(str, int)   # open Config files at file, line
    changed = Signal()         # config values, pending count, validation
    stateChanged = Signal()    # niri windows / workspaces
    _ipcEvent = Signal()       # from the event-stream thread

    def __init__(self, main_path: str | None = None, live: bool = True, setup: bool = False):
        super().__init__()
        self.config = Config(main_path)
        self._setup = setup or not self.config.setup_done
        self._revision = 0
        self._valid = (True, "")
        self._error = None
        self._notice = ""
        self._block = ""
        self._version = ipc.version() if live else None
        self._outputs = ipc.outputs() if self._version else {}
        self._output_names: set | None = None    # outputs seen on workspaces at the last refresh
        self.state = ipc.NiriState()
        self._stream = None

        self._validate_timer = QTimer(self, singleShot=True, interval=250)
        self._validate_timer.timeout.connect(self._run_validation)
        self._preview_timer = QTimer(self, singleShot=True, interval=150)
        self._preview_timer.timeout.connect(self._run_preview)
        self._state_timer = QTimer(self, singleShot=True, interval=50)
        self._state_timer.timeout.connect(self.stateChanged)
        self._ipcEvent.connect(self._state_timer.start)

        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._on_file_changed)
        self._watcher.directoryChanged.connect(self._on_file_changed)
        self._rewatch()

        if self._version:
            self._stream = ipc.EventStream(self.state, self._ipcEvent.emit)
            self._stream.start()
        self._run_validation()

    # -- lifecycle

    def shutdown(self):
        """Leave niri as the saved config says: empty the preview file."""
        self.config.clear_preview()
        if self._stream:
            self._stream.stop()

    def _rewatch(self):
        if self._watcher.files():
            self._watcher.removePaths(self._watcher.files())
        files = [f for f in self.config.tree.files()
                 if f != self.config.preview_file and os.path.exists(f)]
        if files:
            self._watcher.addPaths(files)
        folder = os.path.dirname(self.config.main)
        if folder not in self._watcher.directories():
            self._watcher.addPath(folder)

    def _on_file_changed(self, _path: str):
        if not self.config.changed_on_disk():
            return
        had_pending = bool(self.config.pending)
        try:
            conflicts = self.config.rebase()
        except niri_core.KdlError as e:
            # Probably a half-written file. Keep the current view; the next
            # change event tries again, and Save stays blocked meanwhile.
            self._notice = f"The file on disk does not parse yet ({os.path.basename(e.file)}:{e.line})"
        else:
            if self.config.dropped:
                self._notice = "Reloaded an outside edit; some unsaved changes could not be kept: " \
                    + " ".join(self.config.dropped)
            elif conflicts:
                self._notice = ""
            elif had_pending:
                self._notice = "Reloaded an outside edit; your unsaved changes were kept"
            else:
                self._notice = "Reloaded after an outside edit"
        self._rewatch()
        self._touch(keep_notice=True)

    def _touch(self, keep_notice: bool = False):
        if not keep_notice:
            self._notice = ""
        self._revision += 1
        self.changed.emit()
        self._validate_timer.start()
        self._preview_timer.start()

    def _set_valid(self, valid: tuple[bool, str]):
        error = None if valid[0] else self.config.last_error
        if valid != self._valid or error != self._error:
            self._valid, self._error = valid, error
            self.changed.emit()

    def _run_validation(self):
        self._set_valid(self.config.validate() if self.config.pending else (True, ""))

    def _run_preview(self):
        ok, message = self.config.write_preview()
        if not ok and self._valid[0]:
            self._set_valid((False, message))

    def _edit(self, fn) -> bool:
        """Run a config edit; a refused one becomes a notice instead of a crash."""
        try:
            fn()
        except ReadOnlyError as e:
            self._notice = str(e)
            self._touch(keep_notice=True)
            return False
        return True

    # -- shell

    @Property(int, notify=changed)
    def revision(self):
        return self._revision

    @Property("QVariantList", constant=True)
    def sections(self):
        return [{"group": g, "pages": [{"id": i, "title": t} for i, t in pages]}
                for g, pages in SECTIONS]

    @Property(bool, constant=True)
    def connected(self):
        return self._version is not None

    @Property(str, constant=True)
    def statusText(self):
        if self._version:
            return f"niri {self._version} · connected via IPC"
        return "niri not running · editing files only"

    # -- about

    @Property("QVariantMap", constant=True)
    def about(self):
        return {"version": __version__, "icon": _icon_url(), "repo": REPO_URL,
                "issues": REPO_URL + "/issues", "releases": REPO_URL + "/releases",
                "license": REPO_URL + "/blob/main/LICENSE"}

    @Property("QVariantList", notify=changed)
    def systemInfo(self):
        """Label/value rows for bug reports; the config path and write mode can change."""
        home = os.path.expanduser("~")
        main = self.config.main
        return [
            {"label": "niri settings", "value": __version__},
            {"label": "niri", "value": self._version or "not connected"},
            {"label": "Config", "value": ("~" + main[len(home):]) if main.startswith(home) else main},
            {"label": "Write mode", "value": self.config.write_mode},
            {"label": "Qt", "value": f"{qVersion()} (PySide6 {PySide6.__version__})"},
            {"label": "Python", "value": platform.python_version()},
        ]

    @Slot()
    def copySystemInfo(self):
        rows = self.systemInfo
        width = max(len(r["label"]) for r in rows)
        QGuiApplication.clipboard().setText("\n".join(f"{r['label']:<{width}}  {r['value']}" for r in rows) + "\n")
        self._notice = "Copied system info to the clipboard"
        self.changed.emit()

    @Property(int, notify=changed)
    def pendingCount(self):
        return self.config.pending_count()

    @Property(bool, notify=changed)
    def valid(self):
        return self._valid[0]

    @Property(str, notify=changed)
    def validationText(self):
        return self._valid[1]

    @Property(str, notify=changed)
    def notice(self):
        return self._notice

    @Property(str, notify=changed)
    def errorSummary(self):
        """One line: what niri rejected and where."""
        e = self._error
        if not e:
            return self._valid[1].splitlines()[0] if self._valid[1] else ""
        where = f" · {os.path.basename(e['file'])}:{e['line']}" if e["file"] and e["line"] else ""
        return (e["summary"] or "niri rejected the config") + where

    @Slot(str, str, result=str)
    def errorFor(self, path, kind):
        """The validation error if it belongs to this setting, else ""."""
        e = self._error
        if not e or not e["path"]:
            return ""
        at = e["path"]
        owns = at == path
        if kind in ("struts", "widths", "bind"):
            owns = owns or at.startswith(path + "/")
        elif kind == "onoff":
            owns = at in (path + "/on", path + "/off")
        return (e["summary"] or "niri rejected this value") if owns else ""

    @Property("QVariantList", notify=changed)
    def conflicts(self):
        out = []
        for p, c in self.config.conflicts.items():
            if p.startswith(FILE):
                out.append({"path": os.path.basename(p[len(FILE):]) + " (edited as text)",
                            "mine": "your text", "disk": "the file's new text"})
            else:
                out.append({"path": p.replace("/", " › ") if p not in RULES else p + "s",
                            "mine": _show(c["mine"]), "disk": _show(c["disk"])})
        return out

    @Slot(bool)
    def resolveConflicts(self, keep_mine):
        self._edit(lambda: self.config.resolve_conflicts(keep_mine))
        self._touch()

    @Property(str, notify=changed)
    def targetText(self):
        home = os.path.expanduser("~")
        cfg = self.config
        fallback = cfg.managed_file if cfg.write_mode == MANAGED else cfg.main
        files = cfg.tree.dirty_files() or [fallback]
        names = [("~" + f[len(home):]) if f.startswith(home) else f for f in files]
        return "writes to " + ", ".join(names) + ", comments kept"

    @Property(bool, notify=changed)
    def previewEnabled(self):
        return self.config.preview_enabled

    @Property(str, notify=changed)
    def diffText(self):
        return self.config.diff()

    def _finish(self, ok: bool, message: str):
        """Report the outcome of a save-like action."""
        if not ok and self.config.last_error:
            self._set_valid((False, message))  # niri rejected it: show as validation error
            self._notice = ""
        else:
            self._notice = message
        self._rewatch()
        self._touch(keep_notice=True)

    @Property(str, notify=changed)
    def blockReason(self):
        """Why Save is refused right now (e.g. untried display changes), or ""."""
        return self._block

    def set_block(self, reason: str):
        if reason != self._block:
            self._block = reason
            self.changed.emit()

    @Slot()
    def save(self):
        if self._block:
            self._notice = self._block
            self.changed.emit()
            return
        before = self._idle_command(saved=True)
        ok, message = self.config.save()
        if ok:
            message += self._idle_apply(before)
        self._finish(ok, message)

    @Slot()
    def revert(self):
        try:
            self.config.reload()
        except niri_core.KdlError:
            self.config.revert()
        self._rewatch()
        self._touch()

    @Slot()
    def enablePreview(self):
        self._finish(*self.config.enable_preview())

    # -- first run

    @Property(bool, notify=changed)
    def setupNeeded(self):
        return self._setup

    @Property("QVariantMap", notify=changed)
    def setupInfo(self):
        cfg = self.config
        home = os.path.expanduser("~")
        mode, reason = cfg.suggested_mode()
        exists = os.path.exists(cfg.main)
        files = [f for f in cfg.tree.files()
                 if f not in (cfg.preview_file, cfg.managed_file) and cfg.tree.exists(f)]
        return {
            "path": ("~" + cfg.main[len(home):]) if cfg.main.startswith(home) else cfg.main,
            "exists": exists,
            "files": len(files),
            "defaultSource": cfg.default_source() or "",
            "suggested": cfg.write_mode if cfg.managed_enabled else mode,
            "reason": reason,
            "managedIncluded": cfg.managed_enabled,
            "previewIncluded": cfg.preview_enabled,
        }

    @Slot(str, bool, result=str)
    def finishSetup(self, mode, preview):
        """Apply the first-run choices. Returns an error, or "" when done."""
        ok, message = self.config.first_run(mode, preview)
        if not ok:
            return message
        self._setup = False
        self._notice = "Set up for " + ("managed" if mode == MANAGED else "in-place") + " mode"
        self._rewatch()
        self._touch(keep_notice=True)
        return ""

    @Slot(result=str)
    def skipSetup(self):
        """Keep the current write mode and no live preview. A missing config.kdl
        is still created from niri's default, so a later save cannot leave
        niri with only the saved settings."""
        ok, message = self.config.first_run(self.config.write_mode, False)
        if not ok:
            return message
        self._setup = False
        self._rewatch()
        self._touch()
        return ""

    # -- write mode, files, snapshots

    @Property(str, notify=changed)
    def writeMode(self):
        return self.config.write_mode

    @Slot(str)
    def setWriteMode(self, mode):
        self._finish(*self.config.set_write_mode(mode))

    @Property("QVariantList", notify=changed)
    def includeTree(self):
        cfg, tree = self.config, self.config.tree
        dirty = set(tree.dirty_files())
        out = []
        for f in tree.files():
            tag = ""
            if f == cfg.managed_file:
                tag = "managed"
            elif f == cfg.preview_file:
                tag = "preview"
            elif not tree.exists(f):
                tag = "(optional, missing)"
            out.append({"path": f, "name": os.path.relpath(f, os.path.dirname(cfg.main)),
                        "depth": tree.depth(f), "dirty": f in dirty, "tag": tag,
                        "missing": not tree.exists(f) and f not in dirty})
        return out

    @Slot(str, result="QVariantList")
    def fileLines(self, path):
        try:
            return self.config.file_lines(path)
        except KeyError:
            return []

    @Property("QVariantList", notify=changed)
    def snapshots(self):
        return [{"id": s["id"], "name": s["name"],
                 "title": s["name"] or "Auto · " + (s["reason"] or "before save"),
                 "when": _when(s["time"]), "files": ", ".join(s["files"])}
                for s in self.config.snapshots()]

    @Slot(str)
    def restoreSnapshot(self, snap_id):
        self._finish(*self.config.restore_snapshot(snap_id))

    @Slot(str, str)
    def nameSnapshot(self, snap_id, name):
        self.config.name_snapshot(snap_id, name)
        self.changed.emit()

    # -- settings

    @Property("QVariantList", constant=True)
    def layoutSettings(self):
        return layout_schema.SETTINGS

    @Slot(str, result="QVariant")
    def value(self, path):
        return self.config.get(path)

    @Slot(str, "QVariant")
    def setValue(self, path, value):
        if isinstance(value, float) and value == int(value):
            value = int(value)
        if self.config.get(path) == value:
            return
        if self._edit(lambda: self.config.set(path, value)):
            self._touch()

    @Slot(str, bool)
    def setFlag(self, path, on):
        if self._edit(lambda: self.config.set(path, True) if on else self.config.remove(path)):
            self._touch()

    @Slot(str, bool, result=bool)
    def isOn(self, path, default):
        """Whether a section with on/off flags (focus-ring, border) is enabled."""
        return self.config.is_on(path, default)

    @Slot(str, bool, bool)
    def setOn(self, path, on, default):
        cfg = self.config

        def apply():
            cfg.remove(path + "/off")
            cfg.remove(path + "/on")
            if self.isOn(path, default) != on:
                cfg.set(path + ("/on" if on else "/off"), True)
        if self._edit(apply):
            self._touch()

    @Slot(str, result=str)
    def hint(self, path):
        """`section › key · file:line`, plus any per-output override."""
        text = path.replace("/", " › ")
        src = self.config.source(path)
        if not src:
            return text + " · not set, niri default"
        where = f"{os.path.basename(src['file'])}:{src['line']}"
        over = src["overridden_by"]
        return f"{text} · {where}" + (f" · overridden by {', '.join(over)}" if over else "")

    @Slot(result="QVariantList")
    def layoutOverrides(self):
        tree = self.config.tree
        return [p for p in tree.list("") if p.startswith(("output[", "workspace["))
                and tree.get(p + "/layout") is not None]

    # default-column-width and its presets

    @Slot(str, result="QVariantList")
    def widthPresets(self, presets_path):
        tree = self.config.tree
        paths = tree.list(presets_path)
        if not paths:
            return [{"label": _fraction_label(p), "kind": "proportion", "value": p}
                    for p in (0.33333, 0.5, 0.66667)]
        out = []
        for p in paths:
            kind = p.rsplit("/", 1)[1].split("#")[0]
            value = tree.get(p)
            label = _fraction_label(value) if kind == "proportion" else f"{value:g} px"
            out.append({"label": label, "kind": kind, "value": value})
        return out

    @Slot(str, result="QVariant")
    def widthCurrent(self, path):
        for kind in ("proportion", "fixed"):
            v = self.config.get(f"{path}/{kind}")
            if v is not None:
                return {"kind": kind, "value": v}
        return {"kind": "", "value": 0}

    @Slot(str, str, "QVariant")
    def setWidth(self, path, kind, value):
        other = "fixed" if kind == "proportion" else "proportion"

        def apply():
            if self.config.get(f"{path}/{other}") is not None:
                if self.config.write_mode == MANAGED:
                    self.config.tree.copy_node(path, self.config.managed_file)
                self.config.remove(f"{path}/{other}")
            self.config.set(f"{path}/{kind}", value)
        if self._edit(apply):
            self._touch()

    # -- layout preview

    @Property("QVariantList", notify=stateChanged)
    def previewColumns(self):
        """Columns of the focused workspace: width as a share of the output."""
        cols = []
        if self._stream:
            with self._stream.lock:
                ws = self.state.focused_workspace()
                raw = self.state.columns(ws["id"]) if ws else []
                out_w = ((self._outputs.get(ws["output"]) or {}).get("logical") or {}).get("width") if ws else None
                gaps = float(self.config.get("layout/gaps", 16) or 0)
                for col in raw:
                    sizes = [(w.get("layout") or {}).get("tile_size") or [0, 0] for w in col]
                    width = max(s[0] for s in sizes)
                    total_h = sum(s[1] + gaps for s in sizes) or 1
                    share = (width + gaps) / max(1.0, (out_w or 1920) - gaps)
                    cols.append({
                        "share": min(1.0, share),
                        "focused": any(w.get("is_focused") for w in col),
                        "rows": [{"label": w.get("title") or w.get("app_id") or "",
                                  "share": (s[1] + gaps) / total_h,
                                  "focused": bool(w.get("is_focused"))}
                                 for w, s in zip(col, sizes)],
                    })
        if cols:
            if not any(c["focused"] for c in cols):
                cols[0]["focused"] = True
            return cols
        # No niri, or an empty workspace: a sample that follows the settings.
        current = self.config.get("layout/default-column-width/proportion", 0.5)
        return [{"share": share or current, "focused": i == 1,
                 "rows": [{"label": name, "share": 1.0, "focused": i == 1}]}
                for i, (name, share) in enumerate(SAMPLE_COLUMNS)]

    @Property(bool, notify=stateChanged)
    def previewIsLive(self):
        return self._stream is not None and bool(self.state.windows)

    # -- schema-driven pages

    @Property("QVariantMap", constant=True)
    def pages(self):
        return page_schema.PAGES

    @Property("QVariantList", constant=True)
    def coverage(self):
        titles = {i: t for _, pages in SECTIONS for i, t in pages}
        return [{"section": s, "page": p, "pageTitle": titles.get(p, ""), "note": note}
                for s, p, note in page_schema.COVERAGE]

    @Slot(str, result="QVariantList")
    def searchSettings(self, query):
        """Settings of every schema page whose label, path or hint matches."""
        q = query.strip().lower()
        titles = {i: t for _, pages in SECTIONS for i, t in pages}
        out = []
        if not q:
            return out
        for page_id, page in page_schema.PAGES.items():
            for group in page["groups"]:
                for s in group["settings"]:
                    text = " ".join([s["label"], s["path"], s.get("hint", "")]).lower()
                    if all(word in text for word in q.split()):
                        out.append({"page": page_id, "pageTitle": titles.get(page_id, page["title"]),
                                    "setting": s})
        return out

    @Slot(str, result=str)
    def pageOf(self, path):
        return page_schema.page_for(path) or ""

    def _apply_edit(self, fn):
        if self._edit(fn):
            self._touch()

    @Slot(str)
    def resetValue(self, path):
        """Remove a setting so niri's default applies."""
        if self.config.get(path) is not None:
            self._apply_edit(lambda: self.config.remove(path))

    # -- group panels: what is set, what is unsaved

    def _touched(self, path: str, kind: str) -> dict[str, object]:
        """The unsaved edits one setting card made: path -> saved value."""
        if kind in _IDLE_KINDS:
            return self._idle_touched(path)
        unsaved = self.config.unsaved()
        if kind in _LEAF_KINDS:
            mine = [path]
        elif kind in _SWITCH_KINDS:
            mine = [path, path + "/on", path + "/off"]
        elif kind == "colors":
            mine = [p for p in unsaved if p.startswith(path + "/")
                    and p[len(path) + 1:].split("-", 1)[0] in ("active", "inactive", "urgent")]
        else:
            mine = [p for p in unsaved if p == path or p.startswith(path + "/")]
        return {p: unsaved[p] for p in mine if p in unsaved}

    def _summary(self, s: dict) -> str:
        """One set setting as a few words for a collapsed group."""
        path, kind, label = s["path"], s["kind"], s["label"]
        if kind in _IDLE_KINDS:
            return self._idle_summary(s)
        if kind in _SWITCH_KINDS:
            on = (self.config.is_on(path, s.get("default", False)) if kind == "onoff"
                  else self.isEnabled(path, s.get("default", True)))
            return f"{label} {'on' if on else 'off'}"
        if kind not in _LEAF_KINDS:
            return label
        value = self.config.get(path)
        if kind == "flag":
            return label if value is True else f"{label} off"
        if kind == "bool":
            return f"{label} {'on' if value else 'off'}"
        unit = s.get("unit", "")
        return f"{label} {_show(value)}" + (f" {unit}" if unit else "")

    def _group(self, page_id: str, index: int) -> list[dict]:
        groups = page_schema.PAGES.get(page_id, {}).get("groups", [])
        return groups[index]["settings"] if 0 <= index < len(groups) else []

    @Slot(str, str, result="QVariantMap")
    def settingState(self, path, kind):
        """{dirty, was, undoable} for a setting card's unsaved marker."""
        touched = self._touched(path, kind)
        single = kind in _LEAF_KINDS and list(touched) == [path]
        return {"dirty": bool(touched),
                "was": (_show(touched[path]) if touched[path] is not None else "niri default") if single else "",
                "undoable": bool(touched) and (kind in _LEAF_KINDS or kind in _SWITCH_KINDS)}

    @Slot(str, str)
    def undoSetting(self, path, kind):
        """Put a setting back to its saved value."""
        touched = self._touched(path, kind)
        if not touched or not (kind in _LEAF_KINDS or kind in _SWITCH_KINDS):
            return

        def apply():
            for p, old in touched.items():
                if old is None:
                    self.config.remove(p)
                else:
                    self.config.set(p, old)
        self._apply_edit(apply)

    @Slot(str, int, result="QVariantMap")
    def groupState(self, page_id, index):
        """{set, unsaved, resettable, summary} for one group of a settings page."""
        settings = self._group(page_id, index)
        is_set = [s for s in settings if (self._idle_set(s) if s["kind"] in _IDLE_KINDS
                                          else self.config.source(s["path"]))]
        words = [self._summary(s) for s in is_set]
        return {"set": len(is_set),
                "unsaved": sum(1 for s in settings if self._touched(s["path"], s["kind"])),
                "resettable": sum(1 for s in is_set if s["kind"] in _RESETTABLE_KINDS),
                "summary": " · ".join(words) if words else "All niri defaults"}

    @Slot(str, int)
    def resetGroup(self, page_id, index):
        """Remove every simple value a group sets, so niri's defaults apply (unsaved)."""
        paths = [s["path"] for s in self._group(page_id, index)
                 if s["kind"] in _RESETTABLE_KINDS and self.config.get(s["path"]) is not None]

        def apply():
            for p in paths:
                self.config.remove(p)
        if paths:
            self._apply_edit(apply)

    @Slot(str, "QVariant")
    def setDecimal(self, path, value):
        try:
            number = float(str(value).strip().replace(",", "."))
        except ValueError:
            return
        if not math.isfinite(number):
            return
        if self.config.get(path) != number:
            self._apply_edit(lambda: self.config.set(path, number))

    @Slot(str, str)
    def setText(self, path, text):
        """A string setting; empty text removes it."""
        if text == "":
            self.resetValue(path)
        elif self.config.get(path) != text:
            self._apply_edit(lambda: self.config.set(path, text))

    @Slot(str, str, result=str)
    def setNumbers(self, path, text):
        """Several numbers as one node, e.g. a calibration matrix. Returns an error or ""."""
        if not text.strip():
            self.resetValue(path)
            return ""
        try:
            numbers = [float(x) for x in text.replace(",", " ").split()]
        except ValueError:
            return "Type numbers separated by spaces"
        if not all(math.isfinite(n) for n in numbers):
            return "Type numbers separated by spaces"
        value = {"args": numbers, "props": {}}
        if self.config.get(path) != value:
            self._apply_edit(lambda: self.config.set(path, value))
        return ""

    @Slot(str, bool, bool)
    def setBool(self, path, on, default):
        """A node that takes true / false; niri's default removes it."""
        if on == default:
            self.resetValue(path)
        elif self.config.get(path) is not on:
            # Written as `name true`: a bare `name` is a flag, which these nodes reject.
            self._apply_edit(lambda: self.config.set(path, {"args": [on], "props": {}}))

    @Slot(str, bool, result=bool)
    def isEnabled(self, path, default):
        """A section that is on unless it has an `off` flag."""
        if self.config.get(path + "/off") is not None:
            return False
        return default or self.config.get(path) is not None

    @Slot(str, bool)
    def setEnabled(self, path, on):
        if on:
            self.resetValue(path + "/off")
        elif self.config.get(path + "/off") is None:
            self._apply_edit(lambda: self.config.set(path + "/off", True))

    @Slot(str, int, int)
    def setXY(self, path, x, y):
        value = {"args": [], "props": {"x": int(x), "y": int(y)}}
        if self.config.get(path) != value:
            self._apply_edit(lambda: self.config.set(path, value))

    @Slot(str, result="QVariantList")
    def xy(self, path):
        v = self.config.get(path)
        props = v.get("props", {}) if isinstance(v, dict) else {}
        return [props.get("x"), props.get("y")] if props else []

    # colours and gradients of focus-ring, border and tab-indicator

    @Slot(str, "QVariant", result="QVariantList")
    def blockColors(self, path, defaults):
        """Active, inactive and urgent: each colour, and its gradient if one is set.

        `gradient` is empty when there is none; `kdl` holds a gradient the
        editor cannot show (unknown props, a fractional angle).
        """
        if isinstance(defaults, QJSValue):
            defaults = defaults.toVariant()
        defaults = dict(defaults or {})
        out = []
        for state in gradients.STATES:
            cpath, gpath = f"{path}/{state}-color", f"{path}/{state}-gradient"
            color = self.config.get(cpath)
            node = self.config.get(gpath)
            value = gradients.read(node) if node is not None else None
            out.append({"state": state, "label": state.capitalize(),
                        "colorPath": cpath, "gradientPath": gpath,
                        "color": color if isinstance(color, str) else "",
                        "fallback": defaults.get(state, ""),
                        "gradient": value or {},
                        "kdl": "" if node is None or value else _props_text(node)})
        return out

    @Property("QVariantMap", constant=True)
    def gradientOptions(self):
        return {"rel": gradients.options(gradients.RELATIVE), "in": gradients.options(gradients.SPACES)}

    @Slot(str, result="QVariantMap")
    def gradientDefault(self, state):
        return gradients.default(state)

    @Slot(str, "QVariant", result=str)
    def setGradient(self, path, value):
        """Write a gradient. Returns an error for the user, or ""."""
        if isinstance(value, QJSValue):
            value = value.toVariant()
        try:
            node = {"args": [], "props": gradients.props_of(dict(value))}
        except ValueError as e:
            return str(e)
        if self.config.get(path) != node:
            self._apply_edit(lambda: self.config.set(path, node))
        return ""

    @Slot(str, result="QVariant")
    def text(self, path):
        """A value as it is written after the node name, for text fields."""
        v = self.config.get(path)
        if v is None or v is True:
            return ""
        if isinstance(v, dict):
            return " ".join(niri_core.format_value(a) for a in v.get("args", []))
        return str(v) if isinstance(v, str) else niri_core.format_value(v)

    # animations

    @Slot(str, result="QVariantMap")
    def animation(self, path):
        cfg = self.config
        spring = cfg.get(path + "/spring")
        props = spring.get("props", {}) if isinstance(spring, dict) else {}
        if cfg.get(path + "/off") is not None:
            mode = "off"
        elif spring is not None:
            mode = "spring"
        elif cfg.get(path + "/duration-ms") is not None or cfg.get(path + "/curve") is not None:
            mode = "easing"
        else:
            mode = "default"
        curve = cfg.get(path + "/curve")
        return {"mode": mode, "damping": props.get("damping-ratio", 1.0), "stiffness": props.get("stiffness", 800),
                "epsilon": props.get("epsilon", 0.0001), "duration": cfg.get(path + "/duration-ms", 250),
                "curve": curve if isinstance(curve, str) else "ease-out-cubic"}

    @Slot(str, str)
    def setAnimationMode(self, path, mode):
        cfg = self.config
        current = self.animation(path)
        if mode == current["mode"]:
            return

        def apply():
            for leaf in ("off", "spring", "duration-ms", "curve"):
                if cfg.get(f"{path}/{leaf}") is not None and not (mode == "off" and leaf != "off"):
                    cfg.remove(f"{path}/{leaf}")
            if mode == "off":
                cfg.set(path + "/off", True)
            elif mode == "spring":
                cfg.set(path + "/spring", {"args": [], "props": {
                    "damping-ratio": 1.0, "stiffness": 800, "epsilon": 0.0001}})
            elif mode == "easing":
                cfg.set(path + "/duration-ms", 250)
                cfg.set(path + "/curve", "ease-out-cubic")
        self._apply_edit(apply)

    @Slot(str, "QVariant", "QVariant", "QVariant")
    def setSpring(self, path, damping, stiffness, epsilon):
        try:
            value = {"args": [], "props": {"damping-ratio": float(str(damping).replace(",", ".")),
                                           "stiffness": int(float(stiffness)),
                                           "epsilon": float(str(epsilon).replace(",", "."))}}
        except ValueError:
            return
        if self.config.get(path + "/spring") != value:
            self._apply_edit(lambda: self.config.set(path + "/spring", value))

    # named workspaces

    @Property("QVariantList", notify=changed)
    def workspaces(self):
        out = []
        for p in self.config.tree.list(""):
            if not p.startswith("workspace["):
                continue
            name = p[len("workspace["):-1]
            src = self.config.source(p)
            output = self.config.get(p + "/open-on-output")
            out.append({"name": name, "output": output if isinstance(output, str) else "",
                        "where": f"{os.path.basename(src['file'])}:{src['line']}" if src else ""})
        return out

    @Slot(str, result=str)
    def addWorkspace(self, name):
        name = name.strip()
        if not name:
            return "Type a name"
        if any(w["name"] == name for w in self.workspaces):
            return f"There is already a workspace called {name}"
        self._apply_edit(lambda: self.config.set(f"workspace[{name}]", True))
        return ""

    @Slot(str)
    def removeWorkspace(self, name):
        self._apply_edit(lambda: self.config.remove(f"workspace[{name}]"))

    @Slot(str, str)
    def setWorkspaceOutput(self, name, output):
        path = f"workspace[{name}]/open-on-output"
        if output.strip():
            if self.config.get(path) != output.strip():
                self._apply_edit(lambda: self.config.set(path, output.strip()))
        else:
            self.resetValue(path)

    @Property("QVariantList", notify=changed)
    def outputNames(self):
        names = list(self._outputs)
        names += [p[len("output["):-1] for p in self.config.tree.list("") if p.startswith("output[")]
        return sorted(set(names))

    # suggestions for output and workspace names (rules, tablet and touch mapping)

    def _output_suggestions(self, refresh: bool) -> list[dict]:
        if refresh and self._version:
            # Ask niri again only when a monitor came or went since the last
            # time: every output has workspaces, so the event stream shows it.
            names = {w.get("output") for w in self.state.workspaces.values()} - {None}
            if names != self._output_names:
                self._outputs = ipc.outputs() or self._outputs
                self._output_names = names
        # A connected monitor can be named two ways, so it may get two rows:
        # by port (`by: "port"`) and by make, model and serial (`by: "monitor"`).
        # Both rows share `group`, which the list uses to colour them alike.
        out, seen = [], set()
        for group, (name, info) in enumerate(sorted(self._outputs.items())):
            make, model, serial = (str(info.get(k) or "").strip() for k in ("make", "model", "serial"))
            desc = " ".join(x for x in (make, model) if x) or "connected"
            out.append({"value": name, "note": f"{desc} · by port", "group": group, "by": "port",
                        "match": f"{name} {desc}"})
            seen.add(name.lower())
            if make and model and serial and "unknown" not in serial.lower():
                full = f"{make} {model} {serial}"
                out.append({"value": full, "note": f"same monitor as {name} · by make, model and serial",
                            "group": group, "by": "monitor", "match": full})
                seen.add(full.lower())
        for p in self.config.tree.list(""):
            if p.startswith("output[") and p[len("output["):-1].lower() not in seen:
                name = p[len("output["):-1]
                out.append({"value": name, "note": "in your config, not connected", "group": -1, "by": "",
                            "match": name})
                seen.add(name.lower())
        return out

    def _workspace_suggestions(self) -> list[dict]:
        return [{"value": w["name"], "note": f"named workspace on {w['output']}" if w["output"] else "named workspace",
                 "group": -1, "by": "", "match": w["name"]}
                for w in self.workspaces]

    @Slot(str, result="QVariantList")
    def suggestions(self, kind):
        """Names a field can take: {value, note, group, by, match}. `kind` is a schema's `suggest`;
        typing filters on `match`, so words in the note do not."""
        if kind == "outputs":
            return self._output_suggestions(refresh=True)
        if kind == "workspaces":
            return self._workspace_suggestions()
        return []

    @Slot(str, str, result=str)
    def suggestionNote(self, kind, value):
        """A warning when a name matches nothing niri knows of, or "" when it does."""
        value = str(value or "").strip()
        if not value or kind not in ("outputs", "workspaces"):
            return ""
        if kind == "outputs":
            if not self._version:
                return ""    # offline: we cannot tell which outputs exist
            known = [s["value"] for s in self._output_suggestions(refresh=False)]
            if any(k.lower() == value.lower() for k in known):    # niri ignores case here
                return ""
            return "No connected or configured output has this name; niri then uses the usual output."
        known = [s["value"] for s in self._workspace_suggestions()]
        if value in known:
            return ""
        same = [k for k in known if k.lower() == value.lower()]
        if same:
            return f"The named workspace is written “{same[0]}”."
        return "No named workspace has this name; niri then opens the window on the focused workspace."

    # startup commands

    @Slot(str, result="QVariantList")
    def startupList(self, kind):
        out = []
        for i, entry in enumerate(self.config.rules(kind)):
            args = [str(a) for a in entry.get("args", [])]
            text = args[0] if kind == "spawn-sh-at-startup" and args else shlex.join(args)
            out.append({"index": i, "text": text, "disabled": bool(entry.get("disabled"))})
        return out

    @Slot(str, int, str, result=str)
    def setStartup(self, kind, index, text):
        """Add (index -1) or change one startup command. Returns an error or ""."""
        text = text.strip()
        if not text:
            return "Type a command"
        if kind == "spawn-sh-at-startup":
            args = [text]
        else:
            try:
                args = shlex.split(text)
            except ValueError as e:
                return f"Check the quotes: {e}"
        entries = self.config.rules(kind)
        entry = {"args": args, "props": {}, "comment": ""}
        if 0 <= index < len(entries):
            if entries[index].get("args") == args:
                return ""
            entry["comment"] = entries[index].get("comment", "")
            if entries[index].get("disabled"):
                entry["disabled"] = True
            entries[index] = entry
        else:
            entries.append(entry)
        self._apply_edit(lambda: self.config.set_rules(kind, entries))
        return ""

    @Slot(str, int, bool)
    def setStartupEnabled(self, kind, index, on):
        """Turn a startup command on, or off (commented out with /-)."""
        entries = self.config.rules(kind)
        if 0 <= index < len(entries) and bool(on) == bool(entries[index].get("disabled")):
            if on:
                entries[index].pop("disabled")
            else:
                entries[index]["disabled"] = True
            self._apply_edit(lambda: self.config.set_rules(kind, entries))

    @Slot(str, int)
    def removeStartup(self, kind, index):
        entries = self.config.rules(kind)
        if 0 <= index < len(entries):
            del entries[index]
            self._apply_edit(lambda: self.config.set_rules(kind, entries))

    # idle & power (see idle.py)

    _IDLE_COMMENT = "Idle timers: lock, screens off, suspend (niri settings › Idle & power)"

    def _idle_units(self) -> list[dict]:
        """Enabled or running swayidle / hypridle user units, asked at most every 10 s."""
        now = time.monotonic()
        if getattr(self, "_units_at", None) is None or now - self._units_at > 10:
            self._units, self._units_at = idle.systemd_units(), now
        return self._units

    def _idle_find(self, saved: bool = False) -> dict:
        """Where idle is set up, now or as last saved."""
        unsaved = self.config.unsaved()
        entries = {k: (unsaved[k] or []) if saved and k in unsaved else self.config.rules(k) for k in idle.KINDS}
        return idle.find(entries, self._idle_units())

    @staticmethod
    def _idle_locker_default() -> str:
        return next((n for n in idle.LOCKERS if idle.installed(n)), "swaylock")

    def _idle_view(self, saved: bool = False) -> dict:
        """The fields the cards show: {on, lock, screens, suspend, locker, before_sleep} (seconds)."""
        f = self._idle_find(saved)
        m = f["model"] or idle.new_model(self._idle_locker_default())
        if f["state"] == "readonly":   # its timers are listed on the Idle daemon card instead
            m = dict(m, lock=0, screens=0, suspend=0, before_sleep="")
        return {"on": f["state"] == "managed" and not f["disabled"], "lock": m["lock"], "screens": m["screens"],
                "suspend": m["suspend"], "locker": idle.model_locker(m) or self._idle_locker_default(),
                "before_sleep": bool(m["before_sleep"])}

    def _idle_touched(self, path: str) -> dict:
        field = path.split("/", 1)[1]
        if not any(k in self.config.unsaved() for k in idle.KINDS):
            return {}
        was = self._idle_view(saved=True)[field]
        return {path: was} if self._idle_view()[field] != was else {}

    def _idle_set(self, s: dict) -> bool:
        field = s["path"].split("/", 1)[1]
        if field == "on":
            return self._idle_find()["state"] != "none"
        return self._idle_find()["state"] == "managed" and field != "locker" and bool(self._idle_view()[field])

    def _idle_summary(self, s: dict) -> str:
        v = self._idle_view()[s["path"].split("/", 1)[1]]
        if s["kind"] == "idletimer":
            return f"{s['label']} {v // 60} min"
        if s["kind"] == "idle":
            return "Idle timers on" if v else "Idle timers off"
        return s["label"]

    @Property("QVariantMap", notify=changed)
    def idleState(self):
        """Everything the Idle & power page shows."""
        f = self._idle_find()
        view = self._idle_view()
        daemon = f["daemon"] or "swayidle"
        where = ""
        if f["kind"]:
            node = self.config.tree.top_nodes(f["kind"])[f["index"]]
            where = f"{os.path.basename(node['file'])}:{node['line']}"
        warnings = []
        if not idle.installed(daemon):
            warnings.append(f"{daemon} is not installed, so nothing locks the screen, turns it off or suspends. "
                            f"Install the {daemon} package; the settings here are kept until then.")
        uses_locker = f["state"] == "none" or (view["lock"] or view["before_sleep"])
        if f["state"] != "readonly" and uses_locker and not idle.installed(view["locker"]):
            warnings.append(f"{view['locker']} is not installed: pick another screen locker or install it.")
        if f["state"] == "managed" and f["unit"]:
            warnings.append(f"{f['unit']['daemon']} also runs as the systemd user unit {f['unit']['name']}, "
                            "so two idle daemons may run. Disable the unit with "
                            f"systemctl --user disable --now {f['unit']['name']}.")
        if view["suspend"] and view["lock"] and view["suspend"] <= view["lock"] and not view["before_sleep"]:
            warnings.append("The computer suspends before the screen locks; turn on Lock before sleep.")
        return {
            "state": f["state"], "on": view["on"], "daemon": daemon, "reason": f["reason"],
            "text": f["text"], "kind": f["kind"], "where": where, "timers": f["timers"],
            "lock": view["lock"], "screens": view["screens"], "suspend": view["suspend"],
            "locker": view["locker"], "beforeSleep": view["before_sleep"],
            "lockers": [{"label": n + ("" if idle.installed(n) else " (not installed)"), "value": n}
                        for n in idle.LOCKERS],
            "warnings": warnings, "installed": idle.installed(daemon),
            "running": bool(idle.running(daemon)), "connected": self._version is not None,
            "unsavedIdle": any(k in self.config.unsaved() for k in idle.KINDS)
            and self._idle_command() != self._idle_command(saved=True),
        }

    def _idle_write(self, model: dict | None = None, disabled: bool | None = None):
        """Write the swayidle entry with a changed model and/or on/off state.
        Adds a new spawn-at-startup entry when there is none yet."""
        f = self._idle_find()
        if f["state"] == "readonly":
            self._notice = "Idle is set up in a way this page does not edit: " + f["reason"]
            self.changed.emit()
            return
        model = model or f["model"] or idle.new_model(self._idle_locker_default())
        argv = idle.build(model)
        if f["state"] == "none":
            entries = self.config.rules(idle.SPAWN)
            entry = {"args": argv, "props": {}, "comment": self._IDLE_COMMENT}
            if disabled:
                entry["disabled"] = True
            entries.append(entry)
            self._apply_edit(lambda: self.config.set_rules(idle.SPAWN, entries))
            return
        kind, index = f["kind"], f["index"]
        entries = self.config.rules(kind)
        old = entries[index]
        off = f["disabled"] if disabled is None else disabled
        if model == f["model"] and off == f["disabled"]:
            return
        new = dict(old, args=argv if kind == idle.SPAWN else [shlex.join(argv)])
        new.pop("disabled", None)
        if off:
            new["disabled"] = True
        entries[index] = new
        self._apply_edit(lambda: self.config.set_rules(kind, entries))

    @Slot(bool)
    def setIdleEnabled(self, on):
        """Turn the idle timers on (adding swayidle to the startup commands the
        first time), or off (the entry is commented out with /-, keeping its timers)."""
        self._idle_write(disabled=not on)

    @Slot(str, int)
    def setIdleTimer(self, field, minutes):
        """Lock, screens or suspend after this many minutes; 0 turns it off."""
        f = self._idle_find()
        if f["state"] == "managed" and field in idle.TIMERS:
            self._idle_write(idle.with_change(f["model"], field, max(0, int(minutes)) * 60))

    @Slot(str)
    def setIdleLocker(self, name):
        f = self._idle_find()
        if f["state"] == "managed" and name in idle.LOCKERS:
            self._idle_write(idle.with_change(f["model"], "locker", name))

    @Slot(bool)
    def setIdleBeforeSleep(self, on):
        f = self._idle_find()
        if f["state"] == "managed":
            self._idle_write(idle.with_change(f["model"], "before_sleep", bool(on)))

    @Slot()
    def showIdleSource(self):
        f = self._idle_find()
        if f["kind"]:
            node = self.config.tree.top_nodes(f["kind"])[f["index"]]
            self.sourceRequested.emit(node["file"], node["line"])

    @Slot()
    def refreshIdle(self):
        """Ask systemd again, e.g. after a unit was disabled in a terminal."""
        self._units_at = None
        self.changed.emit()

    def _idle_command(self, saved: bool = False) -> list[str] | None:
        """The command niri starts for idle, as saved or as edited; None when off or not ours."""
        f = self._idle_find(saved)
        if f["state"] != "managed" or f["disabled"]:
            return None
        if f["kind"] == idle.SPAWN_SH:
            return ["sh", "-c", f["text"]]
        return idle.build(f["model"]) if f["model"] else None

    def _idle_run(self, command: list[str] | None, verb: str) -> str:
        """Stop the running swayidle and start `command` through niri. Returns a
        few words for the footer."""
        if self._version is None:
            return " · idle timers apply the next time niri starts"
        stopped = idle.stop("swayidle")
        if command is None:
            return " · swayidle stopped" if stopped else ""
        if not idle.installed("swayidle"):
            return " · swayidle is not installed, so the idle timers do not run yet"
        if ipc.request({"Action": {"Spawn": {"command": command}}}) is None:
            return " · could not start swayidle through niri; it starts the next time niri does"
        return f" · swayidle {verb}"

    def _idle_apply(self, before: list[str] | None) -> str:
        """After a save: restart swayidle if its command changed."""
        after = self._idle_command(saved=True)
        if after == before:
            return ""
        return self._idle_run(after, "restarted" if before and idle.running("swayidle") else "started")

    @Slot()
    def restartIdle(self):
        """Run the saved idle command now, replacing any running swayidle."""
        self._notice = "Idle timers" + self._idle_run(self._idle_command(saved=True), "restarted").replace(
            " · ", ": ", 1)
        self.changed.emit()

    # environment

    @Property("QVariantList", notify=changed)
    def environment(self):
        found: dict[str, dict] = {}
        for e in self.config.tree.entries("environment"):
            args = e["value"]["args"]
            value = args[0] if args else None
            found[e["name"]] = {"name": e["name"], "value": "" if value is None else str(value),
                                "unset": value is None,
                                "where": f"{os.path.basename(e['file'])}:{e['line']}"}
        return list(found.values())

    @Slot(str, str, result=str)
    def setEnv(self, name, value):
        name = name.strip()
        if not name or any(c in name for c in " =/\\"):
            return "A variable name has no spaces, = or slashes"
        if self.config.get(f"environment/{name}") != value:
            self._apply_edit(lambda: self.config.set(f"environment/{name}", value))
        return ""

    @Slot(str)
    def removeEnv(self, name):
        self._apply_edit(lambda: self.config.remove(f"environment/{name}"))

    # -- source editor and links between settings and source

    @Slot(str)
    def showSource(self, path):
        """Open Config files where a setting is written."""
        src = self.config.source(path)
        if src:
            self.sourceRequested.emit(src["file"], src["line"])

    @Slot(str, result=str)
    def fileText(self, path):
        try:
            return self.config.tree.render(path)
        except KeyError:
            return ""

    @Slot(str, result=bool)
    def fileWritable(self, path):
        return self.config._writable(os.path.normpath(path))

    @Slot(str, str, result="QVariantMap")
    def setFileText(self, path, text):
        """Take the editor's text as an unsaved change. Returns {error, line}."""
        try:
            self.config.set_text(path, text)
        except niri_core.KdlError as e:
            return {"error": e.message, "line": e.line}
        except ReadOnlyError as e:
            return {"error": str(e), "line": 0}
        self._rewatch()
        self._touch()
        return {"error": "", "line": 0}

    @Slot(str, int, result="QVariantMap")
    def pathAt(self, path, line):
        """The setting on a line of a file, and the page that edits it."""
        try:
            at = self.config.tree.path_at(path, line)
        except (KeyError, niri_core.KdlError):
            at = None
        page = page_schema.page_for(at) if at else None
        titles = {i: t for _, pages in SECTIONS for i, t in pages}
        return {"path": (at or "").replace("/", " › "), "page": page or "",
                "pageTitle": titles.get(page, "") if page else ""}
