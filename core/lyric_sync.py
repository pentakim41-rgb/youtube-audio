"""가사 시간 맞추기: 공식 자막과 비교·보정, 여러 가사끼리 시간 비교.

LRCLIB 가사는 사람들이 올린 것이라 곡마다 정확도가 다르고,
뮤직비디오처럼 음원과 길이가 다른 버전이면 몇 초씩 밀려 있을 수 있다.
유튜브 영상에 올린 사람이 직접 단 공식 자막(자동 생성 자막 제외)이 있으면
그 시간은 영상 소리에 맞춰져 있으므로, 가사 줄을 자막 줄과 짝지어 시간을 확인·보정한다.
"""
from __future__ import annotations

import difflib
import json
import statistics
import unicodedata
import urllib.error
import urllib.request
from typing import Iterator

from utils.logger import get_logger

log = get_logger("lyric_sync")

Entry = tuple[float, str]  # (초, 가사 한 줄)
Cue = tuple[float, str]  # (자막 시작 초, 자막 글)

AGREE_SEC = 0.35  # 두 가사의 같은 줄 시간이 이만큼 안이면 '일치'
GOOD_SEC = 0.8  # 가사 줄과 자막 시작이 이만큼 안이면 '맞음' (자막은 보통 노래보다 살짝 먼저 뜬다)
_DEAD_SEC = 0.8  # 이보다 작은 차이는 고치지 않는다 (자막의 '살짝 먼저'를 따라가지 않게)
_OUTLIER_SEC = 1.5  # 주변과 이만큼 다른 짝은 잘못 짝지은 것으로 보고 뺀다
_STEP_SEC = 1.0  # 이웃한 두 기준점의 보정값이 이만큼 다르면 사이에 끼어든 구간(댄스 브레이크 등)이 있다고 본다
_MAX_TRACKS = 2  # 자막은 최대 두 언어만 받아 본다


