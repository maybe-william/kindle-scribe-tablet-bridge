# Kindle Scribe Tablet Bridge

Turn your jailbroken Kindle Scribe into a wireless, pressure-sensitive drawing tablet with live grayscale screen mirroring using KOReader.

**kindle-scribe-tablet-bridge** lets you draw, paint, click, and interact with your computer directly from your Kindle Scribe using its pen and E Ink display. Hovering the pen moves the desktop cursor, and drawing sends native pen input to applications such as Krita. The Kindle displays the portion of your computer screen that the pen can actually reach, giving you a visual reference directly beneath the pen.

The project supports macOS and Windows. There is no graphical interface yet, but the interactive command-line interface guides you through permissions, SSH connection, KOReader patch installation, and starting a drawing session.

**[MIT licensed](LICENSE) — free for personal and commercial use, modification, redistribution, and incorporation into other projects.**

Heavily inspired by k4rnaj1k's kindle scribe drawing tablet project here: [https://github.com/k4rnaj1k/kindle-scribe-drawing-tablet](https://github.com/k4rnaj1k/kindle-scribe-drawing-tablet)

## Quick start

You need a **jailbroken Kindle Scribe with KOReader installed**, its SSH server enabled, a working understanding of SSH authentication, and a macOS or Windows computer with Python installed. Development and manual testing have used Python 3.13.

### macOS

From a terminal:

```sh
git clone https://github.com/maybe-william/kindle-scribe-tablet-bridge.git
cd kindle-scribe-tablet-bridge
pip3 install -r requirements.txt
./scripts/run-headless.sh
```

### Windows

From PowerShell:

```powershell
git clone https://github.com/maybe-william/kindle-scribe-tablet-bridge.git
cd kindle-scribe-tablet-bridge
pip3 install -r requirements.txt
.\scripts\run-headless.bat
```

The Windows launcher uses `python3.exe`; make sure it resolves to your installed Python interpreter. If necessary, use `py -3.13 -m pip install -r requirements.txt` followed by `py -3.13 -m src.main` instead.

A Python virtual environment is recommended. Install the requirements into the same Python environment used to launch the program. On macOS, if `pip3` points to a different Python installation, use `python3 -m pip install -r requirements.txt`.

