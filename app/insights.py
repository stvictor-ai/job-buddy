"""投递台的深入分析：把每条投递标上结果，按天、按周、按岗位特征统计，
再用这些统计给还没投的库存估一个“机会分”。server.py 的 build_data 会调用 build_insights。

口径：
- 已读：聊天列表见过“已读”，或对方有过任何动静。
- 有回应：对方发过人话（不含系统提示），或会话里出现过简历往来。
- 想聊/要简历（正向）：对方要简历、说可以聊、同意接收简历、约电话/面试。之后又回绝的仍算一次正向，同时记回绝。
- 回绝：对方明确说不合适（含 Boss 的模板回绝）。
- 统计比率时只用发出满 24 小时的投递，刚发的还没人看，会把比率拉低。
"""
import math
import re
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta

import jdprofile as PF

REJECT_X = re.compile(r"不合适|不太合适|不够匹配|不完全匹配|不完全吻合|不完全符合|不太适合|达不到|不匹配|暂不考虑|已招到|已经招到|不符合|没有合适|暂时与该职位|祝您在BOSS直聘找到")
RESUME_X = re.compile(r"附件简历.{0,16}已发送|对方已同意|想要.{0,8}简历|索要.{0,6}简历|发.{0,6}(份|一下)?.{0,4}简历|简历.{0,6}(发|看一?下|方便)|方便.{0,6}简历|简历推荐上去")
POSITIVE_X = re.compile(r"方便.{0,6}(聊|沟通|电话)|约个时间|聊一聊|可以聊|什么时候.{0,6}(方便|有空)|加.{0,4}微信|电话.{0,6}(沟通|聊)|面试|请您回答以下问题")
POLITE_X = re.compile(r"收到.{0,12}(有合适|会.{0,6}联系)|有合适的.{0,8}联系|简历已收到|会再.{0,4}联系|如果有推进|^好的$|^收到")
SYSTEM_X = re.compile(r"^您正在与Boss|^你正在与")

MIN_N = 10          # 分组至少这么多条才下结论
PRIOR_READ = 10.0   # 向总体比率收缩的强度（相当于多少条“平均样本”）
PRIOR_POS = 16.0

# 进打分的只留回测里站得住的几项（特征一多，两百多条样本就会被噪音带偏）
SCORE_DIMS = [("activity", "联系人活跃度"), ("size", "公司规模"), ("stage", "融资阶段"), ("cat", "岗位类型"),
              ("senior", "岗位名带高级/专家"), ("hh", "猎头岗")]
JOB_DIMS = [("lo", "薪资下限"), ("hi", "薪资上限"), ("city", "城市"), ("exp", "经验要求"), ("degree", "学历要求"),
            ("poster", "发布人"), ("fresh", "岗位新旧"), ("focus", "自定义关键词"), ("remote", "远程/居家")]
EXTRA_DIMS = [("tpl", "招呼语模板"), ("slot", "发送时段"), ("weekday", "星期")]
DAMP = 0.7


def _job_cat(title):
    return PF.job_cat(title)


def parse_salary(s):
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*K", s or "", re.I)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def exp_of(job, tags=()):
    s = " ".join([str(job.get("experience") or "")] + [str(t) for t in tags])
    m = re.search(r"经验不限|在校/应届|应届|1年以内|10年以上|\d+-\d+年", s)
    if not m:
        return "未知"
    v = m.group(0)
    return {"应届": "在校/应届", "1年以内": "1-3年"}.get(v, v)


def degree_of(job, tags=()):
    s = " ".join([str(job.get("degree") or ""), str(job.get("experience") or "")] + [str(t) for t in tags])
    m = re.search(r"学历不限|博士|硕士|本科|大专|高中|中专", s)
    if not m:
        return "未知"
    v = m.group(0)
    return {"博士": "硕士及以上", "硕士": "硕士及以上", "高中": "大专及以下", "中专": "大专及以下", "大专": "大专及以下"}.get(v, v)


