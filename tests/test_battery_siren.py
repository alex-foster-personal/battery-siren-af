"""Tests for battery-siren-af. Nothing here plays sound, changes volume or calls launchd.

Run from the repository root: python3 -m unittest discover -s tests -v
"""

import contextlib
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import battery_siren as siren


def _pmset(source: str, percent: int) -> str:
    """Made-up text in the shape of `pmset -g batt` output."""
    return (
        f"Now drawing from '{source}'\n"
        f" -InternalBattery-0 (id=1234567)\t{percent}%; discharging; 1:00 remaining present: true\n"
    )


class ParseTests(unittest.TestCase):
    def test_reads_percentage_and_source(self):
        self.assertEqual(siren.parse_pmset_batt(_pmset("AC Power", 64)), siren.BatteryReading(64, True))
        self.assertEqual(siren.parse_pmset_batt(_pmset("Battery Power", 7)), siren.BatteryReading(7, False))

    def test_unrecognized_output_raises(self):
        for raw in (
            "",
            "Now drawing from 'AC Power'\n",
            " -InternalBattery-0 (id=1)\t50%; charging;\n",
            _pmset("UPS Power", 50),
            _pmset("Battery Power", 101),
            "Now drawing from 'AC Power'\n -Example UPS (id=1)\t50%; charging;\n",
        ):
            with self.subTest(raw=raw), self.assertRaises(siren.SirenError):
                siren.parse_pmset_batt(raw)


class DecisionTests(unittest.TestCase):
    def _actions(self, readings, muted=False):
        fired, actions = False, []
        for percent, on_ac in readings:
            decision = siren.decide(siren.BatteryReading(percent, on_ac), fired, muted)
            fired = decision.fired_after
            actions.append(decision.action)
        return actions

    def test_wobble_around_ten_percent_fires_once(self):
        actions = self._actions([(p, False) for p in (11, 9, 10, 9, 19, 8)])
        self.assertEqual(actions, ["hold", "fire", "hold", "already-fired", "hold", "already-fired"])

    def test_recharging_rearms(self):
        actions = self._actions([(9, False), (9, True), (9, False), (20, False), (9, False)])
        self.assertEqual(actions, ["fire", "reset-ac", "fire", "reset-recovered", "fire"])

    def test_muted_consumes_the_discharge(self):
        self.assertEqual(self._actions([(9, False), (8, False)], muted=True), ["fire-muted", "already-fired"])


