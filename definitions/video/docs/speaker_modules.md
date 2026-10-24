# 说话人算法模块:重叠区续接 + 声纹归属(2026-10-02 验证)

S02 改造的两个纯逻辑算法模块(`units/`)及其依赖引擎。管线步骤只调引擎 + 调模块;模块不碰引擎(引擎能力经参数 /
回调注入)。方案与逐条决定:[speaker_attribution_plan.md](speaker_attribution_plan.md);本机测试台(不入库):
`tmp/overlap_stitch/`(续接)、`tmp/attr_samples/`(样本 + 归属)、`tmp/spk_activity/`(换人检测选型)、`tmp/engine_tape/`(替身引擎回放)。

**状态**:已接入 S02(10-04,替换旧的 diar 认领 / 幻影收口 / 同声合并 / 未覆盖归属 / 旧重叠分离;`units/speaker_tracks.py` 已删)。重叠区来源 = OSD ∪ Nemotron(原始人声);输出轨经 `filled_lanes()` 补齐后各轨独立归属。S02 → S03 的送识别方式见 `units/asr_feed.py`(连续段 <5s 单独识别;≥5s 拼成一条,先在拼接音频上 SHAS 语义拆分,再逐单元识别、词映射回原轴)。拼单人轨对跨轨同一人的两路相加还原;分离遗漏建 DIRECT 直通单元(不识别)。10-04 开发服务全链路验收通过(收尾记录见 [speaker_attribution_plan.md §9](speaker_attribution_plan.md))。

## 总链路

```
人声轨 ──OSD 引擎──▶ 重叠区 ──┐
   │                         ▼
   └──────────▶ overlap_stitch(分离引擎经回调)──▶ 段 ──lanes()──▶ 输出轨(1~N 条,原时间轴)
                                                                 │
                     每条输出轨 ──Nemotron 引擎──▶ 逐帧说话人活动 ──┤
                                                                 ▼
                         speaker_attribution(声纹引擎经回调)──▶ 每段归哪个声纹 ──▶ 单人轨 / 参考音频
```

## 1. 重叠区续接 `units/overlap_stitch.py`

**做什么**:人声轨上的重叠区(两人同时说)盲分离成两路,逐帧找接缝,和区外原轨续接成"物理上连续的人声段"。
段内可含静音与换人(判谁是谁归下游)。

**判定(无固定阈值)**:每路本帧原始能量各自对**整轨静音线**(整轨 0.1s 平均能量的动态范围,最大值往下 25% =
语音 30dB / 人耳 120dB)——恰一路在线上才归该路;接缝 = 从检测区外推到第一个静音点 / 换路 / 双说,取这段连续人声的
中点;右推以分离窗为界、可穿过下一个检测区(并入,最远 1s,不连锁)。

**调用**

```python
from ....engines.media.overlap_detect import OverlapDetectEngine
from ....engines.media.speech_separation import SpeechSeparationEngine
from ..units.overlap_stitch import stitch_overlaps, silence_line

with OverlapDetectEngine() as osd:                       # 吃原始人声文件(重采样路径会影响结果,勿喂 16k 副本)
    overlaps = osd.infer(input_data=str(vocals_path))["overlaps"]

with SpeechSeparationEngine() as sep:
    def separate(win, sr):                               # 窗音频 → 两路同长音频(写临时 wav 送引擎,读回重采样到 sr)
        ...
    r = stitch_overlaps(y, 16000, overlaps, separate)    # y:16k 单声道 float32,原时间轴

r.segments          # 时间序的段;段 = Piece 列(src: "base" 或 "ov{区}s{路}")
r.render(seg)       # 段的音频
lane_audios, seg_lane = r.lanes()   # 段铺成与原片等长的输出轨(时间重叠的段分到不同轨);seg_lane 与 segments 同序
r.streams / r.cuts / r.regions   # 分离流音频、每个接缝(时刻/延续哪一路/结果)、各区最终 [左接缝, 右接缝]
silence_line(y, sr) # 整轨静音线(dB);归属模块复用
```

**铺轨**(`StitchResult.lanes()`):按起点把段放进第一条已空出的轨,放不下另起一条——时间不重叠的段同轨,
主线与插话分到不同轨。已与样本里的输出轨逐样本比对一致(8 个样本)。

**补齐**(`StitchResult.filled_lanes()`,用户 10-04 定):每条轨保留自己的段,自己空着的时间填其它轨同位置的段
(多条时取轨号最小的那条),轨内不重叠。补齐后每条轨都是完整对话轨,不重叠处各轨相同,只在重叠处各轨装着不同的人;
插话在另一条轨上也带着前后的对话上下文(1 → 2 → 1),逐轨换人与短段排除看到的是真实的局部结构。
返回 (各轨音频, 各轨"本轨自有段"的样本掩码);相同部分在各轨上的归属可互相校验。

**依赖引擎**
- `OverlapDetectEngine`(`engines/media/overlap_detect.py`):pyannote segmentation-3.0 官方 OSD,`min_duration_on/off = 0`。
- `SpeechSeparationEngine`(`engines/media/speech_separation.py`):MossFormer2_SS_16K;**解码已改**:≤5s 整段一次推理,
  更长走官方 2s 分块 + 0.5s 重叠的块间通道对齐(官方分块按通道号硬拼会把两路对调)。

**验证基线**(任务 03255f8e,OSD 25 处)
- 接缝 48/48 延续;输出轨残留重叠 0;±10ms 两路对照:每个接缝被接路与原混合的相关都高于未接路(最低 0.896)。
- 分离解码:构造真值(两频道真人声叠加)一次推理 2–20s 无对调、SI-SNRi 16–20dB;真实 24 窗官方分块对调 8 处 → 改后 0。