def company_meta(info):
    s = info or ""
    size = "未知"
    m = re.search(r"(\d+)-(\d+)人|(\d+)人以上", s)
    if m:
        lo = int(m.group(1) or m.group(3))
        size = "100 人以下" if lo < 100 else "100-499 人" if lo < 500 else "500-999 人" if lo < 1000 else "1000-9999 人" if lo < 10000 else "1 万人以上"
    stage = "未知"
    m = re.search(r"已上市|不需要融资|未融资|天使轮|A轮|B轮|C轮|D轮及以上|D轮", s)
    if m:
        v = m.group(0)
        stage = "已上市" if v == "已上市" else "未融资/不需要融资" if v in ("不需要融资", "未融资") else "天使-A 轮" if v in ("天使轮", "A轮") else "B 轮及以后"
    return size, stage


def activity_of(boss):
    b = boss or ""
    if re.search(r"刚刚活跃|在线", b):
        return "刚刚活跃/在线"
    if re.search(r"今日活跃|[1-3]日内活跃", b):
        return "今天到 3 天内"
    if re.search(r"活跃", b):
        return "3 天以上没上线"
    return "未知"


def poster_of(boss, hh=False):
    b = boss or ""
    role = b.split("·")[-1] if "·" in b else b
    if hh or "猎头" in b:
        return "猎头"
    if not b.strip():
        return "未知"
    if re.search(r"HR|人事|人力|招聘|HRBP|行政", role, re.I):
        return "HR/招聘"
    if re.search(r"CEO|创始人|总经理|总裁|老板|合伙人|负责人|总监|经理|主管|VP|CTO|COO|架构师|专家", role, re.I):
        return "老板/业务负责人"
    return "其他"


def _why_text(name, v):
    if name == "岗位名带高级/专家":
        return "岗位名不带高级/专家字样" if v == "不带" else "岗位名带高级/专家字样"
    if name == "猎头岗":
        return v
    return f"{name}：{v}"


def _city_name(c):
    """批量读 JD 时城市字段偶尔混进了整段页头文字，只留城市名。"""
    return PF.city_name(c)


def lo_band(lo):
    return PF.lo_band(lo)


def hi_band(hi):
    return PF.hi_band(hi)


def tpl_of(text, title, note=""):
    """发出的招呼语属于哪一组模板：先看备注里的 模板=<id>，没有就按岗位名匹配 profile.json 的 greetings。"""
    return PF.tpl_of(text, title, note)


def slot_of(sent):
    m = re.search(r"(\d{1,2}):(\d{2})$", sent or "")
    if not m:
        return "未知"
    h = int(m.group(1))
    return "上午 9-12 点" if h < 12 else "午间 12-14 点" if h < 14 else "14-15 点" if h < 15 else "15-16 点" if h < 16 else "16-17 点" if h < 17 else "17 点以后"


_REMOTE_NO = re.compile(r"不接受居家办公|不接受远程|远程(运维|面试|支持|技术|升级|交付|沟通|定位|成交|大厦|协助|指导|演示|主导|或现场)|(现场|驻场)\\s*[/或、]\\s*远程|居家(安全|日用|养老|场景)", re.I)
_REMOTE_FULL = re.compile(r"全职远程|完全远程|全远程|纯远程|fully\\s*remote|100%\\s*remote|线上居家办公|不限城市|全国可合作|远程办公|居家办公|在家办公|remote\\s*(work|first|only)", re.I)
_REMOTE_PART = re.compile(r"可远程|远程（可选）|远程\\(可选\\)|/\\s*远程|混合办公|可居家|每周[^。；\\n]{0,8}(居家|远程)|(居家|远程)[^。；\\n]{0,6}天|后[面期]?(居家|远程)|融入团队后远程|hybrid", re.I)


