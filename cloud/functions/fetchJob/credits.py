# -*- coding: utf-8 -*-
"""credits.py —— 积分余额与消耗明细（云函数版）

登录态从静态托管的 cfg/cookie.txt 读，cookie 过期时页面会显示「登录态失效」，
由本机重新跑 tools/wb_login.py 后再 push_cloud.py 推一次即可。

**和本地版的取舍**：push_data.py 会读本机 workbuddy.db，把 requestId 映射成
「会话标题 / 模型 / 是否自动化任务」。云端没有这个库，所以 push_cloud.py
会把这张映射表导成 cfg/meta.json 一起上传（只保留近 3 天，否则文件会越来越大）。
读取失败就降级成「会话对话 / 上下文压缩」这类用途名，面板不会因此空掉。
"""
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import wspush

BASE = "https://www.workbuddy.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

PURPOSE_NAMES = {
    "conversation": "会话对话",
    "conversation_topic": "会话标题",
    "context_summary_max_token": "上下文压缩",
    "automated_task": "自动化任务",
    "automation": "自动化任务",
    "auto_task": "自动化任务",
    "scheduled_task": "定时任务",
    "workflow": "工作流",
}

_cookie_cache = {"v": None}


def _cookie():
    if _cookie_cache["v"] is not None:
        return _cookie_cache["v"]
    txt = wspush.get_text("cfg/cookie.txt").strip()
    _cookie_cache["v"] = txt or ""
    return _cookie_cache["v"]


def _meta():
    """requestId → {task, model, auto}；缺失时返回空字典"""
    try:
        txt = wspush.get_text("cfg/meta.json")
        if not txt:
            return {}
        d = json.loads(txt)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def clean_text(s):
    """把 <image_local_path>C:\\... 之类的噪声去掉，留可读文字"""
    raw = s or ""
    had_img = "<image_local_path>" in raw
    s = re.sub(r"<image_local_path>[^<]*</image_local_path>?", " ", raw)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[A-Za-z]:\\[^\s]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s and had_img:
        return "图片输入"
    return s


def _headers():
    cookie = _cookie()
    if not cookie:
        raise RuntimeError("NO_COOKIE")
    return {
        "Cookie": cookie,
        "Content-Type": "application/json",
        "User-Agent": UA,
        "Referer": BASE + "/profile/plans-usage",
        "Origin": BASE,
        "Accept": "application/json, text/plain, */*",
    }


def _post(path, body, timeout=25):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers=_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("AUTH_EXPIRED")
        raise
    if d.get("code") not in (0, None):
        raise RuntimeError("接口异常：%s %s" % (d.get("code"), d.get("msg")))
    return d.get("data") or {}


def _query_usage(day_start, day_end, page_size=100):
    out, page = [], 1
    while page <= 10:
        d = _post("/billing/meter/get-user-request-usage", {
            "startTime": day_start, "endTime": day_end,
            "pageNum": page, "pageSize": page_size})
        rows = d.get("data") or []
        total = int(d.get("total") or 0)
        out.extend(rows)
        if not rows or len(out) >= total:
            break
        page += 1
    return out


