"""Idle & power: lock, screens off and suspend through an idle daemon (no Qt).

niri has no idle timers of its own. This module reads and writes a swayidle
command line kept as a `spawn-at-startup` entry in the config:

    spawn-at-startup "swayidle" "-w" "timeout" "300" "swaylock -f" \
        "timeout" "600" "niri msg action power-off-monitors" "before-sleep" "swaylock -f"

A command is edited only when every part of it maps to a field here (a lock,
screens-off or suspend timeout, a before-sleep lock, the -w and -d flags).
Anything else (a resume command on the lock, a custom timeout, a pipe, a
hypridle setup or a systemd unit) is shown read-only and never rewritten.

swayidle asks with ext-idle-notify for the plain idle notification, which
idle inhibitors (video players, a Caffeine toggle) hold back.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess

SPAWN = "spawn-at-startup"
SPAWN_SH = "spawn-sh-at-startup"
KINDS = (SPAWN, SPAWN_SH)
DAEMONS = ("swayidle", "hypridle")

# name -> command swayidle runs. With -w swayidle waits for each command, so
# the locker must fork once the screen is locked (or run in the background).
LOCKERS = {
    "swaylock": "swaylock -f",
    "hyprlock": "pidof hyprlock || hyprlock &",
    "gtklock": "gtklock -d",
}
SCREENS_OFF = "niri msg action power-off-monitors"
SCREENS_ON = "niri msg action power-on-monitors"
SUSPEND = "systemctl suspend"
SUSPENDS = ("systemctl suspend", "systemctl suspend-then-hibernate", "systemctl hibernate",
            "systemctl hybrid-sleep", "loginctl suspend")
FLAGS = ("-w", "-d")

TIMERS = ("lock", "screens", "suspend")
# What a new setup starts with, in seconds (0: off).
DEFAULTS = {"lock": 300, "screens": 600, "suspend": 0}
_SHELL_OPS = set("();<>|&")


class Unsupported(Exception):
    """A command this page cannot edit without losing something."""


def locker_of(cmd: str) -> str | None:
    """The known locker a command runs, e.g. "swaylock" for `swaylock -f -c 000000`."""
    for word in re.findall(r"[\w./-]+", cmd):
        name = os.path.basename(word)
        if name in LOCKERS:
            return name
    return None


def _norm(cmd: str) -> str:
    return " ".join(cmd.split())


def parse(argv: list[str]) -> dict:
    """A swayidle command line as a model; raises Unsupported if any part is unknown.

    The model: {flags, lock, lock_cmd, screens, screens_cmd, screens_resume,
    suspend, suspend_cmd, before_sleep}. Timeouts are seconds, 0 for off;
    commands are kept as written so an unchanged one is written back as is.
    """
    if not argv or os.path.basename(argv[0]) != "swayidle":
        raise Unsupported("not a swayidle command")
    m = {"flags": [], "lock": 0, "lock_cmd": "", "screens": 0, "screens_cmd": "", "screens_resume": "",
         "suspend": 0, "suspend_cmd": "", "before_sleep": ""}
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] not in FLAGS or argv[i] in m["flags"]:
            raise Unsupported(f"the option {argv[i]}")
        m["flags"].append(argv[i])
        i += 1
    while i < len(argv):
        event = argv[i]
        if event == "timeout":
            if i + 2 >= len(argv):
                raise Unsupported("a timeout without a command")
            try:
                secs = int(argv[i + 1])
            except ValueError:
                raise Unsupported(f"the timeout {argv[i + 1]!r}") from None
            if secs <= 0:
                raise Unsupported(f"the timeout {secs}")
            cmd = argv[i + 2]
            i += 3
            resume = ""
            if i + 1 < len(argv) and argv[i] == "resume":
                resume = argv[i + 1]
                i += 2
            if locker_of(cmd):
                slot = "lock"
            elif _norm(cmd) == SCREENS_OFF:
                slot = "screens"
            elif _norm(cmd) in SUSPENDS:
                slot = "suspend"
            else:
                raise Unsupported(f"the timeout command {cmd!r}")
            if m[slot]:
                raise Unsupported(f"two {slot} timeouts")
            if resume and not (slot == "screens" and _norm(resume) == SCREENS_ON):
                raise Unsupported(f"the resume command {resume!r}")
            m[slot], m[slot + "_cmd"] = secs, cmd
            if resume:
                m["screens_resume"] = resume
        elif event == "before-sleep":
            if i + 1 >= len(argv):
                raise Unsupported("before-sleep without a command")
            cmd = argv[i + 1]
            if not locker_of(cmd) or m["before_sleep"]:
                raise Unsupported(f"the before-sleep command {cmd!r}")
            m["before_sleep"] = cmd
            i += 2
        else:
            raise Unsupported(f"the event {event!r}")
    if m["lock_cmd"] and m["before_sleep"] and locker_of(m["lock_cmd"]) != locker_of(m["before_sleep"]):
        raise Unsupported("two different lockers")
    return m


def build(m: dict) -> list[str]:
    """The swayidle command line for a model, in a fixed order."""
    argv = ["swayidle", *m.get("flags", [])]
    if m.get("lock"):
        argv += ["timeout", str(m["lock"]), m["lock_cmd"]]
    if m.get("screens"):
        argv += ["timeout", str(m["screens"]), m.get("screens_cmd") or SCREENS_OFF]
        if m.get("screens_resume"):
            argv += ["resume", m["screens_resume"]]
    if m.get("suspend"):
        argv += ["timeout", str(m["suspend"]), m.get("suspend_cmd") or SUSPEND]
    if m.get("before_sleep"):
        argv += ["before-sleep", m["before_sleep"]]
    return argv


def new_model(locker: str) -> dict:
    """A fresh setup: lock, then screens off, and lock before sleep."""
    cmd = LOCKERS[locker]
    return {"flags": ["-w"], "lock": DEFAULTS["lock"], "lock_cmd": cmd, "screens": DEFAULTS["screens"],
            "screens_cmd": SCREENS_OFF, "screens_resume": "", "suspend": DEFAULTS["suspend"],
            "suspend_cmd": SUSPEND, "before_sleep": cmd}


def model_locker(m: dict) -> str | None:
    return locker_of(m.get("lock_cmd") or "") or locker_of(m.get("before_sleep") or "")


def with_change(m: dict, field: str, value) -> dict:
    """A copy of the model with one field changed: a timer's seconds, the
    locker's name, or before_sleep on/off."""
    m = dict(m)
    # lock_cmd is kept while the lock timer is off: it remembers the locker,
    # and build() leaves it out.
    if not m.get("lock_cmd"):
        m["lock_cmd"] = m.get("before_sleep") or LOCKERS["swaylock"]
    if field in TIMERS:
        m[field] = max(0, int(value))
    elif field == "locker":
        if value not in LOCKERS:
            raise ValueError(value)
        if model_locker(m) != value:
            m["lock_cmd"] = LOCKERS[value]
            if m["before_sleep"]:
                m["before_sleep"] = LOCKERS[value]
    elif field == "before_sleep":
        m["before_sleep"] = m["lock_cmd"] if value else ""
    else:
        raise ValueError(field)
    return m


