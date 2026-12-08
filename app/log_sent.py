"""记录发出的招呼和跳过的岗位（数据都在工作区，默认 ~/JobBuddy）。

1. 直接发（助手按规则选好就发）：python3 log_sent.py --direct <岗位ID>
   从 data/queue_today.tsv 找这个岗位，按它的模板列（profile.json 里 greetings 的版本 id）
   从 招呼语模板.md 取原文，写进 投递记录.tsv，再把这行从队列里删掉。
   队列每行：公司|岗位|薪资|城市|模板id|岗位ID|备注
2. 投递台批次（用户在页面上确认过的）：python3 log_sent.py <批次ID> <岗位ID>
3. 记跳过：python3 log_sent.py --skip <公司> <岗位> <薪资> <城市> <原因>
4. 看模板原文：python3 log_sent.py --tpl <模板id>
5. 按岗位名该用哪个模板：python3 log_sent.py --which "<岗位名>"
6. 手动记一条（用户自己在招聘网站上发的）：python3 log_sent.py --add <公司> <岗位> <薪资> <城市> <模板id 或 -> [岗位ID] [备注]
   模板id 写 - 表示用户自己写的招呼语，可以再用 --text "原文" 补上
7. 手动更新对方反应：python3 log_sent.py --mark <岗位ID 或 公司名> 已读|想聊|要简历|婉拒|回复 [对方原话]
"""
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import jdprofile as PF  # noqa: E402

B = PF.HOME
REC = B / "投递记录.tsv"
SKIP = B / "跳过记录.tsv"
QUEUE = B / "data" / "queue_today.tsv"
TPL_FILE = B / "招呼语模板.md"
REC_HEAD = ["日期", "公司", "岗位", "薪资", "城市", "方向", "招呼语", "已读", "回复", "要简历", "面试", "备注", "岗位ID"]
SKIP_HEAD = ["日期", "公司", "岗位", "薪资", "城市", "原因"]


def clean(x):
    return str(x).replace("\t", " ").replace("\n", " ").replace('"', "“")


def append(p, row, head):
    t = p.read_text(encoding="utf-8") if p.exists() else ""
    if not t.strip():
        t = "\t".join(head) + "\n"
    if not t.endswith("\n"):
        t += "\n"
    p.write_text(t + "\t".join(clean(x) for x in row) + "\n", encoding="utf-8")


def today_count():
    d = datetime.now().strftime("%Y-%m-%d")
    return sum(1 for l in REC.read_text(encoding="utf-8").splitlines() if l.startswith(d)) if REC.exists() else 0


def version(vid):
    v = next((x for x in PF.greeting_versions() if x.get("id") == vid), None)
    if not v:
        sys.exit(f"profile.json 的 greetings 里没有模板 id「{vid}」，可用的：{'、'.join(x['id'] for x in PF.greeting_versions())}")
    return v


def template(vid):
    v = version(vid)
    lines = TPL_FILE.read_text(encoding="utf-8").splitlines()
    if v["head"] not in lines:
        sys.exit(f"招呼语模板.md 里没有「{v['head']}」这一节")
    i = lines.index(v["head"])
    body = []
    for l in lines[i + 1:]:
        if l.startswith("## "):
            break
        if l.strip():
            body.append(l.strip())
    if not body:
        sys.exit(f"「{v['head']}」下面是空的")
    text = "".join(body)
    if "[" in text or "［" in text:
        sys.exit(f"「{v['head']}」里还有没填的方括号，先和用户一起把模板写完再发")
    return text


def direct(jid):
    rows = [l for l in QUEUE.read_text(encoding="utf-8").splitlines() if l.strip()] if QUEUE.exists() else []
    hit = [l for l in rows if l.split("|")[5:6] == [jid]]
    if not hit:
        sys.exit(f"队列里没有岗位 {jid}，没有记录")
    co, ti, sa, ci, vid, _, no = (hit[0].split("|") + [""] * 7)[:7]
    text = template(vid)
    v = version(vid)
    if REC.exists() and any(l.split("\t")[12:13] == [jid] for l in REC.read_text(encoding="utf-8").splitlines()):
        sys.exit(f"投递记录里已有岗位 {jid}，没有重复记录")
    now = datetime.now()
    note = f"模板={vid}；{no}；{now:%H:%M} 发送".replace("；；", "；")
    append(REC, [now.strftime("%Y-%m-%d"), co, ti, sa, ci, v["group"], text, "", "", "", "", note, jid], REC_HEAD)
    QUEUE.write_text("".join(l + "\n" for l in rows if l not in hit), encoding="utf-8")
    left = [l for l in rows if l not in hit]
    nxt = left[0] if left else ""
    print(f"已记录 {co}，今日第{today_count()}个；队列剩 {len(left)}；下一个：{nxt.split('|')[0] if nxt else '无'}；{now:%H:%M:%S}")


