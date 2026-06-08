#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


DEFAULT_SERIAL = os.environ.get("ADB_SERIAL", "emulator-5554")
DEFAULT_START_PLAY_TAP = "720,2035"
DEFAULT_NEXT_TAP = "965,2035"
DEFAULT_CONTROLS_PATH = Path(__file__).resolve().parent / "docs" / "ui_controls.json"
DEFAULT_DIAG_DIR = Path(__file__).resolve().parent / "diagnostics"
LOG_MATCH_RE = re.compile(r"PlayStatisticsTrace.*PlayStatisticsRecord\(.*playUrl=")
RECORD_START = "PlayStatisticsRecord("


class AlbumMgrError(RuntimeError):
    pass


@dataclass(frozen=True)
class VisibleTrack:
    episode_number: int | None
    title: str
    x: int
    y: int


@dataclass(frozen=True)
class ControlPoints:
    play: tuple[int, int]
    next: tuple[int, int]
    source: str


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_xy(value: str) -> tuple[int, int]:
    parts = value.split(",", 1)
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"expected X,Y, got: {value}")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected integer X,Y, got: {value}") from exc


def adb_base(serial: str) -> list[str]:
    return ["adb", "-s", serial]


def run_adb(serial: str, args: list[str], *, timeout: float | None = 30) -> subprocess.CompletedProcess[str]:
    cmd = adb_base(serial) + args
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)


def require_adb(serial: str, args: list[str], *, timeout: float | None = 30) -> str:
    proc = run_adb(serial, args, timeout=timeout)
    if proc.returncode != 0:
        raise AlbumMgrError(
            f"adb command failed: {' '.join(adb_base(serial) + args)}\n"
            f"stdout: {proc.stdout.strip()}\n"
            f"stderr: {proc.stderr.strip()}"
        )
    return proc.stdout


def adb_shell(serial: str, shell_args: list[str], *, timeout: float | None = 30) -> str:
    return require_adb(serial, ["shell", *shell_args], timeout=timeout)


def adb_tap(serial: str, xy: tuple[int, int]) -> None:
    adb_shell(serial, ["input", "tap", str(xy[0]), str(xy[1])])


def adb_keyevent(serial: str, keycode: int) -> None:
    adb_shell(serial, ["input", "keyevent", str(keycode)])


def dump_ui_xml(serial: str) -> str:
    run_adb(serial, ["shell", "uiautomator", "dump", "--compressed", "/sdcard/window.xml"], timeout=15)
    xml = require_adb(serial, ["shell", "cat", "/sdcard/window.xml"], timeout=15)
    if not xml.strip():
        raise AlbumMgrError("uiautomator dump returned empty XML")
    return xml