# -- reading startup entries


def words_of(kind: str, entry: dict) -> list[str] | None:
    """The argv a startup entry runs, or None when a shell would run more than
    one plain command (pipes, `;`, `&&`) or the quoting is broken."""
    args = [str(a) for a in entry.get("args", [])]
    if kind == SPAWN:
        return args
    if not args:
        return None
    lex = shlex.shlex(args[0], posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return None
    if any(t and set(t) <= _SHELL_OPS for t in tokens):
        return None
    try:
        return shlex.split(args[0])
    except ValueError:
        return None


def entry_text(kind: str, entry: dict) -> str:
    args = [str(a) for a in entry.get("args", [])]
    return (args[0] if args else "") if kind == SPAWN_SH else shlex.join(args)


def _daemon_in(kind: str, entry: dict) -> str | None:
    """The idle daemon a startup entry starts, if any."""
    words = words_of(kind, entry)
    if words and os.path.basename(words[0]) in DAEMONS:
        return os.path.basename(words[0])
    text = entry_text(kind, entry)
    for d in DAEMONS:
        if re.search(rf"(^|[\s/'\"]){d}(\s|$|['\"])", text):
            return d
    return None


def find(entries: dict[str, list[dict]], units: list[dict] | None = None) -> dict:
    """Where idle is set up, from the startup entries of both kinds.

    `units` are enabled or running systemd user units (see `systemd_units`).
    Returns {state, daemon, kind, index, disabled, text, model, reason, timers, unit}:
    state "none" (nothing yet), "managed" (an entry this page edits) or
    "readonly" (something it shows but does not touch).
    """
    units = units or []
    found = [(kind, i, e, _daemon_in(kind, e)) for kind in KINDS for i, e in enumerate(entries.get(kind, []))]
    found = [f for f in found if f[3]]
    on = [f for f in found if not f[2].get("disabled")]
    out = {"state": "none", "daemon": "", "kind": "", "index": -1, "disabled": False, "text": "",
           "model": None, "reason": "", "timers": [], "unit": None}

    def place(f):
        kind, i, e, daemon = f
        out.update(daemon=daemon, kind=kind, index=i, disabled=bool(e.get("disabled")), text=entry_text(kind, e))

    if len(on) > 1:
        place(on[0])
        out.update(state="readonly", reason=f"{len(on)} startup commands start an idle daemon; "
                   "remove all but one in Startup apps to edit it here.")
        out["timers"] = [t for f in on for t in timers_of(f[0], f[2])]
        return out
    pick = on[0] if on else None
    if pick is None:
        # A turned-off swayidle entry this page can edit: show it as off.
        for f in reversed(found):
            words = words_of(f[0], f[2])
            if f[3] == "swayidle" and words:
                try:
                    parse(words)
                except Unsupported:
                    continue
                pick = f
                break
    if pick is not None:
        place(pick)
        kind, i, e, daemon = pick
        words = words_of(kind, e)
        if daemon == "hypridle":
            out.update(state="readonly", reason="hypridle is set up in ~/.config/hypr/hypridle.conf. "
                       "Edit its timers there.", timers=hypridle_timers())
        elif not words or os.path.basename(words[0]) != "swayidle":
            out.update(state="readonly", reason="swayidle is started through another command; "
                       "edit it in Startup apps.", timers=timers_of(kind, e))
        else:
            try:
                out.update(state="managed", model=parse(words))
            except Unsupported as err:
                out.update(state="readonly", reason=f"This swayidle command has {err}, which this page "
                           "cannot edit without losing it. Edit it in Startup apps.", timers=timers_of(kind, e))
        live_units = [u for u in units if not out["disabled"]]
        if live_units and out["state"] != "none":
            out["unit"] = live_units[0]
        return out
    if units:
        u = units[0]
        out.update(state="readonly", daemon=u["daemon"], unit=u, text=u.get("exec", ""),
                   reason=f"{u['daemon']} runs as the systemd user unit {u['name']} "
                   f"({u['path'] or 'enabled'}). Edit it there, or disable the unit to manage idle here.")
        if u["daemon"] == "hypridle":
            out["timers"] = hypridle_timers()
        elif u.get("exec"):
            try:
                out["timers"] = _timers(shlex.split(u["exec"]))
            except ValueError:
                pass
    return out


def _timers(argv: list[str]) -> list[dict]:
    """Every event of a swayidle command line, read leniently, for display."""
    out, i = [], 1
    while i < len(argv):
        if argv[i] == "timeout" and i + 2 < len(argv):
            out.append({"event": f"after {argv[i + 1]} s", "command": argv[i + 2]})
            i += 3
        elif argv[i] in ("resume", "before-sleep", "after-resume", "lock", "unlock") and i + 1 < len(argv):
            out.append({"event": argv[i], "command": argv[i + 1]})
            i += 2
        else:
            i += 1
    return out


def timers_of(kind: str, entry: dict) -> list[dict]:
    words = words_of(kind, entry)
    if words is None:
        try:
            words = shlex.split(entry_text(kind, entry))
        except ValueError:
            return []
    start = next((i for i, w in enumerate(words) if os.path.basename(w) == "swayidle"), None)
    return _timers(words[start:]) if start is not None else []


def hypridle_conf() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "hypr", "hypridle.conf")


