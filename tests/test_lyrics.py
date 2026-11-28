"""가사: 시간 붙이기/빼기, 파일 안(USLT) + .lrc 저장, 고친 가사의 시간 유지."""
import subprocess

import pytest
from mutagen.id3 import ID3

from core import lyrics as lyr
from core.lyrics import build_lrc, parse_lrc, read_lyrics, save_lyrics, strip_timestamps
from utils.paths import find_ffmpeg

SYNCED = "[ar:IU]\n[00:10.00]첫 줄\n[00:15.50]둘째 줄\n[00:20.00][01:00.00]후렴\n[00:30.00]넷째 줄\n"


def test_parse_and_strip():
    entries = parse_lrc(SYNCED)
    assert entries[0] == (10.0, "첫 줄")
    assert [t for _, t in entries] == ["첫 줄", "둘째 줄", "후렴", "넷째 줄", "후렴"]
    assert strip_timestamps(SYNCED) == "첫 줄\n둘째 줄\n후렴\n넷째 줄\n후렴"
    assert strip_timestamps("그냥 가사\n둘째") == "그냥 가사\n둘째"


def test_build_lrc_keeps_old_times_and_fills_inserted():
    old = parse_lrc("[00:10.00]a\n[00:20.00]b\n[00:30.00]c\n")
    out = parse_lrc(build_lrc(["a", "b 고침", "새 줄", "c"], old, 60))
    assert out[0] == (10.0, "a")
    assert out[1] == (20.0, "b 고침")  # 고친 줄은 예전 시간
    assert out[2] == (25.0, "새 줄")  # 끼운 줄은 앞뒤 사이
    assert out[3] == (30.0, "c")


def test_build_lrc_without_times_spreads_over_duration():
    out = parse_lrc(build_lrc(["a", "b", "c"], [], 40))
    times = [t for t, _ in out]
    assert times == sorted(times) and times[0] == 0.0 and times[-1] < 40


@pytest.fixture
def mp3(tmp_path):
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip("ffmpeg 없음")
    path = tmp_path / "곡.mp3"
    subprocess.run([ffmpeg, "-y", "-f", "lavfi", "-i", "sine=duration=3", str(path)], check=True, capture_output=True)
    return path


def test_save_read_and_edit(mp3):
    save_lyrics(mp3, strip_timestamps(SYNCED), SYNCED)
    lrc = mp3.with_suffix(".lrc")
    assert lrc.read_bytes().startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    assert "[00:15.50]둘째 줄" in lrc.read_text(encoding="utf-8-sig")
    uslt = ID3(str(mp3)).getall("USLT")[0].text
    assert "[" not in uslt and uslt.startswith("첫 줄")  # 파일 안에는 순수 가사만
    assert read_lyrics(mp3) == "첫 줄\n둘째 줄\n후렴\n넷째 줄\n후렴"

    # 화면에서 고친 뒤 '다시저장' → 시간은 그대로, 글만 바뀐다
    save_lyrics(mp3, "첫 줄\n둘째 줄 (고침)\n후렴\n넷째 줄\n후렴")
    assert "[00:15.50]둘째 줄 (고침)" in lrc.read_text(encoding="utf-8-sig")
    assert read_lyrics(mp3).splitlines()[1] == "둘째 줄 (고침)"
    assert ID3(str(mp3)).getall("USLT")[0].text.splitlines()[1] == "둘째 줄 (고침)"

    # 다 지우고 저장 → 가사 없음
    save_lyrics(mp3, "")
    assert not lrc.exists() and not ID3(str(mp3)).getall("USLT")
    assert read_lyrics(mp3) == ""


def test_fetch_prefers_synced_and_close_duration(monkeypatch):
    def fake_get(path, params, timeout):
        if path == "get":
            return None
        return [
            {"trackName": "Blueming", "duration": 400, "syncedLyrics": "[00:01.00]라이브", "plainLyrics": "라이브"},
            {"trackName": "Blueming", "duration": 201, "syncedLyrics": None, "plainLyrics": "글만"},
            {"trackName": "Blueming (블루밍)", "duration": 199, "syncedLyrics": "[00:01.00]정답", "plainLyrics": "정답"},
        ]

    monkeypatch.setattr(lyr, "_get", fake_get)
    found = lyr.fetch_lyrics("IU", "Blueming", 200)
    assert parse_lrc(found.synced) == [(1.0, "정답")]


