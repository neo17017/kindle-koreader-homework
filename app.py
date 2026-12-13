#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kindle-todo —— 可点击的作业看板。

Kindle 与手机用浏览器访问同一个地址，读写同一份 JSON 状态：
    /k/<日期>   Kindle 看板（整行大按钮，点一下打勾）
    /m/<日期>   手机版（看进度 + 进入编辑）
    /edit/<日期> 录入当天作业
    /t/<日期>/<序号>  切换完成状态

只依赖标准库。没有 JS、没有 Cookie、没有登录，日期写在 URL 里，
因为 PW2 的浏览器对这三样都不可靠。
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import html
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

WEEKDAYS = "一二三四五六日"
LOCK = threading.Lock()
DATA_DIR = Path("data")
LOG_MAX = 200 * 1024   # 访问日志超过这个大小就轮换一次

# 固定按北京时间算日期，不依赖系统时区。
# 放到 NAS 容器里跑时，容器默认是 UTC，又常常没装 tzdata：
# 用 date.today() 会在凌晨 0–8 点算成"昨天"，孩子查到的就是前一天的作业。
CST = dt.timezone(dt.timedelta(hours=8), "CST")
_BOOT_TS = time.time()      # 本进程启动时刻；重载一次就变一次，用来判断热重载到底有没有发生


def now_cst() -> dt.datetime:
    return dt.datetime.now(CST)


# ---------------------------------------------------------------- 状态存取

def today_str() -> str:
    return now_cst().date().isoformat()


def norm_day(day: str) -> str:
    """空/今天 -> 今天；明天 -> 明天。支持中文，方便直接收藏一个固定网址。"""
    if day in ("", "today", "今天"):
        return today_str()
    if day in ("tomorrow", "明天", "明"):
        t = dt.date.fromisoformat(today_str()) + dt.timedelta(days=1)
        return t.isoformat()
    return day


def state_path(day: str) -> Path:
    return DATA_DIR / f"{day}.json"


def load_state(day: str) -> dict:
    p = state_path(day)
    if p.exists():
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
            st.setdefault("items", [])
            st.setdefault("notes", [])
            _upgrade_state(day, st)
            return st
        except Exception:
            pass
    return {"date": day, "items": [], "notes": [], "updated": ""}


def _upgrade_state(day: str, st: dict) -> None:
    """把老数据里被当成「作业」的抬头行（10.30语）就地改成科目分组。

    这些文件是功能上线前存的，那时抬头还不认识，于是「10.30语」被存成了
    一条带勾选框的作业，孩子会以为要打勾。这里在第一次读到时就地修好，
    只写一次盘，之后 hdr 已经在数据里，不会再进来。
    """
    items = st.get("items") or []
    if not items:
        return
    out, cur, changed = [], None, False
    for it in items:
        if not it.get("hdr") and not it.get("subject"):
            h = parse_header(str(it.get("text", "")).strip())
            if h:
                cur = h          # 这一行是抬头，不再算作业
                changed = True
                continue
        if cur and it.get("hdr") != cur[0]:
            it["hdr"], it["subject"], it["sdate"] = cur
            changed = True
        out.append(it)
    if not changed:
        return
    for i, it in enumerate(out):
        it["id"] = i             # 去掉抬头行后序号会变，必须重排，否则勾错条目
    st["items"] = out
    if not state_path(day).exists():
        return
    try:                         # 只修内容，不动 updated，避免显示成「刚更新过」
        p = state_path(day)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def save_state(day: str, st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    st.pop("routine_added", None)   # 只是给页面看的临时标记，别写进文件
    st["date"] = day
    st["updated"] = now_cst().strftime("%m-%d %H:%M")
    p = state_path(day)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)          # 原子替换，另一边不会读到半截文件


# ---------------------------------------------------------------- 新的一天先看前一天的
#
# 实际情况是：家长常常晚上才录第二天的作业，孩子 16:30 回家时当天还是空的，
# Kindle 上就四个大字「今天没有作业」，看着像坏了。
# 所以当天没有自己的数据时，先显示最近一个有内容的前一天，并标出来源。
#
# 这里刻意**不落盘**：只是「借来看」。等真的勾了一下或者保存了一次，
# 才把这批条目复制成当天自己的数据（见 /t 和 /tg 的处理）。
# 否则光是打开页面就会凭空生出一天的文件，日历上天天亮着，反而看不出
# 哪天是真录过的。
def prev_state(day: str, look_back: int = 7) -> tuple[dict, str] | None:
    """往前找最近一个有内容的日期，返回 (状态, 那天)。"""
    try:
        d = dt.date.fromisoformat(day)
    except Exception:
        return None
    for i in range(1, look_back + 1):
        p = (d - dt.timedelta(days=i)).isoformat()
        if state_path(p).exists():
            st = load_state(p)
            if st.get("items"):
                return st, p
    return None


def _routine_items() -> list[dict]:
    """固定项模板解析出来的一批条目（没设就是空表）。"""
    raw = load_routine()
    if not raw.strip():
        return []
    return parse_body(raw, {"items": []})["items"]


# 固定项在页面上单独成一组，抬头就叫这个。Kindle 插件按 subject 分组画抬头，
# 所以服务端把固定项的 subject 换成这个名字，插件不用改就能画出「固定事项」栏。
ROUTINE_SUBJECT = "固定事项"


def arrange_view(st: dict) -> None:
    """把状态整理成「待办作业 + 固定事项」两段，固定事项永远排在最后。

    为什么不在合并时去重就完事，而要单独成组：固定项（阅读30分钟、跳绳100下）
    常常和当天作业写的是同一件事。以前去重之后固定项就整个消失了，家长以为
    功能坏了。现在规则是——

      · 属于固定项的条目一律归到「固定事项」组，一定看得见；
      · 待办区只留当天真正的作业，同一件事不会在两处各出现一次；
      · 固定项模板里删掉的那条，页面上也跟着消失（不会永远赖在列表里）。

    只改内存里的视图，不落盘：日历灰底和跨天统计仍然只认真实录过的日子。
    """
    r_items = _routine_items()
    rkeys = [k for k in (_soft_key(it.get("text", "")) for it in r_items) if k]

    def in_routine(k: str) -> bool:
        return any(_same_task(k, r) for r in rkeys)

    work, fixed = [], []
    for it in st.get("items") or []:
        k = _soft_key(it.get("text", ""))
        if not k:
            continue
        if it.get("rt") or in_routine(k):
            if not in_routine(k):
                continue            # 固定项模板里已经删掉，别留在页面上
            it["rt"] = True
            it["subject"] = ROUTINE_SUBJECT
            it["sdate"] = ""
            it["hdr"] = ""
            fixed.append(it)
        else:
            work.append(it)

    # 这天在 Kindle 上特意删掉的固定项（skip_routine）不再补回来。
    # 少了这一段，删掉的固定项下一次刷新手一动又从模板里冒出来。
    skip = [k for k in (_soft_key(str(s)) for s in (st.get("skip_routine") or [])) if k]
    have = [_soft_key(it.get("text", "")) for it in fixed]
    for r in r_items:               # 模板里有、当天还没出现的，补进固定事项组
        k = _soft_key(r.get("text", ""))
        if not k or any(_same_task(k, h) for h in have if h):
            continue
        if any(k == s or _same_task(k, s) for s in skip):
            continue
        it = dict(r)
        it["rt"] = True
        it["subject"] = ROUTINE_SUBJECT
        it["sdate"] = ""
        it["hdr"] = ""
        fixed.append(it)
        have.append(k)

    st["items"] = work + fixed
    for i, it in enumerate(st["items"]):
        it["id"] = i

    notes = st.setdefault("notes", [])
    r = parse_body(load_routine(), {"items": []})
    for n in r.get("notes", []):
        if n not in notes:
            notes.append(n)


def state_for_view(day: str) -> tuple[dict, str]:
    """页面要显示的状态，以及它是从哪天顺延来的（没有顺延则为空串）。

    固定项**每一页都叠加**，而且单独成一组（见 arrange_view）：
    不管这天有没有录过作业，只要固定项里写了，打开就该在「固定事项」栏看见。
    叠加只发生在内存里，不落盘，所以日历灰底、跨天统计仍然只认真实录过的日子。
    """
    st = load_state(day)
    if st.get("items") or state_path(day).exists():
        arrange_view(st)
        return st, ""
    got = prev_state(day)
    if not got:
        arrange_view(st)
        return st, ""
    src_st, src = got
    cp = json.loads(json.dumps(src_st))     # 深拷贝，别动到源文件的对象
    cp["date"] = day
    cp["updated"] = ""
    cp.pop("skip_routine", None)            # 新的一天，昨天删掉的不算数
    for it in cp.get("items", []):
        it["done"] = False                  # 新的一天，全部还原成待办
    arrange_view(cp)
    return cp, src


def adopt_state(day: str) -> dict:
    """取天状态；若是顺延来的，先复制成当天自己的文件再返回。"""
    st, src = state_for_view(day)
    if src:
        save_state(day, st)
    return st


