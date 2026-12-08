"""求职者画像：所有"因人而异"的规则都在工作区的 profile.json 里，代码只读这里。

工作区目录（投递记录、数据、简历都放这里）按顺序取：
  1. 环境变量 JOBBUDDY_HOME
  2. ~/JobBuddy
换人用 = 换一个工作区 + 换一份 profile.json，代码不用改。
"""
import json
import os
import re
from pathlib import Path

HOME = Path(os.environ.get("JOBBUDDY_HOME") or "~/JobBuddy").expanduser().resolve()
PROFILE_FILE = HOME / "profile.json"

DEFAULTS = {
    "name": "",
    "title": "投递台",
    "platform": "Boss 直聘",
    "port": 8799,
    "dailyTarget": 20,                 # 每天打招呼的目标个数
    "workdaysOnly": True,              # true = 周六周日不投
    "cities": [],                      # 页面筛选和"城市"维度用，按顺序匹配；没匹配上的算"其他/远程"
    "salary": {
        "floorK": 0,                   # 薪资上限低于它的岗位按规则跳过（0 = 不限）
        "stockMinHiK": 0,              # 进"库存/机会分"的最低薪资上限
        "main": {"loMin": 0, "loMax": 999, "hiMin": 0},   # 主力档
        "stretchLoMin": 999,           # 冲刺档：薪资下限 ≥ 这个
        "loBands": [15, 20, 25, 30],   # 薪资下限分组的切点（K）
        "hiBands": [25, 35, 50],       # 薪资上限分组的切点（K）
    },
    "categories": [],                  # [{"name": "外贸业务", "pattern": "外贸|海外销售"}]，按顺序匹配，都不中算"其他"
    "rankSkipCategories": ["其他"],    # 这些类型不进机会分排序
    "noisePattern": "实习|校招|应届",   # 岗位名命中就不进库存（不是用户要找的）
    "skip": [],                        # [{"pattern", "in": "title|jd|title+jd|company|address|experience|degree", "reason"}] 命中 = 跳过
    "warn": [],                        # 同上，命中 = 留意
    "seniorPattern": "高级|资深|专家|负责人|总监|首席|Leader|Head",
    "focus": {"label": "", "pattern": ""},   # 一个自定义维度，比如"岗位名带英语字样"
    "greetings": [],                   # 招呼语模板分组，见 references/配置说明.md
    "resume": {"glob": "*.html", "labels": {}},
    "assistant": "助手",
}


def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load():
    try:
        user = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        user = {}
    return _merge(DEFAULTS, user)


P = load()


def reload():
    global P
    P = load()
    _cache.clear()
    return P


_cache = {}


def rx(pattern):
    if not pattern:
        return None
    if pattern not in _cache:
        _cache[pattern] = re.compile(pattern, re.I)
    return _cache[pattern]


# ---------- 岗位分类 ----------

def cat_order():
    names = [c["name"] for c in P["categories"]]
    return names + (["其他"] if "其他" not in names else [])


def job_cat(title):
    t = title or ""
    for c in P["categories"]:
        r = rx(c.get("pattern"))
        if r and r.search(t):
            return c["name"]
    return "其他"


def is_noise(title):
    r = rx(P["noisePattern"])
    return bool(r and r.search(title or ""))


# ---------- 薪资分组 ----------

def _bands(cuts, unit="K"):
    labels = []
    prev = None
    for c in cuts:
        labels.append(f"{c}{unit} 以下" if prev is None else f"{prev}-{c - 1}{unit}")
        prev = c
    labels.append(f"{prev}{unit} 以上" if prev is not None else "全部")
    return labels


def lo_labels():
    return _bands(P["salary"]["loBands"])


def hi_labels():
    return _bands(P["salary"]["hiBands"])


def _band(v, cuts):
    if v is None:
        return "未知"
    labels = _bands(cuts)
    for i, c in enumerate(cuts):
        if v < c:
            return labels[i]
    return labels[-1]