def add_manual(a):
    text = ""
    if "--text" in a:
        i = a.index("--text")
        text = a[i + 1] if i + 1 < len(a) else ""
        a = a[:i] + a[i + 2:]
    co, ti, sa, ci, vid, jid, no = (a + [""] * 7)[:7]
    if not co or not ti:
        sys.exit("至少要写公司和岗位")
    group = ""
    if vid and vid != "-":
        v = version(vid)
        group = v["group"]
        text = text or template(vid)
    jid = jid or "m" + datetime.now().strftime("%m%d%H%M%S%f")[:-3]
    if REC.exists() and any(l.split("\t")[12:13] == [jid] for l in REC.read_text(encoding="utf-8").splitlines()):
        sys.exit(f"投递记录里已有岗位 {jid}")
    now = datetime.now()
    note = "；".join(x for x in [f"模板={vid}" if vid and vid != "-" else "", "手动记录", no, f"{now:%H:%M} 发送"] if x)
    append(REC, [now.strftime("%Y-%m-%d"), co, ti, sa, ci, group or PF.job_cat(ti), text or "（自己写的）", "", "", "", "", note, jid], REC_HEAD)
    print(f"已记录 {co}（岗位ID {jid}），今日第{today_count()}个")


MARKS = {"已读": (7, "是"), "回复": (8, None), "想聊": (8, "想聊"), "婉拒": (8, "婉拒"), "要简历": (9, "是")}


def mark(key, what, said=""):
    if what not in MARKS:
        sys.exit("只能标：" + "、".join(MARKS))
    lines = REC.read_text(encoding="utf-8").splitlines()
    hits = [i for i, l in enumerate(lines[1:], 1) if l.split("\t")[12:13] == [key]] or \
           [i for i, l in enumerate(lines[1:], 1) if key and key in (l.split("\t") + [""] * 2)[1]]
    if len(hits) != 1:
        sys.exit(f"按「{key}」找到 {len(hits)} 条投递，换成岗位ID再试" if hits else f"投递记录里没有「{key}」")
    cols = (lines[hits[0]].split("\t") + [""] * 13)[:13]
    col, val = MARKS[what]
    cols[col] = clean(val if val is not None else (said or "是"))
    if what == "要简历":
        cols[8] = cols[8] or "要简历"
    if said and what != "回复":
        cols[11] = (cols[11] + "；" if cols[11] else "") + f"对方说：{clean(said)}"
    if what != "已读":
        cols[7] = "是"
    lines[hits[0]] = "\t".join(cols)
    REC.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已标 {cols[1]}：{what}")


def batch(bid, jid):
    rv = json.loads((B / "data" / "review.json").read_text(encoding="utf-8"))
    it = next(i for b in rv["batches"] if b["id"] == bid for i in b["items"] if i["jobId"] == jid)
    assert it["status"] == "approved", it["status"]
    d = it["decision"]
    now = datetime.now()
    tpl = f"模板={it['tpl']}；" if it.get("tpl") else ""
    note = f"{tpl}投递台批次{bid}选第{(d.get('chosenIdx') or 0) + 1}条{'（改过）' if d.get('edited') else ''}；{now:%H:%M} 发送"
    append(REC, [now.strftime("%Y-%m-%d"), it["company"], it["title"], it.get("salary", ""), it.get("city", ""), it.get("dir", ""), d["text"], "", "", "", "", note, jid], REC_HEAD)
    out = subprocess.run([sys.executable, "-I", str(HERE / "review_cli.py"), "sent", bid, jid], capture_output=True, text=True).stdout.strip()
    print(out, it["company"], f"今日第{today_count()}个")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a and a[0] == "--direct":
        direct(a[1])
    elif a and a[0] == "--skip":
        co, ti, sa, ci, why = (a[1:] + [""] * 5)[:5]
        append(SKIP, [datetime.now().strftime("%Y-%m-%d"), co, ti, sa, ci, why], SKIP_HEAD)
        print("已记跳过", co)
    elif a and a[0] == "--tpl":
        print(template(a[1]))
    elif a and a[0] == "--which":
        v = PF.template_for_title(a[1])
        print(v["id"] if v else "profile.json 还没配招呼语模板")
    elif a and a[0] == "--add":
        add_manual(a[1:])
    elif a and a[0] == "--mark" and len(a) >= 3:
        mark(a[1], a[2], a[3] if len(a) > 3 else "")
    elif len(a) == 2:
        batch(a[0], a[1])
    else:
        print(__doc__)
