"""Idle & power: the swayidle command line, finding an existing setup, and the page's edits."""
import difflib
import os
import unittest
from unittest import mock

from niri_settings import idle

from .test_pages import HAVE_NIRI, Base

FULL = ["swayidle", "-w", "timeout", "300", "swaylock -f", "timeout", "600", "niri msg action power-off-monitors",
        "timeout", "1800", "systemctl suspend", "before-sleep", "swaylock -f"]


class Parse(unittest.TestCase):
    def test_round_trip(self):
        m = idle.parse(FULL)
        self.assertEqual((m["lock"], m["screens"], m["suspend"]), (300, 600, 1800))
        self.assertEqual(m["before_sleep"], "swaylock -f")
        self.assertEqual(idle.model_locker(m), "swaylock")
        self.assertEqual(idle.build(m), FULL)

    def test_commands_are_kept_as_written(self):
        argv = ["swayidle", "timeout", "120", "swaylock -f -c 000000", "timeout", "240",
                "niri msg action power-off-monitors", "resume", "niri msg action power-on-monitors",
                "timeout", "900", "systemctl suspend-then-hibernate"]
        m = idle.parse(argv)
        self.assertEqual(m["flags"], [])
        self.assertEqual(m["screens_resume"], "niri msg action power-on-monitors")
        self.assertEqual(idle.build(m), argv)

    def test_what_cannot_be_edited_is_refused(self):
        for argv in (
            ["swaylock"],
            ["swayidle", "-C", "/some/config"],
            ["swayidle", "timeout", "300", "notify-send idle"],
            ["swayidle", "timeout", "300", "swaylock -f", "resume", "notify-send back"],
            ["swayidle", "timeout", "300", "swaylock -f", "timeout", "600", "swaylock -f"],
            ["swayidle", "timeout", "5m", "swaylock -f"],
            ["swayidle", "after-resume", "notify-send hi"],
            ["swayidle", "before-sleep", "playerctl pause"],
            ["swayidle", "timeout", "300", "swaylock -f", "before-sleep", "gtklock -d"],
            ["swayidle", "timeout", "300"],
        ):
            with self.assertRaises(idle.Unsupported, msg=argv):
                idle.parse(argv)

    def test_changes(self):
        m = idle.parse(FULL)
        m2 = idle.with_change(m, "locker", "gtklock")
        self.assertEqual((m2["lock_cmd"], m2["before_sleep"]), ("gtklock -d", "gtklock -d"))
        self.assertEqual(m["lock_cmd"], "swaylock -f")           # the original is left alone
        off = idle.with_change(m2, "lock", 0)
        self.assertNotIn("gtklock -d", idle.build(idle.with_change(off, "before_sleep", False)))
        # the locker is remembered while nothing uses it
        back = idle.with_change(idle.with_change(off, "before_sleep", False), "lock", 60)
        self.assertEqual(idle.build(back)[2:5], ["timeout", "60", "gtklock -d"])
        self.assertEqual(idle.with_change(m, "suspend", 0)["suspend"], 0)
        self.assertNotIn("systemctl suspend", idle.build(idle.with_change(m, "suspend", 0)))

    def test_shell_entries(self):
        sh = {"args": ["swayidle -w timeout 300 'swaylock -f' before-sleep 'swaylock -f'"]}
        self.assertEqual(idle.words_of(idle.SPAWN_SH, sh)[:4], ["swayidle", "-w", "timeout", "300"])
        piped = {"args": ["swayidle -w timeout 300 'swaylock -f' | logger"]}
        self.assertIsNone(idle.words_of(idle.SPAWN_SH, piped))
        quoted_pipe = {"args": ["swayidle timeout 300 'pidof hyprlock || hyprlock &'"]}
        self.assertEqual(idle.words_of(idle.SPAWN_SH, quoted_pipe)[3], "pidof hyprlock || hyprlock &")


