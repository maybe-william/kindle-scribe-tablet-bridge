-- Usage: lua tests/koreader_screen_harness.lua /path/to/redirected-publisher.lua /temporary/directory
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
function UI:scheduleIn(seconds, fn) assert(seconds == (shown and 0.25 or 1)); scheduled = fn end
function UI:show(widget, mode) assert(mode == "full"); shown = widget; shows = shows + 1 end
function UI:close(widget, mode) assert(widget == shown and mode == "full"); shown = nil; closes = closes + 1 end
function UI:isWidgetShown(widget) return widget == shown end
function UI:setDirty(widget, mode) assert(widget == shown and (mode == "ui" or mode == "full")); dirty = dirty + 1 end
local Widget = {}
function Widget:extend(obj) obj.__index = obj; return setmetatable(obj, {__index=self}) end
function Widget:new(obj) return setmetatable(obj, {__index=self}) end
package.loaded["ui/uimanager"] = UI
package.loaded["ui/widget/widget"] = Widget
package.loaded["ui/geometry"] = {new = function(_, v) return v end}
package.loaded["device"] = {screen = Screen}
local allocations, frees = 0, 0
package.loaded["ffi"] = {copy = function(pointer, data, size)
    assert(size == #data)
    pointer.rows[pointer.row] = data
end}
package.loaded["ffi/blitbuffer"] = {COLOR_WHITE = 255, TYPE_BB8 = 1,
    new = function(iw, ih, format)
        assert(iw == 2 and ih == 2 and format == 1)
        local rows = {}
        return {
            getPixelP = function(_, x, y)
                assert(x == 0)
                return {rows = rows, row = y + 1}
            end,
            scale = function(_, sw, sh)
                assert(sw == w and sh == h)
                allocations = allocations + 1
                return {free = function() frees = frees + 1 end, data = table.concat(rows)}
            end,
            free = function() end,
        }
    end,
}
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
local function sendFrame(id, angle, pixels)
    write(frame, string.rep(id, 32) .. " " .. angle .. " 2 2\n" .. pixels)
end
sendFrame("1", 0, string.char(0, 85, 170, 255))
tick(); assert(shown.image and dirty == 1 and allocations == 1)
shown:paintTo({
    paintRect = function() end,
    blitFrom = function(_, image, x, y, sx, sy, iw, ih)
        assert(image.data == string.char(0, 85, 170, 255))
        assert(x == 0 and y == 0 and sx == 0 and sy == 0 and iw == w and ih == h)
    end,
}, 0, 0)
tick(); assert(dirty == 1 and allocations == 1, "same frame does not repaint")
-- Physical rotation must reject the stale frame, including same-size 180°.
rotation = 2; tick(); assert(not shown.image and frees == 1 and dirty == 2)
sendFrame("2", 180, "abcd"); tick(); assert(shown.image and allocations == 2)
sendFrame("3", 180, "ab"); tick(); assert(not shown.image and frees == 2)
sendFrame("4", 180, "abcd"); tick(); assert(shown.image)
os.remove(frame); tick(); assert(not shown.image and frees == 3, "stop returns to white")
local before = dirty
w,h = h,w; rotation = 1; tick()
assert(dirty == before + 1 and shown.dimen.w == w and shown.dimen.h == h)
sendFrame("5", 270, "abcd"); tick(); assert(shown.image, "landscape orientation")

os.remove(request); tick(); assert(not shown and not read(ack) and closes == 1 and not read(frame))
send(token2, 1035); tick(); assert(shown and read(ack) == token2)
now = 1035; tick(); assert(not shown and not read(ack) and closes == 2)
send(token2, 1065); tick(); assert(not shown, "expired session cannot resurrect")
local token3 = string.rep("c", 32)
send(token3, 1070); tick(); assert(not shown, "reject future lease")
send(token3, 1065); tick(); assert(shown)
os.remove(installed); tick(); assert(not shown and not read(ack) and not scheduled and closes == 3)
assert(not read(ready))
-- Failed randomness must never install a polling loop or show a modal.
write(installed, "installed"); remove(random)
dofile(source); assert(not scheduled and not shown and not read(ready))
print("KOReader screen Lua harness: PASS")
