--[[ 먼지 · 스크래치 제거 (변환이 끝난 사진용)
     필름 스캐너의 먼지 제거(iSRD, Digital ICE)는 적외선으로 먼지를 따로 찍습니다. 카메라 RAW 에는 적외선 채널이 없어서,
     여기서는 완성된 사진에서 "주변보다 밝고 작거나 가는 것"을 찾아(neg_convert.py, find_dust) 주변 무늬로 메웁니다(heal_dust).
     라이트룸은 플러그인이 사진의 화소를 직접 고치는 방법을 주지 않으므로, 결과는 새 TIFF(원본 옆 positive 폴더)로 저장해 카탈로그에 추가합니다.
     원본 사진과 그 현상 설정은 바꾸지 않습니다.
     메뉴(DustRemoval.lua)와 변환 패널(NegPanel.lua)이 함께 씁니다.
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
local LrProgressScope   = import 'LrProgressScope'
local LrLogger          = import 'LrLogger'
local LrPrefs           = import 'LrPrefs'

local bind = LrView.bind
local logger = LrLogger('NegConvert')
logger:enable('logfile')
local function log(msg) logger:info('dust: ' .. tostring(msg)) end

local TITLE = '먼지 · 스크래치 제거'
local STRENGTHS = {
	{ title = '약하게 (확실한 것만)', value = 'weak' },
	{ title = '보통', value = 'normal' },
	{ title = '강하게 (사진 속 물체도 잡힐 수 있음)', value = 'strong' },
}

math.randomseed(os.time())
local TOKEN = 'd' .. tostring(math.random(10000, 99999))
local Dust = { busy = false }

---------------------------------------------------------------- helpers (the same small ones as in NegPanel.lua)
local function isAscii(s) return not string.find(s, '[\128-\255]') end

local function trim(s)
	s = string.gsub(tostring(s or ''), '^%s+', '')
	s = string.gsub(s, '%s+$', '')
	return s
end

local function shortErr(e)
	e = string.gsub(tostring(e or ''), '[\r\n]+', ' ')
	if #e > 400 then e = string.sub(e, 1, 400) .. '…' end
	return e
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

local function shell(cmd)
	local line = cmd
	if WIN_ENV then line = '"' .. cmd .. '"' end
	log('execute: ' .. line)
	local code = LrTasks.execute(line)
	log('exit code: ' .. tostring(code))
	return code
end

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
	for _, cand in ipairs(list) do
		if shell(cand .. ' -c "import numpy, cv2"') == 0 then
			resolvedPython = { key = key, cmd = cand }
			return cand
		end
	end
	return nil
end

local engineLocked = false
local function engineNow(lines, pythonField)
	local dir = workDir()
	local python = pythonCommand(pythonField)
	if not python then return nil, 'Python 을 찾지 못했습니다. 변환 패널 도움말 탭의 "Python 명령" 칸에 python.exe 전체 경로를 적어 주세요 (numpy · OpenCV 필요).' end
	local engine, err = engineFile(dir)
	if not engine then return nil, err end
	local jobPath = LrPathUtils.child(dir, 'lrjob_' .. TOKEN .. '.txt')
	local logPath = LrPathUtils.child(dir, 'lrlog_' .. TOKEN .. '.txt')
	local resultPath = LrPathUtils.child(dir, 'lrresult_' .. TOKEN .. '.txt')
	LrFileUtils.delete(resultPath)
	LrFileUtils.delete(logPath)
	local f, ferr = io.open(jobPath, 'wb')
	if not f then return nil, '작업 파일을 쓰지 못했습니다: ' .. tostring(ferr) end
	f:write(table.concat(lines, '\n') .. '\nresult=' .. resultPath .. '\ncachedir=' .. dir .. '\n')
	f:close()
	local code = shell(python .. ' ' .. quote(engine) .. ' --job ' .. quote(jobPath) .. ' > ' .. quote(logPath) .. ' 2>&1')
	local text = readFile(resultPath)
	if not text then
		local lg = readFile(logPath) or '(로그 없음)'
		return nil, '변환 엔진이 실패했습니다 (종료 코드 ' .. tostring(code) .. '):\n' .. string.sub(lg, math.max(1, #lg - 600))
	end
	local line = string.match(text, '[^\r\n]+')
	local row = line and split(line, '\t') or {}
	if row[2] ~= 'ok' then return nil, row[3] or '알 수 없는 오류' end
	return row
end

-- one engine run at a time; returns the result row or nil, reason
local function engine(lines, pythonField)
	while engineLocked do LrTasks.sleep(0.05) end
	engineLocked = true
	local row, err
	local ok, e1 = LrTasks.pcall(function() row, err = engineNow(lines, pythonField) end)
	engineLocked = false
	if not ok then return nil, shortErr(e1) end
	return row, err
end

---------------------------------------------------------------- Lightroom
-- is this photo a positive already? (a converted RAW carries tone curves that run downwards)
local function isPositive(photo)
	local format = photo:getRawMetadata('fileFormat')
	if format ~= 'RAW' and format ~= 'DNG' then return true end
	local ok, s = LrTasks.pcall(function() return photo:getDevelopSettings() end)
	if not ok or type(s) ~= 'table' then return false end
	for _, k in ipairs({ 'ToneCurvePV2012Green', 'ToneCurvePV2012', 'ExtendedToneCurvePV2012Green', 'ExtendedToneCurvePV2012' }) do
		local c = s[k]
		if type(c) == 'table' and #c >= 4 and (tonumber(c[2]) or 0) > (tonumber(c[#c]) or 0) then return true end
	end
	return false
end

-- the finished photo as Lightroom shows it: full size, 16 bit, with the photo's own metadata
local function renderFull(photo, n)
	local dir = LrPathUtils.child(workDir(), 'dust_' .. TOKEN .. '_' .. n)
	LrFileUtils.createAllDirectories(dir)
	for p in LrFileUtils.files(dir) do LrFileUtils.delete(p) end
	local settings = {
		LR_exportServiceProvider = 'com.adobe.ag.export.file',
		LR_export_destinationType = 'specificFolder',
		LR_export_destinationPathPrefix = dir,
		LR_export_useSubfolder = false,
		LR_collisionHandling = 'overwrite',
		LR_reimportExportedPhoto = false,
		LR_format = 'TIFF',
		LR_tiff_compressionMethod = 'compressionMethod_None',
		LR_export_colorSpace = 'ProPhotoRGB',
		LR_export_bitDepth = 16,
		LR_size_doConstrain = false,
		LR_outputSharpeningOn = false,
		LR_minimizeEmbeddedMetadata = false,
		LR_useWatermark = false,
		LR_extensionCase = 'lowercase',
	}
	local okS, session = LrTasks.pcall(LrExportSession, { photosToExport = { photo }, exportSettings = settings })
	if not okS then return nil, dir, '내보내기 세션을 만들지 못했습니다: ' .. shortErr(session) end
	local ok, err = LrTasks.pcall(function() session:doExportOnCurrentTask() end)
	if not ok then return nil, dir, '사진을 렌더링하지 못했습니다: ' .. shortErr(err) end
	for p in LrFileUtils.files(dir) do
		if string.find(string.lower(p), '%.tiff?$') then return p, dir end
	end
	return nil, dir, '렌더링한 파일을 찾지 못했습니다. 원본 파일이 연결되어 있는지 확인해 주세요.'
end

local function addToCatalog(catalog, path)
	local lastErr
	for attempt = 1, 4 do
		local ok, res = LrTasks.pcall(function()
			return catalog:withWriteAccessDo('먼지 제거한 사진 추가', function() catalog:addPhoto(path) end, { timeout = 20 })
		end)
		if ok and (res == nil or res == 'executed') then return true end
		lastErr = ok and ('카탈로그 쓰기 권한을 얻지 못했습니다 (' .. tostring(res) .. ')') or shortErr(res)
		log('addPhoto try ' .. attempt .. ' failed: ' .. tostring(lastErr))
		if attempt < 4 then LrTasks.sleep(1.5) end
	end
	return false, lastErr
end

-- <original>/positive/<name>_clean.tif, with a number when that one exists (nothing is ever overwritten)
local function freeName(photo)
	local src = photo:getRawMetadata('path')
	local folder = LrPathUtils.parent(src)
	if LrPathUtils.leafName(folder) ~= 'positive' then folder = LrPathUtils.child(folder, 'positive') end
	LrFileUtils.createAllDirectories(folder)
	if not LrFileUtils.exists(folder) then return nil, '저장할 폴더를 만들지 못했습니다: ' .. folder end
	local stem = LrPathUtils.removeExtension(LrPathUtils.leafName(src))
	for n = 1, 999 do
		local p = LrPathUtils.child(folder, stem .. '_clean' .. (n > 1 and tostring(n) or '') .. '.tif')
		if not LrFileUtils.exists(p) then return p end
	end
	return nil, '같은 이름의 파일이 너무 많습니다: ' .. folder
end

---------------------------------------------------------------- the numbers to leave alone: "3, 7, 12-15"
-- returns set size, text for the engine, first piece that was not understood
local function readSkip(text, count)
	local seen, list, bad = {}, {}, nil
	text = string.gsub(tostring(text or ''), '%s*[%-~]%s*', '-')
	for piece in string.gmatch(text, '[^,;%s]+') do
		local a, b = string.match(piece, '^(%d+)%-(%d+)$')
		if not a then a = string.match(piece, '^(%d+)$'); b = a end
		a, b = tonumber(a), tonumber(b)
		if not a or a < 1 or b < a or b > count then
			bad = bad or piece
		else
			for i = a, b do if not seen[i] then seen[i] = true; list[#list + 1] = i end end
		end
	end
	return #list, table.concat(list, ','), bad
end
Dust.readSkip = readSkip

local function canvasSize()
	local okS, Screen = pcall(require, 'Screen')
	if not (okS and type(Screen) == 'table') then
		local okL, chunk = pcall(loadfile, LrPathUtils.child(_PLUGIN.path, 'Screen.lua'))
		if okL and chunk then okS, Screen = pcall(chunk) end
	end
	local W, H
	if okS and type(Screen) == 'table' then W, H = Screen.space(workDir()) end
	if not W then return 1100, 620 end
	return math.floor(math.max(900, math.min(1600, W * 0.62))), math.floor(math.max(480, math.min(1000, H * 0.9 - 260)))
end

---------------------------------------------------------------- one photo: find, look, decide
-- returns 'save' | 'skip' | 'stop', numbers to leave alone, how many places are healed
local function review(ctx, job)
	local prefs, f = job.prefs, LrView.osFactory()
	local cw, ch = canvasSize()
	local p = LrBinding.makePropertyTable(ctx)
	local seq, pictures = 0, {}
	p.strength = job.strength
	p.skip, p.page, p.ready, p.rest = '', 0, false, false
	p.path, p.head, p.view, p.left = job.placeholder, '', '', ''

	local function pageName(i)
		if i == 0 then return '전체 사진: 찾은 곳 (번호는 눈에 띄는 순서)' end
		if i == 1 then return '전체 사진: 지운 결과' end
		return '확대 ' .. (i - 1) .. '/' .. p.pages .. ': 왼쪽이 지우기 전, 오른쪽이 지운 뒤'
	end
	local function show(i)
		if not p.ready then return end
		local last = (p.count or 0) > 0 and 1 + p.pages or 0
		if i < 0 then i = last elseif i > last then i = 0 end
		p.page = i
		p.path = p.prefix .. '_' .. i .. '.jpg'
		p.view = pageName(i)
	end
	local function tally()
		if not p.ready then return end
		local n, _, bad = readSkip(p.skip, p.count)
		p.left = bad and ('"' .. bad .. '" 는 1~' .. p.count .. ' 사이의 번호가 아닙니다')
			or (p.count == 0 and '지울 곳이 없습니다' or (p.count .. '곳 중 ' .. (p.count - n) .. '곳을 지웁니다'))
	end
	-- "my" is given out when the search is asked for, not when it starts: only the last one asked for may show its result
	local function find(my)
		if my ~= seq then return false end
		p.ready, p.problem = false, nil
		p.head = job.name .. ' — 먼지를 찾는 중…'
		p.left = ''
		local prefix = LrPathUtils.child(workDir(), 'dustpic_' .. TOKEN .. '_' .. job.n .. '_' .. my)
		pictures[#pictures + 1] = prefix
		local row, err = engine({ 'mode=dust', 'strength=' .. p.strength, 'pw=' .. cw, 'ph=' .. ch,
			'item=' .. job.render .. '\t' .. prefix .. '\t' .. TOKEN .. '_' .. job.n .. '_' .. my }, job.python)
		if my ~= seq then return false end                                  -- another strength was chosen meanwhile
		if not row then
			p.problem = tostring(err)
			p.head = job.name .. ' — ' .. p.problem
			return false, err
		end
		p.count, p.pages, p.shown, p.prefix = tonumber(row[4]) or 0, tonumber(row[5]) or 0, tonumber(row[6]) or 0, prefix
		job.places = TOKEN .. '_' .. job.n .. '_' .. my
		p.skip = ''
		p.ready = true
		p.head = job.name .. ' — ' .. (p.count == 0 and '먼지로 보이는 것을 찾지 못했습니다' or (p.count .. '곳을 찾았습니다'))
			.. (p.shown < p.count and (' (확대 목록에는 눈에 띄는 ' .. p.shown .. '곳까지)') or '')
		show(p.count > 0 and 2 or 0)
		tally()
		return true
	end
	local function tidy()
		for _, prefix in ipairs(pictures) do
			for i = 0, 12 do LrFileUtils.delete(prefix .. '_' .. i .. '.jpg') end
		end
	end

	seq, job.searches = 1, 1
	local ok, err = find(1)
	if not ok then tidy(); return 'fail', err end
	if job.quiet then
		tidy()
		return p.count > 0 and 'save' or 'skip', '', p.count
	end

	p:addObserver('strength', function(_, _, value)
		prefs.dust_strength = value
		job.strength = value
		p.ready = false                                                    -- at once: the result on the screen no longer belongs to the choice
		p.left = ''
		seq = seq + 1
		local my = seq
		LrTasks.startAsyncTask(function() find(my) end)
	end)
	p:addObserver('skip', tally)

	local decision, skip, healed
	local function ask() while not decision do
		local answer = LrDialogs.presentModalDialog({
			title = TITLE .. (job.total > 1 and (' (' .. job.n .. '/' .. job.total .. ')') or ''),
			contents = f:column {
				bind_to_object = p,
				spacing = f:control_spacing(),
				f:static_text { title = bind { key = 'head', object = p }, width = cw, font = '<system/bold>' },
				f:picture { value = bind { key = 'path', object = p }, width = cw, height = ch },
				f:row {
					spacing = f:control_spacing(),
					f:push_button { title = '◀ 이전 그림', action = function() show(p.page - 1) end },
					f:push_button { title = '다음 그림 ▶', action = function() show(p.page + 1) end },
					f:push_button { title = '전체 사진', action = function() show(p.page == 0 and 1 or 0) end },
					f:static_text { title = bind { key = 'view', object = p }, width = cw - 330 },
				},
				f:row {
					spacing = f:control_spacing(),
					f:static_text { title = '세기' },
					f:popup_menu { items = STRENGTHS, value = bind { key = 'strength', object = p }, width = 250 },
					f:static_text { title = '    지우지 않을 번호' },
					f:edit_field { value = bind { key = 'skip', object = p }, immediate = true, width_in_chars = 24,
						tooltip = '사진 속 물체(잎, 불빛, 무늬)가 잡혔으면 그 번호를 적으세요. 예: 3, 7, 12-15' },
					f:static_text { title = bind { key = 'left', object = p }, width = 330 },
				},
				f:checkbox { title = '남은 사진은 이 창을 띄우지 않고 같은 세기로 처리', value = bind { key = 'rest', object = p }, visible = job.n < job.total },
				f:static_text {
					title = '카메라로 찍은 필름에는 적외선 정보가 없어서, 먼지를 모양으로 찾습니다. 큰 번호 목록에서 사진 속 물체가 섞였는지 확인하고 "지우지 않을 번호"에 적어 주세요. '
						.. '원본은 그대로 두고, 먼지를 지운 16비트 TIFF 를 원본 옆 positive 폴더에 새로 저장합니다.',
					width = cw, height_in_lines = 2, font = '<system/small>' },
			},
			actionVerb = '지우고 새 파일로 저장',
			cancelVerb = job.total > 1 and '모두 중단' or '취소',
			otherVerb = job.total > 1 and '이 사진 건너뛰기' or nil,
		})
		if answer == 'other' then
			decision = 'skip'
		elseif answer ~= 'ok' then
			decision = 'stop'
		elseif not p.ready then
			LrDialogs.message(TITLE, p.problem or '아직 먼지를 찾는 중입니다. 결과가 나온 뒤에 저장해 주세요.', p.problem and 'warning' or 'info')
		else
			local n, list, bad = readSkip(p.skip, p.count)
			if bad then
				LrDialogs.message(TITLE, '지우지 않을 번호 "' .. bad .. '" 를 이해하지 못했습니다. 1~' .. p.count .. ' 사이의 번호를 쉼표로 나누어 적어 주세요 (예: 3, 7, 12-15).', 'info')
			elseif p.count - n == 0 then
				decision = 'skip'
			else
				decision, skip, healed = 'save', list, p.count - n
			end
		end
	end end
	if Dust.aside then Dust.aside(ask) else ask() end                       -- (the panel, if it is open, would cover the window)
	seq = seq + 1                                                          -- a search that is still running must not touch the table any more
	while engineLocked do LrTasks.sleep(0.05) end
	job.rest = p.rest
	job.searches = seq
	tidy()
	return decision, skip or '', healed or 0
end

---------------------------------------------------------------- the whole run (call it inside a task). returns a text that says what was done
local function runNow(opts)
	local catalog = LrApplication.activeCatalog()
	local prefs = LrPrefs.prefsForPlugin()
	local photos = {}
	for _, ph in ipairs(catalog:getTargetPhotos() or {}) do
		if ph:getRawMetadata('fileFormat') ~= 'VIDEO' then photos[#photos + 1] = ph end
	end
	if #photos == 0 then return '먼지를 지울 사진을 먼저 선택하세요.' end
	local good, plain = {}, 0
	for _, ph in ipairs(photos) do
		if isPositive(ph) then good[#good + 1] = ph else plain = plain + 1 end
	end
	if plain > 0 then
		local answer = LrDialogs.confirm('아직 변환하지 않은 네거티브가 ' .. plain .. '장 있습니다',
			'먼지 찾기는 변환이 끝난 사진(포지티브)에서만 제대로 동작합니다. 먼저 네거티브 변환 패널에서 변환해 주세요.',
			#good > 0 and ('변환한 ' .. #good .. '장만 처리') or '그래도 처리', '취소', #good > 0 and '모두 처리' or nil)
		if answer == 'cancel' then return '먼지 제거를 취소했습니다.' end
		if answer == 'other' or #good == 0 then good = photos end
	end
	photos = good

	local strength = prefs.dust_strength
	if strength ~= 'weak' and strength ~= 'strong' then strength = 'normal' end
	local done, places, skipped, notes, folder, quiet, stopped = 0, 0, 0, {}, nil, false, false
	LrFunctionContext.callWithContext('NegConvertDust', function(ctx)
		local progress = LrProgressScope({ title = TITLE, functionContext = ctx })
		for n, ph in ipairs(photos) do
			if progress:isCanceled() then stopped = true end
			if stopped then break end
			local name = tostring(ph:getFormattedMetadata('fileName') or '사진')
			progress:setPortionComplete(n - 1, #photos)
			progress:setCaption(name .. ' (' .. n .. '/' .. #photos .. ')')
			local render, dir, err = renderFull(ph, n)
			local searches = 0
			if not render then
				notes[#notes + 1] = name .. ': ' .. tostring(err)
			else
				local job = { n = n, total = #photos, name = name, render = render, strength = strength, quiet = quiet, python = opts.python or prefs.panel_python,
					prefs = prefs, placeholder = LrPathUtils.child(_PLUGIN.path, 'placeholder.png') }
				local decision, skip, healed = review(ctx, job)
				strength, searches = job.strength, job.searches or 0
				quiet = quiet or job.rest or false
				if decision == 'stop' then
					stopped = true
				elseif decision == 'skip' then
					skipped = skipped + 1
				elseif decision == 'fail' then
					notes[#notes + 1] = name .. ': ' .. tostring(skip)
				else
					local target, terr = freeName(ph)
					local row
					if target then row, terr = engine({ 'mode=dustsave', 'skip=' .. skip, 'item=' .. render .. '\t' .. target .. '\t' .. job.places }, job.python) end
					if not row then
						notes[#notes + 1] = name .. ': 저장하지 못했습니다 (' .. tostring(terr) .. ')'
					else
						done, places, folder = done + 1, places + healed, LrPathUtils.parent(target)
						log(name .. ': ' .. healed .. ' places healed (' .. strength .. ') -> ' .. target)
						local added, aerr = addToCatalog(catalog, target)
						if not added then notes[#notes + 1] = name .. ': 파일은 저장했지만 카탈로그에 추가하지 못했습니다 (' .. tostring(aerr) .. '). 직접 가져와 주세요: ' .. target end
					end
				end
			end
			for p in LrFileUtils.files(dir) do LrFileUtils.delete(p) end
			LrFileUtils.delete(dir)
			for i = 1, searches do LrFileUtils.delete(LrPathUtils.child(workDir(), 'dust_' .. TOKEN .. '_' .. n .. '_' .. i .. '.npz')) end
		end
		progress:done()
	end)
	for _, s in ipairs({ 'lrjob_', 'lrresult_' }) do LrFileUtils.delete(LrPathUtils.child(workDir(), s .. TOKEN .. '.txt')) end
	local msg = done > 0 and ('먼지 제거: ' .. done .. '장에서 ' .. places .. '곳을 지워 새 TIFF 로 저장하고 카탈로그에 추가했습니다 (원본은 그대로).\n폴더: ' .. tostring(folder))
		or '먼지 제거: 새로 저장한 사진이 없습니다.'
	if skipped > 0 then msg = msg .. '\n건너뛴 사진(지울 곳 없음 포함): ' .. skipped .. '장' end
	if stopped then msg = msg .. '\n중간에 멈췄습니다.' end
	if #notes > 0 then msg = msg .. '\n' .. table.concat(notes, '\n') end
	log(msg)
	return msg
end

function Dust.run(opts)
	if Dust.busy then return '먼지 제거가 이미 실행 중입니다.' end
	Dust.busy = true
	local msg
	local ok, err = LrTasks.pcall(function() msg = runNow(opts or {}) end)
	Dust.busy = false
	if not ok then
		log('error: ' .. tostring(err))
		return '먼지 제거 중 오류가 났습니다: ' .. shortErr(err)
	end
	return msg
end

return Dust