class Find(unittest.TestCase):
    def test_nothing(self):
        self.assertEqual(idle.find({"spawn-at-startup": [{"args": ["waybar"]}]})["state"], "none")

    def test_one_entry_is_managed(self):
        f = idle.find({"spawn-at-startup": [{"args": ["waybar"]}, {"args": FULL}]})
        self.assertEqual((f["state"], f["kind"], f["index"]), ("managed", "spawn-at-startup", 1))
        self.assertEqual(f["model"]["lock"], 300)

    def test_a_turned_off_entry_is_managed_and_off(self):
        f = idle.find({"spawn-at-startup": [{"args": FULL, "disabled": True}]})
        self.assertEqual((f["state"], f["disabled"]), ("managed", True))

    def test_read_only_setups(self):
        cases = {
            "custom": {"spawn-at-startup": [{"args": ["swayidle", "timeout", "60", "notify-send x"]}]},
            "two": {"spawn-at-startup": [{"args": FULL}], "spawn-sh-at-startup": [{"args": ["swayidle -w"]}]},
            "wrapped": {"spawn-at-startup": [{"args": ["uwsm", "app", "--", "swayidle", "-w"]}]},
            "piped": {"spawn-sh-at-startup": [{"args": ["swayidle -w timeout 60 'swaylock -f' 2>&1 | logger"]}]},
            "hypridle": {"spawn-at-startup": [{"args": ["hypridle"]}]},
        }
        for name, entries in cases.items():
            f = idle.find(entries)
            self.assertEqual(f["state"], "readonly", name)
            self.assertTrue(f["reason"], name)
        self.assertEqual(idle.find(cases["custom"])["timers"],
                         [{"event": "after 60 s", "command": "notify-send x"}])

    def test_a_systemd_unit(self):
        unit = {"name": "swayidle.service", "daemon": "swayidle", "path": "/x/swayidle.service",
                "exec": "/usr/bin/swayidle -w timeout 300 'swaylock -f'"}
        f = idle.find({}, [unit])
        self.assertEqual(f["state"], "readonly")
        self.assertIn("swayidle.service", f["reason"])
        self.assertEqual(f["timers"], [{"event": "after 300 s", "command": "swaylock -f"}])
        # an entry in the config wins, with the unit noted
        f = idle.find({"spawn-at-startup": [{"args": FULL}]}, [unit])
        self.assertEqual((f["state"], f["unit"]["name"]), ("managed", "swayidle.service"))

    def test_hypridle_conf(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as fh:
            fh.write("general {\n    before_sleep_cmd = loginctl lock-session  # lock first\n}\n"
                     "listener {\n    timeout = 300\n    on-timeout = loginctl lock-session\n}\n"
                     "# listener { timeout = 1 }\n")
        self.addCleanup(os.unlink, fh.name)
        self.assertEqual(idle.hypridle_timers(fh.name), [
            {"event": "after 300 s", "command": "loginctl lock-session"},
            {"event": "before-sleep", "command": "loginctl lock-session"}])


class Page(Base):
    """The Idle & power page against a real config; systemd and PATH are faked."""

    def setUp(self):
        super().setUp()
        for target, value in (("systemd_units", []), ("running", [])):
            p = mock.patch.object(idle, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(idle, "installed", side_effect=lambda name: name in ("swayidle", "swaylock"))
        p.start()
        self.addCleanup(p.stop)

    def write(self, text):
        folder = os.path.join(self.tmp, "src")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "config.kdl")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_turning_on_adds_one_line_and_keeps_the_rest(self):
        b = self.load()
        before = self.text()
        self.assertEqual(b.idleState["state"], "none")
        b.setIdleEnabled(True)
        st = b.idleState
        self.assertEqual((st["state"], st["on"], st["lock"], st["screens"], st["suspend"]),
                         ("managed", True, 300, 600, 0))
        self.assertEqual(st["locker"], "swaylock")
        text = self.text()
        self.assertIn('// Idle timers: lock, screens off, suspend (niri settings › Idle & power)\n'
                      'spawn-at-startup "swayidle" "-w" "timeout" "300" "swaylock -f" "timeout" "600" '
                      '"niri msg action power-off-monitors" "before-sleep" "swaylock -f"\n', text)
        # nothing else changed: only the comment, the line and a blank line before them are new
        diff = list(difflib.ndiff(before.splitlines(), text.splitlines()))
        self.assertFalse([d for d in diff if d.startswith("- ")])
        added = [d[2:] for d in diff if d.startswith("+ ")]
        self.assertEqual(len(added), 3, added)
        self.assertEqual(added[0], "")
        self.assertEqual(b.startupList("spawn-at-startup")[1]["text"][:8], "swayidle")
        self.assertTrue(b.settingState("idle/on", "idle")["dirty"])
        self.assertFalse(b.settingState("idle/suspend", "idletimer")["dirty"])
        if HAVE_NIRI:
            self.assert_valid()

    def test_edits(self):
        b = self.load()
        b.setIdleEnabled(True)
        b.setIdleTimer("suspend", 30)
        b.setIdleTimer("lock", 0)
        b.setIdleLocker("gtklock")
        st = b.idleState
        self.assertEqual((st["lock"], st["suspend"], st["locker"], st["beforeSleep"]), (0, 1800, "gtklock", True))
        self.assertIn('"timeout" "1800" "systemctl suspend" "before-sleep" "gtklock -d"', self.text())
        self.assertTrue(any("gtklock is not installed" in w for w in st["warnings"]))
        b.setIdleBeforeSleep(False)
        self.assertNotIn("gtklock", self.text())
        b.setIdleTimer("lock", 40)
        self.assertIn("suspends before the screen locks", " ".join(b.idleState["warnings"]))
        b.setIdleTimer("lock", 0)
        # off comments the line out; the timers stay
        b.setIdleEnabled(False)
        self.assertIn('\n/-spawn-at-startup "swayidle"', self.text())
        self.assertEqual((b.idleState["on"], b.idleState["suspend"]), (False, 1800))
        b.setIdleEnabled(True)
        self.assertIn('\nspawn-at-startup "swayidle"', self.text())
        self.assertEqual(self.cfg.pending_count(), 1)
        if HAVE_NIRI:
            self.assert_valid()

    def test_an_existing_shell_line_is_edited_in_place(self):
        path = self.write('// my idle\nspawn-sh-at-startup "swayidle -w timeout 120 \'swaylock -f -c 000000\'"\n'
                          'spawn-at-startup "waybar"  // bar\n')
        b = self.load(path)
        st = b.idleState
        self.assertEqual((st["state"], st["kind"], st["lock"], st["where"]),
                         ("managed", "spawn-sh-at-startup", 120, "config.kdl:2"))
        b.setIdleTimer("screens", 10)
        self.assertEqual(self.text(),
                         '// my idle\nspawn-sh-at-startup "swayidle -w timeout 120 \'swaylock -f -c 000000\' '
                         'timeout 600 \'niri msg action power-off-monitors\'"\n'
                         'spawn-at-startup "waybar"  // bar\n')
        b.setIdleTimer("screens", 10)     # no change, no edit
        self.assertEqual(self.cfg.pending_count(), 1)

    def test_a_setup_it_cannot_edit_is_left_alone(self):
        path = self.write('spawn-at-startup "swayidle" "-w" "timeout" "60" "notify-send idle"\n')
        b = self.load(path)
        st = b.idleState
        self.assertEqual(st["state"], "readonly")
        self.assertIn("notify-send idle", st["reason"])
        b.setIdleEnabled(False)
        b.setIdleTimer("lock", 3)
        b.setIdleLocker("gtklock")
        self.assertEqual(self.cfg.pending_count(), 0)
        self.assertIn("does not edit", b.notice)

    def test_missing_swayidle_is_reported(self):
        with mock.patch.object(idle, "installed", return_value=False):
            b = self.load()
            warnings = " ".join(b.idleState["warnings"])
        self.assertIn("swayidle is not installed", warnings)
        self.assertIn("swaylock is not installed", warnings)

    def test_search_finds_the_page(self):
        b = self.load()
        for query in ("suspend", "screens off", "lock screen", "sleep", "swayidle"):
            self.assertIn("idle", {h["page"] for h in b.searchSettings(query)}, query)

    @unittest.skipUnless(HAVE_NIRI, "niri is not installed")
    def test_save_snapshots_and_offline_does_not_touch_processes(self):
        b = self.load()
        b.setIdleEnabled(True)
        with mock.patch.object(idle, "stop") as stop:
            b.save()
            stop.assert_not_called()         # loaded offline: nothing to restart
        self.assertIn("apply the next time niri starts", b.notice)
        self.assertEqual(self.cfg.pending_count(), 0)
        self.assertTrue(self.cfg.snapshots())
        self.assertEqual(b.idleState["state"], "managed")

    def test_save_restarts_swayidle_through_niri(self):
        b = self.load()
        b._version = "26.04"                 # pretend niri answers
        b.setIdleEnabled(True)
        before = b._idle_command(saved=True)
        self.assertIsNone(before)
        with mock.patch.object(idle, "stop", return_value=0) as stop, \
                mock.patch("niri_settings.ipc.request", return_value="Handled") as request:
            self.assertEqual(b._idle_apply(None), "")      # nothing saved yet: unchanged
            b.config.unsaved = lambda: {}    # as after the save
            msg = b._idle_apply(None)
        stop.assert_called_once_with("swayidle")
        sent = request.call_args[0][0]["Action"]["Spawn"]["command"]
        self.assertEqual(sent[:2], ["swayidle", "-w"])
        self.assertIn("swayidle started", msg)


if __name__ == "__main__":
    unittest.main()