def remote_of(title, job):
    """12-01 新增：用户把远程/居家列为重点方向。返回 全远程 / 部分居家 / 不是。"""
    text = (title or "") + " " + (job.get("jd") or "")
    clean = _REMOTE_NO.sub(" ", text)
    if _REMOTE_FULL.search(clean):
        return "全远程"
    if _REMOTE_PART.search(clean):
        return "部分居家/可远程"
    return "不是"


def features(title, salary, city, job, tags=(), hh=False):
    sal = parse_salary(salary)
    size, stage = company_meta(job.get("companyInfo"))
    boss = job.get("boss") or ""
    hh = bool(hh) or str(job.get("headhunter")) == "True" or "猎头" in boss or "猎头" in (job.get("company") or "")
    tag = job.get("tag")
    c = city or ""
    return {
        "cat": _job_cat(title),
        "lo": lo_band(sal[0] if sal else None),
        "hi": hi_band(sal[1] if sal else None),
        "city": PF.city_of(c),
        "exp": exp_of(job, tags),
        "degree": degree_of(job, tags),
        "activity": activity_of(boss),
        "poster": poster_of(boss, hh),
        "size": size,
        "stage": stage,
        "fresh": "未知" if tag is None else ("新发布" if "最新" in tag else "发布有一阵了"),
        "focus": PF.focus_of(title) or "未设置",
        "senior": "带高级/资深/专家/负责人" if PF.senior(title) else "不带",
        "hh": "猎头岗" if hh else "企业直招",
        "remote": remote_of(title, job),
    }


# ---------- 给每条投递标结果 ----------

def chat_signals(chats, history):
    """每个会话在历次同步里出现过的对方消息（聊天列表只显示最后一条，所以要翻历史）。"""
    sig = defaultdict(lambda: {"theirs": [], "mine": []})
    for snap in list(history or []) + [chats or {}]:
        for c in snap.get("items", []):
            k = c.get("key")
            last = (c.get("last") or "").strip()
            if not k or not last or SYSTEM_X.search(last):
                continue
            s = sig[k]
            if c.get("status") == "":
                if last[:60] not in [t[:60] for t in s["theirs"]]:
                    s["theirs"].append(last)
            elif last[:40] not in s["mine"]:
                s["mine"].append(last[:40])
    return sig


def label(app, st, sig):
    x = app.get("x") or {}
    texts = []
    for k in ("replyText", "latestTheirs"):
        if st.get(k):
            texts.append(st[k])
    if st.get("lastStatus") == "" and st.get("lastText"):
        texts.append(st["lastText"])
    s = sig.get(st.get("chatKey")) or {}
    texts += s.get("theirs", [])
    if x.get("manual") and x.get("replyText"):
        texts.append(x["replyText"])
    texts = [t for t in OrderedDict.fromkeys(texts) if t and not SYSTEM_X.search(t)]
    rejected = any(REJECT_X.search(t) for t in texts) or x.get("replyClass") == "婉拒" or x.get("stage") == "没成"
    resume = any(RESUME_X.search(t) and not REJECT_X.search(t) for t in texts) or bool(x.get("gotResume"))
    positive = resume or any(POSITIVE_X.search(t) and not REJECT_X.search(t) for t in texts) or bool(x.get("gotInterview")) \
        or (bool(x.get("manual")) and x.get("replyClass") == "正向")
    # 最后一条是我发的、又不是招呼语：说明后面有过来回
    greet = re.sub(r"\s", "", app.get("招呼语") or "")[:14]
    mine_later = any(greet and re.sub(r"\s", "", m)[:14] != greet for m in s.get("mine", []))
    replied = bool(texts) or bool(x.get("replied")) or mine_later
    read = replied or bool(x.get("read"))
    if x.get("stage") and x.get("stage") != "没成":
        outcome = x["stage"]
    elif rejected:
        outcome = "回绝"
    elif positive:
        outcome = "想聊/要简历"
    elif replied:
        outcome = "客套/其他回复"
    elif read:
        outcome = "已读未回"
    elif x.get("synced"):
        outcome = "未读"
    else:
        outcome = "未同步"
    return {"read": read, "replied": replied, "positive": positive, "resume": resume, "rejected": rejected,
            "outcome": outcome, "theirs": texts[:4]}


