"""가사 찾기·저장·읽기.

가사는 두 곳에 함께 저장한다.
  1) 음악 파일 안의 USLT 태그 — 시간 없이 순수 가사만
  2) 같은 이름의 .lrc 파일 — 줄마다 시간이 붙어 있어 워크맨 등에서 노래에 맞춰 넘어간다
     (믿을 만한 시간이 있을 때만 만든다. 시간을 지어내 붙이지 않는다)
화면에는 시간을 빼고 순수 가사만 보여 주고, 저장할 때 시간은 프로그램이 알아서 맞춘다.

가사 출처: LRCLIB (https://lrclib.net, 무료·키 없음). 사람들이 올린 가사라 정확도가 제각각이어서 이렇게 고른다.
  1) 영상에 공식 자막이 있으면 자막과 가장 잘 맞는 가사를 고르고, 밀려 있으면 자막에 맞춰 고친다
  2) 자막이 없으면 받은 곡과 길이가 같은(±3초) 가사 중, 여러 사람이 따로 올린 시간이 서로 일치하는 것
     (대충 만든 가사 — 시간이 전부 정각이거나 광고 줄이 있는 것 — 는 뒤로 미룬다)
  3) 둘 다 안 되면 시간 없이 가사만 저장한다
"""
from __future__ import annotations

import difflib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from mutagen import File as MutagenFile
from mutagen.id3 import ID3, USLT, ID3NoHeaderError
from mutagen.wave import WAVE

from core.lyric_sync import Cue, agree, correct_offsets, count_good, match_lines, norm, official_cues
from utils.logger import get_logger

log = get_logger("lyrics")

_API = "https://lrclib.net/api"
_UA = {"User-Agent": "YouTubeAudioDownloader (https://github.com/pentakim41-rgb/youtube-audio)"}
_UTF16 = 1  # mutagen Encoding.UTF16
_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_SEC_PER_LINE = 4.0  # 곡 길이를 모를 때 줄 간격
_SAME_VERSION_SEC = 3.0  # 받은 곡과 길이 차이가 이 안이면 같은 버전(같은 시간)으로 본다
_SPAM = re.compile(r"https?://|www\.|lyricsify|\.(?:com|net|org)\b", re.I)  # 가사 사이트 광고 줄


@dataclass
class Lyrics:
    synced: str = ""  # LRC 형식 ([mm:ss.xx] 가사). 믿을 만한 시간이 없으면 빈 글
    plain: str = ""  # 시간 없는 가사
    note: str = ""  # 어떻게 골랐는지 (기록용)

    def __bool__(self) -> bool:
        return bool(self.synced.strip() or self.plain.strip())


# ---------------------------------------------------------------- LRC 다루기
def parse_lrc(text: str) -> list[tuple[float, str]]:
    """LRC → [(초, 가사)] 시간순. [ar:..] 같은 정보 줄은 버린다."""
    out: list[tuple[float, str]] = []
    for raw in text.splitlines():
        stamps = []
        rest = raw.strip()
        while (m := _TIME.match(rest)):
            stamps.append(int(m.group(1)) * 60 + float(m.group(2).replace(":", ".")))
            rest = rest[m.end():]
        for sec in stamps:  # 한 줄에 시간이 여러 개면 (후렴 반복) 각각 한 줄로
            out.append((sec, rest.strip()))
    out.sort(key=lambda x: x[0])
    return out


def strip_timestamps(text: str) -> str:
    """LRC 에서 시간을 빼고 순수 가사만. 시간이 없는 글이면 그대로."""
    entries = parse_lrc(text)
    if not entries:
        return text.strip()
    return "\n".join(line for _, line in entries).strip()


def _fmt_time(sec: float) -> str:
    cs = int(round(max(sec, 0.0) * 100))
    m, cs = divmod(cs, 6000)
    return f"[{m:02d}:{cs // 100:02d}.{cs % 100:02d}]"


def format_lrc(entries: list[tuple[float, str]]) -> str:
    return "".join(f"{_fmt_time(t)}{line}\n" for t, line in entries)


