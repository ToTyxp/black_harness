on run
	try
		set helperPath to (POSIX path of (path to me)) & "Contents/Resources/proxy_switcher.py"
		set baseCommand to "/usr/bin/python3 " & quoted form of helperPath
		set profileLines to paragraphs of (do shell script baseCommand & " inspect --ui")
		set picked to choose from list profileLines with title "Codex Proxy Switcher (SG/AU 智能网关)" with prompt "选择 Codex 出口模式（仅放行新加坡 SG / 澳洲 AU，不影响 Antigravity）：" default items {item 1 of profileLines} OK button name "检查通道" cancel button name "取消"
		if picked is false then return
		set pickedText to item 1 of picked
		set profileName to "gateway_auto"
		if pickedText starts with "2." then
			set profileName to "gateway_xingyun"
		else if pickedText starts with "3." then
			set profileName to "gateway_clash"
		end if
		set checkOutput to do shell script baseCommand & " check --profile " & profileName & " --ui"
		set checkedLines to paragraphs of checkOutput
		set snapshotToken to item 1 of checkedLines
		set actionButton to item 2 of checkedLines
		set oldDelimiters to AppleScript's text item delimiters
		set AppleScript's text item delimiters to linefeed
		set detailText to (items 3 through -1 of checkedLines) as text
		set AppleScript's text item delimiters to oldDelimiters
		display dialog detailText with title "确认切换 Codex 网关策略" buttons {"取消", actionButton} default button actionButton cancel button "取消" with icon caution
		do shell script baseCommand & " dispatch --profile " & profileName & " --snapshot " & quoted form of snapshotToken & " --confirmed ui-v1"
	on error errorText number errorNumber
		if errorNumber is not -128 then
			display dialog errorText with title "Codex Proxy Switcher" buttons {"好"} default button "好" with icon caution
		end if
	end try
end run
