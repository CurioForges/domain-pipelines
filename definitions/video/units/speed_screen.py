"""S05 配音语速质检筛查(纯算法,零 GPU/零 IO)——测输出 → 揪离群慢段 → 单边纠正指令。

背景(实证结论):配音过慢是**方差/离群问题**(约 7% 段明显低于全局均值),根源=情绪参考的
韵律条件化把这些段拖慢。无法从参考开环预估(参考不可精确测速),故**测输出**:输出有已知
译文 → `语速 = 内容当量 / 有声时长` 精确可算。对全局均值,**只把离群慢段单边纠正**,正常/
偏快一律不动(绝不放慢)。

两种慢、两种修法(靠"内容量对不对"分流,不是两套流程):
- **真拖慢**:内容对、只是念得慢 → 重合成**带 duration_factor<1** 压回均值(确定性)。
- **内容跑飞**:模型重复/超量生成(文本速率被爆炸时长拉到极低)→ df 压了是"飞快念错内容",
  必须**换种子重掷**(走引擎跑飞护栏),不带 df。
判据 = `raw_df = expected/dur = rate/mean`:≥ df_floor 是真慢(df 修);< df_floor 是跑飞(重掷)。

本模块只出**纠正指令**(哪几段、带 df 还是重掷);建修正 item / 合并结果留给调用方(S05)。
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass

# 内容当量:CJK 字各计 1,拉丁词各计 2.5(与引擎 _expected_dur 同权,保持一致的"语速"口径)
_CJK = re.compile(r"[一-鿿぀-ヿ가-힣]")
_LATIN = re.compile(r"[A-Za-z]+")


def content_units(text: str) -> float:
    """文本内容当量(≈音节数口径),用于算语速 = 当量/时长。"""
    return len(_CJK.findall(text)) + 2.5 * len(_LATIN.findall(text))


@dataclass
class SpeedFix:
    """一条语速纠正指令。kind='slow' → 带 duration_factor 重合成;kind='runaway' → reseed 重掷。"""
    index: int                    # 在批次中的下标(对齐 items/results)
    kind: str                     # 'slow' | 'runaway'
    duration_factor: float        # slow: <1 压回均值;runaway: 1.0(不靠 df)
    reseed: bool                  # runaway: True(换种子重掷,走跑飞护栏)
    rate: float                   # 该段实测语速(诊断用)
    target_rate: float            # 目标语速=全局均值(诊断用)


def screen_tts_speed(
    segments: list[tuple[str, float]],   # 逐段 (译文, tts时长秒),下标 = 批次下标;失败段传 dur<=0
    *,
    k_sigma: float = 1.5,                # 离群阈:低于 均值−k·σ 判过慢
    df_floor: float = 0.7,               # df 下限:需压狠于此=判跑飞(改重掷)。=1/1.43,即 dur>expected×1.43
    min_dur: float = 0.8,                # 短于此的段速率不稳,排除出统计与纠正
    min_sample: int = 5,                 # 有效样本不足则不筛查(均值/σ 不可信)
) -> list[SpeedFix]:
    """测输出速率 → 对全局均值揪离群慢段 → 出单边纠正指令(正常/偏快不出指令)。"""
    valid = [(i, content_units(t) / dur) for i, (t, dur) in enumerate(segments)
             if dur and dur >= min_dur]
    if len(valid) < min_sample:
        return []
    rates = [r for _, r in valid]
    # 稳健统计(中位数+MAD):极端跑飞段(文本速率被爆炸时长拉到极低)不会污染中心/离散度,
    # 否则它会抬高 σ、压低离群阈,让中度慢段漏网。target=中位数(纠正压回稳健中心)。
    med = statistics.median(rates)
    mad = statistics.median([abs(r - med) for r in rates])
    rsigma = mad * 1.4826 if mad > 0 else (statistics.pstdev(rates) or 1e-9)
    floor_rate = med - k_sigma * rsigma

    fixes: list[SpeedFix] = []
    for i, rate in valid:
        if rate >= floor_rate:            # 正常/偏快 → 单边不动
            continue
        raw_df = rate / med               # = expected/dur ∈ (0,1);越小=越慢/越可能跑飞
        if raw_df >= df_floor:            # 真拖慢:内容量正常,df 压回中位
            fixes.append(SpeedFix(i, "slow", round(raw_df, 3), False, round(rate, 3), round(med, 3)))
        else:                             # 跑飞:内容量远超,重掷(df 压了是"飞快念错")
            fixes.append(SpeedFix(i, "runaway", 1.0, True, round(rate, 3), round(med, 3)))
    return fixes
