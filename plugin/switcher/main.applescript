on run
	try
		set helperPath to (POSIX path of (path to me)) & "Contents/Resources/proxy_switcher.py"
		set baseCommand to "/usr/bin/python3 " & quoted form of helperPath
		set profileLines to paragraphs of (do shell script baseCommand & " inspect --ui --with-ids")
		set profileIds to {}
		set profileLabels to {}
		set oldDelimiters to AppleScript's text item delimiters
		repeat with profileLine in profileLines
			set AppleScript's text item delimiters to tab
			set profileFields to text items of (contents of profileLine)
			set AppleScript's text item delimiters to oldDelimiters
			if (count of profileFields) is not 2 then error "无法读取网关配置列表。"
			if item 1 of profileFields is "" or item 2 of profileFields is "" then error "网关配置列表缺少配置标识或名称。"
			set end of profileIds to item 1 of profileFields
			set end of profileLabels to item 2 of profileFields
		end repeat
		if profileLabels is {} then error "当前没有可选的网关配置。"
		set picked to choose from list profileLabels with title "Codex Proxy Switcher (SG/AU 智能网关)" with prompt "选择 Codex 出口模式（仅放行新加坡 SG / 澳洲 AU，不影响 Antigravity）：" default items {item 1 of profileLabels} OK button name "检查通道" cancel button name "取消"
		if picked is false then return
		set pickedText to item 1 of picked
		set profileName to missing value
		considering case
			repeat with profileIndex from 1 to count of profileLabels
				if item profileIndex of profileLabels is pickedText then
					set profileName to item profileIndex of profileIds
					exit repeat
				end if
			end repeat
		end considering
		if profileName is missing value then error "无法识别所选配置，请重新检查。"
		set checkOutput to do shell script baseCommand & " check --profile " & quoted form of profileName & " --ui"
		set checkedLines to paragraphs of checkOutput
		set snapshotToken to item 1 of checkedLines
		set actionButton to item 2 of checkedLines
		set AppleScript's text item delimiters to linefeed
		set detailText to (items 3 through -1 of checkedLines) as text
		set AppleScript's text item delimiters to oldDelimiters
		display dialog detailText with title "确认切换 Codex 网关策略" buttons {"取消", actionButton} default button actionButton cancel button "取消" with icon caution
		do shell script baseCommand & " dispatch --profile " & quoted form of profileName & " --snapshot " & quoted form of snapshotToken & " --confirmed ui-v1"
	on error errorText number errorNumber
		if errorNumber is not -128 then
			display dialog errorText with title "Codex Proxy Switcher" buttons {"好"} default button "好" with icon caution
		end if
	end try
end run
