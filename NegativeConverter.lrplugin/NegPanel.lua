--[[ 네거티브 변환 패널 (라이트룸 클래식)
     RAW 는 그대로 두고, 변환 결과를 "현상 설정"(채널별 톤 커브 + 자르기)으로 사진에 적용합니다.
     라이트룸은 픽셀을 읽는 방법이 없어서, 분석에는 작은(긴 변 2400px) 임시 렌더 한 장만 씁니다 (자동 · 자동 삭제).
     사진마다: 분석 -> 패널 미리보기를 보며 슬라이더 조정 -> [확인] 을 누르면 그때 사진에 적용 -> 다음 사진.
     (Lua 5.1 문법만 사용; 기다릴 수 있는 SDK 호출은 일반 pcall 이 아니라 LrTasks.pcall 로 감쌉니다) ]]

local LrApplication     = import 'LrApplication'
local LrTasks           = import 'LrTasks'
local LrDialogs         = import 'LrDialogs'
local LrView            = import 'LrView'
local LrBinding         = import 'LrBinding'
local LrFunctionContext = import 'LrFunctionContext'
local LrFileUtils       = import 'LrFileUtils'
local LrPathUtils       = import 'LrPathUtils'
local LrExportSession   = import 'LrExportSession'
local LrLogger          = import 'LrLogger'
local LrPrefs           = import 'LrPrefs'

local bind = LrView.bind
local logger = LrLogger('NegConvert')
logger:enable('logfile')
local function log(msg) logger:info(tostring(msg)) end
local okVer, VER = pcall(require, 'Version')                  -- Version.lua: the one place the version number is read from
if not (okVer and type(VER) == 'table') then                  -- (second try: load the file by its path)
	local okL, chunk = pcall(loadfile, LrPathUtils.child(_PLUGIN.path, 'Version.lua'))
	if okL and chunk then okVer, VER = pcall(chunk) end
end
local VERSION_TEXT = (okVer and type(VER) == 'table' and VER.text) or '?'
local function module(name)                                    -- another file of the plug-in: require, or (second try) by its path
	local ok, m = pcall(require, name)
	if ok and type(m) == 'table' then return m end
	local okL, chunk = pcall(loadfile, LrPathUtils.child(_PLUGIN.path, name .. '.lua'))
	if okL and chunk then ok, m = pcall(chunk) end
	return ok and type(m) == 'table' and m or nil
end
local Screen = module('Screen')                               -- how much room there is for the window
local Dust = module('Dust')                                   -- dust removal (its own window)

