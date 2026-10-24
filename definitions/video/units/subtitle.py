"""字幕（SRT）生成——干净重写。

设计原则：一句 = 一条字幕，**仅在超出平台规范时才切分**（不做激进的语义递归切分）。
平台规范约束：每行字符数、最多行数、单条最短/最长时长。超限时按字符比例分配时间切分，
切点优先落在标点（CJK）或空格（拉丁）边界。
"""

from __future__ import annotations

import math
from pathlib import Path

# 句末/可断句标点（CJK + 拉丁）
_BREAK_PUNCT = "，。、！？；：,.!?;:…"
_CJK_KEYS = ("zh", "中文", "简体", "繁体", "ja", "japanese", "日", "ko", "korean", "韩", "한")
_ZH_KEYS = ("zh", "中文", "简体", "繁体", "chinese")

# ── 中文数字 → 阿拉伯数字 ────────────────────────────────────────────────────
# B站等平台在六四（6月4日）周年窗口对「六月」等中文日期表述会触发"敏感词"误拦；
# 统一把中文数字转阿拉伯数字（六月→6月）规避，同时数字表达更规范。
_CN_DIG = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_SMALLU = {"十": 10, "百": 100, "千": 1000}
_CN_SMALL = set(_CN_DIG) | set(_CN_SMALLU)   # 转成数字
_CN_BIG = {"万", "亿"}                         # 保留作单位（六万→6万）
_CN_NUM = _CN_SMALL | _CN_BIG
# 单字数字仅在其后紧跟这些单位/量词/日期时才转，避免误伤 一些/一起/一直 等
_CN_SAFE_FOLLOW = set("月日号年周岁个艘场次名位张款版倍元块度分钟点万亿")
# 这些是词/习语而非数字，强制跳过
_CN_SKIP = {"十分", "万一", "一点", "一下", "一些", "一起", "一直", "一定", "一样", "一切",
            "一旦", "一般", "一系列", "一部分", "第一", "三角", "四处", "百分", "千万",
            "万分", "十足", "一时", "一面", "一一", "一二", "再三", "三三两两", "数一数二",
            "十全十美", "乱七八糟", "一方面"}


def _cn2int(s: str) -> int | None:
    if not s or any(c not in _CN_SMALL for c in s):
        return None
    total = num = 0
    for c in s:
        if c in _CN_DIG:
            num = _CN_DIG[c]
        else:
            u = _CN_SMALLU[c]
            if num == 0 and u == 10:
                num = 1
            total += num * u
            num = 0
    return total + num


def _cn_conv_run(run: str) -> str:
    """整段数字串转写：万/亿 保留作单位，其余小段转阿拉伯。"""
    out = cur = ""
    for c in run:
        if c in _CN_BIG:
            if cur:
                out += str(_cn2int(cur))
                cur = ""
            out += c
        else:
            cur += c
    if cur:
        out += str(_cn2int(cur))
    return out