def _item_key(t: str) -> str:
    """比较「是不是同一条」时用的归一化文本：去掉行首的 ! 和空白。"""
    return t.lstrip("! ").strip()


# ---------------------------------------------------------------- 每天固定项
#
# 「课外阅读30分钟」「口算卡5分钟」这类天天都有的，不该每天重打一遍。
#
# 固定项单独存 data/routine.txt，不塞进 data/*.json，两个原因：
#   1) 日历靠 *.json 判断哪天录过作业，固定项若存成 json 会让每一天都亮灰底，
#      反而看不出哪天是真录过的；
#   2) 固定项是模板，不是某天的历史，混进某天的文件里以后就改不动了。
#
# 只在那天「还没有自己的内容」时自动带上。已经存过的日子不再补，
# 否则家长特意删掉某天的固定项，第二天打开又冒出来。
_ROUTINE_NAME = "routine.txt"
_NUM_HEAD = re.compile(r"^[!！\s]*(?:[0-9]{1,2}\s*[.、．)）]|[（(][0-9]{1,2}[）)])\s*")
_PUNCT = re.compile(r"[\s:：，,。.、；;！!？?“”\"'‘’（）()【】\[\]《》〈〉<>·…—\-~～]+")


def routine_path() -> Path:
    return DATA_DIR / _ROUTINE_NAME


def load_routine() -> str:
    p = routine_path()
    try:
        return p.read_text(encoding="utf-8") if p.exists() else ""
    except Exception:
        return ""