def hypridle_timers(path: str | None = None) -> list[dict]:
    """The listeners of hypridle.conf, for display."""
    try:
        with open(path or hypridle_conf(), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    text = re.sub(r"(?m)#.*$", "", text)
    out = []
    for body in re.findall(r"listener\s*\{([^}]*)\}", text):
        secs = re.search(r"(?m)^\s*timeout\s*=\s*(\d+)", body)
        cmd = re.search(r"(?m)^\s*on-timeout\s*=\s*(.+?)\s*$", body)
        if secs and cmd:
            out.append({"event": f"after {secs.group(1)} s", "command": cmd.group(1)})
    sleep = re.search(r"(?m)^\s*before_sleep_cmd\s*=\s*(.+?)\s*$", text)
    if sleep:
        out.append({"event": "before-sleep", "command": sleep.group(1)})
    return out


# -- the system: units, installed programs, the running daemon


def _systemctl(*args: str) -> str:
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip()


def systemd_units() -> list[dict]:
    """swayidle and hypridle user units that are enabled or running:
    [{name, daemon, path, exec}]."""
    out = []
    for daemon in DAEMONS:
        name = daemon + ".service"
        enabled = _systemctl("is-enabled", name)
        active = _systemctl("is-active", name)
        if enabled not in ("enabled", "enabled-runtime", "linked") and active != "active":
            continue
        path = _systemctl("show", "-P", "FragmentPath", name)
        exec_line = ""
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip().startswith("ExecStart="):
                        exec_line = line.split("=", 1)[1].strip().lstrip("-@:+!")
        except OSError:
            pass
        out.append({"name": name, "daemon": daemon, "path": path, "exec": exec_line})
    return out


def installed(name: str) -> bool:
    return shutil.which(name) is not None


def running(name: str = "swayidle") -> list[int]:
    """Pids of this user's processes with this name."""
    pids, uid = [], os.getuid()
    try:
        names = os.listdir("/proc")
    except OSError:
        return pids
    for p in names:
        if not p.isdigit():
            continue
        try:
            if os.stat(f"/proc/{p}").st_uid != uid:
                continue
            with open(f"/proc/{p}/comm", encoding="utf-8") as fh:
                if fh.read().strip() == name:
                    pids.append(int(p))
        except OSError:
            continue
    return pids


def stop(name: str = "swayidle") -> int:
    """End this user's running daemon; returns how many were signalled."""
    import signal
    count = 0
    for pid in running(name):
        try:
            os.kill(pid, signal.SIGTERM)
            count += 1
        except OSError:
            pass
    return count
