#!/usr/bin/env python3
"""投递台本地服务：接收浏览器扩展抓到的岗位/聊天数据，合并投递记录，给复盘页面提供数据。

代码在这个目录，数据在工作区（JOBBUDDY_HOME，默认 ~/JobBuddy）。因人而异的规则都在工作区的 profile.json。
运行：python3 -I server.py   然后打开 http://127.0.0.1:<profile.port，默认 8799>
"""
import os
import csv
import json
import re
import hmac
import secrets
import socket
import threading
import time
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys as _sys
_sys.path.insert(0, str(HERE))
import jdprofile as PF  # noqa: E402
from greeting_check import check as greeting_issues  # noqa: E402

LOG_DIR = PF.HOME          # 工作区：投递记录、每日汇总、文档、简历都在这里
DATA = LOG_DIR / "data"
STATIC = HERE / "static"
APPS_TSV = LOG_DIR / "投递记录.tsv"
SKIP_TSV = LOG_DIR / "跳过记录.tsv"
PORT = int(os.environ.get("JOBBUDDY_PORT") or PF.P.get("port") or 8799)
LOCK = threading.Lock()
CHOICES = DATA / "greeting_choices.jsonl"

DATA.mkdir(parents=True, exist_ok=True)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load(name, default):
    p = DATA / name
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save(name, obj):
    p = DATA / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def read_tsv(p):
    if not p.exists():
        return []
    with open(p, encoding="utf-8") as f:
        return [{k: (v or "") for k, v in r.items() if k} for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)]


# ---------- 规则筛查（不需要大模型的部分） ----------

def salary_upper(s):
    """'20-40K·14薪' -> 40；'面议' -> None；按天/按时的返回 -1 表示实习/兼职类。"""
    if not s:
        return None
    if "面议" in s:
        return None
    if "元/天" in s or "元/时" in s or "元/月" in s and "000" not in s:
        return -1
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*K", s, re.I)
    if m:
        return int(m.group(2))
    m = re.search(r"(\d{4,6})\s*-\s*(\d{4,6})\s*元/月", s)
    if m:
        return int(m.group(2)) // 1000
    return None


def norm_co(name):
    return re.sub(r"(有限公司|有限责任公司|股份有限公司|集团|科技|网络|信息|技术|\.\.\.|…|\s)", "", name or "")


def rule_flags(job, contacted_cos):
    """返回 [(级别, 文字)]，级别 bad=按规则跳过，warn=要留意。个人规则在 profile.json 的 skip / warn。"""
    flags = []
    title = job.get("title", "")
    sal = job.get("salary", "")
    up = salary_upper(sal)
    floor = PF.P["salary"].get("floorK") or 0
    if up == -1:
        flags.append(("bad", "按天/按时计薪"))
    elif up is not None and floor and up < floor:
        flags.append(("bad", f"薪资上限 {up}K < {floor}K"))
    if re.search(r"实习|校招|应届|管培", title + " " + job.get("experience", "")):
        flags.append(("bad", "实习/校招"))
    flags += PF.custom_flags(job)
    if job.get("headhunter"):
        flags.append(("warn", "猎头职位"))
    co = norm_co(job.get("company", ""))
    if co and co in contacted_cos:
        flags.append(("bad", "已沟通过的公司"))
    return flags


# ---------- 复盘用的派生字段和状态跟踪 ----------

REJECT_RE = re.compile(r"不合适|不太合适|不太适合|不够匹配|不完全匹配|不完全吻合|不完全符合|达不到|不匹配|暂不考虑|已招到|已经招到|祝顺利|祝您.{0,4}顺利|祝您在BOSS直聘找到|不符合|没有合适")
POLITE_RE = re.compile(r"收到.{0,12}(有合适|会.{0,6}联系)|有合适的.{0,8}联系|简历已收到")
POSITIVE_RE = re.compile(r"方便.{0,6}(聊|沟通|电话)|发.{0,6}简历|简历.{0,6}(发|看)|附件简历已发送|电话|微信|面试|约个时间|聊一聊|可以聊|感兴趣|什么时候")
RESUME_RE = re.compile(r"想要.{0,8}简历|索要.{0,6}简历|发.{0,6}(份|一下)?.{0,4}简历|简历.{0,6}(发|看一?下|方便)|方便.{0,6}简历|附件简历")
SYSTEM_RE = re.compile(r"^您正在与Boss|^你正在与")
OLD_STYLE_RE = re.compile(r"比较对口|希望进一步沟通")


def app_id(row):
    return (row.get("岗位ID") or "").strip() or f"{row.get('公司', '')}|{row.get('岗位', '')}"


def parse_salary(s):
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*K", s or "", re.I)
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2))
    mm = re.search(r"(\d+)\s*薪", s)
    months = int(mm.group(1)) if mm else 12
    return {"lo": lo, "hi": hi, "months": months, "annualHi": round(hi * months / 10)}


def poster_type(title, company=""):
    t = (title or "") + " " + (company or "")
    if re.search(r"猎头", t):
        return "猎头"
    if re.search(r"CEO|创始人|总经理|总裁|老板|合伙人|负责人|总监|经理(?!.*人事)", title or "") and not re.search(r"人事|人力|招聘|HR", title or "", re.I):
        return "老板/业务负责人"
    if re.search(r"HR|人事|人力|招聘", title or "", re.I):
        return "HR"
    return "其他" if title else "未知"


def job_type(title):
    return PF.job_cat(title)


def job_cat(title):
    """岗位分类，规则在 profile.json 的 categories。"""
    return PF.job_cat(title)