local ANALYSIS_PX = 2400
local function concatLists(...)
	local out = {}
	for _, l in ipairs({ ... }) do for _, v in ipairs(l) do out[#out + 1] = v end end
	return out
end
-- Edit tab: numbers + check boxes; Detail tab: Lightroom's own detail settings (applied at [확인], not in the preview)
local EDIT_NUM = { 'exposure', 'gamma', 'scurve', 'bright', 'lights', 'darks', 'whites', 'blacks', 'fade', 'sat', 'hilite',
	'blue', 'tint', 'wclip', 'bclip', 'mdR', 'mdG', 'mdB', 'hiR', 'hiG', 'hiB', 'shR', 'shG', 'shB', 'hiRange', 'shRange' }
local EDIT_BOOL = { 'softHi', 'softLo' }
local DETAIL_KEYS = { 'sharp', 'radius', 'nrLum', 'nrColor', 'grain', 'clarity', 'texture' }
local CONVERT_KEYS = { 'model', 'presat', 'border', 'autoExp', 'autoCrop', 'noSat' }
local VALUE_KEYS = concatLists(EDIT_NUM, EDIT_BOOL, DETAIL_KEYS)      -- what presets / copy / reset / the "first conversion" snapshot work on
local VIEW_KEYS = { 'rot' }                                           -- how the preview is shown (turned), not a look
local LOOK_KEYS = concatLists(EDIT_NUM, EDIT_BOOL, CONVERT_KEYS, VIEW_KEYS)      -- everything that changes the preview
local PHOTO_KEYS = { exposure = true, blue = true, tint = true, wclip = true, bclip = true }    -- per photo: presets and copy leave them alone
local LOOK_DEFAULTS = { exposure = 0.0, gamma = 0.85, scurve = 0.12, bright = 0, lights = 0, darks = 0, whites = 0, blacks = 0, fade = 0,
	sat = 1.0, hilite = 0.0, blue = 0.0, tint = 0.0, wclip = 0.0, bclip = 0.0,
	mdR = 0, mdG = 0, mdB = 0, hiR = 0, hiG = 0, hiB = 0, shR = 0, shG = 0, shB = 0, hiRange = 5, shRange = 5,
	softHi = false, softLo = false, rot = 0 }
-- Lightroom's usual start values for a raw file (sharpening 25 / radius 1.0 / colour noise 25)
local DETAIL_DEFAULTS = { sharp = 25, radius = 1.0, nrLum = 0, nrColor = 25, grain = 0, clarity = 0, texture = 0 }
local OPTION_DEFAULTS = { autoExp = true, autoCrop = true, carry = false, python = '', preset = 'standard', profile = 'standard',
	model = 'basic', presat = 3, amount = 100, border = 0.5, verify = true, noSat = false, autoWb = true, useProfile = true, previewSize = 'auto' }
-- film-neutral white balance: where the search starts (Temperature, Tint, Exposure of a typical orange mask; see neg_convert.py, WB_START)
local FILM_WB_START = { temp = 2800, tint = 15, ev = 1.0 }
local FILM_WB_START_STRAIGHT = { temp = 2900, tint = 17, ev = 1.7 }      -- the same with a straight-line camera profile (no curve lifts the film base)
local OWN_PROFILE = 'NegConvert Linear'                                  -- name of our camera profile (neg_convert.py, PROFILE_NAME)

math.randomseed(os.time())
local TOKEN = tostring(math.random(10000, 99999))          -- keeps the files of two open panels apart

---------------------------------------------------------------- helpers
local function isAscii(s) return not string.find(s, '[\128-\255]') end

local function trim(s)
	s = tostring(s or '')
	s = string.gsub(s, '^%s+', '')
	s = string.gsub(s, '%s+$', '')
	return s
end

local function num(x)
	local s = string.format('%.4f', tonumber(x) or 0)
	s = string.gsub(s, ',', '.')
	return s
end

local function split(s, sep)
	local out, pos = {}, 1
	while true do
		local i = string.find(s, sep, pos, true)
		if not i then out[#out + 1] = string.sub(s, pos); break end
		out[#out + 1] = string.sub(s, pos, i - 1)
		pos = i + #sep
	end
	return out
end

local function quote(p)
	if WIN_ENV then return '"' .. p .. '"' end
	local q = string.gsub(p, "'", "'\\''")
	return "'" .. q .. "'"
end

local function readFile(path)
	local f = io.open(path, 'rb')
	if not f then return nil end
	local t = f:read('*a')
	f:close()
	return t
end

local function writeFile(path, text)
	local f, err = io.open(path, 'wb')
	if not f then return false, err end
	f:write(text)
	f:close()
	return true
end

local function shell(cmd)
	local line = cmd
	if WIN_ENV then line = '"' .. cmd .. '"' end
	log('execute: ' .. line)
	local code = LrTasks.execute(line)
	log('exit code: ' .. tostring(code))
	return code
end

-- plain-ASCII folder for everything that appears on a command line (see ExportServiceProvider.lua)
local function workDir()
	local base = LrPathUtils.getStandardFilePath('temp')
	if not base or not isAscii(base) then
		if WIN_ENV then
			local ok, pub = pcall(os.getenv, 'PUBLIC')
			base = (ok and pub and isAscii(pub)) and pub or 'C:\\Users\\Public'
		else
			base = '/tmp'
		end
	end
	local dir = LrPathUtils.child(base, 'NegConvert')
	LrFileUtils.createAllDirectories(dir)
	return dir
end

-- The picture in the panel. LrView pictures have a fixed size and Lightroom does not tell a plug-in when its window is dragged larger, so another
-- size or shape means building the window again (see relayout). w x h: for a picture lying on its side (3:2 like a frame), pw x ph: for one that
-- stands upright - the window follows the shape, so there are no bars left and right -, slider: length of the sliders.
local PREVIEW_SIZES = {
	{ key = 'auto', name = '자동 (화면에 맞춤)' },
	{ key = 's480',  name = '아주 작게 (480)',   w = 480,  h = 320,  pw = 300, ph = 450,  slider = 140 },
	{ key = 's640',  name = '작게 (640)',        w = 640,  h = 427,  pw = 400, ph = 600,  slider = 150 },
	{ key = 's800',  name = '보통 (800)',        w = 800,  h = 533,  pw = 480, ph = 720,  slider = 180 },
	{ key = 's1000', name = '크게 (1000)',       w = 1000, h = 667,  pw = 560, ph = 840,  slider = 210 },
	{ key = 's1200', name = '더 크게 (1200)',    w = 1200, h = 800,  pw = 640, ph = 960,  slider = 240 },
	{ key = 's1400', name = '아주 크게 (1400)',  w = 1400, h = 933,  pw = 720, ph = 1080, slider = 270 },
	{ key = 's1600', name = '가장 크게 (1600)',  w = 1600, h = 1067, pw = 740, ph = 1110, slider = 300 },
}
local AROUND_W, AROUND_H = 380, 280                           -- what the window needs besides the picture and the sliders (measured on a screenshot of it)
-- 'auto': the largest one that takes no more than 4/5 of the screen. No size is taller than the screen (the buttons must stay in reach).
local function previewSize(key)
	local W, H, scale = nil, nil, 1
	if Screen then W, H, scale = Screen.space(workDir()) end
	local pick
	for _, s in ipairs(PREVIEW_SIZES) do if s.key == key and s.w then pick = s end end
	if not pick then
		for _, s in ipairs(PREVIEW_SIZES) do
			if s.key == (W and 's480' or 's800') then pick = s end
			if W and s.w and s.w + s.slider + AROUND_W <= W * 0.8 and s.h + AROUND_H <= H * 0.8 then pick = s end
		end
	end
	local size = { key = pick.key, w = pick.w, h = pick.h, pw = pick.pw, ph = pick.ph, slider = pick.slider }
	if W then
		-- (it is not certain whether Lightroom counts the pixels before or after the display scaling: only the larger reading is a hard limit)
		local maxW, maxH = math.max(300, W * scale - pick.slider - AROUND_W), math.max(300, H * scale - AROUND_H)
		local function fit(a, b)
			local q = math.min(1, maxW / a, maxH / b)
			return math.floor(a * q + 0.5), math.floor(b * q + 0.5)
		end
		size.w, size.h = fit(size.w, size.h)
		size.pw, size.ph = fit(size.pw, size.ph)
	end
	return size
end
-- the enlarged view: 3:2 (or 2:3) in nearly the whole screen
local function bigSize()
	local W, H
	if Screen then W, H = Screen.space(workDir()) end
	local long = W and math.max(780, math.min(1800, W * 0.92, H * 0.84 * 1.5)) or 1170
	local short = math.floor(long / 1.5 + 0.5)
	return { w = math.floor(long + 0.5), h = short, pw = math.floor(short / 1.5 + 0.5), ph = short }
end

local function engineFile(dir)
	local src = LrPathUtils.child(_PLUGIN.path, 'neg_convert.py')
	if not LrFileUtils.exists(src) then return nil, 'neg_convert.py 가 플러그인 폴더에 없습니다: ' .. src end
	if isAscii(src) then return src end
	local dst = LrPathUtils.child(dir, 'neg_convert.py')
	LrFileUtils.delete(dst)
	LrFileUtils.copy(src, dst)
	if not LrFileUtils.exists(dst) then return nil, 'neg_convert.py 를 ' .. dir .. ' 에 복사하지 못했습니다' end
	return dst
end

local resolvedPython
local function pythonCommand(custom)
	custom = trim(custom)
	local list
	if custom ~= '' then
		if string.find(custom, '[\\/]') and string.sub(custom, 1, 1) ~= '"' and LrFileUtils.exists(custom) then custom = quote(custom) end
		list = { custom }
	elseif WIN_ENV then
		list = { 'py -3', 'python', 'python3' }
	else
		list = { 'python3', 'python' }
	end
	local key = table.concat(list, '|')
	if resolvedPython and resolvedPython.key == key then return resolvedPython.cmd end
	local tried = {}
	for _, cand in ipairs(list) do
		if shell(cand .. ' -c "import numpy, cv2"') == 0 then
			resolvedPython = { key = key, cmd = cand }
			return cand
		end
		tried[#tried + 1] = cand
	end
	return nil, tried
end

---------------------------------------------------------------- develop settings
local LINEAR = { 0, 0, 255, 255 }

-- the state the analysis render is taken in: nothing that changes tones or colours, no crop
local NEUTRAL = {
	ToneCurveName2012 = 'Linear',
	ToneCurvePV2012 = LINEAR, ToneCurvePV2012Red = LINEAR, ToneCurvePV2012Green = LINEAR, ToneCurvePV2012Blue = LINEAR,
	Exposure2012 = 0, Contrast2012 = 0, Highlights2012 = 0, Shadows2012 = 0, Whites2012 = 0, Blacks2012 = 0,
	Texture = 0, Clarity2012 = 0, Dehaze = 0, Vibrance = 0, Saturation = 0,
	Sharpness = 0, SharpenRadius = 1.0, LuminanceSmoothing = 0, ColorNoiseReduction = 0, GrainAmount = 0,
}
local NO_CROP = { CropLeft = 0, CropTop = 0, CropRight = 1, CropBottom = 1, CropAngle = 0, HasCrop = false }
-- more settings that would change the analysis render if the photo already carries them (HSL, colour grading, calibration, ...).
-- They are only touched when this Lightroom reports them and they are not neutral; the complete original settings are backed up first.
local NEUTRAL_EXTRA = {
	ParametricShadows = 0, ParametricDarks = 0, ParametricLights = 0, ParametricHighlights = 0,
	SplitToningShadowSaturation = 0, SplitToningHighlightSaturation = 0, SplitToningBalance = 0,
	ColorGradeMidtoneSat = 0, ColorGradeShadowLum = 0, ColorGradeMidtoneLum = 0, ColorGradeHighlightLum = 0,
	ColorGradeGlobalSat = 0, ColorGradeGlobalLum = 0,
	ShadowTint = 0, RedHue = 0, RedSaturation = 0, GreenHue = 0, GreenSaturation = 0, BlueHue = 0, BlueSaturation = 0,
	PostCropVignetteAmount = 0, DefringePurpleAmount = 0, DefringeGreenAmount = 0, ConvertToGrayscale = false,
}
-- Newer Lightroom versions keep a second copy of the tone curves (ExtendedToneCurvePV2012 / Red / Green / Blue) next to the usual ones, and
-- add it to a photo as soon as Lightroom's own screens look at it. When that copy holds the old curve, resetting only the usual keys leaves
-- the picture converted (and a new conversion has no effect). So both copies are always written together, and only when the photo reports them.
local EXT_KEY = { ToneCurvePV2012 = 'ExtendedToneCurvePV2012', ToneCurvePV2012Red = 'ExtendedToneCurvePV2012Red',
	ToneCurvePV2012Green = 'ExtendedToneCurvePV2012Green', ToneCurvePV2012Blue = 'ExtendedToneCurvePV2012Blue' }
local EXT_NEUTRAL = {}
for _, ext in pairs(EXT_KEY) do NEUTRAL_EXTRA[ext] = LINEAR; EXT_NEUTRAL[ext] = LINEAR end
for _, c in ipairs({ 'Red', 'Orange', 'Yellow', 'Green', 'Aqua', 'Blue', 'Purple', 'Magenta' }) do
	NEUTRAL_EXTRA['HueAdjustment' .. c] = 0
	NEUTRAL_EXTRA['SaturationAdjustment' .. c] = 0
	NEUTRAL_EXTRA['LuminanceAdjustment' .. c] = 0
end

local function shortErr(e)
	e = string.gsub(tostring(e or ''), '[\r\n]+', ' ')
	if #e > 400 then e = string.sub(e, 1, 400) .. '…' end
	return e
end

-- NOTE: plain pcall() must not wrap SDK calls that may yield (error "Yielding is not allowed within a C or metamethod call"); LrTasks.pcall() is the yield-safe version.
-- Lightroom refuses a write call at once when another plug-in (or Lightroom itself) is writing to the catalog,
-- unless a timeout is given. So: wait up to 20 s per try and try again a few times.
local function withWrite(catalog, name, fn)
	local lastErr, lastRes = nil, nil
	for attempt = 1, 4 do
		local ok, res = LrTasks.pcall(function() return catalog:withWriteAccessDo(name, fn, { timeout = 20 }) end)
		if ok and (res == nil or res == 'executed') then return true end
		lastRes, lastErr = (ok and res or nil), (not ok) and shortErr(res) or nil
		log('write access try ' .. attempt .. ' failed: ' .. tostring(lastErr or lastRes))
		if attempt < 4 then LrTasks.sleep(1.5) end
	end
	return false, lastErr or ('카탈로그 쓰기 권한을 얻지 못했습니다 (결과: ' .. tostring(lastRes) .. ')')
end

-- apply settings; when Lightroom refuses the whole table, try key by key and report the culprits with Lightroom's own message
local function applySettings(catalog, photo, settings, history)
	local bad, nKeys, firstErr = {}, 0, nil
	for _ in pairs(settings) do nKeys = nKeys + 1 end
	local ok, err = withWrite(catalog, history, function()
		bad, firstErr = {}, nil
		local okAll, errAll = LrTasks.pcall(function() photo:applyDevelopSettings(settings, history) end)
		if not okAll then
			firstErr = shortErr(errAll)
			log('settings table refused (' .. history .. '): ' .. firstErr)
			for k, v in pairs(settings) do
				local okK, errK = LrTasks.pcall(function() photo:applyDevelopSettings({ [k] = v }, history) end)
				if not okK then
					bad[#bad + 1] = k .. ' (' .. shortErr(errK) .. ')'
					log('setting refused: ' .. k .. ' -> ' .. shortErr(errK))
				end
			end
		end
	end)
	if not ok then return false, err end
	if #bad >= nKeys then return false, firstErr or '라이트룸이 모든 설정을 거부했습니다' end
	if #bad > 0 then
		return true, '라이트룸이 받아들이지 않은 설정: ' .. table.concat(bad, ', ')
	end
	return true
end

local function copyOf(t) local c = {}; for k, v in pairs(t) do c[k] = v end; return c end
local function merge(a, b) local c = copyOf(a); for k, v in pairs(b) do c[k] = v end; return c end

-- plain copy of a settings table (numbers, strings, booleans, tables of those)
local function deepCopy(v, depth)
	depth = depth or 0
	local t = type(v)
	if t ~= 'table' then
		if t == 'number' or t == 'string' or t == 'boolean' then return v end
		return nil
	end
	if depth > 8 then return nil end
	local c = {}
	for k, x in pairs(v) do
		local tk = type(k)
		if tk == 'string' or tk == 'number' then
			local y = deepCopy(x, depth + 1)
			if y ~= nil then c[k] = y end
		end
	end
	return c
end

local function sameValue(a, b)
	if type(a) ~= type(b) then return false end
	if type(a) == 'number' then return math.abs(a - b) <= 1e-4 + 1e-6 * math.abs(b) end
	if type(a) == 'table' then
		for k, v in pairs(a) do if not sameValue(v, b[k]) then return false end end
		for k in pairs(b) do if a[k] == nil then return false end end
		return true
	end
	return a == b
end

-- the creative profile ("Adobe Color" ...) is compared by its name: Lightroom adds details of its own to the table
local function lookName(v) return type(v) == 'table' and tostring(v.Name or '') or '' end
local function sameSetting(k, a, b)
	if k == 'Look' then return lookName(a) == lookName(b) end
	return sameValue(a, b)
end

local function currentSettings(photo)
	local ok, cur = LrTasks.pcall(function() return photo:getDevelopSettings() end)
	if ok and type(cur) == 'table' then return cur end
	return nil
end

local ALL_NEUTRAL = merge(merge(NEUTRAL, NEUTRAL_EXTRA), NO_CROP)

-- bring a photo to `target` (a table of develop settings, may be partial): write only what differs, read back (Lightroom can take a moment
-- to report a change), write again what did not stick. returns ok, note, list of keys that still differ afterwards.
-- `absent` (optional): neutral values for keys the plugin writes; a key that `target` does not mention is put back to this value
-- when the photo now differs (a settings table that left a key out means "default").
local function restoreTo(catalog, photo, target, history, absent)
	local cur = currentSettings(photo)
	local diff, n = {}, 0
	for k, v in pairs(target) do
		if cur == nil or not sameSetting(k, cur[k], v) then diff[k] = v; n = n + 1 end
	end
	if absent and cur then
		for k, v in pairs(absent) do
			if target[k] == nil and cur[k] ~= nil and not sameValue(cur[k], v) then diff[k] = v; n = n + 1 end
		end
		if target.CameraProfile ~= nil and target.Look == nil and lookName(cur.Look) ~= '' then diff.Look = { Name = '' }; n = n + 1 end
	end
	if n == 0 then return true, nil, {} end
	local ok, note = applySettings(catalog, photo, diff, history)
	if not ok then return false, note, {} end
	local pending = diff
	for round = 1, 4 do
		LrTasks.sleep(0.4)
		local after = currentSettings(photo)
		if not after then pending = {}; break end                      -- cannot be read back: nothing to verify with
		local nxt, nn = {}, 0
		for k, v in pairs(pending) do if not sameSetting(k, after[k], v) then nxt[k] = v; nn = nn + 1 end end
		pending = nxt
		if nn == 0 then break end
		if round == 2 then applySettings(catalog, photo, pending, history) end      -- still not taken: write it once more
	end
	local left = {}
	for k in pairs(pending) do left[#left + 1] = k end
	table.sort(left)
	return true, note, left
end

-- the analysis state for this photo: every neutral value Lightroom reports (plus the ones the plug-in itself always writes)
local function neutralTarget(photo)
	local cur = currentSettings(photo)
	local t = {}
	for k, v in pairs(ALL_NEUTRAL) do
		if cur == nil or cur[k] ~= nil or NEUTRAL[k] ~= nil or NO_CROP[k] ~= nil then t[k] = v end
	end
	return t
end
local function applyNeutral(catalog, photo, history, extra)
	return restoreTo(catalog, photo, merge(neutralTarget(photo), extra or {}), history)
end

-- The white balance decides how the camera's colours are mixed BEFORE the curves, so the same negative renders (and converts) differently
-- with a different white balance: warmer = more blue cut off and a yellowish result (measured on a real film-scan RAW). It must therefore be
-- the same for the analysis and for the result: the numbers Lightroom reports for a RAW are written back as a custom white balance for the
-- conversion, so nothing can move them in between. (Other files have a relative scale, there Temperature is below 1000: left alone.)
-- With "필름 베이스에 화이트밸런스 자동 맞춤" the numbers are not the photo's own but the ones that render the bare film grey (filmWhiteBalance below).
local function whiteBalanceOf(settings)
	if type(settings) ~= 'table' then return nil end
	local temp, tint = tonumber(settings.Temperature), tonumber(settings.Tint)
	if type(settings.WhiteBalance) ~= 'string' or not temp or not tint or temp < 1000 then return nil end
	return { WhiteBalance = 'Custom', Temperature = temp, Tint = tint }
end
-- Lightroom tells Temperature / Tint of a freshly imported photo only after something has been written to it; that it is a RAW is known before.
local function isRaw(photo)
	local ok, format = LrTasks.pcall(function() return photo:getRawMetadata('fileFormat') end)
	return ok and (format == 'RAW' or format == 'DNG')           -- (a DNG may also hold a finished picture: then no Temperature ever comes)
end
-- what is in the log about the state a render was made in (to compare a good and a bad conversion of the same photo afterwards)
local STATE_KEYS = { 'WhiteBalance', 'Temperature', 'Tint', 'ProcessVersion', 'CameraProfile', 'ProfileName', 'Exposure2012', 'ToneCurveName2012',
	'LensProfileEnable', 'AutoLateralCA', 'EnableCalibration', 'HasCrop' }
local function stateText(cur)
	if type(cur) ~= 'table' then return '(settings not readable)' end
	local out = {}
	for _, k in ipairs(STATE_KEYS) do
		if cur[k] ~= nil then out[#out + 1] = k .. '=' .. ((type(cur[k]) == 'number') and string.format('%.4g', cur[k]) or tostring(cur[k])) end
	end
	if type(cur.Look) == 'table' and cur.Look.Name then out[#out + 1] = 'Look=' .. tostring(cur.Look.Name) end
	return table.concat(out, ' ')
end

-- The profile of the photo. Lightroom's usual ones put a tone curve on the picture that the engine takes out again; straight-line ones do not.
-- returns "straight" (true / false), the name of a Negative Lab Pro profile if the photo carries one
local function profileOf(cur)
	if type(cur) ~= 'table' then return false, nil end
	local look = type(cur.Look) == 'table' and tostring(cur.Look.Name or '') or ''
	local names = string.lower(tostring(cur.CameraProfile or '') .. ' ' .. look)
	local nlp = string.find(names, 'negative lab', 1, true) ~= nil
	return nlp or string.find(names, 'linear', 1, true) ~= nil, nlp and (look ~= '' and look or tostring(cur.CameraProfile)) or nil
end

-- 원래대로 without a backup: tones, saturation, detail and crop back to neutral, everything else stays
local PLAIN_BASE = merge(merge(NEUTRAL, NO_CROP), (function() local t = {}; for _, c in ipairs({ 'Red', 'Orange', 'Yellow', 'Green', 'Aqua', 'Blue', 'Purple', 'Magenta' }) do t['SaturationAdjustment' .. c] = 0 end; return t end)())
local function plainTarget(photo)
	local cur = currentSettings(photo)
	local t = {}
	for k, v in pairs(PLAIN_BASE) do t[k] = v end
	for _, ext in pairs(EXT_KEY) do
		if cur and cur[ext] ~= nil then t[ext] = LINEAR end
	end
	if cur and cur.CameraProfile == OWN_PROFILE then t.CameraProfile = 'Adobe Standard' end      -- (our straight profile is made for negatives only)
	return t
end

-- the curves just written must also go into the second copy, when the photo has one
local function withExtended(photo, settings)
	local cur = currentSettings(photo)
	if not cur then return settings end
	local t = copyOf(settings)
	for legacy, ext in pairs(EXT_KEY) do
		if cur[ext] ~= nil and settings[legacy] ~= nil then t[ext] = settings[legacy] end
	end
	return t
end
local function curveKeysLeft(left)
	local out = {}
	for _, k in ipairs(left or {}) do if string.find(k, '^ToneCurve') or string.find(k, '^ExtendedToneCurve') then out[#out + 1] = k end end
	return out
end

local function toNumbers(text)
	local out = {}
	for _, v in ipairs(split(text, ',')) do out[#out + 1] = tonumber(v) end
	return out
end

---------------------------------------------------------------- analysis render (small, wide gamut, 16 bit)
local function renderSmall(photo, tag, opts)
	opts = opts or {}
	local dir = LrPathUtils.child(workDir(), 'r_' .. tostring(photo.localIdentifier) .. tag)
	LrFileUtils.createAllDirectories(dir)
	for p in LrFileUtils.files(dir) do LrFileUtils.delete(p) end
	local settings = {
		LR_exportServiceProvider = 'com.adobe.ag.export.file',
		LR_export_destinationType = 'specificFolder',
		LR_export_destinationPathPrefix = dir,
		LR_export_useSubfolder = false,
		LR_collisionHandling = 'overwrite',
		LR_reimportExportedPhoto = false,
		LR_format = opts.jpeg and 'JPEG' or 'TIFF',
		LR_size_doConstrain = true, LR_size_doNotEnlarge = true, LR_size_resizeType = 'longEdge', LR_size_units = 'pixels',
		LR_size_maxHeight = opts.px or ANALYSIS_PX, LR_size_maxWidth = opts.px or ANALYSIS_PX,
		LR_outputSharpeningOn = false,
		LR_minimizeEmbeddedMetadata = true,
		LR_extensionCase = 'lowercase',
	}
	if opts.jpeg then
		settings.LR_jpeg_quality = 0.85
		settings.LR_export_colorSpace = 'sRGB'
	else
		settings.LR_tiff_compressionMethod = 'compressionMethod_None'
		settings.LR_export_colorSpace = 'ProPhotoRGB'
		settings.LR_export_bitDepth = 16
	end
	local okS, session = LrTasks.pcall(LrExportSession, { photosToExport = { photo }, exportSettings = settings })
	if not okS then return nil, '내보내기 세션을 만들지 못했습니다: ' .. tostring(session) end
	local ok, err = LrTasks.pcall(function() session:doExportOnCurrentTask() end)
	if not ok then return nil, '임시 렌더링에 실패했습니다: ' .. tostring(err) end
	for p in LrFileUtils.files(dir) do
		if string.find(string.lower(p), opts.jpeg and '%.jpe?g$' or '%.tiff?$') then return p end
	end
	return nil, '임시 렌더링 파일을 찾지 못했습니다 (' .. dir .. ')'
end

---------------------------------------------------------------- our own camera profile (see neg_convert.py, "own camera profile")
-- The usual profiles press the dark end of a negative - the highlights of the scene - to 0, blue first. Ours is a straight line. It is a small file
-- in the folder where Lightroom looks for the user's own camera profiles; Lightroom reads that folder when it starts.
local function hasOwnProfile(cur) return type(cur) == 'table' and cur.CameraProfile == OWN_PROFILE and lookName(cur.Look) == '' end
local function setProfile(catalog, photo, name)
	local cur = currentSettings(photo)
	local function there() return type(cur) == 'table' and cur.CameraProfile == name and lookName(cur.Look) == '' end
	if there() then return true end
	for try, empty in ipairs({ { Name = '' }, {} }) do                  -- two ways to say "no creative profile"; what Lightroom took is read back
		local s = { CameraProfile = name }
		if cur == nil or lookName(cur.Look) ~= '' then s.Look = empty end
		local ok, note = applySettings(catalog, photo, s, '네거티브 변환: 카메라 프로필')
		for _ = 1, 3 do
			LrTasks.sleep(0.3)
			cur = currentSettings(photo)
			if there() then return true end
		end
		log('camera profile not taken (try ' .. try .. '): ' .. tostring(ok) .. ' ' .. tostring(note) .. ' / now ' .. tostring(cur and cur.CameraProfile) .. ' / ' .. lookName(cur and cur.Look))
	end
	return false
end
local function formatOf(photo)
	local ok, format = LrTasks.pcall(function() return photo:getRawMetadata('fileFormat') end)
	return ok and format or nil
end
-- the file of a DNG photo: it carries the colour matrices of its camera
local function dngOf(photo)
	if formatOf(photo) ~= 'DNG' then return nil end
	local ok, p = LrTasks.pcall(function() return photo:getRawMetadata('path') end)
	return ok and p and LrFileUtils.exists(p) and p or nil
end
local function cameraOf(photo)
	local ok, m = LrTasks.pcall(function() return photo:getFormattedMetadata('cameraModel') end)
	m = ok and trim(m) or ''
	return m ~= '' and m or nil
end
-- The folder for our profiles; nil when it cannot be found. They are made for all cameras at once (a note lies beside them then): which profile
-- belongs to a photo is Lightroom's business, the name a photo gives for its camera is often another one than the name in the profile.
local ALL_PROFILES = 'NegConvert cameras.txt'
local function profileDir()
	local base
	if WIN_ENV then
		local ok, app = pcall(os.getenv, 'APPDATA')
		if ok and app and isAscii(app) then base = LrPathUtils.child(app, 'Adobe') end
		if not base then
			local okP, p = pcall(LrPathUtils.getStandardFilePath, 'appData')
			base = okP and p and string.match(p, '^(.*[\\/]Adobe)[\\/]')
		end
	else
		local okP, home = pcall(LrPathUtils.getStandardFilePath, 'home')
		base = okP and home and (home .. '/Library/Application Support/Adobe')
	end
	if not base or not LrFileUtils.exists(base) then return nil end
	return LrPathUtils.child(LrPathUtils.child(LrPathUtils.child(base, 'CameraRaw'), 'CameraProfiles'), 'NegConvert')
end
local function profileInstalled(camera)
	local dir = profileDir()
	if not dir then return false end
	return LrFileUtils.exists(LrPathUtils.child(dir, ALL_PROFILES)) and true                      -- (an older installation: a single file for this camera)
		or (camera and LrFileUtils.exists(LrPathUtils.child(dir, (string.gsub(camera, '[^%w%-_ ]', '_')) .. ' ' .. OWN_PROFILE .. '.dcp'))) and true or false
end

---------------------------------------------------------------- engine
local engineLocked = false

local function runEngineNow(lines, pythonField)
	local dir = workDir()
	local python, tried = pythonCommand(pythonField)
	if not python then
		return nil, 'Python 을 찾지 못했습니다 (시도: ' .. table.concat(tried, ', ') .. '). 패널 도움말 탭의 "Python 명령" 칸에 python.exe 전체 경로를 적어 주세요 (numpy · OpenCV 필요).'
	end
	local engine, err = engineFile(dir)
	if not engine then return nil, err end
	local cache = LrPathUtils.child(dir, 'cache')
	LrFileUtils.createAllDirectories(cache)
	local jobPath = LrPathUtils.child(dir, 'lrjob_' .. TOKEN .. '.txt')
	local logPath = LrPathUtils.child(dir, 'lrlog_' .. TOKEN .. '.txt')
	local resultPath = LrPathUtils.child(dir, 'lrresult_' .. TOKEN .. '.txt')
	LrFileUtils.delete(resultPath)
	LrFileUtils.delete(logPath)
	local all = {}
	for _, l in ipairs(lines) do all[#all + 1] = l end
	all[#all + 1] = 'result=' .. resultPath
	all[#all + 1] = 'cachedir=' .. cache
	local okw, werr = writeFile(jobPath, table.concat(all, '\n') .. '\n')
	if not okw then return nil, '작업 파일을 쓰지 못했습니다: ' .. tostring(werr) end
	local code = shell(python .. ' ' .. quote(engine) .. ' --job ' .. quote(jobPath) .. ' > ' .. quote(logPath) .. ' 2>&1')
	local text = readFile(resultPath)
	if not text then
		local lg = readFile(logPath) or '(로그 없음)'
		return nil, '변환 엔진이 실패했습니다 (종료 코드 ' .. tostring(code) .. '):\n' .. string.sub(lg, math.max(1, #lg - 900)) .. '\n로그: ' .. logPath
	end
	local rows = {}
	for line in string.gmatch(text, '[^\r\n]+') do rows[#rows + 1] = split(line, '\t') end
	return rows
end

-- For the previews one engine stays running (neg_convert.py --serve): starting Python for every slider move takes far longer than the calculation.
-- It gets its jobs as files in its own folder and ends with the panel. When it does not start, every preview is a run of its own, as before.
local live = { state = 'off', n = 0, starts = 0, dir = nil }          -- off, starting, on; no = not possible here
local function windowless(python)                                     -- the same Python without a console window
	if not WIN_ENV then return python end
	if python == 'py -3' then return 'pyw -3' end
	if python == 'python' then return 'pythonw' end
	local exe = string.match(python, '^"(.+)"$')
	if exe and string.lower(LrPathUtils.leafName(exe)) == 'python.exe' then
		exe = LrPathUtils.child(LrPathUtils.parent(exe), 'pythonw.exe')
		if LrFileUtils.exists(exe) then return quote(exe) end
	end
	return nil
end
local function liveFile(name) return LrPathUtils.child(live.dir, name) end
local function liveReady() return live.dir ~= nil and LrFileUtils.exists(liveFile('ready')) ~= false end
local function stopLive()
	if live.dir then writeFile(liveFile('quit'), '1') end              -- (it tidies its folder up and ends)
	if live.n > 0 then log('previews made by the running engine: ' .. live.n) end
	live.state, live.n, live.starts, live.dir = 'off', 0, 0, nil
end
local function startLive(pythonField)                                  -- takes a second or two; until then every preview is a run of its own
	if live.state == 'no' or live.state == 'starting' or (live.state == 'on' and liveReady()) then return end
	live.state = 'starting'
	local python = pythonCommand(pythonField)
	local exe = python and windowless(python)
	if exe and WIN_ENV and not string.find(exe, '"', 1, true) and shell('where ' .. split(exe, ' ')[1] .. ' > nul 2>&1') ~= 0 then exe = nil end
	live.starts = live.starts + 1
	if not exe or live.starts > 5 then
		live.state = 'no'
		log('no running engine for the previews: ' .. tostring(python) .. ', start ' .. live.starts)
		return
	end
	local dir = LrPathUtils.child(workDir(), 'live_' .. TOKEN .. '_' .. live.starts)
	live.dir = dir
	LrFileUtils.createAllDirectories(dir)
	LrFileUtils.copy(LrPathUtils.child(_PLUGIN.path, 'neg_convert.py'), liveFile('engine.py'))          -- its own copy, see engineFile
	local cmd = exe .. ' ' .. quote(liveFile('engine.py')) .. ' --serve ' .. quote(dir)
	if WIN_ENV then cmd = 'start "" ' .. cmd else cmd = cmd .. ' > /dev/null 2>&1 &' end
	LrTasks.startAsyncTask(function() shell(cmd) end)
	for _ = 1, 400 do
		LrTasks.sleep(0.05)
		if live.dir ~= dir then return end                                  -- the panel was closed meanwhile
		if liveReady() then live.state = 'on'; return end
	end
	writeFile(liveFile('quit'), '1')
	live.state = 'no'
	log('the engine for the previews did not start: one run per preview')
end
local function runLive(lines, pythonField)
	if live.state == 'on' and not liveReady() then                        -- (it ends by itself after a long pause: start another one)
		live.state = 'off'
		LrTasks.startAsyncTask(function() startLive(pythonField) end)
	end
	if live.state ~= 'on' then return nil end
	live.n = live.n + 1
	local result = liveFile(live.n .. '.txt')
	local all = {}
	for _, l in ipairs(lines) do all[#all + 1] = l end
	all[#all + 1] = 'result=' .. result
	all[#all + 1] = 'cachedir=' .. LrPathUtils.child(workDir(), 'cache')
	all[#all + 1] = 'end=1'
	if not writeFile(liveFile(live.n .. '.job'), table.concat(all, '\n') .. '\n') then return nil end
	local t0 = os.time()
	while os.time() - t0 < 12 do
		LrTasks.sleep(0.015)
		local text = readFile(result)
		if text then
			LrFileUtils.delete(result)
			local rows = {}
			for line in string.gmatch(text, '[^\r\n]+') do rows[#rows + 1] = split(line, '\t') end
			return rows
		end
	end
	writeFile(liveFile('quit'), '1')
	live.state = 'no'
	log('the running engine did not answer: one run per preview')
	return nil
end

-- one engine run at a time (preview tasks and the conversion flow share the job files)
local function runEngine(lines, pythonField)
	while engineLocked do LrTasks.sleep(0.02) end
	engineLocked = true
	local rows, err
	local ok, e1 = LrTasks.pcall(function()
		if lines[1] == 'mode=refit' or lines[1] == 'mode=view' or lines[1] == 'mode=looks' then rows = runLive(lines, pythonField) end
		if not rows then rows, err = runEngineNow(lines, pythonField) end
	end)
	engineLocked = false
	if not ok then return nil, shortErr(e1) end
	return rows, err
end

-- make the profiles for all cameras and put them where Lightroom looks for them (the engine writes into our work folder, the copying is done here:
-- some kinds of Python may not write into that folder). dng: a photo whose own camera is to be covered, too.
-- returns the number of new files or nil, reason
local function installProfiles(pythonField, dng, tell)
	local dir = profileDir()
	if not dir then return nil, 'Adobe 설정 폴더를 찾지 못했습니다' end
	local tmp = LrPathUtils.child(workDir(), 'profiles_' .. TOKEN)
	local function tidy()
		if not LrFileUtils.exists(tmp) then return end
		local old = {}
		for p in LrFileUtils.files(tmp) do old[#old + 1] = p end
		for _, p in ipairs(old) do LrFileUtils.delete(p) end
		LrFileUtils.delete(tmp)
	end
	tidy()
	local rows, err = runEngine({ 'mode=profiles', 'item=' .. tmp .. '\t' .. dir .. '\t' .. (dng or '') }, pythonField)
	local row = rows and rows[1]
	if not (row and row[2] == 'ok') then tidy(); return nil, tostring((row and row[3]) or err) end
	LrFileUtils.createAllDirectories(dir)
	local list, bad = {}, nil
	if (tonumber(row[4]) or 0) > 0 then for p in LrFileUtils.files(tmp) do list[#list + 1] = p end end
	for i, p in ipairs(list) do
		local to = LrPathUtils.child(dir, LrPathUtils.leafName(p))
		if LrFileUtils.exists(to) then LrFileUtils.delete(to) end
		LrFileUtils.copy(p, to)
		if not LrFileUtils.exists(to) then bad = to; break end
		if i % 50 == 0 then
			if tell then tell(i, #list) end
			LrTasks.yield()
		end
	end
	if bad then tidy(); return nil, '파일을 복사하지 못했습니다: ' .. bad end
	-- (the note is written into the work folder and copied, too: the name of the user's folder may hold letters that io.open cannot handle)
	LrFileUtils.createAllDirectories(tmp)
	local note, noteTo = LrPathUtils.child(tmp, ALL_PROFILES), LrPathUtils.child(dir, ALL_PROFILES)
	writeFile(note, 'NegConvert Linear: camera profiles made by the NegConvert plug-in for Lightroom Classic on this computer.\r\n'
		.. 'Cameras: ' .. tostring(row[5]) .. '\r\nPhotos converted with the plug-in use them: do not delete this folder as long as you need those photos.\r\n')
	if LrFileUtils.exists(noteTo) then LrFileUtils.delete(noteTo) end
	LrFileUtils.copy(note, noteTo)
	tidy()
	log('camera profiles installed: ' .. #list .. ' new, ' .. tostring(row[5]) .. ' cameras: ' .. dir)
	return #list
end

local function lookLines(p, axis, kind)
	local function flag(v) return v and '1' or '0' end
	return {
		'gamma=' .. num(p.gamma), 'scurve=' .. num(p.scurve), 'hilite=' .. num(p.hilite), 'exposure=' .. num(p.exposure),
		'blue=' .. num(p.blue), 'tint=' .. num(p.tint), 'autoexp=' .. flag(p.autoExp),
		'bright=' .. num(p.bright), 'lights=' .. num(p.lights), 'darks=' .. num(p.darks), 'whites=' .. num(p.whites),
		'blacks=' .. num(p.blacks), 'fade=' .. num(p.fade), 'softhi=' .. flag(p.softHi), 'softlo=' .. flag(p.softLo),
		'wclip=' .. num(p.wclip), 'bclip=' .. num(p.bclip),
		'mdr=' .. num(p.mdR), 'mdg=' .. num(p.mdG), 'mdb=' .. num(p.mdB),
		'hir=' .. num(p.hiR), 'hig=' .. num(p.hiG), 'hib=' .. num(p.hiB), 'hirange=' .. num(p.hiRange),
		'shr=' .. num(p.shR), 'shg=' .. num(p.shG), 'shb=' .. num(p.shB), 'shrange=' .. num(p.shRange),
		'border=' .. num(p.border),
		'axis=' .. axis, 'kind=' .. (kind or 'cubic'),
	}
end

-- engine row (fit / refit) -> develop settings   (p.sat is already the effective saturation: colour model x pre-saturation x slider)
-- The basic-panel Saturation / Vibrance act BEFORE the tone curve, i.e. on the orange negative: a boost there shifts the neutral axis and
-- the picture turns blue. The HSL saturation sliders come after the curve, so the saturation goes there (the same value on all 8 colours).
local HSL_COLORS = { 'Red', 'Orange', 'Yellow', 'Green', 'Aqua', 'Blue', 'Purple', 'Magenta' }
local function curveSettings(row, p, plain)
	local sat = math.floor(((tonumber(p.sat) or 1) - 1) * 100 + 0.5)
	if plain or p.noSat then sat = 0 end                 -- plain: the curve check must see the curves only
	if sat > 100 then sat = 100 elseif sat < -100 then sat = -100 end
	local t = {
		ToneCurveName2012 = 'Custom',
		ToneCurvePV2012 = LINEAR,
		ToneCurvePV2012Red = toNumbers(row[5]), ToneCurvePV2012Green = toNumbers(row[6]), ToneCurvePV2012Blue = toNumbers(row[7]),
		Saturation = 0,
	}
	for _, c in ipairs(HSL_COLORS) do t['SaturationAdjustment' .. c] = sat end
	return t
end

local function cropSettings(row)
	local c = toNumbers(row[4])
	if #c ~= 4 then return nil end
	return { CropLeft = c[1], CropTop = c[2], CropRight = c[3], CropBottom = c[4], CropAngle = 0, HasCrop = true }
end

-- the detail sliders -> Lightroom develop settings (whole numbers, as Lightroom's own sliders)
local function detailSettings(d)
	local function r(x) return math.floor((tonumber(x) or 0) + 0.5) end
	return {
		Sharpness = r(d.sharp), SharpenRadius = math.floor((tonumber(d.radius) or 1) * 10 + 0.5) / 10,
		LuminanceSmoothing = r(d.nrLum), ColorNoiseReduction = r(d.nrColor),
		GrainAmount = r(d.grain), Clarity2012 = r(d.clarity), Texture = r(d.texture),
	}
end

-- what the engine's result depends on (so a preview made for the same values is reused when [확인] is pressed)
local function lookKey(p)
	local parts = {}
	for _, k in ipairs(LOOK_KEYS) do
		local v = p[k]
		if type(v) == 'boolean' then parts[#parts + 1] = v and '1' or '0'
		elseif type(v) == 'string' then parts[#parts + 1] = v
		else parts[#parts + 1] = num(v) end
	end
	return table.concat(parts, '|')
end

local function roundTo(x, step) return math.floor(x / step + 0.5) * step end

---------------------------------------------------------------- the panel
-- colour models (Convert tab). The engine's tone curve is the base of all of them: see neg_convert.py, "levels, neutral axis and
-- tone curve". Frontier and Noritsu are a tendency, not a copy of the scanners.
-- A model multiplies the saturation / adds to the highlights, gamma and S-curve on top of the Edit sliders, which therefore stay where they are.
local COLOR_MODELS = {
	{ key = 'basic', name = '기본 (권장)', sat = 1.08, hilite = 0.0,
	  note = '기본값입니다. 손대지 않아도 바로 쓸 수 있는 밝기 · 대비 · 색을 목표로 합니다.' },
	{ key = 'noritsu', name = '노리츠 (HS-1800)', sat = 1.10, hilite = 0.0, dgamma = -0.05, dscurve = 0.04,
	  note = '기본보다 대비와 채도를 조금 더 올립니다.' },
	{ key = 'frontier', name = '프론티어 (후지 SP-3000)', sat = 1.08, hilite = -0.03,
	  note = '기본과 같은 채도에 밝은 부분만 아주 살짝 누릅니다(−0.03).' },
}
local MODEL_BY_KEY = {}
for _, m in ipairs(COLOR_MODELS) do MODEL_BY_KEY[m.key] = m end
-- "pre-saturation" 1..5: the base saturation level before the model and the sliders (3 = unchanged)
local PRESAT = { 0.80, 0.90, 1.00, 1.10, 1.20 }

-- slider rows: label, key, range, step of the < > buttons, number format (%d = whole numbers)
local S_MAIN = {                                                     -- what is changed for nearly every photo
	{ label = '노출',          key = 'exposure', min = -2,   max = 2,   step = 0.1,  fmt = '%+.2f' },
	{ label = '밝기',          key = 'bright',   min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '대비 (감마)',    key = 'gamma',    min = 0.5,  max = 1.3, step = 0.02, fmt = '%.2f' },
	{ label = '채도',          key = 'sat',      min = 0,    max = 2,   step = 0.05, fmt = '%.2f' },
	{ label = '노랑 ↔ 파랑',   key = 'blue',     min = -1.5, max = 1.5, step = 0.05, fmt = '%+.2f' },
	{ label = '마젠타 ↔ 초록', key = 'tint',     min = -1,   max = 1,   step = 0.05, fmt = '%+.2f' },
}
local S_TONE = {
	{ label = 'S자 커브',    key = 'scurve',   min = 0,    max = 0.5, step = 0.02, fmt = '%.2f' },
	{ label = '라이트',      key = 'lights',   min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '다크',        key = 'darks',    min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '화이트',      key = 'whites',   min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '블랙',        key = 'blacks',   min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '페이드',      key = 'fade',     min = -100, max = 100, step = 5,    fmt = '%+d' },
	{ label = '밝은 부분',   key = 'hilite',   min = -0.25, max = 0.25, step = 0.01, fmt = '%+.2f' },
}
local S_CLIP = {
	{ label = '화이트 클립 %', key = 'wclip', min = -0.3, max = 3, step = 0.1, fmt = '%+.1f' },
	{ label = '블랙 클립 %',   key = 'bclip', min = -0.5, max = 3, step = 0.1, fmt = '%+.1f' },
}
local function balanceRows(prefix, withRange)
	local rows = {
		{ label = '시안 ↔ 빨강',   key = prefix .. 'R', min = -100, max = 100, step = 5, fmt = '%+d' },
		{ label = '마젠타 ↔ 초록', key = prefix .. 'G', min = -100, max = 100, step = 5, fmt = '%+d' },
		{ label = '노랑 ↔ 파랑',   key = prefix .. 'B', min = -100, max = 100, step = 5, fmt = '%+d' },
	}
	if withRange then rows[#rows + 1] = { label = '범위', key = prefix .. 'Range', min = 0, max = 10, step = 1, fmt = '%d' } end
	return rows
end
local S_BORDER = { label = '자르기 여백 %', key = 'border', min = 0, max = 5, step = 0.1, fmt = '%.1f', always = true }
local S_DETAIL = {
	{ label = '선명도',         key = 'sharp',   min = 0,    max = 100, step = 5,   fmt = '%d' },
	{ label = '선명도 반경',    key = 'radius',  min = 0.5,  max = 2.5, step = 0.1, fmt = '%.1f' },
	{ label = '노이즈 감소',    key = 'nrLum',   min = 0,    max = 100, step = 5,   fmt = '%d' },
	{ label = '색 노이즈 감소', key = 'nrColor', min = 0,    max = 100, step = 5,   fmt = '%d' },
	{ label = '입자 (그레인)',  key = 'grain',   min = 0,    max = 100, step = 5,   fmt = '%d' },
	{ label = '명료도',         key = 'clarity', min = -100, max = 100, step = 5,   fmt = '%+d' },
	{ label = '질감',           key = 'texture', min = -100, max = 100, step = 5,   fmt = '%+d' },
}
local S_AMOUNT = { label = '강도 %', key = 'amount', min = 0, max = 150, step = 10, fmt = '%d' }
-- the limits of every slider (a preset at more than full strength must not run past them)
local LIMITS = {}
for _, list in ipairs({ S_MAIN, S_TONE, S_CLIP, S_DETAIL, balanceRows('md', true), balanceRows('hi', true), balanceRows('sh', true) }) do
	for _, r in ipairs(list) do LIMITS[r.key] = { r.min, r.max, string.find(r.fmt, 'd', 1, true) and 1 or 100 } end
end
local function within(key, v)
	local l = LIMITS[key]
	if not l then return v end
	return math.floor(math.max(l[1], math.min(l[2], v)) * l[3] + 0.5) / l[3]          -- (whole numbers, or exactly two decimals)
end
-- Edit presets (a preset sets every Edit / Detail value; what it does not list goes back to the standard value.
-- Exposure, yellow-blue, magenta-green and the clip values belong to the photo: no preset here touches them, so one can go through the presets
-- without losing what was corrected before). `short`: the name under the small picture; `line`: a new group starts in the list.
local PRESETS = {
	{ key = 'standard', name = '표준 (보정 없음)', short = '표준', values = {},
	  note = '기본값입니다. 스캐너 색감은 Convert 탭의 컬러 모델에서 고릅니다.' },
	{ key = 'warm', name = '따뜻하게', values = { mdB = -40, hiB = -15, mdR = 6 },
	  note = '중간톤과 밝은 곳을 노랑 쪽으로 조금 옮깁니다.' },
	{ key = 'cool', name = '차갑게', values = { mdB = 40, hiB = 10, mdR = -6 },
	  note = '중간톤과 밝은 곳을 파랑 쪽으로 조금 옮깁니다.' },
	{ key = 'vivid', name = '선명하게 (진한 색 · 또렷)', short = '선명하게', values = { gamma = 0.78, scurve = 0.20, sat = 1.20, sharp = 45, clarity = 15 },
	  note = '대비와 채도를 올리고 선명도 45 · 명료도 +15 를 함께 넣습니다.' },
	{ key = 'soft', name = '부드럽게 (잔잔한 색)', short = '부드럽게', values = { gamma = 0.95, scurve = 0.06, sat = 0.88, sharp = 15, clarity = -10 },
	  note = '대비와 채도를 낮추고 선명도 15 · 명료도 −10 을 함께 넣습니다.' },
	{ key = 'portrait', line = true, name = '인물 (밝고 부드러운 피부)', short = '인물',
	  values = { gamma = 0.95, scurve = 0.08, bright = 14, sat = 0.90, mdR = 14, mdB = -12, shR = 8, softHi = true, sharp = 20, clarity = -10, texture = -8 },
	  note = '조금 밝고 따뜻하게, 대비와 질감을 낮춰 피부를 부드럽게 합니다.' },
	{ key = 'pastel', name = '파스텔 (밝고 연한 색)', short = '파스텔',
	  values = { gamma = 1.10, scurve = 0.0, bright = 32, sat = 0.72, fade = 25, mdR = 8, mdB = 16, shB = 12, softHi = true, sharp = 20, clarity = -12 },
	  note = '밝기를 올리고 색과 대비를 연하게 풉니다.' },
	{ key = 'travel', name = '여행 (맑고 산뜻하게)', short = '여행',
	  values = { gamma = 0.82, scurve = 0.14, bright = 12, sat = 1.22, mdB = 20, mdR = -12, hiB = 12, clarity = 8 },
	  note = '하늘이 맑게 보이도록 밝고 시원하게 합니다.' },
	{ key = 'nature', name = '풍경 (깊고 진한 색)', short = '풍경',
	  values = { gamma = 0.74, scurve = 0.20, sat = 1.35, darks = -20, mdG = 6, sharp = 45, clarity = 15, texture = 10 },
	  note = '대비와 채도를 크게 올려 하늘과 나무를 진하게 합니다.' },
	{ key = 'golden', name = '골든아워 (노을빛)', short = '골든아워',
	  values = { gamma = 0.88, scurve = 0.12, sat = 1.10, mdR = 30, mdB = -60, hiR = 15, hiB = -60, shR = -8, shB = 8, softHi = true },
	  note = '해 질 무렵처럼 전체를 주황빛으로 물들입니다.' },
	{ key = 'cinema', line = true, name = '시네마 (청록 · 주황)', short = '시네마',
	  values = { gamma = 0.80, scurve = 0.20, sat = 0.92, shR = -50, shG = 3, shB = 28, shRange = 8, hiR = 35, hiB = -65, hiRange = 8, mdR = 12, mdB = -15, fade = 12, grain = 10 },
	  note = '어두운 곳은 청록, 밝은 곳은 주황으로 나눕니다.' },
	{ key = 'night', name = '푸른 밤', values = { gamma = 0.80, scurve = 0.16, bright = -22, sat = 0.72, mdB = 55, mdR = -40, shB = 42, shR = -25, hiB = 15, hiR = -15, fade = 12, grain = 20 },
	  note = '조금 어둡고 푸르게, 색은 차분하게 합니다.' },
	{ key = 'city', name = '도시 (차분한 무채색)', short = '도시', values = { gamma = 0.82, scurve = 0.22, sat = 0.48, fade = 32, mdB = 12, shB = 22, shG = 10, clarity = 15, grain = 10 },
	  note = '채도를 절반으로 줄이고 검정을 띄워 매트하게 합니다.' },
	{ key = 'cross', name = '크로스 프로세스', short = '크로스',
	  values = { gamma = 0.80, scurve = 0.28, sat = 1.15, mdG = 8, hiG = 30, hiB = -95, hiRange = 8, shB = 55, shR = -18, shG = -10, grain = 15 },
	  note = '다른 약품으로 현상한 듯 밝은 곳은 황록, 어두운 곳은 파랑으로 갈라집니다.' },
	{ key = 'retro', line = true, name = '빈티지 (70년대 인화지)', short = '빈티지',
	  values = { gamma = 1.0, scurve = 0.05, sat = 0.74, hilite = -0.04, fade = 50, mdR = 25, mdB = -42, hiB = -85, shR = 45, shB = 15, grain = 30, clarity = -8 },
	  note = '누렇게 바랜 인화지처럼 검정이 붉게 뜨고 흰색이 노래집니다.' },
	{ key = 'faded', name = '빛바랜 필름', short = '빛바랜', values = { gamma = 1.0, scurve = 0.0, sat = 0.80, hilite = -0.06, fade = 25, grain = 25 },
	  note = '대비를 풀고 채도를 낮추며 검정을 살짝 띄우고(페이드 25) 입자 25 를 넣습니다.' },
	{ key = 'mono', line = true, name = '흑백', values = { gamma = 0.84, scurve = 0.16, sat = 0.0, clarity = 10, grain = 15 },
	  note = '채도를 0 으로 합니다. Convert 탭의 "채도를 라이트룸에 적용하지 않기" 를 켜 두면 흑백이 되지 않습니다.' },
	{ key = 'monohard', name = '흑백 (강한 대비 · 거친 입자)', short = '강한 흑백', values = { gamma = 0.70, scurve = 0.32, sat = 0.0, blacks = -15, sharp = 40, clarity = 25, grain = 40 },
	  note = '대비를 크게 올린 흑백에 입자 40 을 넣습니다.' },
}
local PRESET_BY_KEY = {}
for _, p in ipairs(PRESETS) do PRESET_BY_KEY[p.key] = p end

-- tone profiles. Picking one sets only the tone-shape sliders.
local TONE_SET = { 'gamma', 'scurve', 'bright', 'lights', 'darks', 'whites', 'blacks', 'fade', 'softHi', 'softLo' }
local PROFILES = {
	{ key = 'standard', name = '표준', values = {} },
	{ key = 'soft', name = '소프트 (부드러운 대비)', values = { gamma = 0.95, scurve = 0.06 } },
	{ key = 'hard', name = '하드 (강한 대비)', values = { gamma = 0.75, scurve = 0.22 } },
	{ key = 'hi_hard', name = '밝은 부분 하드', values = { lights = -25, whites = 20 } },
	{ key = 'hi_soft', name = '밝은 부분 소프트', values = { lights = 25, whites = -20, softHi = true } },
	{ key = 'sh_hard', name = '어두운 부분 하드', values = { darks = 25, blacks = -20 } },
	{ key = 'sh_soft', name = '어두운 부분 소프트', values = { darks = -25, blacks = 20, softLo = true } },
	{ key = 'flat', name = '플랫 (보정 여지 넉넉하게)', values = { gamma = 1.05, scurve = 0.0, fade = 12, softHi = true } },
	{ key = 'linear', name = '리니어 (대비를 뺀 밋밋한 톤)', values = { gamma = 1.0, scurve = 0.0 } },
}
local PROFILE_BY_KEY = {}
for _, p in ipairs(PROFILES) do PROFILE_BY_KEY[p.key] = p end

local function defaultFor(k)
	if DETAIL_DEFAULTS[k] ~= nil then return DETAIL_DEFAULTS[k] end
	return LOOK_DEFAULTS[k]
end
local function presetValues(values)
	local v = {}
	for _, k in ipairs(VALUE_KEYS) do
		if values[k] ~= nil then v[k] = values[k]
		elseif not PHOTO_KEYS[k] then v[k] = defaultFor(k) end
	end
	return v
end
local function profileValues(values)
	local v = {}
	for _, k in ipairs(TONE_SET) do if values[k] ~= nil then v[k] = values[k] else v[k] = LOOK_DEFAULTS[k] end end
	return v
end
-- the panel function refers to many file-level values; Lua 5.1 allows a function at most 60 upvalues, so they are reached through this one table
local C = {
	VERSION = VERSION_TEXT,
	DUST = Dust,
	previewSize = previewSize, bigSize = bigSize, startLive = startLive, stopLive = stopLive, live = live, balanceRows = balanceRows,
	LOOK_DEFAULTS = LOOK_DEFAULTS,
	DETAIL_DEFAULTS = DETAIL_DEFAULTS,
	OPTION_DEFAULTS = OPTION_DEFAULTS,
	LOOK_KEYS = LOOK_KEYS,
	MODEL_BY_KEY = MODEL_BY_KEY,
	PRESAT = PRESAT,
	DETAIL_KEYS = DETAIL_KEYS,
	VALUE_KEYS = VALUE_KEYS,
	CONVERT_KEYS = CONVERT_KEYS,
	PHOTO_KEYS = PHOTO_KEYS,
	PRESET_BY_KEY = PRESET_BY_KEY,
	PRESETS = PRESETS,
	S_AMOUNT = S_AMOUNT, within = within,
	PROFILE_BY_KEY = PROFILE_BY_KEY,
	PROFILES = PROFILES,
	COLOR_MODELS = COLOR_MODELS,
	NEUTRAL = NEUTRAL,
	NO_CROP = NO_CROP,
	ALL_NEUTRAL = ALL_NEUTRAL,
	EXT_NEUTRAL = EXT_NEUTRAL,
	TOKEN = TOKEN,
	PREVIEW_SIZES = PREVIEW_SIZES,
	FILM_WB_START = FILM_WB_START, FILM_WB_START_STRAIGHT = FILM_WB_START_STRAIGHT, profileOf = profileOf,
	OWN_PROFILE = OWN_PROFILE, setProfile = setProfile, hasOwnProfile = hasOwnProfile, cameraOf = cameraOf, formatOf = formatOf, dngOf = dngOf, profileInstalled = profileInstalled, installProfiles = installProfiles,
	S_BORDER = S_BORDER,
	S_MAIN = S_MAIN,
	S_TONE = S_TONE,
	S_CLIP = S_CLIP,
	S_DETAIL = S_DETAIL,
}

local function showPanel()
	local catalog = LrApplication.activeCatalog()
	local prefs = LrPrefs.prefsForPlugin()
	local f = LrView.osFactory()
	local PLACEHOLDER = LrPathUtils.child(_PLUGIN.path, 'placeholder.png')
	log('--- panel opened, version ' .. C.VERSION)

	LrFunctionContext.callWithContext('NegConvertPanel', function(context)
		local props = LrBinding.makePropertyTable(context)
		if prefs.lookGen ~= 6 then                 -- once after an update from an old version: 'basic' is the new standard look (it was 'noritsu')
			if prefs.panel_model == 'noritsu' then prefs.panel_model = nil end
			prefs.lookGen = 6
		end
		for k, v in pairs(C.LOOK_DEFAULTS) do props[k] = v end
		for k, v in pairs(C.DETAIL_DEFAULTS) do props[k] = v end
		for k, v in pairs(C.OPTION_DEFAULTS) do
			local saved = prefs['panel_' .. k]
			if saved == nil then saved = v end
			props[k] = saved
		end
		props.status = '변환할 사진(들)을 선택하고 [변환 시작] 을 누르세요.\n사진마다 미리보기를 보며 조정한 뒤 [확인] 을 누르면 그 사진에 적용되고 다음 사진으로 넘어갑니다.'
		props.title = ''
		props.sizeNote = ''
		props.previewPath = PLACEHOLDER
		props.reviewing = false
		props.idle = true
		props.checking = false
		props.canView = false                       -- turning / enlarging the preview is possible (while reviewing or checking the result)
		props.canUndo, props.canRedo = false, false

		local state = { axis = 'srgb', kind = 'cubic', calibrated = false, backups = {}, busy = false, closed = false,
			current = nil, baseline = nil, decision = nil, dirty = false, worker = false, imgN = 0, lastRow = nil, lastKey = nil, lastId = nil,
			previews = {}, silent = false, cells = {}, thumbs = {}, thumbsDone = {}, thumbFiles = {}, thumbN = 0, before = {}, firstRun = {}, looks = {}, profileOk = {}, profileWhy = {},
			size = C.previewSize(props.previewSize), upright = false, steps = {}, at = 0 }
		local function say(msg) if state.closed then return end; props.status = msg; log('status: ' .. msg) end

		-- develop settings from before the first conversion are kept (also across restarts of Lightroom)
		local catKey = tostring(catalog:getPath() or 'catalog')
		local function loadBackups()
			local ok, saved = pcall(function() return prefs.backups end)
			if ok and type(saved) == 'table' and type(saved[catKey]) == 'table' then
				for id, b in pairs(saved[catKey]) do
					if type(b) == 'table' and b.ver == 2 and type(b.all) == 'table' then state.backups[id] = b
					elseif type(b) == 'table' then state.backups[id] = { ver = 2, all = b, partial = true } end      -- made by an older version: only some settings
				end
			end
		end
		local function saveBackups()
			pcall(function()
				local all = {}
				local old = prefs.backups
				if type(old) == 'table' then for k, v in pairs(old) do all[k] = v end end
				local mine = {}
				for id, b in pairs(state.backups) do mine[id] = b end
				all[catKey] = mine
				prefs.backups = all
			end)
		end
		loadBackups()

		-- the slider values each photo was converted with (only the ones that differ from the start values): [선택한 사진 다시 조정] starts from them
		local function loadLooks()
			local ok, saved = pcall(function() return prefs.looks end)
			if ok and type(saved) == 'table' and type(saved[catKey]) == 'table' then
				for id, l in pairs(saved[catKey]) do if type(l) == 'table' then state.looks[id] = l end end
			end
		end
		local function saveLooks()
			pcall(function()
				local all = {}
				local old = prefs.looks
				if type(old) == 'table' then for k, v in pairs(old) do all[k] = v end end
				local mine = {}
				for id, l in pairs(state.looks) do mine[id] = l end
				all[catKey] = mine
				prefs.looks = all
			end)
		end
		loadLooks()

		-- the values the engine gets: colour model x pre-saturation x slider = saturation, model + slider = highlights
		local function look(other)                         -- other: values that take the place of the sliders (the small pictures of the presets)
			local p = {}
			for _, k in ipairs(C.LOOK_KEYS) do
				p[k] = props[k]
				if other and other[k] ~= nil then p[k] = other[k] end
			end
			local m = C.MODEL_BY_KEY[p.model] or C.MODEL_BY_KEY.basic
			p.sat = (tonumber(p.sat) or 1) * m.sat * (C.PRESAT[tonumber(p.presat) or 3] or 1)
			p.hilite = (tonumber(p.hilite) or 0) + m.hilite
			if m.dgamma then p.gamma = math.max(0.5, math.min(1.3, (tonumber(p.gamma) or 0.85) + m.dgamma)) end
			if m.dscurve then p.scurve = math.max(0, math.min(0.5, (tonumber(p.scurve) or 0.12) + m.dscurve)) end
			if p.noSat then p.sat = 1 end                 -- saturation is not handed to Lightroom: the preview shows it the same way
			return p
		end
		local function detail()
			local d = {}
			for _, k in ipairs(C.DETAIL_KEYS) do d[k] = props[k] end
			return d
		end
		local function snapshot()
			local t = {}
			for _, k in ipairs(C.VALUE_KEYS) do t[k] = props[k] end
			return t
		end
		local function setLook(vals)
			for _, k in ipairs(C.VALUE_KEYS) do if vals[k] ~= nil then props[k] = vals[k] end end
		end
		local function rememberLook(id)
			local l = {}
			for _, k in ipairs(C.VALUE_KEYS) do
				local v, d = props[k], defaultFor(k)
				if v ~= nil and v ~= d then l[k] = v end
			end
			for _, k in ipairs(C.CONVERT_KEYS) do l[k] = props[k] end
			l.rot, l.preset, l.amount = props.rot, props.preset, props.amount
			state.looks[id] = l
			saveLooks()
		end
		local function savedLookValues(l)
			local v = {}
			for _, k in ipairs(C.VALUE_KEYS) do if l[k] ~= nil then v[k] = l[k] else v[k] = defaultFor(k) end end
			return v
		end
		local function nonPhoto(t)
			local c = {}
			for k, v in pairs(t) do if not C.PHOTO_KEYS[k] then c[k] = v end end
			return c
		end
		local function userPresets()
			local ok, t = pcall(function() return prefs.userPresets end)
			if ok and type(t) == 'table' then return t end
			return {}
		end
		local function valuesForPreset(key)
			if string.sub(key, 1, 5) == 'user:' then
				local u = userPresets()[string.sub(key, 6)]
				if type(u) == 'table' then return presetValues(u) end
				return presetValues({})
			end
			local p = C.PRESET_BY_KEY[key] or C.PRESET_BY_KEY.standard
			return presetValues(p.values)
		end
		local function userNames()
			local names = {}
			for name in pairs(userPresets()) do names[#names + 1] = name end
			table.sort(names)
			return names
		end
		local function buildPresetItems()
			local items = {}
			for _, p in ipairs(C.PRESETS) do
				if p.line then items[#items + 1] = { separator = true } end
				items[#items + 1] = { title = p.name, value = p.key }
			end
			local names = userNames()
			if #names > 0 then
				items[#items + 1] = { separator = true }
				for _, name in ipairs(names) do items[#items + 1] = { title = '★ ' .. name, value = 'user:' .. name } end
			end
			return items
		end
		local function presetKnown(key)
			key = tostring(key)
			return C.PRESET_BY_KEY[key] ~= nil or (string.sub(key, 1, 5) == 'user:' and type(userPresets()[string.sub(key, 6)]) == 'table')
		end
		-- the values of a preset at a strength: 0 = the start values, 100 = the preset, 150 = half as much again
		local function presetAt(key, amount)
			local to, from, share = valuesForPreset(key), presetValues({}), (tonumber(amount) or 100) / 100
			for k, v in pairs(to) do
				local b = from[k]
				if type(v) == 'number' and type(b) == 'number' then to[k] = C.within(k, b + (v - b) * share)
				elseif type(v) == 'boolean' and share < 0.5 then to[k] = b end
			end
			return to
		end
		local function silently(key, value)                      -- changes a control without what normally follows
			state.silent = true
			props[key] = value
			state.silent = false
		end
		local function showPreset(key, amount)                    -- which preset the values on the sliders come from
			if not presetKnown(key) then key, amount = 'standard', 100 end
			silently('preset', key)
			silently('amount', tonumber(amount) or 100)
			state.applied = presetAt(props.preset, props.amount)
		end
		props.presetItems = buildPresetItems()
		if not C.MODEL_BY_KEY[props.model] then props.model = 'basic' end
		showPreset(props.preset, props.amount)                    -- the preset chosen last time is the starting look
		setLook(state.applied)
		props.profile = 'standard'
		props.tab = 'convert'
		state.reviewTab = prefs.panel_reviewTab or 'preset'       -- where the adjusting starts: the tab used last
		props.presetName = ''
		props.toast = ''
		props.ab = false

		local function photoName(photo)
			local ok, name = LrTasks.pcall(function() return photo:getFormattedMetadata('fileName') end)
			if ok and name and name ~= '' then return tostring(name) end
			return 'ID ' .. tostring(photo.localIdentifier)
		end

		local function cacheFiles(id)
			local dir = LrPathUtils.child(workDir(), 'cache')
			return LrPathUtils.child(dir, 'analysis_' .. id .. '.npz'), LrPathUtils.child(dir, 'last_' .. id .. '.json')
		end
		local function dropCache(id)
			local a, b = cacheFiles(id)
			LrFileUtils.delete(a); LrFileUtils.delete(b)
		end

		---------------------------------------------------------- preview
		local function newPreviewPath()
			state.imgN = state.imgN + 1
			local p = LrPathUtils.child(workDir(), 'prev_' .. C.TOKEN .. '_' .. state.imgN .. '.jpg')
			state.previews[#state.previews + 1] = p
			return p
		end
		-- The window cannot be built again in this Lightroom: from now on its one size and shape is all there is, the engine fits the picture in.
		local function keepWindow(why)
			log('the window stays as it is: ' .. why)
			state.relayout, state.again, state.fixed = false, false, true
			if state.nextPath then props.previewPath, state.nextPath = state.nextPath, nil end
			if state.redraw then state.redraw() end
		end
		-- builds the window again (another size, or another shape of the picture). returns false when this Lightroom cannot do that
		local function relayout()
			if state.closed or state.fixed then return false end
			if state.relayout then return true end                  -- on its way already: the size is read when the window is built
			if state.shown and not state.window then state.again = true; return true end        -- not now, but as soon as possible
			local win = state.window
			if type(win) ~= 'table' or type(win.close) ~= 'function' then keepWindow('no close function'); return false end
			state.relayout = true
			local before = state.windows
			LrTasks.startAsyncTask(function()
				local ok, e1 = LrTasks.pcall(win.close)
				for _ = 1, 100 do                                   -- is there a new one?
					if not ok or state.windows ~= before or state.closed or state.away then break end
					LrTasks.sleep(0.05)
				end
				if state.windows == before and not state.closed and not state.away then keepWindow(ok and 'it did not close' or tostring(e1)) end
			end)
			return true
		end
		-- Lightroom opens the windows of presentModalDialog (dust removal, enlarged view) behind the panel, which stays in front of everything. So
		-- the panel is closed while `fn` shows one, and built again afterwards. (Questions and messages come to the front by themselves.)
		local function aside(fn)
			if state.hold or state.closed or state.fixed then return fn() end
			state.hold = true
			for _ = 1, 40 do                                    -- (the panel may just be changing its size)
				if state.window or state.away or state.closed then break end
				LrTasks.sleep(0.05)
			end
			if relayout() then
				for _ = 1, 120 do
					if state.away or state.closed or state.fixed then break end
					LrTasks.sleep(0.05)
				end
			end
			local ok, err = LrTasks.pcall(fn)
			state.hold = false
			if not ok then error(err, 0) end
		end
		if C.DUST then C.DUST.aside = aside end
		-- `size`: "WxH" from the engine. A picture that stands upright gets an upright window.
		local function showPreview(path, size)
			if state.closed then return end
			local w, h = string.match(tostring(size or ''), '^(%d+)x(%d+)$')
			local upright = state.upright
			if w then upright = tonumber(h) > tonumber(w) end
			if state.fixed then
				props.previewPath = path
				local fits = not w or (tonumber(w) == state.shape.w and tonumber(h) == state.shape.h)
				state.misfits = fits and 0 or (state.misfits or 0) + 1
				if not fits and state.misfits < 3 and state.redraw then state.redraw() end          -- (made before it was known that the window stays)
			elseif upright ~= state.upright then
				state.upright = upright
				state.nextPath = path                               -- (the new window opens with the new picture)
				relayout()
			else
				props.previewPath = path
				if state.nextPath then state.nextPath = path end
			end
			while #state.previews > 8 do                       -- keep the newest few files, drop older ones
				local old = table.remove(state.previews, 1)
				if old ~= path then LrFileUtils.delete(old) end
			end
		end
		-- the canvas for the engine: lying and upright. If the window cannot be built again, its one shape is all there is.
		local function canvasLines(l, size)
			local s = size or state.size
			if state.fixed and not size then
				l[#l + 1], l[#l + 2] = 'pw=' .. state.shape.w, 'ph=' .. state.shape.h
			else
				l[#l + 1], l[#l + 2], l[#l + 3], l[#l + 4] = 'pw=' .. s.w, 'ph=' .. s.h, 'pw2=' .. s.pw, 'ph2=' .. s.ph
			end
			return l
		end
		local function previewLines(p, out, size)
			local l = canvasLines({ 'mode=refit' }, size)
			for _, x in ipairs(lookLines(p, state.axis, state.kind)) do l[#l + 1] = x end
			l[#l + 1] = 'out=' .. out
			l[#l + 1] = 'rot=' .. num(p.rot)
			l[#l + 1] = 'autocrop=' .. (p.autoCrop and '1' or '0')
			l[#l + 1] = 'sat=' .. num(p.sat)
			return l
		end

		---------------------------------------------------------- the presets as small pictures of the photo being adjusted
		local BLANK = LrPathUtils.child(_PLUGIN.path, 'blank.png')
		local CELLS = 20
		local function presetList()
			local list = {}
			for _, p in ipairs(C.PRESETS) do list[#list + 1] = { key = p.key, title = p.short or p.name } end
			for _, name in ipairs(userNames()) do
				local chars = {}                                        -- (whole characters, also Korean ones)
				for ch in string.gmatch(name, '[%z\1-\127\194-\244][\128-\191]*') do chars[#chars + 1] = ch end
				local most = math.max(4, math.floor(((state.cell and state.cell.room or 110) - 34) / 11))
				local cut = name                                        -- too long: the beginning and the end, where names differ ("필름 1", "필름 2")
				if #chars > most then cut = table.concat(chars, '', 1, most - 3) .. '…' .. table.concat(chars, '', #chars - 1) end
				list[#list + 1] = { key = 'user:' .. name, title = '★' .. cut }
			end
			return list
		end
		local function showCells(toChosen)                        -- toChosen: turn to the page with the chosen preset
			if state.closed then return end
			local list = presetList()
			if toChosen then for i, p in ipairs(list) do if p.key == props.preset then props.presetPage = math.ceil(i / CELLS) end end end
			local pages = math.max(1, math.ceil(#list / CELLS))
			props.presetPage = math.max(1, math.min(pages, tonumber(props.presetPage) or 1))
			props.morePages = pages > 1
			props.pageText = props.presetPage .. ' / ' .. pages .. ' 쪽 (★ 은 맨 뒤)'
			for i = 1, CELLS do
				local p = list[(props.presetPage - 1) * CELLS + i]
				state.cells[i] = p and p.key or nil
				props['cellOn' .. i] = p ~= nil
				props['cellTitle' .. i] = p and ((p.key == props.preset and '✓ ' or '') .. p.title) or ''
				props['cellPic' .. i] = p and state.thumbs[p.key] or BLANK
			end
		end
		-- The presets leave the corrections that belong to the photo alone (exposure, colour, clipping), so the small pictures show exactly what a
		-- click will give. They are made when the tab is open, a few at a time: a slider being moved comes first.
		local function thumbsFor()
			local parts = { state.current.id, num(props.rot), state.cell.w, state.cell.h, state.axis, state.kind }
			for _, k in ipairs({ 'exposure', 'blue', 'tint', 'wclip', 'bclip', 'model', 'presat', 'border', 'autoExp', 'autoCrop', 'noSat' }) do parts[#parts + 1] = tostring(props[k]) end
			return table.concat(parts, '|')
		end
		local function thumbsWanted() return state.current and state.cell and props.tab == 'preset' and not state.closed and not state.relayout end
		local function requestThumbs()
			if state.thumbWorker or not thumbsWanted() then return end
			state.thumbWorker = true
			LrTasks.startAsyncTask(function()
				local okT, errT = LrTasks.pcall(function()
					local failed = false
					while thumbsWanted() and not failed do
						LrTasks.sleep(0.15)
						if not thumbsWanted() then break end
						local now = thumbsFor()
						if now ~= state.thumbsOf then
							if state.thumbsId ~= state.current.id then state.thumbs = {}; showCells() end          -- another photo: its pictures only
							state.thumbsOf, state.thumbsId, state.thumbsDone = now, state.current.id, {}
							LrTasks.sleep(0.25)                          -- (a slider may still be moving)
						end
						if thumbsWanted() and thumbsFor() == now and not state.dirty then
							local keys, l = {}, { 'mode=looks', 'pw=' .. state.cell.w, 'ph=' .. state.cell.h, 'pw2=' .. state.cell.w, 'ph2=' .. state.cell.h,
								'rot=' .. num(props.rot), 'autocrop=' .. (props.autoCrop and '1' or '0'), 'axis=' .. state.axis, 'kind=' .. state.kind }
							local id = state.current.id
							for i = 1, CELLS do
								local key = state.cells[i]
								if key and not state.thumbsDone[key] and #keys < (C.live.state == 'on' and 4 or CELLS) then
									state.thumbN = state.thumbN + 1
									local out = LrPathUtils.child(workDir(), 'look_' .. C.TOKEN .. '_' .. state.thumbN .. '.jpg')
									local p = look(presetAt(key, 100))
									local values = lookLines(p, state.axis, state.kind)
									values[#values + 1] = 'sat=' .. num(p.sat)
									keys[#keys + 1] = { key, out }
									state.thumbFiles[#state.thumbFiles + 1] = out
									l[#l + 1] = 'item=' .. id .. '\t' .. out .. '\t' .. table.concat(values, ';')
								end
							end
							if #keys == 0 then break end
							local rows, err = runEngine(l, props.python)
							if state.closed then break end
							local good = 0
							for n, k in ipairs(keys) do
								local row = rows and rows[n]
								if row and row[2] == 'ok' then good = good + 1 end
								if row and row[2] == 'ok' and state.thumbsOf == now and state.current and state.current.id == id then
									state.thumbs[k[1]], state.thumbsDone[k[1]] = k[2], true
								end
							end
							if good == 0 then failed = true; log('no small pictures: ' .. tostring((rows and rows[1] and rows[1][3]) or err)) end
							showCells()
							while #state.thumbFiles > 4 * CELLS do LrFileUtils.delete(table.remove(state.thumbFiles, 1)) end
						end
					end
				end)
				state.thumbWorker = false
				if not okT then log('small pictures: ' .. tostring(errT)) end
			end)
		end

		-- the picture for the current slider values (the curves Lightroom will get, evaluated like Lightroom does)
		local function renderPreview()
			local cur = state.current
			if not cur or state.closed then return end
			local p = look()
			local out = newPreviewPath()
			local lines = previewLines(p, out)
			lines[#lines + 1] = 'item=' .. cur.id
			local rows, err = runEngine(lines, props.python)
			if state.current ~= cur or state.closed then return end
			local row = rows and rows[1]
			if row and row[2] == 'ok' and row[9] then
				state.lastRow, state.lastKey, state.lastId = row, lookKey(p), cur.id
				showPreview(row[9], row[10])
				requestThumbs()                                  -- (only when something they depend on has changed)
			else
				say('미리보기를 만들지 못했습니다: ' .. tostring((row and row[3]) or err))
			end
		end

		-- Slider moved: a new preview for the newest values. With the running engine right away, also while the slider is being dragged; without it
		-- one after the sliders have rested for a moment.
		local function requestPreview()
			if not state.current then return end
			state.dirty = true
			if state.worker then return end
			state.worker = true
			LrTasks.startAsyncTask(function()
				while state.dirty and not state.closed do
					state.dirty = false
					local quick = C.live.state == 'on'
					LrTasks.sleep(quick and 0.02 or 0.35)
					if quick or not state.dirty then
						if quick then state.dirty = false end
						renderPreview()
					end
				end
				state.worker = false
			end)
		end

		-- Steps back and forward: the slider values are kept as a step when they have rested for a moment.
		local function sameValues(a, b)
			for _, k in ipairs(C.VALUE_KEYS) do if a[k] ~= b[k] then return false end end
			return true
		end
		local function showSteps()
			if state.closed then return end
			props.canUndo = props.reviewing and state.at > 1
			props.canRedo = props.reviewing and state.at < #state.steps
		end
		local function keepStep()
			if not state.current or state.abSaved or state.closed then return end
			local now = snapshot()
			now.ofPreset, now.ofAmount, now.ofApplied = props.preset, props.amount, state.applied
			if state.steps[state.at] and sameValues(state.steps[state.at], now) then return end
			for i = #state.steps, state.at + 1, -1 do state.steps[i] = nil end
			state.steps[#state.steps + 1] = now
			if #state.steps > 80 then table.remove(state.steps, 1) end
			state.at = #state.steps
			showSteps()
		end
		local function valuesMoved()
			state.moved = (state.moved or 0) + 1
			if state.noting or not state.current then return end
			state.noting = true
			LrTasks.startAsyncTask(function()
				local seen
				repeat
					seen = state.moved
					LrTasks.sleep(0.5)
				until seen == state.moved or state.closed
				state.noting = false
				keepStep()
			end)
		end

		---------------------------------------------------------- restoring
		-- skip / stop / failure: the photo goes back to how it was when this run began (for a first conversion that is the original).
		-- Nothing is written when this run never touched the photo.
		local function restoreRun(photo, why)
			local id = tostring(photo.localIdentifier)
			local target = state.before[id]
			if not target then return true end
			local ok, note, left = restoreTo(catalog, photo, target, '네거티브 변환: ' .. why, C.ALL_NEUTRAL)
			if #left > 0 then log('restore: still different: ' .. table.concat(left, ', ')) end
			state.before[id] = nil
			if state.firstRun[id] then                 -- it was not converted before this run: nothing is left to undo later (unless something stuck)
				state.firstRun[id] = nil
				if ok and #left == 0 then state.backups[id] = nil; saveBackups() end
			end
			return ok, note, left
		end

		---------------------------------------------------------- the analysis render
		-- everything neutral, plus `extra` (white balance, exposure) -> the small render. returns its path or nil, error, note
		local function neutralRender(photo, id, tag, extra)
			local ok1, note1, left1 = applyNeutral(catalog, photo, '네거티브 변환: 분석 준비', extra)
			if not ok1 then return nil, '설정을 적용하지 못했습니다: ' .. tostring(note1) end
			local stuck = curveKeysLeft(left1)
			if #stuck > 0 then
				return nil, '톤 커브를 중립으로 되돌리지 못했습니다 (' .. table.concat(stuck, ', ') .. '). 이 상태로 분석하면 이미 변환된 그림을 분석하게 되어 건너뜁니다. '
					.. '사진을 이전 상태로 되돌렸으니, 라이트룸 현상 모듈에서 [설정 초기화] 를 한 번 한 뒤 다시 시도해 주세요.'
			end
			local now = currentSettings(photo)
			if extra and now and (now.WhiteBalance ~= 'Custom' or tonumber(now.Temperature) ~= extra.Temperature or tonumber(now.Tint) ~= extra.Tint) then
				log('white balance not as written: ' .. stateText(now))
			end
			say(tag .. '분석용 임시 렌더링 중…')
			log('state of the analysis render of ' .. id .. ': ' .. stateText(now))
			local r0, err0 = renderSmall(photo, 'a')
			return r0, err0, note1
		end

		-- The white balance that renders the bare film (the orange mask) grey, found by trying: render, let the engine measure the film between the
		-- holes, correct. The SDK has no eyedropper. With the camera's daylight white balance Lightroom presses the blue of an orange-masked
		-- negative to the bottom of the scale (camera matrix + profile curve), and no curve can bring it back: blue / lavender highlights, yellow rest.
		-- The values are kept for the roll: the next photo starts with them and needs no extra render as long as its film base is close to grey.
		-- returns render path or nil, error, note, settings ({ WhiteBalance, Temperature, Tint, Exposure2012 }), text for the status
		local function filmWhiteBalance(photo, id, tag, straight)
			local key = straight and 'filmWbStraight' or 'filmWb'         -- (the two kinds of profile need different exposures)
			local camera = C.cameraOf(photo)
			local function usable(w)                                     -- (values of another camera are no good start)
				return type(w) == 'table' and tonumber(w.temp) and tonumber(w.tint) and tonumber(w.ev) and w.temp >= 2000 and (w.camera == nil or w.camera == camera)
			end
			local w = state[key]
			if not usable(w) then
				local ok, saved = pcall(function() return prefs[key] end)
				w = ok and saved or nil
			end
			local loose = usable(w)
			if not loose then w = straight and C.FILM_WB_START_STRAIGHT or C.FILM_WB_START end
			w = { temp = tonumber(w.temp), tint = tonumber(w.tint), ev = tonumber(w.ev) }
			local function settingsOf(v) return { WhiteBalance = 'Custom', Temperature = v.temp, Tint = v.tint, Exposure2012 = v.ev } end
			local hist, best, note = {}, nil, nil
			local function result(r0, v, unsure)
				local head = '화이트밸런스를 필름 베이스에 맞췄습니다'
				if unsure then                                           -- a value that fits only this photo badly must not become the start of the next one
					head = '⚠ 이 사진의 필름 베이스(구멍 사이 여백)가 빛을 먹었거나 가려져 있어 화이트밸런스를 정확히 맞추지 못했습니다. ' .. unsure
				else
					state[key] = { temp = v.temp, tint = v.tint, ev = v.ev, camera = camera }
					pcall(function() prefs[key] = { temp = v.temp, tint = v.tint, ev = v.ev, camera = camera } end)
				end
				return r0, nil, note, settingsOf(v), string.format('%s: 색온도 %.0f · 색조 %+.0f · 노출 %+.2f', head, v.temp, v.tint, v.ev)
			end
			local LAST = 8                                               -- (2 or 3 are usual; more only with a lamp or camera far from the start values)
			for try = 1, LAST do
				say(tag .. '필름 베이스(주황색 마스크)에 화이트밸런스를 맞추는 중 (' .. try .. '번째)…')
				local r0, err0, n0 = neutralRender(photo, id, tag, settingsOf(w))
				if not r0 then return nil, err0 end
				note = n0 or note
				local now = currentSettings(photo)                       -- what Lightroom really took (it may round or limit a value)
				if now and tonumber(now.Temperature) and tonumber(now.Tint) then w.temp, w.tint = tonumber(now.Temperature), tonumber(now.Tint) end
				if now and tonumber(now.Exposure2012) then w.ev = tonumber(now.Exposure2012) end
				local rows, errW = runEngine({ 'mode=wb', 'temp=' .. num(w.temp), 'tint=' .. num(w.tint), 'ev=' .. num(w.ev), 'loose=' .. (loose and '1' or '0'), 'undo=' .. (straight and '0' or '1'),
					'hist=' .. table.concat(hist, ';'), 'item=' .. r0 .. '\t' .. id }, props.python)
				local row = rows and rows[1]
				if not (row and row[2] == 'ok') then LrFileUtils.delete(r0); return nil, tostring((row and row[3]) or errW) end
				log('film white balance of ' .. id .. ', try ' .. try .. ' at ' .. w.temp .. ' / ' .. w.tint .. ' / ' .. w.ev .. ': ' .. tostring(row[3]) .. ' -> ' .. tostring(row[4]))
				if row[4] == 'done' then return result(r0, w) end
				hist[#hist + 1] = row[8]
				local v = split(row[8] or '', ',')
				local r, g, b = tonumber(v[4]) or 0, tonumber(v[5]) or 0, tonumber(v[6]) or 0
				local off = 99
				if r > 0 and g > 0 and b > 0 then off = math.abs(math.log(r / b)) + math.abs(math.log(g / math.sqrt(r * b))) end
				if not best or off < best.off then best = { temp = w.temp, tint = w.tint, ev = w.ev, off = off } end
				if try == LAST then                                      -- not exactly grey within these renders: the closest one is used
					local unsure = nil
					if best.off > 0.2 then                               -- far from grey: this photo's film base is no reference (fogged, covered)
						unsure = '가장 가까운 값을 씁니다'
						if usable(state[key]) then best = { temp = state[key].temp, tint = state[key].tint, ev = state[key].ev, off = best.off }; unsure = '앞 사진의 값을 씁니다' end
					end
					log('film white balance not settled for ' .. id .. ' (closest is off by ' .. string.format('%.3f', best.off) .. '), using ' .. best.temp .. ' / ' .. best.tint .. ' / ' .. best.ev)
					if best.temp ~= w.temp or best.tint ~= w.tint or best.ev ~= w.ev then
						LrFileUtils.delete(r0)
						r0, err0 = neutralRender(photo, id, tag, settingsOf(best))
						if not r0 then return nil, err0 end
					end
					return result(r0, best, unsure)
				end
				LrFileUtils.delete(r0)
				w = { temp = tonumber(row[5]) or w.temp, tint = tonumber(row[6]) or w.tint, ev = tonumber(row[7]) or w.ev }
				loose = false
			end
		end

		---------------------------------------------------------- our camera profile
		-- puts the photo on our straight-line profile and makes sure (once per camera and panel) that Lightroom really renders with it: two small
		-- renders one stop apart must differ by exactly one stop in every tone. returns true, or false + what to tell the user
		local function useOwnProfile(photo, id, tag, full)
			local carried = C.hasOwnProfile(full)                      -- the photo comes with our profile (converted before)
			local function usual(msg)                                  -- not possible: the usual profile instead
				if carried then C.setProfile(catalog, photo, 'Adobe Standard') end
				return false, msg
			end
			if not props.useProfile and not carried then return false end
			local camera = C.cameraOf(photo) or '?'
			if not C.profileInstalled(camera) then return usual('전용 카메라 프로필이 설치되어 있지 않아 라이트룸 기본 프로필로 변환했습니다 (Convert 탭 [프로필 설치]).') end
			local again = '전용 카메라 프로필이 아직 라이트룸에 올라오지 않아 기본 프로필로 변환했습니다. 라이트룸을 껐다 켠 뒤 다시 변환하면 적용됩니다.'
			if state.profileOk[camera] == false then return usual(state.profileWhy[camera] or again) end
			local why
			if not C.setProfile(catalog, photo, C.OWN_PROFILE) then why = 'not taken'
			elseif not state.profileOk[camera] then
				say(tag .. '전용 카메라 프로필이 적용되는지 확인하는 중 (한 번만)…')
				local shots = {}
				for k = 1, 2 do
					local okN, noteN = applyNeutral(catalog, photo, '네거티브 변환: 프로필 확인', merge(whiteBalanceOf(full) or {}, { Exposure2012 = k }))
					if not okN then why = tostring(noteN); break end
					local r, errR = renderSmall(photo, 'p' .. k, { px = 900 })
					if not r then why = tostring(errR); break end
					shots[k] = r
				end
				if not why then
					local rows, errR = runEngine({ 'mode=straight', 'item=' .. shots[1] .. '\t' .. shots[2] .. '\t' .. id }, props.python)
					local row = rows and rows[1]
					if not (row and row[2] == 'ok') then why = tostring((row and row[3]) or errR)
					else
						log('camera profile check for ' .. camera .. ': straight ' .. tostring(row[4]) .. ', deviation ' .. tostring(row[5]) .. ' stops')
						if row[4] ~= '1' then why = 'the render is not a straight line' end
					end
				end
				for _, r in pairs(shots) do LrFileUtils.delete(r) end
			end
			if not why then state.profileOk[camera] = true; return true end
			log('own camera profile not usable for ' .. camera .. ': ' .. why .. ' / ' .. stateText(currentSettings(photo)))
			state.profileOk[camera] = false
			do                                                         -- perhaps it is not among the installed ones (a newer Lightroom knows it, or a DNG)
				say(tag .. '이 카메라의 전용 프로필을 찾아보는 중…')
				local new, errP = C.installProfiles(props.python, C.dngOf(photo))
				log('camera profiles looked through again: ' .. tostring(new or errP))
				if new and new > 0 then again = '이 카메라(' .. camera .. ')에 맞는 전용 프로필을 추가했습니다. 이번에는 기본 프로필로 변환했으니, 라이트룸을 껐다 켠 뒤 다시 변환하세요.'
				elseif new then again = again .. ' 다시 켠 뒤에도 이 안내가 나오면 이 카메라(' .. camera .. ')용 프로필을 만들 수 없는 것이니 그대로 쓰시면 됩니다.' end
				state.profileWhy[camera] = again
			end
			if not carried then
				restoreTo(catalog, photo, { CameraProfile = full.CameraProfile, CameraProfileDigest = full.CameraProfileDigest, Look = deepCopy(full.Look) }, '네거티브 변환: 카메라 프로필', {})
			end
			return usual(again)
		end

		-- before a run: is the profile of the photos' camera there? If not, offer to install it (once per panel). returns false = stop, restart first
		local function offerProfile(photos, forced)
			if not forced and (not props.useProfile or state.profileAsked) then return true end
			local camera, dng, wanted = nil, nil, forced
			for _, ph in ipairs(photos) do
				local c = C.cameraOf(ph)
				if isRaw(ph) or whiteBalanceOf(currentSettings(ph)) then
					camera, dng = camera or c, dng or C.dngOf(ph)
					if not C.profileInstalled(c) then camera, dng, wanted = c or camera, C.dngOf(ph) or dng, true; break end
				end
			end
			if not wanted then return true end
			if not forced then state.profileAsked = true end
			local answer = LrDialogs.confirm('전용 카메라 프로필을 설치할까요?' .. (camera and ('  (' .. camera .. ')') or ''),
				'라이트룸의 기본 프로필은 필름이 진한 부분(밝은 하늘 · 눈)의 파랑을 0 으로 눌러 버립니다. 전용 프로필을 쓰면 그 정보가 그대로 남아 색이 더 정확해집니다.\n\n'
					.. '· 라이트룸이 지원하는 모든 카메라(약 1,400종)용 작은 파일을 이 컴퓨터에서 만들어 사용자 프로필 폴더에 넣습니다 (합쳐서 1MB 정도, 10~20초).\n'
					.. '· 설치한 뒤 라이트룸을 한 번 껐다 켜야 적용됩니다. 나중에 카메라를 바꿔도 다시 설치할 필요가 없습니다.\n'
					.. '· 변환하는 사진에만 쓰이고, [원래대로] 를 누르면 원래 프로필로 돌아갑니다.', '설치', '지금은 그냥 변환', '다시 묻지 않기')
			if answer == 'other' then props.useProfile = false; return true end
			if answer ~= 'ok' then return true end
			say('전용 카메라 프로필을 만드는 중… (10~20초)')
			local made, err = C.installProfiles(props.python, dng, function(i, n) say('전용 카메라 프로필을 설치하는 중… (' .. i .. ' / ' .. n .. ')') end)
			if not made then
				log('camera profile not installed: ' .. tostring(err))
				LrDialogs.message('전용 카메라 프로필을 설치하지 못했습니다', tostring(err) .. '\n\n라이트룸 기본 프로필로 계속 변환합니다.')
				return true
			end
			props.useProfile = true
			LrDialogs.message('전용 카메라 프로필을 설치했습니다', '라이트룸을 껐다 켠 뒤 다시 [변환 시작] 을 눌러 주세요.' .. (made == 0 and '\n(새로 추가할 카메라는 없었습니다. 이미 모두 설치되어 있습니다.)' or ''))
			return false
		end

		---------------------------------------------------------- one photo: analysis (no changes kept yet)
		local function prepare(photo, tag)
			local id = tostring(photo.localIdentifier)
			local full = currentSettings(photo)
			if not full then return nil, '현재 현상 설정을 읽지 못해 백업할 수 없습니다. 사진은 건드리지 않았습니다.' end
			do                                                 -- for the log: which tone-curve keys this Lightroom reports for the photo
				local ks = {}
				for k, v in pairs(full) do
					if string.find(k, 'ToneCurve') then ks[#ks + 1] = k .. '(' .. ((type(v) == 'table') and (#v .. ' values') or tostring(v)) .. ')' end
				end
				table.sort(ks)
				log('curve keys of ' .. id .. ': ' .. table.concat(ks, ' '))
			end
			log('state before the conversion of ' .. id .. ': ' .. stateText(full))
			state.before[id] = deepCopy(full)                  -- how the photo is right now: skip / stop / failure come back to this
			if not state.backups[id] then                      -- first conversion: the complete original settings are kept for [원래대로]
				state.backups[id] = { ver = 2, all = deepCopy(full) }
				state.firstRun[id] = true
				saveBackups()
			end
			say(tag .. '분석 준비: 현상 설정을 중립으로 맞추는 중…')
			local wb = whiteBalanceOf(full)
			local raw = wb ~= nil
			if not raw and isRaw(photo) then                    -- never touched in Lightroom: write the neutral settings, then it tells the white balance
				applyNeutral(catalog, photo, '네거티브 변환: 분석 준비')
				local now = currentSettings(photo)
				wb = whiteBalanceOf(now)
				raw = wb ~= nil or C.formatOf(photo) == 'RAW'
				log('fresh photo ' .. id .. ': ' .. stateText(now))
				if wb then
					full.Temperature, full.Tint = wb.Temperature, wb.Tint      -- (the photo's own numbers: 원래대로 writes them back, too)
					for _, kept in ipairs({ state.before[id], state.firstRun[id] and state.backups[id] and state.backups[id].all or nil }) do
						kept.Temperature, kept.Tint = wb.Temperature, wb.Tint
					end
					if state.firstRun[id] then saveBackups() end
				end
			end
			local own, profileNote = false, nil
			if raw then own, profileNote = useOwnProfile(photo, id, tag, full) end
			local straight, nlpProfile = C.profileOf(full)
			if own then straight, nlpProfile = true, nil
			elseif C.hasOwnProfile(full) then straight = false end                  -- (it is not at work: replaced by the usual one above)
			local r0, err0, note1, wbText
			if raw and props.autoWb then
				r0, err0, note1, wb, wbText = filmWhiteBalance(photo, id, tag, straight)
			else
				r0, err0, note1 = neutralRender(photo, id, tag, wb)
			end
			if not r0 then return nil, err0 end

			say(tag .. '필름 분석 중…')
			local p, size = look(), state.size
			local axisAtFit, kindAtFit = state.axis, state.kind
			local function fit(render)                             -- returns the engine's row, or nil + reason
				local l = previewLines(p, newPreviewPath())
				l[1] = 'mode=fit'
				l[#l + 1] = 'undo=' .. ((raw and not straight) and '1' or '0')         -- (a TIFF / JPG has no camera profile)
				l[#l + 1] = 'item=' .. render .. '\t' .. id
				local rows, err = runEngine(l, props.python)
				local row = rows and rows[1]
				if not row then return nil, err or '엔진이 결과를 주지 않았습니다' end
				if row[2] ~= 'ok' then return nil, row[3] or '엔진이 결과를 주지 않았습니다' end
				return row
			end
			local function blueLost(row) return tonumber(string.match(row and row[8] or '', 'blue lost ([%d%.]+)%%')) or 0 end
			local row, err = fit(r0)
			if not row then LrFileUtils.delete(r0); return nil, err end
			-- A dense film with one of the usual profiles: part of the blue sits at the bottom of the render. A brighter render lifts it back into the
			-- readable range (the film base still has room above it).
			if blueLost(row) > 3 and not straight and wb and wb.Exposure2012 then
				local first, wbDark = blueLost(row), wb
				log('blue lost in ' .. first .. ' % of ' .. id .. ': rendering again 1.5 stops brighter')
				say(tag .. '필름이 진해서 더 밝게 다시 렌더링하는 중…')
				LrFileUtils.delete(r0)
				wb = merge(wb, { Exposure2012 = math.min(4, wb.Exposure2012 + 1.5) })
				r0, err0 = neutralRender(photo, id, tag, wb)
				row = r0 and fit(r0)
				if row and blueLost(row) < first then
					wbText = (wbText or '') .. string.format('\n필름이 진해 노출을 %+.2f 로 더 올려 파랑을 살렸습니다 (잃은 파랑 %.0f%% → %.0f%%).', wb.Exposure2012, first, blueLost(row))
				else                                                  -- no better: back to the first way
					if r0 then LrFileUtils.delete(r0) end
					wb = wbDark
					r0, err0 = neutralRender(photo, id, tag, wb)
					if not r0 then return nil, err0 end
					row, err = fit(r0)
					if not row then LrFileUtils.delete(r0); return nil, err end
				end
			end
			if profileNote and state.profileNoted ~= profileNote then state.profileNoted = profileNote else profileNote = nil end      -- (each reason once)
			local notes = row[3] or ''
			log('analysis of ' .. id .. ': ' .. tostring(row[8]))
			if note1 then notes = notes .. ' ' .. note1 end
			if profileNote then notes = notes .. ' ' .. profileNote end
			if nlpProfile then
				notes = notes .. ' 이 사진에는 네거티브 랩 프로의 프로필(' .. nlpProfile .. ')이 걸려 있어 색이 다르게 나올 수 있습니다. 라이트룸 기본 패널에서 프로필을 "Adobe 색상" 으로 바꾼 뒤 다시 변환하는 것을 권합니다.'
			end

			-- once per session: find out how Lightroom really applies point curves (axis / interpolation)
			if not state.calibrated then
				say(tag .. '라이트룸의 커브 적용 방식을 확인하는 중 (한 번만)…')
				local okc = applySettings(catalog, photo, withExtended(photo, curveSettings(row, p, true)), '네거티브 변환: 커브 확인')
				local r1, err1
				if okc then r1, err1 = renderSmall(photo, 'b') else err1 = '커브를 적용하지 못했습니다' end
				if r1 then
					local rowsI, errI = runEngine({ 'mode=identify', 'item=' .. r0 .. '\t' .. r1 .. '\t' .. id }, props.python)
					LrFileUtils.delete(r1)
					local ri = rowsI and rowsI[1]
					if ri and ri[2] == 'ok' then
						local axis, kind, errBest, errDefault = ri[4], ri[5], tonumber(ri[6]) or 99, tonumber(ri[7]) or 99
						state.calibrated = true
						state.calibText = string.format('커브 적용 확인: 축 %s / 보간 %s, 오차 %.2f (기본 가정 %.2f)', axis, kind, errBest, errDefault)
						log(state.calibText)
						if errBest + 0.5 < errDefault and errBest <= 4 then state.axis, state.kind = axis, kind end      -- a large error means the check itself went wrong: keep the default
						if errBest > 1.5 then
							notes = notes .. ' 라이트룸의 커브 동작이 예상과 달라 색이 어긋날 수 있습니다 (오차 ' .. string.format('%.1f', errBest) .. ').'
						end
					else
						state.calibText = '커브 적용 확인 실패: ' .. tostring((ri and ri[3]) or errI)
						log(state.calibText)
					end
				else
					state.calibText = '커브 적용 확인 실패: ' .. tostring(err1)
					log(state.calibText)
				end
			end
			LrFileUtils.delete(r0)
			local fresh = (axisAtFit == state.axis and kindAtFit == state.kind)
			if not fresh then                       -- the first preview was made with a wrong guess of the curve axis: redo it
				local out2 = newPreviewPath()
				local l2 = previewLines(p, out2)
				l2[#l2 + 1] = 'item=' .. id
				local rows2 = runEngine(l2, props.python)
				if rows2 and rows2[1] and rows2[1][2] == 'ok' and rows2[1][9] then row, fresh = rows2[1], true end
			end
			-- until [확인], Lightroom's own view shows the plain (neutral) negative for every photo
			applyNeutral(catalog, photo, '네거티브 변환: 분석 준비')
			return { photo = photo, id = id, notes = notes, row = row, out = row[9], outSize = row[10], size = size, p = p, fresh = fresh, wb = wb, wbText = wbText, own = own }
		end

		---------------------------------------------------------- one photo: look at it, adjust, decide
		local function applyFinal(entry)
			local p = look()
			local row = state.lastRow
			if not (row and state.lastId == entry.id and state.lastKey == lookKey(p)) then
				local lines = { 'mode=refit' }
				for _, x in ipairs(lookLines(p, state.axis, state.kind)) do lines[#lines + 1] = x end
				lines[#lines + 1] = 'item=' .. entry.id
				local rows, err = runEngine(lines, props.python)
				row = rows and rows[1]
				if not (row and row[2] == 'ok') then return false, tostring((row and row[3]) or err) end
			end
			local settings = merge(curveSettings(row, p), detailSettings(detail()))
			if p.autoCrop then
				local cs = cropSettings(row)
				if cs then settings = merge(settings, cs) end
			end
			if entry.wb then settings = merge(settings, entry.wb) end          -- the white balance (and exposure) the analysis was made with
			if entry.own and not C.setProfile(catalog, entry.photo, C.OWN_PROFILE) then return false, '전용 카메라 프로필을 적용하지 못했습니다.' end
			settings = withExtended(entry.photo, settings)
			local ok, note = applySettings(catalog, entry.photo, settings, '네거티브 변환: 확인')
			if not ok then return false, '적용하지 못했습니다: ' .. tostring(note) end
			-- read back once: Lightroom may have added the second copy of the curves meanwhile, or not taken a value. Write again what is not there.
			LrTasks.sleep(0.3)
			local cur = currentSettings(entry.photo)
			if cur then
				local fix, names = {}, {}
				for k, v in pairs(withExtended(entry.photo, settings)) do
					if (string.find(k, '^ToneCurve') or string.find(k, '^ExtendedToneCurve') or k == 'WhiteBalance' or k == 'Temperature' or k == 'Tint'
						or k == 'Exposure2012' or string.find(k, '^Crop'))
						and not sameValue(cur[k], v) then fix[k] = v; names[#names + 1] = k end
				end
				if #names > 0 then
					table.sort(names)
					log('after writing the result of ' .. entry.id .. ' these still differ: ' .. table.concat(names, ', ') .. ' - writing them again')
					applySettings(catalog, entry.photo, fix, '네거티브 변환: 확인 (다시 쓰기)')
				end
			end
			log('result written for ' .. entry.id .. ': ' .. stateText(currentSettings(entry.photo)))
			return true, note
		end

		local function review(entry, keepBaseline)
			if not keepBaseline then state.baseline = snapshot() end      -- "first conversion" values of this photo: what the reset buttons return to
			state.current, state.decision = entry, nil
			state.lastRow, state.lastKey, state.lastId = nil, nil, nil
			local p = look()
			if entry.fresh and entry.out and lookKey(p) == lookKey(entry.p) and entry.size == state.size then
				state.lastRow, state.lastKey, state.lastId = entry.row, lookKey(p), entry.id
				showPreview(entry.out, entry.outSize)
			else
				requestPreview()
			end
			if not keepBaseline then state.steps, state.at, state.firstPreset = {}, 0, { props.preset, props.amount } end
			keepStep()
			props.reviewing = true
			props.canView = true
			showSteps()
			showCells(true)
			if not state.closed then props.tab = state.reviewTab end
			requestThumbs()
			while not state.decision and not state.closed do LrTasks.sleep(0.15) end
			if props.ab and not state.closed then props.ab = false end          -- A/B on: bring the current values back before they are used
			props.reviewing = false
			props.canView = false
			props.canUndo, props.canRedo = false, false
			state.current = nil
			return state.decision or 'stop'
		end

		-- after [확인]: how Lightroom really draws the photo now (sharpening, grain, noise reduction and the curves included)
		local function checkResult(entry, tag, name)
			say(tag .. name .. ': 적용한 결과를 라이트룸이 실제로 그리는 중…')
			local r, err = renderSmall(entry.photo, 'r', { jpeg = true, px = 2000 })
			if state.closed then return 'next' end
			if not r then
				say(tag .. name .. ': 결과 화면을 만들지 못해 확인 없이 넘어갑니다 (' .. tostring(err) .. ')')
				return 'next', tostring(err)
			end
			state.checkRaw = r
			local function showCheckImage()                              -- the render, turned and fitted like the preview by the engine
				local out = newPreviewPath()                             -- a new file name each time, so the picture control really reloads
				local l = canvasLines({ 'mode=view', 'rot=' .. num(props.rot) })
				l[#l + 1] = 'item=' .. r .. '\t' .. out
				local rows = runEngine(l, props.python)
				if state.checkRaw ~= r then return end                   -- decided meanwhile
				local row = rows and rows[1]
				if row and row[2] == 'ok' then showPreview(out, row[5]); return end
				local shown = newPreviewPath()                           -- no engine: show the plain render
				if LrFileUtils.copy(r, shown) then showPreview(shown) else showPreview(r) end
			end
			state.refreshCheck = showCheckImage
			showCheckImage()
			props.title = tag .. name .. ' — 적용 결과 (라이트룸 실제 화면)'
			say(tag .. name .. ': 라이트룸이 실제로 그린 결과입니다 (세부 설정 포함).\n괜찮으면 [결과 좋음 · 다음으로], 고치려면 [다시 조정] (슬라이더가 다시 열립니다), 마음에 안 들면 [이 사진 변환 취소].')
			state.checkDecision = nil
			props.checking = true
			props.canView = true
			while not state.checkDecision and not state.closed do LrTasks.sleep(0.15) end
			props.checking = false
			props.canView = false
			state.refreshCheck, state.checkRaw = nil, nil
			LrFileUtils.delete(r)
			return state.checkDecision or 'next'
		end

		-- Enlarged view: its own window with a larger, more detailed picture. The picture is made first and the window gets its shape; turning it
		-- closes the window and opens it again in the other shape.
		local function openBig()
			if state.bigOpen or not props.canView then return end
			state.bigOpen = true
			local size, files = C.bigSize(), {}
			local function draw()
				local out = LrPathUtils.child(workDir(), 'big_' .. C.TOKEN .. '_' .. (#files + 1) .. '.jpg')
				files[#files + 1] = out
				local l
				if props.checking and state.checkRaw then
					l = canvasLines({ 'mode=view', 'rot=' .. num(props.rot) }, size)
					l[#l + 1] = 'item=' .. state.checkRaw .. '\t' .. out
				elseif state.current then
					l = previewLines(look(), out, size)
					l[#l + 1] = 'item=' .. state.current.id
				else
					return nil, nil, nil, '지금은 확대해서 볼 사진이 없습니다.'
				end
				local rows, err = runEngine(l, props.python)
				local row = rows and rows[1]
				local w, h = string.match(row and row[2] == 'ok' and (row[10] or row[5]) or '', '^(%d+)x(%d+)$')
				if not w then return nil, nil, nil, tostring((row and row[3]) or err) end
				return out, tonumber(w), tonumber(h)
			end
			local okD, errD = LrTasks.pcall(function()
				local path, w, h, why = draw()                           -- (the panel stays until there is something to show)
				if not path then say('큰 미리보기를 만들지 못했습니다: ' .. why); return end
				local turn
				local function windows() repeat
					if turn then path, w, h, why = draw() end
					turn = nil
					if not path then say('큰 미리보기를 만들지 못했습니다: ' .. why); return end
					local function turnButton(title, by)
						return f:push_button { title = title, action = function(button) turn = by; LrDialogs.stopModalWithResult(button, 'ok') end }
					end
					LrDialogs.presentModalDialog({
						title = '큰 미리보기',
						contents = f:column {
							spacing = f:control_spacing(),
							f:picture { value = path, width = w, height = h },
							f:row {
								spacing = f:control_spacing(),
								turnButton('↶ 왼쪽으로 돌리기', -90), turnButton('↷ 오른쪽으로 돌리기', 90),
								f:static_text { title = props.checking and '라이트룸이 실제로 그린 결과입니다.' or '현재 슬라이더 값으로 계산한 미리보기입니다.', width = 280 },
							},
						},
						actionVerb = '닫기',
						cancelVerb = '< exclude >',
					})
					if turn then props.rot = (props.rot + turn) % 360 end
				until not turn or not props.canView or state.closed end
				aside(windows)
			end)
			for _, fp in ipairs(files) do LrFileUtils.delete(fp) end
			state.bigOpen = false
			if not okD then say('큰 미리보기 창을 열지 못했습니다: ' .. shortErr(errD)) end
			if state.again then state.again = false; relayout() end
		end

		---------------------------------------------------------- start button
		local function convertSelected(redo)
			if state.busy then return end
			state.busy = true
			props.idle = false
			local photos = catalog:getTargetPhotos()
			local function finish(msg)
				props.canView = false
				props.reviewing = false
				props.idle = true
				state.busy = false
				if not state.closed then props.tab = 'convert' end
				if msg then say(msg) end
			end
			if not photos or #photos == 0 then finish('사진을 먼저 선택해 주세요.'); return end
			local py, tried = pythonCommand(props.python)
			if not py then
				finish('Python 을 찾지 못했습니다 (시도: ' .. table.concat(tried, ', ') .. '). 패널 도움말 탭의 "Python 명령" 칸에 python.exe 전체 경로를 적어 주세요 (numpy · OpenCV 필요). 사진의 현상 설정은 건드리지 않았습니다.')
				return
			end
			LrTasks.startAsyncTask(function() C.startLive(props.python) end)          -- ready by the time the first picture is shown
			if not offerProfile(photos) then
				finish('전용 카메라 프로필을 설치했습니다. 라이트룸을 껐다 켠 뒤 다시 [변환 시작] 을 눌러 주세요.\n(다시 시작하지 않고 한 번 더 누르면 기본 프로필로 변환합니다.)')
				return
			end
			local okN, skipN, failN, msgs, stopped = 0, 0, 0, {}, false
			local optsBefore = {}
			for _, k in ipairs(C.CONVERT_KEYS) do optsBefore[k] = props[k] end
			local presetBefore, amountBefore = props.preset, props.amount
			local function undo(photo, name, why)
				local ok, note, left = restoreRun(photo, why)
				if ok == false then
					msgs[#msgs + 1] = name .. ': 이전 상태로 되돌리지 못했습니다 (' .. tostring(note) .. ') — [선택한 사진 원래대로] 를 눌러 보세요.'
				elseif left and #left > 0 then
					msgs[#msgs + 1] = name .. ': 이전 상태로 돌아가지 않은 항목: ' .. table.concat(left, ', ') .. ' — [선택한 사진 원래대로] 를 눌러 보세요.'
				end
			end
			for i, photo in ipairs(photos) do
				if state.closed then break end
				local tag = (#photos > 1) and ('(' .. i .. '/' .. #photos .. ') ') or ''
				local name = photoName(photo)
				local id = tostring(photo.localIdentifier)
				local startNote = nil
				local saved = redo and state.looks[id] or nil
				if saved then
					setLook(savedLookValues(saved))
					showPreset(saved.preset or 'standard', saved.amount)
					for _, k in ipairs(C.CONVERT_KEYS) do if saved[k] ~= nil then props[k] = saved[k] end end
				else
					if redo then startNote = '이 사진의 이전 변환 값 기록이 없어 프리셋 값에서 시작합니다.' end
					if redo then showPreset(presetBefore, amountBefore) end
					if not props.carry then setLook(merge(merge(C.LOOK_DEFAULTS, C.DETAIL_DEFAULTS), state.applied)) end   -- every photo starts from the chosen preset
				end
				if saved and saved.rot then props.rot = saved.rot elseif not props.carry then props.rot = 0 end      -- turned preview: remembered per photo
				local entry, err = prepare(photo, tag)
				if not entry then
					failN = failN + 1
					msgs[#msgs + 1] = name .. ': ' .. tostring(err)
					undo(photo, name, '실패: 이전 상태로')
				else
					props.title = tag .. name
					local hint = tag .. name .. ': 미리보기를 보며 조정한 뒤 [확인] 을 누르세요.'
					if saved then hint = hint .. '\n이 사진을 변환했을 때의 값에서 시작합니다 (↺ 는 그 값으로 되돌립니다).' end
					if startNote then hint = hint .. '\n' .. startNote end
					if entry.wbText then hint = hint .. '\n' .. entry.wbText end
					if state.calibText and not state.calibShown then hint = hint .. '\n' .. state.calibText; state.calibShown = true end
					if trim(entry.notes) ~= '' then hint = hint .. '\n⚠ ' .. trim(entry.notes) end
					say(hint)
					local decision = review(entry)
					local reviews = 1
					while true do
						if decision == 'ok' then
							say(tag .. name .. ': 사진에 적용하는 중…')
							local okA, noteA = applyFinal(entry)
							if not okA then
								failN = failN + 1
								msgs[#msgs + 1] = name .. ': ' .. tostring(noteA)
								undo(photo, name, '적용 실패: 이전 상태로')
								break
							end
							if noteA and trim(noteA) ~= '' then msgs[#msgs + 1] = name .. ': ' .. trim(noteA) end
							local verdict, vnote = 'next', nil
							if props.verify then verdict, vnote = checkResult(entry, tag, name) end
							if vnote then msgs[#msgs + 1] = name .. ': 실제 결과 화면을 만들지 못해 확인 없이 넘어갔습니다 (' .. vnote .. ')' end
							if verdict == 'again' then
								entry.fresh = false
								reviews = reviews + 1
								props.title = tag .. name .. ' (다시 조정)'
								say(tag .. name .. ': 다시 조정합니다. 슬라이더를 움직이면 미리보기가 바뀌고, [확인] 을 누르면 다시 적용됩니다.')
								decision = review(entry, true)
							elseif verdict == 'skip' then
								skipN = skipN + 1
								undo(photo, name, '변환 취소: 이전 상태로')
								break
							else
								okN = okN + 1
								state.before[id] = nil; state.firstRun[id] = nil          -- converted now: the original stays in the backup
								rememberLook(id)
								break
							end
						elseif decision == 'skip' then
							skipN = skipN + 1
							undo(photo, name, '건너뜀: 이전 상태로')
							break
						else
							stopped = true
							undo(photo, name, '중단: 이전 상태로')
							break
						end
					end
					dropCache(entry.id)
				end
				if stopped then break end
			end
			if redo then                                              -- the panel's own options come back
				for k, v in pairs(optsBefore) do props[k] = v end
				showPreset(presetBefore, amountBefore)
			end
			props.title = ''
			local head = '적용 ' .. okN .. '장' .. ((skipN > 0) and (' · 건너뜀 ' .. skipN .. '장') or '') .. ((failN > 0) and (' · 실패 ' .. failN .. '장') or '')
				.. (stopped and ' · 중단함' or '')
			if #msgs > 0 then head = head .. '\n' .. table.concat(msgs, '\n') end
			finish(head)
		end

		local function installButton()
			if state.busy then return end
			state.busy = true
			props.idle = false
			local done = not offerProfile(catalog:getTargetPhotos() or {}, true)
			props.idle = true
			state.busy = false
			say(done and '전용 카메라 프로필을 설치했습니다. 라이트룸을 껐다 켜면 적용됩니다.' or '변환할 사진(들)을 선택하고 [변환 시작] 을 누르세요.')
		end

		local function dustSelected()                                -- Dust.lua: finds dust in the finished photos and saves cleaned copies
			if state.busy then return end
			if not C.DUST then say('Dust.lua 를 읽지 못했습니다. 플러그인 폴더에 파일이 모두 있는지 확인해 주세요.'); return end
			state.busy = true
			props.idle = false
			say('먼지 제거를 준비하는 중입니다 (사진을 원본 크기로 렌더링합니다)…')
			local okD, msg = LrTasks.pcall(function() return C.DUST.run({ python = props.python }) end)
			props.idle = true
			state.busy = false
			say(okD and tostring(msg) or ('먼지 제거 중 오류가 났습니다: ' .. tostring(msg)))
		end

		local function restoreSelected()
			if state.busy then return end
			state.busy = true
			props.idle = false
			local photos = catalog:getTargetPhotos() or {}
			local full, partial, plain, failed, notes = 0, 0, 0, 0, {}
			for _, ph in ipairs(photos) do
				local id = tostring(ph.localIdentifier)
				local name = photoName(ph)
				local b = state.backups[id]
				if b then
					local target = b.partial and merge(merge(C.NEUTRAL, C.NO_CROP), b.all) or b.all
					local ok, note, left = restoreTo(catalog, ph, target, '네거티브 변환: 원래대로', b.partial and C.EXT_NEUTRAL or C.ALL_NEUTRAL)
					if ok then
						state.before[id] = nil; state.firstRun[id] = nil
						if #left == 0 then state.backups[id] = nil; state.looks[id] = nil end
						if b.partial then partial = partial + 1 else full = full + 1 end
						if #left > 0 then notes[#notes + 1] = name .. ': 원래 값과 아직 다른 항목 ' .. table.concat(left, ', ') .. ' — 백업은 남겨 두었으니 [원래대로] 를 한 번 더 눌러 보세요.' end
						if note and trim(note) ~= '' then notes[#notes + 1] = name .. ': ' .. trim(note) end
					else
						failed = failed + 1
						notes[#notes + 1] = name .. ': 되돌리지 못했습니다 (' .. tostring(note) .. ') — 백업은 그대로 남아 있으니 다시 눌러 보세요.'
					end
				else
					local ok, note, left = restoreTo(catalog, ph, plainTarget(ph), '네거티브 변환: 중립으로')
					if ok then
						plain = plain + 1; state.looks[id] = nil
						if #left > 0 then notes[#notes + 1] = name .. ': 중립으로 돌아가지 않은 항목 ' .. table.concat(left, ', ') end
					else failed = failed + 1 end
				end
			end
			saveBackups()
			saveLooks()
			props.idle = true
			state.busy = false
			local parts = {}
			if full > 0 then parts[#parts + 1] = full .. '장: 변환 전 상태(백업한 전체 설정)로 되돌림' end
			if partial > 0 then parts[#parts + 1] = partial .. '장: 예전 버전의 백업이라 일부 항목(톤 · 채도 · 세부 · 자르기)만 되돌림' end
			if plain > 0 then parts[#parts + 1] = plain .. '장: 백업 기록이 없어 톤 · 채도 · 세부 · 자르기만 중립으로 (다른 보정은 그대로)' end
			if failed > 0 then parts[#parts + 1] = failed .. '장 실패' end
			if #parts == 0 then parts[1] = '되돌릴 사진이 없습니다.' end
			local msg = table.concat(parts, '\n')
			if #notes > 0 then msg = msg .. '\n' .. table.concat(notes, '\n') end
			say(msg)
		end

		---------------------------------------------------------- controls
		for _, k in ipairs(C.LOOK_KEYS) do
			props:addObserver(k, function() requestPreview() end)
		end
		for _, k in ipairs(C.VALUE_KEYS) do props:addObserver(k, function() valuesMoved() end) end
		for _, k in ipairs({ 'autoExp', 'autoCrop', 'carry', 'python', 'preset', 'amount', 'model', 'presat', 'border', 'verify', 'noSat', 'autoWb', 'useProfile', 'previewSize' }) do
			props:addObserver(k, function(_, key, value) prefs['panel_' .. key] = value end)
		end

		props:addObserver('rot', function()                 -- the result picture of Lightroom's own render is turned by the engine too
			if props.checking and state.refreshCheck then LrTasks.startAsyncTask(state.refreshCheck) end
		end)

		state.redraw = function()
			if state.current then requestPreview()
			elseif props.checking and state.refreshCheck then LrTasks.startAsyncTask(state.refreshCheck) end
		end
		props:addObserver('previewSize', function(_, _, value)    -- the window is built again in the new size, also in the middle of a conversion
			state.size = C.previewSize(value)
			props.sizeNote = ''
			if relayout() then state.redraw()                      -- (the old picture is shown, scaled, until the sharper one is there)
			else props.sizeNote = '다음에 패널을 열 때 적용됩니다' end
		end)
		-- one size up or down; sizes the screen has no room for are passed over
		local function resize(d)
			local at
			for i, s in ipairs(C.PREVIEW_SIZES) do if s.key == state.size.key then at = i end end
			local i = (at or 4) + d
			while C.PREVIEW_SIZES[i] and C.PREVIEW_SIZES[i].w do
				local z = C.previewSize(C.PREVIEW_SIZES[i].key)
				if (z.w - state.size.w) * d > 0 then props.previewSize = C.PREVIEW_SIZES[i].key; return end
				i = i + d
			end
			props.sizeNote = d > 0 and '이 화면에서 가장 큰 크기입니다' or '가장 작은 크기입니다'
		end
		local function turnPreview(d) props.rot = (props.rot + d) % 360 end

		local function toast(msg) if not state.closed then props.toast = msg end end
		props:addObserver('tab', function(_, _, value)
			if props.reviewing and value ~= 'convert' and value ~= 'help' then
				state.reviewTab = value
				prefs.panel_reviewTab = value
			end
			if value == 'preset' then requestThumbs() end
		end)
		-- picking a preset sets its values at once (during review the preview follows); [처음 값으로] returns to the first conversion
		props:addObserver('preset', function(_, _, value)
			if state.silent then return end
			if props.ab then props.ab = false end
			keepStep()
			showPreset(value, 100)
			setLook(state.applied)
			silently('profile', 'standard')
			showCells(true)
			requestThumbs()
		end)
		-- the strength moves every value of the preset by its share; what was changed by hand afterwards stays on top
		props:addObserver('amount', function(_, _, value)
			if state.silent then return end
			if props.ab then props.ab = false end
			local to, from = presetAt(props.preset, value), state.applied
			for k, v in pairs(to) do
				local now = props[k]
				if type(v) == 'number' and type(now) == 'number' and type(from[k]) == 'number' then now = C.within(k, now + v - from[k])
				elseif now == from[k] then now = v end
				if props[k] ~= now then props[k] = now end
			end
			state.applied = to
		end)
		props:addObserver('profile', function(_, _, value)
			if state.silent then return end
			local pr = C.PROFILE_BY_KEY[value]
			if not pr then return end
			keepStep()
			setLook(profileValues(pr.values))
		end)
		-- A/B: show the first-conversion values, and come back to the current ones
		props:addObserver('ab', function(_, _, on)
			if state.silent then return end
			if on then
				if not props.reviewing then silently('ab', false); return end
				state.abSaved = snapshot()
				setLook(state.baseline or presetValues({}))
			elseif state.abSaved then
				local saved = state.abSaved
				state.abSaved = nil
				setLook(saved)
			end
		end)

		local function copySettings()
			state.clip = nonPhoto(snapshot())
			pcall(function() prefs.clip = state.clip end)
			toast('현재 설정을 복사했습니다 (노출 · 색 균형 · 클립 값은 사진마다 달라서 제외).')
		end
		local function pasteSettings()
			local c = state.clip
			if not c then
				local ok, saved = pcall(function() return prefs.clip end)
				if ok and type(saved) == 'table' then c = saved end
			end
			if not c then toast('복사해 둔 설정이 없습니다.'); return end
			keepStep()
			setLook(c)
			toast('복사한 설정을 붙여넣었습니다.')
		end
		local function stepBack(d)
			if not props.reviewing then return end
			if props.ab then props.ab = false end
			keepStep()                                          -- what was changed last and has not been kept yet
			local to = state.steps[state.at + d]
			if not to then return end
			state.at = state.at + d
			setLook(to)
			showPreset(to.ofPreset, to.ofAmount)
			state.applied = to.ofApplied or state.applied
			showCells()
			showSteps()
		end
		local function resetAll()
			if props.ab then props.ab = false end
			keepStep()
			setLook(state.baseline or presetValues({}))
			if state.firstPreset then showPreset(state.firstPreset[1], state.firstPreset[2]); showCells() end
		end
		local function savePreset()
			local name = trim(props.presetName)
			if name == '' then toast('프리셋 이름을 먼저 적어 주세요.'); return end
			local all = copyOf(userPresets())
			if all[name] and LrDialogs.confirm('같은 이름의 프리셋이 있습니다', '"' .. name .. '" 을 지금 보정 값으로 바꿀까요?', '바꾸기', '취소') ~= 'ok' then return end
			all[name] = nonPhoto(snapshot())
			prefs.userPresets = all
			props.presetItems = buildPresetItems()
			showPreset('user:' .. name, 100)
			state.thumbsDone['user:' .. name] = nil
			showCells(true)
			requestThumbs()
			toast('내 프리셋 "' .. name .. '" 을 저장했습니다 (★ 표시).')
		end
		local function deletePreset()
			local key = tostring(props.preset)
			if string.sub(key, 1, 5) ~= 'user:' then toast('삭제할 수 있는 것은 ★ 표시가 있는 내 프리셋뿐입니다.'); return end
			local name = string.sub(key, 6)
			if LrDialogs.confirm('내 프리셋을 삭제할까요?', '"' .. name .. '" 을 목록에서 지웁니다. 되돌릴 수 없습니다. (이미 변환한 사진은 그대로입니다.)', '삭제', '취소') ~= 'ok' then return end
			local all = copyOf(userPresets())
			all[name] = nil
			prefs.userPresets = all
			showPreset('standard', 100)                        -- (the values on the sliders stay)
			props.presetItems = buildPresetItems()
			state.thumbs[key] = nil
			showCells()
			requestThumbs()
			toast('내 프리셋 "' .. name .. '" 을 삭제했습니다.')
		end

		local function nudge(r, dir)
			local v = (tonumber(props[r.key]) or 0) + dir * r.step
			if v < r.min then v = r.min end
			if v > r.max then v = r.max end
			props[r.key] = roundTo(v, 0.01)
		end
		local function resetOne(key)
			if key == 'amount' then props.amount = 100; return end
			local base = state.baseline or C.LOOK_DEFAULTS
			if base[key] == nil then base = C.DETAIL_DEFAULTS end
			if base[key] ~= nil then props[key] = base[key] end
		end

		---------------------------------------------------------- layout
		-- The views are built anew each time the window is (another size, or a picture that stands upright); the values live in `props`.
		local reviewing = bind { key = 'reviewing', object = props }
		local canView = bind { key = 'canView', object = props }
		local idle = bind { key = 'idle', object = props }
		local function column(opts, items)
			local t = copyOf(opts)
			for _, v in ipairs(items) do t[#t + 1] = v end
			return f:column(t)
		end
		local function label(title) return f:static_text { title = title, width = 96, alignment = 'right' } end
		local function small(title, lines) return f:static_text { title = title, width = 300 + state.size.slider, height_in_lines = lines or 2, font = '<system/small>' } end
		local function heading(title) return f:static_text { title = title, font = '<system/bold>' } end
		-- label, < slider > number ↺   (enabled while a photo is under review; r.always: also in between). The number can be typed.
		local function sliderRow(r)
			local on = r.always and true or reviewing
			local whole = string.find(r.fmt, 'd', 1, true) ~= nil
			return f:row {
				spacing = 6,
				label(r.label),
				f:push_button { title = '<', width = 26, enabled = on, action = function() nudge(r, -1) end },
				f:slider { value = bind { key = r.key, object = props }, min = r.min, max = r.max, integral = whole, width = state.size.slider, enabled = on },
				f:push_button { title = '>', width = 26, enabled = on, action = function() nudge(r, 1) end },
				f:edit_field { value = bind { key = r.key, object = props }, min = r.min, max = r.max, precision = whole and 0 or (tonumber(string.match(r.fmt, '%.(%d)f')) or 2),
					increment = r.step, large_increment = r.step * 5, width_in_digits = 5, enabled = on, tooltip = '숫자를 직접 적고 Enter 를 눌러도 됩니다' },
				f:push_button { title = '↺', width = 26, enabled = on, tooltip = '이 값만 처음 값으로', action = function() resetOne(r.key) end },
			}
		end
		local function addRows(items, list)
			for _, r in ipairs(list) do items[#items + 1] = sliderRow(r) end
		end
		local function listOf(source)
			local items = {}
			for _, x in ipairs(source) do items[#items + 1] = { title = x.name, value = x.key } end
			return items
		end

		-- tab_view: if this Lightroom refuses it, stack the groups instead of failing to open the panel
		local function tabsView(items, valueKey)
			local ok, tv = pcall(function()
				local t = { value = bind { key = valueKey, object = props } }
				for _, it in ipairs(items) do
					t[#t + 1] = f:tab_view_item { title = it.title, identifier = it.id, it.view }
				end
				return f:tab_view(t)
			end)
			if ok and tv then return tv end
			log('tab_view unavailable: ' .. tostring(tv))
			local col = {}
			for _, it in ipairs(items) do
				col[#col + 1] = heading('── ' .. it.title .. ' ──')
				col[#col + 1] = it.view
			end
			return column({ spacing = f:control_spacing() }, col)
		end

		local function convertTab()
			return column({ spacing = f:control_spacing() }, {
				f:row { label('컬러 모델'), f:popup_menu { items = listOf(C.COLOR_MODELS), value = bind { key = 'model', object = props }, width = 250 } },
				f:row { f:spacer { width = 100 },
					f:static_text { title = bind { key = 'model', object = props, transform = function(v) local m = C.MODEL_BY_KEY[v]; return m and m.note or '' end },
						width = 200 + state.size.slider, height_in_lines = 3, font = '<system/small>' } },
				f:row { label('기본 채도'),
					f:popup_menu { items = { { title = '1 (낮음)', value = 1 }, { title = '2', value = 2 }, { title = '3 (기본)', value = 3 }, { title = '4', value = 4 }, { title = '5 (높음)', value = 5 } },
						value = bind { key = 'presat', object = props }, width = 120 },
					f:static_text { title = '(Pre-Saturation, 3 = 그대로)' } },
				sliderRow(C.S_BORDER),
				f:row { f:spacer { width = 100 },
					f:checkbox { title = '프레임에 맞춰 자르기', value = bind { key = 'autoCrop', object = props } },
					f:checkbox { title = '자동 노출', value = bind { key = 'autoExp', object = props },
						tooltip = '아주 어두운 사진만 조금 밝게 합니다. 보통 밝기의 사진에는 영향이 없습니다.' } },
				f:row { f:spacer { width = 100 },
					f:checkbox { title = '전용 카메라 프로필 사용 (권장)', value = bind { key = 'useProfile', object = props },
						tooltip = '변환하는 사진의 프로필을 "' .. C.OWN_PROFILE .. '" 로 바꿔 진한 부분의 파랑이 눌리지 않게 합니다. 설치되어 있지 않으면 라이트룸 기본 프로필로 변환합니다.' },
					f:push_button { title = '프로필 설치', enabled = idle,
						tooltip = '라이트룸이 지원하는 모든 카메라용 프로필을 만들어 설치합니다. 설치한 뒤 라이트룸을 껐다 켜야 합니다.',
						action = function() LrTasks.startAsyncTask(installButton) end } },
				f:row { f:spacer { width = 100 },
					f:checkbox { title = '필름 베이스에 화이트밸런스 자동 맞춤 (권장)', value = bind { key = 'autoWb', object = props },
						tooltip = '구멍 사이의 맨 필름(주황색 마스크)이 회색이 되도록 색온도 · 색조 · 노출을 맞춘 뒤 변환합니다. 끄면 사진의 현재 화이트밸런스를 그대로 씁니다.' } },
				f:row { f:spacer { width = 100 },
					f:checkbox { title = '[확인] 뒤 라이트룸 실제 결과를 다시 보여주기', value = bind { key = 'verify', object = props } } },
				f:row { f:spacer { width = 100 },
					f:checkbox { title = '채도를 라이트룸에 적용하지 않기 (색이 어긋날 때)', value = bind { key = 'noSat', object = props } } },
				f:separator { fill_horizontal = 1 },
				f:push_button { title = '변환 시작 (선택한 사진)', width = 330, enabled = idle,
					action = function() LrTasks.startAsyncTask(function() convertSelected(false) end) end },
				f:row {
					f:push_button { title = '선택한 사진 다시 조정', enabled = idle, action = function() LrTasks.startAsyncTask(function() convertSelected(true) end) end },
					f:static_text { title = '(변환한 사진을 그때 값에서 다시 조정)' } },
				f:row {
					f:push_button { title = '선택한 사진 원래대로', enabled = idle, action = function() LrTasks.startAsyncTask(restoreSelected) end },
					f:static_text { title = '(변환 취소 · Unconvert)' } },
				f:row {
					f:push_button { title = '선택한 사진 먼지 제거…', enabled = idle,
						tooltip = '변환이 끝난 사진에서 먼지 · 실 · 긁힌 자국을 찾아 보여 주고, 지운 결과를 새 TIFF 로 저장합니다. 원본은 바뀌지 않습니다.',
						action = function() LrTasks.startAsyncTask(dustSelected) end },
					f:static_text { title = '(먼지 · 스크래치 · 새 파일로 저장)' } },
			})
		end

		local choosable = bind { key = 'checking', object = props, transform = function(v) return not v end }      -- also before the start
		-- Preset tab: every preset as a small picture of this photo, one click to use it, one slider for how strong it is
		local function presetTab()
			local cell = state.cell
			local note = bind { key = 'preset', object = props, transform = function(v)
				v = tostring(v)
				if string.sub(v, 1, 5) == 'user:' then return '★ ' .. string.sub(v, 6) .. ': 저장해 둔 내 프리셋입니다.' end
				local pr = C.PRESET_BY_KEY[v]
				return pr and (pr.name .. ': ' .. pr.note) or ''
			end }
			local t = { f:static_text { font = '<system/bold>', width = 300 + state.size.slider, title = bind { key = 'reviewing', object = props, transform = function(v)
				return v and '이름을 누르면 바로 적용됩니다' or '여기서 고른 프리셋으로 시작합니다 (그림은 변환을 시작하면 나옵니다)'
			end } } }
			for r = 1, CELLS / cell.cols do
				local row = { spacing = cell.gap }
				for c = 1, cell.cols do
					local i = (r - 1) * cell.cols + c
					row[#row + 1] = f:column { spacing = 2,
						f:picture { value = bind { key = 'cellPic' .. i, object = props }, width = cell.w, height = cell.h, place_horizontal = 0.5,
							visible = bind { key = 'cellOn' .. i, object = props } },
						f:push_button { title = bind { key = 'cellTitle' .. i, object = props }, width = cell.room,
							visible = bind { key = 'cellOn' .. i, object = props }, enabled = choosable,
							action = function()
								local key = state.cells[i]
								if not key then return end
								if key == props.preset then                     -- once more: the preset as it is, without later changes
									keepStep()
									showPreset(key, 100)
									setLook(state.applied)
								else props.preset = key end
							end } }
				end
				t[#t + 1] = f:row(row)
			end
			local more = bind { key = 'morePages', object = props }
			local function turn(d) props.presetPage = (tonumber(props.presetPage) or 1) + d; showCells(); requestThumbs() end
			t[#t + 1] = f:row { spacing = 6,
				f:push_button { title = '◀ 이전', visible = more, action = function() turn(-1) end },
				f:static_text { title = bind { key = 'pageText', object = props }, width = 150, alignment = 'center', visible = more },
				f:push_button { title = '다음 ▶', visible = more, action = function() turn(1) end } }
			t[#t + 1] = sliderRow(C.S_AMOUNT)
			t[#t + 1] = f:static_text { title = note, width = 300 + state.size.slider, height_in_lines = 2, font = '<system/small>' }
			t[#t + 1] = f:separator { fill_horizontal = 1 }
			t[#t + 1] = f:row { label('내 프리셋'),
				f:edit_field { value = bind { key = 'presetName', object = props }, width_in_chars = 12 },
				f:push_button { title = '지금 보정 저장', enabled = reviewing, tooltip = '이름을 적고 누르면 ★ 표시로 목록에 들어갑니다 (노출 · 노랑 ↔ 파랑 · 마젠타 ↔ 초록 · 클립은 사진마다 달라서 빠집니다)', action = function() LrTasks.startAsyncTask(savePreset) end },
				f:push_button { title = '삭제', tooltip = '지금 고른 ★ 프리셋을 지웁니다', action = function() LrTasks.startAsyncTask(deletePreset) end } }
			t[#t + 1] = f:static_text { title = bind { key = 'toast', object = props }, width = 300 + state.size.slider, font = '<system/small>' }
			return column({ spacing = 4 }, t)
		end

		-- Edit tab: what is used for nearly every photo comes first, the shape of the curve below it
		local function editTab()
			local t = { f:row { label('프리셋'),
					f:popup_menu { items = bind { key = 'presetItems', object = props }, value = bind { key = 'preset', object = props }, width = 200, enabled = choosable },
					f:push_button { title = '그림으로 고르기', action = function() props.tab = 'preset' end } },
				sliderRow(C.S_AMOUNT),
				f:separator { fill_horizontal = 1 },
				heading('자주 쓰는 보정') }
			addRows(t, C.S_MAIN)
			t[#t + 1] = f:separator { fill_horizontal = 1 }
			t[#t + 1] = f:row { label('톤 프로필'), f:popup_menu { items = listOf(C.PROFILES), value = bind { key = 'profile', object = props }, width = 250 } }
			addRows(t, C.S_TONE)
			t[#t + 1] = f:row { f:spacer { width = 100 },
				f:checkbox { title = '밝은 곳 부드럽게', value = bind { key = 'softHi', object = props }, enabled = reviewing },
				f:checkbox { title = '어두운 곳 부드럽게', value = bind { key = 'softLo', object = props }, enabled = reviewing } }
			t[#t + 1] = f:separator { fill_horizontal = 1 }
			t[#t + 1] = f:row { label('다른 사진에'),
				f:push_button { title = '복사', enabled = reviewing, action = copySettings },
				f:push_button { title = '붙여넣기', enabled = reviewing, action = pasteSettings },
				f:checkbox { title = '다음 사진에도 현재 값 유지', value = bind { key = 'carry', object = props } } }
			t[#t + 1] = f:static_text { title = bind { key = 'toast', object = props }, width = 300 + state.size.slider, height_in_lines = 2, font = '<system/small>' }
			return column({ spacing = 3 }, t)
		end

		local function colorTab()
			local t = { heading('중간톤') }
			addRows(t, C.balanceRows('md'))
			t[#t + 1] = heading('밝은 곳')
			addRows(t, C.balanceRows('hi', true))
			t[#t + 1] = heading('어두운 곳')
			addRows(t, C.balanceRows('sh', true))
			t[#t + 1] = heading('끝을 얼마나 잘라낼지 (클립)')
			addRows(t, C.S_CLIP)
			return column({ spacing = 3 }, t)
		end

		-- Detail tab (Lightroom's own settings; applied at [확인])
		local function detailTab()
			local t = {}
			addRows(t, C.S_DETAIL)
			t[#t + 1] = small('라이트룸 자신의 현상 설정으로 들어가며 [확인] 때 사진에 적용됩니다. 패널 미리보기에는 보이지 않지만, [확인] 뒤에 나오는 실제 결과 화면에서 볼 수 있고 거기서 [다시 조정] 으로 고칠 수 있습니다. '
				.. '시작 값은 라이트룸 RAW 기본(선명도 25 · 반경 1.0 · 색 노이즈 25)입니다. 변환 전에 이 값들을 손봐 둔 사진은 [확인] 때 이 값으로 바뀝니다.', 5)
			return column({ spacing = 3 }, t)
		end

		local function helpTab()
			return column({ spacing = f:control_spacing() }, {
				heading('변환 순서'),
				small('디지털 카메라로 찍은 컬러 네거티브 스캔(RAW)용입니다.\n'
					.. '1. 필름 가장자리의 구멍(퍼포레이션)이 사진의 위쪽이나 아래쪽 가장자리에 6개 이상 보여야 합니다 (양쪽 다 보이면 더 정확하고, 조금 잘린 것은 괜찮습니다). 구멍으로 새어 나온 빛으로 화이트밸런스를, 구멍 사이의 필름 여백으로 필름 베이스 색을 잡기 때문입니다.\n'
					.. '2. 그림 부분(프레임)은 필름 구멍의 위치와 35mm 규격(24 × 36mm)으로 찾아 자릅니다. 어긋나면 "프레임에 맞춰 자르기" 를 끄고 라이트룸 자르기 도구로 직접 자르세요. 자르기 여백은 자르기 경계를 안쪽으로 더 줄입니다.\n'
					.. '3. [변환 시작] 을 누르면 사진마다 분석한 뒤 프리셋 탭으로 넘어갑니다. 마음에 드는 느낌을 고르고 Edit 탭에서 다듬은 다음 [확인] 을 눌러야 그 사진에 적용되고 다음 사진으로 넘어갑니다.', 12),
				heading('알아 두기'),
				small('미리보기는 라이트룸이 실제로 적용할 커브를 계산한 화면입니다 (채도는 HSL 로 들어가며 근사). [확인] 을 누르기 전에는 사진에 아무것도 적용하지 않고, 누른 뒤에는 라이트룸이 실제로 그린 결과를 한 번 더 보여 줍니다.\n'
					.. '확인 후 라이트룸의 노출 · 대비 · 하이라이트 · 섀도 · 화이트 · 블랙 슬라이더는 반대로 동작합니다 (톤 커브로 반전하기 때문). 톤 조절은 이 패널에서 하세요.\n'
					.. '최고 화질의 파일(파랑 복원 포함)은 파일 > 내보내기 > "네거티브 → 포지티브 변환" 을 쓰세요.', 8),
				f:separator { fill_horizontal = 1 },
				f:row { label('Python 명령'),
					f:edit_field { value = bind { key = 'python', object = props }, width_in_chars = 24 },
					f:static_text { title = '비우면 자동' } },
				small('버전 v' .. C.VERSION .. ' · 문제가 생기면 README 의 "문제 해결" 을 봐 주세요.', 2),
			})
		end

		-- the buttons under the picture mean something else while Lightroom's own result is looked at
		local function decide(title, titleChecking, width, value, valueChecking)
			return f:push_button { title = bind { key = 'checking', object = props, transform = function(v) return v and titleChecking or title end }, width = width, enabled = canView,
				action = function()
					if props.checking then state.checkDecision = valueChecking elseif props.reviewing then state.decision = value end
				end }
		end

		local function buildContents()
			local z = state.size
			local w, h = z.w, z.h
			if state.upright then w, h = z.pw, z.ph end
			state.shape = { w = w, h = h }                            -- what the window has now
			-- the small pictures of the presets: as wide as the tab allows, not higher than the left side of the window
			do
				local cols = (w >= h and state.size.w > 700) and 4 or 5
				local room = math.floor((300 + z.slider - (cols - 1) * 8) / cols)
				local ch = math.min(w >= h and room / 1.5 or room * 1.5, (h + 90) / (CELLS / cols) - 30)
				state.cell = { cols = cols, gap = 8, room = room, w = math.floor(ch * w / h + 0.5), h = math.floor(ch + 0.5) }
			end
			showCells()
			local side = math.max(480, w)
			local sizeItems = {}
			for _, s in ipairs(C.PREVIEW_SIZES) do sizeItems[#sizeItems + 1] = { title = s.name, value = s.key } end
			local frame = f:picture { value = bind { key = 'previewPath', object = props }, width = w, height = h, place_horizontal = 0.5 }
			return f:column {
				bind_to_object = props,
				spacing = f:control_spacing(),
				fill_horizontal = 1,
				f:row {
					spacing = f:control_spacing(),
					f:column {
						spacing = 8,
						f:row {                                                     -- at the top: within reach even if the window is taller than the screen
							spacing = 6,
							f:static_text { title = '패널 크기' },
							f:push_button { title = '－', width = 30, tooltip = '패널을 한 단계 작게', action = function() resize(-1) end },
							f:push_button { title = '＋', width = 30, tooltip = '패널을 한 단계 크게 (조정하는 중에도 됩니다)', action = function() resize(1) end },
							f:popup_menu { items = sizeItems, value = bind { key = 'previewSize', object = props }, width = 170 },
							f:static_text { title = bind { key = 'sizeNote', object = props }, width = 170, font = '<system/small>' },
						},
						f:static_text { title = bind { key = 'status', object = props }, width = side, height_in_lines = side < 700 and 5 or 4 },
						frame,
						f:static_text { title = bind { key = 'title', object = props }, width = side, alignment = 'center' },
						f:row {
							spacing = 6,
							f:checkbox { title = '처음 값 보기 (A/B)', value = bind { key = 'ab', object = props }, enabled = reviewing },
							f:push_button { title = '실행 취소', enabled = bind { key = 'canUndo', object = props }, tooltip = '보정을 한 단계 전으로', action = function() stepBack(-1) end },
							f:push_button { title = '다시 실행', enabled = bind { key = 'canRedo', object = props }, action = function() stepBack(1) end },
							f:push_button { title = '처음 값으로', enabled = reviewing, tooltip = '모든 슬라이더를 이 사진의 처음 값으로', action = resetAll },
						},
						f:row {
							spacing = 6,
							f:push_button { title = '↶ 왼쪽', tooltip = '미리보기를 왼쪽으로 90° 돌립니다 (사진 자체는 그대로)', enabled = canView, action = function() turnPreview(-90) end },
							f:push_button { title = '↷ 오른쪽', tooltip = '미리보기를 오른쪽으로 90° 돌립니다 (사진 자체는 그대로)', enabled = canView, action = function() turnPreview(90) end },
							f:push_button { title = '크게 보기', tooltip = '더 크고 자세한 미리보기 창을 엽니다', enabled = canView, action = function() LrTasks.startAsyncTask(openBig) end },
						},
						f:row {
							spacing = 6,
							decide('확인 · 적용하고 다음으로', '결과 좋음 · 다음으로', 170, 'ok', 'next'),
							decide('이 사진 건너뛰기', '다시 조정', 120, 'skip', 'again'),
							decide('중단', '이 사진 변환 취소', 130, 'stop', 'skip'),
						},
					},
					tabsView({
						{ title = 'Convert', id = 'convert', view = convertTab() },
						{ title = '프리셋', id = 'preset', view = presetTab() },
					{ title = 'Edit', id = 'edit', view = editTab() },
						{ title = '색 균형', id = 'color', view = colorTab() },
						{ title = '세부 설정', id = 'detail', view = detailTab() },
						{ title = '도움말', id = 'help', view = helpTab() },
					}, 'tab'),
				},
			}, w, h
		end

		-- The window is shown until the user closes it. relayout() closes it too, to build it again in another size or shape: the photo being
		-- adjusted, its values and a running conversion are not touched by that.
		local function present()
			if state.nextPath then props.previewPath, state.nextPath = state.nextPath, nil end
			state.relayout = false
			state.windows = (state.windows or 0) + 1
			local mine = state.windows
			local contents, w, h = buildContents()
			log('window ' .. w .. ' x ' .. h .. ' (' .. tostring(props.previewSize) .. ')')
			LrDialogs.presentFloatingDialog(_PLUGIN, {
				title = '네거티브 변환 · v' .. C.VERSION,
				contents = contents,
				blockTask = true,
				save_frame = 'NegConvertPanel9_' .. w .. 'x' .. h,          -- one remembered position per size: an old, smaller frame must not cut the new one off
				onShow = function(window)
					state.window, state.shown = window, true
					if state.again then state.again = false; relayout() end
					requestThumbs()                                  -- (their size may be another one now)
				end,
				windowWillClose = function()
					if mine ~= state.windows then return end                 -- (said late, the next window is there already)
					state.window = nil
					if state.relayout then return end
					state.closed = true
					if not state.decision then state.decision = 'stop' end
				end,
			})
		end
		repeat
			local okP, errP = LrTasks.pcall(present)
			if not okP then
				log('the window could not be shown: ' .. tostring(errP))
				state.relayout = false
				LrDialogs.message('네거티브 변환 패널을 열지 못했습니다', shortErr(errP))
			end
			if state.relayout and state.hold then                   -- another window is open meanwhile, see aside()
				state.away = true
				while state.hold do LrTasks.sleep(0.05) end
				state.away = false
			end
		until not state.relayout
		if C.DUST then C.DUST.aside = nil end
		-- the dialog is closed: let a running conversion finish tidying up before the property table goes away
		state.closed = true
		if not state.decision then state.decision = 'stop' end
		local waited = 0
		while (state.busy or state.worker or state.noting or state.thumbWorker) and waited < 600 do LrTasks.sleep(0.1); waited = waited + 1 end
		C.stopLive()
		for _, p in ipairs(state.previews) do LrFileUtils.delete(p) end
		for _, p in ipairs(state.thumbFiles) do LrFileUtils.delete(p) end
	end)
end

LrTasks.startAsyncTask(showPanel)
