-- Usage: luajit tests/koreader_screen_harness.lua /path/to/redirected-publisher.lua /temporary/directory
-- Filesystem paths in the publisher must be redirected into that directory.
local source = assert(arg[1])
local root = assert(arg[2])
local installed = root .. "/screen.lua"
local request = root .. "/request"
local ack = root .. "/ack"
local ready = root .. "/ready"
local uptime = root .. "/uptime"
local random = root .. "/random"
local frame_prefix = root .. "/frame-"
local now = 1000
local delay
local function write(path, value)
    local f = assert(io.open(path, "w")); f:write(value); f:close()
end
local function read(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local value = f:read("*l"); f:close(); return value
end
local w, h, rotation = 1860, 2480, 0
local Screen = {getWidth = function() return w end, getHeight = function() return h end,
                getRotationMode = function() return rotation end}
local shown, scheduled, shows, closes, dirty = nil, nil, 0, 0, 0
local UI = {}
function UI:scheduleIn(seconds, fn)
    assert((shown and seconds >= 0.01 and seconds <= 0.05) or (not shown and seconds == 1))
    delay, scheduled = seconds, fn
end
function UI:show(widget, mode) assert(mode == "full"); shown = widget; shows = shows + 1 end
function UI:close(widget, mode) assert(widget == shown and mode == "full"); shown = nil; closes = closes + 1 end
function UI:isWidgetShown(widget) return widget == shown end
local direct_updates, fallback_updates = {}, {}
local topmost = true
function UI:getTopmostVisibleWidget() return topmost and shown or {} end
function UI:setDirty(widget, mode, area)
    assert((widget == shown or widget == nil and area) and (mode == "ui" or mode == "full"))
    if area then
        local updates = widget == nil and direct_updates or fallback_updates
        updates[#updates+1] = area
    end
    dirty = dirty + 1
end
local Widget = {}
function Widget:extend(obj) obj.__index = obj; return setmetatable(obj, {__index=self}) end
function Widget:new(obj) return setmetatable(obj, {__index=self}) end
package.loaded["ui/uimanager"] = UI
package.loaded["ui/widget/widget"] = Widget
package.loaded["ui/geometry"] = {new = function(_, v) return v end}
package.loaded["device"] = {screen = Screen}
local allocations, frees = 0, 0
-- Use real LuaJIT FFI memory, with a deliberately padded stride. Validate
-- nearest-neighbor pixels and that no writes touch the padding bytes.
local ffi = require("ffi")
local fail_fast, fail_generic = false, false
local simulated_scale_delay
package.loaded["logger"] = {warn = function() end}
package.loaded["ffi/blitbuffer"] = {COLOR_WHITE = 255, TYPE_BB8 = 1,
    new = function(iw, ih, format)
        assert(format == 1)
        if fail_generic and iw ~= w then error("generic allocation failed") end
        allocations = allocations + 1
        local pitch = iw + 7
        local data = ffi.new("uint8_t[?]", pitch * ih)
        ffi.fill(data, pitch * ih, 123)
        local buffer = {data=data, w=iw, h=ih, pitch=pitch, freed=false}
        function buffer:getPixelP(x, y)
            assert(not self.freed and x >= 0 and x < iw and y >= 0 and y < ih)
            if fail_fast and iw == w and y == 1 then error("fast scaling fault") end
            if simulated_scale_delay and iw == w and y == 0 then
                write(uptime, string.format("%.2f 0.00\n", now + simulated_scale_delay))
            end
            return self.data + y * pitch + x
        end
        function buffer:free()
            assert(not self.freed, "double free")
            self.freed = true
            frees = frees + 1
        end
        function buffer:scale(sw, sh)
            assert(sw == w and sh == h, "unexpected generic dimensions")
            if fail_generic then error("generic scale failed") end
            -- Fallback is verified separately from its native scaling;
            -- the shim represents KOReader's successful generic call.
            allocations = allocations + 1
            return {free=function() frees = frees + 1 end, generic=true}
        end
        return buffer
    end,
}
local function expectImage(pixels, sw, sh)
    local image = assert(shown.image)
    assert(not image.freed and image.w == w and image.h == h)
    for y = 0, h - 1 do
        local sy = math.floor(y * sh / h)
        -- Check all horizontally expanded pixels on several source rows;
        -- verify row boundaries and padding on every destination row.
        for _, x in ipairs({0, math.floor(w/3), math.floor(w/2), w-1}) do
            local sx = math.floor(x * sw / w)
            assert(image.data[y * image.pitch + x] == pixels:byte(sy * sw + sx + 1))
        end
        for x = w, image.pitch - 1 do assert(image.data[y * image.pitch + x] == 123) end
    end
    for _, y in ipairs({0, math.floor(h/2), h-1}) do
        local sy = math.floor(y * sh / h)
        for x = 0, w - 1 do
            local sx = math.floor(x * sw / w)
            assert(image.data[y * image.pitch + x] == pixels:byte(sy * sw + sx + 1))
        end
    end
end
local function tick() write(uptime, tostring(now) .. ".00 0.00\n"); local fn = assert(scheduled); scheduled = nil; fn() end
local token = string.rep("a", 32)
local token2 = string.rep("b", 32)
write(installed, "installed")
write(random, string.rep("b", 16))
local stale = token .. " " .. string.rep("a", 32) .. " 1030\n"
write(request, stale); write(ack, token)
-- Simulate a failed deletion of the stale request on startup.
local remove = os.remove
os.remove = function(path) if path == request then return nil, "denied" end; return remove(path) end
dofile(source)
os.remove = remove
assert(read(request) and not read(ack), "simulate stale request surviving restart")
local generation = assert(read(ready))
assert(generation == string.rep("62", 16))
tick(); assert(not shown and shows == 0, "stale request must not activate overlay")
local function send(id, expiry) write(request, id .. " " .. generation .. " " .. expiry .. "\n") end
send(token, 1030); tick()
assert(shown and shown.modal and shown.covers_fullscreen and read(ack) == token)
local paint_count = 0
shown:paintTo({paintRect=function(_, x, y, width, height, color)
    assert(x == 0 and y == 0 and width == w and height == h and color == 255)
    paint_count = paint_count + 1
end}, 0, 0)
assert(paint_count == 1)
for i = 1, 1000 do assert(shown:onGesture() and shown:onKeyPress() and shown:onKeyRelease() and shown:onKeyRepeat()) end
assert(shows == 1 and closes == 0, "drawing must not close or redraw overlay")
now = 1005; send(token, 1035); tick(); assert(shows == 1 and closes == 0)
local frame = frame_prefix .. token
local function sendFrame(id, angle, pixels, sw, sh)
    write(frame, string.rep(id, 32) .. " " .. angle .. " " .. (sw or 2) .. " " .. (sh or 2) .. "\n" .. pixels)
end
local initial = string.char(0, 85, 170, 255)
sendFrame("1", 0, initial)
tick(); assert(shown.image and dirty == 1 and allocations == 1)
expectImage(initial, 2, 2)
local first = shown.image
shown:paintTo({
    paintRect = function() error("opaque mirror must not pre-clear the framebuffer") end,
    blitFrom = function(_, image, x, y, sx, sy, iw, ih)
        assert(image == first)
        assert(x == 0 and y == 0 and sx == 0 and sy == 0 and iw == w and ih == h)
    end,
}, 0, 0)
local trace = frame .. ".rendered"
assert(read(trace):match("scale_path=nearest"))
assert(read(trace):match("paint_ms=%d+"))
tick(); assert(dirty == 1 and allocations == 1, "same frame does not repaint")
-- Reuse the exact destination while refreshing the pixel contents.
local newer = string.char(255, 170, 85, 0)
sendFrame("2", 0, newer); tick()
assert(shown.image == first and allocations == 1 and frees == 0)
expectImage(newer, 2, 2)
-- Alter the source geometry; rebuild the plan and free the old allocation.
local wide = string.char(0, 17, 34, 51, 68, 85)
sendFrame("3", 0, wide, 3, 2); tick()
assert(allocations == 2 and frees == 1)
expectImage(wide, 3, 2)
-- Physical rotation must reject a stale frame, including same-size 180°.
rotation = 2; tick(); assert(not shown.image and frees == 2)
sendFrame("4", 180, "abcd"); tick(); assert(shown.image and allocations == 3)
sendFrame("5", 180, "ab"); tick(); assert(not shown.image and frees == 3)
sendFrame("6", 180, "abcd"); tick(); assert(shown.image)
os.remove(frame); tick(); assert(not shown.image and frees == 4, "stop returns to white")
local before = dirty
w,h = h,w; rotation = 1; tick()
assert(dirty == before + 1 and shown.dimen.w == w and shown.dimen.h == h)
sendFrame("7", 270, "abcd"); tick(); expectImage("abcd", 2, 2)
-- Exercise the real 800 x 600 wire resolution and non-integer scale.
local rows = {}
for y = 0, 599 do
    local row = string.char((y % 16) * 17, ((y + 3) % 16) * 17,
                            ((y + 6) % 16) * 17, ((y + 9) % 16) * 17)
    rows[y + 1] = row:rep(200)
end
local real = table.concat(rows)
sendFrame("e", 270, real, 800, 600); tick(); expectImage(real, 800, 600)
local real_buffer = shown.image
local reversed = real:reverse()
sendFrame("f", 270, reversed, 800, 600); tick(); expectImage(reversed, 800, 600)
assert(shown.image == real_buffer)
-- Simulate direct visible framebuffer painting on a topmost overlay.
local blits = {}
Screen.bb = {blitFrom=function(_, image, x, y, sx, sy, iw, ih)
    assert(image == real_buffer and x == sx and y == sy and iw > 0 and ih > 0)
    blits[#blits+1] = {x=x, y=y, w=iw, h=ih}
end}
shown:paintTo({blitFrom=function() end}, 0, 0)
local regions_path = frame .. ".regions"
local function regionBundle(bundle_id, base, entries, tail)
    local data = string.rep(bundle_id, 32) .. " " .. string.rep(base, 32) .. " 270 800 600 " .. #entries .. "\n"
    for _, e in ipairs(entries) do
        data = data .. e[1] .. " " .. e[2] .. " " .. e[3] .. " " .. e[4] .. " " .. e[5] .. "\n" .. e[6]
    end
    write(regions_path, data .. (tail or ""))
end
local tile1, tile2 = {1, 200, 100, 100, 100, string.char(17):rep(10000)},
                     {2, 250, 150, 100, 100, string.char(238):rep(10000)}
regionBundle("a", "f", {tile1, tile2}); tick()
assert(#blits == 2 and #direct_updates == 2 and shown.image == real_buffer)
assert(read(trace):match("kind=regions regions=2 paint_path=region"))
local function sample(x,y)
    return real_buffer.data[math.ceil(y*h/600)*real_buffer.pitch + math.ceil(x*w/800)]
end
assert(sample(200,100) == 17 and sample(250,150) == 238)
assert(sample(0,0) == reversed:byte(1))
assert(blits[1].w < w and blits[1].h < h)
local old = #blits
tick(); assert(#blits == old, "duplicate region batch must not repaint")
regionBundle("b", "e", {{3, 0, 0, 1, 1, "x"}}); tick(); assert(#blits == old)
regionBundle("c", "f", {{3, 0, 0, 1, 1, "x"}}, "extra"); tick(); assert(#blits == old)
regionBundle("d", "f", {{3, 0, 0, 1, 1, "x"}}); topmost=false; tick()
assert(#blits == old and #fallback_updates == 1, "do not paint over a different topmost widget")
-- A new full frame overwrites regional detail; old generation cannot reapply.
sendFrame("e", 270, real, 800, 600); tick(); expectImage(real, 800, 600)
assert(shown.image == real_buffer)
topmost=true
-- Simulate the wall time spent scaling; account for it in the next poll,
-- and leave a bounded UI yield if processing overruns.
simulated_scale_delay = 0.02
sendFrame("8", 270, "efgh"); tick()
assert(math.abs(delay - 0.03) < 0.001 and read(trace):match("scale_ms=20"))
simulated_scale_delay = 0.40
sendFrame("9", 270, "ijkl"); tick()
assert(delay == 0.01 and read(trace):match("scale_ms=400"))
simulated_scale_delay = nil
-- A fault after starting to write a reused image destroys that buffer;
-- the generic compatibility path takes over once, with no half-frame.
fail_fast = true
sendFrame("a", 270, "mnop"); tick()
assert(shown.image.generic and shown.fast_scale_failed and read(trace):match("scale_path=generic"))
fail_fast = false
sendFrame("b", 270, "qrst"); tick(); assert(shown.image.generic)
fail_generic = true
before = dirty
sendFrame("c", 270, "uvwx"); tick()
assert(not shown.image and dirty == before + 1 and not read(trace))
fail_generic = false
sendFrame("d", 270, "yz12"); tick(); assert(shown.image.generic)

write(regions_path .. ".pending", "interrupted")
os.remove(request); tick(); assert(not shown and not read(ack) and closes == 1 and not read(frame))
assert(not read(regions_path) and not read(regions_path .. ".pending"))
send(token2, 1035); tick(); assert(shown and read(ack) == token2)
frame, trace = frame_prefix .. token2, frame_prefix .. token2 .. ".rendered"
sendFrame("1", 270, "abcd"); tick(); assert(shown.image)
fail_fast, fail_generic = true, true
before = dirty
sendFrame("2", 270, "abcd"); tick()
assert(not shown.image and dirty == before + 1 and not read(trace))
fail_fast, fail_generic = false, false
now = 1035; tick(); assert(not shown and not read(ack) and closes == 2)
send(token2, 1065); tick(); assert(not shown, "expired session cannot resurrect")
local token3 = string.rep("c", 32)
send(token3, 1070); tick(); assert(not shown, "reject future lease")
send(token3, 1065); tick(); assert(shown)
os.remove(installed); tick(); assert(not shown and not read(ack) and not scheduled and closes == 3)
assert(not read(ready))
assert(allocations == frees, "all allocated buffers released")
-- Failed randomness must never install a polling loop or show a modal.
write(installed, "installed"); remove(random)
dofile(source); assert(not scheduled and not shown and not read(ready))
print("KOReader screen Lua harness: PASS")
