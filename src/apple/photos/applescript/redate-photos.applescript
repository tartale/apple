-- Sets the date of photos of the library Photos has open, as Image > Adjust Date and Time does.
-- Usage: osascript redate-photos.applescript <file with one line for each photo: its identifier, year, month, day, hours, minutes and
-- seconds, tab-separated>
-- The identifier is the Photos identifier, the UUID that starts a media item's id (<UUID>/L0/001); the date is in this Mac's time zone,
-- as Photos shows it. Prints "missing<tab><identifier>" for each one no photo has (or whose date Photos would not set), then "set <n>".

property timeoutSeconds : 3600

on run argv
	set dateLines to paragraphs of (read (POSIX file (item 1 of argv)) as «class utf8»)
	set missingLines to ""
	set doneCount to 0
	set AppleScript's text item delimiters to tab
	repeat with aLine in dateLines
		if (contents of aLine) is not "" then
			set dateFields to text items of (contents of aLine)
			set newDate to current date
			set day of newDate to 1 -- first, so that no month is given a day it does not have on the way
			set year of newDate to (item 2 of dateFields) as integer
			set month of newDate to (item 3 of dateFields) as integer
			set day of newDate to (item 4 of dateFields) as integer
			set time of newDate to ((item 5 of dateFields) as integer) * 3600 + ((item 6 of dateFields) as integer) * 60 + ((item 7 of dateFields) as integer)
			set itemId to (item 1 of dateFields) & "/L0/001"
			try
				with timeout of timeoutSeconds seconds
					tell application "Photos" to set date of media item id itemId to newDate
				end timeout
				set doneCount to doneCount + 1
			on error
				set missingLines to missingLines & "missing" & tab & (item 1 of dateFields) & linefeed
			end try
		end if
	end repeat
	set AppleScript's text item delimiters to ""
	return missingLines & "set " & doneCount
end run