# ---------- 统计 ----------

def _agg(items):
    n = len(items)
    mat = [i for i in items if i["mature"]]
    return {"n": n, "nMature": len(mat), "read": sum(i["read"] for i in items), "readMature": sum(i["read"] for i in mat),
            "replied": sum(i["replied"] for i in items), "positive": sum(i["positive"] for i in items),
            "resume": sum(i["resume"] for i in items), "rejected": sum(i["rejected"] for i in items)}


def _logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sig(z):
    return 1 / (1 + math.exp(-z))


def _week_key(date):
    d = datetime.strptime(date, "%Y-%m-%d")
    mon = d - timedelta(days=d.weekday())
    return mon.strftime("%Y-%m-%d")


class Model:
    """每个特征取值一个收缩后的比率，叠加成已读概率和“已读后想聊”的概率。"""

    def __init__(self, rows):
        self.rows = [r for r in rows if r["mature"]]
        self.n = len(self.rows)
        self.p_read = (sum(r["read"] for r in self.rows) / self.n) if self.n else 0.5
        rd = [r for r in self.rows if r["read"]]
        self.n_read = len(rd)
        self.p_pos = (sum(r["positive"] for r in rd) / len(rd)) if rd else 0.1
        self.tab = defaultdict(lambda: [0, 0, 0, 0])  # (dim, value) -> [n, read, nRead, pos]
        for r in self.rows:
            for dim, _ in SCORE_DIMS:
                t = self.tab[(dim, r["f"][dim])]
                t[0] += 1
                t[1] += r["read"]
                t[2] += r["read"]
                t[3] += r["read"] and r["positive"]

    def predict(self, f, own=None):
        zr, zp = _logit(self.p_read), _logit(self.p_pos)
        why = []
        for dim, name in SCORE_DIMS:
            v = f.get(dim)
            if v in (None, "未知"):
                continue
            n, k, nr, kp = self.tab.get((dim, v), [0, 0, 0, 0])
            if own is not None and own["f"].get(dim) == v:  # 回测时去掉自己
                n, k = n - 1, k - own["read"]
                nr, kp = nr - own["read"], kp - (own["read"] and own["positive"])
            if n <= 0:
                continue
            dr = _logit((k + PRIOR_READ * self.p_read) / (n + PRIOR_READ)) - _logit(self.p_read)
            dp = _logit((kp + PRIOR_POS * self.p_pos) / (nr + PRIOR_POS)) - _logit(self.p_pos) if nr > 0 else 0.0
            zr += DAMP * dr
            zp += DAMP * dp
            why.append((dr + dp, name, v, n))
        pr, pp = _sig(zr), _sig(zp)
        why.sort(key=lambda w: -abs(w[0]))
        return pr, pp, pr * pp, why