def cn_numerals_to_arabic(text: str) -> str:
    """把文本中作数字用的中文数字转为阿拉伯数字（六月→6月、十三号→13号、六万→6万）。

    保守：多字数字串/含万亿的串直接转；单字数字仅当其后是单位/量词/日期时转；
    习语（一些/一起/一一…）跳过。
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        c = text[i]
        if c in _CN_NUM:
            j = i
            while j < len(text) and text[j] in _CN_NUM:
                j += 1
            run = text[i:j]
            follow = text[j] if j < len(text) else ""
            do = False
            if run in _CN_SKIP or (run + follow) in _CN_SKIP:
                do = False
            elif len([x for x in run if x in _CN_SMALL]) >= 2 or any(x in _CN_BIG for x in run):
                do = True
            elif follow in _CN_SAFE_FOLLOW:
                do = True
            if do:
                nv = _cn_conv_run(run)
                if nv:
                    out.append(nv)
                    i = j
                    continue
            out.append(run)
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _is_zh(lang: str) -> bool:
    low = (lang or "").lower()
    return any(k in low for k in _ZH_KEYS)


def _is_cjk(lang: str) -> bool:
    l = (lang or "").lower()
    return any(k in l for k in _CJK_KEYS)


def _limits(cjk: bool) -> tuple[int, int, float, float]:
    """返回 (每行字符上限, 最多行数, 单条最短秒, 单条最长秒)。"""
    if cjk:
        return 18, 2, 1.0, 6.0      # 中日韩：每行 ~18 字，2 行
    return 42, 2, 1.0, 6.0          # 拉丁：每行 ~42 字符，2 行


def format_srt_time(seconds: float) -> str:
    """秒 → SRT 时间戳 HH:MM:SS,mmm。"""
    if seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _best_cut(s: str, target: float, cjk: bool) -> int:
    """在 target 附近找最佳切点：优先标点后、其次空格，最后退化到 target。"""
    n = len(s)
    t = int(round(target))
    lo = max(1, int(t * 0.5))
    hi = min(n - 1, int(t * 1.5) + 1)
    if lo >= hi:
        return max(1, min(t, n - 1))

    best = None
    for i in range(lo, hi):              # 标点边界：在标点之后切
        if s[i - 1] in _BREAK_PUNCT:
            if best is None or abs(i - t) < abs(best - t):
                best = i
    if best is not None:
        return best
    if not cjk:                          # 拉丁：退化到空格
        for i in range(lo, hi):
            if s[i] == " ":
                if best is None or abs(i - t) < abs(best - t):
                    best = i
        if best is not None:
            return best
    return max(1, min(t, n - 1))


def _split_text(text: str, n: int, cjk: bool) -> list[str]:
    """把 text 切成 n 块，每块尽量等长、切点落在边界。"""
    if n <= 1:
        return [text]
    chunks: list[str] = []
    rest = text.strip()
    for k in range(n - 1, 0, -1):
        if not rest:
            break
        cut = _best_cut(rest, len(rest) / (k + 1), cjk)
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return [c for c in chunks if c]


def _wrap_lines(text: str, per_line: int, cjk: bool) -> str:
    """单行超长时插一个换行成两行（已保证 ≤ 2 行容量）。"""
    if len(text) <= per_line:
        return text
    cut = _best_cut(text, len(text) / 2, cjk)
    return text[:cut].strip() + "\n" + text[cut:].strip()


def split_cue(start: float, end: float, text: str, lang: str) -> list[tuple[float, float, str]]:
    """把一条字幕按平台规范切分（仅超限才切）。返回 [(start, end, 多行文本)]。"""
    text = " ".join(text.split()).strip() if not _is_cjk(lang) else text.strip()
    if not text:
        return []
    cjk = _is_cjk(lang)
    per_line, max_lines, min_dur, max_dur = _limits(cjk)
    max_chars = per_line * max_lines
    dur = max(0.0, end - start)

    # 文本不超长：单条；时长过长仅钳到 max_dur，不为时长把短文本切碎
    if len(text) <= max_chars:
        e = end if dur <= max_dur else start + max_dur
        return [(start, e, _wrap_lines(text, per_line, cjk))]

    # 文本超长：按字数切（并参考时长上限）
    n = max(
        math.ceil(len(text) / max_chars),
        math.ceil(dur / max_dur) if max_dur > 0 else 1,
    )
    parts = _split_text(text, n, cjk)
    if len(parts) <= 1:
        return [(start, end, _wrap_lines(text, per_line, cjk))]

    total = sum(len(p) for p in parts) or 1
    cues: list[tuple[float, float, str]] = []
    t = start
    for idx, p in enumerate(parts):
        seg = dur * len(p) / total
        e = end if idx == len(parts) - 1 else min(end, t + seg)
        if e - t < min_dur:
            e = min(end, t + min_dur)
        cues.append((t, e, _wrap_lines(p, per_line, cjk)))
        t = e
    return cues


def write_srt(
    path: Path,
    segments: list[dict],
    *,
    text_key: str,
    start_key: str,
    end_key: str,
    lang: str,
    mark_key: str | None = None,
) -> None:
    """把段列表写成 SRT。每段取 text_key 文本、start_key/end_key 时间，按规范切分。
    ``mark_key`` 非空且段该字段为真(如唱段 is_singing)→ 每条 cue 包 ♪ 标识(卡拉OK 惯例)。"""
    cues: list[tuple[float, float, str]] = []
    zh = _is_zh(lang)
    for seg in sorted(segments, key=lambda s: float(s.get(start_key, 0) or 0)):
        text = (seg.get(text_key) or "").strip()
        if not text:
            continue
        marked = bool(mark_key and seg.get(mark_key))
        if zh:
            text = cn_numerals_to_arabic(text)   # 六月→6月，规避平台日期敏感误拦
        start = float(seg.get(start_key, 0) or 0)
        end = float(seg.get(end_key, 0) or 0)
        if end <= start:
            continue
        for cs, ce, ctext in split_cue(start, end, text, lang):
            if not ctext.strip():
                continue
            if marked:
                ctext = f"♪ {ctext.strip()} ♪"          # 唱段标识,观众可辨这是歌词
            cues.append((cs, ce, ctext))
    # 重叠说话人的长句切分后可能越过下一段起点，须排序最终 cue。
    # 稳定排序只改变文件顺序，保留所有文本、时间区间及同时发声。
    blocks = [
        f"{idx}\n{format_srt_time(cs)} --> {format_srt_time(ce)}\n{ctext}\n"
        for idx, (cs, ce, ctext) in enumerate(sorted(cues, key=lambda cue: cue[0]), 1)
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 **带 BOM**:无 BOM 时不少播放器/平台(尤其 Windows/中文 locale)会把 SRT 误判成本地码页
    # (GBK 等)→ 中文/♪ 全乱码;BOM 让其可靠识别 UTF-8。
    path.write_text("\n".join(blocks), encoding="utf-8-sig")
