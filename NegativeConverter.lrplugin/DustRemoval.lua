-- 메뉴 "먼지 · 스크래치 제거…": 선택한 사진에 Dust.lua 를 실행합니다.
local LrTasks     = import 'LrTasks'
local LrDialogs   = import 'LrDialogs'
local LrPathUtils = import 'LrPathUtils'

local ok, Dust = pcall(require, 'Dust')
if not (ok and type(Dust) == 'table') then                    -- (second try: load the file by its path)
	local okL, chunk = pcall(loadfile, LrPathUtils.child(_PLUGIN.path, 'Dust.lua'))
	if okL and chunk then ok, Dust = pcall(chunk) end
end

LrTasks.startAsyncTask(function()
	if not (ok and type(Dust) == 'table') then
		LrDialogs.message('먼지 · 스크래치 제거', 'Dust.lua 를 읽지 못했습니다. 플러그인 폴더에 파일이 모두 있는지 확인해 주세요.\n' .. tostring(Dust), 'warning')
		return
	end
	LrDialogs.message('먼지 · 스크래치 제거', Dust.run({}), 'info')
end)
