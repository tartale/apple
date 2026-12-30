---
name: powerphotos-error-26-stale-library
description: PowerPhotos "Transfer failed ... (26)" on one library can mean its list has a second, stale library of the same name; check the list before suggesting a restart
metadata:
  type: project
---

On 2026-12-30 `split --fix` stopped with `Transfer failed: firstPublicationTimedOut(libraryName: "videos-2021"). (26)`. The cause, found by
the user: PowerPhotos' list held two libraries named `videos-2021`, one of which no longer existed on disk, probably left from earlier testing.

**Why:** the error names only the library, so it reads like a stuck Photos. An earlier error 26 (`libraryAlbumMissing(libraryName: "videos-2016")`)
did go away after a restart, so both causes are possible.

**How to apply:** on an error 26, first look for a second entry of that name, or one whose path does not exist, in `./apple photos libraries`, and
have the user remove it from PowerPhotos' list; only then suggest restarting PowerPhotos and `photolibraryd`. The user declined an automatic
restart and retry in the tool. See [[powerphotos-logs-notes]].