def save_routine(text: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    body = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    p = routine_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(body + "\n" if body else "", encoding="utf-8")
    os.replace(tmp, p)


def routine_count() -> int:
    raw = load_routine()
    return len(parse_body(raw, {"items": []})["items"]) if raw.strip() else 0


def _soft_key(t: str) -> str:
    """判重专用：去掉行首序号和标点空白，只留「这件事本身」的字。

    编了号的「3.课外阅读30分钟」和固定项「课外阅读30分钟」得算同一条，
    不然顺延过来的稿子末尾会重复一遍固定项。
    """
    return _PUNCT.sub("", _NUM_HEAD.sub("", str(t or "")))


def _same_task(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    # 一条包含另一条也算同一件事（「读课文3遍」vs「语文读课文3遍」）。
    # 太短的不做包含判断，否则「数学」会把「数学口算」吃掉。
    return len(a) >= 4 and len(b) >= 4 and (a in b or b in a)


def _merge_items(st: dict, new_items: list[dict], extra_notes=None) -> int:
    """把一批条目并进状态，返回真正加了几条（已经有的不重复加）。

    add_routine（顺延/空白日叠加）和 push_routine_delta（改完固定项补进今天）
    都要这套判重规则，抽出来免得两处跑偏。
    """
    items = st.setdefault("items", [])
    seen = [_soft_key(it.get("text", "")) for it in items]
    last_hdr = str(items[-1].get("hdr") or "") if items else ""
    added = 0
    for src in new_items:
        k = _soft_key(src.get("text", ""))
        if not k:
            continue
        if any(_same_task(k, s) for s in seen if s):
            continue
        it = dict(src)
        it["id"] = len(items)
        # 固定项的抬头如果正好接着上一组同一科，就不再重复画一次抬头
        if it.get("hdr") and it["hdr"] == last_hdr:
            it["hdr"], it["subject"], it["sdate"] = "", "", ""
        elif it.get("hdr"):
            last_hdr = it["hdr"]
        items.append(it)
        seen.append(k)
        added += 1
    if extra_notes:
        notes = st.setdefault("notes", [])
        for n in extra_notes:
            if n not in notes:
                notes.append(n)
    return added


def add_routine(st: dict) -> int:
    """把固定项并进状态，返回真正加了几条（已经有的不重复加）。

    st["skip_routine"] 里记的是「这天特意删掉的固定项」的归一化文本，
    这些不再加回来——否则家长删掉一条，刷新一下它又出现了。
    """
    raw = load_routine()
    if not raw.strip():
        return 0
    skip = [k for k in (_soft_key(str(s)) for s in (st.get("skip_routine") or [])) if k]
    r = parse_body(raw, {"items": []})
    keep = []
    for it in r["items"]:
        k = _soft_key(it.get("text", ""))
        if k and any(k == s or _same_task(k, s) for s in skip):
            continue
        keep.append(it)
    return _merge_items(st, keep, r.get("notes", []))


def push_routine_delta(old_raw: str, new_raw: str, day: str) -> int:
    """保存固定项之后，把这次**新增**的那几条立刻补进当天已经存好的清单。

    以前只有「那天还没录作业」才会自动带上固定项，于是家长 16:30 前刚录完
    今天的作业、再回头添一条固定项，当天页面上死活不出现，非得等到明天，
    非常反直觉。现在保存时就把新增的补进去。

    只补**新增**的，不补「原来有、这次删掉」的：家长特意从固定项里删掉一条，
    改别的内容时不该让它又冒回来。当天没有自己的文件（顺延视图）时什么都不做，
    那条路本来就会自动叠加。
    """
    p = state_path(day)
    if not new_raw.strip() or not p.exists():
        return 0
    old_keys = [_soft_key(it["text"]) for it in
                parse_body(old_raw, {"items": []})["items"]]
    delta = []
    for it in parse_body(new_raw, {"items": []})["items"]:
        k = _soft_key(it["text"])
        if not k:
            continue
        if any(_same_task(k, o) for o in old_keys if o):
            continue
        delta.append(it)
    if not delta:
        return 0
    st = load_state(day)
    n = _merge_items(st, delta)
    if n:
        save_state(day, st)
    return n


# ---------------------------------------------------------------- 跨天统计
# 「跳绳5分钟」「课外阅读30分钟」这种天天有的，家长真正关心的是「这周做了几次、
# 这个月做了几次」。数据本来一天一个文件，按日期范围数一遍就有，不用另存索引。
#
# 三条约束：
#   1) 只数到**页面显示的那天**为止。翻看 10 月的页面就按 10 月算，不会出现
#      「10 月的页面挂着 11 月的统计」；
#   2) 只给**重复出现**的条目显示（本月出现 ≥2 次）。一次性作业「抄写第 8 课」
#      后面挂个「本月 1 次」纯属噪音；
#   3) 数的是**实际落盘的文件**。顺延和固定项只是借来看，没勾之前不落地，
#      所以不会被重复计一遍。
_STAT_CACHE: dict[str, tuple[float, dict]] = {}


def _state_cached(day: str) -> dict | None:
    """读某天的文件给统计用；带 mtime 缓存，一天只解析一次。"""
    p = state_path(day)
    try:
        m = p.stat().st_mtime
    except OSError:
        return None
    hit = _STAT_CACHE.get(day)
    if hit and hit[0] == m:
        return hit[1]
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    _STAT_CACHE[day] = (m, st)
    if len(_STAT_CACHE) > 400:       # 别无限长，防长期运行后吃内存
        for k in list(_STAT_CACHE)[:200]:
            _STAT_CACHE.pop(k, None)
    return st


def _range_days(start: str, end: str):
    try:
        a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    except Exception:
        return
    if b < a:
        return
    for i in range((b - a).days + 1):
        yield (a + dt.timedelta(days=i)).isoformat()


def tally(start: str, end: str) -> dict[str, list[int]]:
    """[start, end] 范围内的计数：{归一化文本: [完成次数, 出现次数]}。"""
    out: dict[str, list[int]] = {}
    for day in _range_days(start, end):
        st = _state_cached(day)
        if not st:
            continue
        for it in st.get("items") or []:
            k = _soft_key(it.get("text", ""))
            if not k:
                continue
            rec = out.setdefault(k, [0, 0])
            rec[1] += 1
            if it.get("done"):
                rec[0] += 1
    return out


def week_start(day: str) -> str:
    """本周一。国内习惯从周一起算，和日历上「周一排第一列」保持一致。"""
    d = dt.date.fromisoformat(day)
    return (d - dt.timedelta(days=d.weekday())).isoformat()


def stats_for(day: str) -> dict[str, tuple[int, int]]:
    """页面要显示的统计：{归一化文本: (本周完成, 本月完成)}。

    只返回值得显示的条目 —— 本月出现不足 2 次的直接不给，前端就不用判断了。
    """
    try:
        d = dt.date.fromisoformat(day)
    except Exception:
        return {}
    month = tally(d.replace(day=1).isoformat(), day)
    week = tally(week_start(day), day)
    out: dict[str, tuple[int, int]] = {}
    for k, (_m_done, m_seen) in month.items():
        if m_seen < 2:
            continue
        out[k] = (week.get(k, [0, 0])[0], _m_done)
    return out


def stat_label(w: int, m: int) -> str:
    return f"本周 {w} 次\n本月 {m} 次"


# ---------------------------------------------------------------- 科目抬头行
#
# 家长在手机上习惯照抄班级群的原文，长这样：
#
#     10.30语
#     1.看拼音写词语
#     2.读第一单元材料（3遍）
#     10.30数
#     1.计算
#
# 第一行是「日期 + 科目」，语=语文、数=数学。以前这种行会被当成一条作业，
# Kindle 上就显示成一个带勾选框的「10.30语」，孩子以为是条作业。
#
# 现在的判定很保守：**整行**去掉可选日期后，剩下的必须正好是一个科目名，
# 才算抬头。所以「1.看拼音写词语」不会被误判（剩下的不是科目），
# 「数学：练习册 P32」也不会（冒号后面还有内容）。
_SUBJECTS = (
    "道德与法治", "心理健康", "语文", "数学", "英语", "科学", "道法",
    "美术", "音乐", "体育", "综合", "信息", "书法", "劳动", "班会",
    "语", "数", "英", "科", "美", "音", "体", "道", "综", "劳",
)
_SUBJ_ALT = "|".join(sorted(_SUBJECTS, key=len, reverse=True))
HDR_RE = re.compile(
    rf"^(?:(\d{{1,2}})\s*[.\-/月]\s*(\d{{1,2}})\s*[日号]?\s*)?({_SUBJ_ALT})$"
)

# 单字简称补全成完整科目名，Kindle 上给孩子看的是「语文」而不是「语」。
_SUBJ_FULL = {
    "语": "语文", "数": "数学", "英": "英语", "科": "科学",
    "美": "美术", "音": "音乐", "体": "体育", "道": "道法", "综": "综合",
    "劳": "劳动",
}


def parse_header(line: str) -> tuple[str, str, str] | None:
    """认出「10.30语」这种抬头行。

    返回 (原样文本, 科目全名, 日期字符串)；不是抬头就返回 None。
    原样文本要留着 —— 编辑框回填时得一模一样，不能替家长改字。
    """
    m = HDR_RE.match(line.strip())
    if not m:
        return None
    subj = m.group(3)
    sdate = f"{m.group(1)}.{m.group(2)}" if m.group(1) else ""
    return line.strip(), _SUBJ_FULL.get(subj, subj), sdate


def item_label(it: dict) -> str:
    """条目在屏幕上的文字：编辑框里写什么，就显示什么。

    行首的 ! 以前被当成语法吃掉了，只留一条黑条；现在原样保留，
    这样「编辑 !数学」在 Kindle 上看到的就是「!数学」加一条黑条。
    老数据里的 text 不含 !（那时被吃掉了），这里补回去，免得新旧两批
    作业长得不一样。
    """
    t = str(it.get("text", ""))
    if it.get("hot") and not t.startswith("!"):
        return "! " + t
    return t


def parse_body(text: str, old: dict) -> dict:
    """把编辑框里的纯文本变成 items，尽量保住已有的打勾状态。"""
    done_pool: dict[str, int] = {}
    for it in old.get("items", []):
        if it.get("done"):
            k = _item_key(it["text"])
            done_pool[k] = done_pool.get(k, 0) + 1

    items, notes = [], []
    cur_hdr, cur_subj, cur_sdate = "", "", ""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith(">"):
            notes.append(s.lstrip("> ").strip())
            continue
        # 抬头行（10.30语 / 语文）本身不是作业，只用来给后面的条目分组。
        h = parse_header(s)
        if h:
            cur_hdr, cur_subj, cur_sdate = h
            continue
        # 只判断是不是重点，不再把 ! 从正文里删掉 —— 编辑框里打了什么，
        # Kindle 上就该看到什么，符号被悄悄吃掉会让人以为没生效。
        hot = s.startswith("!")
        done = False
        k = _item_key(s)
        if done_pool.get(k, 0) > 0:
            done_pool[k] -= 1
            done = True
        items.append({
            "id": len(items), "text": s, "done": done, "hot": hot,
            # 分组信息跟着条目走：抬头行不占序号，勾选/统计都不会被它干扰。
            "hdr": cur_hdr, "subject": cur_subj, "sdate": cur_sdate,
        })
    return {"date": "", "items": items, "notes": notes, "updated": ""}


def dump_items(st: dict) -> str:
    """只输出作业条目（含科目抬头），不含页脚备注。

    编辑页现在把「注意事项」单独放在第二个框里，正文框里再塞一遍 `>` 行
    会让人以为要写两遍。
    """
    out = []
    prev = None
    for it in st.get("items", []):
        hdr = str(it.get("hdr") or "")
        if hdr != (prev or ""):
            if hdr:
                out.append(hdr)        # 原样回填，家长输入的字一个不改
            prev = hdr
        out.append(item_label(it))
    return "\n".join(out)


def dump_body(st: dict) -> str:
    out = []
    prev = None
    for it in st.get("items", []):
        hdr = str(it.get("hdr") or "")
        if hdr != (prev or ""):
            if hdr:
                out.append(hdr)        # 原样回填，家长输入的字一个不改
            prev = hdr
        out.append(item_label(it))
    for n in st.get("notes", []):
        out.append("> " + n)
    return "\n".join(out)


# ---------------------------------------------------------------- 给 KOReader 插件用的纯文本
# 一行一条，竖线分隔。插件用 gmatch 拆，不需要 JSON 解析，出错面更小。
#   D|11月2日 周一|2|5        标题行：日期标签 / 已完成 / 总数
#   I|0|语文：抄写生字|0|0|语文|10.30
#                             条目：序号 / 文字 / 是否完成 / 是否重点 / 科目 / 科目日期
#                             后两段是后加的，老版本插件只看前四段，忽略尾巴也不会出错
#   N|明天带跳绳               页脚备注
#   C|2026-10-31             这一屏是顺延来的，值是来源日期（没有就不发这行）
#   U|11-01 21:30             最后更新时间

WEEK_CN = "一二三四五六日"


def text_state(day: str, st: dict, carried: str = "") -> str:
    items = st.get("items", [])
    done = sum(1 for it in items if it.get("done"))
    try:
        wd = WEEK_CN[dt.date.fromisoformat(day).weekday()]
        label = f"{dt.date.fromisoformat(day).month}月{dt.date.fromisoformat(day).day}日 周{wd}"
    except Exception:
        label = day

    out = [f"D|{label}|{done}|{len(items)}"]
    if carried:
        out.append("C|" + carried)      # 这一屏是从哪天的内容顺延来的
    stats = stats_for(day)
    for i, it in enumerate(items):
        txt = " ".join(item_label(it).split()).replace("|", "／")
        subj = str(it.get("subject") or "").replace("|", "／")
        sdate = str(it.get("sdate") or "").replace("|", "／")
        # 最后两段是跨天统计；没有统计就发空串，老插件只看前几段，忽略尾巴
        got = stats.get(_soft_key(it.get("text", "")))
        wk = str(got[0]) if got else ""
        mo = str(got[1]) if got else ""
        out.append(
            f"I|{i}|{txt}|{1 if it.get('done') else 0}|{1 if it.get('hot') else 0}"
            f"|{subj}|{sdate}|{wk}|{mo}"
        )
    for n in st.get("notes", []):
        out.append("N|" + " ".join(str(n).split()).replace("|", "／"))
    out.append("U|" + (st.get("updated") or ""))
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 版式计算

# ---------------------------------------------------------------- 目标设备
# Kindle Paperwhite 3 —— 实测确认：型号 DP75SDI，固件 5.16.2.1.1，
# 屏幕 1072x1448 / 300ppi（PW2 只有 758x1024 / 212ppi，且固件停在 5.6.1.1）。
# 版式以 758 宽为基准写，再按 SCALE 整体放大，这样换机器只要改一行。
SCREEN_W = 1072
SCREEN_H = 1448
CHROME_H = 155            # 浏览器地址栏 + 工具栏占用
BASE_W = 758
SCALE = SCREEN_W / BASE_W


def layout(rows: int) -> tuple[int, int]:
    """按“等效行数”挑基准字号和行内留白（单位是 758 宽屏的 px）。

    每条约 fs*1.35 + 2*pad + border + 相邻 margin 折叠后的间距，
    基准下要能塞进 900px 正文高度，放大到 PW3 后同样成立。
    """
    if rows <= 5:
        return 42, 15
    if rows <= 7:
        return 37, 13
    if rows <= 9:
        return 33, 10
    if rows <= 11:
        return 29, 8
    if rows <= 13:
        return 25, 6
    return 22, 4


def day_label(day: str) -> str:
    d = dt.date.fromisoformat(day)
    return f"{d.month}月{d.day}日 周{WEEKDAYS[d.weekday()]}"


# ---------------------------------------------------------------- 页面

BASE_CSS = """
*{margin:0;padding:0;box-sizing:border-box;}
body{background:#fff;color:#000;font-family:sans-serif;
     -webkit-text-size-adjust:none;text-size-adjust:none;}
a{color:#000;text-decoration:none;}
"""


def page_kindle(day: str, st: dict, carried: str = "") -> str:
    items = st["items"]
    n = len(items)
    done = sum(1 for i in items if i["done"])
    stats = stats_for(day)
    # 有统计的条目右侧要让出一块地方，估行数时按多占 6 个字算，
    # 否则正文会和统计挤在一起（字号是靠行数估出来的，估少了就放不下）。
    total_chars = sum(len(item_label(i)) + (6 if _soft_key(i.get("text", "")) in stats else 0)
                      for i in items) or 1
    ngroups = sum(1 for i, it in enumerate(items)
                  if it.get("subject")
                  and (i == 0 or it.get("subject") != items[i - 1].get("subject")))
    rows = max(n + ngroups, (total_chars + 15) // 16)   # 抬头行也占一行

    fs0, pad0 = layout(rows)
    fs = int(fs0 * SCALE)                       # 42 -> 59，按 1072 宽放大
    pad = int(pad0 * SCALE)
    box = int(fs * 0.78)
    bw = max(3, int(3 * SCALE))
    gap = max(10, pad)
    side = int(14 * SCALE)
    hot_w = max(16, int(15 * SCALE))            # 重点条宽度：约等于一个汉字的 1/3
    hd_fs, pr_fs = int(32 * SCALE), int(26 * SCALE)
    ft_fs = max(28, int(fs * 0.62))

    parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8">',
        f'<meta name="viewport" content="width={SCREEN_W}">',
        '<meta http-equiv="Cache-Control" content="no-store">',
        f'<title>作业 {day}</title><style>{BASE_CSS}',
        f'.wrap{{width:{SCREEN_W}px;padding:{int(12*SCALE)}px {int(14*SCALE)}px;}}',
        f'.hd{{font-size:{hd_fs}px;font-weight:bold;'
        f'border-bottom:{max(5, int(5*SCALE))}px solid #000;'
        f'padding-bottom:{int(10*SCALE)}px;margin-bottom:{int(6*SCALE)}px;}}',
        f'.hd .p{{float:right;font-size:{pr_fs}px;font-weight:bold;}}',
        f'.it{{display:block;border:{max(4, int(3*SCALE))}px solid #000;'
        f'padding:{pad}px {side}px;margin:{gap}px 0;'
        f'font-size:{fs}px;line-height:1.35;}}',
        f'.bx{{display:inline-block;width:{box}px;height:{box}px;'
        f'border:{bw}px solid #000;margin-right:{int(14*SCALE)}px;'
        f'vertical-align:-{max(2, int(2*SCALE))}px;}}',
        '.on{color:#6b6b6b;}',
        '.on .bx{background:#000;}',
        '.on .tx{text-decoration:line-through;}',
        # 重点不用 ★ 之类的字符：Kindle 的浏览器字体缺字形，星号会直接变成空白，
        # 家长根本看不出哪条是重点。改用左侧一条纯色竖块（纯 CSS 绘制，不依赖字体）
        # 加文字加粗，任何设备、任何字体都不会丢。
        f'.hot{{position:relative;padding-left:{side + hot_w}px;}}',
        f'.hot::before{{content:"";position:absolute;left:0;top:0;bottom:0;'
        f'width:{hot_w}px;background:#000;}}',
        '.hot .tx{font-weight:bold;}',
        '.on.hot::before{background:#9a9a9a;}',
        f'.ft{{margin-top:{int(18*SCALE)}px;'
        f'border-top:{max(3, int(3*SCALE))}px solid #000;'
        f'padding-top:{int(12*SCALE)}px;font-size:{ft_fs}px;'
        'line-height:1.5;color:#333;}',
        f'.empty{{font-size:{int(40*SCALE)}px;text-align:center;'
        f'padding:{int(180*SCALE)}px 0;color:#555;}}',
        # 科目抬头：一条粗线压在下面，跟条目明显的边框区分开，孩子一眼看出
        # 「这是分组标题，不是一条要打勾的作业」。日期用小字跟在右边。
        f'.sb{{font-size:{int(fs*0.80)}px;font-weight:bold;'
        f'margin:{int(gap*1.2)}px 0 {int(gap*0.3)}px;'
        f'padding-bottom:{int(6*SCALE)}px;'
        f'border-bottom:{max(4, int(4*SCALE))}px solid #000;}}',
        f'.sb .d{{float:right;font-size:{int(fs*0.56)}px;font-weight:normal;'
        'color:#555;}',
        # 顺延提示：让家长知道「这不是今天的，是从上一天借来的」
        f'.carry{{font-size:{max(24, int(fs*0.46))}px;color:#444;'
        f'margin:{int(10*SCALE)}px 0 0;line-height:1.4;}}',
        # 跨天统计：贴在行的右上角，两行小字。只有「本月出现过 2 次以上」的
        # 条目才有（见 stats_for），所以不会每条后面都挂一串数字。
        # 用 float 而不是绝对定位：正文长到折行时，文字会自然绕开它，
        # 不会压到统计上；正文短时它就待在右边。
        f'.cnt{{float:right;font-size:{max(22, int(fs*0.42))}px;line-height:1.3;'
        f'color:#555;text-align:right;margin-left:{int(12*SCALE)}px;'
        'font-weight:normal;text-decoration:none;}',
        '</style></head><body><div class="wrap">',
        f'<div class="hd">{day_label(day)}<span class="p">{done}/{n}</span></div>',
    ]
    if carried:
        head_tip = f'还没录今天的 · 下面顺延自 {day_label(carried)}'
        if st.get("routine_added"):
            head_tip += f'，末尾补了 {st["routine_added"]} 条固定项'
        parts.append(f'<div class="carry">{head_tip}</div>')
    elif st.get("routine_added"):
        parts.append('<div class="carry">还没录今天的 · 下面是每天固定项</div>')

    if not items:
        parts.append('<div class="empty">今天没有作业</div>')
    else:
        prev_subj = None
        for it in items:
            subj = it.get("subject") or ""
            if subj and subj != prev_subj:
                sd = it.get("sdate") or ""
                parts.append(
                    f'<div class="sb">{html.escape(subj)}'
                    + (f'<span class="d">{html.escape(sd)}</span>' if sd else "")
                    + "</div>"
                )
            prev_subj = subj
            cls = "it on" if it["done"] else "it"
            if it.get("hot"):
                cls += " hot"
            cnt = ""
            got = stats.get(_soft_key(it.get("text", "")))
            if got:
                cnt = f'<span class="cnt">本周 {got[0]} 次<br>本月 {got[1]} 次</span>'
            parts.append(
                f'<a class="{cls}" href="/t/{day}/{it["id"]}?from=k">'
                f'<span class="bx"></span>{cnt}<span class="tx">{html.escape(item_label(it))}'
                f'</span></a>'
            )

    foot = []
    for nt in st["notes"]:
        foot.append("· " + html.escape(nt))
    if not foot:
        foot.append("点任意一条打勾，再点一次取消")
    parts.append(f'<div class="ft">{"<br>".join(foot)}</div>')
    parts.append("</div></body></html>")
    return "".join(parts)


def page_diag() -> str:
    """屏幕诊断：用来区分 Paperwhite 2(758x1024) 和 3(1072x1448)。"""
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>屏幕诊断</title><style>'
        'body{margin:0;padding:10px;font-family:sans-serif;font-size:20px;color:#000;}'
        '.w{font-size:22px;font-weight:bold;line-height:1.6;word-break:break-all;}'
        '.box{width:758px;height:180px;border:6px solid #c00;margin-top:10px;}'
        '.tip{margin-top:14px;font-size:19px;line-height:1.7;}'
        '.k{font-weight:bold;}'
        '</style></head><body>'
        '<div class="w" id="info">读取中…</div>'
        '<div class="tip">下面这个红框宽度是 <span class="k">758px</span>：</div>'
        '<div class="box"></div>'
        '<div class="tip">'
        '红框右边还留着明显空白（约四分之一屏）→ 屏幕宽 1072，是 <span class="k">Paperwhite 3</span><br><br>'
        '红框正好贴住屏幕右边缘、没有多余空白 → 屏幕宽 758，是 <span class="k">Paperwhite 2</span>'
        '</div>'
        '<script>'
        'document.getElementById("info").innerHTML = '
        '"屏幕 " + screen.width + " x " + screen.height + "<br>" + navigator.userAgent;'
        '</script></body></html>'
    )


def page_mobile(day: str, st: dict, carried: str = "") -> str:
    items = st["items"]
    n = len(items)
    done = sum(1 for i in items if i["done"])
    pct = int(done * 100 / n) if n else 0
    stats = stats_for(day)

    parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<title>作业 {day}</title><style>{BASE_CSS}',
        'body{font-size:16px;padding:14px 14px 40px;}',
        '.hd{font-size:19px;font-weight:bold;}',
        '.bar{height:8px;background:#e3e3e3;margin:10px 0 4px;}',
        '.bar i{display:block;height:8px;background:#000;}',
        '.st{font-size:13px;color:#666;margin-bottom:14px;}',
        '.it{display:block;border:1px solid #ccc;padding:13px 12px;margin:8px 0;'
        'font-size:16px;line-height:1.45;border-radius:6px;}',
        '.on{background:#f2f2f2;color:#8a8a8a;}',
        '.on .tx{text-decoration:line-through;}',
        '.bx{display:inline-block;width:15px;height:15px;border:2px solid #333;'
        'margin-right:9px;vertical-align:-2px;}',
        '.on .bx{background:#333;}',
        # 跨天统计：右上角两行小字，只给重复出现的条目（本月 ≥2 次）
        '.cnt{float:right;font-size:11px;line-height:1.35;color:#777;'
        'text-align:right;margin-left:8px;font-weight:normal;text-decoration:none;}',
        # 与 Kindle 版保持一致：重点用左侧黑条 + 加粗，不用 ★。
        # 手机上星号本来能显示，但两端样式一致，家长在手机预览时不会误判重点的呈现方式。
        '.hot{border-left-width:5px;border-left-color:#111;padding-left:8px;}',
        '.hot .tx{font-weight:bold;}',
        '.on.hot{border-left-color:#aaa;}',
        '.sb{font-size:15px;font-weight:bold;margin:16px 0 2px;padding-bottom:5px;'
        'border-bottom:2px solid #111;}',
        '.sb .d{float:right;font-size:12px;font-weight:normal;color:#777;}',
        '.carry{background:#fffbe6;border:1px solid #e8d98a;color:#6b5a00;'
        'font-size:13px;line-height:1.5;padding:9px 11px;border-radius:6px;'
        'margin:10px 0 4px;}',
        '.ft{border-top:1px solid #ddd;margin-top:18px;padding-top:10px;'
        'font-size:14px;color:#555;line-height:1.6;}',
        '.btn{display:block;text-align:center;background:#111;color:#fff;'
        'padding:13px;margin-top:22px;border-radius:6px;font-size:16px;}',
        '.rout{display:block;text-align:center;color:#666;font-size:14px;'
        'padding:14px 0 0;text-decoration:underline;}',
        '.empty{text-align:center;color:#888;padding:40px 0;}',
        '</style></head><body>',
        f'<div class="hd">{day_label(day)}</div>',
        f'<div class="bar"><i style="width:{pct}%"></i></div>',
        f'<div class="st">完成 {done} / {n}{("　更新 " + st["updated"]) if st["updated"] else ""}</div>',
    ]
    if carried:
        extra = (f'，末尾补了 {st["routine_added"]} 条每天固定项'
                 if st.get("routine_added") else "")
        parts.append(
            f'<div class="carry">这天还没录入，下面是 <b>{day_label(carried)}</b> '
            f'顺延过来的待办{extra}。<br>勾一下或保存一次，就会变成这天自己的内容。</div>'
        )
    elif st.get("routine_added"):
        parts.append(
            '<div class="carry">这天还没录入，下面是<b>每天固定项</b>。<br>'
            '勾一下或保存一次，就会变成这天自己的内容。</div>'
        )

    if not items:
        parts.append('<div class="empty">今天没有作业</div>')
    else:
        prev_subj = None
        for it in items:
            subj = it.get("subject") or ""
            if subj and subj != prev_subj:
                sd = it.get("sdate") or ""
                parts.append(
                    f'<div class="sb">{html.escape(subj)}'
                    + (f'<span class="d">{html.escape(sd)}</span>' if sd else "")
                    + "</div>"
                )
            prev_subj = subj
            cls = "it on" if it["done"] else "it"
            if it.get("hot"):
                cls += " hot"
            cnt = ""
            got = stats.get(_soft_key(it.get("text", "")))
            if got:
                cnt = f'<span class="cnt">本周 {got[0]} 次<br>本月 {got[1]} 次</span>'
            parts.append(
                f'<a class="{cls}" href="/t/{day}/{it["id"]}?from=m">'
                f'<span class="bx"></span>{cnt}<span class="tx">{html.escape(item_label(it))}'
                f'</span></a>'
            )

    if st["notes"]:
        parts.append('<div class="ft">' + "<br>".join(
            "· " + html.escape(x) for x in st["notes"]) + "</div>")

    parts.append(f'<a class="btn" href="/edit/{day}">编辑这一天的作业</a>')
    nd = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    parts.append(
        f'<a class="btn" style="background:#fff;color:#111;border:1px solid #111;" '
        f'href="/edit/{nd}">录入明天（{day_label(nd)}）</a>'
    )
    nr = routine_count()
    parts.append(
        f'<a class="rout" href="/routine">每天固定项'
        f'（{nr} 条）{"修改" if nr else "设置"}</a>'
    )
    parts.append("</div></body></html>")
    return "".join(parts)