class CommandTests(unittest.TestCase):
    """Real commands against a scratch folder, with system programs intercepted."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.calls = []
        self.fail_player = False
        self.loaded = False
        self.pmset_output = _pmset("Battery Power", 55)
        self.volume = "30\n"
        for patcher in (
            mock.patch.object(siren.CFG, "STATE_DIR", self.state),
            mock.patch.object(siren.subprocess, "run", self._fake_run),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_run(self, argv, **_kwargs):
        self.calls.append(argv)
        code, out = 0, ""
        if argv[0].endswith("afplay"):
            code = 1 if self.fail_player else 0
        elif argv[0].endswith("pmset"):
            out = self.pmset_output
        elif argv[:2] == ["/bin/launchctl", "print"]:
            code = 0 if self.loaded else 1
        elif "output volume of" in argv[-1]:
            out = self.volume
        elif "output muted of" in argv[-1]:
            out = "true\n"
        return subprocess.CompletedProcess(argv, code, out, "")

    def _main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return siren.main(list(args))

    def _scripts(self):
        return [c[-1] for c in self.calls if c[0].endswith("osascript")]

    def _plays(self):
        return sum(c[0].endswith("afplay") for c in self.calls)

    def test_low_battery_plays_once_and_restores_volume(self):
        for _ in range(3):
            self.assertEqual(self._main("--simulate", "9:battery"), 0)
        self.assertEqual(self._plays(), 1)
        self.assertEqual(self._scripts()[-2], "set volume output volume 100 without output muted")
        self.assertEqual(self._scripts()[-1], "set volume output volume 30 with output muted")
        log = (self.state / "siren.log").read_text()
        self.assertEqual(log.count("decision=fire "), 1)
        self.assertEqual(len(log.splitlines()), 2)  # fire, then already-fired

    def test_keep_volume_never_touches_the_slider(self):
        self._main("--simulate", "9:battery", "--keep-volume")
        self.assertEqual((self._plays(), self._scripts()), (1, []))

    def test_mute_and_unmute(self):
        self._main("--mute")
        self._main("--simulate", "9:battery")
        self.assertEqual(self._plays(), 0)
        self._main("--unmute")
        self._main("--simulate", "50:ac")
        self._main("--simulate", "9:battery")
        self.assertEqual(self._plays(), 1)

    def test_failed_playback_restores_volume_and_retries(self):
        self.fail_player = True
        self.assertEqual(self._main("--simulate", "9:battery"), 1)
        self.assertEqual(self._scripts()[-1], "set volume output volume 30 with output muted")
        self.assertFalse((self.state / "state.json").exists())
        self.fail_player = False
        self.assertEqual(self._main("--simulate", "9:battery"), 0)
        self.assertEqual(self._plays(), 2)

    def test_test_fire_leaves_the_flag_alone(self):
        self.assertEqual(self._main("--test-fire"), 0)
        self.assertEqual(self._plays(), 1)
        self.assertFalse((self.state / "state.json").exists())

    def test_status_reports_without_changing_anything(self):
        self._main("--simulate", "9:battery")
        before = sorted((f.name, f.read_bytes()) for f in self.state.iterdir())
        plays = self._plays()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(siren.main(["--status"]), 0)
        for line in ("battery        : 55%", "agent loaded   : False", "already fired  : True"):
            self.assertIn(line, out.getvalue())
        self.assertEqual(sorted((f.name, f.read_bytes()) for f in self.state.iterdir()), before)
        self.assertEqual(self._plays(), plays)

    def test_install_then_uninstall(self):
        plist = self.state / "LaunchAgents" / "agent.plist"
        with mock.patch.object(siren.CFG, "PLIST", plist), mock.patch.dict(os.environ):
            os.environ.pop(siren.CFG.STATE_DIR_ENV, None)
            self.assertEqual(self._main("--install"), 0)
            self.assertEqual(plistlib.loads(plist.read_bytes())["Label"], siren.CFG.LABEL)
            self.assertEqual(self.calls[-1][:2], ["/bin/launchctl", "bootstrap"])
            self.assertEqual(self._main("--uninstall"), 0)
            self.assertFalse(plist.exists())

    def _install(self, *args, state_dir_env=None):
        """Run --install with the plist redirected into the scratch folder."""
        self.plist = self.state / "LaunchAgents" / "agent.plist"
        with mock.patch.object(siren.CFG, "PLIST", self.plist), mock.patch.dict(os.environ):
            os.environ.pop(siren.CFG.STATE_DIR_ENV, None)
            if state_dir_env:
                os.environ[siren.CFG.STATE_DIR_ENV] = state_dir_env
            return self._main("--install", *args)

    def test_install_remembers_keep_volume(self):
        self.assertEqual(self._install("--keep-volume"), 0)
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["ProgramArguments"][-1], "--keep-volume")

    def test_reinstall_stops_the_running_agent_first(self):
        self.loaded = True
        self.assertEqual(self._install(), 0)
        launchctl = [c[1] for c in self.calls if c[0] == "/bin/launchctl"]
        self.assertEqual(launchctl, ["print", "bootout", "bootstrap"])

    def test_install_refuses_a_scratch_state_folder(self):
        self.assertEqual(self._install(state_dir_env=str(self.state)), 1)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.calls, [])

    def test_install_refuses_without_an_internal_battery(self):
        self.pmset_output = "Now drawing from 'AC Power'\n"
        self.assertEqual(self._install(), 1)
        self.assertFalse(self.plist.exists())

    def test_output_without_volume_control_still_sounds(self):
        self.volume = "missing value\n"
        self.assertEqual(self._main("--simulate", "9:battery"), 0)
        self.assertEqual(self._plays(), 1)
        self.assertFalse([s for s in self._scripts() if s.startswith("set volume")])
        self.assertIn("[WARN]", (self.state / "siren.log").read_text())

    def test_bad_simulate_values_are_rejected(self):
        for spec in ("", "9", "9:mains", "abc:ac", "101:battery", "-1:battery", "9:battery:x"):
            with self.subTest(spec=spec):
                self.assertEqual(self._main(f"--simulate={spec}"), 1)
        self.assertEqual(self.calls, [])

    def test_simulate_refuses_the_real_state_folder(self):
        with mock.patch.object(siren.CFG, "DEFAULT_STATE_DIR", self.state):
            self.assertEqual(self._main("--simulate", "9:battery"), 1)
        self.assertEqual(self.calls, [])


class GeneratedFileTests(unittest.TestCase):
    def test_siren_wav_is_three_seconds_of_audible_mono(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "siren.wav"
            siren.write_siren_wav(path)
            with wave.open(str(path), "rb") as wav:
                self.assertEqual((wav.getnchannels(), wav.getsampwidth()), (1, 2))
                self.assertEqual(wav.getnframes(), 3 * wav.getframerate())
                samples = array("h", wav.readframes(wav.getnframes()))
        if sys.byteorder == "big":
            samples.byteswap()
        self.assertGreater(max(samples), 0.8 * 32767)
        self.assertLess(min(samples), -0.8 * 32767)

    def test_plist_runs_this_script(self):
        plist = plistlib.loads(plistlib.dumps(siren.build_plist("/usr/bin/python3", keep_volume=True)))
        self.assertEqual(
            plist["ProgramArguments"],
            ["/usr/bin/python3", str(ROOT / "battery_siren.py"), "--keep-volume"],
        )
        self.assertEqual((plist["StartInterval"], plist["RunAtLoad"]), (60, True))

    def test_script_starts_and_prints_help(self):
        env = {k: v for k, v in os.environ.items() if k != "BATTERY_SIREN_STATE_DIR"}
        proc = subprocess.run(
            [sys.executable, str(ROOT / "battery_siren.py"), "--help"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--install", proc.stdout)


if __name__ == "__main__":
    unittest.main()
