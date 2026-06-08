# Ximalaya Player UI Controls

This document records the fixed MuMu/Ximalaya player-page tap coordinates used
by `album_mgr.py`. The collector reads these coordinates once at startup and
does not re-dump the UI for every episode.

Last updated: 2026-06-07T08:56:19-07:00

## Coordinates

- play button: `720,2034`
- next episode button: `942,2034`
- source: `manual-override`

## Detection Notes

- play detected from resource-id com.ximalaya.ting.android:id/main_vg_play_btn at 720,2034
- next detected from UI text/desc/id at 942,2034
- next overridden by CLI: 942,2034

## Operating Rule

For one album, open the first episode detail/player page manually. The collector
then taps the play button for the current page, waits for the debug log, and
uses the next episode button to advance through the album. On rerun, keep or
restore the emulator to the last completed episode detail page, then rerun the
collector; it resumes by pressing next from that last completed episode.

If a new log is not observed after a tap, treat it as a UI interruption or app
layout change. Re-run `calibrate` only after clearing popups or confirming that
the player page changed.
