#!/usr/bin/env python3
"""battery-siren-af: play a siren once when a Mac laptop's battery drops below 10%.

A launchd agent runs this script every 60 seconds. Each run reads `pmset -g batt`,
decides whether to sound the siren, and records that decision on disk, so one
discharge gives one siren even across restarts and sleep. See README.md.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import plistlib
import re
import subprocess
import sys
import wave
from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class CFG:
    """Thresholds, paths and the shape of the sound."""

    LABEL = "io.github.alex-foster-personal.battery-siren-af"

    FIRE_BELOW_PERCENT = 10  # strictly below this, on battery: siren
    RESET_AT_PERCENT = 20  # at or above this: episode over, re-arm
    TICK_SECONDS = 60

    SCRIPT = Path(__file__).resolve()
    DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "battery-siren-af"
    STATE_DIR_ENV = "BATTERY_SIREN_STATE_DIR"  # used by --simulate and the tests
    STATE_DIR = Path(os.environ.get(STATE_DIR_ENV) or DEFAULT_STATE_DIR)
    PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    SYSTEM_VOLUME = 100  # 0-100, output volume while the siren plays

    SIREN_SECONDS = 3.0
    SIREN_SAMPLE_RATE = 44100
    SIREN_LOW_HZ = 600.0
    SIREN_HIGH_HZ = 1200.0
    SIREN_SWEEPS = 3  # up-and-down wails within SIREN_SECONDS
    SIREN_AMPLITUDE = 0.9  # of 16-bit full scale
    SIREN_FADE_SECONDS = 0.02  # stops the start and end from clicking


class SirenError(RuntimeError):
    """A reading or a system command that cannot be trusted. Never swallowed."""


@dataclass(frozen=True)
class BatteryReading:
    percent: int
    on_ac: bool


@dataclass(frozen=True)
class Decision:
    action: str  # fire | fire-muted | already-fired | hold | reset-ac | reset-recovered
    fired_after: bool
    reason: str


def _state_file() -> Path:
    return CFG.STATE_DIR / "state.json"


def _log_file() -> Path:
    return CFG.STATE_DIR / "siren.log"


def _error_file() -> Path:
    return CFG.STATE_DIR / "launchd.err"


def _mute_file() -> Path:
    return CFG.STATE_DIR / "muted"


def _wav_file() -> Path:
    return CFG.STATE_DIR / "siren.wav"


# ----------------------------------------------------------------------------
# System commands
# ----------------------------------------------------------------------------


def _run(argv: list[str], timeout: int = 15) -> str:
    """Run a command and return its stdout, or raise SirenError."""
    command = " ".join(argv)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SirenError(f"could not run {command!r}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SirenError(f"{command!r} exited {proc.returncode}: {detail!r}")
    return proc.stdout.strip()


# ----------------------------------------------------------------------------
# Battery
# ----------------------------------------------------------------------------

_SOURCE_RE = re.compile(r"Now drawing from '([^']+)'")
_BATTERY_LINE_RE = re.compile(r"^\s*-InternalBattery\S*\s.*?(\d{1,3})%;", re.MULTILINE)


def parse_pmset_batt(raw: str) -> BatteryReading:
    """Turn `pmset -g batt` output into a reading, or raise.

    There is no fallback percentage or power source: a made-up "100%" would leave
    the alarm silently useless.
    """
    source_match = _SOURCE_RE.search(raw)
    if not source_match:
        raise SirenError(f"no \"Now drawing from '...'\" line in pmset output: {raw!r}")
    source = source_match.group(1)
    if source == "AC Power":
        on_ac = True
    elif source == "Battery Power":
        on_ac = False
    else:
        raise SirenError(f"unrecognized power source {source!r} in pmset output: {raw!r}")

    percent_match = _BATTERY_LINE_RE.search(raw)
    if not percent_match:
        raise SirenError(f"no internal battery percentage in pmset output: {raw!r}")
    percent = int(percent_match.group(1))
    if percent > 100:
        raise SirenError(f"battery percentage {percent} out of range in: {raw!r}")

    return BatteryReading(percent=percent, on_ac=on_ac)


def read_battery() -> BatteryReading:
    return parse_pmset_batt(_run(["/usr/bin/pmset", "-g", "batt"]))


# ----------------------------------------------------------------------------
# Decision (no I/O)
# ----------------------------------------------------------------------------


def decide(reading: BatteryReading, fired: bool, muted: bool) -> Decision:
    """Decide what this run should do.

    The two reset cases come before the fire case, so a Mac plugged in at 5%
    re-arms instead of sounding.
    """
    if reading.on_ac:
        return Decision("reset-ac", False, "on AC power")
    elif reading.percent >= CFG.RESET_AT_PERCENT:
        return Decision(
            "reset-recovered",
            False,
            f"{reading.percent}% is at or above {CFG.RESET_AT_PERCENT}%",
        )
    elif reading.percent >= CFG.FIRE_BELOW_PERCENT:
        # The flag is carried unchanged, so a 9/10/9 wobble cannot sound twice.
        return Decision(
            "hold",
            fired,
            f"{reading.percent}% is between {CFG.FIRE_BELOW_PERCENT}% and {CFG.RESET_AT_PERCENT}%",
        )
    elif fired:
        return Decision("already-fired", True, "already handled this discharge")
    elif muted:
        return Decision("fire-muted", True, f"would sound at {reading.percent}%, but muted")
    else:
        return Decision("fire", True, f"{reading.percent}% on battery")


# ----------------------------------------------------------------------------
# State and log
# ----------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_state() -> dict:
    """The saved state, or an empty one before the first run."""
    if not _state_file().exists():
        return {}
    return json.loads(_state_file().read_text())


def _write_state(state: dict) -> None:
    CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _state_file().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(_state_file())  # atomic, so a killed run cannot truncate the flag


def _log(line: str) -> None:
    CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
    stamped = f"{_utc_now()} {line}"
    with _log_file().open("a") as handle:
        handle.write(stamped + "\n")
    print(stamped, flush=True)


# ----------------------------------------------------------------------------
# Sound
# ----------------------------------------------------------------------------


def write_siren_wav(path: Path) -> None:
    """Write a rising and falling wail as 16-bit mono WAV."""
    rate = CFG.SIREN_SAMPLE_RATE
    total = int(rate * CFG.SIREN_SECONDS)
    fade = int(rate * CFG.SIREN_FADE_SECONDS)
    samples = array("h")
    phase = 0.0
    for index in range(total):
        cycle = (index / total * CFG.SIREN_SWEEPS) % 1.0
        ramp = 1.0 - abs(2.0 * cycle - 1.0)  # 0 -> 1 -> 0
        freq = CFG.SIREN_LOW_HZ + (CFG.SIREN_HIGH_HZ - CFG.SIREN_LOW_HZ) * ramp
        phase += 2.0 * math.pi * freq / rate  # accumulated, so the pitch never jumps
        envelope = min(1.0, index / fade, (total - 1 - index) / fade)
        samples.append(int(math.sin(phase) * envelope * CFG.SIREN_AMPLITUDE * 32767))
    if sys.byteorder == "big":
        samples.byteswap()

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())


def _osascript(script: str) -> str:
    return _run(["/usr/bin/osascript", "-e", script])


def _raise_volume() -> str | None:
    """Turn the output volume up. Returns the AppleScript that puts it back.

    A volume failure is logged and does not stop the siren: the alarm matters more
    than the slider. Returns None when nothing was changed.
    """
    try:
        volume = _osascript("output volume of (get volume settings)")
        muted = _osascript("output muted of (get volume settings)")
        if not volume.isdigit():  # some outputs have no software volume control
            _log(f"[WARN] output volume is {volume!r}, playing at the current level")
            return None
        _osascript(f"set volume output volume {CFG.SYSTEM_VOLUME} without output muted")
    except SirenError as exc:
        _log(f"[WARN] could not raise the volume, playing at the current level: {exc}")
        return None
    mute_clause = "with" if muted == "true" else "without"
    return f"set volume output volume {volume} {mute_clause} output muted"


def play_siren(keep_volume: bool) -> None:
    write_siren_wav(_wav_file())
    restore = None if keep_volume else _raise_volume()
    try:
        _run(["/usr/bin/afplay", str(_wav_file())], timeout=60)
    finally:
        if restore is not None:
            try:
                _osascript(restore)
            except SirenError as exc:
                _log(f"[WARN] could not restore the volume: {exc}")


# ----------------------------------------------------------------------------
# launchd
# ----------------------------------------------------------------------------


def build_plist(python: str, keep_volume: bool) -> dict:
    arguments = [python, str(CFG.SCRIPT)]
    if keep_volume:
        arguments.append("--keep-volume")
    return {
        "Label": CFG.LABEL,
        "ProgramArguments": arguments,
        "StartInterval": CFG.TICK_SECONDS,
        "RunAtLoad": True,
        "StandardErrorPath": str(_error_file()),
    }


def _is_loaded() -> bool:
    proc = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{os.getuid()}/{CFG.LABEL}"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def install_agent(keep_volume: bool) -> None:
    if os.environ.get(CFG.STATE_DIR_ENV):
        raise SirenError(f"unset {CFG.STATE_DIR_ENV} before installing")
    read_battery()  # refuse to install on a Mac this cannot read
    CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
    CFG.PLIST.parent.mkdir(parents=True, exist_ok=True)
    if _is_loaded():
        _run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{CFG.LABEL}"], timeout=60)
    CFG.PLIST.write_bytes(plistlib.dumps(build_plist(sys.executable, keep_volume)))
    _run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(CFG.PLIST)], timeout=60)
    print(f"[OK] installed and started {CFG.LABEL}")
    print(f"     {CFG.PLIST}")
    print(f"     runs {sys.executable} {CFG.SCRIPT}")


def uninstall_agent() -> None:
    if _is_loaded():
        _run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{CFG.LABEL}"], timeout=60)
        print(f"[OK] stopped {CFG.LABEL}")
    else:
        print(f"[OK] {CFG.LABEL} was not running")
    if CFG.PLIST.exists():
        CFG.PLIST.unlink()
        print(f"[OK] removed {CFG.PLIST}")
    else:
        print(f"[OK] no file at {CFG.PLIST}")


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------


def cmd_tick(reading: BatteryReading, keep_volume: bool) -> None:
    state = _read_state()
    decision = decide(reading, fired=state.get("fired", False), muted=_mute_file().exists())

    if decision.action == "fire":
        play_siren(keep_volume)  # if this raises, the flag stays clear and the next run retries

    changed = decision.action != state.get("last_decision")
    now = _utc_now()
    state.update(
        fired=decision.fired_after,
        last_decision=decision.action,
        last_reason=decision.reason,
        updated=now,
    )
    if decision.action in ("fire", "fire-muted"):
        state["fired_at"] = now
    elif not decision.fired_after:
        state["fired_at"] = None
    _write_state(state)

    if changed:  # one line per change, not one per minute
        _log(
            f"pct={reading.percent} ac={str(reading.on_ac).lower()} "
            f"decision={decision.action} reason={decision.reason!r}"
        )


def cmd_status() -> None:
    reading = read_battery()
    state = _read_state()
    print(f"battery        : {reading.percent}%")
    print(f"power source   : {'AC power' if reading.on_ac else 'battery'}")
    print(f"agent loaded   : {_is_loaded()}")
    print(f"muted          : {_mute_file().exists()}")
    print(f"already fired  : {state.get('fired', False)}")
    print(f"fired at (UTC) : {state.get('fired_at')}")
    print(f"last decision  : {state.get('last_decision')} ({state.get('last_reason')})")
    print(f"last run (UTC) : {state.get('updated')}")
    print(f"thresholds     : sound below {CFG.FIRE_BELOW_PERCENT}%, "
          f"re-arm at {CFG.RESET_AT_PERCENT}% or on AC power")
    print(f"log            : {_log_file()}")
    print(f"errors         : {_error_file()}")


def parse_simulate(spec: str) -> BatteryReading:
    """Build a pretend reading from 'PERCENT:battery' or 'PERCENT:ac'.

    Refuses the real state folder, so a simulation can never set or clear the flag
    that a real low battery depends on.
    """
    if CFG.STATE_DIR.resolve() == CFG.DEFAULT_STATE_DIR.resolve():
        raise SirenError(f"--simulate requires {CFG.STATE_DIR_ENV} set to a scratch folder")
    match = re.fullmatch(r"([0-9]{1,3}):(battery|ac)", spec)
    if not match or int(match.group(1)) > 100:
        raise SirenError(f"--simulate wants PERCENT:battery or PERCENT:ac (0-100), got {spec!r}")
    return BatteryReading(percent=int(match.group(1)), on_ac=match.group(2) == "ac")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Play a siren once when the battery drops below {CFG.FIRE_BELOW_PERCENT}%. "
        "With no command, check the battery once."
    )
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--install", action="store_true", help="start checking every minute")
    command.add_argument("--uninstall", action="store_true", help="stop and remove the agent")
    command.add_argument("--status", action="store_true", help="show battery and siren state")
    command.add_argument("--test-fire", action="store_true", help="play the siren now")
    command.add_argument("--mute", action="store_true", help="no low battery siren until --unmute")
    command.add_argument("--unmute", action="store_true", help="let the siren sound again")
    command.add_argument(
        "--simulate",
        metavar="PERCENT:SOURCE",
        help=f"run one check on a pretend reading such as 9:battery (needs {CFG.STATE_DIR_ENV}; "
        "plays the siren if it decides to)",
    )
    parser.add_argument(
        "--keep-volume",
        action="store_true",
        help="leave the system volume alone (with --install, this is remembered)",
    )
    args = parser.parse_args(argv)

    try:
        if args.install:
            install_agent(args.keep_volume)
        elif args.uninstall:
            uninstall_agent()
        elif args.status:
            cmd_status()
        elif args.test_fire:
            play_siren(args.keep_volume)
            print("[OK] played the siren")
        elif args.mute:
            CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
            _mute_file().touch()
            print("[OK] muted")
        elif args.unmute:
            _mute_file().unlink(missing_ok=True)
            print("[OK] unmuted")
        elif args.simulate is not None:
            cmd_tick(parse_simulate(args.simulate), args.keep_volume)
        else:
            cmd_tick(read_battery(), args.keep_volume)
    except SirenError as exc:
        print(f"[ERROR] {_utc_now()} {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