def build_types(out_apps, pool, card_list, skips=()):
    """按岗位类型汇总：已投的（含状态）和还没投的库存（读过 JD 的在前）。"""
    JOB_CATS = PF.cat_order()
    types = {c: {"name": c, "applied": [], "stock": [], "stockTotal": 0, "stockRead": 0} for c in JOB_CATS}
    for a in out_apps:
        x = a.get("x") or {}
        types[job_cat(a.get("岗位", ""))]["applied"].append({
            "date": a.get("日期", ""), "company": a.get("公司", ""), "title": a.get("岗位", ""), "salary": a.get("薪资", ""),
            "city": a.get("城市", ""), "url": a.get("jobUrl", ""), "read": bool(x.get("read")), "replied": bool(x.get("replied")),
            "replyClass": x.get("replyClass", ""), "resume": bool(x.get("gotResume")), "interview": bool(x.get("gotInterview")),
            "offer": bool(x.get("gotOffer")), "stage": x.get("stage", "")})
    skip_cos = [re.sub(r"[（(].*?[)）]|有限公司|股份|\.\.\.", "", (k.get("公司") or "")).strip() for k in skips]
    skip_cos = [c for c in skip_cos if len(c) >= 2 and "某" not in c]
    seen = set()
    for src, read in ((pool, True), (card_list, False)):
        for j in src:
            if j.get("id") in seen or j.get("verdict") == "bad":
                continue
            co = j.get("company") or ""
            if any(k in co or co.replace("...", "") in k for k in skip_cos if co):
                continue  # 读过 JD 后已经记了跳过的公司
            title = j.get("title", "")
            if PF.is_noise(title):
                continue
            sal = parse_salary(j.get("salary", ""))
            if not sal or sal["hi"] < (PF.P["salary"].get("stockMinHiK") or 0) or "天" in (j.get("salary") or "") or "时" in (j.get("salary") or ""):
                continue
            seen.add(j.get("id"))
            band = PF.stock_band(sal["lo"], sal["hi"])
            t = types[job_cat(title)]
            t["stockTotal"] += 1
            t["stockRead"] += 1 if read else 0
            t["stock"].append({"id": j.get("id"), "company": j.get("company", ""), "title": title, "salary": j.get("salary", ""),
                               "city": j.get("city", ""), "area": j.get("area") or j.get("address", ""), "url": j.get("url", ""),
                               "seenAt": (j.get("seenAt") or "")[:10], "read": read, "band": band, "lo": sal["lo"], "hi": sal["hi"],
                               "flags": [f[1] for f in j.get("flags", [])][:3]})
    order = {"主力": 0, "冲刺": 1, "其他": 2}
    for t in types.values():
        t["stock"].sort(key=lambda x: (order[x["band"]], not x["read"], x["seenAt"] and -int(x["seenAt"].replace("-", "") or 0), -x["hi"]))
        t["stockBands"] = {b: sum(1 for x in t["stock"] if x["band"] == b) for b in order}
        t["stock"] = t["stock"][:150]
        ap = t["applied"]
        t["stats"] = {"n": len(ap), "read": sum(a["read"] for a in ap), "replied": sum(a["replied"] for a in ap),
                      "resume": sum(a["resume"] for a in ap), "interview": sum(a["interview"] for a in ap), "offer": sum(a["offer"] for a in ap)}
        ap.sort(key=lambda a: a["date"], reverse=True)
    return [types[c] for c in JOB_CATS]


def time_slot(sent_at):
    m = re.search(r"(\d{1,2}):(\d{2})", sent_at or "")
    if not m:
        return "未知"
    h = int(m.group(1)) + int(m.group(2)) / 60
    if h < 12:
        return "上午(9-12点)"
    if h < 14:
        return "午间(12-14点)"
    if h < 17.5:
        return "下午(14-17:30)"
    return "下班后(17:30后)"


def greeting_style(text, st):
    if st.get("style"):
        return {"A": "A 泛泛带过", "B": "B 带一个具体名词"}.get(st["style"], st["style"])
    if OLD_STYLE_RE.search(text or ""):
        return "旧模板(数字+比较对口)"
    if re.search(r"[？?]", text or ""):
        return "口语但带反问"
    return "A 泛泛带过"


def classify_reply(text):
    if not text:
        return ""
    if REJECT_RE.search(text):
        return "婉拒"
    if POSITIVE_RE.search(text):
        return "正向"
    if POLITE_RE.search(text):
        return "客套"
    return "其他回复"


def update_app_status(items):
    """聊天列表进来时，把每个会话对到投递记录上，并记下第一次看到已读/回复的时间。"""
    apps = read_tsv(APPS_TSV)
    st = load("app_status.json", {})
    manual = load("app_chat_manual.json", {})
    for aid, key in manual.items():
        st.setdefault(aid, {})["chatKey"] = key
    by_key = {v.get("chatKey"): k for k, v in st.items() if v.get("chatKey")}
    today = datetime.now().strftime("%Y-%m-%d")
    for c in items:
        key = c.get("key")
        last = (c.get("last") or "").strip()
        aid = by_key.get(key)
        if not aid and last.startswith("【"):
            # 最后一条还是我发的招呼语：按招呼语开头对上投递记录
            cands = [r for r in apps if (r.get("招呼语") or "").startswith(last[:40]) or last.startswith((r.get("招呼语") or "￥")[:40])]
            if len(cands) > 1:
                co = norm_co(c.get("company", ""))
                better = [r for r in cands if co and (co in norm_co(r.get("公司", "")) or norm_co(r.get("公司", "")) in co)]
                cands = better or cands
            if len(cands) == 1:
                aid = app_id(cands[0])
        if not aid:
            co = norm_co(c.get("company", ""))
            cands = [r for r in apps if co and norm_co(r.get("公司", "")) and (co in norm_co(r.get("公司", "")) or norm_co(r.get("公司", "")) in co)]
            if len(cands) == 1 and app_id(cands[0]) not in {k for k, v in st.items() if v.get("chatKey")}:
                aid = app_id(cands[0])
        if not aid:
            continue
        s = st.setdefault(aid, {})
        s["chatKey"] = key
        by_key[key] = aid
        s["hr"] = ((c.get("name") or "") + " " + (c.get("hrTitle") or "")).strip()
        s["hrTitle"] = c.get("hrTitle") or ""
        s["hrCompany"] = c.get("company") or ""
        row = next((r for r in apps if app_id(r) == aid), {})
        tm = c.get("time") or ""
        mine = c.get("status") in ("送达", "已读")
        if mine and not s.get("sentAt") and re.fullmatch(r"\d{1,2}:\d{2}", tm) and row.get("日期") == today and last.startswith("【"):
            s["sentAt"] = f"{today} {tm}"
        if c.get("status") == "已读" and not s.get("readSeenAt"):
            s["readSeenAt"] = c.get("seenAt") or now()
        if c.get("status") == "" and last and not SYSTEM_RE.search(last):
            if not s.get("replySeenAt"):
                s["replySeenAt"] = now()
                s["replyText"] = last[:300]
                s["replyTime"] = tm
            s["latestTheirs"] = last[:300]
            if RESUME_RE.search(last) and not REJECT_RE.search(last) and not s.get("resumeSeenAt"):
                s["resumeSeenAt"] = now()
        s["lastStatus"] = c.get("status")
        s["lastText"] = last[:300]
        s["syncedAt"] = now()
    save("app_status.json", st)


STAGES = ["要了简历", "约了面试", "面试完", "拿到offer", "没成"]


def outcome_set(p):
    aid = p.get("id")
    stage = (p.get("stage") or "").strip()
    if not aid or (stage and stage not in STAGES):
        return {"ok": False, "error": "参数不对"}
    with LOCK:
        o = load("outcomes.json", {})
        cur = o.setdefault(aid, {"history": []})
        if not stage:
            o.pop(aid, None)  # 清空进展
        else:
            cur["stage"] = stage
            cur["at"] = now()
            cur["history"].append({"stage": stage, "at": now()})
            if stage == "拿到offer":
                try:
                    cur["offerK"] = float(p.get("offerK")) if p.get("offerK") not in (None, "") else cur.get("offerK")
                except Exception:
                    return {"ok": False, "error": "offer 金额要填数字（单位 K）"}
            if p.get("note") is not None:
                cur["note"] = str(p.get("note"))[:300]
        save("outcomes.json", o)
    return {"ok": True}


