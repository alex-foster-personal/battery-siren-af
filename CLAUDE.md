# battery-siren-af

One script, `battery_siren.py`: a macOS launchd agent that plays a siren once per low battery. Standard library only, Python 3.9 or newer.

- Test: `python3 -m unittest discover -s tests -v`
- Tests must not play sound, change the volume or call `launchctl`.
- Do not run `--install`, `--uninstall`, `--test-fire`, an unmuted `--simulate`, or the script with no command unless the user asks: they change the machine or can make loud noise.
- Fail with an error rather than assume a battery reading.
- Keep README.md, including "Known gaps", true to the code.