def page_symbols() -> str:
    """字符支持自查表。

    Kindle 能显示哪些符号，取决于 KOReader / 浏览器当前用的字体有没有那个字形。
    缺字形时不会报错，只有一个空白 —— 光看作业条目根本分不出「没打」还是「打了看不见」。
    这一页把候选字符排开，每个下面标码点，缺的那个会明显是个空框。
    """
    groups = [
        ("基础标记", "★☆●○◆◇■□▲△▼▽▶◀►◄※→←↑↓"),
        ("打勾／打叉", "✓✔✗✘√×✕✖☑☐☒"),
        ("带圈数字", "①②③④⑤⑥⑦⑧⑨⑩⑪⑫"),
        ("感叹／警示", "!！‼❗⚠⚡"),
        ("中文标点", "、。，：；！？（）【】《》“”‘’…—～·"),
        ("emoji（多数中文字体没有）", "⭐✅❌🔥📌💡😀🎯📚✏"),
    ]
    parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Cache-Control" content="no-store">',
        f'<title>字符支持自查</title><style>{BASE_CSS}',
        'body{padding:14px 14px 30px;}',
        '.hd{font-size:18px;font-weight:bold;margin-bottom:4px;}',
        '.sub{font-size:13px;color:#666;line-height:1.6;margin-bottom:10px;}',
        '.gt{font-size:15px;font-weight:bold;margin:18px 0 6px;'
        'border-bottom:2px solid #000;padding-bottom:4px;}',
        '.c{display:inline-block;width:74px;text-align:center;border:1px solid #ccc;'
        'border-radius:5px;padding:6px 0;margin:3px;font-size:34px;line-height:1.15;}',
        '.c i{display:block;font-size:10px;color:#999;font-style:normal;'
        'font-family:monospace;}',
        '.note{font-size:12px;color:#888;margin-top:16px;line-height:1.7;}',
        '</style></head><body>',
        '<div class="hd">字符支持自查</div>',
        '<div class="sub">一行一格的方框里应该是那个符号。<br>'
        '<b>方框里是空的</b> = 这台设备当前字体没有该字形，作业里写它也看不见。</div>',
    ]
    for title, chars in groups:
        parts.append(f'<div class="gt">{html.escape(title)}</div>')
        for ch in chars:
            if not ch.strip():
                continue
            parts.append(
                f'<span class="c">{html.escape(ch)}<i>{ord(ch):04X}</i></span>'
            )
    parts.append(
        '<div class="note">码点是该字符的 Unicode 编号，方便对照。<br>'
        '重点条不依赖任何字符，是纯色块画的，所以有没有字体都看得见。</div>'
    )
    parts.append('</body></html>')
    return "".join(parts)