IV_KINDS = ["电话", "视频", "现场", "电话约面"]
IV_STATUS = ["约好了", "已面·等结果", "进下一轮", "没过", "拿到offer", "我拒了/没去"]
# 面试状态对应到投递进展（outcomes.json），这样面试也算进漏斗统计
IV_TO_STAGE = {"约好了": "约了面试", "已面·等结果": "面试完", "进下一轮": "面试完", "没过": "没成", "拿到offer": "面试完", "我拒了/没去": "没成"}


def _push_stage(o, aid, stage):
    cur = o.setdefault(aid, {"history": []})
    if cur.get("stage") == stage:
        return
    cur["stage"] = stage
    cur["at"] = now()
    cur["history"].append({"stage": stage, "at": now(), "by": "面试记录"})


def interview_save(p):
    """面试记录：新增、修改、删除。每场一条，带上投递记录的 id 时同步投递进展。"""
    with LOCK:
        ivs = load("interviews.json", [])
        iid = (p.get("id") or "").strip()
        if p.get("delete"):
            n = len(ivs)
            ivs = [x for x in ivs if x.get("id") != iid]
            if len(ivs) == n:
                return {"ok": False, "error": "没找到这条"}
            save("interviews.json", ivs)
            return {"ok": True}
        company = str(p.get("company") or "").strip()
        if not company:
            return {"ok": False, "error": "公司要填"}
        kind = str(p.get("kind") or "").strip()
        status = str(p.get("status") or "").strip()
        if kind not in IV_KINDS or status not in IV_STATUS:
            return {"ok": False, "error": "形式或状态不对"}
        date = str(p.get("date") or "").strip()
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            return {"ok": False, "error": "日期格式要像 2026-12-08"}
        rec = {k: str(p.get(k) or "").strip()[:lim] for k, lim in
               (("date", 10), ("time", 20), ("company", 60), ("job", 80), ("appId", 80), ("round", 20), ("interviewer", 80), ("note", 1000), ("review", 6000))}
        rec.update(kind=kind, status=status)
        old = next((x for x in ivs if x.get("id") == iid), None) if iid else None
        if old:
            old.update(rec)
            old["updatedAt"] = now()
            rec = old
        else:
            rec["id"] = "iv" + datetime.now().strftime("%m%d%H%M%S") + str(len(ivs))
            rec["createdAt"] = now()
            ivs.append(rec)
        save("interviews.json", ivs)
        if rec.get("appId"):
            o = load("outcomes.json", {})
            target = IV_TO_STAGE[status]
            hist = {h.get("stage") for h in o.get(rec["appId"], {}).get("history", [])}
            if status != "我拒了/没去" and target in ("面试完", "没成") and "约了面试" not in hist:
                _push_stage(o, rec["appId"], "约了面试")
            if status in ("没过",) and "面试完" not in hist:
                _push_stage(o, rec["appId"], "面试完")
            if status == "我拒了/没去" and "约了面试" not in hist:
                _push_stage(o, rec["appId"], "约了面试")
            _push_stage(o, rec["appId"], target)
            save("outcomes.json", o)
    return {"ok": True, "id": rec["id"]}


SUG_STATUS = ["待你定", "采纳", "不要", "以后再说", "已落实"]


def suggest_save(p):
    """建议栏：Claude 或用户提的建议，一条一张卡；用户点采纳/不要，也可以写回复。"""
    with LOCK:
        sg = load("suggestions.json", [])
        if p.get("add"):
            title = str(p.get("title") or "").strip()[:120]
            if not title:
                return {"ok": False, "error": "标题要填"}
            rec = {"id": "sg" + datetime.now().strftime("%m%d%H%M%S") + str(len(sg)), "at": now(), "status": "待你定",
                   "by": str(p.get("by") or "你")[:20], "source": str(p.get("source") or "")[:300],
                   "topic": str(p.get("topic") or "")[:30], "title": title, "detail": str(p.get("detail") or "")[:4000], "reply": ""}
            sg.append(rec)
            save("suggestions.json", sg)
            return {"ok": True, "id": rec["id"]}
        rec = next((x for x in sg if x.get("id") == p.get("id")), None)
        if not rec:
            return {"ok": False, "error": "没找到这条"}
        if p.get("delete"):
            sg.remove(rec)
        else:
            if p.get("status") is not None:
                if p["status"] not in SUG_STATUS:
                    return {"ok": False, "error": "状态不对"}
                rec["status"] = p["status"]
            if p.get("reply") is not None:
                rec["reply"] = str(p["reply"])[:2000]
            rec["updatedAt"] = now()
        save("suggestions.json", sg)
    return {"ok": True}


def boss_activity(boss):
    b = boss or ""
    if re.search(r"刚刚活跃|在线", b):
        return "刚刚活跃/在线"
    if re.search(r"今日活跃|[1-3]日内活跃", b):
        return "今天到 3 天内"
    if re.search(r"活跃", b):
        return "3 天以上没上线"
    return "未知"


