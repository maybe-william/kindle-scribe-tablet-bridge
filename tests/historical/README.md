# Historical contract inventory (not an executable suite)

These are the previously authored tests against the discarded application API.
They are preserved as behavioral/provenance reference, not imported by the
new suite. The .py.txt extension prevents accidental discovery by unittest or
pytest. No upstream implementation is copied into the reconstruction.

Replacement coverage:
- Parser, framing, queue pressure, hover barriers, rotation, SSH trust and
  shutdown: test_events, test_connector, test_config, test_pen_handler.
- Geometry, pressure, tilt and device bounds: test_config, test_calibration.
- Session ownership and shutdown: test_session, test_pipeline.
- Headless discovery, authorization, install intent and profile: test_cli.
- Real loopback SSH drawing, bursts, rotation, loss and mirroring: test_pipeline.
- KOReader lease and rendering: test_koreader_screen, test_reference_screen.
- Native tablet event adapter: test_macos_backend (Quartz test double).

Obsolete TCP/native Kindle daemon, shortcut protocol, GUI widget internals,
old config schema, private dispatcher seams are deliberately not implemented.
The old latency benchmark instrument depends on those discarded interfaces and
is not a current performance measurement. Restore comparable latency metrics
with the new public boundaries in a later performance pass. These archived
tests are not counted as passing; individual remaining contracts should be
reviewed when adding functionality.
