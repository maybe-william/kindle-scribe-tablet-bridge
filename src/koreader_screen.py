"""KOReader-owned drawing surface and optional screenshot reference."""
from __future__ import annotations

import logging
import re
import time
import threading
import uuid

from .koreader_patch import _change_patch, _receive_source
from .config import KindleConfig

PATCH_PATH = "/mnt/us/koreader/patches/2-tablet-screen.lua"
REQUEST_PATH = "/tmp/koreader-tablet-screen-request"
ACK_PATH = "/tmp/koreader-tablet-screen-active"
READY_PATH = "/tmp/koreader-tablet-screen-ready"
FRAME_PREFIX = "/tmp/koreader-tablet-screen-frame-"
LEASE_SECONDS = 30
RENEW_SECONDS = 5
COMMAND_TIMEOUT = 10
log = logging.getLogger(__name__)

# Poll on KOReader's existing UI thread. A modal consumes local gestures;
# it never exclusively grabs an evdev device or stops firmware services.
LUA_SOURCE = r'''local UIManager = require("ui/uimanager")
local Widget = require("ui/widget/widget")
local Geom = require("ui/geometry")
local Screen = require("device").screen
local BB = require("ffi/blitbuffer")

local patch = "/mnt/us/koreader/patches/2-tablet-screen.lua"
local request = "/tmp/koreader-tablet-screen-request"
local ack = "/tmp/koreader-tablet-screen-active"
local ready = "/tmp/koreader-tablet-screen-ready"
local frame_prefix = "/tmp/koreader-tablet-screen-frame-"
local full_flash_seconds = 30 -- Flash by elapsed time, not regional frame count.
local active_poll_seconds = 0.05
local overlay, token, generation, retired
local reportRender, uptime
local Blank = Widget:extend{modal = true, covers_fullscreen = true}

-- Wall-clock timings use the same monotonic Kindle clock as frame commits.
-- /proc/uptime has centisecond precision; a zero means below that precision.
local function clock()
    local ok, value = pcall(uptime)
    return ok and tonumber(value) or nil
end

local function millis(started)
    local finished = clock()
    if not started or not finished then return "-" end
    return math.floor(math.max(0, finished - started) * 1000 + 0.5)
end

function Blank:paintTo(bb, x, y)
    if self.image then
        local new_frame = self.loaded_serial and self.painted_serial ~= self.loaded_serial
        local started = new_frame and clock()
        -- The scaled, opaque image covers the entire widget. Do not paint
        -- white first (an unnecessary full framebuffer write).
        bb:blitFrom(self.image, x, y, 0, 0, self.dimen.w, self.dimen.h)
        if new_frame then
            self.paint_ms = millis(started)
            self.paint_path = "widget"
            self.painted_serial = self.loaded_serial
            self.painted_count = (self.painted_count or 0) + 1
            if reportRender then reportRender(self, "painted") end
        end
    else
        bb:paintRect(x, y, Screen:getWidth(), Screen:getHeight(), BB.COLOR_WHITE)
    end
end

local function clearImage(widget)
    local changed = widget.image ~= nil
    if changed then
        widget.image:free()
        widget.image = nil
    end
    widget.frame_header, widget.scale_plan = nil, nil
    widget.region_header, widget.region_sequence = nil, nil
    return changed
end

-- The source is already quantized to reference-image quality. Use exact
-- nearest-neighbor sampling with cached column/row maps, a reusable BB8
-- destination and a bulk native copy for repeated rows. No screen-sized Lua
-- tables, temporary source BB or per-pixel BlitBuffer method dispatch.
local function scaleNearest(widget, pixels, sw, sh)
    local ffi = require("ffi")
    local dw, dh = widget.dimen.w, widget.dimen.h
    local started = clock()
    local plan = widget.scale_plan
    if not plan or plan.sw ~= sw or plan.sh ~= sh or plan.dw ~= dw or plan.dh ~= dh then
        clearImage(widget)
        plan = {sw=sw, sh=sh, dw=dw, dh=dh,
                xs=ffi.new("int[?]", dw), ys=ffi.new("int[?]", dh)}
        for x = 0, dw - 1 do plan.xs[x] = math.floor(x * sw / dw) end
        for y = 0, dh - 1 do plan.ys[y] = math.floor(y * sh / dh) end
        widget.image = assert(BB.new(dw, dh, BB.TYPE_BB8))
        widget.scale_plan = plan
    end
    widget.prepare_ms = millis(started)
    started = clock()
    -- pixels stays owned by the caller throughout this synchronous function.
    -- The pointer is never retained between frames. getPixelP honours the
    -- destination pitch; only dw bytes are written per row.
    local src = ffi.cast("const uint8_t *", pixels)
    local previous, previous_y
    local xs, ys = plan.xs, plan.ys
    for y = 0, dh - 1 do
        local sy = ys[y]
        local dst = ffi.cast("uint8_t *", widget.image:getPixelP(0, y))
        assert(dst ~= nil, "Missing destination row")
        if sy == previous_y then
            ffi.copy(dst, previous, dw)
        else
            local row = src + sy * sw
            for x = 0, dw - 1 do dst[x] = row[xs[x]] end
        end
        previous, previous_y = dst, sy
    end
    widget.scale_ms = millis(started)
end

-- Preserve the former KOReader scaling path on builds whose BlitBuffer/FFI
-- interface cannot support the fast path. Never leave a half-written image.
local function scaleGeneric(widget, pixels, w, h)
    local source
    local ok, scaled = pcall(function()
        local ffi = require("ffi")
        local started = clock()
        source = BB.new(w, h, BB.TYPE_BB8)
        for row = 0, h - 1 do
            ffi.copy(source:getPixelP(0, row), pixels:sub(row * w + 1, (row + 1) * w), w)
        end
        widget.prepare_ms = millis(started)
        started = clock()
        local result = source:scale(widget.dimen.w, widget.dimen.h)
        widget.scale_ms = millis(started)
        return result
    end)
    if source and source ~= scaled then source:free() end
    if not ok or not scaled then return false, scaled end
    clearImage(widget)
    widget.image = scaled
    return true
end

local function loadFrame(widget, id)
    local f = io.open(frame_prefix .. id, "rb")
    if not f then return clearImage(widget) end
    local header = f:read("*l") or ""
    local serial, angle, w, h = header:match("^([0-9a-f]+) (%d+) (%d+) (%d+)$")
    angle, w, h = tonumber(angle), tonumber(w), tonumber(h)
    -- The desktop's angle convention is reversed from KOReader's.
    local rotation = (-Screen:getRotationMode() * 90) % 360
    if not serial or #serial ~= 32 or angle ~= rotation or
            not w or not h or w < 1 or h < 1 or w > 800 or h > 800 then
        f:close()
        return clearImage(widget)
    end
    if header == widget.frame_header then
        f:close()
        return false
    end
    local started = clock()
    local pixels = f:read(w * h + 1)
    f:close()
    if not pixels or #pixels ~= w * h then return clearImage(widget) end
    widget.read_ms = millis(started)
    widget.prepare_ms, widget.scale_ms = nil, nil
    widget.paint_ms, widget.drain_ms = nil, nil
    local had_image = widget.image ~= nil
    local ok, err
    if not widget.fast_scale_failed then
        ok, err = pcall(scaleNearest, widget, pixels, w, h)
        if ok then
            widget.scale_path = "nearest"
        else
            -- A failed fast path may have overwritten part of the image.
            -- Free it before falling back; do not repeatedly probe a failing API.
            clearImage(widget)
            widget.fast_scale_failed = true
            local have_logger, logger = pcall(require, "logger")
            if have_logger then logger.warn("Tablet fast scaling unavailable:", err) end
        end
    end
    if not ok then
        ok, err = scaleGeneric(widget, pixels, w, h)
        widget.scale_path = "generic"
    end
    if not ok then
        local have_logger, logger = pcall(require, "logger")
        if have_logger then logger.warn("Tablet reference render failed:", err) end
        return clearImage(widget) or had_image
    end
    widget.frame_header = header
    widget.region_header, widget.region_sequence = nil, nil
    widget.render_kind, widget.region_count = "full", 0
    widget.load_ms = millis(started)
    return true
end
-- Each bundle references the exact full-image generation plus its own grid.
-- Validate every entry before touching a buffer; old batches may be skipped
-- freely, and the next full snapshot repairs any missed tiles.
local function loadRegions(widget, id)
    if not widget.image or widget.fast_scale_failed or not widget.frame_header then return nil end
    local f = io.open(frame_prefix .. id .. ".regions", "rb")
    if not f then return nil end
    local header = f:read("*l") or ""
    local serial, base, angle, gw, gh, count = header:match(
        "^([0-9a-f]+) ([0-9a-f]+) (%d+) (%d+) (%d+) (%d+)$")
    angle, gw, gh, count = tonumber(angle), tonumber(gw), tonumber(gh), tonumber(count)
    if not serial or #serial ~= 32 or base ~= widget.frame_header:sub(1, 32)
            or angle ~= (-Screen:getRotationMode() * 90) % 360
            or not gw or not gh or gw < 1 or gh < 1 or gw > 800 or gh > 800
            or not count or count < 1 or count > 3 or header == widget.region_header then
        f:close()
        return nil
    end
    local started = clock()
    local entries, last = {}, 0
    for i = 1, count do
        local line = f:read("*l") or ""
        local seq, x, y, w, h = line:match("^(%d+) (%d+) (%d+) (%d+) (%d+)$")
        seq, x, y, w, h = tonumber(seq), tonumber(x), tonumber(y), tonumber(w), tonumber(h)
        if not seq or seq <= last or seq > 2147483647 or not w or not h
                or w < 1 or h < 1 or w > 100 or h > 100 or x+w > gw or y+h > gh then
            f:close()
            return nil
        end
        local pixels = f:read(w*h)
        if not pixels or #pixels ~= w*h then f:close(); return nil end
        if seq > (widget.region_sequence or 0) then
            entries[#entries+1] = {seq=seq, x=x, y=y, w=w, h=h, pixels=pixels}
        end
        last = seq
    end
    local extra = f:read(1)
    f:close()
    if extra or #entries == 0 then return nil end
    widget.read_ms = millis(started)
    local scale_started = clock()
    local ffi = require("ffi")
    local dw, dh = widget.dimen.w, widget.dimen.h
    local dirty = {}
    local ok, err = pcall(function()
        for _, e in ipairs(entries) do
            -- These bounds correspond exactly to nearest-neighbour pixels in
            -- the full reference grid, including non-integer scale factors.
            local x0, y0 = math.ceil(e.x*dw/gw), math.ceil(e.y*dh/gh)
            local x1, y1 = math.ceil((e.x+e.w)*dw/gw), math.ceil((e.y+e.h)*dh/gh)
            local src = ffi.cast("const uint8_t *", e.pixels)
            local previous, previous_y
            if x1 > x0 and y1 > y0 then
                local xs = ffi.new("int[?]", x1-x0)
                for x = x0, x1-1 do xs[x-x0] = math.floor(x*gw/dw)-e.x end
                for y = y0, y1-1 do
                    local sy = math.floor(y*gh/dh)-e.y
                    local dst = ffi.cast("uint8_t *", widget.image:getPixelP(x0, y))
                    assert(dst ~= nil, "Missing regional destination")
                    if sy == previous_y then
                        ffi.copy(dst, previous, x1-x0)
                    else
                        local row = src + sy*e.w
                        for x = 0, x1-x0-1 do dst[x] = row[xs[x]] end
                    end
                    previous, previous_y = dst, sy
                end
                dirty[#dirty+1] = Geom:new{x=x0, y=y0, w=x1-x0, h=y1-y0}
            end
        end
    end)
    if not ok then
        -- A failed write might have changed pixels. Rebase from the full slot
        -- and use ordinary painting, rather than displaying a half-written tile.
        widget.frame_header = nil
        widget.fast_scale_failed = true
        local have_logger, logger = pcall(require, "logger")
        if have_logger then logger.warn("Tablet regional scaling failed:", err) end
        return nil, true
    end
    widget.region_header, widget.region_sequence = header, last
    widget.prepare_ms, widget.scale_ms = 0, millis(scale_started)
    widget.load_ms = millis(started)
    widget.paint_ms, widget.drain_ms = nil, nil
    widget.render_kind, widget.region_count = "regions", #entries
    return dirty, serial
end

function Blank:onGesture() return true end
function Blank:onKeyPress() return true end
function Blank:onKeyRelease() return true end
function Blank:onKeyRepeat() return true end

local function read(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local value = f:read("*l")
    f:close()
    return value
end

local function closeOverlay()
    if overlay then
        retired = token
        os.remove(ack)
        os.remove(frame_prefix .. token)
        os.remove(frame_prefix .. token .. ".pending")
        os.remove(frame_prefix .. token .. ".regions")
        os.remove(frame_prefix .. token .. ".regions.pending")
        os.remove(frame_prefix .. token .. ".rendered")
        os.remove(frame_prefix .. token .. ".rendered.pending")
        clearImage(overlay)
        UIManager:close(overlay, "full")
        overlay, token = nil, nil
    end
    os.remove(ack)
end

local function write(path, value)
    local f = io.open(path, "w")
    if not f then return false end
    local ok = f:write(value, "\n")
    local closed = f:close()
    return ok and closed
end

-- Tiny token-local acknowledgement, not a screenshot or growing log.
-- Use the Kindle's monotonic uptime so host commit/load/paint times can
-- be compared without assuming synchronized wall clocks.
uptime = function()
    return (read("/proc/uptime") or ""):match("^(%d+%.%d+)") or "-"
end

reportRender = function(widget, stage)
    if not token or widget ~= overlay then return end
    -- Diagnostics must never break the rendering surface.
    pcall(function()
        local now = uptime()
        if stage == "loaded" then widget.loaded_at = now end
        if stage == "painted" then widget.painted_at = now end
        if stage == "drained" then widget.drained_at = now end
        local status = string.format(
            "mirror-render loaded=%s load_count=%d loaded_at=%s painted=%s paint_count=%d painted_at=%s drained=%s drained_at=%s mode=%s scale_path=%s read_ms=%s prepare_ms=%s scale_ms=%s load_ms=%s paint_ms=%s drain_ms=%s kind=%s regions=%d paint_path=%s",
            widget.loaded_serial or "-", widget.loaded_count or 0, widget.loaded_at or "-",
            widget.painted_serial or "-", widget.painted_count or 0, widget.painted_at or "-",
            widget.drained_serial or "-", widget.drained_at or "-", widget.refresh_mode or "none",
            widget.scale_path or "-", widget.read_ms or "-", widget.prepare_ms or "-",
            widget.scale_ms or "-", widget.load_ms or "-", widget.paint_ms or "-", widget.drain_ms or "-",
            widget.render_kind or "-", widget.region_count or 0, widget.paint_path or "-")
        local path = frame_prefix .. token .. ".rendered"
        local pending = path .. ".pending"
        if write(pending, status) then
            if not os.rename(pending, path) then os.remove(pending) end
        else
            os.remove(pending)
        end
    end)
end

local function repaint(widget)
    if type(UIManager.forceRePaint) ~= "function" or widget.force_failed then return end
    local started = clock()
    local ok, err = pcall(UIManager.forceRePaint, UIManager)
    if not ok then
        widget.force_failed = true
        local have_logger, logger = pcall(require, "logger")
        if have_logger then logger.warn("Tablet immediate repaint failed:", err) end
    elseif widget.image and widget.painted_serial == widget.loaded_serial then
        widget.drained_serial = widget.loaded_serial
        widget.drain_ms = millis(started)
        reportRender(widget, "drained")
    end
end

local function showFrame(widget, serial, mode, regions)
    -- If our previous image is on the framebuffer and we're topmost, it is
    -- safe to blit just the updated rectangles into the owned screen surface.
    -- The full backing image is retained for arbitrary later UI repaints.
    local previous_painted = widget.painted_serial == widget.loaded_serial
    widget.loaded_serial = serial
    widget.loaded_count = (widget.loaded_count or 0) + 1
    widget.refresh_mode = mode
    widget.paint_path = nil
    reportRender(widget, "loaded")
    local direct = false
    if regions and previous_painted and Screen.bb and type(UIManager.getTopmostVisibleWidget) == "function" then
        local started = clock()
        direct = pcall(function()
            assert(UIManager:getTopmostVisibleWidget() == widget)
            if type(Screen.beforePaint) == "function" then Screen:beforePaint() end
            for _, area in ipairs(regions) do
                Screen.bb:blitFrom(widget.image, area.x, area.y, area.x, area.y, area.w, area.h)
                UIManager:setDirty(nil, mode, area)
            end
        end)
        if direct then
            widget.paint_ms = millis(started)
            widget.paint_path = "region"
            widget.painted_serial = serial
            widget.painted_count = (widget.painted_count or 0) + 1
            reportRender(widget, "painted")
        end
    end
    if not direct then
        if regions then
            -- Compatible path: KOReader owns normal stack painting, but only
            -- the indicated regions need physical refresh.
            for _, area in ipairs(regions) do UIManager:setDirty(widget, mode, area) end
        else
            UIManager:setDirty(widget, mode)
        end
    end
    repaint(widget)
end

local function update()
    -- Uninstallation is also a request to restore the reader.
    local installed = io.open(patch, "r")
    if not installed then closeOverlay(); os.remove(ready); return false end
    installed:close()
    local value = read(request) or ""
    local id, instance, expiry = value:match("^([0-9a-f]+) ([0-9a-f]+) (%d+)$")
    local now = tonumber((read("/proc/uptime") or ""):match("^(%d+)%."))
    expiry = tonumber(expiry)
    if not id or #id ~= 32 or instance ~= generation or id == retired
            or not now or not expiry or expiry <= now or expiry > now + 30 then
        closeOverlay()
    else
        if overlay and not UIManager:isWidgetShown(overlay) then
            -- Never reopen a modal that KOReader closed independently.
            retired = token
            os.remove(frame_prefix .. token)
            os.remove(frame_prefix .. token .. ".pending")
            os.remove(frame_prefix .. token .. ".regions")
            os.remove(frame_prefix .. token .. ".regions.pending")
            os.remove(frame_prefix .. token .. ".rendered")
            os.remove(frame_prefix .. token .. ".rendered.pending")
            clearImage(overlay)
            overlay, token = nil, nil
            os.remove(ack)
        elseif token ~= id or not overlay then
            closeOverlay()
            overlay = Blank:new{dimen = Geom:new{w = Screen:getWidth(), h = Screen:getHeight()}}
            UIManager:show(overlay, "full")
            overlay.last_flash_at = clock()
            token = id
            if not write(ack, token) then closeOverlay(); os.remove(ready); return false end
            reportRender(overlay, "ready")
        else
            local resized = overlay.dimen.w ~= Screen:getWidth() or overlay.dimen.h ~= Screen:getHeight()
            if resized then
                clearImage(overlay)
                overlay.painted_serial = nil
                overlay.drained_serial = nil
                overlay.dimen = Geom:new{w = Screen:getWidth(), h = Screen:getHeight()}
            end
            local changed = loadFrame(overlay, token)
            if resized or changed then
                local mode = "ui"
                local current = clock()
                if resized or not overlay.image or
                        (current and overlay.last_flash_at and current-overlay.last_flash_at >= full_flash_seconds) then
                    mode = "full"
                    overlay.last_flash_at = current
                end
                if overlay.image then
                    showFrame(overlay, overlay.frame_header:sub(1, 32), mode)
                else
                    overlay.loaded_serial = nil
                    os.remove(frame_prefix .. token .. ".rendered")
                    os.remove(frame_prefix .. token .. ".rendered.pending")
                    UIManager:setDirty(overlay, "full")
                    repaint(overlay)
                end
            elseif overlay.image then
                local areas, serial = loadRegions(overlay, token)
                if areas and #areas > 0 then
                    showFrame(overlay, serial, "ui", areas)
                elseif serial == true then
                    -- Rebuild after an incomplete regional write.
                    loadFrame(overlay, token)
                    if overlay.image then
                        showFrame(overlay, overlay.frame_header:sub(1, 32), "ui")
                    else
                        overlay.loaded_serial = nil
                        os.remove(frame_prefix .. token .. ".rendered")
                        UIManager:setDirty(overlay, "full")
                        repaint(overlay)
                    end
                end
            end
        end
    end
    return true
end

local function tick()
    local started = clock()
    local ok, keep_running = pcall(update)
    if not ok or not keep_running then
        -- Do not continue accepting requests after a protocol/UI error.
        os.remove(ready)
        closeOverlay()
        return
    end
    -- Aim for a start-to-start cadence rather than adding a full poll
    -- interval after scaling. Give KOReader's UI a yield even on overruns.
    local elapsed = millis(started)
    local delay = 1
    if overlay then
        delay = math.max(0.01, active_poll_seconds - (type(elapsed) == "number" and elapsed / 1000 or 0))
    end
    UIManager:scheduleIn(delay, tick)
end

-- A fresh random generation is required on EVERY KOReader startup. Even if
-- deleting a stale request fails, that request cannot authorize this process.
-- If randomness or readiness publication fails, remain in the ordinary UI.
os.remove(ready)
os.remove(request)
os.remove(ack)
local random = io.open("/dev/urandom", "rb")
if not random then return end
local bytes = random:read(16)
random:close()
if not bytes or #bytes ~= 16 then return end
generation = bytes:gsub(".", function(c) return string.format("%02x", c:byte()) end)
if not write(ready, generation) then return end
UIManager:scheduleIn(1, tick)
'''