def enrich_app(r, st, jobs=None, outcomes=None):
    """给一条投递加上复盘维度。"""
    s = st.get(app_id(r), {})
    sal = parse_salary(r.get("薪资", ""))
    note = r.get("备注", "")
    sent = s.get("sentAt") or ""
    if not sent:
        m = re.search(r"(\d{1,2}:\d{2})\s*发送", note)
        if m:
            sent = f"{r.get('日期', '')} {m.group(1)}"
    manual_reply = (r.get("回复") or "").strip()  # 手动模式：log_sent.py --mark 写进投递记录的这几列
    manual_resume = (r.get("要简历") or "").strip() == "是"
    reply_text = s.get("replyText", "") or (manual_reply if manual_reply not in ("", "否", "是", "婉拒", "想聊") else "")
    replied = bool(s.get("replySeenAt")) or (manual_reply not in ("", "否"))
    rclass = classify_reply(reply_text) if reply_text else ("婉拒" if manual_reply == "婉拒" else "正向" if manual_reply == "想聊" else ("其他回复" if replied else ""))
    if manual_reply == "婉拒" or "婉拒" in note[:0]:
        rclass = "婉拒"
    read = replied or bool(s.get("readSeenAt")) or s.get("lastStatus") == "已读" or (r.get("已读") or "").strip() == "是"
    hi = sal["hi"] if sal else None
    band = PF.hi_band(hi)
    is_hh = "猎头" in (r.get("公司", "") + note) or "猎头" in s.get("hrTitle", "")
    mature = True
    try:
        base = datetime.strptime(sent, "%Y-%m-%d %H:%M") if sent else datetime.strptime(r.get("日期", "") + " 12:00", "%Y-%m-%d %H:%M")
        mature = (datetime.now() - base).total_seconds() >= 24 * 3600
    except Exception:
        pass
    job = (jobs or {}).get((r.get("岗位ID") or "").strip(), {})
    oc = (outcomes or {}).get(app_id(r), {})
    reached = {h.get("stage") for h in oc.get("history", [])}
    got_interview = bool(reached & {"约了面试", "面试完", "拿到offer"})
    got_resume = bool(reached & {"要了简历", "约了面试", "面试完", "拿到offer"}) or bool(s.get("resumeSeenAt")) or manual_resume
    if got_resume:
        replied, read = True, True
        rclass = "正向"
    tag = job.get("tag") or ""
    return {
        "stage": oc.get("stage", ""), "offerK": oc.get("offerK"), "stageNote": oc.get("note", ""),
        "gotResume": got_resume, "gotInterview": got_interview, "gotOffer": "拿到offer" in reached,
        "activity": boss_activity(job.get("boss")),
        "freshness": "新发布" if "最新" in tag else ("发布有一阵了" if tag else "未知"),
        "expReq": job.get("experience") or "未知",
        "mature": mature,
        "id": app_id(r), "sentAt": sent, "slot": time_slot(sent), "synced": bool(s.get("syncedAt")),
        "read": read, "replied": replied, "replyClass": rclass, "replyText": reply_text,
        "salaryHi": hi, "annualHi": sal["annualHi"] if sal else None, "band": band,
        "poster": "猎头" if is_hh else poster_type(s.get("hrTitle", ""), s.get("hrCompany", "")),
        "jobType": job_type(r.get("岗位", "")), "style": greeting_style(r.get("招呼语", ""), s),
        "hr": s.get("hr", ""),
        "manual": bool(manual_reply or manual_resume or (r.get("已读") or "").strip() == "是"),
    }


def build_strategy(apps):
    dims = [("写法", "style"), ("发送时段", "slot"), ("薪资上限", "band"), ("发布人", "poster"), ("岗位类型", "jobType"), ("联系人活跃度", "activity"), ("岗位新旧", "freshness"), ("经验要求", "expReq"), ("方向", "_dir"), ("城市", "_city"), ("日期", "_date")]
    out = []
    for label, key in dims:
        groups = {}
        for a in apps:
            v = a["x"].get(key) if not key.startswith("_") else {"_dir": a.get("方向") or "未填", "_city": a.get("城市", ""), "_date": a.get("日期", "")}[key]
            groups.setdefault(v or "未知", []).append(a)
        rows = []
        for g, items in groups.items():
            n = len(items)
            his = [i["x"]["salaryHi"] for i in items if i["x"]["salaryHi"]]
            mat = [i for i in items if i["x"]["mature"]]
            rows.append({"group": g, "n": n, "nMature": len(mat), "readMature": sum(i["x"]["read"] for i in mat), "read": sum(i["x"]["read"] for i in items), "replied": sum(i["x"]["replied"] for i in items),
                         "resume": sum(i["x"]["gotResume"] for i in items), "interview": sum(i["x"]["gotInterview"] for i in items), "offer": sum(i["x"]["gotOffer"] for i in items),
                         "offerAvg": (lambda v: round(sum(v) / len(v), 1) if v else None)([i["x"]["offerK"] for i in items if i["x"]["offerK"]]),
                         "positive": sum(i["x"]["replyClass"] == "正向" for i in items), "rejected": sum(i["x"]["replyClass"] == "婉拒" for i in items),
                         "avgHi": round(sum(his) / len(his), 1) if his else None})
        rows.sort(key=lambda x: (-x["n"], x["group"]) if key != "_date" else (0, x["group"]))
        out.append({"dim": label, "rows": rows})
    # 自动结论：每组至少 8 个样本、已读率差 20 个百分点以上才说
    notes = []
    for d in out:
        big = [r for r in d["rows"] if r["nMature"] >= 8 and r["group"] != "未知"]
        big = [{**r, "n": r["nMature"], "read": r["readMature"]} for r in big]
        if len(big) >= 2:
            big.sort(key=lambda r: r["read"] / r["n"])
            lo, hi = big[0], big[-1]
            if hi["read"] / hi["n"] - lo["read"] / lo["n"] >= 0.2:
                notes.append(f"{d['dim']}：「{hi['group']}」已读率 {round(hi['read'] / hi['n'] * 100)}%（{hi['n']} 个），明显高于「{lo['group']}」的 {round(lo['read'] / lo['n'] * 100)}%（{lo['n']} 个）。")
    total = len(apps)
    return {"dims": out, "notes": notes, "total": total, "minSample": 8, "fresh": sum(not a["x"]["mature"] for a in apps),
            "synced": sum(a["x"]["synced"] for a in apps)}


# ---------- 数据合并 ----------

def contacted_set(chats):
    return {norm_co(c.get("company", "")) for c in chats.get("items", []) if c.get("company")}


def match_job(row, jobs):
    """把投递记录的一行对上抓到的岗位：先按 jobId，再按公司+岗位名。"""
    jid = (row.get("岗位ID") or "").strip()
    if jid and jid in jobs:
        return jobs[jid]
    co = norm_co(row.get("公司", ""))
    t = (row.get("岗位") or "").replace(" ", "")
    if jid:
        return None
    for j in jobs.values():
        jc = norm_co(j.get("company", ""))
        jt = (j.get("title") or "").replace(" ", "")
        if co and jc and (co in jc or jc in co) and t and (t in jt or jt in t):
            return j
    return None


def match_chat(row, chats):
    co = norm_co(row.get("公司", ""))
    for c in chats.get("items", []):
        cc = norm_co(c.get("company", ""))
        if co and cc and (co in cc or cc in co):
            return c
    return None


