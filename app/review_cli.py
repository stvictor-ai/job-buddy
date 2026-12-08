#!/usr/bin/env python3
"""助手用的待确认批次工具（数据在工作区 data/review.json）。

python3 review_cli.py add batch.json      # 新建一批（items 列表），返回批次 ID
python3 review_cli.py show [批次ID]        # 看某批（默认最新）每条的状态和最终招呼语
python3 review_cli.py sent 批次ID 岗位ID    # 发出后标记为已发送
"""
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jdprofile as PF  # noqa: E402
from greeting_check import check  # noqa: E402

P = PF.HOME / "data" / "review.json"
PORT = int(PF.P.get("port") or 8799)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load():
    return json.loads(P.read_text(encoding="utf-8")) if P.exists() else {"batches": []}


def save(rv):
    tmp = P.with_suffix(".tmp")
    tmp.write_text(json.dumps(rv, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(P)


def add(path):
    items = json.loads(Path(path).read_text(encoding="utf-8"))
    rv = load()
    bid = datetime.now().strftime("b%m%d-%H%M")
    _n = 0
    while any(x["id"] == bid for x in rv["batches"]):  # 同一分钟建两批时编号不能撞
        _n += 1
        bid = datetime.now().strftime("b%m%d-%H%M") + "-" + str(_n)
    for it in items:
        it.setdefault("status", "pending")
        it.setdefault("decision", None)
        for k in ("risks", "points"):
            if isinstance(it.get(k), str):
                it[k] = [it[k]]
        for o in it.get("options", []):
            bad = check(o)
            if bad:
                print("检查没过：", it.get("company"), o[:20], bad)
    rv["batches"].append({"id": bid, "createdAt": now(), "submittedAt": None, "items": items})
    save(rv)
    print(bid)


def show(bid=None):
    rv = load()
    b = next((x for x in rv["batches"] if x["id"] == bid), None) if bid else (rv["batches"] or [None])[-1]
    if not b:
        print("没有批次")
        return
    print(b["id"], "提交于", b.get("submittedAt"))
    for it in b["items"]:
        d = it.get("decision") or {}
        print(f"- [{it.get('status')}] {it['company']} | {it['title']} | {it['jobId']}")
        if d:
            print(f"    选第{(d.get('chosenIdx') or 0) + 1}条 改过={d.get('edited')} 理由={d.get('reason')!r}")
            if d.get("text"):
                print("    " + d["text"])
            if d.get("issues"):
                print("    检查提示：", d["issues"])


def sent(bid, jid):
    # 优先走本机服务（和页面点击共用一把锁）；服务没开才直接改文件
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/review/sent", data=json.dumps({"batchId": bid, "jobId": jid}).encode(),
                                     headers={"X-Touditai": "1", "Content-Type": "application/json"})
        res = json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
        print("ok" if res.get("ok") else "没标记成功：" + str(res.get("error")))
        return
    except Exception:
        pass
    rv = load()
    for b in rv["batches"]:
        if b["id"] == bid:
            for it in b["items"]:
                if it["jobId"] == jid:
                    it["status"] = "sent"
                    it["sentAt"] = now()
                    save(rv)
                    # 把发送时间和写法（A/B）记进复盘用的状态表
                    sp = P.parent / "app_status.json"
                    st = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
                    s = st.setdefault(jid, {})
                    s["sentAt"] = now()[:16]
                    if it.get("style"):
                        s["style"] = it["style"]
                    s["batch"] = bid
                    s["edited"] = bool((it.get("decision") or {}).get("edited"))
                    tmp = sp.with_suffix(".tmp")
                    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
                    tmp.replace(sp)
                    print("ok")
                    return
    print("没找到")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "add":
        add(sys.argv[2])
    elif cmd == "sent":
        sent(sys.argv[2], sys.argv[3])
    else:
        show(sys.argv[2] if len(sys.argv) > 2 else None)
