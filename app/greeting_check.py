#!/usr/bin/env python3
"""招呼语发送前检查（不需要大模型）：长度、套话、AI 腔、反问、数字堆砌、不该提的词。

个人规则在 profile.json 的 greetingCheck：
  {"banned": {"现公司": ["某某公司"]}, "minLen": 30, "maxLen": 140, "maxNumbers": 1, "okEnding": "方便聊聊吗"}

用法：python3 greeting_check.py "您好，……"
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jdprofile as PF  # noqa: E402

BASE_BANNED = {
    "套话": ["比较对口", "有感触", "感触很深", "希望进一步沟通", "共鸣", "很认同", "深感", "高度契合", "非常契合", "匹配度", "期待您的回复", "盼复"],
    "AI 腔": ["作为一名", "首先", "其次", "综上", "——", "！", "!"],
}


def _cfg():
    c = PF.P.get("greetingCheck") or {}
    banned = {k: list(v) for k, v in BASE_BANNED.items()}
    for k, v in (c.get("banned") or {}).items():
        banned.setdefault(k, []).extend(v)
    return banned, int(c.get("minLen", 30)), int(c.get("maxLen", 140)), int(c.get("maxNumbers", 1)), c.get("okEnding", "方便聊聊吗")


def check(text):
    banned, lo, hi, max_nums, ok_end = _cfg()
    issues = []
    t = (text or "").strip()
    n = len(t)
    if n < lo:
        issues.append(f"正文太短（{n} 字）")
    if n > hi:
        issues.append(f"正文太长（{n} 字，建议 {hi} 字内）")
    for kind, words in banned.items():
        hit = [w for w in words if w and w in t]
        if hit:
            issues.append(f"{kind}：{'、'.join(hit)}")
    tail = re.sub(re.escape(ok_end) + r"[？?]?$", "", t) if ok_end else t
    if re.search(r"[？?]|请问|是否", tail):
        issues.append("有反问/提问")
    if len(re.findall(r"\d+(\.\d+)?\s*(%|万|条|单|个|家|年|小时)", t)) > max_nums:
        issues.append(f"数字超过 {max_nums} 个，像在堆数据")
    sents = [s for s in re.split(r"[。；;.]", t) if s.strip()]
    if len(sents) > 5:
        issues.append(f"句子偏多（{len(sents)} 句）")
    return issues


if __name__ == "__main__":
    for i, g in enumerate(sys.argv[1:], 1):
        r = check(g)
        print(f"[{i}] {'通过' if not r else '；'.join(r)}")
