"""Screen-mode integration and remote file protocol, without Kindle hardware."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from src import koreader_screen as screen
from src.session import TabletSession
from tests.foundation_support import config_for


class ScreenPatchTests(unittest.TestCase):
    def test_installer_uses_shared_transport_and_separate_patch(self):
        with patch.object(screen, '_change_patch') as change:
            for install in (True, False):
                screen.change_screen_patch(config_for().kindle, install)
                _, flag, install_command, remove_command, name = change.call_args.args
                self.assertEqual(flag, install)
                self.assertEqual(name, 'Screen')
                self.assertNotIn(screen.LUA_SOURCE, install_command)
                self.assertEqual(change.call_args.kwargs["source"], screen.LUA_SOURCE)
                self.assertIn(screen.PATCH_PATH, remove_command)
                self.assertNotIn('2-tablet-rotation.lua', remove_command)

    def test_install_is_idempotent_and_remove_leaves_rotation_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ko = root / 'koreader'
            ko.mkdir()
            rotation = ko / 'patches' / '2-tablet-rotation.lua'
            def run(command, payload=b""):
                command = (command.replace(screen.PATCH_PATH, str(ko / 'patches/2-tablet-screen.lua'))
                           .replace('/mnt/us/koreader', str(ko))
                           .replace(screen.REQUEST_PATH, str(root / 'request'))
                           .replace(screen.ACK_PATH, str(root / 'ack'))
                           .replace(screen.READY_PATH, str(root / 'ready'))
                           .replace(screen.FRAME_PREFIX, str(root / 'frame-')))
                return subprocess.run(['sh', '-c', command], input=payload, capture_output=True, timeout=5)
            payload = screen.LUA_SOURCE.encode("utf-8")
            installed = ko / 'patches/2-tablet-screen.lua'
            rejected = run(screen._INSTALL, payload[:-1])
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(b"Incomplete patch upload", rejected.stderr)
            self.assertFalse(installed.exists())
            self.assertEqual(list(installed.parent.iterdir()), [])
            self.assertEqual(run(screen._INSTALL, payload).returncode, 0)
            self.assertEqual(installed.read_bytes(), payload)
            self.assertEqual(run(screen._INSTALL, payload).returncode, 0)
            installed.write_text('different')
            self.assertNotEqual(run(screen._INSTALL, payload).returncode, 0)
            self.assertEqual(installed.read_text(), 'different')
            rotation.write_text('rotation')
            (root / 'request').touch()
            (root / 'ready').touch()
            self.assertEqual(run(screen._REMOVE).returncode, 0)
            self.assertFalse(installed.exists())
            self.assertFalse((root / 'request').exists())
            self.assertFalse((root / 'ready').exists())
            self.assertEqual(rotation.read_text(), 'rotation')

    def test_lua_mirror_uses_ui_refresh_with_periodic_full_clear(self):
        # Optional host-side Lua harness; no additional app dependency.
        try:
            from lupa import LuaRuntime
        except ImportError:
            self.skipTest("optional Lua runtime (lupa) not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "screen.lua"
            request, ack, ready = (root / name for name in ("request", "ack", "ready"))
            uptime, random = root / "uptime", root / "random"
            frame_prefix = root / "frame-"
            install.touch()
            uptime.write_text("1000.00 0.00\n")
            random.write_bytes(b"b" * 16)
            lua = LuaRuntime()
            lua.execute("""
                modes, drains = {}, 0
                local shown, scheduled, pending_paint
                local w, h = 1860, 2480
                local Screen = {
                    getWidth = function() return w end,
                    getHeight = function() return h end,
                    getRotationMode = function() return 0 end
                }
                function resize() w, h = h, w end
                local UI = {}
                function UI:scheduleIn(seconds, fn)
                    assert(seconds == (shown and 0.05 or 1))
                    scheduled = fn
                end
                function tick()
                    local fn = assert(scheduled)
                    scheduled = nil
                    fn()
                end
                function UI:show(widget, mode)
                    assert(mode == "full")
                    shown = widget
                end
                function UI:close(widget, mode)
                    assert(widget == shown and mode == "full")
                    shown = nil
                end
                function UI:isWidgetShown(widget) return widget == shown end
                function UI:setDirty(widget, mode)
                    assert(widget == shown)
                    table.insert(modes, mode)
                    pending_paint = widget
                end
                function paint_pending()
                    if pending_paint then
                        pending_paint:paintTo({
                            paintRect=function() end,
                            blitFrom=function() end
                        }, 0, 0)
                        pending_paint = nil
                    end
                end
                function UI:forceRePaint()
                    drains = drains + 1
                    paint_pending()
                end
                function disable_force() UI.forceRePaint = nil end
                function break_force() UI.forceRePaint = function() error("incompatible") end end
                package.loaded["logger"] = {warn=function() end}
                local Widget = {}
                function Widget:extend(obj)
                    obj.__index = obj
                    return setmetatable(obj, {__index=self})
                end
                function Widget:new(obj) return setmetatable(obj, {__index=self}) end
                local BB = {TYPE_BB8=1, COLOR_WHITE=255}
                local function free() end
                function BB.new()
                    return {
                        free=free, getPixelP=function() return 1 end,
                        scale=function() return {free=free} end
                    }
                end
                package.loaded["ui/uimanager"] = UI
                package.loaded["ui/widget/widget"] = Widget
                package.loaded["ui/geometry"] = {new=function(_, value) return value end}
                package.loaded["device"] = {screen=Screen}
                package.loaded["ffi/blitbuffer"] = BB
                package.loaded["ffi"] = {copy=function() end}
            """)
            source = (screen.LUA_SOURCE.replace(screen.PATCH_PATH, str(install))
                      .replace(screen.REQUEST_PATH, str(request))
                      .replace(screen.ACK_PATH, str(ack))
                      .replace(screen.READY_PATH, str(ready))
                      .replace(screen.FRAME_PREFIX, str(frame_prefix))
                      .replace("/proc/uptime", str(uptime))
                      .replace("/dev/urandom", str(random)))
            lua.execute(source)
            token = "a" * 32
            request.write_text(f"{token} {ready.read_text().strip()} 1030\n")
            tick = lua.globals().tick
            tick()
            self.assertEqual(ack.read_text().strip(), token)
            frame = Path(str(frame_prefix) + token)
            trace = Path(str(frame) + ".rendered")

            def write_frame(serial):
                frame.write_bytes(f"{serial:032x} 0 2 2\n".encode() + b"aaaa")
                tick()

            for serial in range(1, 21):
                write_frame(serial)
            self.assertEqual(list(lua.globals().modes.values()), ["ui"] * 20)
            self.assertEqual(lua.globals().drains, 20)
            self.assertIn(f"loaded={20:032x} load_count=20", trace.read_text())
            self.assertIn(f"painted={20:032x} paint_count=20", trace.read_text())
            self.assertIn(f"drained={20:032x}", trace.read_text())
            # The plain Lua stub lacks native FFI and must use the fallback.
            self.assertIn("scale_path=generic", trace.read_text())
            self.assertIn("scale_ms=0", trace.read_text())
            self.assertIn("drain_ms=0", trace.read_text())
            tick()  # The same frame header must not repaint or flash.
            self.assertEqual(len(lua.globals().modes), 20)
            self.assertEqual(lua.globals().drains, 20)
            # Flash by elapsed time, not by number of frames.
            uptime.write_text("1030.00 0.00\n")
            request.write_text(f"{token} {ready.read_text().strip()} 1060\n")
            write_frame(21)
            self.assertEqual(lua.globals().modes[21], "full")
            frame.unlink()
            tick()
            self.assertEqual(lua.globals().modes[22], "full")
            self.assertFalse(trace.exists())
            write_frame(22)
            self.assertEqual(lua.globals().modes[23], "ui")
            lua.globals().resize()
            tick()
            self.assertEqual(lua.globals().modes[24], "full")
            # Older KOReader versions can queue a repaint without forceRePaint;
            # the telemetry must distinguish loaded from actually painted.
            lua.globals().disable_force()
            write_frame(23)
            self.assertIn(f"loaded={23:032x}", trace.read_text())
            self.assertNotIn(f"painted={23:032x}", trace.read_text())
            lua.globals().paint_pending()
            self.assertIn(f"painted={23:032x}", trace.read_text())
            self.assertNotIn(f"drained={23:032x}", trace.read_text())
            lua.globals().break_force()
            write_frame(24)
            self.assertTrue(ack.exists())
            self.assertIn(f"loaded={24:032x}", trace.read_text())
            lua.globals().paint_pending()
            self.assertIn(f"painted={24:032x}", trace.read_text())
            self.assertNotIn(f"drained={24:032x}", trace.read_text())
            request.unlink()
            tick()
            self.assertFalse(ack.exists())
            self.assertFalse(trace.exists())
            self.assertFalse(Path(str(trace) + ".pending").exists())

    def test_standalone_lua_harness(self):
        try:
            from lupa.luajit21 import LuaRuntime
        except ImportError:
            self.skipTest("LuaJIT 2.1 required for real FFI buffer tests")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            redirected = root / "publisher.lua"
            source = screen.LUA_SOURCE
            for old, new in ((screen.PATCH_PATH, root / "screen.lua"),
                             (screen.REQUEST_PATH, root / "request"),
                             (screen.ACK_PATH, root / "ack"),
                             (screen.READY_PATH, root / "ready"),
                             (screen.FRAME_PREFIX, root / "frame-"),
                             ("/proc/uptime", root / "uptime"),
                             ("/dev/urandom", root / "random")):
                source = source.replace(old, str(new))
            redirected.write_text(source)
            lua = LuaRuntime()
            lua.globals().arg = lua.table(str(redirected), str(root))
            lua.execute(Path(__file__).with_name("koreader_screen_harness.lua").read_text())

    def test_actual_lua_defends_startup_and_expired_lease(self):
        from lupa import LuaRuntime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed, request, ack, ready, uptime, random = [
                root / name for name in ("screen.lua", "request", "ack", "ready", "uptime", "random")]
            installed.touch()
            uptime.write_text("1000.00 0.00\n")
            random.write_bytes(b"c" * 16)
            a, b = "a" * 32, "b" * 32
            request.write_text(f"{a} {b} 1030\n")
            ack.write_text(a)
            lua = LuaRuntime()
            lua.execute("""
                shows, closes = 0, 0
                local shown, scheduled
                local UI = {}
                function UI:scheduleIn(seconds, fn) scheduled = fn end
                function tick() local fn=assert(scheduled); scheduled=nil; fn() end
                function UI:show(widget) shows=shows+1; shown=widget end
                function UI:close(widget) assert(shown==widget); closes=closes+1; shown=nil end
                function UI:isWidgetShown(widget) return shown==widget end
                local Widget = {}
                function Widget:extend(obj) obj.__index=obj; return setmetatable(obj,{__index=self}) end
                function Widget:new(obj) return setmetatable(obj,{__index=self}) end
                package.loaded["ui/uimanager"]=UI
                package.loaded["ui/widget/widget"]=Widget
                package.loaded["ui/geometry"]={new=function(_,x) return x end}
                package.loaded["device"]={screen={getWidth=function() return 100 end,
                    getHeight=function() return 120 end,getRotationMode=function() return 0 end}}
                package.loaded["ffi/blitbuffer"]={}
                local remove=os.remove
                function preserve_request(path)
                    os.remove=function(p) if p==path then return nil end; return remove(p) end
                end
                function restore_remove() os.remove=remove end
            """)
            source = screen.LUA_SOURCE
            for old, new in ((screen.PATCH_PATH, installed), (screen.REQUEST_PATH, request),
                             (screen.ACK_PATH, ack), (screen.READY_PATH, ready),
                             (screen.FRAME_PREFIX, root / "frame-"),
                             ("/proc/uptime", uptime), ("/dev/urandom", random)):
                source = source.replace(old, str(new))
            lua.globals().preserve_request(str(request))
            lua.execute(source)
            lua.globals().restore_remove()
            self.assertTrue(request.exists())
            self.assertFalse(ack.exists())
            tick = lua.globals().tick
            tick()
            self.assertEqual(lua.globals().shows, 0)
            generation = ready.read_text().strip()
            self.assertNotEqual(generation, b)
            request.write_text(f"{a} {generation} 1030\n")
            tick()
            self.assertEqual(ack.read_text().strip(), a)
            uptime.write_text("1005.00 0.00\n")
            request.write_text(f"{a} {generation} 1035\n")
            tick()
            self.assertEqual(lua.globals().shows, 1)
            uptime.write_text("1035.00 0.00\n")
            tick()
            self.assertFalse(ack.exists())
            self.assertEqual(lua.globals().closes, 1)
            request.write_text(f"{a} {generation} 1065\n")
            tick()
            self.assertFalse(ack.exists())
            self.assertEqual(lua.globals().shows, 1)
            request.write_text(f"{b} {generation} 1065\n")
            tick()
            self.assertEqual(ack.read_text().strip(), b)
            request.unlink()
            tick()
            self.assertFalse(ack.exists())
            self.assertEqual(lua.globals().closes, 2)

    def test_lease_protocol_start_renew_stop_and_wrong_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            request, ack = root / 'request', root / 'ack'
            token = 'a' * 32
            generation = 'c' * 32
            ready, uptime = root / 'ready', root / 'uptime'
            uptime.write_text('1000.00 0.00\n')
            def run(action, owner=token, simulate=False):
                cmd = screen._command(owner, action).replace(screen.REQUEST_PATH, str(request)).replace(screen.ACK_PATH, str(ack)).replace(screen.READY_PATH, str(ready)).replace(screen.FRAME_PREFIX, str(root / 'frame-')).replace('/proc/uptime', str(uptime))
                # Simulate the UI loop once at the remote shell's sleep boundary.
                prefix = ''
                if simulate:
                    prefix += f'sleep() {{ if [ -f {request} ]; then cut -d " " -f1 {request} > {ack}; else rm -f {ack}; fi; }}; '
                return subprocess.run(['sh', '-c', prefix + cmd], capture_output=True, timeout=6)
            self.assertNotEqual(run('start').returncode, 0)
            self.assertFalse(request.exists())
            ready.write_text('bad\n')
            self.assertNotEqual(run('start').returncode, 0)
            self.assertFalse(request.exists())
            ready.write_text(generation + '\n')
            stale = root / ('frame-' + 'b'*32)
            orphan = Path(str(stale) + '.pending')
            legacy_tmp = Path(str(stale) + '.AB1234')
            old_trace = Path(str(stale) + '.rendered')
            old_trace_pending = Path(str(old_trace) + '.pending')
            unrelated = root / 'frame-do-not-remove'
            for path in (stale, orphan, legacy_tmp, old_trace, old_trace_pending, unrelated):
                path.touch()
            self.assertEqual(run('start', simulate=True).returncode, 0)
            for path in (stale, orphan, legacy_tmp, old_trace, old_trace_pending):
                self.assertFalse(path.exists())
            self.assertTrue(unrelated.exists())
            self.assertEqual(request.read_text(), f'{token} {generation} 1030\n')
            self.assertEqual(ack.read_text().strip(), token)
            active = root / ('frame-' + token)
            pending = Path(str(active) + '.pending')
            active.touch()
            pending.touch()
            trace = Path(str(active) + '.rendered')
            trace_pending = Path(str(trace) + '.pending')
            trace.write_text('mirror-render loaded=abc painted=abc\n')
            trace_pending.touch()
            self.assertNotEqual(run('start', owner='b'*32).returncode, 0)
            self.assertNotEqual(run('renew', owner='b'*32).returncode, 0)
            self.assertEqual(run('stop', owner='b'*32).returncode, 0)
            self.assertTrue(request.exists())
            self.assertTrue(active.exists())
            self.assertTrue(pending.exists())
            self.assertTrue(trace.exists())
            self.assertTrue(trace_pending.exists())
            renewal = run('renew')
            self.assertEqual(renewal.returncode, 0)
            self.assertEqual(renewal.stdout, trace.read_bytes())
            ready.write_text('d' * 32 + '\n')
            self.assertNotEqual(run('renew').returncode, 0)
            ready.write_text(generation + '\n')
            request.write_text(f'{token} {generation} 999\n')
            self.assertNotEqual(run('renew').returncode, 0)
            self.assertEqual(run('stop', simulate=True).returncode, 0)
            self.assertFalse(request.exists()); self.assertFalse(ack.exists())
            self.assertFalse(active.exists())
            self.assertFalse(pending.exists())
            self.assertFalse(trace.exists())
            self.assertFalse(trace_pending.exists())

    def test_mirror_telemetry_only_logs_bounded_status_lines(self):
        with self.assertLogs("src", level="INFO") as logs:
            screen.log_mirror_telemetry(b"mirror-commit serial=abc uptime=1000.25\n"
                                        b"mirror-render loaded=abc painted=abc scale_path=nearest scale_ms=10\n"
                                        + b"mirror-render " + b"a" * 601 + b"\n"
                                        b"unrelated output\n"
                                        b"mirror-render invalid=\x01\n")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("Mirror: Kindle commit serial=abc uptime=1000.25", logs.output[0])
        self.assertIn("Mirror: Kindle render loaded=abc painted=abc", logs.output[1])

    def test_lease_requires_remote_success_and_closes_channel(self):
        ssh = MagicMock()
        scope = ssh.get_transport.return_value.open_session.return_value
        channel = scope.__enter__.return_value
        channel.recv_ready.return_value = False
        channel.exit_status_ready.return_value = True
        channel.recv_exit_status.return_value = 0
        lease = screen.ScreenLease()
        lease.start(ssh)
        lease.renew(ssh)
        lease.stop(ssh)
        self.assertEqual(scope.__exit__.call_count, 3)
        channel.recv_exit_status.return_value = 1
        with self.assertRaisesRegex(RuntimeError, 'renew failed'):
            lease.renew(ssh)
        self.assertEqual(scope.__exit__.call_count, 4)

    def test_owner_heartbeat_failure_requests_stop(self):
        c = Mock()
        beat = Mock(side_effect=OSError('lost'))
        session = TabletSession(config_for(), c, Mock(), Mock(), Mock(), Mock(),
                                heartbeat=beat, heartbeat_interval=0)
        session.start()
        session.wait()
        beat.assert_called_once_with()
        self.assertEqual(session.failures(), ['Tablet screen heartbeat failed: lost'])
        session.close()
        c.stop.assert_called_once_with()

    def test_heartbeat_not_called_after_stop(self):
        c = Mock()
        beat = Mock()
        session = TabletSession(config_for(), c, Mock(), Mock(), Mock(), Mock(),
                                heartbeat=beat, heartbeat_interval=0)
        session.start(); session.request_stop(); session.wait(); session.close()
        beat.assert_not_called()