def fetch():
    now = datetime.now()
    today_s = now.strftime("%Y-%m-%d 00:00:00")
    today_e = now.strftime("%Y-%m-%d 23:59:59")
    yday = now - timedelta(days=1)
    y_s = yday.strftime("%Y-%m-%d 00:00:00")
    y_e = yday.strftime("%Y-%m-%d 23:59:59")

    summary = _post("/billing/meter/get-user-resource-summary", {})
    balance = float(summary.get("TotalCredits") or 0)
    quota = sum(float(p.get("CycleTotalCapacity") or 0) for p in summary.get("Packages") or [])

    rows = _query_usage(today_s, today_e)
    meta = _meta()
    hour_key = now.strftime("%Y-%m-%d %H")

    records, tmap = [], {}
    hour_used, max_single = 0.0, 0.0
    for it in rows:
        credit = float(it.get("credit") or 0)
        t = str(it.get("requestTime") or "")
        purpose = it.get("agentPurpose") or ""
        info = meta.get(it.get("requestId") or "") or {}
        raw_task = info.get("task") or ""
        sys_purpose = purpose in ("context_summary_max_token", "conversation_topic")
        if sys_purpose:
            task = "系统开销"
            disp = raw_task or PURPOSE_NAMES.get(purpose, "系统开销")
        elif raw_task:
            task = disp = raw_task
        else:
            task = disp = PURPOSE_NAMES.get(purpose, "其他")

        records.append({
            "time": t[11:16] if len(t) >= 16 else "--:--",
            "task": disp[:22],
            "title": clean_text(it.get("inputTrunc") or it.get("input") or "")[:60] or "—",
            "model": it.get("model") or "",
            "credits": round(credit, 2),
        })

        hour_used += credit if t[:13] == hour_key else 0
        max_single = max(max_single, credit)

        slot = tmap.setdefault(task, {"credits": 0.0, "count": 0, "model": "", "auto": False})
        slot["credits"] += credit
        slot["count"] += 1
        slot["model"] = it.get("model") or slot["model"]
        slot["auto"] = slot["auto"] or bool(info.get("auto"))

    records.sort(key=lambda r: r["time"], reverse=True)
    tasks = [{"task": k, "credits": round(v["credits"], 2), "count": v["count"],
              "model": v["model"], "auto": v["auto"]}
             for k, v in sorted(tmap.items(), key=lambda x: -x[1]["credits"])]

    packages = []
    for g in summary.get("CreditGroups") or []:
        total = float(g.get("CycleTotalCapacity") or 0)
        if total <= 0:
            continue
        packages.append({"name": g.get("Name") or g.get("Kind") or "积分包",
                         "total": round(total, 2),
                         "remain": round(float(g.get("CycleRemainCapacity") or 0), 2),
                         "used": round(float(g.get("CycleUsedCapacity") or 0), 2)})

    yesterday = _query_usage(y_s, y_e, page_size=200)
    yesterday_used = round(sum(float(x.get("credit") or 0) for x in yesterday), 2)

    # 最新一条账单的绝对时刻。页面用它显示「截至 09:10」——
    # 余额是实时的，明细则要等上游按 5 分钟批次结算，两者的新鲜度不是一回事。
    bill_ts = 0
    for it in rows:
        t = str(it.get("requestTime") or "")
        try:
            bill_ts = max(bill_ts, int(datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S").timestamp()))
        except Exception:
            pass

    return {
        "balance": round(balance, 2),
        "quota": round(quota, 2),
        "todayUsed": round(sum(r["credits"] for r in records), 2),
        "yesterdayUsed": yesterday_used,
        "hourUsed": round(hour_used, 2),
        "maxSingle": round(max_single, 2),
        "packages": packages,
        "tasks": tasks,
        "records": records,
        "billTs": bill_ts,
        "updatedAt": now.astimezone().isoformat(timespec="seconds"),
        "ok": True,
    }


def fetch_summary(prev=None):
    """只刷余额与套餐 —— 每 2 分钟跑一次的那一档。

    余额走 get-user-resource-summary，是准实时的：实测一轮对话刚结束，
    三分钟内余额就掉了 5.76，而同期明细则一条没多。明细走账单接口，
    上游按 5 分钟批次结算、还要再滞后十几分钟，抓再勤也出不来新数据。
    所以两档分开：余额勤抓，明细按 10 分钟抓。
    """
    prev = dict(prev or {})
    summary = _post("/billing/meter/get-user-resource-summary", {})
    prev["balance"] = round(float(summary.get("TotalCredits") or 0), 2)
    prev["quota"] = round(sum(float(p.get("CycleTotalCapacity") or 0)
                             for p in summary.get("Packages") or []), 2)
    packages = []
    for g in summary.get("CreditGroups") or []:
        total = float(g.get("CycleTotalCapacity") or 0)
        if total <= 0:
            continue
        packages.append({"name": g.get("Name") or g.get("Kind") or "积分包",
                         "total": round(total, 2),
                         "remain": round(float(g.get("CycleRemainCapacity") or 0), 2),
                         "used": round(float(g.get("CycleUsedCapacity") or 0), 2)})
    if packages:
        prev["packages"] = packages
    prev["updatedAt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    prev["ok"] = True
    prev.pop("err", None)
    return prev
