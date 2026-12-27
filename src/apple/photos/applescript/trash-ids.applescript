-- Moves the photos of one PowerPhotos library whose Photos identifiers are listed in a text file to its Recently Deleted album.
-- Usage: osascript trash-ids.applescript <library> <file with one identifier per line>
-- (<library> is a name, or Group<TAB>Name for a library in a library group)
-- An identifier is the UUID that starts the id PowerPhotos gives a photo (<UUID>/L0/001), which names exactly one photo.
-- PowerPhotos' delete moves photos to Recently Deleted; nothing is removed from disk. Prints "missing<tab><identifier>"
-- for each listed identifier that no photo of the library has (PowerPhotos does not list hidden items), then "deleted <n>".
-- Failures are left to osascript to report.
-- PowerPhotos' delete takes one specifier, not a list of photos, and asks for confirmation each time it is called. A filter
-- that names several photos (every photo whose id is "a" or id is "b" ...) is one specifier, so the photos are looked up by
-- PowerPhotos and deleted in batches of chunkSize with one confirmation each, using a script built for each batch; the
-- library is not read photo by photo here.

property timeoutSeconds : 86400 -- how long to wait for one PowerPhotos command: a day
property chunkSize : 100 -- photos to a delete, and so to a confirmation
property deletedTotal : 0

on run argv
	set libraryName to item 1 of argv
	set listedIds to {}
	repeat with anId in paragraphs of (read (POSIX file (item 2 of argv)) as «class utf8»)
		if contents of anId is not "" then set end of listedIds to contents of anId
	end repeat

	set present to linefeed
	set deletedTotal to 0
	set batch to {}
	repeat with anId in listedIds
		set end of batch to contents of anId
		if (count of batch) is chunkSize then
			set present to present & my deleteBatch(libraryName, batch)
			set batch to {}
		end if
	end repeat
	if (count of batch) > 0 then set present to present & my deleteBatch(libraryName, batch)

	set missingLines to ""
	repeat with anId in listedIds
		if present does not contain (linefeed & (contents of anId) & linefeed) then set missingLines to missingLines & "missing" & tab & (contents of anId) & linefeed
	end repeat
	return missingLines & "deleted " & deletedTotal
end run

-- Deletes the photos with these identifiers; returns the identifiers it found, one to a line.
on deleteBatch(libraryName, uuids)
	set tests to ""
	repeat with anId in uuids
		if tests is not "" then set tests to tests & " or "
		set tests to tests & "id is " & my asLiteral((contents of anId) & "/L0/001")
	end repeat
	set filterText to "(every photo of " & my libraryReference(libraryName) & " whose " & tests & ")"
	set foundIds to run script "with timeout of " & timeoutSeconds & " seconds" & linefeed & "tell application \"PowerPhotos\"" & linefeed & "set foundIds to id of " & filterText & linefeed & "if (count of foundIds) > 0 then delete " & filterText & linefeed & "return foundIds" & linefeed & "end tell" & linefeed & "end timeout"
	set foundLines to ""
	repeat with aFoundId in foundIds
		set foundLines to foundLines & my uuidOf(contents of aFoundId) & linefeed
		set deletedTotal to deletedTotal + 1
	end repeat
	return foundLines
end deleteBatch

-- A library is named "Name", or "Group<TAB>Name" for the library Name in the library group Group.
on libraryReference(spec)
	set AppleScript's text item delimiters to tab
	set parts to text items of spec
	set AppleScript's text item delimiters to ""
	if (count of parts) is 2 then return "library " & my asLiteral(item 2 of parts) & " of library group " & my asLiteral(item 1 of parts)
	return "library " & my asLiteral(spec)
end libraryReference

on asLiteral(theText)
	return "\"" & my replacing(my replacing(theText, "\\", "\\\\"), "\"", "\\\"") & "\""
end asLiteral

on replacing(theText, target, replacement)
	set AppleScript's text item delimiters to target
	set pieces to text items of theText
	set AppleScript's text item delimiters to replacement
	set theText to pieces as text
	set AppleScript's text item delimiters to ""
	return theText
end replacing

on uuidOf(photoId)
	set AppleScript's text item delimiters to "/"
	set theUuid to text item 1 of photoId
	set AppleScript's text item delimiters to ""
	return theUuid
end uuidOf