def days_with_content() -> set[str]:
    """哪些日期已经录过作业，用于在日历上标出来。文件都很小，直接读比维护索引可靠。"""
    out: set[str] = set()
    if not DATA_DIR.exists():
        return out
    for p in DATA_DIR.glob("*.json"):
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if st.get("items") or st.get("notes"):
            out.add(p.stem)
    return out


def calendar_html(cur: str, month: str) -> str:
    """当月日历，每天一个链接到 /edit/<日期>，点哪天就编哪天。

    纯表格 + 链接，不用 JS、不用 flex：极空间 App 的 WebView 和 Kindle 浏览器
    都能正常显示；字号、边框这些也都跟着编辑页统一走。
    """
    has = days_with_content()
    try:
        y, m = (int(x) for x in month.split("-")[:2])
        first = dt.date(y, m, 1)
    except Exception:                      # ?m= 传坏了就退回当月
        first = dt.date.fromisoformat(cur).replace(day=1)
        y, m = first.year, first.month
    ndays = calendar.monthrange(y, m)[1]
    last = dt.date(y, m, ndays)
    prev_m = (first - dt.timedelta(days=1)).strftime("%Y-%m")
    next_m = (last + dt.timedelta(days=1)).strftime("%Y-%m")
    today = today_str()

    cells = ["<tr>"]
    slot = first.weekday()                 # 周一排第一列
    for _ in range(slot):
        cells.append("<td></td>")
    for d in range(1, ndays + 1):
        ds = dt.date(y, m, d).isoformat()
        cls = ["d"]
        if ds in has:
            cls.append("has")
        if ds == today:
            cls.append("today")
        if ds == cur:
            cls.append("cur")
        cells.append(f'<td><a class="{" ".join(cls)}" href="/edit/{ds}">{d}</a></td>')
        slot += 1
        if slot % 7 == 0 and d != ndays:
            cells.append("</tr><tr>")
    while slot % 7:
        cells.append("<td></td>")
        slot += 1
    cells.append("</tr>")

    head = "".join(f"<th>{w}</th>" for w in WEEKDAYS)
    return (
        '<div class="calbox">'
        '<table class="calnav"><tr>'
        f'<td class="l"><a href="/edit/{cur}?m={prev_m}">上月</a></td>'
        f'<td class="c"><b>{y} 年 {m} 月</b></td>'
        f'<td class="r"><a href="/edit/{cur}?m={next_m}">下月</a></td>'
        '</tr></table>'
        f'<table class="cal"><thead><tr>{head}</tr></thead>'
        f'<tbody>{"".join(cells)}</tbody></table>'
        '<div class="calhint">灰底 = 已录过作业　粗框 = 今天　实心 = 正在编辑</div>'
        '</div>'
    )


