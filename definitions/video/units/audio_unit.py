"""音频单元对象:单说话人时间轴上的一等公民,四型互斥、一列连续。

四型(互斥,由 ``kind`` 决定,属性合法性对象内部强校验):
- **语言单元 SPEECH**:ASR 识别 → 翻译 → **配音(TTS)**。有 asr_text/translation/tts。
- **唱歌单元 SINGING**:可被 ASR 识别(出译文 ♪ 字幕)但**不配音、原声直通**。有 asr_text/translation,无 tts。
- **直通单元 DIRECT**:人声轨上的原声原样摆回成片,**不识别、不配音、不可被借用**(时长刚性,同唱段)。无文本/tts。
  装分离遗漏(分离后漏在人声轨里的非人声,如工具声):判过没有人声,送识别只会出幻觉;又必须留在成片里。
- **间隔单元 GAP**:无人声(静音),**原声直通、可被相邻配音溢出占用**。无 asr/translation/tts。

**内部互斥**:构造(``__post_init__``)与写入(``set_dub``/``occupy``)都按 ``kind`` 校验,越界即抛
(铁律4 显式失败,不留矛盾态)——例如唱歌/间隔单元不可有 tts、间隔单元不可有文本/说话人。

**单说话人连续**:``tile(voiced, total_dur)`` 把有声单元(SPEECH/SINGING,已排序不重叠)在
``[0, total_dur]`` 上补 GAP 填满 → 相邻 ``unit[i].end == unit[i+1].start`` 的**无缝覆盖全轴**列表。
这样下游对齐/合成只需顺序遍历一列单元,无需再拼间隙。

**单元内同构**:单元挂一列 ``TranslationPair`` **子段**(``PairKind``:TEXT 文本句 / PLACEHOLDER 句间占位),
由 ``AudioUnit.tile_pairs()`` 无缝铺满单元。**子段是调速原子**——ASR 整单元进、逐句文本对象出,每个文本
子段有自己的译文/配音/``atempo``/``rife_factor``/输出区间;占位子段原速,是调速空间不足时可借的时间。
故"轨→单元→子段"三层同一落轴不变式:每层都无缝覆盖父区间,下游只需顺序遍历。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

_EPS = 1e-3
PAIR_MIN = 0.05            # 单元内占位子段最短(秒):更短的空档=ASR 戳毛刺,并入相邻文本子段而非独立成段

MUSIC_OWNER = "SINGING"    # 音乐轨 owner id(伪说话人):音频级判出的唱段归此一条轨,不配音、原声直通

# ── 监控插桩(默认关闭;仅当环境变量 GCP_UNIT_MONITOR=<jsonl 路径> 时发射)────────────
# 纯观测:发射单元快照/变更事件到 JSONL,供独立监控台实时渲染。**不改任何执行语义**——未设该
# 环境变量时所有钩子首行即 return,零开销;发射异常一律吞掉,绝不影响管线。
# 消费方:/home/Architecture/scripts/monitor_units.py(旧单体遗留区的 curses 监控台,识别 snapshot/dub/align,
# 字段与当前 to_dict 兼容;speaker_tracks 发的 nonoverlap_dup 它不渲染)。其配套启动脚本 run_pipeline_monitored.py
# 导入路径已失效——要用须自行设 GCP_UNIT_MONITOR 跑管线。
import json as _json
import os as _os
import sys as _sys
import threading as _threading
import time as _time

_MONITOR_PATH = _os.environ.get("GCP_UNIT_MONITOR") or ""
_MONITOR_LOCK = _threading.Lock()


def _mon_phase() -> str:
    """从调用栈推断当前管线步骤(steps/sNN_*.py 文件名)——只读栈帧,不改执行。"""
    f = _sys._getframe(2)
    while f is not None:
        fn = f.f_code.co_filename.replace("\\", "/")
        if "/pipelines/video/steps/s" in fn:
            return _os.path.basename(fn)[:-3]
        f = f.f_back
    return "?"


def _mon_emit(op: str, payload: dict) -> None:
    """追加一条监控事件到 JSONL 槽。默认关闭(无 env → 立即返回)、异常吞掉。"""
    if not _MONITOR_PATH:
        return
    try:
        rec = {"t": round(_time.time(), 4), "pid": _os.getpid(), "phase": _mon_phase(), "op": op}
        rec.update(payload)
        with _MONITOR_LOCK:
            with open(_MONITOR_PATH, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


class UnitType(Enum):
    SPEECH = "speech"      # 语言单元:ASR → 翻译 → 配音
    SINGING = "singing"    # 唱歌单元:可 ASR(♪字幕)但不配音、原声直通
    DIRECT = "direct"      # 直通单元:原声直通,不识别、不配音、不可被借用(分离遗漏)
    GAP = "gap"            # 间隔单元:无人声、原声直通、可被相邻配音占用


class PairKind(Enum):
    """子段(单元内 TranslationPair)的型,与 UnitType 同构、作用域在单元内:
    - **TEXT 文本子段**:一句话/一句歌词 → 翻译 → 配音(SPEECH 单元内)。**调速原子**。
    - **PLACEHOLDER 占位子段**:句间停顿/单元内无文本的有声,原速直通;是相邻文本子段
      调速空间不足时可**借用**的时间(单元内的 gap),自身不配音、无文本。"""

    TEXT = "text"
    PLACEHOLDER = "placeholder"


@dataclass
class Speaker:
    """说话人声纹对象:一个真实说话人一个实例。**多对一挂载**——同一说话人的多个语言/唱歌单元
    共享**同一个** Speaker 实例(``AudioUnit.speaker_ref``),更新它(如补最佳参考)所有单元即见。
    声纹/克隆配置只对**配音(SPEECH)**有意义;直通单元只借它做归属分组,不用其克隆字段。"""

    id: str                                  # 说话人标识(= AudioUnit.speaker 分组键)
    embedding: Optional[list[float]] = None  # 聚合声纹向量(S02 归属所用的权威声纹)
    ref_audio: Optional[str] = None          # 本人拼接的最佳参考音(S04b 从最终有原文的单元选段;S05 声线克隆用)
    lang: str = ""                           # 该说话人源语言(S03 回填)
    tts_voice: Optional[str] = None          # 备选声纹(待接入系统声纹库);ref_audio 为空时作声线参考回退
    total_speech: float = 0.0                # 全片总说话时长(秒)

    @property
    def voice_ref(self) -> Optional[str]:
        """声线克隆参考(内部优先级):优先本人拼接参考 ``ref_audio``;为空(兜底轨/音频过少)时退
        ``tts_voice``——系统声纹库的备选声纹(待接入)。下游取声线一律用它,不直接读 ref_audio。"""
        return self.ref_audio or self.tts_voice

    def to_dict(self) -> dict[str, Any]:
        """序列化(过 StepDataStore / 检查点 JSON)。声纹对象在 speakers 注册表统一存一次;
        单元只存 speaker **id** 反挂(见 AudioUnit.from_dict)。embedding 存 list[float]。"""
        return {"id": self.id, "embedding": self.embedding, "ref_audio": self.ref_audio,
                "lang": self.lang, "tts_voice": self.tts_voice, "total_speech": self.total_speech}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Speaker":
        return cls(id=d["id"], embedding=d.get("embedding"), ref_audio=d.get("ref_audio"),
                   lang=d.get("lang", ""), tts_voice=d.get("tts_voice"),
                   total_speech=float(d.get("total_speech", 0.0)))


@dataclass
class TranslationPair:
    """**子段**:单元内最细粒度的时间原子,也是**调速原子**(S06 逐子段 solve,视频变速随之按子段切)。
    挂在一个 ``AudioUnit`` 下(一个单元挂多条:一个 SHAS 段内的多句话、一段唱段内的多句歌词),
    时间戳 ``[start, end]`` 是**被父单元区间圈住的子级**(原轴),不能越出父单元。**无缝铺满父单元**
    (由 ``AudioUnit.tile_pairs`` 保证:句与句之间的停顿成 PLACEHOLDER 占位子段)。

    两型(``kind``,内部互斥强校验):
    - **TEXT**:原文/译文 + **本句自己的配音**(译文→TTS,每子段一条)+ 本句自己的调速属性。
    - **PLACEHOLDER**:句间停顿/无文本有声,原速直通;无文本/无配音;是相邻文本子段调速
      空间不足时可借用的时间(**唱段单元内的占位不可被借**——直通刚性,由 S06 判断,非本对象职责)。

    输出时间轴字段(``out_start``/``out_end``/``atempo``/``rife_factor``)与 ``AudioUnit`` 同名同义,
    由 S06 ``set_alignment`` 回填:**调速依据在子段**,单元级只作汇总/直通区间。"""

    start: float                     # 原轴起(被父单元 [start,end] 圈住)
    end: float                       # 原轴止
    src_text: str = ""               # 原文(ASR 识别;占位恒空)
    translation: str = ""            # 译文(SPEECH=配音文本 / SINGING=♪ 字幕;占位恒空)
    lang: str = ""                   # 源语言码(空则随父单元/说话人)
    tts_path: Optional[str] = None   # 本句配音音频(仅 TEXT 且需配音:SPEECH 段内句;SINGING 不配音)
    tts_duration: float = 0.0        # 本句配音自然时长(秒)
    kind: PairKind = PairKind.TEXT   # 子段型(文本 / 占位)
    speaker_id: str = ""             # 归属说话人 id(**派生自父单元**,由 AudioUnit 同步;子段自描述用)
    # 输出时间轴(S06 逐子段规划回填;S08 摆位 / S09 字幕 / S07 视频变速 读)
    out_start: float = 0.0
    out_end: float = 0.0
    atempo: float = 1.0              # 配音变速(TEXT 有配音时;占位/直通=1 原速)
    rife_factor: float = 1.0         # 本子段视频补帧残差系数

    def __post_init__(self) -> None:
        self._enforce()

    def _enforce(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"TranslationPair 时间非法: start={self.start} end={self.end}")
        if self.kind is PairKind.PLACEHOLDER and (self.src_text or self.translation
                                                  or self.tts_path or self.tts_duration):
            raise ValueError("占位子段不可有 文本/译文/配音")

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def is_text(self) -> bool:
        return self.kind is PairKind.TEXT

    @property
    def is_placeholder(self) -> bool:
        """占位子段(句间停顿):原速直通,可被相邻文本子段借时间。"""
        return self.kind is PairKind.PLACEHOLDER

    def set_dub(self, tts_path: str, tts_duration: float) -> None:
        """回写本句配音(S05 逐子段合成)——仅文本子段可用。"""
        if self.kind is not PairKind.TEXT:
            raise ValueError("占位子段不可配音")
        self.tts_path = tts_path
        self.tts_duration = float(tts_duration)

    def set_alignment(self, out_start: float, out_dur: float, rife_factor: float = 1.0) -> None:
        """S06 逐子段对齐回填(语义同 ``AudioUnit.set_alignment``):只收输出起点与输出时长,
        ``out_end``/``atempo`` 内部自算(``atempo = tts_duration / out_dur``,无配音/占位 → 1)。"""
        out_dur = max(float(out_dur), _EPS)
        self.out_start = float(out_start)
        self.out_end = self.out_start + out_dur
        self.atempo = (self.tts_duration / out_dur) if self.tts_duration > 0 else 1.0
        self.rife_factor = float(rife_factor)

    def to_dict(self) -> dict[str, Any]:
        self._enforce()
        return {"start": round(self.start, 4), "end": round(self.end, 4), "kind": self.kind.value,
                "speaker": self.speaker_id,
                "src_text": self.src_text, "translation": self.translation, "lang": self.lang,
                "tts_path": self.tts_path, "tts_duration": self.tts_duration,
                "out_start": round(self.out_start, 4), "out_end": round(self.out_end, 4),
                "atempo": self.atempo, "rife_factor": self.rife_factor}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TranslationPair":
        return cls(float(d["start"]), float(d["end"]), d.get("src_text", ""),
                   d.get("translation", ""), d.get("lang", ""),
                   d.get("tts_path"), float(d.get("tts_duration", 0.0)),
                   PairKind(d.get("kind", PairKind.TEXT.value)), d.get("speaker", ""),
                   float(d.get("out_start", 0.0)), float(d.get("out_end", 0.0)),
                   float(d.get("atempo", 1.0)), float(d.get("rife_factor", 1.0)))


@dataclass
class AudioUnit:
    """一个音频单元(原时间轴 ``[start, end]``)。类型即互斥,属性由类型决定。"""

    start: float
    end: float
    kind: UnitType
    speaker: Optional[Speaker] = None  # 归属说话人**声纹对象**(SPEECH/SINGING,多对一共享同一实例;GAP 恒 None)
    lang: str = ""                    # 源语言码(SPEECH/SINGING);文本/译文在 pairs 里,不在单元级
    tts_path: Optional[str] = None    # 历史字段(整段拼接配音);**逐子段配音后不再产**,恒 None
    tts_duration: float = 0.0         # 段内各文本子段配音时长之和(**汇总只读**,非调速依据)
    # 输出时间轴(S06 对齐规划回填,S08 合成 / S09 字幕 / 视频变速 读):
    # **调速依据在子段**(TranslationPair.out_*/atempo/rife_factor);单元级 out_* 表达整段占位区间
    # (SPEECH=首尾子段的外包络,SINGING/GAP=直通 warp 区间),atempo 恒为汇总口径、不作执行参数。
    out_start: float = 0.0            # 最终时间轴起点
    out_end: float = 0.0             # 最终时间轴终点
    atempo: float = 1.0              # 配音变速(汇总;逐子段执行值见 pair.atempo)
    rife_factor: float = 1.0         # 视频补帧变速系数(汇总;逐子段见 pair.rife_factor)
    # 音频原子的**实际音频来源**:None=从所属说话人轨按 [start,end] 切;非空=独立分离出的 wav
    # (重叠 SS 分离流 / "说话盖在歌上"剥离后的残余),S08 直接用它而不回切原轨。仅 SPEECH/SINGING。
    audio: Optional[str] = None
    # 单元内**子段列**(文本子段 + 句间占位子段),原轴时间戳被本单元圈住、**无缝铺满**(tile_pairs);
    # GAP 恒空。每文本子段各自 TTS、各自调速、各自出字幕(S05/S06/S08/S09 的原子);占位子段原速直通、
    # 是相邻文本子段调速空间不足时可借用的时间。
    pairs: list[TranslationPair] = field(default_factory=list)

    # ── 内部互斥校验 ────────────────────────────────────────────────────────
    def __post_init__(self) -> None:
        self._enforce()

    def _enforce(self) -> None:
        """按 kind 校验属性合法性——矛盾态直接抛(显式失败,不静默兜底)。"""
        if self.end <= self.start:
            raise ValueError(f"AudioUnit 时间非法: start={self.start} end={self.end}")
        if self.kind is not UnitType.SPEECH and (self.tts_path or self.tts_duration):
            raise ValueError(f"{self.kind.value} 单元不可配音(tts 仅限 SPEECH)")
        if self.kind is UnitType.GAP:
            if self.speaker is not None or self.pairs or self.audio:
                raise ValueError("GAP 间隔单元不可有 说话人/内容/音频")
        elif self.speaker is None:
            raise ValueError(f"{self.kind.value} 单元须归属说话人(speaker 声纹对象)")
        if self.kind is UnitType.DIRECT and self.pairs:
            raise ValueError("DIRECT 直通单元不可有内容(不识别)")
        prev = -1.0                                   # 子段:按序、被本单元圈住、互不重叠(字幕不可叠)
        for p in sorted(self.pairs, key=lambda q: q.start):
            p._enforce()
            p.speaker_id = self.speaker_id            # 派生字段:恒随父单元(子段自描述,不可独立漂移)
            if p.start < self.start - _EPS or p.end > self.end + _EPS:
                raise ValueError(f"TranslationPair [{p.start},{p.end}] 越出所属单元 [{self.start},{self.end}]")
            if p.start < prev - _EPS:
                raise ValueError(f"TranslationPair 时间重叠:{p.start} < 前一条末 {prev}")
            prev = p.end
        # **无缝铺满**:一旦铺过占位(tile_pairs 产),子段列必须首=单元首、尾=单元尾、相邻相接——
        #   调速原子不能漏时间(漏的部分谁都不负责 → S06 摆位出洞)。未铺过(纯 ASR 原始 pair、
        #   或无 pair 的空单元)不强求,由 tile_pairs 在 S03 收尾时补齐。
        if any(p.is_placeholder for p in self.pairs):
            self._assert_tiled()

    def _assert_tiled(self) -> None:
        ps = sorted(self.pairs, key=lambda q: q.start)
        cursor = self.start
        for p in ps:
            if abs(p.start - cursor) > _EPS:
                raise ValueError(f"子段未无缝铺满单元:{cursor} → {p.start} 有洞 [{self.start},{self.end}]")
            cursor = p.end
        if abs(cursor - self.end) > _EPS:
            raise ValueError(f"子段未铺到单元末:{cursor} != {self.end}")

    # ── 派生行为(从类型互斥推出)──────────────────────────────────────────
    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def is_dubbed(self) -> bool:
        """需配音(语言单元)。"""
        return self.kind is UnitType.SPEECH

    @property
    def is_singing(self) -> bool:
        """唱歌单元(字幕加 ♪)。"""
        return self.kind is UnitType.SINGING

    def add_pair(self, start: float, end: float, src_text: str = "", translation: str = "",
                 lang: str = "") -> "TranslationPair":
        """追加一条**文本**子段(时间戳须落在本单元内,越界即抛)。返回新建的子段。"""
        p = TranslationPair(float(start), float(end), src_text, translation, lang or self.lang)
        if p.start < self.start - _EPS or p.end > self.end + _EPS:
            raise ValueError(f"pair [{p.start},{p.end}] 越出单元 [{self.start},{self.end}]")
        self.pairs.append(p)
        return p

    def tile_pairs(self) -> list["TranslationPair"]:
        """**单元内落轴**(与轨道层 ``tile`` 同思路):文本子段之间/首尾的空档补 **PLACEHOLDER 占位子段**,
        使子段列**无缝铺满** ``[start, end]``——调速原子从此覆盖单元全部时间,S06 不再有"没人负责"的缝。
        空档 <``PAIR_MIN`` 的(ASR 戳毫秒级毛刺)不单独成段,并入**前一条**(首个空档并入后一条)。
        无文本子段的单元(纯直通 SINGING / 未标注)保持空 pairs,不凭空造占位。就地改并返回 ``pairs``。"""
        texts = sorted((p for p in self.pairs if p.is_text), key=lambda q: q.start)
        if not texts:
            self.pairs = []
            return self.pairs
        out: list[TranslationPair] = []
        cursor = self.start
        for p in texts:
            hole = p.start - cursor
            if hole > PAIR_MIN:
                out.append(TranslationPair(cursor, p.start, kind=PairKind.PLACEHOLDER))
            elif hole > _EPS:                       # 毛刺空档:并入(无前段则归本段)
                if out:
                    out[-1].end = p.start
                else:
                    p.start = cursor
            elif hole < -_EPS:
                raise ValueError(f"文本子段重叠:{p.start} < {cursor}")
            out.append(p)
            cursor = p.end
        tail = self.end - cursor
        if tail > PAIR_MIN:
            out.append(TranslationPair(cursor, self.end, kind=PairKind.PLACEHOLDER))
        elif tail > _EPS:
            out[-1].end = self.end
        self.pairs = out
        self._assert_tiled()
        return self.pairs

    # ── 受控写入(越界即抛)────────────────────────────────────────────────
    def set_dub(self, tts_path: str, tts_duration: float) -> None:
        """设配音——仅语言单元可用。"""
        if self.kind is not UnitType.SPEECH:
            raise ValueError(f"{self.kind.value} 单元不可配音")
        self.tts_path = tts_path
        self.tts_duration = float(tts_duration)
        _mon_emit("dub", {"speaker": self.speaker_id, "start": round(self.start, 3),
                          "end": round(self.end, 3), "tts_duration": self.tts_duration})

    def sync_dub_from_pairs(self) -> float:
        """单元级配音时长 = 段内各文本子段配音时长之和(**汇总**,S05 逐子段合成后回写)。
        不再拼接整段音频(逐子段摆位由 S08 按 pair 做),``tts_path`` 保持 None。返回该和。"""
        if self.kind is not UnitType.SPEECH:
            raise ValueError(f"{self.kind.value} 单元不可配音")
        self.tts_duration = round(sum(p.tts_duration for p in self.pairs if p.tts_path), 4)
        return self.tts_duration

    def set_alignment(self, out_start: float, out_dur: float, rife_factor: float = 1.0) -> None:
        """S06 对齐回填。只收**全局 warp 定的输出起点 out_start + 输出时长 out_dur**(+视频 RIFE 残差);
        ``out_end`` 与 ``atempo`` **对象内部自算**:
        - ``out_end = out_start + out_dur``;
        - ``atempo = tts_duration / out_dur``——仅 SPEECH 有配音时(把 tts 压/拉进 out_dur 的速率);
          SINGING/GAP 原声直通、SPEECH 无配音 → atempo=1。"""
        out_dur = max(float(out_dur), _EPS)
        self.out_start = float(out_start)
        self.out_end = self.out_start + out_dur
        self.atempo = (self.tts_duration / out_dur) if (self.is_dubbed and self.tts_duration > 0) else 1.0
        self.rife_factor = float(rife_factor)
        _mon_emit("align", {"speaker": self.speaker_id, "kind": self.kind.value,
                            "start": round(self.start, 3), "end": round(self.end, 3),
                            "out_start": round(self.out_start, 3), "out_end": round(self.out_end, 3),
                            "atempo": round(self.atempo, 4)})

    # ── 工厂(安全构造,类型与属性自洽)──────────────────────────────────
    @classmethod
    def speech(cls, start: float, end: float, speaker: "Speaker", lang: str = "") -> "AudioUnit":
        return cls(start, end, UnitType.SPEECH, speaker, lang)

    @classmethod
    def singing(cls, start: float, end: float, speaker: "Speaker", lang: str = "") -> "AudioUnit":
        return cls(start, end, UnitType.SINGING, speaker, lang)

    @classmethod
    def direct(cls, start: float, end: float, speaker: "Speaker") -> "AudioUnit":
        return cls(start, end, UnitType.DIRECT, speaker)

    @classmethod
    def gap(cls, start: float, end: float) -> "AudioUnit":
        return cls(start, end, UnitType.GAP)

    # ── 序列化(过 StepDataStore / 检查点 JSON)────────────────────────────
    @property
    def speaker_id(self) -> str:
        """归属说话人 id(GAP 为空);分组/序列化用,不必取整个对象。"""
        return self.speaker.id if self.speaker else ""

    def to_dict(self) -> dict[str, Any]:
        """序列化。speaker 只存 **id**(声纹对象另在 speakers 注册表统一序列化,避免每单元重复整对象)。
        **序列化边界重校验**:构造后若被突变成矛盾态(如给 GAP 事后塞 audio、pairs 直接 append 到越界),
        在此(步骤产出边界)显式失败——不让脏单元流到下游。"""
        self._enforce()
        d = {"start": round(self.start, 4), "end": round(self.end, 4), "kind": self.kind.value,
             "speaker": self.speaker_id, "lang": self.lang,
             "tts_path": self.tts_path, "tts_duration": self.tts_duration,
             "out_start": round(self.out_start, 4), "out_end": round(self.out_end, 4),
             "atempo": self.atempo, "rife_factor": self.rife_factor,
             "audio": self.audio, "pairs": [p.to_dict() for p in self.pairs]}
        _mon_emit("snapshot", {"unit": d})    # 监控:每次序列化(=步骤产出边界)发一份全量快照
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any],
                  speakers: Optional[dict[str, "Speaker"]] = None) -> "AudioUnit":
        """反序列化。按 speaker id 从 ``speakers`` 注册表**重挂同一实例**(多对一);无注册表则据 id 建桩
        (GAP 的空 id → None)。"""
        sid = d.get("speaker", "")
        spk = (speakers.get(sid) if speakers else Speaker(sid)) if sid else None
        return cls(float(d["start"]), float(d["end"]), UnitType(d["kind"]),
                   spk, d.get("lang", ""), d.get("tts_path"), float(d.get("tts_duration", 0.0)),
                   float(d.get("out_start", 0.0)), float(d.get("out_end", 0.0)),
                   float(d.get("atempo", 1.0)), float(d.get("rife_factor", 1.0)),
                   d.get("audio"), [TranslationPair.from_dict(p) for p in (d.get("pairs") or [])])


# ── 区间运算 + 能量校验(单元层单一真相源;asr_units/S03 复用)──────────────────
def merge_spans(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """升序合并相接/重叠区间。"""
    ss = sorted((float(a), float(b)) for a, b in spans if float(b) > float(a))
    out: list[tuple[float, float]] = []
    for a, b in ss:
        if out and a <= out[-1][1] + _EPS:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def subtract_spans(base: list[tuple[float, float]],
                   cuts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """区间列 ``base`` 减去 ``cuts`` → 剩余区间列(均先合并)。"""
    cs = merge_spans(cuts)
    out: list[tuple[float, float]] = []
    for s, e in merge_spans(base):
        cur = s
        for a, b in cs:
            if b <= cur or a >= e:
                continue
            if a > cur:
                out.append((cur, min(a, e)))
            cur = max(cur, b)
            if cur >= e:
                break
        if cur < e - _EPS:
            out.append((cur, e))
    return [(a, b) for a, b in out if b - a > _EPS]


def span_is_silent(start: float, end: float, silence: list[tuple[float, float]]) -> bool:
    """**能量校验①**:``[start, end]`` 是否**全程落在静音区内**(无任何有声)。内容单元(SPEECH/
    SINGING)若全程无声 = SHAS/ASR 把纯静音或幻觉误标成内容 → 应拒绝。``silence``=该轨能量静音区间
    (S01 detect_silence 自适应响度产)。空 silence → 视为有声(无信息不误杀)。"""
    dur = end - start
    if dur <= _EPS or not silence:
        return False
    covered = 0.0
    for a, b in silence:
        lo, hi = (start if start > a else a), (end if end < b else b)
        if hi > lo:
            covered += hi - lo
    return covered >= dur - _EPS


class OverlappingAudioUnits(ValueError):
    """独立有效轨合并时的区间冲突；不放宽单轨不重叠约束。"""


# ── 单说话人时间轴:补 GAP 成无缝连续列 ──────────────────────────────────
def tile(voiced: list[AudioUnit], total_dur: float) -> list[AudioUnit]:
    """有声单元(SPEECH/SINGING)→ 在 ``[0, total_dur]`` 补 GAP 填满,返回**连续覆盖全轴**的单元列
    (相邻首尾相接)。输入须同一说话人、不重叠;内部按 start 排序。空隙/首尾静音都成 GAP 单元。"""
    vs = sorted((u for u in voiced if u.kind is not UnitType.GAP), key=lambda u: u.start)
    out: list[AudioUnit] = []
    cursor = 0.0
    for u in vs:
        if u.start < cursor - _EPS:
            raise OverlappingAudioUnits(f"有声单元重叠:{u.start} < 游标 {cursor}(tile 要求不重叠)")
        if u.start > cursor + _EPS:
            out.append(AudioUnit.gap(cursor, u.start))     # 填前置空隙
        out.append(u)
        cursor = u.end
    if total_dur > cursor + _EPS:
        out.append(AudioUnit.gap(cursor, total_dur))       # 尾部静音
    return out


# ── 说话人整轨对象:一条轨 = 一个 owner + 一列连续 AudioUnit(顶层容器)──────────────
@dataclass
class SpeakerTrack:
    """说话人整轨对象(宏观粒度):管属于同一 owner 的所有 ``AudioUnit``(按原轴连续、三型无缝覆盖)。
    分两类,由 owner 区分:
    - **说话人轨**:owner=真实 ``Speaker``(声纹),单元多为 SPEECH(SHAS 语义切),配音。
    - **音乐轨**:owner.id == ``MUSIC_OWNER``(伪说话人),单元为 SINGING(静音聚合切)/ DIRECT(分离遗漏),原声直通、不配音。

    职责:承载"落轴不变式"(模块级 ``tile`` 补 GAP 成连续覆盖,由 cut_tracks/finalize_tracks 调)+ 该 owner 的
    声纹/轨 wav 上下文。**重叠避让与整轨混音是跨轨的全局操作(S06/S08),不在本对象内**——单轨看不见别轨。"""

    speaker: Speaker                              # owner 声纹对象(音乐轨=MUSIC_OWNER 伪说话人)
    units: list[AudioUnit] = field(default_factory=list)   # 原轴连续单元列(tile 后无缝覆盖 [0,total])
    wav: Optional[str] = None                    # 单说话人保留间隔轨 wav(SHAS/情绪 ref 用);音乐轨可空
    # 该人 ≥ALONE_MAX 秒的连续段(原轴)及其拼接音频(units.asr_feed.compress):段内单元由 S02 在拼接音频上 SHAS 切出,
    # S03 按对照表从拼接音频里切各自那段逐单元识别;段外的单元从单人轨切、单独识别
    asr_runs: list[tuple[float, float]] = field(default_factory=list)
    asr_wav: Optional[str] = None
    asr_map: list[tuple[float, float, float, float]] = field(default_factory=list)   # (原轴起, 原轴止, 拼接起, 拼接止)

    def __post_init__(self) -> None:
        self._enforce()

    def _enforce(self) -> None:
        """轨级约束:①非 GAP 单元 owner 须== 本轨 owner(不越轨);②**类型互斥**——音乐轨只容 SINGING/DIRECT/GAP,
        说话人轨只容 SPEECH/GAP(唱段、分离遗漏一律归音乐轨)。矛盾即抛(显式失败)。连续性由落轴点的 ``tile`` 保证
        (构造/增量期不强求)。"""
        music = self.is_music
        for u in self.units:
            if u.kind is UnitType.GAP:
                continue
            if u.speaker is None or u.speaker.id != self.speaker.id:
                raise ValueError(f"单元 owner {u.speaker_id!r} 与轨 {self.speaker.id!r} 不一致")
            if music and u.kind not in (UnitType.SINGING, UnitType.DIRECT):
                raise ValueError(f"音乐轨只容 SINGING/DIRECT/GAP,遇 {u.kind.value}")
            if not music and u.kind in (UnitType.SINGING, UnitType.DIRECT):
                raise ValueError(f"说话人轨不容 {u.kind.value}(唱段、分离遗漏归音乐轨)")

    @property
    def id(self) -> str:
        return self.speaker.id

    @property
    def is_music(self) -> bool:
        """音乐轨(原声直通、不配音)。"""
        return self.speaker.id == MUSIC_OWNER

    def to_dict(self) -> dict[str, Any]:
        """序列化:自带 owner 声纹(每轨一个 owner,不再依赖外部 speakers 注册表)。序列化边界重校验轨级约束。"""
        self._enforce()
        return {"speaker": self.speaker.to_dict(), "wav": self.wav,
                "units": [u.to_dict() for u in self.units],
                "asr_runs": [[round(a, 4), round(b, 4)] for a, b in self.asr_runs],
                "asr_wav": self.asr_wav, "asr_map": [list(r) for r in self.asr_map]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SpeakerTrack":
        spk = Speaker.from_dict(d["speaker"])
        units = [AudioUnit.from_dict(u, {spk.id: spk}) for u in (d.get("units") or [])]
        return cls(spk, units, d.get("wav"), [(float(a), float(b)) for a, b in (d.get("asr_runs") or [])],
                   d.get("asr_wav"), [tuple(float(x) for x in r) for r in (d.get("asr_map") or [])])
