"""朗诵人格：让同一个人用不同的"表演方式"念不同句子。

两级能力（对应设置里的模式）：

  * 规则层（默认，永远安全）：根据标点、台词/旁白、关键词判断情绪，
    只调整 **语速 / 音调 / 句间停顿 / 参考音频**，一个字都不改。
  * 轻改写层（可选）：只动 **句末标点和语气符号**（「。」→「……」、
    「！」→「！！」），用标点本身去影响 TTS 的停顿和语调。
    改写后强制做字符相似度校验，低于阈值直接退回原文，杜绝改错内容。

字幕始终显示原著原文：这里的改写只影响送进 TTS 的文本。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

# ------------------------------------------------------------------ 情绪
NEUTRAL = "平静"
HAPPY = "轻快"
ANGRY = "愤怒"
SAD = "悲伤"
WHISPER = "低语"
EXCITED = "激动"

ALL_EMOTIONS = (NEUTRAL, HAPPY, ANGRY, SAD, WHISPER, EXCITED)

_DIALOGUE_RE = re.compile(r"[“\"「『].+?[”\"」』]")

_KEYWORDS: dict[str, tuple[str, ...]] = {
    # 注意别用单字"滚"：会被"打滚/翻滚"这种中性词误伤
    ANGRY: ("怒吼", "怒", "吼", "骂", "咬牙", "冷笑", "拍案", "摔", "滚开", "滚蛋", "混蛋", "该死", "厉声"),
    SAD: ("哭", "泪", "啜泣", "悲", "颤抖", "哽咽", "低声", "喃喃", "垂下", "叹息"),
    EXCITED: ("哈哈", "大笑", "笑", "兴奋", "大叫", "惊呼", "猛地", "激动", "高喊"),
    WHISPER: ("轻声", "耳语", "悄悄", "温柔", "柔声", "微笑", "贴近", "低声说"),
    HAPPY: ("笑", "开心", "高兴", "轻松", "点头", "莞尔"),
}

# 每种情绪的"表演参数"（强度 1.0 时）
_PROFILES: dict[str, dict] = {
    NEUTRAL: {"speed": 0.0, "pitch": 0, "gap": 0},
    HAPPY: {"speed": 0.05, "pitch": 6, "gap": 0},
    EXCITED: {"speed": 0.11, "pitch": 10, "gap": -10},
    ANGRY: {"speed": 0.08, "pitch": 8, "gap": -20},
    SAD: {"speed": -0.10, "pitch": -9, "gap": 120},
    WHISPER: {"speed": -0.13, "pitch": -6, "gap": 80},
}


@dataclass
class PersonaResult:
    """一句话的"人格化"结果。text 才是送 TTS 的文本。"""

    text: str
    emotion: str = NEUTRAL
    speed_delta: float = 0.0
    pitch_delta: int = 0
    gap_ms: int = 0
    ref_name: str = ""
    rewritten: bool = False
    similarity: float = 1.0

    @property
    def spoken(self) -> bool:
        return self.emotion != NEUTRAL or self.rewritten


def similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _has_dialogue(text: str) -> bool:
    return bool(_DIALOGUE_RE.search(text))


def classify(text: str) -> str:
    """按关键词 / 标点 / 台词与旁白的差别判断情绪。"""
    body = text or ""
    if not body:
        return NEUTRAL
    hit: dict[str, int] = {}
    for emotion, words in _KEYWORDS.items():
        score = sum(1 for w in words if w in body)
        if score:
            hit[emotion] = hit.get(emotion, 0) + score
    # 关键词优先，同分时按"喊→怒→悲→低语"的顺序取更强的那档
    for emotion in (ANGRY, EXCITED, SAD, WHISPER, HAPPY):
        if hit.get(emotion):
            return emotion
    # 没有关键词：靠标点判断
    if body.count("！") >= 2 or "！！" in body:
        return EXCITED
    if "！" in body:
        return ANGRY if _has_dialogue(body) else EXCITED
    if body.count("…") >= 2 or "……" in body:
        return SAD
    return NEUTRAL


_CLOSERS = "”\"」』）)】]"


def light_rewrite(text: str, emotion: str) -> str:
    """只动句末标点，用标点影响 TTS 的停顿与语调（保留原有引号/括号）。"""
    body = (text or "").rstrip()
    if len(body) < 6:
        return body
    # 先把结尾的引号/括号摘出来，否则「……！”」这种结尾判断不到标点
    stripped = body.rstrip(_CLOSERS)
    closers = body[len(stripped):]
    core = stripped.rstrip("。！？…!?.，,、；;：:")
    tail = stripped[len(core):]
    if not core or not tail:
        return body
    if emotion in (SAD, WHISPER):
        return core + "……" + closers
    if emotion == ANGRY:
        if tail.startswith("！"):
            return core + "！！" + closers
        if tail.startswith("？"):
            return core + "？！" + closers
    if emotion == EXCITED and tail.startswith("！"):
        return core + "！！" + closers
    return body


@dataclass
class PersonaSettings:
    enabled: bool = True
    rewrite: bool = True          # 是否允许轻改写（False 则只做规则层）
    strength: float = 1.0         # 0~2，缩放语速/音调/停顿
    ref_switch: bool = True       # 按情绪切换参考音频（需要配置同名预设）
    min_similarity: float = 0.80  # 改写后低于这个相似度就退回原文
    ref_map: dict = field(default_factory=dict)   # 情绪 -> 预设名


class Persona:
    """把 (设置 + 句子) 变成"怎么念"。"""

    def __init__(self, settings) -> None:
        self.settings = settings

    @property
    def conf(self) -> PersonaSettings:
        return getattr(self.settings, "persona", PersonaSettings())

    def apply(self, text: str, preset_names: tuple[str, ...] = ()) -> PersonaResult:
        conf = self.conf
        if not conf.enabled:
            return PersonaResult(text=text)
        emotion = classify(text)
        profile = _PROFILES.get(emotion, _PROFILES[NEUTRAL])
        strength = max(0.0, min(2.0, float(conf.strength or 1.0)))

        final = text
        rewritten = False
        ratio = 1.0
        if conf.rewrite and emotion != NEUTRAL:
            candidate = light_rewrite(text, emotion)
            if candidate and candidate != text:
                ratio = similarity(text.strip(), candidate.strip())
                if ratio >= float(conf.min_similarity):
                    final = candidate
                    rewritten = True
                else:
                    ratio = 1.0

        ref_name = ""
        if conf.ref_switch and preset_names:
            wanted = (conf.ref_map or {}).get(emotion, "")
            if wanted and wanted in preset_names:
                ref_name = wanted

        return PersonaResult(
            text=final,
            emotion=emotion,
            speed_delta=round(profile["speed"] * strength, 3),
            pitch_delta=int(round(profile["pitch"] * strength)),
            gap_ms=int(round(profile["gap"] * strength)),
            ref_name=ref_name,
            rewritten=rewritten,
            similarity=round(ratio, 3),
        )