_COMMON = f'''set -eu
patch={PATCH_PATH}
request={REQUEST_PATH}
ack={ACK_PATH}
ready={READY_PATH}
if [ ! -d /mnt/us/koreader ]; then
    echo "KOReader installation not found." >&2; exit 1
fi
'''
_INSTALL = _COMMON + '''mkdir -p "${patch%/*}"
tmp=$(mktemp "${patch%/*}/.tablet-screen.XXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
''' + _receive_source(LUA_SOURCE) + '''if [ -e "$patch" ] || [ -L "$patch" ]; then
    if [ -f "$patch" ] && cmp -s "$tmp" "$patch"; then
        echo "Screen patch already installed."; exit 0
    fi
    echo "A different patch already exists at $patch. Refusing to overwrite it." >&2
    exit 1
fi
mv -f "$tmp" "$patch"
echo "Screen patch installed."
'''
_REMOVE = _COMMON + '''rm -f "$patch" "$request" "$ready"
echo "Screen patch removed (if present)."
'''


def change_screen_patch(kindle: KindleConfig, install: bool) -> str:
    return _change_patch(kindle, install, _INSTALL, _REMOVE, "Screen", source=LUA_SOURCE)


def _command(token: str, action: str) -> str:
    # Tokens are generated locally, not supplied by the network or GUI.
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid screen session token")
    header = f"set -eu\nrequest={REQUEST_PATH}\nack={ACK_PATH}\nready={READY_PATH}\ntoken={token}\n"
    uptime = '''read -r uptime rest < /proc/uptime
now=${uptime%%.*}
case "$now" in ''|*[!0-9]*) exit 1;; esac
'''
    read_generation = '''generation=$(cat "$ready" 2>/dev/null) || {
    echo "KOReader screen patch is not ready. Restart KOReader." >&2; exit 1;
}
case "$generation" in ''|*[!0-9a-f]*) exit 1;; esac
[ "${#generation}" -eq 32 ] || exit 1
'''
    write = f'''
tmp=$(mktemp "${{request}}.XXXXXX")
trap 'rm -f "$tmp"' EXIT
printf '%s %s %s\\n' "$token" "$generation" "$((now + {LEASE_SECONDS}))" > "$tmp"
mv -f "$tmp" "$request"
'''
    # Only when no overlay is active, remove abandoned files from previous
    # sessions (including the randomized suffixes used by the first POC).
    # Scope cleanup to our exact token-shaped filenames.
    cleanup = f'''frame_prefix={FRAME_PREFIX}
for stale in "$frame_prefix"*; do
    suffix=${{stale#"$frame_prefix"}}
    owner=${{suffix%%.*}}
    case "$owner" in ''|*[!0-9a-f]*) continue;; esac
    [ "${{#owner}}" -eq 32 ] || continue
    case "$suffix" in "$owner"|"$owner.pending"|"$owner.rendered"|"$owner.rendered.pending"|"$owner.regions"|"$owner.regions.pending"|"$owner".??????)
        rm -f "$stale" || :
        ;;
    esac
done
'''
    if action == "start":
        return header + read_generation + uptime + '''if [ -s "$ack" ]; then
    echo "Another KOReader screen session is active." >&2; exit 1
fi
''' + cleanup + write + '''for i in 1 2 3 4 5; do
    [ "$(cat "$ack" 2>/dev/null || :)" = "$token" ] && exit 0
    sleep 1
done
echo "KOReader screen patch did not acknowledge. Restart KOReader." >&2
exit 1
'''
    if action == "renew":
        return header + read_generation + uptime + '''[ "$(cat "$ack" 2>/dev/null || :)" = "$token" ] || exit 1
read -r owner instance expiry < "$request"
[ "$owner" = "$token" ] || exit 1
[ "$instance" = "$generation" ] || exit 1
[ "$expiry" -gt "$now" ] || exit 1
''' + write + f'cat "{FRAME_PREFIX}$token.rendered" 2>/dev/null || :\n'
    if action == "stop":
        return header + f'rm -f "{FRAME_PREFIX}$token" "{FRAME_PREFIX}$token.pending" "{FRAME_PREFIX}$token.rendered" "{FRAME_PREFIX}$token.rendered.pending" "{FRAME_PREFIX}$token.regions" "{FRAME_PREFIX}$token.regions.pending"\n' + '''if read -r owner instance expiry < "$request" 2>/dev/null && [ "$owner" = "$token" ]; then
    rm -f "$request"
fi
for i in 1 2 3 4 5; do
    [ "$(cat "$ack" 2>/dev/null || :)" != "$token" ] && exit 0
    sleep 1
done
echo "KOReader has not acknowledged screen restoration." >&2
exit 1
'''
    raise ValueError("Unknown screen command")


