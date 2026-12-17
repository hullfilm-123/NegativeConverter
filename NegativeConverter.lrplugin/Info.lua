return {
	LrSdkVersion = 6.0,
	LrSdkMinimumVersion = 5.0,
	LrToolkitIdentifier = 'local.negconvert.lightroom',
	LrPluginName = '네거티브 → 포지티브 변환',

	LrExportServiceProvider = {
		title = '네거티브 → 포지티브 변환',
		file = 'ExportServiceProvider.lua',
	},

	LrExportMenuItems = {
		{ title = '네거티브 변환 패널 열기…', file = 'NegPanel.lua' },
		{ title = '먼지 · 스크래치 제거 (변환한 사진)…', file = 'DustRemoval.lua', enabledWhen = 'photosSelected' },
	},

	LrLibraryMenuItems = {
		{ title = '네거티브 변환 패널 열기…', file = 'NegPanel.lua' },
		{ title = '먼지 · 스크래치 제거 (변환한 사진)…', file = 'DustRemoval.lua', enabledWhen = 'photosSelected' },
		{
			title = '네거티브 스캔용 중립 현상 적용 (선택한 사진)',
			file = 'ApplyNeutral.lua',
			enabledWhen = 'photosSelected',
		},
	},

	-- Version.lua 와 같은 숫자여야 합니다
	VERSION = { major = 1, minor = 0, revision = 1, build = 13, display = '1.0.1' },
}
