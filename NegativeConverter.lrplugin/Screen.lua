--[[ 화면 크기: 변환 패널(NegPanel.lua)과 먼지 제거 창(Dust.lua)이 창을 얼마나 크게 만들지 정할 때 씁니다.
     라이트룸의 LrSystemInfo 는 화소 수만 알려 주고 윈도우의 화면 배율(125 %, 150 % …)은 알려 주지 않습니다. 배율을 모르면
     배율이 큰 화면에서 창이 화면보다 커질 수 있어, 배율은 윈도우 설정(AppliedDPI)에서 읽습니다.
     (Lua 5.1 문법만 사용) ]]

local LrTasks     = import 'LrTasks'
local LrFileUtils = import 'LrFileUtils'
local LrPathUtils = import 'LrPathUtils'
local okSI, LrSystemInfo = pcall(import, 'LrSystemInfo')

local Screen = {}

-- appWindowSize returns two numbers (a table is accepted as well)
function Screen.numbers(a, b)
	if type(a) == 'table' then a, b = a.width or a[1], a.height or a[2] end
	a, b = tonumber(a), tonumber(b)
	if a and b and a >= 300 and b >= 300 then return a, b end
	return nil
end

local scale
-- display scaling of Windows: 1, 1.25, 1.5 ...   `dir`: a folder for the temporary answer. Must run inside a task.
function Screen.scale(dir)
	if scale then return scale end
	scale = 1
	if WIN_ENV and dir then
		local tmp = LrPathUtils.child(dir, 'dpi_' .. tostring(math.random(10000, 99999)) .. '.txt')
		LrTasks.pcall(function()
			LrTasks.execute('"reg query "HKCU\\Control Panel\\Desktop\\WindowMetrics" /v AppliedDPI > "' .. tmp .. '""')
			local f = io.open(tmp, 'rb')
			if f then
				local dpi = tonumber(string.match(f:read('*a') or '', '0x(%x+)') or '', 16)
				f:close()
				if dpi and dpi >= 96 and dpi <= 480 then scale = dpi / 96 end
			end
		end)
		LrFileUtils.delete(tmp)
	end
	return scale
end

-- the space there is for a window: the display Lightroom is on (without the task bar), else Lightroom's own window.
-- returns width, height (nil when Lightroom does not say), display scaling
function Screen.space(dir)
	local k = Screen.scale(dir)
	if not (okSI and LrSystemInfo) then return nil, nil, k end
	local w, h
	if LrSystemInfo.displayInfo then
		local ok, list = pcall(LrSystemInfo.displayInfo)
		if ok and type(list) == 'table' then
			for _, d in ipairs(list) do
				if type(d) == 'table' and (d.hasAppMain or (w == nil and d.isMain)) then
					local dw, dh = Screen.numbers(d.width, d.height)
					if dw then w, h = dw, dh - 48 * k end
					if d.hasAppMain then break end
				end
			end
		end
	end
	if not w and LrSystemInfo.appWindowSize then
		local ok, a, b = pcall(LrSystemInfo.appWindowSize)
		if ok then w, h = Screen.numbers(a, b) end
	end
	if not w then return nil, nil, k end
	return w / k, h / k, k
end

return Screen
