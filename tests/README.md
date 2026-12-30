# kindle-scribe-tablet-bridge V0 headless tests

From the repository root in your virtual environment:

```sh
python3 -m pip install -r requirements.txt
python3 scripts/test.py
```

The strict runner fails on skips, unexpected failures and background thread
exceptions. It exercises real local SSH, independently generated evdev input,
calibration, a recording desktop backend, actual Lua executed with Lupa and
mocked Quartz and Windows User32 event construction. No test captures the real desktop or posts
native input. The real Kindle and Krita are a separate manual acceptance test.

The old test modules and benchmark are preserved under `historical/` for
migration/provenance; they depended on omitted TCP, native Kindle modes, old
private interfaces or the not-yet-rebuilt GUI. See historical/README.md for
the replacement coverage. They are not counted in the current test run.

## Safe CLI discovery against a loopback-only emulator

Terminal 1:

```sh
python3 -m tests.kindle_stub --port 2222 --known-hosts /tmp/scribe-stub-known-hosts
```

Terminal 2:

```sh
python3 -m src.main --config /tmp/scribe-stub-profile.json --host 127.0.0.1 \
    --port 2222 --user root --password kindle-test-only \
    --known-hosts /tmp/scribe-stub-known-hosts --list-devices
```

The ordinary CLI without --list-devices can inject desktop input and capture
your screen. Use test_pipeline for a non-injecting end-to-end simulation.

## Guided terminal setup (macOS and Windows)

Run without arguments to exercise the planned permission and connection flow:

```sh
python3 -m src.main
```

On macOS the wizard requests Accessibility and Screen Recording before SSH.
On Windows it checks synthetic pen creation and local desktop capture instead.
On both platforms it collects host/port/user and the password or optional private key,
inspects both KOReader patch files without taking over the screen, and offers
to display/install missing Lua sources. It refuses to overwrite conflicts.
After installing, restart KOReader and re-enable SSH; only after a new check
can the drawing session begin. Ctrl-C disconnects back to the login prompt;
type :q to quit there. Connection preferences are saved after successful
inspection, never the password or key passphrase.

If permissions were denied, grant them in System Settings and restart the
responsible terminal/app before rerunning. Local Network access is verified
by SSH reachability rather than a fabricated permission preflight; ordinary
Terminal command-line tools normally have local network access on macOS.

Explicit argument-based commands below remain available.

## Manual hardware acceptance (macOS)

1. Verify the Kindle's SSH host key using your normal SSH client/known_hosts.
2. Use --host, --port, --user, and --ask-password (or --key-file and optionally
   --ask-key-passphrase). The saved profile never includes secrets.
3. Run with --install-patches if the independently authored patches are not
   installed. Existing different files are not overwritten. Restart KOReader,
   then re-enable SSH.
4. As a read-only connection check, use --list-devices.
5. Remove the action flag to run the mirrored tablet session. Accessibility
   and Screen Recording permissions must be granted to the running terminal
   or app; restart if macOS requires it.
6. Hover, draw a few pressure-sensitive strokes in Krita, lift, rotate, and
   verify the reference updates over the drawable region. Press Ctrl-C to
   restore the reader. On lost SSH, renewal stops and the Lua lease expires
   within approximately 30 seconds (plus the next UI tick).

## Manual hardware acceptance (Windows)

Requires an interactive Windows 10 (version 1809 or later) or Windows 11
desktop and Python. Use a normal PowerShell window (not an elevated prompt)
with Krita running at normal user privilege:

```powershell
py -m pip install -r requirements.txt
py -m src.main
```

Use the same verified SSH host key, credentials and guided KOReader installation
flow as on macOS. In Krita, select Settings > Configure Krita > Tablet Settings
> Windows 8+ Pointer Input (Windows Ink), then restart Krita. WinTab is not the
interface provided by this bridge; no custom driver or additional pip package is
required. Verify hover, pressure, tilt, eraser (if present), and lift-triggered
mirroring. The auxiliary button generates an independent right mouse button,
like the macOS adapter. Test disconnect/reconnect and loss of SSH. Verify
cursor/image alignment with display scaling above 100% and a monitor to the
left/above the primary display. Reconnect after changing the display layout.

The Windows pointer injection API currently exposes 1024 pressure steps
(0–1024 normalized), not physical pen barrel twist. Only the primary display
is drawable, and the actual Windows Ink/Krita integration still needs manual
validation. Normal privilege and an unlocked interactive desktop are assumed;
secure desktops and higher-integrity apps may reject injection or capture.
There is no attempt to bypass Windows restrictions.

For a Windows-native regression subset (no Unix shell needed):

```powershell
py scripts/test.py tests.test_windows_backend tests.test_cli tests.test_guided tests.test_session -v
```

The full strict suite also exercises POSIX shell scripts; run that suite on
macOS or Linux. Linux can run SSH maintenance / tests but does not yet have
native pen injection or screen mirroring, so drawing is explicitly refused.