def test_save_without_times_makes_no_lrc(mp3):
    """시간 정보가 없으면 .lrc 를 만들지 않는다 (곡 길이에 고르게 나눈 가짜 시간 금지)."""
    save_lyrics(mp3, "직접 넣은 가사\n둘째 줄")
    assert not mp3.with_suffix(".lrc").exists()
    assert ID3(str(mp3)).getall("USLT")[0].text == "직접 넣은 가사\n둘째 줄"
    assert read_lyrics(mp3) == "직접 넣은 가사\n둘째 줄"


def test_fetch_skips_other_song_of_same_artist(monkeypatch):
    monkeypatch.setattr(lyr, "_get", lambda path, params, timeout: None if path == "get" else
                        [{"trackName": "Love wins all", "duration": 200, "syncedLyrics": "[00:01.00]x"}])
    assert lyr.fetch_lyrics("IU", "Blueming", 200) is None


# ---------------------------------------------------------------- 싱크가 맞을 가사 고르기
LINES = ["sunrise over the quiet river", "벚꽃이 흩날리는 거리에서", "dancing in the neon light",
         "너의 목소리가 들려와", "never coming down tonight", "별처럼 반짝이는 눈빛",
         "hold my hand and run away", "바람이 불어오는 곳으로", "every heartbeat says your name",
         "끝없이 펼쳐진 하늘 아래"]


def lrc(times, lines=LINES):
    return "".join(f"{lyr._fmt_time(t)}{line}\n" for t, line in zip(times, lines))


def item(duration, times=None, lines=LINES, plain=None, name="Blueming"):
    return {"trackName": name, "duration": duration, "syncedLyrics": lrc(times, lines) if times else None,
            "plainLyrics": plain if plain is not None else "\n".join(lines)}


def cands(*items):
    return [c for c in (lyr._make_cand(i) for i in items) if c]


ALBUM = [8.71 + 4 * i for i in range(10)]  # 음원(217초) 버전 시간
MV = [t + 2.3 for t in ALBUM]  # 뮤비는 인트로가 2.3초 길다 (222초)


def starts(found):
    return [t for t, _ in parse_lrc(found.synced)]


def test_majority_of_same_length_wins():
    """같은 길이(222초) 가사 중 여러 사람이 따로 맞춘 시간이 일치하는 쪽을 고른다."""
    found = lyr.choose_lyrics(cands(
        item(222, ALBUM),  # 음원 시간을 길이만 222초로 잘못 올린 것
        item(222, MV),
        item(223, [t + 0.05 for t in MV]),  # 다른 사람이 따로 맞춤 (거의 같은 시간)
    ), 222.5)
    assert starts(found)[0] == pytest.approx(MV[0], abs=0.06)


def test_mislabeled_entry_loses_tie():
    """1:1 이면 다른 길이(217초) 버전의 시간과 똑같은 가사를 뒤로 미룬다."""
    found = lyr.choose_lyrics(cands(
        item(217, ALBUM), item(217, [t + 0.06 for t in ALBUM]),
        item(222, ALBUM),  # 217초 시간 그대로, 길이만 222초
        item(222, MV),
    ), 222.5)
    assert starts(found)[0] == pytest.approx(MV[0])


def test_rough_and_spam_lyrics_are_pushed_back():
    rough_times = [round(t) for t in MV]  # 전부 정각
    spam = lrc(rough_times) + "[00:50.00]{more lyrics at lyricsify.com/u/x}\n"
    c = lyr._make_cand({"trackName": "Blueming", "duration": 222, "syncedLyrics": spam})
    assert c.rough and not any("lyricsify" in line for _, line in c.entries)
    found = lyr.choose_lyrics(cands(
        {"trackName": "Blueming", "duration": 222, "syncedLyrics": spam},
        {"trackName": "Blueming", "duration": 222, "syncedLyrics": spam.replace("\n", " \n")},  # 같은 파일 재업로드
        item(222, MV),
    ), 222.5)
    assert starts(found)[0] == pytest.approx(MV[0])
    assert "lyricsify" not in found.synced


def test_no_same_length_lyrics_means_no_times():
    """같은 길이 가사도, 공식 자막도 없으면 시간 없이 가사만 (밀린 시간을 쓰지 않는다)."""
    found = lyr.choose_lyrics(cands(item(204, ALBUM), item(240, None)), 217.0)
    assert found.synced == "" and found.plain.splitlines() == LINES


def test_lyrics_longer_than_song_are_not_used():
    found = lyr.choose_lyrics(cands(item(222, [t + 300 for t in MV])), 222.5)
    assert found.synced == ""


