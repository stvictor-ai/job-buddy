#!/usr/bin/env python3
"""建一个新的投递台工作区。已有的文件一律不覆盖，可以放心重复跑。

用法：
  python3 -I scripts/init_workspace.py                      # 默认 ~/JobBuddy，配置用 profiles/英语外贸.json
  python3 -I scripts/init_workspace.py --home ~/JobBuddy --profile profiles/英语外贸.json --name 小王
"""
import argparse
import json
import shutil
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent

FILES = {
    "投递记录.tsv": "日期\t公司\t岗位\t薪资\t城市\t方向\t招呼语\t已读\t回复\t要简历\t面试\t备注\t岗位ID\n",
    "跳过记录.tsv": "日期\t公司\t岗位\t薪资\t城市\t原因\n",
    "库存记录.tsv": "日期\t扫描关键词数\t看过详情\t新增可投\t备注\n",
    "keywords.txt": "# 每天找岗时搜的关键词，一行一个。可以在后面加 Tab 和城市代码（杭州 101210100、上海 101020100、全国 100010000）。\n外贸业务员\n跨境电商运营\n英语翻译\n海外销售\n外贸跟单\n",
    "招呼语模板.md": """# 招呼语模板

发给招聘方的第一句话。每组一段，助手发的时候按岗位名选组、一字不改地发。
写法：一两句说清你是谁、做过什么和这个岗位最相关的事，结尾一句"方便聊聊吗？"。140 字以内，最多一个数字，不写"期待您的回复""高度契合"这类套话。
下面方括号里的要换成自己的真实经历，换完再开始投。

## 外贸模板
您好，[几年]外贸业务经验，做过[行业/产品]出口，负责过[开发客户/跟单/展会]，英语可以直接和海外客户邮件、电话沟通。看到贵司在招这个岗位，方便聊聊吗？

## 跨境电商模板
您好，[几年]跨境电商经验，做过[平台]店铺的[上新/广告/客服/选品]，英语读写流利，能直接处理海外买家沟通。方便聊聊吗？

## 翻译教育模板
您好，英语[专业/证书]，做过[笔译/口译/教学]相关工作，[一个具体经历]。对这个岗位很感兴趣，方便聊聊吗？

## 通用模板
您好，英语[水平/证书]，[几年][相关经验]，[一个和岗位相关的具体经历]。看到贵司在招这个岗位，方便聊聊吗？

## 迭代记录
（每次改模板记一行：日期、改了什么、为什么）
""",
    "追问答案库.md": """# 追问答案库

HR 在 Boss 上常问的问题和自己认可的回答。助手推送 HR 消息时会把对应的答案一起附上，方便直接复制。

## 期望薪资
（自己写）

## 什么时候能到岗
（自己写）

## 为什么离职 / 为什么换工作
（自己写）

## 英语水平
（证书、口语情况）
""",
    "文档/自我介绍.md": """# 自我介绍

## 1 分钟版
（自己写，面试开场用）

## 英文版
（英语岗经常要求用英文自我介绍）
""",
}

DOCS = [
    {"id": "greeting-templates", "group": "greeting", "title": "招呼语模板", "path": "招呼语模板.md", "editable": True},
    {"id": "faq", "group": "interview", "title": "追问答案库", "path": "追问答案库.md", "editable": True},
    {"id": "intro", "group": "interview", "title": "自我介绍", "path": "文档/自我介绍.md", "editable": True},
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default="~/JobBuddy")
    ap.add_argument("--profile", default=str(SKILL / "profiles" / "英语外贸.json"))
    ap.add_argument("--name", default="")
    a = ap.parse_args()
    home = Path(a.home).expanduser().resolve()
    for d in ("data", "简历", "文档", "备份"):
        (home / d).mkdir(parents=True, exist_ok=True)
    made = []
    pf = home / "profile.json"
    if not pf.exists():
        prof = json.loads(Path(a.profile).expanduser().read_text(encoding="utf-8"))
        if a.name:
            prof["name"] = a.name
        pf.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
        made.append("profile.json")
    for rel, text in FILES.items():
        f = home / rel
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
            made.append(rel)
    reg = home / "data" / "docs.json"
    if not reg.exists():
        reg.write_text(json.dumps(DOCS, ensure_ascii=False, indent=1), encoding="utf-8")
        made.append("data/docs.json")
    sample = SKILL / "assets" / "简历模板.html"
    if sample.exists() and not any((home / "简历").glob("*.html")):
        shutil.copy(sample, home / "简历" / "简历.html")
        made.append("简历/简历.html")
    print(f"工作区：{home}")
    print("新建：" + ("、".join(made) if made else "无（都已存在，没动）"))


if __name__ == "__main__":
    main()