def parse_visible_tracks(xml_text: str) -> list[VisibleTrack]:
    root = ET.fromstring(xml_text)
    tracks: list[VisibleTrack] = []
    for node in root.iter("node"):
        rid = node.attrib.get("resource-id", "")
        text = node.attrib.get("text", "").strip()
        bounds = node.attrib.get("bounds", "")
        if not rid.endswith("/main_tv_title") or not text:
            continue
        if any(skip in text for skip in ("播放列表", "待播列表", "历史播放")):
            continue
        match = re.match(r"\s*(\d+)", text)
        episode = int(match.group(1)) if match else None
        bounds_match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        if not bounds_match:
            continue
        x1, y1, x2, y2 = map(int, bounds_match.groups())
        tracks.append(VisibleTrack(episode, text, (x1 + x2) // 2, (y1 + y2) // 2))
    return tracks


def node_center(node: ET.Element) -> tuple[int, int] | None:
    bounds = node.attrib.get("bounds", "")
    bounds_match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if not bounds_match:
        return None
    x1, y1, x2, y2 = map(int, bounds_match.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def detect_player_controls(xml_text: str) -> tuple[ControlPoints, list[str]]:
    root = ET.fromstring(xml_text)
    notes: list[str] = []
    play: tuple[int, int] | None = None
    next_xy: tuple[int, int] | None = None

    for node in root.iter("node"):
        rid = node.attrib.get("resource-id", "")
        text = node.attrib.get("text", "")
        desc = node.attrib.get("content-desc", "")
        combined = f"{rid} {text} {desc}"
        center = node_center(node)
        if center is None:
            continue
        if play is None and rid.endswith("/main_vg_play_btn"):
            play = center
            notes.append(f"play detected from resource-id {rid} at {center[0]},{center[1]}")
        if next_xy is None and (
            rid.endswith("/main_iv_play_next_btn")
            or any(word in combined for word in ("下一集", "下一首", "下一曲", "下一个"))
        ):
            next_xy = center
            notes.append(f"next detected from UI text/desc/id at {center[0]},{center[1]}")

    source = "uiautomator"
    if play is None:
        play = parse_xy(DEFAULT_START_PLAY_TAP)
        source = "fallback-default"
        notes.append(f"play not detected; using fallback {DEFAULT_START_PLAY_TAP}")
    if next_xy is None:
        next_xy = parse_xy(DEFAULT_NEXT_TAP)
        source = "fallback-default" if source != "fallback-default" else source
        notes.append(f"next not detected; using fallback {DEFAULT_NEXT_TAP}")
    return ControlPoints(play=play, next=next_xy, source=source), notes


def split_top_level_fields(text: str) -> list[str]:
    fields: list[str] = []
    start = 0
    quote = False
    escape = False
    depth = 0
    for index, char in enumerate(text):
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == "'":
                quote = False
            continue
        if char == "'":
            quote = True
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            fields.append(text[start:index].strip())
            start = index + 1
    tail = text[start:].strip()
    if tail:
        fields.append(tail)
    return fields


def parse_scalar(value: str) -> Any:
    value = value.strip()
    if value == "true":
        return True
    if value == "false":
        return False
    if value == "null":
        return None
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        inner = value[1:-1]
        return inner.replace("\\'", "'").replace("\\\\", "\\")
    if re.fullmatch(r"-?\d+", value):
        try:
            return int(value)
        except ValueError:
            return value
    if re.fullmatch(r"-?\d+\.\d+", value):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def extract_record_text(line: str) -> str:
    start = line.find(RECORD_START)
    if start < 0:
        raise ValueError("PlayStatisticsRecord not found")
    pos = start + len(RECORD_START)
    quote = False
    escape = False
    depth = 1
    for index in range(pos, len(line)):
        char = line[index]
        if quote:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == "'":
                quote = False
            continue
        if char == "'":
            quote = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return line[start : index + 1]
    raise ValueError("unterminated PlayStatisticsRecord")


def parse_play_statistics_line(line: str) -> dict[str, Any]:
    record_text = extract_record_text(line)
    inner = record_text[len(RECORD_START) : -1]
    record: dict[str, Any] = {}
    for field in split_top_level_fields(inner):
        if "=" not in field:
            continue
        key, value = field.split("=", 1)
        record[key.strip()] = parse_scalar(value)

    event = None
    event_match = re.search(r"\bevent=([^,\s]+)", line)
    if event_match:
        event = event_match.group(1)

    result: dict[str, Any] = {
        "event": event,
        "rawRecord": record_text,
        "logLine": line.rstrip("\n"),
    }
    result.update(record)
    episode = infer_episode_number(str(result.get("trackTitle", "")))
    if episode is not None:
        result["episodeNumber"] = episode
    return result


def infer_episode_number(title: str) -> int | None:
    match = re.match(r"\s*(\d+)", title)
    if match:
        return int(match.group(1))
    return None


def wait_for_log_record(
    serial: str,
    *,
    timeout: float,
    action: Callable[[], None] | None = None,
    fallback_after: float | None = None,
    fallback_action: Callable[[], None] | None = None,
) -> dict[str, Any]:
    run_adb(serial, ["logcat", "-c"], timeout=10)
    cmd = adb_base(serial) + ["logcat", "-v", "time"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    deadline = time.monotonic() + timeout
    fallback_deadline = time.monotonic() + fallback_after if fallback_after is not None else None
    fallback_done = False
    try:
        if action is not None:
            action()
        while time.monotonic() < deadline:
            if fallback_deadline is not None and not fallback_done and time.monotonic() >= fallback_deadline:
                fallback_done = True
                if fallback_action is not None:
                    fallback_action()
            assert proc.stdout is not None
            wait_seconds = min(0.2, max(0.0, deadline - time.monotonic()))
            ready, _, _ = select.select([proc.stdout], [], [], wait_seconds)
            if not ready:
                if proc.poll() is not None:
                    stderr = proc.stderr.read() if proc.stderr else ""
                    raise AlbumMgrError(f"logcat exited early: {stderr.strip()}")
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    stderr = proc.stderr.read() if proc.stderr else ""
                    raise AlbumMgrError(f"logcat exited early: {stderr.strip()}")
                time.sleep(0.05)
                continue
            if not LOG_MATCH_RE.search(line):
                continue
            parsed = parse_play_statistics_line(line)
            parsed["capturedAt"] = now_iso()
            return parsed
        raise TimeoutError(f"timed out after {timeout}s waiting for PlayStatisticsTrace log")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def parse_logcat_records(log_text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in log_text.splitlines():
        if not LOG_MATCH_RE.search(line):
            continue
        try:
            record = parse_play_statistics_line(line)
        except ValueError:
            continue
        record["capturedAt"] = now_iso()
        records.append(record)
    return records


def read_logcat_records(serial: str) -> list[dict[str, Any]]:
    proc = subprocess.run(
        adb_base(serial) + ["logcat", "-d", "-v", "time"],
        text=True,
        capture_output=True,
        timeout=30,
        errors="replace",
    )
    if proc.returncode != 0:
        raise AlbumMgrError(f"logcat dump failed: {proc.stderr.strip()}")
    return parse_logcat_records(proc.stdout)


def backfill_episode_from_logcat(serial: str, state: dict[str, Any], episode: int) -> bool:
    records = read_logcat_records(serial)
    matches = [record for record in records if record.get("episodeNumber") == episode]
    if not matches:
        return False
    status, _ = upsert_track(state, matches[-1])
    print(
        f"[backfill] {status}: episode={episode} trackId={matches[-1].get('trackId')} "
        f"title={matches[-1].get('trackTitle')}",
        flush=True,
    )
    return True


def backfill_missing_range_from_logcat(
    serial: str,
    state: dict[str, Any],
    *,
    start_episode: int,
    end_episode: int,
) -> int:
    if end_episode < start_episode:
        return 0
    records = read_logcat_records(serial)
    by_episode: dict[int, dict[str, Any]] = {}
    for record in records:
        episode = record.get("episodeNumber")
        if isinstance(episode, int) and start_episode <= episode <= end_episode:
            by_episode[episode] = record
    added = 0
    captured = captured_episode_numbers(state)
    for episode in range(start_episode, end_episode + 1):
        if episode in captured or episode not in by_episode:
            continue
        status, _ = upsert_track(state, by_episode[episode])
        added += 1
        print(
            f"[backfill] {status}: episode={episode} trackId={by_episode[episode].get('trackId')} "
            f"title={by_episode[episode].get('trackTitle')}",
            flush=True,
        )
    return added


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schemaVersion": 1, "album": {}, "tracks": [], "updatedAt": None}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    data.setdefault("schemaVersion", 1)
    data.setdefault("album", {})
    data.setdefault("tracks", [])
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updatedAt"] = now_iso()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def load_controls(path: Path) -> ControlPoints:
    if not path.exists():
        return ControlPoints(
            play=parse_xy(DEFAULT_START_PLAY_TAP),
            next=parse_xy(DEFAULT_NEXT_TAP),
            source="default",
        )
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    play = data.get("play") or {}
    next_button = data.get("next") or {}
    return ControlPoints(
        play=(int(play["x"]), int(play["y"])),
        next=(int(next_button["x"]), int(next_button["y"])),
        source=str(data.get("source", path)),
    )


def write_controls_json(path: Path, controls: ControlPoints, notes: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schemaVersion": 1,
        "updatedAt": now_iso(),
        "source": controls.source,
        "play": {"x": controls.play[0], "y": controls.play[1]},
        "next": {"x": controls.next[0], "y": controls.next[1]},
        "notes": notes,
    }
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def write_controls_doc(path: Path, controls: ControlPoints, notes: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    note_lines = "\n".join(f"- {note}" for note in notes) if notes else "- No detection notes."
    content = f"""# Ximalaya Player UI Controls

This document records the fixed MuMu/Ximalaya player-page tap coordinates used
by `album_mgr.py`. The collector reads these coordinates once at startup and
does not re-dump the UI for every episode.

Last updated: {now_iso()}

## Coordinates

- play button: `{controls.play[0]},{controls.play[1]}`
- next episode button: `{controls.next[0]},{controls.next[1]}`
- source: `{controls.source}`

## Detection Notes

{note_lines}

## Operating Rule

For one album, open the first episode detail/player page manually. The collector
then taps the play button for the current page, waits for the debug log, and
uses the next episode button to advance through the album. On rerun, keep or
restore the emulator to the last completed episode detail page, then rerun the
collector; it resumes by pressing next from that last completed episode.

If a new log is not observed after a tap, treat it as a UI interruption or app
layout change. Re-run `calibrate` only after clearing popups or confirming that
the player page changed.
"""
    path.write_text(content, encoding="utf-8")


def write_timeout_diagnostics(serial: str, diag_dir: Path) -> Path:
    diag_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = diag_dir / f"ui_timeout_{stamp}.xml"
    try:
        path.write_text(dump_ui_xml(serial), encoding="utf-8")
    except Exception as exc:
        path.write_text(f"failed to dump UI: {exc}\n", encoding="utf-8")
    return path


def ui_contains_system_busy(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "系统繁忙，请稍后再试" in text


def merge_album_metadata(state: dict[str, Any], args: argparse.Namespace) -> None:
    album = state.setdefault("album", {})
    if args.album_title:
        album["title"] = args.album_title
    if args.expected_count is not None:
        album["expectedCount"] = args.expected_count


def upsert_track(state: dict[str, Any], track: dict[str, Any]) -> tuple[str, int]:
    tracks = state.setdefault("tracks", [])
    key_index = find_existing_track_index(tracks, track)
    if key_index is None:
        tracks.append(track)
        key_index = len(tracks) - 1
        status = "added"
    else:
        tracks[key_index].update(track)
        status = "updated"

    album = state.setdefault("album", {})
    if track.get("albumId") and not album.get("albumId"):
        album["albumId"] = track["albumId"]
    tracks.sort(key=track_sort_key)
    return status, key_index


def find_existing_track_index(tracks: list[dict[str, Any]], track: dict[str, Any]) -> int | None:
    for index, existing in enumerate(tracks):
        if track.get("trackId") and existing.get("trackId") == track.get("trackId"):
            return index
        if track.get("episodeNumber") and existing.get("episodeNumber") == track.get("episodeNumber"):
            return index
        if track.get("trackTitle") and existing.get("trackTitle") == track.get("trackTitle"):
            return index
    return None


def track_sort_key(track: dict[str, Any]) -> tuple[int, int, str]:
    episode = track.get("episodeNumber")
    if isinstance(episode, int):
        return (0, episode, str(track.get("trackTitle", "")))
    return (1, int(track.get("trackId") or 0), str(track.get("trackTitle", "")))


def captured_episode_numbers(state: dict[str, Any]) -> set[int]:
    result: set[int] = set()
    for track in state.get("tracks", []):
        episode = track.get("episodeNumber")
        if isinstance(episode, int):
            result.add(episode)
    return result


def last_completed_episode(state: dict[str, Any]) -> int | None:
    captured = captured_episode_numbers(state)
    if not captured:
        return None
    return max(captured)


def choose_detail_resume_target(state: dict[str, Any], explicit: int | None) -> tuple[str, int | None]:
    if explicit is not None:
        return "current", explicit
    last_episode = last_completed_episode(state)
    if last_episode is None:
        return "current", None
    expected_count = state.get("album", {}).get("expectedCount")
    if isinstance(expected_count, int) and last_episode >= expected_count:
        return "done", last_episode
    return "next-from-last", last_episode + 1


def make_start_play_action(serial: str, action_name: str, tap_xy: tuple[int, int]) -> Callable[[], None] | None:
    if action_name == "none":
        return None
    if action_name == "media":
        return lambda: adb_keyevent(serial, 126)
    if action_name == "tap":
        return lambda: adb_tap(serial, tap_xy)
    raise AlbumMgrError(f"unknown start play action: {action_name}")


def make_next_action(serial: str, action_name: str, tap_xy: tuple[int, int]) -> Callable[[], None]:
    if action_name == "media":
        return lambda: adb_keyevent(serial, 87)
    if action_name == "tap":
        return lambda: adb_tap(serial, tap_xy)
    raise AlbumMgrError(f"unknown next action: {action_name}")


def capture_with_diagnostics(
    serial: str,
    *,
    timeout: float,
    diag_dir: Path,
    action: Callable[[], None] | None,
    label: str,
) -> dict[str, Any]:
    try:
        return wait_for_log_record(serial, timeout=timeout, action=action)
    except TimeoutError as exc:
        diag_path = write_timeout_diagnostics(serial, diag_dir)
        busy_note = " Ximalaya shows system busy; retry later or reduce collection speed." if ui_contains_system_busy(diag_path) else ""
        raise TimeoutError(
            f"{exc}; UI XML diagnostic saved to {diag_path}. "
            f"Action '{label}' may have been blocked by a popup or layout change.{busy_note}"
        ) from exc


def command_doctor(args: argparse.Namespace) -> int:
    devices = subprocess.run(["adb", "devices"], text=True, capture_output=True, timeout=10)
    print(devices.stdout.rstrip())
    if devices.returncode != 0:
        print(devices.stderr.rstrip(), file=sys.stderr)
        return devices.returncode
    state = run_adb(args.serial, ["get-state"], timeout=10).stdout.strip()
    if state != "device":
        raise AlbumMgrError(f"adb device not ready: {args.serial} state={state!r}")
    xml = dump_ui_xml(args.serial)
    tracks = parse_visible_tracks(xml)
    print(f"OK: adb device online: {args.serial}")
    print(f"OK: UI XML bytes: {len(xml.encode('utf-8'))}")
    print(f"OK: visible episode title nodes: {len(tracks)}")
    for track in tracks[:8]:
        episode = track.episode_number if track.episode_number is not None else "-"
        print(f"  {episode}\t{track.x},{track.y}\t{track.title}")
    return 0


def command_listen(args: argparse.Namespace) -> int:
    record = wait_for_log_record(args.serial, timeout=args.timeout)
    print(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def command_calibrate(args: argparse.Namespace) -> int:
    xml = dump_ui_xml(args.serial)
    controls, notes = detect_player_controls(xml)
    if args.play_tap:
        controls = ControlPoints(play=parse_xy(args.play_tap), next=controls.next, source="manual-override")
        notes.append(f"play overridden by CLI: {args.play_tap}")
    if args.next_tap:
        controls = ControlPoints(play=controls.play, next=parse_xy(args.next_tap), source="manual-override")
        notes.append(f"next overridden by CLI: {args.next_tap}")
    controls_path = Path(args.controls)
    doc_path = Path(args.doc)
    write_controls_json(controls_path, controls, notes)
    write_controls_doc(doc_path, controls, notes)
    print(f"CONTROL_PLAY={controls.play[0]},{controls.play[1]}")
    print(f"CONTROL_NEXT={controls.next[0]},{controls.next[1]}")
    print(f"CONTROL_SOURCE={controls.source}")
    print(f"CONTROL_JSON={controls_path}")
    print(f"CONTROL_DOC={doc_path}")
    return 0


def command_backfill_logcat(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    state = load_state(state_path)
    merge_album_metadata(state, args)
    before = len(captured_episode_numbers(state))
    added = backfill_missing_range_from_logcat(
        args.serial,
        state,
        start_episode=args.start_episode,
        end_episode=args.end_episode,
    )
    save_state(state_path, state)
    after = len(captured_episode_numbers(state))
    print(f"[backfill] added_or_updated={added} captured_before={before} captured_after={after}")
    return 0


def command_collect(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    state = load_state(state_path)
    merge_album_metadata(state, args)
    save_state(state_path, state)

    mode, target_episode = choose_detail_resume_target(state, args.start_episode)
    if mode == "done":
        print("No missing episode found. State already satisfies expectedCount.")
        return 0

    controls = load_controls(Path(args.controls))
    if args.play_tap:
        controls = ControlPoints(play=parse_xy(args.play_tap), next=controls.next, source="cli-override")
    if args.next_tap:
        controls = ControlPoints(play=controls.play, next=parse_xy(args.next_tap), source="cli-override")

    print(f"[state] file: {state_path}")
    print(f"[state] captured episodes: {len(captured_episode_numbers(state))}")
    print(f"[state] last completed episode: {last_completed_episode(state) or 'none'}")
    print(f"[state] first target mode: {mode}")
    print(f"[state] first target episode: {target_episode or 'current page'}")
    print(f"[ui] controls source: {controls.source}")
    print(f"[ui] play tap: {controls.play[0]},{controls.play[1]}")
    print(f"[ui] next tap: {controls.next[0]},{controls.next[1]}")

    play_action: Callable[[], None] | None
    if args.current_action == "none":
        play_action = None
    elif args.current_action == "media":
        play_action = lambda: adb_keyevent(args.serial, 126)
    else:
        play_action = lambda: adb_tap(args.serial, controls.play)
    next_action = lambda: adb_tap(args.serial, controls.next)

    captured_this_run = 0
    next_expected_episode = target_episode
    while captured_this_run < args.max_tracks:
        expected_count = state.get("album", {}).get("expectedCount")
        if isinstance(expected_count, int) and next_expected_episode is not None and next_expected_episode > expected_count:
            print("[state] reached expectedCount")
            break

        if captured_this_run == 0 and mode == "current":
            print("[collect] capture current detail page", flush=True)
            record = capture_with_diagnostics(
                args.serial,
                timeout=args.log_timeout,
                diag_dir=Path(args.diag_dir),
                action=play_action,
                label=args.current_action,
            )
        else:
            print("[collect] trigger next episode", flush=True)
            record = capture_with_diagnostics(
                args.serial,
                timeout=args.log_timeout,
                diag_dir=Path(args.diag_dir),
                action=next_action,
                label="next",
            )

        status, _ = upsert_track(state, record)
        save_state(state_path, state)
        captured_this_run += 1

        episode = record.get("episodeNumber", "?")
        track_id = record.get("trackId", "?")
        title = record.get("trackTitle", "")
        print(f"[state] {status}: episode={episode} trackId={track_id} title={title}", flush=True)
        if next_expected_episode is not None and isinstance(episode, int) and episode != next_expected_episode:
            if episode > next_expected_episode:
                backfilled = backfill_missing_range_from_logcat(
                    args.serial,
                    state,
                    start_episode=next_expected_episode,
                    end_episode=episode - 1,
                )
                if backfilled:
                    save_state(state_path, state)
            print(
                f"[warn] expected episode {next_expected_episode}, but log says episode {episode}; continuing from log order",
                flush=True,
            )
        if isinstance(episode, int):
            next_expected_episode = episode + 1
        elif next_expected_episode is not None:
            next_expected_episode += 1

        if isinstance(expected_count, int) and last_completed_episode(state) is not None:
            if last_completed_episode(state) >= expected_count:
                print("[state] reached expectedCount")
                break
        if captured_this_run < args.max_tracks and args.between_delay > 0:
            time.sleep(args.between_delay)
    print(f"[collect] complete; captured this run: {captured_this_run}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Collect Ximalaya PlayStatisticsTrace logs through adb.")
    parser.add_argument("--serial", default=DEFAULT_SERIAL, help=f"adb serial, default: {DEFAULT_SERIAL}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="check adb and UI dump access")
    doctor.set_defaults(func=command_doctor)

    listen = subparsers.add_parser("listen", help="wait for one PlayStatisticsTrace log")
    listen.add_argument("--timeout", type=float, default=60, help="seconds to wait")
    listen.set_defaults(func=command_listen)

    calibrate = subparsers.add_parser("calibrate", help="detect and save fixed player-page controls")
    calibrate.add_argument("--controls", default=str(DEFAULT_CONTROLS_PATH), help="control JSON output path")
    calibrate.add_argument(
        "--doc",
        default=str(Path(__file__).resolve().parent / "docs" / "ui_controls.md"),
        help="human-readable control document output path",
    )
    calibrate.add_argument("--play-tap", default="", help="manual play coordinate override X,Y")
    calibrate.add_argument("--next-tap", default="", help="manual next coordinate override X,Y")
    calibrate.set_defaults(func=command_calibrate)

    backfill = subparsers.add_parser("backfill-logcat", help="backfill missing episodes from current logcat buffer")
    backfill.add_argument("--state", default="data/album.json", help="state JSON path")
    backfill.add_argument("--album-title", default="", help="album title metadata to store")
    backfill.add_argument("--expected-count", type=int, default=None, help="expected episode count")
    backfill.add_argument("--start-episode", type=int, required=True, help="first episode to backfill")
    backfill.add_argument("--end-episode", type=int, required=True, help="last episode to backfill")
    backfill.set_defaults(func=command_backfill_logcat)

    collect = subparsers.add_parser("collect", help="run resumable UI/logcat collection")
    collect.add_argument("--state", default="data/album.json", help="state JSON path")
    collect.add_argument("--album-title", default="", help="album title metadata to store")
    collect.add_argument("--expected-count", type=int, default=None, help="expected episode count")
    collect.add_argument(
        "--start-episode",
        type=int,
        default=None,
        help="label the current detail page as this episode; does not open the playlist",
    )
    collect.add_argument("--max-tracks", type=int, default=1, help="maximum tracks to capture this run")
    collect.add_argument("--log-timeout", type=float, default=45, help="seconds to wait for each log")
    collect.add_argument("--between-delay", type=float, default=2.0, help="seconds to wait after each captured log")
    collect.add_argument(
        "--current-action",
        choices=("play", "media", "none"),
        default="play",
        help="first action when state is empty or --start-episode is used",
    )
    collect.add_argument("--controls", default=str(DEFAULT_CONTROLS_PATH), help="fixed control JSON path")
    collect.add_argument("--play-tap", default="", help="manual play coordinate override X,Y")
    collect.add_argument("--next-tap", default="", help="manual next coordinate override X,Y")
    collect.add_argument("--diag-dir", default=str(DEFAULT_DIAG_DIR), help="where timeout UI dumps are written")
    collect.set_defaults(func=command_collect)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
