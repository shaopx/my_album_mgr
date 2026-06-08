import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from album_mgr import choose_detail_resume_target, parse_play_statistics_line, split_top_level_fields


SAMPLE = (
    "06-07 12:00:01.234 I/PlayStatisticsTrace(123): event=startPlay 启播, "
    "PlayStatisticsRecord(trackId=271464854, albumId=34588643, "
    "trackTitle='24上古史-西周/周人在关中平原的迁徙路线', duration=595, "
    "nextType=3, rec_src='', rec_track='', playSource='0', "
    "playUrl='https://audiopay.pcdn.xmcdn.com/download/1.0.0/a.m4a?sign=abc&duration=595&is_charge=true', "
    "quality=2, validPlay=false, listenedDuration=0.0, "
    "ubtSource='[{\"metaId\":37306,\"props\":{\"tabName\":\"播放历史\",\"trackId\":\"270667927\"}}]', "
    "isPaidTrack=true, isPaidAlbum=true, aiSectionId=0)"
)


def test_split_top_level_fields_keeps_quoted_json_together():
    fields = split_top_level_fields(
        "a=1, b='[{\"x\":1,\"y\":2}]', c=false, d='hello, world'"
    )
    assert fields == ["a=1", "b='[{\"x\":1,\"y\":2}]'", "c=false", "d='hello, world'"]


def test_parse_play_statistics_line():
    parsed = parse_play_statistics_line(SAMPLE)
    assert parsed["event"] == "startPlay"
    assert parsed["trackId"] == 271464854
    assert parsed["albumId"] == 34588643
    assert parsed["episodeNumber"] == 24
    assert parsed["trackTitle"] == "24上古史-西周/周人在关中平原的迁徙路线"
    assert parsed["duration"] == 595
    assert parsed["quality"] == 2
    assert parsed["validPlay"] is False
    assert parsed["listenedDuration"] == 0.0
    assert parsed["isPaidTrack"] is True
    assert parsed["playUrl"].startswith("https://audiopay.pcdn.xmcdn.com/")
    json.loads(parsed["ubtSource"])


def test_detail_resume_uses_last_completed_episode_not_first_gap():
    state = {
        "album": {"expectedCount": 10},
        "tracks": [
            {"episodeNumber": 1},
            {"episodeNumber": 2},
            {"episodeNumber": 4},
        ],
    }
    assert choose_detail_resume_target(state, None) == ("next-from-last", 5)
