"""术语矫正与知识库映射(纯算法,零 I/O、零 LLM、零 hub)——S04 术语层的算法内核。

三条解耦路线的算法基元(编排在 S04,数据由步骤喂入):
- **C 转录内归一** ``normalize_intra`` / ``detect_intra_corrections``:一条视频里专名多次出现、
  ASR 偶发误识是少数 → Soundex 分桶 + 编辑距离聚同词变体 → **少数服从多数**统一拼写。只在
  转录自身出现过的拼写里归一,绝不引入外部词(照搬自旧 video_translate/asr_correct,重写入新树)。
- **A 知识库匹配** ``KBIndex`` + ``match_sentences``:载 KB 建索引(精确 n-gram 表 + Soundex 桶),
  逐句匹配 token/词组 → 得 (错拼→规范词) 纠正 + (规范词→译名) 映射。**逐句查库、无枚举上限**
  (破旧式"让 LLM 一次抽全文词表"的天花板)。
- **B 候选检测** ``proper_noun_candidates``:未命中 KB 的专名候选(带上下文,去重)→ 供云端引擎译。

防误纠闸(撇号断词 / 停用词 / 单复数守门 / 专名大写占比 / 近变体两侧须大写)全部保留。
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

# 候选词:单词 ≥3,或连字符复合词整体成一 token。**不含撇号**(撇号断词,排除所有格/缩写误纠)。
_WORD_RE = re.compile(r"[A-Za-z]{2,}(?:-[A-Za-z]{2,})+|[A-Za-z]{3,}")
# 词序列 token(供 n-gram / 候选扫描:连字符复合算一词)。
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z-]*")

_MIN_CANONICAL = 2       # C:正统拼写至少出现次数
_EDIT_MAX_NORM = 0.25    # 同桶内视为"同词变体"的归一化编辑距离上限
_CAP_RATIO = 0.6         # 判定专名:某词大写出现占比 ≥ 此值

_STOPWORDS = frozenset("""
a an the this that these those they them their there then than
and or but so nor for yet not no
with without within into onto from of to in on at by as
is are was were be been being am do does did done
have has had will would shall should can could may might must
i you he she it we me him her us my your his its our who whom whose
here where when what which how why yes yeah yep okay well now just
about above below between through before after again once over under off out up
very also too only even still more most much many few some any all each every both
""".split())

# 日期类词(月份全称/缩写 + 星期):字母、句中常大写、高频 → 会漏进专名候选污染名词库。
# 它们不是术语,抽取端直接排除(_collapse 键=小写,故此处小写)。
_DATE_WORDS = frozenset("""
january february march april may june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec
monday tuesday wednesday thursday friday saturday sunday
mon tue tues wed thu thur thurs fri sat sun
""".split())

_SDX: dict[str, str] = {}
for _chars, _d in [("BFPV", "1"), ("CGJKQSXZ", "2"), ("DT", "3"),
                   ("L", "4"), ("MN", "5"), ("R", "6")]:
    for _ch in _chars:
        _SDX[_ch] = _d


# ── 通用算法基元 ───────────────────────────────────────────────────────────

def _collapse(w: str) -> str:
    """折叠键:去连字符 + 转小写。anti-gravity / Antigravity → 'antigravity'。"""
    return w.replace("-", "").lower()


def soundex(word: str) -> str:
    """标准 Soundex:首字母 + 3 位数字。元音分隔相邻同码辅音,H/W 跳过不重置。"""
    letters = [c for c in word.upper() if c.isalpha()]
    if not letters:
        return ""
    result = letters[0]
    prev = _SDX.get(letters[0], "0")
    for c in letters[1:]:
        if c in "HW":
            continue
        d = _SDX.get(c, "0")
        if d != "0" and d != prev:
            result += d
        prev = d
    return (result + "000")[:4]


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a or not b:
        return len(a) or len(b)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _norm_edit(a: str, b: str) -> float:
    m = max(len(a), len(b))
    return _levenshtein(a, b) / m if m else 0.0


def _is_inflection(a: str, b: str) -> bool:
    """仅差尾部 s/es(单复数形态变体)——非 ASR 误识,不该归一/匹配。"""
    la, lb = sorted((a.lower(), b.lower()), key=len)
    return lb == la + "s" or lb == la + "es"


def _recase(canonical: str, original: str) -> str:
    """用 canonical 拼写,首字母大小写随 original(纯大小写差归成 no-op)。"""
    if not canonical or not original:
        return canonical
    first = canonical[0].upper() if original[0].isupper() else canonical[0].lower()
    return first + canonical[1:]


def apply_corrections(text: str, mapping: dict[str, str]) -> str:
    """词/词组边界替换(避免裸子串误伤词内片段);长键先替,防短键抢占长词组。"""
    for wrong in sorted(mapping, key=len, reverse=True):
        pattern = r"(?<![0-9A-Za-z])" + re.escape(wrong) + r"(?![0-9A-Za-z])"
        text = re.sub(pattern, lambda _m, r=mapping[wrong]: r, text)
    return text


# ── C:转录内归一(少数服从多数,无外部库)────────────────────────────────────

def detect_intra_corrections(sentences: list[dict]) -> dict[str, str]:
    """检出「少数表面拼写 → 多数表面拼写」映射(纯函数,不改 sentences)。
    折叠键分桶(Soundex)→ 编辑距离聚同词变体 → 多数裁决,表面拼写投多数。"""
    low_total: Counter = Counter()
    cap_count: Counter = Counter()
    spell: Counter = Counter()
    key_of: dict[str, str] = {}
    for s in sentences:
        for w in _WORD_RE.findall(s.get("text", "") or ""):
            k = _collapse(w)
            if len(k) < 3 or k in _STOPWORDS:
                continue
            low_total[k] += 1
            if w[0].isupper():
                cap_count[k] += 1
            spell[w] += 1
            key_of[w] = k
    if len(spell) < 2:
        return {}

    buckets: dict[str, list[str]] = {}
    for w in spell:
        buckets.setdefault(soundex(key_of[w]), []).append(w)

    corrections: dict[str, str] = {}
    for words in buckets.values():
        if len(words) < 2:
            continue
        words.sort(key=lambda w: -spell[w])
        used: set[str] = set()
        for i, canon in enumerate(words):
            if canon in used or spell[canon] < _MIN_CANONICAL:
                continue
            ka = key_of[canon]
            if not (low_total[ka] and cap_count[ka] / low_total[ka] >= _CAP_RATIO):
                continue
            for other in words[i + 1:]:
                if other in used:
                    continue
                kb = key_of[other]
                if ka == kb:
                    if canon.lower() == other.lower():
                        continue
                else:
                    if not (canon[0].isupper() and other[0].isupper()):
                        continue
                    if _norm_edit(ka, kb) > _EDIT_MAX_NORM:
                        continue
                    if _is_inflection(ka, kb):
                        continue
                cc, oc = spell[canon], spell[other]
                if not ((oc == 1 and cc >= _MIN_CANONICAL) or cc >= 2 * oc):
                    continue
                fixed = _recase(canon, other)
                if fixed != other:
                    corrections[other] = fixed
                    used.add(other)
    return corrections


def normalize_intra(sentences: list[dict]) -> dict[str, str]:
    """检出并**就地**把少数专名变体归一到多数拼写;返回映射(供日志)。"""
    mapping = detect_intra_corrections(sentences)
    if mapping:
        for s in sentences:
            s["text"] = apply_corrections(s.get("text", "") or "", mapping)
    return mapping


# ── A:知识库匹配(单次建索引 + 逐句 n-gram/模糊匹配,无枚举上限)──────────────

@dataclass
class KBIndex:
    """KB 索引:精确 n-gram 表(规范词 + 别名的折叠键 → 规范词/译名)+ 单词 Soundex 桶(模糊纠错)。
    ``from_rows`` 建一次(整步一次),``match_sentences`` 逐句查。"""
    exact: dict[str, tuple[str, str, str]] = field(default_factory=dict)      # collapse_join → (canon, tr, gloss)
    buckets: dict[str, list[tuple[str, str, str, str]]] = field(default_factory=dict)  # sdx → [(ckey, canon, tr, gloss)]
    max_n: int = 1

    @staticmethod
    def _cjoin(surface: str) -> str:
        """词组折叠键:逐词折叠后空格连接。'Star Citizen' / 'star-citizen' → 'star citizen'。"""
        return " ".join(_collapse(w) for w in _TOKEN_RE.findall(surface))

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "KBIndex":
        """rows: [{term, translation, aliases:[...]}]。term=规范源词,aliases=已知变体拼写。"""
        idx = cls()
        for r in rows:
            canon = str(r.get("term", "")).strip()
            tr = str(r.get("translation", "")).strip()
            if not canon or not tr:
                continue
            gl = str(r.get("gloss", "") or "").strip()
            surfaces = [canon, *[str(a) for a in (r.get("aliases") or [])]]
            for sf in surfaces:
                key = cls._cjoin(sf)
                if not key:
                    continue
                nwords = key.count(" ") + 1
                idx.max_n = max(idx.max_n, nwords)
                idx.exact.setdefault(key, (canon, tr, gl))
                if nwords == 1:                     # 仅单词进 Soundex 桶(词组模糊不做)
                    idx.buckets.setdefault(soundex(key), []).append((key, canon, tr, gl))
        return idx

    def _fuzzy_single(self, token: str) -> tuple[str, str, str] | None:
        """单 token 模糊:同 Soundex 桶 + 编辑距离≤阈 + 是专名(大写)+ 非单复数变体。"""
        if not token or not token[0].isupper():
            return None
        k = _collapse(token)
        if len(k) < 3 or k in _STOPWORDS:
            return None
        for ckey, canon, tr, gl in self.buckets.get(soundex(k), []):
            if _norm_edit(k, ckey) <= _EDIT_MAX_NORM and not _is_inflection(k, ckey):
                return canon, tr, gl
        return None


def match_sentences(sentences: list[dict], kb: KBIndex) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """逐句对 KB 匹配:精确 n-gram(长优先、贪心)→ 剩余单词模糊。
    返回 ``(corrections: 表面→规范词, glossary: 规范词→(译名, gloss))``。gloss 无则为空串。"""
    corrections: dict[str, str] = {}
    glossary: dict[str, tuple[str, str]] = {}
    for s in sentences:
        toks = _TOKEN_RE.findall(s.get("text", "") or "")
        i = 0
        while i < len(toks):
            hit = None
            for n in range(min(kb.max_n, len(toks) - i), 0, -1):     # 长 n-gram 优先
                gram = toks[i:i + n]
                key = " ".join(_collapse(w) for w in gram)
                if key in kb.exact:
                    canon, tr, gl = kb.exact[key]
                    surface = " ".join(gram)
                    glossary[canon] = (tr, gl)
                    fixed = _recase(canon, surface) if n == 1 else canon
                    if fixed != surface:
                        corrections[surface] = fixed
                    hit = n
                    break
            if hit:
                i += hit
                continue
            fz = kb._fuzzy_single(toks[i])          # 精确未中 → 单词模糊
            if fz:
                canon, tr, gl = fz
                glossary[canon] = (tr, gl)
                fixed = _recase(canon, toks[i])
                if fixed != toks[i]:
                    corrections[toks[i]] = fixed
            i += 1
    return corrections, glossary


# ── B:云端发现候选(未命中 KB 的专名,带上下文,去重)──────────────────────────

def proper_noun_candidates(sentences: list[dict], kb: KBIndex,
                           min_cap_ratio: float = _CAP_RATIO, min_count: int = 2,
                           known: "set[str] | None" = None) -> list[dict]:
    """检出**未命中 KB** 的专名候选,供云端引擎带上下文翻译。按折叠键去重,保一条代表上下文。

    **判专名靠"句中(非句首)大写"**,不靠总大写占比——ASR 文本里普通词在**句首也大写**
    (Hello/Perfect/Sometimes/September…),按总占比会被误判;真专名(Idris/Aegis)在**句中**
    也大写。故:忽略每句首词的大写贡献,要求该词在**非句首位置也大写过**且非句首大写占比高。
    再加**出现 ≥min_count 次**(滤一次性杂词)。``known``=已知词折叠键集(KB 全状态,含 pending)
    ,命中即排除——避免跨轮把已 pending 的词再发现再入库。返回 ``[{term, context, count}]``
    (count 供调用方按频次选规范词/聚合)。

    **多词专名整体成候选**:连续大写词(Star Citizen / After Effects / San Andreas)按整串出
    候选,且**串外独立出现不足 min_count 次的单词不再单独出候选**(由整串代表)。这条是两个老毛病的共同解药——
    过去只出单词候选,"Star Citizen" 变成 Star + Citizen 两条各自乱译;而云端拿到孤词
    "Effects" 只能靠上下文猜着补全成 "After Effects",于是表里全是"短词→长名"的扩写条目
    (任何 effects 都被提示成 AE)。整串出候选后,LLM 不必再猜补全。
    """
    known = known or set()
    total: Counter = Counter()        # 折叠键 → 总次数
    cap_mid: Counter = Counter()      # 折叠键 → **非句首**且大写的次数(真专名信号)
    total_mid: Counter = Counter()    # 折叠键 → 非句首出现次数
    spell: Counter = Counter()
    ctx: dict[str, str] = {}
    run_parts: dict[str, list[str]] = {}   # 大写串折叠键 → 串内各词折叠键
    for s in sentences:
        text = s.get("text", "") or ""
        # 带位置:串检测要求相邻两词之间**只隔空白**。用 findall 会丢掉位置,
        # "Squadron 42, Star Citizen" 里数字/标点被跳过后三个词看着就连在一起了(实测粘出伪专名)。
        wm = list(_WORD_RE.finditer(text))
        words = [m.group(0) for m in wm]
        for idx, w in enumerate(words):
            k = _collapse(w)
            if len(k) < 3 or k in _STOPWORDS or k in _DATE_WORDS:   # 日期词非术语,不进候选
                continue
            total[k] += 1
            spell[w] += 1
            ctx.setdefault(k, text)
            if idx > 0:               # 非句首位置(句首大写是排版噪声,不计入专名信号)
                total_mid[k] += 1
                if w[0].isupper():
                    cap_mid[k] += 1
        # ── 连续大写串 → 多词候选 ──────────────────────────────────────
        # **串从非句首开始**:句首词的大写是排版噪声,把它算进串会粘出
        # "For September" / "Not CitizenCon" 这种伪专名(实测)。故 i==0 的词只做起点跳过,
        # 真专名在句中也大写,不靠句首那次。
        # "句首"按**文本位置**判,不按 words 下标:_WORD_RE 不收 ≤2 字母词,"In Star Citizen"
        # 里 In 被丢、Star 成了 words[0],按下标会把它误当句首跳过(实测漏检)。
        i = 1 if wm and not text[:wm[0].start()].strip() else 0
        while i < len(words):
            if not words[i][:1].isupper():
                i += 1; continue
            j = i
            while (j + 1 < len(words) and words[j + 1][:1].isupper()
                   and text[wm[j].end():wm[j + 1].start()].strip() == ""):   # 中间只隔空白
                j += 1
            n = j - i + 1
            if n >= 2:
                phrase = " ".join(words[i:j + 1])
                pk = " ".join(_collapse(x) for x in words[i:j + 1])
                # 串内词全不同(滤 ASR 重复如 "Gen Gen")且无停用词(滤 "Type Minus" 这类)
                parts = [_collapse(x) for x in words[i:j + 1]]
                if (len(pk.replace(" ", "")) >= 3 and len(set(parts)) == len(parts)
                        and not any(x in _STOPWORDS for x in parts)):
                    total[pk] += 1; spell[phrase] += 1; ctx.setdefault(pk, text)
                    total_mid[pk] += 1; cap_mid[pk] += 1      # 整串大写=专名信号
                    run_parts[pk] = parts                     # 串内出现另记,出候选时扣除
            i = j + 1

    # 单词在**成候选的串**(≥min_count)里的出现次数。不成候选的一次性串("ship TTK Iwakari")
    # 不吸收其词:否则整串和单词两头都丢(实测 TTK/Iwakari/AutoSave 就这样漏掉)。
    in_run: Counter = Counter()
    for pk, parts in run_parts.items():
        if total[pk] >= min_count:
            for x in parts:
                in_run[x] += total[pk]

    out: list[dict] = []
    seen: set[str] = set()
    for w in sorted(spell, key=lambda w: -spell[w]):
        k = _collapse(w)
        if k in seen or k in known:                  # 已知词(KB 全状态,含 pending)→ 不重复发现
            continue
        if total[k] < min_count:                     # 出现太少(多为一次性提及)→ 不送云端
            continue
        # 单词**独立出现**(串外)不足 min_count → 由整串代表。不能"进过串就永久压制":
        # RSI 既在 "RSI Galaxy" 里、也大量单独出现,一刀切会把 RSI/CIG/Tobii 这类真专名全丢(实测)。
        if " " not in k and total[k] - in_run[k] < min_count:
            continue
        if cap_mid[k] < 1:                            # 从没在句中大写过 → 句首大写的普通词,滤掉
            continue
        if total_mid[k] and cap_mid[k] / total_mid[k] < min_cap_ratio:
            continue                                 # 句中大写占比低 → 偶发大写的普通词,滤掉
        if kb.exact.get(k) or kb._fuzzy_single(w):   # 已被 active KB 覆盖 → 非候选
            seen.add(k)
            continue
        seen.add(k)
        out.append({"term": w, "context": ctx.get(k, ""), "count": total[k]})
    return out