def page_edit(day: str, st: dict, month: str = "", carried: str = "",
              add: str = "", saved: bool = False) -> str:
    if add == "routine":
        add_routine(st)          # 幂等：已经有的那条不会重复加，只补缺的
    # 正文框只放当天真正的作业：固定项在下面「每天固定项」那个框里编辑，
    # 两处都显示同一批条目，改起来会不知道到底改了哪个。
    work_items = [it for it in st.get("items", []) if not it.get("rt")]
    body = html.escape(dump_items({"items": work_items}))
    notes_text = html.escape("\n".join(st.get("notes", [])))
    routine_text = html.escape(load_routine().strip())
    n_items = len(work_items)
    n_routine = routine_count()
    today = today_str()
    if day == today:
        jump = '<span class="pill on">今天</span>'
    else:
        jump = f'<a class="pill" href="/edit/{today}">回到今天</a>'

    notice = ""
    if saved:
        notice = '<div class="done">已保存。</div>'
    if carried:
        notice += (
            f'<div class="carry">这天还没录入，框里是 <b>{day_label(carried)}</b> '
            f'顺延过来的稿子。在它基础上改完保存就行；'
            f'<a href="/edit/{day}?fresh=1">或者从空白开始</a>。</div>'
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>编辑 {day}</title><style>{BASE_CSS}'
        'body{font-size:16px;padding:14px 14px 30px;}'
        '.hd{font-size:18px;font-weight:bold;margin-bottom:8px;overflow:hidden;'
        'line-height:1.5;}'
        '.hd .t{float:left;}'
        '.pill{float:right;font-size:13px;font-weight:normal;border:1px solid #111;'
        'border-radius:14px;padding:3px 11px;background:#111;color:#fff;}'
        '.pill.on{background:#fff;color:#888;border-color:#ccc;}'
        '.tip{font-size:13px;color:#666;line-height:1.7;margin-bottom:10px;clear:both;}'
        '.carry{background:#fffbe6;border:1px solid #e8d98a;color:#6b5a00;'
        'font-size:13px;line-height:1.6;padding:9px 11px;border-radius:6px;'
        'margin-bottom:12px;}'
        '.carry a{color:#6b5a00;text-decoration:underline;}'
        '.done{background:#eef7ee;border:1px solid #b9d9b9;color:#2c5c2c;'
        'font-size:13px;padding:9px 11px;border-radius:6px;margin-bottom:12px;}'
        '.lb{font-size:14px;font-weight:bold;margin:16px 0 6px;overflow:hidden;}'
        '.lb .n{float:right;font-weight:normal;font-size:12px;color:#999;}'
        '.lb .h{font-weight:normal;font-size:12px;color:#888;}'
        # 三个区块之间用虚线隔开，视觉上分成三段
        '.sep{border-top:1px dashed #bbb;padding-top:14px;margin-top:18px;}'
        'textarea{width:100%;font-size:16px;line-height:1.6;'
        'padding:6px 10px;border:1px solid #bbb;border-radius:6px;'
        'font-family:sans-serif;box-sizing:border-box;}'
        '#body{height:38vh;min-height:170px;}'
        '#notes{height:13vh;min-height:64px;}'
        '#routine{height:20vh;min-height:96px;}'
        '.btn{display:block;width:100%;text-align:center;background:#111;color:#fff;'
        'padding:14px;margin-top:18px;border:0;border-radius:6px;font-size:16px;}'
        '.back{display:block;text-align:center;color:#666;font-size:14px;'
        'padding:14px;text-decoration:none;}'
        '.calbox{border:1px solid #ddd;border-radius:8px;padding:8px 6px 6px;margin-top:20px;}'
        '.calnav{width:100%;font-size:14px;}'
        '.calnav .l{text-align:left;}.calnav .c{text-align:center;font-size:15px;}'
        '.calnav .r{text-align:right;}'
        '.calnav a{color:#111;padding:4px 6px;}'
        '.cal{width:100%;border-collapse:separate;border-spacing:2px;table-layout:fixed;'
        'margin-top:4px;}'
        '.cal th{font-size:12px;color:#999;font-weight:normal;padding:2px 0;}'
        '.cal td{padding:0;}'
        '.cal .d{display:block;text-align:center;padding:8px 0;font-size:15px;'
        'color:#222;border-radius:6px;border:2px solid transparent;}'
        '.cal .has{background:#ececec;font-weight:bold;}'
        '.cal .today{border-color:#111;}'
        '.cal .cur{background:#111;color:#fff;font-weight:bold;}'
        '.calhint{font-size:12px;color:#999;text-align:center;margin-top:6px;line-height:1.6;}'
        '</style></head><body>'
        f'<div class="hd"><span class="t">编辑 {day_label(day)}</span>{jump}</div>'
        '<div class="tip">一行一条作业。行首加 <b>!</b> 表示重点'
        '（左边会出现一条黑条）。整行只写「<b>10.30语</b>」这样'
        '（日期 + 语/数/英）会被当成<b>科目抬头</b>，Kindle 上单独一行大字，'
        '不计入作业条数。</div>'
        + notice +
        f'<form method="post" action="/edit/{day}">'
        f'<div class="lb">待办作业<span class="n">{n_items} 条</span></div>'
        f'<textarea name="body" id="body" autofocus>{body}</textarea>'
        '<div class="lb sep">注意事项'
        '<span class="h">　显示在作业下方的一行小字</span></div>'
        f'<textarea name="notes" id="notes" placeholder="一行一条，例如：明天带跳绳">{notes_text}</textarea>'
        f'<div class="lb sep">每天固定项<span class="n">{n_routine} 条</span></div>'
        '<textarea name="routine" id="routine" '
        'placeholder="每天都会有的，一行一条，例如：课外阅读30分钟">'
        f'{routine_text}</textarea>'
        '<div class="tip" style="margin-top:6px;">这一框是全家的模板，'
        '改一次以后每天都带上；<b>改了保存会立刻补进今天</b>，'
        '不用等到明天。从没录过作业的那天，打开时也会自动带上它们。</div>'
        '<button class="btn" type="submit">保存</button></form>'
        f'<a class="back" href="/m/{day}">返回看板</a>'
        f'{calendar_html(day, month or day[:7])}'
        '</body></html>'
    )


def page_routine(saved: bool = False, pushed: int = 0) -> str:
    """每天固定项的编辑页。

    单独一页而不是塞进某天的编辑框：固定项是模板，改一次影响以后每一天，
    跟「改今天的作业」是两件事，混在一起容易误改。
    """
    text = html.escape(load_routine().strip())
    ok = ""
    if saved:
        tip = (f'，并把这次新增的 <b>{pushed}</b> 条补进了今天的清单' if pushed
               else '')
        ok = f'<div class="ok">已保存{tip}。新的一天会自动带上这些。</div>'
    n = routine_count()
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>每天固定项</title><style>{BASE_CSS}'
        'body{font-size:16px;padding:14px 14px 30px;}'
        '.hd{font-size:18px;font-weight:bold;margin-bottom:8px;overflow:hidden;'
        'line-height:1.5;}'
        '.hd .t{float:left;}'
        '.pill{float:right;font-size:13px;font-weight:normal;border:1px solid #111;'
        'border-radius:14px;padding:3px 11px;background:#111;color:#fff;}'
        '.tip{font-size:13px;color:#666;line-height:1.75;margin-bottom:12px;clear:both;}'
        '.ok{background:#eef7ee;border:1px solid #b9d9b9;color:#2c5c2c;font-size:13px;'
        'padding:9px 11px;border-radius:6px;margin-bottom:12px;}'
        'textarea{width:100%;height:46vh;min-height:180px;font-size:16px;line-height:1.7;'
        'padding:12px;border:1px solid #bbb;border-radius:6px;'
        'font-family:sans-serif;}'
        '.btn{display:block;width:100%;text-align:center;background:#111;color:#fff;'
        'padding:14px;margin-top:14px;border:0;border-radius:6px;font-size:16px;}'
        '.back{display:block;text-align:center;color:#666;font-size:14px;'
        'padding:14px;text-decoration:none;}'
        '</style></head><body>'
        '<div class="hd"><span class="t">每天固定项</span>'
        '<a class="pill" href="/m">返回看板</a></div>'
        '<div class="tip">写在这里的内容，<b>每天都会自动出现在作业里</b>，'
        '不用重复打。比如「课外阅读30分钟」「口算卡5分钟」。<br>'
        '当天还没录作业时自动带上；<b>今天已经录过了也不耽误</b>——'
        '保存时会把这次新增的几条直接补进今天的清单（只补新增的，'
        '删掉的不会自己回来）。<br>'
        '语法和编辑作业一样：行首 <b>!</b> 是重点，<b>&gt;</b> 是页脚备注，'
        '整行只写<b>语文</b>这样的科目名，就是分组抬头。<br>'
        f'顺序按这里写的来，重复的（哪怕编号不同）不会加两遍。'
        + (f'<br>现在是 <b>{n}</b> 条。' if n else '') +
        '</div>'
        + ok +
        '<form method="post" action="/routine">'
        f'<textarea name="body" autofocus>{text}</textarea>'
        '<button class="btn" type="submit">保存</button></form>'
        '<a class="back" href="/m">返回看板</a>'
        '</body></html>'
    )