def norm(text: str) -> str:
    """비교용 글자: 소문자, 글자·숫자만 (띄어쓰기·문장부호·♪ 제거)."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in text if ch.isalnum())


# ---------------------------------------------------------------- 유튜브 공식 자막
def _script_lang(text: str) -> str:
    """가사 글자로 언어를 어림한다 (자막 언어 고르기용)."""
    count = {"ko": 0, "ja": 0, "zh": 0}
    for ch in text:
        o = ord(ch)
        if 0xAC00 <= o <= 0xD7A3 or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
            count["ko"] += 1
        elif 0x3040 <= o <= 0x30FF:
            count["ja"] += 1
        elif 0x4E00 <= o <= 0x9FFF:
            count["zh"] += 1
    if count["ko"] >= 5:
        return "ko"
    if count["ja"] >= 5:
        return "ja"
    if count["zh"] >= 5:
        return "zh"
    return "en"


def pick_tracks(subtitles: dict | None, lyrics_text: str, language: str | None = None) -> list[tuple[str, str]]:
    """받아 볼 자막 [(언어, json3 주소)]. 영상 언어 → 가사 글자로 어림한 언어 순."""
    if not subtitles:
        return []
    want: list[str] = []
    for lang in (language, _script_lang(lyrics_text)):
        base = (lang or "").split("-")[0].lower()
        if base and base not in want:
            want.append(base)

    def json3(fmts) -> str | None:
        return next((f["url"] for f in fmts or [] if f.get("ext") == "json3" and f.get("url")), None)

    tracks = [(lang, json3(fmts)) for lang, fmts in subtitles.items() if lang != "live_chat"]
    tracks = [(lang, url) for lang, url in tracks if url]
    out = [t for w in want for t in tracks if t[0].split("-")[0].lower() == w]
    if not out and len(tracks) == 1:
        out = tracks  # 언어를 몰라도 자막이 하나뿐이면 맞춰 본다 (글이 안 맞으면 어차피 버려진다)
    unique: list[tuple[str, str]] = []
    for t in out:
        if t not in unique:
            unique.append(t)
    return unique[:_MAX_TRACKS]


def parse_json3(data: dict) -> list[Cue]:
    """유튜브 json3 자막 → [(시작 초, 글)]."""
    cues: list[Cue] = []
    for ev in data.get("events") or []:
        segs = ev.get("segs")
        if not segs or "tStartMs" not in ev:
            continue
        text = " ".join("".join(s.get("utf8", "") for s in segs).replace("♪", " ").split())
        if norm(text):
            cues.append((ev["tStartMs"] / 1000.0, text))
    cues.sort(key=lambda c: c[0])
    return cues


def fetch_cues(url: str, timeout: float = 10.0) -> list[Cue]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return parse_json3(json.loads(resp.read().decode("utf-8")))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        log.info("자막 받기 실패: %s", exc)
        return []


def official_cues(subtitles: dict | None, lyrics_text: str, language: str | None = None,
                  timeout: float = 10.0) -> Iterator[list[Cue]]:
    """영상의 공식 자막들 (언어별 한 묶음씩). 앞 언어가 가사와 맞으면 뒤 언어는 받지 않도록 하나씩 내준다."""
    for lang, url in pick_tracks(subtitles, lyrics_text, language):
        cues = fetch_cues(url, timeout)
        if cues:
            log.info("공식 자막 %s: %d줄", lang, len(cues))
            yield cues


# ---------------------------------------------------------------- 가사 줄 ↔ 자막 줄 짝짓기
def _sim(a: str, b: str) -> float:
    """두 줄이 같은 곳에서 시작하는지 (앞부분 비교). 한 줄이 둘로 나뉘거나 합쳐진 경우도 잡는다."""
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    if n < 3 or n / max(len(a), len(b)) < 0.3:
        return 0.0
    pa, pb = a[:n], b[:n]
    sa = set(pa)
    if len(sa & set(pb)) < 0.5 * len(sa):
        return 0.0
    r = difflib.SequenceMatcher(None, pa, pb, autojunk=False).ratio()
    return r if r >= 0.7 else 0.0


def match_lines(lines: list[str], cues: list[Cue]) -> list[tuple[int, float]]:
    """가사 줄을 자막 줄과 순서대로 짝짓는다 → [(가사 줄 번호, 그 줄에 해당하는 자막 시작 초)]."""
    a = [norm(x) for x in lines]
    b = [norm(c[1]) for c in cues]
    n, m = len(a), len(b)
    if not n or not m:
        return []
    sim = [[_sim(a[i], b[j]) for j in range(m)] for i in range(n)]
    score = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        row, prev = score[i], score[i - 1]
        for j in range(1, m + 1):
            best = prev[j] if prev[j] >= row[j - 1] else row[j - 1]
            s = sim[i - 1][j - 1]
            if s and prev[j - 1] + s > best:
                best = prev[j - 1] + s
            row[j] = best
    pairs = []
    i, j = n, m
    while i and j:
        s = sim[i - 1][j - 1]
        if s and score[i][j] == score[i - 1][j - 1] + s:
            pairs.append((i - 1, cues[j - 1][0]))
            i, j = i - 1, j - 1
        elif score[i - 1][j] >= score[i][j - 1]:
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    return pairs


def count_good(entries: list[Entry], anchors: list[tuple[int, float]]) -> int:
    """짝지은 줄 중 지금 시간 그대로도 자막과 맞는 줄 수."""
    return sum(abs(t - entries[i][0]) <= GOOD_SEC for i, t in anchors)


def _running_median(vals: list[float], k: int = 5) -> list[float]:
    h = k // 2
    return [statistics.median(vals[max(0, i - h): i + h + 1]) for i in range(len(vals))]


def correct_offsets(entries: list[Entry], anchors: list[tuple[int, float]]) -> list[Entry] | None:
    """자막과 짝지은 줄을 기준으로 가사 시간을 고친다. 기준점이 모자라면 None.

    - 곡 전체가 일정하게 밀린 경우(뮤비 인트로)와
    - 중간에 음원에 없는 구간이 끼어 뒤쪽만 밀린 경우(댄스 브레이크)를 함께 처리한다.
    - 1초 미만 차이는 원래 시간을 그대로 둔다.
    """
    if not entries or len(anchors) < 3:
        return None
    offs = [t - entries[i][0] for i, t in anchors]
    med = _running_median(offs)
    keep = [(i, d) for (i, _), d, md in zip(anchors, offs, med) if abs(d - md) <= _OUTLIER_SEC]
    if len(keep) < 3:
        return None
    smooth = _running_median([d for _, d in keep])
    anc = [(i, s) for (i, _), s in zip(keep, smooth)]

    n = len(entries)
    off = [0.0] * n
    first_i, first_s = anc[0]
    for k in range(first_i + 1):
        off[k] = first_s
    for (ia, sa), (ib, sb) in zip(anc, anc[1:]):
        off[ia] = sa
        ta, tb = entries[ia][0], entries[ib][0]
        if abs(sa - sb) <= _STEP_SEC:
            for k in range(ia + 1, ib):
                w = (entries[k][0] - ta) / (tb - ta) if tb > ta else 0.0
                off[k] = sa + (sb - sa) * w
        else:  # 끼어든 구간은 두 기준점 사이에서 줄 간격이 가장 긴 곳으로 본다
            gap_at = max(range(ia, ib), key=lambda k: entries[k + 1][0] - entries[k][0])
            for k in range(ia + 1, ib):
                off[k] = sa if k <= gap_at else sb
    last_i, last_s = anc[-1]
    for k in range(last_i, n):
        off[k] = last_s

    out: list[Entry] = []
    prev = 0.0
    for (t, text), o in zip(entries, off):
        if abs(o) < _DEAD_SEC:
            o = 0.0
        prev = max(prev, t + o, 0.0)  # 시간은 뒤로 가지 않게
        out.append((round(prev, 2), text))
    return out


# ---------------------------------------------------------------- 가사끼리 시간 비교
def agree(a: list[Entry], b: list[Entry]) -> bool:
    """두 가사의 같은 줄들이 거의 같은 시간에 있는지 (각자 따로 맞췄는데 같으면 정확할 가능성이 높다)."""
    ta = [(t, norm(x)) for t, x in a if norm(x)]
    tb = [(t, norm(x)) for t, x in b if norm(x)]
    if not ta or not tb:
        return False
    sm = difflib.SequenceMatcher(None, [x for _, x in ta], [x for _, x in tb], autojunk=False)
    diffs = [abs(ta[blk.a + k][0] - tb[blk.b + k][0])
             for blk in sm.get_matching_blocks() for k in range(blk.size)]
    if not diffs or len(diffs) < 0.6 * min(len(ta), len(tb)):
        return False
    return sum(d <= AGREE_SEC for d in diffs) >= 0.7 * len(diffs)
