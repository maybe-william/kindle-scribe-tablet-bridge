# ScribeTabletBridge V0 headless tests

From the repository root in your virtual environment:

```sh
python3 -m pip install -r requirements.txt
python3 scripts/test.py
```

The strict runner fails on skips, unexpected failures and background thread
exceptions. It exercises real local SSH, independently generated evdev input,
calibration, a recording desktop backend, actual Lua executed with Lupa and
mocked Quartz event construction. No test captures the real desktop or posts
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