def ua_is_mobile(ua: str) -> bool:
    """手机/平板（含极空间 App 内嵌 WebView、微信内置浏览器）。"""
    return any(k in ua for k in ("Mobile", "Android", "iPhone", "iPad", "iPod", "MicroMessenger"))


def ua_is_kindle(ua: str) -> bool:
    return ("Kindle" in ua) or ("KOReader" in ua)


# ---------------------------------------------------------------- 热重载
#
# 需求很简单：改完 app.py，不用再让人去极空间界面点「重启容器」。
# 走过的弯路记在这里，免得以后又踩一遍：
#   1) 在后台线程里 os.execv —— 容器里有时能成，但实测两轮里有一轮卡住：
#      标志位置成 True、进程却始终没换，之后没有任何人再重试，
#      界面上就永远显示 reloading=True，看着像在工作其实什么都没做。
#   2) 用 py_compile 做语法校验 —— 它会往挂载目录写 .pyc，
#      极空间的共享目录偶尔把这种写操作卡住，等于把重载流程吊死。
# 所以现在改成最笨但最可靠的一条路：发现文件变了 → 记一个待重载标记 →
# 等这一条 HTTP 响应完整写出去之后，直接 os._exit(0)，让容器的
# restart:unless-stopped 把新进程拉起来。
# 不依赖后台线程、不依赖 execv，没有任何会卡住的环节；
# 代价是重启那 3~5 秒不能访问，而且只在改代码的时候发生一次。
_SELF = Path(__file__).resolve()
_SELF_MTIME = _SELF.stat().st_mtime if _SELF.exists() else 0.0
_RELOAD_PENDING = False


def _compile_ok() -> bool:
    """只做内存编译，完全不碰文件系统。语法不过就别重启。"""
    try:
        compile(_SELF.read_text(encoding="utf-8"), str(_SELF), "exec")
        return True
    except Exception as exc:                  # noqa: BLE001
        print("[reload] 新代码没过编译，保持旧版本：%s" % (exc,), flush=True)
        return False


def request_reload() -> None:
    global _RELOAD_PENDING
    _RELOAD_PENDING = True


def maybe_reload() -> None:
    """app.py 变了就记个标记，真正的重启放到响应写完之后。"""
    global _SELF_MTIME, _RELOAD_PENDING
    if _RELOAD_PENDING:                       # 已经排过一次，别重复
        return
    try:
        mtime = _SELF.stat().st_mtime
    except OSError:
        return
    if mtime == _SELF_MTIME:
        return
    _SELF_MTIME = mtime
    _RELOAD_PENDING = True
    print("[reload] app.py 有更新，本条响应结束后重启进程", flush=True)


def _exit_if_reloading(wfile) -> None:
    """每个响应的最后一步：有待重载就退出进程，交给容器重启策略。"""
    global _RELOAD_PENDING
    if not _RELOAD_PENDING:
        return
    if not _compile_ok():                     # 代码坏了就别重启，否则起不来
        _RELOAD_PENDING = False
        print("[reload] 取消本次重载，旧版本继续服务", flush=True)
        return
    try:
        wfile.flush()                         # 先把响应发完，别让浏览器看到断连
    except Exception:                         # noqa: BLE001
        pass
    os._exit(0)


# ---------------------------------------------------------------- HTTP

# 极空间「远程访问」是把容器端口挂在它自己的域名/子路径下转发的。
# 如果落在子路径（如 https://xxx.zspace.cn/abcd/m），页面里写死的 /m/... 就会跳到
# 根目录、直接 404。这段脚本把「以 / 开头的链接」补上当前的路径前缀：
# 直连（前缀为空）时原样不动，子路径下自动适配，两种情况都不用改代码。
_PATH_FIX_JS = (
    "<script>(function(){"
    'var p=location.pathname.replace(/\\/(k|m|edit|t|hw|log|diag|sym|ver|reload|routine|api)(\\/.*)?$/,"");'
    "if(!p)return;"
    'var els=document.querySelectorAll(\'a[href^="/"],form[action^="/"]\');'
    "for(var i=0;i<els.length;i++){"
    'var k=els[i].tagName==="FORM"?"action":"href";'
    'var a=els[i].getAttribute(k);'
    'if(a&&a.charAt(0)==="/")els[i].setAttribute(k,p+a);'
    "}})();</script>"
)


def fix_links(html_text: str) -> str:
    """给 HTML 页面注入路径前缀适配脚本（纯文本接口不经过这里）。"""
    if "</body>" not in html_text:
        return html_text
    return html_text.replace("</body>", _PATH_FIX_JS + "</body>", 1)