def build_insights(apps, status, chats, history, pool, card_list, now=None):
    now = now or datetime.now()
    sig = chat_signals(chats, history)
    rows = []
    for a in apps:
        x = a.get("x") or {}
        st = status.get(x.get("id") or "", {})
        job = {"experience": a.get("_exp") or "", "degree": a.get("_degree") or "", "companyInfo": a.get("_companyInfo") or "",
               "boss": a.get("_boss") or st.get("hr") or "", "tag": a.get("_tag"), "headhunter": a.get("_hh"), "company": a.get("公司", "")}
        note = a.get("备注", "")
        f = features(a.get("岗位", ""), a.get("薪资", ""), a.get("城市", ""), job, hh=("猎头" in (a.get("公司", "") + note)))
        if f["activity"] == "未知":
            f["activity"] = activity_of(note)
        if f["poster"] == "未知" and st.get("hrTitle"):
            f["poster"] = poster_of("x · " + st["hrTitle"])
        lab = label(a, st, sig)
        sent = x.get("sentAt") or ""
        date = a.get("日期", "")
        f["tpl"] = tpl_of(a.get("招呼语", ""), a.get("岗位", ""), a.get("备注", ""))
        f["slot"] = slot_of(sent)
        try:
            f["weekday"] = "周" + "一二三四五六日"[datetime.strptime(date, "%Y-%m-%d").weekday()]
        except Exception:
            f["weekday"] = "未知"
        sal = parse_salary(a.get("薪资", ""))
        rows.append({**lab, "f": f, "mature": bool(x.get("mature")), "date": date, "sent": sent, "id": x.get("id"),
                     "company": a.get("公司", ""), "title": a.get("岗位", ""), "salary": a.get("薪资", ""), "city": a.get("城市", ""),
                     "lo": sal[0] if sal else None, "hi": sal[1] if sal else None, "url": a.get("jobUrl", "")})

    model = Model(rows)

    # 每条投递自己的预估分（去掉自己再估，等于回测）
    for r in rows:
        pr, pp, p, why = model.predict(r["f"], own=r if r["mature"] else None)
        r["pRead"], r["pPos"], r["p"] = pr, pp, p

    # 回测：按预估分三等分，看实际结果有没有跟着走
    mat = sorted([r for r in rows if r["mature"]], key=lambda r: -r["p"])
    back = []
    if len(mat) >= 30:
        k = len(mat) // 3
        for name, part in (("预估高的三分之一", mat[:k]), ("中间三分之一", mat[k:2 * k]), ("预估低的三分之一", mat[2 * k:])):
            back.append({"name": name, **_agg(part)})

    total = _agg(rows)
    funnel = [{"k": "发出", "v": total["n"]}, {"k": "已读", "v": total["read"]}, {"k": "有回应", "v": total["replied"]},
              {"k": "想聊/要简历", "v": total["positive"]}, {"k": "回绝", "v": total["rejected"]}]

    # 按天
    by_date = defaultdict(list)
    for r in rows:
        by_date[r["date"]].append(r)
    daily = []
    for date in sorted(by_date):
        it = by_date[date]
        hours = defaultdict(int)
        for r in it:
            m = re.search(r"(\d{1,2}):\d{2}$", r["sent"])
            if m:
                hours[int(m.group(1))] += 1
        los = [r["lo"] for r in it if r["lo"] is not None]
        his = [r["hi"] for r in it if r["hi"] is not None]
        times = sorted(r["sent"][-5:] for r in it if r["sent"])
        d = {"date": date, **_agg(it), "weekday": it[0]["f"]["weekday"], "mature": all(r["mature"] for r in it),
             "byCat": {c: _agg([r for r in it if r["f"]["cat"] == c]) for c in PF.cat_order() if any(r["f"]["cat"] == c for r in it)},
             "byTpl": {t: _agg([r for r in it if r["f"]["tpl"] == t]) for t in sorted({r["f"]["tpl"] for r in it})},
             "byLo": {b: _agg([r for r in it if r["f"]["lo"] == b]) for b in PF.lo_labels() if any(r["f"]["lo"] == b for r in it)},
             "byCity": {c: _agg([r for r in it if r["f"]["city"] == c]) for c in sorted({r["f"]["city"] for r in it})},
             "hours": [{"h": h, "n": hours[h]} for h in range(9, 20)],
             "avgLo": round(sum(los) / len(los), 1) if los else None, "avgHi": round(sum(his) / len(his), 1) if his else None,
             "sprint": sum(1 for r in it if (r["lo"] or 0) >= PF.P["salary"]["stretchLoMin"]), "hh": sum(1 for r in it if r["f"]["hh"] == "猎头岗"),
             "first": times[0] if times else "", "last": times[-1] if times else "",
             "avgP": round(sum(r["p"] for r in it) / len(it) * 100, 1),
             "leads": [{"company": r["company"], "title": r["title"], "salary": r["salary"], "outcome": r["outcome"], "text": (r["theirs"] or [""])[0][:80]} for r in it if r["positive"] or r["rejected"]]}
        daily.append(d)

    # 按周
    by_week = defaultdict(list)
    for r in rows:
        if r["date"]:
            by_week[_week_key(r["date"])].append(r)
    weekly = []
    for wk in sorted(by_week):
        it = by_week[wk]
        days = sorted({r["date"] for r in it})
        los = [r["lo"] for r in it if r["lo"] is not None]
        w = {"week": wk, "label": f"{days[0][5:]} 到 {days[-1][5:]}", "days": len(days), **_agg(it),
             "perDay": round(len(it) / len(days), 1),
             "byCat": {c: _agg([r for r in it if r["f"]["cat"] == c]) for c in PF.cat_order() if any(r["f"]["cat"] == c for r in it)},
             "byTpl": {t: _agg([r for r in it if r["f"]["tpl"] == t]) for t in sorted({r["f"]["tpl"] for r in it})},
             "byLo": {b: _agg([r for r in it if r["f"]["lo"] == b]) for b in PF.lo_labels() if any(r["f"]["lo"] == b for r in it)},
             "byCity": {c: _agg([r for r in it if r["f"]["city"] == c]) for c in sorted({r["f"]["city"] for r in it})},
             "avgLo": round(sum(los) / len(los), 1) if los else None,
             "sprint": sum(1 for r in it if (r["lo"] or 0) >= PF.P["salary"]["stretchLoMin"]), "hh": sum(1 for r in it if r["f"]["hh"] == "猎头岗"),
             "leads": [{"date": r["date"], "company": r["company"], "title": r["title"], "salary": r["salary"], "outcome": r["outcome"]} for r in it if r["positive"]]}
        weekly.append(w)

    # 按特征
    dims = []
    for dim, name in SCORE_DIMS + JOB_DIMS + EXTRA_DIMS:
        if dim == "focus":
            if not PF.P["focus"].get("pattern"):
                continue
            name = "岗位名带" + (PF.P["focus"].get("label") or "关键词")
        groups = defaultdict(list)
        for r in rows:
            groups[r["f"].get(dim, "未知")].append(r)
        out = []
        for v, it in groups.items():
            a = _agg(it)
            nm = a["nMature"]
            rd = [r for r in it if r["mature"] and r["read"]]
            pos_m = sum(r["positive"] for r in it if r["mature"])
            a.update({"value": v, "posMature": pos_m,
                      "readRate": round(a["readMature"] / nm * 100, 1) if nm else None,
                      "posRate": round(pos_m / nm * 100, 1) if nm else None,
                      "posOfRead": round(sum(r["positive"] for r in rd) / len(rd) * 100, 1) if rd else None,
                      "readAdj": round((a["readMature"] + PRIOR_READ * model.p_read) / (nm + PRIOR_READ) * 100, 1),
                      "posAdj": round((pos_m + PRIOR_POS * model.p_read * model.p_pos) / (nm + PRIOR_POS) * 100, 1),
                      "thin": nm < MIN_N})
            out.append(a)
        out.sort(key=lambda a: -a["n"])
        dims.append({"dim": dim, "name": name, "scored": dim in dict(SCORE_DIMS), "job": dim in dict(SCORE_DIMS + JOB_DIMS), "rows": out})

    # 岗位类型 × 薪资下限
    bands = PF.lo_labels()
    matrix = {"rows": [], "cols": bands}
    for c in PF.cat_order():
        cells = []
        for b in bands:
            it = [r for r in rows if r["f"]["cat"] == c and r["f"]["lo"] == b]
            cells.append(_agg(it))
        if sum(x["n"] for x in cells):
            matrix["rows"].append({"cat": c, "cells": cells})

    # 自动结论
    base_read = model.p_read * 100
    base_pos = (sum(r["positive"] for r in model.rows) / model.n * 100) if model.n else 0
    good, bad = [], []
    for d in dims:
        if not d["job"]:
            continue
        for a in d["rows"]:
            if a["thin"] or a["value"] == "未知":
                continue
            lift = (a["readAdj"] - base_read) + 4 * (a["posAdj"] - base_pos)
            item = {"dim": d["name"], "value": a["value"], "n": a["nMature"], "readRate": a["readRate"], "posRate": a["posRate"], "pos": a["posMature"], "lift": round(lift, 1)}
            (good if lift > 0 else bad).append(item)
    good.sort(key=lambda i: -i["lift"])
    bad.sort(key=lambda i: i["lift"])

    # 给库存打分
    rank = []
    seen = set()
    for src, read in ((pool, True), (card_list, False)):
        for j in src:
            jid = j.get("id")
            if not jid or jid in seen or j.get("verdict") == "bad":
                continue
            title = j.get("title", "")
            if PF.is_noise(title):
                continue
            sal = parse_salary(j.get("salary", ""))
            if not sal or sal[1] < (PF.P["salary"].get("stockMinHiK") or 0) or "天" in (j.get("salary") or "") or "时" in (j.get("salary") or ""):
                continue
            if "职位已关闭" in str(j.get("experience") or ""):
                continue
            seen.add(jid)
            f = features(title, j.get("salary", ""), j.get("city", ""), j, tags=j.get("tags") or ())
            if f["cat"] in PF.P["rankSkipCategories"]:
                continue
            pr, pp, p, why = model.predict(f)
            rank.append({"id": jid, "company": j.get("company", ""), "title": title, "salary": j.get("salary", ""),
                         "city": _city_name(j.get("city", "")), "area": j.get("area") or j.get("address", ""), "url": j.get("url", ""),
                         "seenAt": (j.get("seenAt") or "")[:10], "readJD": read, "cat": f["cat"], "lo": sal[0], "hi": sal[1],
                         "pRead": round(pr * 100), "pPos": round(pp * 100), "p": round(p * 100, 1),
                         "known": sum(1 for d, _ in SCORE_DIMS if f.get(d) not in (None, "未知")),
                         "up": [_why_text(n, v) for w, n, v, cnt in why if w > 0.08][:3],
                         "down": [_why_text(n, v) for w, n, v, cnt in why if w < -0.08][:3],
                         "flags": [fl[1] for fl in j.get("flags", [])][:3]})
    rank.sort(key=lambda r: (-r["p"], -r["hi"]))
    ps = sorted(r["p"] for r in rank)
    for r in rank:
        r["score"] = round(sum(1 for v in ps if v <= r["p"]) / len(ps) * 100) if ps else 0
    stock_by_cat = defaultdict(lambda: {"n": 0, "sumP": 0.0})
    for r in rank:
        s = stock_by_cat[r["cat"]]
        s["n"] += 1
        s["sumP"] += r["p"]

    return {
        "base": {"n": model.n, "read": round(base_read, 1), "pos": round(base_pos, 1), "posOfRead": round(model.p_pos * 100, 1), "nRead": model.n_read,
                 "positives": sum(r["positive"] for r in rows), "minN": MIN_N},
        "total": total, "funnel": funnel, "daily": daily, "weekly": weekly, "dims": dims, "matrix": matrix,
        "good": good[:8], "bad": bad[:8], "backtest": back,
        "rank": rank[:400], "rankTotal": len(rank),
        "stockByCat": [{"cat": c, "n": stock_by_cat[c]["n"], "avgP": round(stock_by_cat[c]["sumP"] / stock_by_cat[c]["n"], 1)} for c in PF.cat_order() if stock_by_cat[c]["n"]],
        "labels": {r["id"]: {"outcome": r["outcome"], "positive": r["positive"], "rejected": r["rejected"], "replied": r["replied"], "read": r["read"],
                             "p": round(r["p"] * 100, 1), "cat": r["f"]["cat"], "tpl": r["f"]["tpl"], "theirs": r["theirs"]} for r in rows},
    }