## 2. 声纹归属 `units/speaker_attribution.py`

**核心规则(用户方案)**:**长段(有声 ≥2s)逐段各自靠声纹;短段不靠声纹、不信逐帧模型的编号身份,只靠换人结构排除**——
两人轨上,换人点之后的段 = 两人减去前一个人。短段因此只会因换人点本身错、前一段归属错、或轨上实际不止两人而出错。

**步骤**
1. 每条输出轨按逐帧说话人活动的换人点切段(编号只界定结构)。
2. 长段逐段抽声纹 → 平均连接凝聚聚类成全局声纹;合并界由本视频自己的参照定:异人 = 隔一个换人点相邻的长段对,
   同人 = X→Y→X 的长段对。相邻长段聚到同一声纹 = 误报换人点 → 两段合并、重抽、再聚类,至无新合并。
3. 短段多轮排除(用户原规则):往前(找不到再往后)跳过无归属段找最近有归属段,数两段之间隔几个换人点——两人轨上
   偶数 = 同一人,奇数 = 两个人减去它;**不看编号身份**。两人轨 = 轨上长段恰两个声纹(不足两个而全片恰两个 = 全片两个)。
   轨上 ≥3 人尚未物理拆轨,暂按编号分组(同编号 = 同一人,不同 = 该编号对长段两个声纹减去它),推不出的记录并丢弃。
4. 各条输出轨独立处理,轨之间不做交叉校验(10-04 用户定,删去曾试的跨轨对照);输出只取各轨自有声音。

**调用**

```python
from ....engines.media.nemotron_diarization import Nemotron3DiarizationEngine
from ....engines.media.speaker_embedding import EMB_MIN, SpeakerEmbeddingEngine
from ..units.speaker_attribution import LaneActivity, attribute_speakers

with Nemotron3DiarizationEngine() as ne:                 # 每条输出轨跑一次
    acts = [ne.infer(input_data=str(w)) for w in lane_wavs]   # {"frame_sec": 0.01, "probs": [帧数, 8], "segments": [(起, 止, 编号)]}
lanes = [LaneActivity(audio, a["probs"], a["frame_sec"], a["segments"]) for audio, a in zip(lane_audios, acts)]

with SpeakerEmbeddingEngine() as emb:
    embed = lambda x, sr: emb.infer(x, sr, quiet=True) if len(x) >= int(sr * EMB_MIN) else None
    res = attribute_speakers(lanes, 16000, silence_line(y, 16000), embed)

res.voices                  # {声纹: 质心}
res.pieces                  # 段:lane / start / end / voice(None = 丢弃)/ how(声纹 / 排除… / 丢弃:原因)
res.spans(voice)            # 该声纹的 (起, 止, 输出轨)
res.false_switches          # 被声纹否定而合并的换人点
res.conflicts               # 丢弃记录
```

**参考音频**(配音克隆用)——**不在 S02 里抽**:10-05 起是独立步骤 `steps/s04b_voice_ref.py`(S04 之后、S05 之前),
选段算法在 `units/voice_ref_select.py`(链路与逐条决定见 `speaker_attribution_plan.md` §10):候选 = 有原文的 SPEECH 单元 − 续接区 →
停顿切分 → 发音 >0.5s → 音质门 → 语速 >4 → 按与归属声纹质心的距离贪心拼到 15s;素材不够时丢弃说话人或过渡期放宽语速。
S02 输出的 `Speaker.embedding` = 归属声纹质心 `res.voices[声纹]`;S02 另输出续接区 `stitched_regions`(全频带截取要避开它)。

**依赖引擎**
- `Nemotron3DiarizationEngine`(`engines/media/nemotron_diarization.py`):NVIDIA Nemotron-3-Diarization,transformers 5.18 原生实现,
  **在 `nemotron` 专属子环境里跑**(`ENV = "nemotron"`,`requirements-nemotron.txt`,`python -m src.engines.build_envs` 自建)。
  选型:构造真值无停顿接话召回 21/21(±0.1s)、位置误差中位 0.034s;pyannote diar 3.1 只有 13/21 且换人点 31% 落整秒(聚类伪迹)。
- `SpeakerEmbeddingEngine`:wespeaker;`EMB_MIN = 0.4s` 是其抽声纹下限(与"长段 2s"不是一回事)。
- `build_voice_refs`(`engines/media/voice_ref.py`):声纹质心 + 语速 + 音质择优拼接;区间可写 `(起, 止)` 或 `(起, 止, 文件)`。

**验证基线**
- 构造真值(三频道真人声按已知方式拼接;2 人 ×3、3 人 ×1):长段 110/110 全对;全局声纹数全对;
  错 / 丢弃的短段逐个溯源,均来自逐帧模型输出(素材内背景人声 / 插话被延长)或段内真值两人各半,无一来自排除规则。
- 真实样本:03255f8e / fb263054 / 44b26b2e 声纹数正确,已核实换人点前后归属正确;f3bae506 多出的 2 个小声纹经用户听证
  = **原片底噪里的人声背景声**。

## 已知限制 / 待办
1. **背景人声前置清洗(S01)**:人声轨里叠在主讲人下面的背景人声(音源分离分不出),会被当成说话人 / 重叠。待做:S01 把背景人声
   分出,作为环境轨之一(Hush 已排除:会把真实插话一起压掉)。
2. 插话起点定位偏弱(逐帧模型 ±0.1s 召回 12/21、±0.5s 19/21);未做专项处理。