The guided setup starts automatically when the program is launched without arguments. If you still need to configure SSH, grant permissions, or install the KOReader patches, follow the [detailed setup](#detailed-setup) below.

## Features

- Wireless pen input over SSH, including hover, movement, contact, and pressure.
- Native macOS tablet events and Windows Ink pen events.
- Pen tilt and supporting eraser/auxiliary-button events when the hardware reports them.
- Support for the Kindle's portrait and landscape orientations, with aspect-ratio-preserving coordinate mapping.
- Grayscale mirroring of the mapped, drawable region of the computer's primary display.
- Fast, localized screen updates near the pen, targeting 15 FPS, with a lower-resolution full-screen update every 10 seconds.
- Configurable regional refresh rate, desktop mapping, and pressure calibration.
- Interactive SSH setup with password, private-key, or SSH-agent authentication.
- Automatic inspection and guided installation of the two required KOReader Lua patches.
- Defensive session handling that is designed to restore normal KOReader operation if the connection is lost.
- An extensive automated test suite, including simulated Kindle hardware, actual SSH connections, and Lua patch tests.

Screen mirroring is part of the drawing experience rather than a separate display mode. This is intended for drawing on the physical surface of the Kindle, not for watching video or replacing a conventional monitor.

## Requirements and compatibility

| Component | Requirements and testing |
| --- | --- |
| Kindle | A jailbroken Kindle Scribe with KOReader installed |
| Tested Kindle | First-generation Kindle Scribe |
| macOS | Primary development and manual testing on an Apple M4 Mac |
| Windows | Windows 10 version 1809 or later, or Windows 11; native pen input and mirroring have also been manually tested |
| Python | Tested with Python 3.13 |
| Network | Computer-to-Kindle SSH connectivity, typically over local Wi-Fi |
| Drawing applications | Krita has been used for manual testing |
| Linux | Development, automated testing, and SSH maintenance are possible; native desktop pen input is not implemented |

Other Kindle Scribe generations, pens, OS versions, and drawing applications may work, but have not been comprehensively tested. The project does not jailbreak the Kindle, install KOReader, or provide a general-purpose e-reader compatibility layer.

A basic understanding of SSH, private/public keys, server identity verification, and the risks of granting root-level network access is expected. Back up important Kindle data before installing or modifying patches.

## Detailed setup

### 1. Prepare the Kindle

1. Make sure the Kindle Scribe is already jailbroken and has KOReader installed.
2. Connect the Kindle and computer to a network on which the computer can reach the Kindle.
3. Open KOReader and locate its SSH server settings under the tools/settings menu, usually **Network > SSH server**.
4. Configure secure SSH authentication (see below), enable the server, and note its IP address and port. KOReader commonly uses port 2222, while the application initially offers port 22; enter the actual port shown by your Kindle.

The bridge expects the Kindle installation of KOReader at `/mnt/us/koreader`. For SSH server configuration details, see the [KOReader SSH documentation](https://github.com/koreader/koreader/wiki/SSH).

### 2. Configure SSH authentication

**Public-key authentication is recommended.** If you already have an SSH key that is compatible with your KOReader SSH server, you can use it. Otherwise, generate a key pair on your computer with OpenSSH, keeping the private key protected:

```sh
ssh-keygen -t ed25519
```

On the Kindle, append the contents of the generated **public** key (usually the file ending in `.pub`) to this file:

```text
/mnt/us/koreader/settings/SSH/authorized_keys
```

If you are editing the Kindle's storage via USB, this corresponds to `koreader/settings/SSH/authorized_keys` on the mounted Kindle volume. Create the directory and file if necessary, preserving any previously authorized keys. The KOReader SSH public-key menu can also help identify the appropriate directory.

Use one public key per line. Keep the corresponding **private** key on the computer; do not copy it to the Kindle or share it.

Once the SSH server is running, verify your connection with your normal SSH client. For example, substitute your Kindle's actual IP address and port:

```sh
ssh -p 2222 root@192.168.1.50
```

You may need to specify your private key with the SSH client's `-i` option. Verify the server's host-key fingerprint independently before accepting it. The bridge uses SSH host-key verification against your known-hosts file, so successfully establishing trust with the verified Kindle can also resolve an unknown-host error in the bridge.

When prompted by the bridge, select private-key authentication and provide the path to the **private key**, not its `.pub` counterpart. Enter its passphrase if one is set. SSH-agent authentication is also supported, as is ordinary password authentication when configured on the SSH server.

> **WARNING: Insecure SSH access.** KOReader offers a "Login without password (DANGEROUS)" option. This can allow other devices on the network to gain root-level access to the Kindle without a valid credential. It is not required for public-key authentication. Prefer key-only authentication where available, leave the insecure option disabled, avoid exposing the SSH server to the internet, and stop the server when you no longer need it.

### 3. Grant computer permissions

The interactive application checks permissions and platform capabilities before taking over the Kindle's display.

#### macOS

The terminal or Python process responsible for running the program needs:

- **Accessibility** — to generate native pen, mouse, and pointer input.
- **Screen Recording** (called Screen & System Audio Recording on some macOS versions) — to capture the desktop for mirroring.
- **Local Network**, if macOS requests it — to reach the Kindle over SSH.

If a permission is missing, follow the program's instructions, open **System Settings > Privacy & Security**, and grant the appropriate access to the responsible terminal or application. Completely quit and reopen it before starting the bridge again.

#### Windows

Use a normal, unlocked, interactive desktop session. The bridge uses the Windows native synthetic pen/pointer APIs (Windows Ink), not a WinTab tablet driver.

For Krita, open:

**Settings > Configure Krita > Tablet Settings > Windows 8+ Pointer Input (Windows Ink)**

Select Windows Ink and restart Krita. Other pressure-sensitive drawing applications may need a similar setting. If cursor movement works but pressure does not, inspect the drawing application's tablet input configuration.

### 4. Connect for the first time

Run the launcher for your platform from the repository root.

The interactive setup guides you through the following:

1. The bridge checks local permissions and desktop input/capture capabilities.
2. Enter the Kindle's SSH host, port, username (typically `root`), and your authentication details.
3. The bridge verifies the SSH connection and inspects the required KOReader patch files without taking over the display.
4. If either patch is missing, you can review its Lua source, approve installation, or cancel. A different file with the same name is treated as a conflict rather than silently overwritten.
5. After installation, restart KOReader on the Kindle and re-enable its SSH server. The program will prompt you to reconnect.
6. The bridge verifies that both patches are installed and ready before offering to start a mirrored drawing session.
7. Approve the session to begin using the Kindle as a drawing tablet.

The application remembers connection preferences, including the selected private-key path, across sessions. Passwords and private-key passphrases are not saved in the profile.

A patch being installed on disk is not the same thing as that patch having been loaded into the running KOReader process. If the program reports that KOReader is not ready following installation, restart KOReader and its SSH server before trying again.

## Using the tablet

- **Hover:** Moving the pen near the Kindle's surface moves the computer's cursor through the mapped desktop region.
- **Draw or click:** Touch the screen to send native pen contact and, where supported, pressure-sensitive strokes to the active computer application.
- **Rotate:** The bridge uses KOReader's reported screen orientation to align the drawable area and mirrored image. Choose portrait or landscape as appropriate for the artwork.
- **Screen mirroring:** Local drawing details are updated near the pen, while periodic full-frame updates refresh the rest of the mapped region.
- **Disconnect:** Press `Ctrl+C` during a drawing session. This stops drawing and requests restoration of the ordinary KOReader display. The guided interface returns to the connection prompt. Type `:q` at a visible prompt to exit the program.

For a typical drawing workflow, open your canvas in Krita on the computer and position it within the mapped region of the primary display. The Kindle displays that region rather than mirroring unrelated portions of the desktop. It is still the computer application that owns and saves the artwork.

### Optional configuration

Most users can use the guided interface without command-line arguments. Advanced users can inspect all the options from the repository root:

```sh
python3 -m src.main --help
```

On Windows, use `python3.exe -m src.main --help` (or your working Python launcher).

| Option | Purpose |
| --- | --- |
| `--mirror-fps FPS` | Change the regional capture target (1–30 FPS, default 15) |
| `--screen-region X Y W H` | Select a normalized rectangle within the primary display (values are fractions of the display dimensions) |
| `--list-devices` | Discover input devices over SSH without starting a drawing session |
| `--install-patches` | Install the required KOReader patches |
| `--remove-patches` | Remove the bridge's matching KOReader patches |
| `--verbose` | Enable more detailed diagnostic logging |
| `--save-config` | Save non-secret preferences after validating them |
| `--config PATH` | Use a different configuration file |

For example, if your Kindle or network struggles with the 15 FPS target, set `tablet.mirror_fps` to `8` in the configuration file and run the normal guided launcher again. The default profile is:

```text
~/.config/kindle-scribe-tablet-bridge/config.json
```

On Windows, the `.config` directory is relative to your Windows user home directory. The profile also stores tablet calibration preferences.

Supplying command-line arguments selects the non-interactive command path rather than the guided setup. Supply or save valid connection settings when using that path. Avoid putting secrets directly in command-line arguments; the guided credential prompts or `--ask-password` / `--ask-key-passphrase` are preferable.

## How it works

The bridge consists of a platform-independent Python drawing and session core, native desktop input/capture adapters, SSH communication, and two Lua patches that run within KOReader.

```text
Computer                                     Kindle Scribe
+---------------------------+                +-------------------------+
| Drawing application       |                | Pen / digitizer         |
| Native desktop pen input  | <-- SSH ------ | Linux input events      |
| Desktop region capture    | ------ SSH --> | KOReader screen patch   |
| Calibration and session   | <----- SSH --- | KOReader rotation patch |
+---------------------------+                +-------------------------+
```

### KOReader patches

The required patches are installed in `/mnt/us/koreader/patches/`:

- **`2-tablet-rotation.lua`** publishes the current KOReader screen orientation, allowing the bridge to keep the desktop coordinate mapping and screen reference aligned.
- **`2-tablet-screen.lua`** provides the temporary drawing surface, displays full-frame and regional grayscale images, handles display refreshes, and manages the lifetime of screen takeover.

The bridge reads the Kindle's digitizer events over SSH and translates them into the native desktop input API for the detected operating system. Screen frames travel in the opposite direction over SSH. Screen takeover and rotation reporting are implemented within KOReader rather than by replacing its normal reader application.

### Hybrid screen mirroring

E Ink displays are different from ordinary monitors. Continually transferring and repainting an entire screenshot creates unnecessary network traffic, processing overhead, and flashing. The bridge instead uses a hybrid update strategy:

| Update | Default behavior |
| --- | --- |
| Regional capture | Approximately 100 × 100 pixels on the 800-pixel-long-edge reference grid, clipped at display boundaries |
| Regional capture rate | Targets 15 FPS while the pen is in range, including hovering and drawing |
| Regional capture location | Centered around the most recent pen position |
| Full-frame synchronization | Every 10 seconds, at up to 600 pixels on the longest edge |
| Image representation | Low-resolution grayscale |
| Display refresh | Localized updates where possible, with occasional full flashing refreshes to reduce ghosting |

Each regional image is associated with its position within the mapped drawable area. The Kindle can paint multiple regional updates together when appropriate without first clearing the whole screen to white.

The regional approach uses native desktop subregion capture where available, with a fallback when necessary. It avoids keeping a growing queue of stale regional updates; old updates can be superseded, and the periodic full-frame synchronization repairs missed areas and visual drift.

The regional FPS value is a **capture target**, not a guarantee of the physical E Ink panel's update rate. Network latency, capture cost, Kindle processing, and panel refresh behavior all influence the visible result. The full display does not refresh at 15 FPS.

## Safety, recovery and uninstallation

The KOReader patches have been designed defensively to avoid leaving the reader stuck in tablet mode after an ordinary application or connection failure.

- Opening or restarting KOReader does not automatically enter tablet mode, even when stale session files are present.
- Screen takeover requires a fresh, valid session request.
- The computer renews a takeover lease approximately every five seconds.
- If communication stops, the takeover lease expires approximately 30 seconds after the last valid renewal, and KOReader restores its normal interface when it next processes the expiry.
- The screen controller rejects stale or incompatible frame/session/rotation data.
- Temporary frame storage is bounded and not an indefinitely growing screenshot archive.
- Normal disconnect explicitly requests restoration of the reader interface.
- The guided installer checks for conflicts rather than silently overwriting other files.

These safeguards are not an absolute guarantee against every possible device, firmware, or plugin failure. A jailbroken device is still a modified system. Keep backups and verify compatibility with your KOReader installation.

### Recovering normal KOReader operation

If the application disconnects unexpectedly, first wait for the lease to expire. If the ordinary KOReader interface does not return, restart KOReader to invalidate the old session.

If you need to remove the patches, stop the bridge and use its `--remove-patches` maintenance action with valid SSH connection settings, or remove only these two files from the Kindle (for example via USB storage access):

```text
/mnt/us/koreader/patches/2-tablet-rotation.lua
/mnt/us/koreader/patches/2-tablet-screen.lua
```

Back up the files if you intend to restore them later. Do not delete unrelated KOReader patches or settings. Restart KOReader after removing the bridge patches.

## Troubleshooting

| Symptom | Things to check |
| --- | --- |
| SSH connection times out or is refused | Verify the Kindle's IP address, actual SSH port, server status, network reachability, and local network permission if requested. |
| Authentication fails | Check the username, authorized public key, selected private key, passphrase, or configured password. Try a normal SSH client first. |
| Unknown or changed host key | Independently verify the Kindle's fingerprint before establishing or updating trust. Never blindly accept an unexpected fingerprint. |
| Patches are missing or conflicting | Review the reported filenames and Lua source. Resolve conflicting files deliberately; restart KOReader and SSH after installation. |
| Patches are installed, but KOReader is not ready | Restart KOReader, re-enable SSH, and reconnect so that the patches are actually loaded. |
| macOS cannot capture or control the screen | Check Accessibility and Screen Recording permissions for the responsible app, then quit and relaunch it. |
| Cursor moves, but Windows pen pressure is missing | Set the drawing application to Windows Ink rather than WinTab; restart the drawing application. |
| Mirror is laggy or flickers | E Ink latency and occasional ghost-clearing flashes are expected. Try reducing the regional FPS target to 8. Check network conditions. |
| Kindle remains in tablet mode after a connection loss | Wait for lease expiry, then follow the recovery instructions above if necessary. |

The terminal reports connection and session errors as well as mirror diagnostics. When reporting a problem, include the Kindle generation, KOReader version, OS, Python version, reproduction steps, and relevant logs. Remove passwords, private keys, passphrases, and other sensitive information.

## Known limitations

- There is no GUI, packaged desktop installer, or standalone executable yet.
- Screen mirroring is grayscale and intentionally low resolution, with faster updates localized near the pen.
- E Ink refresh latency, ghosting, and occasional full-refresh flashes are unavoidable trade-offs.
- The program maps a region of the primary desktop display; it does not create an extended or independent virtual monitor.
- The regional capture rate is not a guarantee of display FPS, and dropped regional updates may only be repaired by the next full-frame synchronization.
- Native desktop pen input is currently implemented for macOS and Windows, not Linux.
- Pen capabilities depend on what the Kindle digitizer and pen report. Stylus barrel rotation (twisting the pen around its own axis) is not implemented and may not be exposed by the hardware. This is distinct from screen orientation and pen tilt.
- Hardware, OS, and application compatibility outside the environments listed above is not yet comprehensively tested.

### Roadmap

- [ ] macOS GUI and application packaging
- [ ] Windows GUI and application packaging
- [ ] Investigate stylus barrel rotation if the hardware provides that information
- [ ] Continue improving screen mirroring performance and responsiveness
- [ ] Test additional Kindle generations, pens, and drawing applications
- [ ] Investigate Linux native desktop input

These are possible future improvements, not release commitments.

## Testing and development

The project has extensive automated behavioral and regression test coverage. The test infrastructure is designed to exercise the actual drawing/session pipeline without requiring a physical Kindle or posting native input to the developer's desktop.

It includes:

- A simulated Kindle with a local SSH server and generated Linux input events.
- Platform-independent input, calibration, coordinates, pressure, and rotation tests.
- Recording and mocked macOS and Windows input backends.
- Session lifecycle, disconnect, timeout, and recovery tests.
- Actual Lua patch execution through Lupa with a mocked KOReader environment.
- Frame capture, regional mirroring, transport, and backpressure tests.

From the repository root, after installing the requirements:

```sh
python3 scripts/test.py
```

The strict test runner detects skipped tests, failures, and unexpected background-thread errors. See [the test documentation](tests/README.md) for more information about the harness, test workflow, and manual acceptance tests.

Automated testing complements rather than replaces real-device testing. Most manual development and acceptance testing has been performed on an Apple M4 Mac connected to a first-generation jailbroken Kindle Scribe, with additional Windows testing.

## Contributing

Forks, pull requests, feature requests, bug fixes, and compatibility reports are welcome. You are free to adapt the project to your own hardware, workflow, or commercial or noncommercial application under the terms of its license.

If you are interested in contributing to the project, please keep the core drawing logic platform-independent where practical, preserve the KOReader lifecycle safeguards, and include relevant behavioral or regression tests for changes.

Reports from users with different Kindle generations, pens, operating systems, and drawing software are especially useful.

## License

This project is released under the [MIT License](LICENSE).

You may use, copy, modify, distribute, sublicense, and sell the software, including incorporating it into commercial or proprietary products, provided the copyright and license notices are preserved in copies or substantial portions of the software. The software is provided without warranty.

Third-party software and dependencies remain subject to their respective licenses.
