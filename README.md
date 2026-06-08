# my_album_mgr

`my_album_mgr` automates one Ximalaya album in MuMu through `adb`, watches the
debug `logcat` line printed by the app, parses `PlayStatisticsRecord(...)`, and
persists every captured episode into one resumable JSON file.

The collector is designed around the album detail-player flow:

1. Manually open the first episode detail/player page for the target album.
2. Calibrate player-page controls once.
3. Start collection from the current detail page.
4. For every later episode, tap the fixed "next episode" button on the player
   page. It does not return to the album episode list.
5. On rerun, keep or restore MuMu to the last completed episode detail page.
   The collector reads the state file, starts from the last completed episode,
   and taps "next episode" first.

## Quick Start

```bash
cd /Volumes/data/code/ximalaya/my_album_mgr
python3 album_mgr.py doctor
python3 album_mgr.py calibrate

python3 album_mgr.py collect \
  --state data/lv_simian_china_history.json \
  --album-title "吕思勉中国通史精读" \
  --expected-count 100 \
  --max-tracks 5
```

If the state file is empty, `collect` captures the currently open detail page.
If the state file already contains tracks, `collect` resumes from the max
completed episode number by tapping the fixed next button once.

Use `--start-episode N` only when you intentionally want to label the current
detail page as episode `N`; this does not open the playlist.

The default device serial is `emulator-5554`. Override it with either:

```bash
export ADB_SERIAL=emulator-5554
```

or:

```bash
python3 album_mgr.py --serial emulator-5554 collect ...
```

## Commands

### doctor

Checks that the adb device is online and that `uiautomator dump` can return the
current UI tree.

```bash
python3 album_mgr.py doctor
```

### calibrate

Dumps the current player-page UI once, detects the play and next controls when
possible, and writes:

- `docs/ui_controls.json`: machine-readable coordinates used by `collect`
- `docs/ui_controls.md`: project document for human inspection

```bash
python3 album_mgr.py calibrate
```

Manual override:

```bash
python3 album_mgr.py calibrate --play-tap 720,2035 --next-tap 965,2035
```

### listen

Waits for the next matching logcat line and prints the parsed JSON. This is the
safest command for validating the log parser before running UI automation.

```bash
python3 album_mgr.py listen --timeout 60
```

The watched pattern is equivalent to:

```bash
adb logcat -v time | rg 'PlayStatisticsTrace.*playUrl='
```

### collect

Runs the detail-page collection loop.

```bash
python3 album_mgr.py collect \
  --state data/album.json \
  --expected-count 120 \
  --max-tracks 20
```

Useful options:

```bash
--current-action play|media|none
--controls docs/ui_controls.json
--play-tap X,Y
--next-tap X,Y
--log-timeout SECONDS
--diag-dir diagnostics
```

Default behavior:

- first empty-state action: tap fixed play coordinate
- resume action: tap fixed next coordinate from the last completed episode
- later actions: tap fixed next coordinate
- no per-episode UI dump
- no return to playlist

If no new log appears before `--log-timeout`, the script writes a UI XML dump
under `diagnostics/` and exits. Clear any popup or ad manually, then rerun. Run
`calibrate` again only when the player layout itself changed.

## State File Shape

The script writes JSON like this:

```json
{
  "schemaVersion": 1,
  "album": {
    "title": "吕思勉中国通史精读",
    "expectedCount": 100,
    "albumId": 34588643
  },
  "tracks": [
    {
      "episodeNumber": 24,
      "trackId": 271464854,
      "albumId": 34588643,
      "trackTitle": "24上古史-西周/周人在关中平原的迁徙路线",
      "duration": 595,
      "playUrl": "https://...",
      "event": "startPlay",
      "capturedAt": "2026-06-07T12:34:56-07:00",
      "rawRecord": "PlayStatisticsRecord(...)"
    }
  ],
  "updatedAt": "2026-06-07T12:34:56-07:00"
}
```

Every successful capture is saved atomically, so an interrupted run keeps the
episodes already found.