def log_mirror_telemetry(output):
    """Only known, bounded, printable status records from the Kindle."""
    for line in output.splitlines():
        if not re.fullmatch(rb"mirror-(?:commit|render) [a-z0-9_.= -]{1,600}", line):
            continue
        kind, fields = line.decode("ascii").split(" ", 1)
        log.info("Mirror: Kindle %s %s", kind[7:], fields)


class ScreenLease:
    """Owned only by the desktop session controller; never by input workers."""
    def __init__(self):
        self.token = uuid.uuid4().hex

    def _run(self, ssh, action):
        transport = ssh.get_transport()
        if transport is None:
            raise RuntimeError("SSH transport is not connected")
        with transport.open_session(timeout=COMMAND_TIMEOUT) as channel:
            channel.settimeout(COMMAND_TIMEOUT)
            channel.set_combine_stderr(True)
            timer = threading.Timer(COMMAND_TIMEOUT, channel.close)
            timer.daemon = True
            timer.start()
            try:
                channel.exec_command(_command(self.token, action))
            finally:
                timer.cancel()
            # Fixed commands produce only a short diagnostic. Poll for exit to
            # bound the wait even if a server fails to deliver an exit status.
            deadline = time.monotonic() + COMMAND_TIMEOUT
            output = bytearray()
            while True:
                if channel.recv_ready():
                    output.extend(channel.recv(4096))
                    if len(output) > 65536:
                        raise RuntimeError("KOReader screen command exceeded diagnostic limit")
                if channel.exit_status_ready():
                    while channel.recv_ready():
                        output.extend(channel.recv(4096))
                        if len(output) > 65536 or time.monotonic() >= deadline:
                            raise RuntimeError("KOReader screen command exceeded diagnostic/time limit")
                    if channel.recv_exit_status() != 0:
                        raise RuntimeError(output.decode(errors="replace").strip() or
                                           f"KOReader screen {action} failed")
                    if action == "renew":
                        log_mirror_telemetry(output)
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"KOReader screen {action} timed out")
                time.sleep(0.05)

    def start(self, ssh):
        self._run(ssh, "start")

    def renew(self, ssh):
        self._run(ssh, "renew")

    def stop(self, ssh):
        self._run(ssh, "stop")
