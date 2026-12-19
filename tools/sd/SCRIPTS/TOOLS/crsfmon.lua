-- TNS|CRSF Monitor|TNE
--
-- Shows what a Lua script gets from the CRSF module: sends a device ping
-- once a second and lists every frame that comes back. The frames are also
-- written to /LOGS/crsfmon.txt on the SD card.
--
-- ENTER: ping now    EXIT (hold): leave

local LOG_PATH = "/LOGS/crsfmon.txt"
local LOG_MAX = 300          -- frames written per run
local PING_PERIOD = 100      -- 10 ms units

local pings, busy, frames, logged = 0, 0, 0, 0
local pushState = "-"
local lastPing = 0
local devices = {}           -- { addr, name }
local last = {}              -- last frames as text, newest first

local function hex(cmd, data, maxBytes)
  local s = string.format("%02X", cmd)
  local n = #data
  if maxBytes and n > maxBytes then n = maxBytes end
  for i = 1, n do
    s = s .. string.format("%02X", data[i])
  end
  return s
end

local function logLine(s)
  if logged >= LOG_MAX then return end
  logged = logged + 1
  local f = io.open(LOG_PATH, "a")
  if f then
    io.write(f, string.format("%d ", getTime()), s, "\r\n")
    io.close(f)
  end
end

local function ping()
  local r = crossfireTelemetryPush(0x28, { 0x00, 0xEA })
  if r == nil then
    pushState = "no CRSF"
  elseif r then
    pushState = "ok"
    pings = pings + 1
  else
    pushState = "busy"
    busy = busy + 1
  end
  lastPing = getTime()
end

local function addDevice(data)
  -- device info: dest, origin, name (zero terminated), ...
  local addr = data[2]
  local name = ""
  local i = 3
  while data[i] and data[i] ~= 0 do
    name = name .. string.char(data[i])
    i = i + 1
  end
  for _, d in ipairs(devices) do
    if d.addr == addr then
      d.name = name
      return
    end
  end
  devices[#devices + 1] = { addr = addr, name = name }
end

local function receive()
  for _ = 1, 20 do
    local cmd, data = crossfireTelemetryPop()
    if cmd == nil then return end
    frames = frames + 1
    if cmd == 0x29 and data[2] then addDevice(data) end
    logLine("< " .. hex(cmd, data))
    -- no table library on black and white radios
    last[3] = last[2]
    last[2] = last[1]
    last[1] = hex(cmd, data, 11)
  end
end

local function init()
  logLine("start")
end

local function run(event)
  if event == nil then
    error("Cannot be run as a model script!")
    return 2
  end
  if event == EVT_VIRTUAL_EXIT then return 2 end

  receive()
  if event == EVT_VIRTUAL_ENTER or getTime() - lastPing >= PING_PERIOD then
    ping()
  end

  lcd.clear()
  lcd.drawText(0, 0, "CRSF mon  push:" .. pushState, SMLSIZE)
  lcd.drawText(0, 8, string.format("ping %d busy %d  rx %d", pings, busy, frames), SMLSIZE)
  local y = 16
  if #devices == 0 then
    lcd.drawText(0, y, "no device answered", SMLSIZE)
    y = y + 8
  else
    for i = 1, math.min(#devices, 3) do
      lcd.drawText(0, y, string.format("%02X %s", devices[i].addr, devices[i].name), SMLSIZE)
      y = y + 8
    end
  end
  for i = 1, #last do
    if y > LCD_H - 8 then break end
    lcd.drawText(0, y, last[i], SMLSIZE)
    y = y + 8
  end
  return 0
end

return { init = init, run = run }