# ---------------------------------------------------------------- 공식 자막으로 확인·보정
def cues(times, lines=LINES):
    return [(t, line) for t, line in zip(times, lines)]


def test_subtitles_shift_whole_song():
    """뮤비 인트로만큼 밀린 가사(음원 시간)를 자막에 맞춰 통째로 옮긴다."""
    found = lyr.choose_lyrics(cands(item(217, ALBUM)), 222.5, [cues([t - 0.4 for t in MV])])
    assert found.note == "공식 자막에 맞춰 보정"
    assert starts(found) == pytest.approx([t - 0.4 for t in MV], abs=0.05)


def test_subtitles_leave_good_lyrics_alone():
    """자막이 노래보다 살짝(1초 미만) 먼저 뜨는 건 따라가지 않는다."""
    found = lyr.choose_lyrics(cands(item(222, MV)), 222.5, [cues([t - 0.5 for t in MV])])
    assert found.note == "공식 자막과 일치"
    assert starts(found) == pytest.approx(MV)


def test_subtitles_pick_the_matching_version():
    found = lyr.choose_lyrics(cands(item(222, ALBUM), item(222, MV)), 222.5, [cues(MV)])
    assert found.note == "공식 자막과 일치" and starts(found) == pytest.approx(MV)


def test_subtitles_fix_inserted_break():
    """뮤비에만 있는 15초 댄스 브레이크 뒤쪽만 옮긴다. 자막에 없는 줄도 같이 옮겨진다."""
    album = [10, 14, 18, 22, 26, 40, 44, 48, 52, 56]
    mv = album[:5] + [t + 15 for t in album[5:]]
    sub = [c for k, c in enumerate(cues(mv)) if k != 5]  # 브레이크 직후 줄은 자막에 없음
    found = lyr.choose_lyrics(cands(item(208, album)), 223.0, [sub])
    assert starts(found) == pytest.approx(mv)


def test_translated_subtitles_are_ignored():
    other = cues(MV, [f"translated line number {k} words" for k in range(10)])
    found = lyr.choose_lyrics(cands(item(222, MV)), 222.5, [other])
    assert found.note == "같은 길이 가사 중 선택" and starts(found) == pytest.approx(MV)


def test_plain_lyrics_get_subtitle_times():
    found = lyr.choose_lyrics(cands(item(222, None)), 222.5, [cues(MV)])
    assert found.note == "공식 자막 시간으로 맞춤"
    assert starts(found) == pytest.approx(MV)


def test_match_lines_handles_split_lines_and_repeats():
    from core.lyric_sync import match_lines
    lines = ["I know you like that, right? 시선 고정, like that", "이미 가진 포스 here we come",
             "Flashing neon yeah", "별 같아", "Flashing neon yeah", "별 같아"]
    sub = [(40.25, "I know you like that right"), (41.88, "시선 고정 li li like that"),
           (43.59, "이미 가진 포스"), (73.61, "Flashing neon yeah"), (75.95, "별 같아"),
           (77.28, "Flashing neon yeah"), (79.10, "별 같아")]
    assert match_lines(lines, sub) == [(0, 40.25), (1, 43.59), (2, 73.61), (3, 75.95), (4, 77.28), (5, 79.10)]


def test_parse_json3_and_pick_tracks():
    from core.lyric_sync import parse_json3, pick_tracks
    data = {"events": [{"tStartMs": 0, "dDurationMs": 100},
                       {"tStartMs": 430, "segs": [{"utf8": "♪ ♪"}]},
                       {"tStartMs": 9000, "segs": [{"utf8": "♪ I'M GONNA SAY ALL THE\n"}, {"utf8": "WORDS ♪"}]},
                       {"tStartMs": 7400, "segs": [{"utf8": "FIRST THINGS FIRST"}]}]}
    assert parse_json3(data) == [(7.4, "FIRST THINGS FIRST"), (9.0, "I'M GONNA SAY ALL THE WORDS")]

    subs = {"en": [{"ext": "vtt", "url": "v"}, {"ext": "json3", "url": "en3"}],
            "ko": [{"ext": "json3", "url": "ko3"}], "live_chat": [{"ext": "json3", "url": "chat"}],
            "ja": [{"ext": "srt", "url": "ja"}]}
    korean = "벚꽃이 흩날리는 거리에서 너의 목소리가"
    assert pick_tracks(subs, korean) == [("ko", "ko3")]
    assert pick_tracks(subs, korean, "en") == [("en", "en3"), ("ko", "ko3")]
    assert pick_tracks(subs, "english only words") == [("en", "en3")]
    assert pick_tracks(None, korean) == []