class Handler(BaseHTTPRequestHandler):
    server_version = "kindle-todo"

    def log_message(self, fmt, *args):   # 写文件，不刷屏
        # 记下客户端 IP、状态码和 UA：能一眼看出 Kindle（KOReader / LuaSocket）
        # 到底有没有连上来、有没有拿到 200，还是请求根本没到达电脑。
        # 注意别把状态码截掉——排查时"200"和"没连上"是完全相反的结论。
        try:
            path = DATA_DIR / "server.log"
            if path.exists() and path.stat().st_size > LOG_MAX:
                path.replace(DATA_DIR / "server.log.1")
            ua = (self.headers.get("User-Agent") or "-")[:30]
            code = str(args[1]) if len(args) > 1 else "-"
            req = str(args[0])[:40]
            line = "{}  {:>15}  {:<4}  {:<40}  {}\n".format(
                now_cst().strftime("%m-%d %H:%M:%S"),
                self.client_address[0],
                code,
                req,
                ua,
            )
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    def _send(self, code: int, body: str) -> None:
        body = fix_links(body)
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(data)
        _exit_if_reloading(self.wfile)

    def _json(self, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        _exit_if_reloading(self.wfile)

    def _text(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        _exit_if_reloading(self.wfile)

    def _redirect(self, to: str) -> None:
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        _exit_if_reloading(self.wfile)

    def do_GET(self) -> None:            # noqa: N802
        maybe_reload()
        u = urlparse(self.path)
        # 路径里可能有中文（/edit/明天），浏览器会做百分号编码，必须解码
        parts = [unquote(p) for p in u.path.split("/") if p]
        qs = parse_qs(u.query)

        if not parts:
            # /k 是 Kindle 专用页：viewport 写死 1072，字号按 1072×1448 的 300ppi 屏设计，
            # 在手机上会被整体缩放成巨字，而且那页只有勾选、没有录入入口。
            # 所以只有真的 Kindle / KOReader 才进 /k，其余（手机、极空间 App 内嵌
            # WebView、电脑浏览器）一律进手机版 /m —— 正常字号且底部有「录入明天」。
            ua = self.headers.get("User-Agent") or ""
            target = "k" if ("Kindle" in ua or "KOReader" in ua) else "m"
            # 相对跳转：反代挂在子路径下时也能正确落到 <前缀>/<目标>/...
            return self._redirect(f"{target}/{today_str()}")

        head = parts[0]
        day = norm_day(parts[1]) if len(parts) > 1 else today_str()

        if head == "diag":
            return self._send(200, page_diag())

        if head == "sym":
            return self._send(200, page_symbols())

        if head == "log":
            p = DATA_DIR / "server.log"
            body = p.read_text(encoding="utf-8", errors="ignore") if p.exists() else "（还没有任何请求）"
            return self._text("\n".join(body.splitlines()[-80:]))

        # ---- 自检 / 手动重载 ----
        # 极空间容器里跑着的时候，改 app.py 是否被进程看到了，光看页面分不出来。
        # /ver 把「文件时间戳」和「进程启动时刻」并列出来：两者都对得上才算真生效。
        if head == "ver":
            try:
                s = _SELF.stat()
                finfo = f"size={s.st_size} file_mtime={int(s.st_mtime)}"
            except OSError as exc:
                finfo = f"stat 失败: {exc!r}"
            return self._text(
                f"pid={os.getpid()}\n"
                f"boot_ts={int(_BOOT_TS)}  ({now_cst().strftime('%m-%d %H:%M:%S')} 现在的进程)\n"
                f"{finfo}\n"
                f"now={int(time.time())}\n"
                f"file={_SELF}\n"
                f"argv={' '.join(sys.argv)}\n"
                f"reloading={_RELOAD_PENDING}"
            )

        if head == "reload":
            # 标记一下，_text 写完响应后就会退出进程，让容器把新实例拉起来
            request_reload()
            return self._text("正在重启，3 秒后刷新页面。")

        try:
            if head == "routine":
                saved = qs.get("saved", [""])[0] == "1"
                try:
                    pushed = int(qs.get("pushed", ["0"])[0] or 0)
                except ValueError:
                    pushed = 0
                return self._send(200, page_routine(saved=saved, pushed=pushed))
            if head in ("k", "m", "edit", "api"):
                st, carried = state_for_view(day)
                if head == "k":
                    # 手机上误开 /k（字号是按 1072 宽屏定的）就转去手机版，
                    # 别让人对着巨字页找不到编辑入口。
                    ua = self.headers.get("User-Agent") or ""
                    if ua_is_mobile(ua) and not ua_is_kindle(ua):
                        return self._redirect(f"../m/{day}")
                    return self._send(200, page_kindle(day, st, carried))
                if head == "m":
                    return self._send(200, page_mobile(day, st, carried))
                if head == "edit":
                    # ?m=YYYY-MM 只用来翻日历的月份，不改正在编辑的日期
                    # ?fresh=1 表示「别用顺延的稿子，我要空白开始」
                    # ?add=routine 把每天固定项补进框里（幂等，已有的不会重复）
                    if qs.get("fresh", [""])[0] == "1":
                        st, carried = {"items": [], "notes": [], "updated": ""}, ""
                    return self._send(
                        200, page_edit(day, st, qs.get("m", [""])[0], carried,
                                       qs.get("add", [""])[0],
                                       qs.get("saved", [""])[0] == "1")
                    )
                if carried:
                    st = dict(st, carried_from=carried)
                return self._json(st)

            if head == "t" and len(parts) == 3:
                back = "m" if qs.get("from", ["k"])[0] == "m" else "k"
                with LOCK:
                    st = adopt_state(day)      # 顺延来的内容先落地成当天自己的
                    idx = int(parts[2])
                    if 0 <= idx < len(st["items"]):
                        st["items"][idx]["done"] = not st["items"][idx]["done"]
                        save_state(day, st)
                # 当前在 /t/<日期>/<序号>，退两级回到 /<back>/<日期>
                return self._redirect(f"../../{back}/{day}")

            # ---- KOReader 插件用：日历数据 / 单条编辑 ----
            if head == "cal" and len(parts) == 2:
                # 月历：哪几天录过作业、各完成几项。插件按这个画日历格子。
                month = parts[1]
                if not re.fullmatch(r"\d{4}-\d{2}", month):
                    return self._text("E|bad month\n")
                out = [f"M|{month[:4]}|{month[5:7]}", "T|" + today_str()]
                for d in sorted(days_with_content()):
                    if not d.startswith(month + "-"):
                        continue
                    try:
                        its = (load_state(d).get("items") or [])
                    except Exception:
                        continue
                    out.append(f"C|{d}|{sum(1 for x in its if x.get('done'))}|{len(its)}")
                return self._text("\n".join(out) + "\n")

            if head == "ed" and len(parts) >= 4:
                # 删 / 标重点 / 上移 / 下移。Kindle 上没法打中文，但「删掉多余的、
                # 调顺序、标重点」这些只需要点一下，全放在这里。
                op = parts[2]
                try:
                    idx = int(parts[3])
                except ValueError:
                    idx = -1
                carried = ""
                with LOCK:
                    st = adopt_state(day)       # 顺延内容先落地，改完就是这天的了
                    items = st.get("items") or []
                    if 0 <= idx < len(items):
                        it = items[idx]
                        if op == "del":
                            items.pop(idx)
                            # 固定项删掉后必须记一笔，否则 arrange_view 会从模板补回来
                            if it.get("rt"):
                                k = _soft_key(it.get("text", ""))
                                sk = st.setdefault("skip_routine", [])
                                if k and k not in sk:
                                    sk.append(k)
                        elif op == "hot":
                            if it.get("hot"):
                                it.pop("hot", None)
                            else:
                                it["hot"] = True
                        elif op in ("up", "down"):
                            j = idx - 1 if op == "up" else idx + 1
                            if 0 <= j < len(items):
                                items[idx], items[j] = items[j], items[idx]
                        for i, x in enumerate(items):
                            x["id"] = i
                        save_state(day, st)
                return self._text(text_state(day, st, carried))

            # ---- KOReader 插件用：纯文本状态 / 切换一条 ----
            if head in ("hw", "tg", "ping"):
                if head == "ping":
                    return self._text("ok")
                carried = ""
                with LOCK:
                    st, carried = state_for_view(day)
                    if head == "tg" and len(parts) == 3:
                        st = adopt_state(day)
                        carried = ""
                        idx = int(parts[2])
                        if 0 <= idx < len(st["items"]):
                            st["items"][idx]["done"] = not st["items"][idx]["done"]
                            save_state(day, st)
                return self._text(text_state(day, st, carried))

            return self._send(404, "<h1>404</h1>")
        except Exception as exc:          # 出错也要能看到页面
            self._send(500, f"<pre>{html.escape(repr(exc))}</pre>")

    def do_POST(self) -> None:           # noqa: N802
        maybe_reload()
        u = urlparse(self.path)
        # 路径里可能有中文（/edit/明天），浏览器会做百分号编码，必须解码
        parts = [unquote(p) for p in u.path.split("/") if p]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        text = parse_qs(raw).get("body", [""])[0]

        if parts == ["routine"]:         # 保存每天固定项
            with LOCK:
                old_raw = load_routine()
                save_routine(text)
                # 今天已经录过作业的，把这次**新增**的固定项立刻补进去，
                # 免得家长改完还得等到明天才在 Kindle 上看见。
                pushed = push_routine_delta(old_raw, text, today_str())
            return self._redirect(f"routine?saved=1&pushed={pushed}")

        if len(parts) != 2 or parts[0] != "edit":
            return self._send(404, "<h1>404</h1>")

        day = norm_day(parts[1])
        form = parse_qs(raw)
        notes_raw = form.get("notes", [None])[0]
        routine_raw = form.get("routine", [None])[0]

        with LOCK:
            # 比较基线用「视图」而不是磁盘上的文件：视图里已经叠加了固定项，
            # 家长把框里的某条固定项删掉，才能判断出「这条是他特意删的」。
            old_view, _ = state_for_view(day)
            st = parse_body(text, old_view)
            for i, it in enumerate(st["items"]):
                it["id"] = i

            # 「注意事项」框：框里的每一行 + 正文框里可能残留的 > 行，合并去重。
            # 老链接（只有 body 一个框）不会带这个字段，那就保持 parse_body 的结果。
            if notes_raw is not None:
                ns = [ln.strip() for ln in
                      notes_raw.replace("\r\n", "\n").split("\n") if ln.strip()]
                for n in st.get("notes", []):
                    if n not in ns:
                        ns.append(n)
                st["notes"] = ns

            # 「每天固定项」框：模板真的改了才写回，并把模板里今天还没有的条目
            # 立刻补进当天——这就是「改完固定项，今天马上能看见」的实现。
            if routine_raw is not None:
                new_r = routine_raw.replace("\r\n", "\n").strip()
                old_r = load_routine().strip()
                if new_r != old_r:
                    save_routine(new_r)
                    r = parse_body(new_r, {"items": []})
                    _merge_items(st, r["items"], r.get("notes", []))
                    for i, it in enumerate(st["items"]):
                        it["id"] = i

            # 固定项不进正文框（它在「每天固定项」那个框里编辑），所以这里不需要
            # 再判断「哪条被他删掉了」——固定项由视图每次自动补齐，永远在
            # 「固定事项」栏显示；要删就删固定项框里的那一行。
            save_state(day, st)

        # 当前在 /edit/<日期>，退一级回到 /m/<日期>
        self._redirect(f"../m/{day}")


def main() -> None:
    global DATA_DIR
    ap = argparse.ArgumentParser(description="Kindle 可点击作业看板")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--data", default=str(Path(__file__).resolve().parent / "data"))
    args = ap.parse_args()

    DATA_DIR = Path(args.data)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"作业看板已启动：")
    print(f"  Kindle  http://<本机IP>:{args.port}/k/{today_str()}")
    print(f"  手机    http://<本机IP>:{args.port}/m/{today_str()}")
    print(f"  数据目录 {DATA_DIR}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()