def build_lrc(lines: list[str], old: list[tuple[float, str]], duration: float | None) -> str:
    """고친 가사 줄에 시간을 붙인다.

    예전 .lrc 와 같거나 고쳐 쓴 줄은 예전 시간을 그대로 쓰고,
    새로 끼워 넣은 줄은 앞뒤 줄 사이 시간으로 나눠 준다.
    예전 시간이 없으면 곡 길이에 고르게 나눈다.
    """
    n = len(lines)
    if not n:
        return ""
    times: list[float | None] = [None] * n
    if old:
        sm = difflib.SequenceMatcher(a=[t for _, t in old], b=lines, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("equal", "replace"):
                for k in range(min(i2 - i1, j2 - j1)):
                    times[j1 + k] = old[i1 + k][0]
    end = float(duration) if duration else None

    # 비어 있는 구간을 앞뒤 시간 사이로 고르게 채운다
    i = 0
    while i < n:
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < n and times[j] is None:
            j += 1
        start = times[i - 1] if i > 0 else 0.0
        if j < n:
            stop = times[j]
        elif end and end > start:
            stop = end
        else:
            stop = start + _SEC_PER_LINE * (j - i + 1)
        step = (stop - start) / (j - i + 1)
        for k in range(i, j):
            times[k] = start + step * (k - i + (1 if i > 0 else 0))
        i = j

    out, last = [], 0.0
    for sec, line in zip(times, lines):
        last = max(last, sec or 0.0)  # 시간은 뒤로 가지 않게
        out.append(f"{_fmt_time(last)}{line}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 가사 찾기 (LRCLIB)
def _get(path: str, params: dict, timeout: float):
    url = f"{_API}/{path}?{urllib.parse.urlencode(params)}"
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            log.info("LRCLIB 오류 %s: %s", exc.code, url)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        log.info("LRCLIB 연결 실패: %s", exc)
    return None


def _simplify(title: str) -> str:
    """(feat. ..), [Live] 같은 괄호를 뺀 제목 (검색 보조용)."""
    return re.sub(r"\s*[(\[].*?[)\]]", "", title).strip() or title


def _key(text: str) -> str:
    """제목 비교용: 소문자, 글자·숫자만."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


@dataclass
class _Cand:
    """LRCLIB 에서 찾은 가사 하나."""
    duration: float | None  # 이 가사를 맞춘 곡의 길이
    entries: list[tuple[float, str]]  # 시간 붙은 가사 (없으면 빈 목록)
    text: str  # 시간 없는 가사
    rough: bool = False  # 대충 만든 흔적: 시간이 전부 정각이거나 광고 줄이 섞여 있음


def _make_cand(item) -> _Cand | None:
    if not isinstance(item, dict) or item.get("instrumental"):
        return None
    raw = parse_lrc(item.get("syncedLyrics") or "")
    entries = [(t, line) for t, line in raw if not _SPAM.search(line)]
    timed = [t for t, line in entries if line]
    if not timed:
        entries = []
    on_the_second = sum(abs(t - round(t)) < 0.005 for t in timed)
    rough = len(entries) != len(raw) or (len(timed) >= 4 and on_the_second >= 0.9 * len(timed))
    if entries:
        text = "\n".join(line for _, line in entries).strip()
    else:
        lines = (item.get("plainLyrics") or "").splitlines()
        text = "\n".join(ln for ln in lines if not _SPAM.search(ln)).strip()
    if not text:
        return None
    try:
        duration = float(item["duration"]) if item.get("duration") else None
    except (TypeError, ValueError):
        duration = None
    return _Cand(duration, entries, text, rough)


def _candidates(artist: str, title: str, duration: float | None, timeout: float) -> list[_Cand]:
    """이 곡의 가사 후보 전부 (같은 가수의 다른 곡은 뺀다)."""
    items: list = []
    if artist and duration:
        exact = _get("get", {"artist_name": artist, "track_name": title, "duration": int(round(duration))}, timeout)
        if isinstance(exact, dict):
            items.append(exact)
    for params in ({"artist_name": artist, "track_name": title},
                   {"artist_name": artist, "track_name": _simplify(title)},
                   {"q": f"{artist} {_simplify(title)}".strip()}):
        if not params.get("artist_name", True):
            continue
        data = _get("search", params, timeout)
        if isinstance(data, list) and data:
            items.extend(data)
            break

    want = _key(_simplify(title))
    seen: set = set()
    out: list[_Cand] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("id") is not None:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
        got = _key(item.get("trackName") or "")
        if not got or (want not in got and _key(_simplify(item.get("trackName") or "")) not in _key(title)):
            continue  # 같은 가수의 다른 곡
        cand = _make_cand(item)
        if cand:
            out.append(cand)
    return out


def choose_lyrics(cands: list[_Cand], duration: float | None, cue_sets: Iterable[list[Cue]] = ()) -> Lyrics | None:
    """후보 중 받은 곡과 싱크가 맞을 가능성이 가장 높은 가사를 고른다.

    cue_sets: 영상의 공식 자막 (언어별 한 묶음씩, 필요할 때 받아 오도록 iterable)
    """
    if not cands:
        return None

    def gap(c: _Cand) -> float:
        if not duration:
            return 0.0
        return abs(c.duration - duration) if c.duration else float("inf")

    synced: list[_Cand] = []
    seen: set = set()
    for c in sorted(cands, key=gap):
        if not c.entries or (duration and c.entries[-1][0] > duration + 2):
            continue  # 곡보다 긴 가사는 다른 버전
        key = tuple((round(t, 2), norm(line)) for t, line in c.entries if norm(line))
        if key in seen:
            continue  # 같은 파일을 여러 번 올린 것은 하나로 센다
        seen.add(key)
        synced.append(c)
    base = min(cands, key=gap)

    # 1) 공식 자막: 자막과 가장 잘 맞는 가사를 고르고, 밀려 있으면 자막에 맞춰 고친다
    for cues in cue_sets:
        best = None
        for c in synced[:10]:
            anchors = match_lines([line for _, line in c.entries], cues)
            n_text = sum(1 for _, line in c.entries if norm(line))
            if len(anchors) < max(3, 0.3 * n_text):
                continue  # 글이 안 맞음 (번역 자막 등)
            rank = (count_good(c.entries, anchors), len(anchors))
            if best is None or rank > best[0]:
                best = (rank, c, anchors)
        if best:
            _, c, anchors = best
            fixed = correct_offsets(c.entries, anchors) or c.entries
            moved = max(abs(a[0] - b[0]) for a, b in zip(fixed, c.entries))
            note = "공식 자막에 맞춰 보정" if moved >= 0.01 else "공식 자막과 일치"
            return Lyrics(format_lrc(fixed), c.text, note)
        # 시간 붙은 가사가 자막과 안 맞으면, 가사 글만 가져와 자막 시간을 붙인다
        lines = base.text.splitlines()
        anchors = match_lines(lines, cues)
        n_text = sum(1 for line in lines if norm(line))
        if n_text and len(anchors) >= max(3, 0.5 * n_text):
            lrc = build_lrc(lines, [(t, lines[i]) for i, t in anchors], duration)
            return Lyrics(lrc, base.text, "공식 자막 시간으로 맞춤")

    # 2) 같은 길이의 가사 중 여러 사람이 따로 올린 시간이 서로 일치하는 것
    near = [c for c in synced if gap(c) <= _SAME_VERSION_SEC]
    if near:
        far = [c for c in synced if gap(c) > _SAME_VERSION_SEC]

        def rank_near(c: _Cand):
            support = sum(agree(c.entries, o.entries) for o in near if o is not c)
            # 다른 길이 버전의 시간과 일치하면 그 버전용 가사를 길이만 바꿔 올렸을 가능성
            elsewhere = sum(agree(c.entries, o.entries) for o in far)
            return (c.rough, -support, elsewhere, gap(c))

        best_near = min(near, key=rank_near)
        return Lyrics(format_lrc(best_near.entries), best_near.text, "같은 길이 가사 중 선택")

    # 3) 믿을 만한 시간이 없으면 가사만 (시간을 지어내지 않는다)
    return Lyrics("", base.text, "시간 정보 없음")


def fetch_lyrics(artist: str, title: str, duration: float | None = None, timeout: float = 10.0,
                 subtitles: dict | None = None, language: str | None = None) -> Lyrics | None:
    """가수·제목으로 가사를 찾아 싱크가 맞을 가능성이 가장 높은 것을 고른다. 못 찾으면 None.

    duration : 받은 곡의 실제 길이(초)
    subtitles: yt-dlp info 의 'subtitles' (영상 올린 사람이 단 공식 자막)
    language : yt-dlp info 의 'language' (영상 언어)
    """
    if not title:
        return None
    cands = _candidates(artist, title, duration, timeout)
    if not cands:
        return None
    sample = "\n".join(c.text for c in cands[:3])
    return choose_lyrics(cands, duration, official_cues(subtitles, sample, language, timeout))


# ---------------------------------------------------------------- 저장 / 읽기
def lrc_path(audio: Path) -> Path:
    return audio.with_suffix(".lrc")


def _id3_of(audio: Path):
    """(태그 객체, 저장 함수)."""
    if audio.suffix.lower() == ".wav":
        wav = WAVE(str(audio))
        if wav.tags is None:
            wav.add_tags()
        return wav.tags, lambda: wav.save(v2_version=3)
    try:
        tags = ID3(str(audio))
    except ID3NoHeaderError:
        tags = ID3()
    return tags, lambda: tags.save(str(audio), v2_version=3)


def embed_lyrics(audio: Path, text: str) -> None:
    """파일 안의 USLT 태그에 순수 가사를 넣는다. 빈 글이면 지운다."""
    tags, save = _id3_of(audio)
    tags.delall("USLT")
    text = text.strip()
    if text:
        tags.add(USLT(encoding=_UTF16, lang="kor", desc="", text=text))
    save()


def audio_duration(audio: Path) -> float | None:
    """음악 파일의 실제 길이(초)."""
    try:
        f = MutagenFile(str(audio))
        return float(f.info.length) if f and f.info else None
    except Exception:
        return None


def save_lyrics(audio: Path, text: str, synced: str = "") -> None:
    """가사를 음악 파일(USLT)과 .lrc 에 함께 저장.

    text  : 화면에 보이는 순수 가사
    synced: 처음 받은 시간 붙은 가사 (있으면 이 시간을 쓴다). 없으면 기존 .lrc 시간을 이어 쓴다.
    시간 정보가 전혀 없으면 .lrc 를 만들지 않는다 (곡 길이에 고르게 나눈 가짜 시간은 노래와 안 맞는다).
    """
    plain = strip_timestamps(text) if _TIME.search(text) else text.strip()
    embed_lyrics(audio, plain)
    lrc = lrc_path(audio)
    old: list[tuple[float, str]] = []
    if plain and synced:
        old = parse_lrc(synced)
    elif plain and lrc.is_file():
        old = parse_lrc(lrc.read_text(encoding="utf-8-sig", errors="replace"))
    if not old:
        lrc.unlink(missing_ok=True)
        return
    content = build_lrc(plain.splitlines(), old, audio_duration(audio))
    lrc.write_text(content, encoding="utf-8-sig")  # BOM: 기기들이 한글을 UTF-8 로 알아보게


def read_lyrics(audio: Path) -> str:
    """보여 줄 순수 가사. .lrc 가 있으면 그것을, 없으면 파일 안의 USLT 를 읽는다."""
    lrc = lrc_path(audio)
    if lrc.is_file():
        try:
            return strip_timestamps(lrc.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            pass
    try:
        tags, _ = _id3_of(audio)
        frames = tags.getall("USLT")
        return str(frames[0].text).strip() if frames else ""
    except Exception:
        return ""