def lo_band(lo):
    return _band(lo, P["salary"]["loBands"])


def hi_band(hi):
    return _band(hi, P["salary"]["hiBands"])


def stock_band(lo, hi):
    m = P["salary"]["main"]
    if m["loMin"] <= lo <= m["loMax"] and hi >= m["hiMin"]:
        return "主力"
    if lo >= P["salary"]["stretchLoMin"]:
        return "冲刺"
    return "其他"


# ---------- 城市、自定义维度 ----------

def city_of(c):
    c = c or ""
    for name in P["cities"]:
        if name in c:
            return name
    return "其他/远程" if c else "未知"


def city_name(c):
    c = c or ""
    names = list(P["cities"]) + ["北京", "上海", "广州", "深圳", "杭州", "南京", "苏州", "宁波", "成都", "武汉", "厦门", "青岛", "天津", "重庆", "西安", "义乌", "东莞", "佛山", "远程"]
    for n in names:
        if n in c:
            return n
    return c[:6]


def focus_of(title):
    f = P["focus"]
    r = rx(f.get("pattern"))
    if not r:
        return None
    return f"带{f.get('label') or '关键词'}" if r.search(title or "") else "不带"


def senior(title):
    r = rx(P["seniorPattern"])
    return bool(r and r.search(title or ""))


# ---------- 规则筛查 ----------

def _field(job, where):
    parts = {"title": job.get("title", ""), "jd": job.get("jd", ""), "company": job.get("company", ""),
             "address": job.get("address", ""), "experience": job.get("experience", ""), "degree": job.get("degree", "")}
    return " ".join(parts.get(w, "") for w in (where or "title+jd").split("+"))


def custom_flags(job):
    out = []
    for level, key in (("bad", "skip"), ("warn", "warn")):
        for rule in P[key]:
            r = rx(rule.get("pattern"))
            if r and r.search(_field(job, rule.get("in"))):
                out.append((level, rule.get("reason") or rule.get("pattern")))
    return out


# ---------- 招呼语模板 ----------
# greetings: [{"key","title","rule","match","versions":[{"id","head","label","note"}]}]
# match 为空的那组是兜底。投递记录的备注里写 "模板=<id>"，统计时按 id 归组。

def greeting_versions():
    out = []
    for g in P["greetings"]:
        vs = g.get("versions") or []
        for v in vs:
            val = g["title"] + (f" · {v.get('label')}" if len(vs) > 1 and v.get("label") else "")
            out.append({**v, "group": g["title"], "value": val})
    return out


def template_for_title(title):
    """按岗位名选一组模板，返回这组的第一个版本。"""
    fallback = None
    for g in P["greetings"]:
        if not g.get("versions"):
            continue
        r = rx(g.get("match"))
        if r is None:
            fallback = fallback or g
            continue
        if r.search(title or ""):
            return g["versions"][0]
    return fallback["versions"][0] if fallback else None


def tpl_of(text, title, note=""):
    m = re.search(r"模板[=＝:：]\s*([^\s；;，,]+)", note or "")
    vs = greeting_versions()
    if m:
        v = next((x for x in vs if x.get("id") == m.group(1)), None)
        if v:
            return v["value"]
    if not vs:
        return "未分组"
    v = template_for_title(title)
    return next((x["value"] for x in vs if v and x.get("id") == v.get("id")), "未分组")


def public():
    """给页面用的那部分（不含文件路径之类）。"""
    return {"name": P["name"], "title": P["title"], "dailyTarget": P["dailyTarget"], "platform": P["platform"], "cities": P["cities"],
            "salary": P["salary"], "cats": cat_order(), "loLabels": lo_labels(), "hiLabels": hi_labels(),
            "focus": P["focus"], "greetings": P["greetings"], "greetingValues": {v["head"]: v["value"] for v in greeting_versions() if v.get("head")},
            "assistant": P["assistant"]}