def build_data():
    PF.reload()  # 改了 profile.json 不用重启，刷新页面就生效
    jobs = load("jobs.json", {})
    chats = load("chats.json", {"at": None, "items": []})
    convos = load("conversations.json", {})
    cards = load("cards.json", {})
    apps = read_tsv(APPS_TSV)
    skips = read_tsv(SKIP_TSV)
    contacted = contacted_set(chats)

    status = load("app_status.json", {})
    outcomes = load("outcomes.json", {})
    chat_by_key = {c.get("key"): c for c in chats.get("items", [])}
    applied_ids = set()
    out_apps = []
    for r in apps:
        j = match_job(r, jobs)
        ck = status.get(app_id(r), {}).get("chatKey")
        c = chat_by_key.get(ck) if ck else None
        if j:
            applied_ids.add(j["id"])
        conv = convos.get(c["key"]) if c else None
        out_apps.append({
            **r,
            "jd": (j or {}).get("jd", ""),
            "address": (j or {}).get("address", ""),
            "jobUrl": (j or {}).get("url", ""),
            "chatStatus": (c or {}).get("status", ""),
            "chatLast": (c or {}).get("last", ""),
            "chatTime": (c or {}).get("time", ""),
            "chatUnread": (c or {}).get("unread", 0),
            "hr": ((c or {}).get("name", "") + " " + (c or {}).get("hrTitle", "")).strip(),
            "messages": (conv or {}).get("messages", []),
            "x": enrich_app(r, status, jobs, outcomes),
        })

    # 候选池：抓到过详情、还没投、也没跳过的岗位
    skip_keys = {(norm_co(s.get("公司", "")), (s.get("岗位") or "")[:4]) for s in skips}
    pool = []
    for j in jobs.values():
        if j["id"] in applied_ids:
            continue
        if (norm_co(j.get("company", "")), (j.get("title") or "")[:4]) in skip_keys:
            continue
        flags = rule_flags(j, contacted)
        pool.append({**j, "flags": flags, "verdict": "bad" if any(f[0] == "bad" for f in flags) else ("warn" if flags else "ok")})
    pool.sort(key=lambda x: ({"ok": 0, "warn": 1, "bad": 2}[x["verdict"]], x.get("seenAt", "")), reverse=False)

    # 搜索页卡片（只有卡片信息，没读详情）
    card_list = []
    for k, cd in cards.items():
        if k in jobs or k in applied_ids:
            continue
        flags = rule_flags(cd, contacted)
        card_list.append({**cd, "flags": flags, "verdict": "bad" if any(f[0] == "bad" for f in flags) else ("warn" if flags else "ok")})
    card_list.sort(key=lambda x: x.get("seenAt", ""), reverse=True)

    # 需要处理的消息：对方最后发言且未读，或有未读数
    inbox = []
    mapped_keys = {v.get("chatKey"): k for k, v in status.items() if v.get("chatKey")}
    dismissed = load("inbox_dismissed.json", {})
    for c in chats.get("items", []):
        last = c.get("last") or ""
        if dismissed.get(c.get("key"), {}).get("last") == last[:120]:
            continue  # 用户标过“不感兴趣”，对方没有新消息就不再显示
        if SYSTEM_RE.search(last) or "附件简历已发送" in last or "附件简历 " in last:
            continue
        if c.get("unread") or (c.get("status") == "" and last):
            ours = c.get("key") in mapped_keys
            inbox.append({**c, "kind": "回复了我们的招呼" if ours else "对方主动找来", "replyClass": classify_reply(last)})

    ins, ins_err = None, ""
    try:
        import sys
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import insights
        ins_apps = []
        for a in out_apps:
            j = jobs.get((a.get("岗位ID") or "").strip(), {})
            ins_apps.append({**a, "_exp": j.get("experience"), "_degree": j.get("degree"), "_companyInfo": j.get("companyInfo"),
                             "_boss": j.get("boss"), "_tag": j.get("tag"), "_hh": j.get("headhunter")})
        ins = insights.build_insights(ins_apps, status, chats, load("chat_history.json", []), pool, card_list)
    except Exception as e:  # 分析出错不能拖垮整页
        import traceback
        ins_err = traceback.format_exc()[-600:]

    return {
        "insights": ins, "insightsError": ins_err,
        "generatedAt": now(),
        "chatsAt": chats.get("at"),
        "applications": out_apps,
        "skipped": skips,
        "pool": pool,
        "cards": card_list[:300],
        "inbox": inbox[:50],
        "strategy": build_strategy(out_apps),
        "types": build_types(out_apps, pool, card_list, skips),
        "counts": {"jobs": len(jobs), "cards": len(cards), "chats": len(chats.get("items", []))},
        "profile": PF.public(),
        "suggestions": load("suggestions.json", []),
        "interviews": sorted(load("interviews.json", []), key=lambda x: (x.get("date") or "", x.get("time") or ""), reverse=True),
    }


# ---------- 接收扩展数据 ----------

def ingest(payload):
    kind = payload.get("type")
    with LOCK:
        if kind == "job":
            jobs = load("jobs.json", {})
            jid = payload.get("id")
            if not jid:
                return {"ok": False, "error": "missing id"}
            prev = jobs.get(jid, {})
            payload["seenAt"] = prev.get("seenAt") or now()
            payload["updatedAt"] = now()
            jobs[jid] = {**prev, **payload}
            save("jobs.json", jobs)
            return {"ok": True, "jobs": len(jobs)}
        if kind == "cards":
            cards = load("cards.json", {})
            for cd in payload.get("items", []):
                if not cd.get("id"):
                    continue
                prev = cards.get(cd["id"], {})
                cd["seenAt"] = prev.get("seenAt") or now()
                cd["query"] = payload.get("query", "")
                cd["city"] = payload.get("city", "")
                cards[cd["id"]] = {**prev, **cd}
            save("cards.json", cards)
            return {"ok": True, "cards": len(cards)}
        if kind == "chats":
            items = payload.get("items", [])
            old = load("chats.json", {"items": []})
            # 合并：新列表覆盖同名项，旧列表里没出现的保留（列表可能只加载了前 N 条）
            merged = {c["key"]: c for c in old.get("items", []) if c.get("key")}
            for c in items:
                if c.get("key"):
                    merged[c["key"]] = {**merged.get(c["key"], {}), **c, "seenAt": now()}
            order = [c["key"] for c in items if c.get("key")] + [k for k in merged if k not in {c.get("key") for c in items}]
            save("chats.json", {"at": now(), "items": [merged[k] for k in order]})
            hist = load("chat_history.json", [])
            hist.append({"at": now(), "items": [{"key": c.get("key"), "status": c.get("status"), "unread": c.get("unread"), "last": c.get("last", "")[:80]} for c in items]})
            save("chat_history.json", hist[-500:])
            update_app_status(items)
            return {"ok": True, "chats": len(merged)}
        if kind == "conversation":
            convos = load("conversations.json", {})
            key = payload.get("key")
            if key:
                convos[key] = {**payload, "at": now()}
                save("conversations.json", convos)
            return {"ok": True}
    return {"ok": False, "error": "unknown type"}


# ---------- 待确认批次：Claude 写好候选，用户在页面上选/改/跳过 ----------

def review_get():
    return load("review.json", {"batches": []})


def review_view():
    """给页面用：每个岗位带上抓到的完整 JD、地址、联系人（不写回文件）。"""
    rv = review_get()
    jobs = load("jobs.json", {})
    for b in rv["batches"]:
        for it in b["items"]:
            j = jobs.get(it.get("jobId"), {})
            it["jd"] = j.get("jd", "")
            it["address"] = j.get("address", "")
            it["boss"] = j.get("boss", "")
    return rv


