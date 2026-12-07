"""回归测试：朗诵人格（规则层 + 轻改写）。

覆盖：
  * 情绪分类：台词/旁白、关键词、标点
  * 轻改写只动句末标点，且相似度校验能拦住"改过头"
  * 接进播放器后：语速/停顿按情绪变化、字幕仍是原文、关闭人格时完全不变

用法： python scripts/test_persona.py
"""
from __future__ import annotations

import math
import os
import random
import struct
import sys
import tempfile
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from PySide6.QtWidgets import QApplication  # noqa: E402

from src.config import CACHE_DIR, Settings  # noqa: E402
from src.core.library import import_book  # noqa: E402
from src.core.persona import (  # noqa: E402
    ANGRY, EXCITED, NEUTRAL, SAD, WHISPER, Persona, classify, light_rewrite, similarity,
)
from src.core.player import PlaybackController  # noqa: E402
from src.core.tts.service import SynthesisService  # noqa: E402


def write_wav(path: Path, seconds: float = 0.2) -> None:
    sr, n = 32000, int(32000 * seconds)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"".join(
            struct.pack("<h", int(900 * math.sin(2 * math.pi * 210 * i / sr))) for i in range(n)
        ))


def main() -> int:
    app = QApplication.instance() or QApplication([])

    # ---- 1) 情绪分类
    cases = [
        ("他怒吼道：“你给我滚开！”", ANGRY),
        ("她低声啜泣，肩膀微微发抖。", SAD),
        ("“哈哈哈哈！”孩子笑得打滚。", EXCITED),
        ("他推开门，风雪灌了进来。", NEUTRAL),
    ]
    for text, want in cases:
        got = classify(text)
        assert got == want, f"{text} → {got}，期望 {want}"
    print(f"① 情绪分类 4/4 正确（愤怒/悲伤/激动/平静）  ✓")

    # ---- 2) 轻改写只动标点 + 相似度守卫
    angry = light_rewrite("你给我滚开！", ANGRY)
    assert angry.endswith("！！") and angry.startswith("你给我滚开"), angry
    sad = light_rewrite("她低声啜泣，肩膀微微发抖。", SAD)
    assert sad.endswith("……"), sad
    assert similarity("她低声啜泣，肩膀微微发抖。", sad) > 0.8
    # 改过头的情况（人为构造）应被判为不相似
    assert similarity("他推开门。", "完全不同的另一句话在这里。") < 0.4
    print(f"② 轻改写只改句末标点，相似度 {similarity('她低声啜泣，肩膀微微发抖。', sad):.2f}  ✓")

    # ---- 3) 相似度阈值能拦住改写
    s = Settings.load()
    s.persona.enabled = True
    s.persona.rewrite = True
    s.persona.min_similarity = 0.99     # 故意调极高：任何改动都该被拒
    r = Persona(s).apply("她低声啜泣，肩膀微微发抖。")
    assert r.text == "她低声啜泣，肩膀微微发抖。", r.text
    assert r.rewritten is False and r.similarity == 1.0
    s.persona.min_similarity = 0.80
    r2 = Persona(s).apply("她低声啜泣，肩膀微微发抖。")
    assert r2.rewritten is True and r2.text.endswith("……")
    print("③ 相似度阈值可拦截改写（0.99 拒绝 / 0.80 放行）  ✓")

    # ---- 4) 接进播放器：语速与停顿随情绪变化，字幕保持原文
    s.speed = 1.0
    s.persona.strength = 1.0
    s.prefetch = 4
    service = SynthesisService(s)
    salt = format(random.getrandbits(24), "06x")
    _orig = service.key_for
    service.key_for = lambda text, req: _orig(text, req) + salt

    def fake_request(key: str, req) -> Path | None:
        path = CACHE_DIR / f"{key}.wav"
        write_wav(path)
        return path

    service.request = fake_request  # type: ignore[assignment]
    ctl = PlaybackController(s, service)

    p = Path(tempfile.gettempdir()) / "vr_persona_test.txt"
    p.write_text(
        "第一章 测试\n\n"
        "他推开门，风雪灌了进来。\n\n"
        "她低声啜泣，肩膀微微发抖。\n\n"
        "他怒吼道：“你给我滚开！”\n\n",
        encoding="utf-8",
    )
    ctl.load(import_book(p), 0, 0)

    items = [ctl._items[i] for i in sorted(ctl._items)]
    by_text = {it.speech: it for it in items}
    calm = next(it for it in items if "风雪" in it.speech)
    sadit = next(it for it in items if "啜泣" in it.speech)
    angryit = next(it for it in items if "滚开" in it.speech)

    assert calm.emotion == NEUTRAL and calm.gap_ms == 0
    assert sadit.emotion == SAD and sadit.gap_ms > 0, (sadit.emotion, sadit.gap_ms)
    assert angryit.emotion == ANGRY and angryit.gap_ms < 0, (angryit.emotion, angryit.gap_ms)
    assert sadit.speech.endswith("……") and angryit.speech.endswith("！！")
    print(f"④ 人格生效：悲伤停顿 +{sadit.gap_ms}ms，愤怒 {angryit.gap_ms}ms，标点已表演化  ✓")

    # 字幕/正文仍是原文：sentenceChanged 发出的文本不含改写后的标点
    seen: list[str] = []
    ctl.sentenceChanged.connect(lambda i, t, pr: seen.append(t))
    ctl._emit_sentence(1)
    assert seen and "……" not in seen[-1], seen
    assert seen[-1] == ctl.sentences[1].text
    print("⑤ 字幕/高亮仍显示原著原文  ✓")

    # ---- 5) 关闭人格：请求文本与之前完全一致，无额外停顿
    s.persona.enabled = False
    ctl.persona = Persona(s)
    ctl.load_chapter(0, 0)
    off = [ctl._items[i] for i in sorted(ctl._items)]
    from src.core.textproc import clean_for_tts

    for it in off:
        assert it.emotion == NEUTRAL and it.gap_ms == 0, (it.emotion, it.gap_ms)
        # 关闭后送 TTS 的文本就是清理过的原文，不带任何表演化标点
        assert it.speech == clean_for_tts(ctl.sentences[it.index].text), (
            it.speech, ctl.sentences[it.index].text)
        assert "！！" not in it.speech and not it.speech.endswith("……")
    print("⑤b 关闭人格后不再做任何调整  ✓")

    # ---- 6) 情绪参考音映射：只有存在同名预设时才切换
    names = ("曼波", "曼波-怒", "曼波-悲", "曼波-柔")
    s.persona.enabled = True
    s.persona.ref_map = {"愤怒": "曼波-怒", "悲伤": "曼波-悲", "低语": "曼波-柔"}
    per = Persona(s)
    assert per.apply("他怒吼道：“滚开！”", names).ref_name == "曼波-怒"
    assert per.apply("她低声啜泣。", names).ref_name == "曼波-悲"
    assert per.apply("他推开门。", names).ref_name == ""
    # 预设不存在时必须优雅退化为"不切换"
    assert per.apply("他怒吼道：“滚开！”", ("曼波",)).ref_name == ""
    print("⑥ 情绪参考音映射正确，缺预设时自动退化  ✓")

    print("\n全部通过：人格只改念法，不改字幕。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