def review_find(rv, batch_id, job_id):
    for b in rv["batches"]:
        if b["id"] == batch_id:
            for it in b["items"]:
                if it["jobId"] == job_id:
                    return b, it
            return b, None
    return None, None


def review_decide(p):
    with LOCK:
        rv = review_get()
        b, it = review_find(rv, p.get("batchId"), p.get("jobId"))
        if not it:
            return {"ok": False, "error": "没找到这条"}
        if it.get("status") == "sent":
            return {"ok": False, "error": "这条已经发出去了"}
        action = p.get("action")
        if action == "reopen":
            it["status"] = "pending"
            it["decision"] = None
            b["submittedAt"] = None  # 撤回后这一批重新等用户处理完再提交
            save("review.json", rv)
            return {"ok": True}
        if action not in ("send", "skip"):
            return {"ok": False, "error": "action 只能是 send/skip/reopen"}
        text = (p.get("text") or "").strip()
        idx = p.get("chosenIdx")
        opts = it.get("options", [])
        base = opts[idx] if isinstance(idx, int) and 0 <= idx < len(opts) else ""
        if action == "send" and not text:
            return {"ok": False, "error": "招呼语是空的"}
        it["decision"] = {"action": action, "text": text if action == "send" else "", "chosenIdx": idx,
                          "edited": action == "send" and text != base, "reason": (p.get("reason") or "").strip(), "at": now(),
                          "issues": greeting_issues(text) if action == "send" else []}
        it["status"] = "approved" if action == "send" else "skipped"
        if not any(x.get("status") == "pending" for x in b["items"]) and not b.get("submittedAt"):
            b["submittedAt"] = now()  # 这一批全部处理完就自动提交，不用再点按钮
        save("review.json", rv)
        rec = {"at": now(), "via": "投递台", "batch": b["id"], "jobId": it["jobId"], "company": it.get("company"), "title": it.get("title"),
               "options": opts, "chosen": idx, "action": action, "final": it["decision"]["text"], "edited": it["decision"]["edited"],
               "reason": it["decision"]["reason"]}
        with open(CHOICES, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return {"ok": True, "item": it}


def review_sent(p):
    """Claude 发出一条后标记已发送，同时记下发送时间和写法。和页面点击共用一把锁，避免互相覆盖。"""
    with LOCK:
        rv = review_get()
        b, it = review_find(rv, p.get("batchId"), p.get("jobId"))
        if not it:
            return {"ok": False, "error": "没找到这条"}
        if it.get("status") != "approved":
            return {"ok": False, "error": f"这条现在是 {it.get('status')}，不是已确认状态"}
        it["status"] = "sent"
        it["sentAt"] = now()
        save("review.json", rv)
        st = load("app_status.json", {})
        s = st.setdefault(it["jobId"], {})
        s["sentAt"] = now()[:16]
        if it.get("style"):
            s["style"] = it["style"]
        s["batch"] = b["id"]
        s["edited"] = bool((it.get("decision") or {}).get("edited"))
        save("app_status.json", st)
        return {"ok": True}


def review_submit(p):
    with LOCK:
        rv = review_get()
        for b in rv["batches"]:
            if b["id"] == p.get("batchId"):
                left = [it["company"] for it in b["items"] if it.get("status") == "pending"]
                if left:
                    return {"ok": False, "error": "还有没处理的：" + "、".join(left)}
                b["submittedAt"] = now()
                save("review.json", rv)
                return {"ok": True}
        return {"ok": False, "error": "没找到这一批"}


def inbox_dismiss(p):
    key = p.get("key")
    if not key:
        return {"ok": False, "error": "missing key"}
    with LOCK:
        d = load("inbox_dismissed.json", {})
        if p.get("undo"):
            d.pop(key, None)
        else:
            c = next((x for x in load("chats.json", {"items": []}).get("items", []) if x.get("key") == key), {})
            d[key] = {"last": (c.get("last") or "")[:120], "company": c.get("company", ""), "reason": (p.get("reason") or "").strip(), "at": now()}
        save("inbox_dismissed.json", d)
    return {"ok": True}


# ---------- 每日备份 ----------

BACKUP_DIR = LOG_DIR / "备份"


def backup_today():
    BACKUP_DIR.mkdir(exist_ok=True)
    dest = BACKUP_DIR / f"投递台_{datetime.now().strftime('%Y-%m-%d')}.zip"
    tmp = dest.with_suffix(".tmp")
    with LOCK, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in [APPS_TSV, SKIP_TSV, LOG_DIR / "库存记录.tsv"]:
            if f.exists():
                z.write(f, f.name)
        for f in sorted(DATA.glob("*.json")) + sorted(DATA.glob("*.jsonl")):
            if f.name != "config.json":
                z.write(f, "data/" + f.name)
    tmp.replace(dest)
    for old in sorted(BACKUP_DIR.glob("投递台_*.zip"))[:-14]:  # 只留最近 14 天
        old.unlink()
    return dest


def backup_loop():
    while True:
        try:
            backup_today()  # 每小时覆盖当天这一份，所以当天的备份最多落后 1 小时
        except Exception:
            pass
        time.sleep(3600)


# ---------- 手机访问（同一 Wi-Fi，口令保护） ----------

def get_config():
    cfg = load("config.json", {})
    if not cfg.get("pin"):
        cfg["pin"] = secrets.token_urlsafe(9)
        cfg.setdefault("lan", False)  # 默认只有本机能打开；想用手机看，把 data/config.json 的 lan 改成 true 再重启
        save("config.json", cfg)
    return cfg


CONFIG = get_config()
FAILS = {}  # ip -> [次数, 解锁时间]


def lan_ip():
    """这台电脑在 Wi-Fi/有线网里的地址。开着代理或 VPN 时不能用默认路由的地址（那是隧道地址），所以先问网卡。"""
    import subprocess
    for nic in ("en0", "en1", "en2"):
        try:
            ip = subprocess.run(["ipconfig", "getifaddr", nic], capture_output=True, text=True, timeout=2).stdout.strip()
            if re.fullmatch(r"(10|192\.168|172\.(1[6-9]|2\d|3[01]))\.[\d.]+", ip):
                return ip
        except Exception:
            pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip if re.match(r"(10|192\.168|172\.(1[6-9]|2\d|3[01]))\.", ip) else ""
    except Exception:
        return ""


LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>投递台</title>
<body style="font:16px/1.6 system-ui;padding:40px 20px;max-width:420px;margin:auto"><h2>投递台</h2><p>请用电脑上投递台页面底部显示的手机访问链接打开。</p>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def lan_ok(self):
        """非本机访问：必须带对口令的 cookie。返回 True 表示放行。"""
        if self.is_local():
            return True
        ip = self.client_address[0]
        cnt, until = FAILS.get(ip, [0, 0])
        if until > time.time():
            self._send(429, LOGIN_PAGE + "<p>口令错了太多次，10 分钟后再试。</p>", "text/html; charset=utf-8")
            return False
        m = re.search(r"(?:^|;\s*)tdt=([^;]+)", self.headers.get("Cookie") or "")
        if m and hmac.compare_digest(m.group(1), CONFIG["pin"]):
            return True
        path = self.path.split("?")[0]
        if path.startswith("/k/"):
            if hmac.compare_digest(path[3:], CONFIG["pin"]):
                FAILS.pop(ip, None)
                self.send_response(302)
                self.send_header("Set-Cookie", f"tdt={CONFIG['pin']}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            cnt += 1
            FAILS[ip] = [cnt, time.time() + 600 if cnt >= 8 else 0]
        self._send(401, LOGIN_PAGE, "text/html; charset=utf-8")
        return False

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.lan_ok():
            return
        path = self.path.split("?")[0]
        if path == "/api/data":
            d = build_data()
            if self.is_local() and CONFIG.get("lan"):
                ip = lan_ip()
                d["phone"] = {"url": f"http://{ip}:{PORT}/k/{CONFIG['pin']}" if ip else ""}
            return self._send(200, d)
        if path == "/api/review":
            return self._send(200, review_view())
        if path == "/api/profile":
            return self._send(200, PF.public())
        if path == "/api/docs":
            return self._send(200, docs_view())
        if path == "/api/resumes":
            return self._send(200, resumes_view())
        if path.startswith("/resume/"):
            html = resume_page(path[len("/resume/"):])
            return self._send(200 if html else 404, html or LOGIN_PAGE + "<p>没有这份简历。</p>", "text/html; charset=utf-8")
        if path in ("/", "/index.html"):
            path = "/index.html"
        f = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() in f.parents and f.is_file():
            ctype = {"html": "text/html", "js": "text/javascript", "css": "text/css"}.get(f.suffix[1:], "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype + "; charset=utf-8")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.lan_ok():
            return
        path = self.path.split("?")[0]
        if path not in ("/api/ingest", "/api/check", "/api/review/decide", "/api/review/submit", "/api/review/sent", "/api/inbox/dismiss", "/api/outcome", "/api/docs/answer", "/api/docs/save", "/api/resume/save", "/api/interview", "/api/suggest"):
            return self._send(404, {"error": "not found"})
        if not self.is_local() and path in ("/api/ingest", "/api/review/sent"):
            return self._send(403, {"error": "local only"})  # 入库和标记已发送只允许本机
        origin = self.headers.get("Origin") or ""
        if path == "/api/ingest" and origin and not (origin.endswith("zhipin.com") or origin.startswith("chrome-extension://") or origin.startswith("http://127.0.0.1")):
            return self._send(403, {"error": "forbidden origin"})  # 只收 Boss 页面、本机扩展和本机脚本发来的数据
        # 页面上的操作必须带自定义头：别的网站跨域发不出这个头，防止被冒充确认
        if path != "/api/ingest" and self.headers.get("X-Touditai") != "1":
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > (12_000_000 if path == "/api/resume/save" else 5_000_000):
            return self._send(413, {"error": "too large"})
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        if path == "/api/check":
            return self._send(200, {"issues": greeting_issues(payload.get("text", ""))})
        if path == "/api/review/decide":
            return self._send(200, review_decide(payload))
        if path == "/api/review/submit":
            return self._send(200, review_submit(payload))
        if path == "/api/review/sent":
            return self._send(200, review_sent(payload))
        if path == "/api/inbox/dismiss":
            return self._send(200, inbox_dismiss(payload))
        if path == "/api/outcome":
            return self._send(200, outcome_set(payload))
        if path == "/api/interview":
            return self._send(200, interview_save(payload))
        if path == "/api/suggest":
            return self._send(200, suggest_save(payload))
        if path == "/api/docs/answer":
            return self._send(200, doc_answer(payload))
        if path == "/api/docs/save":
            return self._send(200, doc_save(payload))  # 手机端凭口令也能改（只限 docs.json 里标了 editable 的文档）
        if path == "/api/resume/save":
            return self._send(200, resume_save(payload))
        self._send(200, ingest(payload))


# ---------- 复盘和文档（每日汇总、简历文字稿等），让投递台成为总工作台 ----------
DOCS_REG = DATA / "docs.json"          # [{id, group, title, path(相对工作区), status, questions:[{id,q}]}]
DOC_ANS = DATA / "doc_answers.json"    # {docId: {qid: {text, at}}}


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# 文档都放在工作区里（path 相对工作区，比如 文档/自我介绍.md）
DOC_ROOTS = (LOG_DIR.resolve(),)
DOC_HIST = LOG_DIR / "备份" / "文档历史"   # 在线改文档时的旧版，每份文档每 10 分钟最多留一版
_DOC_LAST_BAK = {}


def _doc_file(d):
    f = (LOG_DIR / d.get("path", "")).resolve()
    ok = any(r in f.parents for r in DOC_ROOTS) and f.is_file() and f.suffix == ".md"
    return f if ok else None


def docs_view():
    root = LOG_DIR
    daily = []
    for f in sorted(root.glob("每日汇总_*.md"), reverse=True)[:60]:
        daily.append({"date": f.stem.split("_", 1)[1], "text": f.read_text(encoding="utf-8", errors="replace")})
    ans = _read_json(DOC_ANS, {})
    docs = []
    for d in _read_json(DOCS_REG, []):
        f = _doc_file(d)
        docs.append({**d, "text": f.read_text(encoding="utf-8", errors="replace") if f else "（找不到这个文件）",
                     "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if f else "",
                     "ver": str(f.stat().st_mtime_ns) if f else "",
                     "editable": bool(d.get("editable")) and bool(f),
                     "answers": ans.get(d.get("id"), {})})
    return {"daily": daily, "docs": docs}


def doc_save(p):
    """在线改文档：只允许 docs.json 里标了 editable 的；ver 对不上说明文件在别处被改过，不覆盖（force 才覆盖）。"""
    did, text, ver = str(p.get("docId", "")), p.get("text"), str(p.get("ver", ""))
    d = next((x for x in _read_json(DOCS_REG, []) if x.get("id") == did), None)
    f = _doc_file(d) if d and d.get("editable") else None
    if not f:
        return {"ok": False, "error": "这份文档不能在线改"}
    if not isinstance(text, str) or not text.strip() or len(text) > 300_000:
        return {"ok": False, "error": "内容为空或太长，没保存"}
    with LOCK:
        cur = str(f.stat().st_mtime_ns)
        if ver != cur and not p.get("force"):
            return {"ok": False, "conflict": True, "error": "文件在别处被改过", "text": f.read_text(encoding="utf-8", errors="replace"), "ver": cur}
        now_ts = time.time()
        if now_ts - _DOC_LAST_BAK.get(did, 0) > 600:
            DOC_HIST.mkdir(parents=True, exist_ok=True)
            (DOC_HIST / f"{f.stem}_{datetime.now().strftime('%m%d_%H%M%S')}.md").write_bytes(f.read_bytes())
            _DOC_LAST_BAK[did] = now_ts
        tmp = f.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(f)
        return {"ok": True, "ver": str(f.stat().st_mtime_ns), "at": datetime.now().strftime("%H:%M:%S")}


def doc_answer(p):
    did, qid, text = str(p.get("docId", "")), str(p.get("qid", "")), str(p.get("text", ""))[:2000]
    reg = _read_json(DOCS_REG, [])
    d = next((x for x in reg if x.get("id") == did), None)
    if not d or not any(q.get("id") == qid for q in d.get("questions", [])):
        return {"ok": False, "error": "没找到这个问题"}
    with LOCK:
        ans = _read_json(DOC_ANS, {})
        ans.setdefault(did, {})[qid] = {"text": text, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
        tmp = DOC_ANS.with_suffix(".tmp")
        tmp.write_text(json.dumps(ans, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(DOC_ANS)
    return {"ok": True}


# ---------- 在线改简历：直接编辑 工作区/简历 里的 HTML 简历，保存时先备份旧版 ----------
RESUME_DIR = LOG_DIR / "简历"
RESUME_HIST = LOG_DIR / "备份" / "简历历史"


def _resume_files():
    return sorted(f for f in RESUME_DIR.glob(PF.P["resume"].get("glob") or "*.html") if f.suffix == ".html")


def _resume_file(name):
    from urllib.parse import unquote
    name = unquote(str(name))
    return next((f for f in _resume_files() if f.name == name), None)


def resumes_view():
    out = []
    for f in _resume_files():
        pdf = f.with_suffix(".pdf")
        out.append({"file": f.name, "label": PF.P["resume"].get("labels", {}).get(f.stem, f.stem),
                    "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%m-%d %H:%M"),
                    "pdf_mtime": datetime.fromtimestamp(pdf.stat().st_mtime).strftime("%m-%d %H:%M") if pdf.exists() else ""})
    return {"resumes": out}


RESUME_INJECT = r"""
<style data-tdt>#tdt-bar{position:fixed;right:16px;bottom:16px;z-index:99999;display:flex;gap:8px;align-items:center;padding:10px 12px;border-radius:10px;background:#fff;box-shadow:0 4px 18px rgba(0,0,0,.18);font:14px/1.4 system-ui,sans-serif;color:#222}
#tdt-bar button{font:inherit;padding:6px 14px;border-radius:6px;border:1px solid #315f98;background:#315f98;color:#fff;cursor:pointer}#tdt-bar button:disabled{opacity:.5;cursor:default}#tdt-bar a{color:#315f98}#tdt-st{min-width:7em}@media print{#tdt-bar{display:none}}</style>
<div id="tdt-bar" contenteditable="false"><span id="tdt-st">未改动</span><button type="button" id="tdt-save">保存到投递台（⌘S）</button><a href="/" target="_blank">投递台</a></div>
<script data-tdt>(function(){
const FILE=__FILE__;let dirty=false;const st=document.getElementById('tdt-st'),btn=document.getElementById('tdt-save');
const mark=()=>{dirty=true;st.textContent='有改动未保存';};
document.addEventListener('input',mark,true);document.addEventListener('resume-change',mark);
function serialize(){document.dispatchEvent(new Event('resume-before-save'));const c=document.documentElement.cloneNode(true);
c.querySelectorAll('#tdt-bar,[data-tdt]').forEach(e=>e.remove());const r=c.querySelector('.resume-page');if(r){r.setAttribute('contenteditable','false');r.classList.remove('is-editing');}
c.querySelectorAll('main.sheet').forEach(p=>p.setAttribute('contenteditable','true'));const e=c.querySelector('[data-action="edit"]');if(e)e.textContent='编辑';
const t=c.querySelector('.toolbar-title');if(t)t.textContent='HTML 简历';const s=c.querySelector('[data-save-status]');if(s)s.textContent='自动保存已开启';
const sb=c.querySelector('[data-action="save"]');if(sb)sb.textContent='保存 HTML';return '<!doctype html>\n'+c.outerHTML;}
async function save(){btn.disabled=true;st.textContent='保存中…';try{const r=await fetch('/api/resume/save',{method:'POST',headers:{'Content-Type':'application/json','X-Touditai':'1'},body:JSON.stringify({file:FILE,html:serialize()})});const j=await r.json();
if(!j.ok)throw new Error(j.error||'保存失败');dirty=false;st.textContent='已保存 '+j.at+'，要 PDF 跟助手说一声';}catch(e){st.textContent='没保存上：'+e.message;}btn.disabled=false;}
btn.onclick=save;const ob=document.querySelector('[data-action="save"]');if(ob)ob.textContent='保存到投递台';
document.addEventListener('click',e=>{if(e.target.closest&&e.target.closest('[data-action="save"]')){e.preventDefault();e.stopImmediatePropagation();save();}},true);
document.addEventListener('keydown',e=>{if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='s'){e.preventDefault();save();}},true);
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
})();</script>
"""


def resume_page(name):
    f = _resume_file(name)
    if not f:
        return None
    html = f.read_text(encoding="utf-8")
    inj = RESUME_INJECT.replace("__FILE__", json.dumps(f.name, ensure_ascii=False))
    i = html.rfind("</body>")
    return html[:i] + inj + html[i:] if i >= 0 else html + inj


def resume_save(p):
    f = _resume_file(p.get("file", ""))
    html = p.get("html")
    if not f:
        return {"ok": False, "error": "没有这份简历"}
    if not isinstance(html, str) or not html.lstrip().lower().startswith("<!doctype html") or "data-tdt" in html:
        return {"ok": False, "error": "内容不完整，没保存"}
    with LOCK:
        RESUME_HIST.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%m%d_%H%M%S")
        (RESUME_HIST / f"{f.stem}_{ts}.html").write_bytes(f.read_bytes())
        tmp = f.with_suffix(".tmp")
        tmp.write_text(html, encoding="utf-8")
        tmp.replace(f)
    return {"ok": True, "at": datetime.now().strftime("%H:%M")}


if __name__ == "__main__":
    threading.Thread(target=backup_loop, daemon=True).start()
    host = "0.0.0.0" if CONFIG.get("lan") else "127.0.0.1"
    print(f"投递台已启动：http://127.0.0.1:{PORT}  工作区：{LOG_DIR}" + ("（已开放同一 Wi-Fi 下凭口令访问）" if CONFIG.get("lan") else ""))
    ThreadingHTTPServer((host, PORT), H).serve_forever()
