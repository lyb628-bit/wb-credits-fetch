# -*- coding: utf-8 -*-
"""index.py —— 小屏数据云函数

职责
----
定时（每 5 分钟）把热榜 / 天气 / 图池 / 美股行情 / 账户 / 积分抓下来，
写成静态托管上的 hot.json 与 credits.json，手机直接读 CDN。

为什么不是一个任务一个函数
------------------------
云开发免费版 3000 资源点/月，函数调用次数本身也是成本。做成「一个入口 +
按到期时间分发」，触发器只需一条 cron，冷启次数也最少。

时钟
----
云函数容器跑在 UTC（TENCENTCLOUD_TZ=UTC），而天气的日出日落、月相、
「今天」的判断全部依赖本地时间。必须在**任何** time 调用之前把 TZ 拨到
Asia/Shanghai，否则整块天文数据会偏 8 小时 —— 这是移植时最容易踩的坑。
"""
import json
import os
import time

# ⚠ 必须在 import wx / picpool 之前，并且要在任何 time.localtime() 之前
os.environ["TZ"] = "Asia/Shanghai"
try:
    time.tzset()
except Exception:
    pass

import astock        # noqa: E402
import fetchers      # noqa: E402
import picpool       # noqa: E402
import usparse       # noqa: E402
import wspush        # noqa: E402
import wx as wxmod   # noqa: E402

HOT_KEY = "hot.js"
CRED_KEY = "credits.js"
HOT_VAR = "__HOT"
CRED_VAR = "__CREDITS"

# 各项的刷新间隔（秒）
T_HOT = 300          # 热榜（触发器 5 分钟一趟，等于每次触发都抓）
T_WX = 1800          # 天气 30 分钟（和风免费额度按天算，48 次/天很安全）
T_QUOTE = 300        # 美股行情快照
T_CRED_LIGHT = 100   # 积分余额（summary 接口，准实时、只要 0.3 秒）
                     # 必须小于 cron 间隔（120s），否则每隔一轮就被差一点点挡掉，
                     # 实际刷新周期会变成 4 分钟而不是 2 分钟。
T_CRED_FULL = 600    # 积分明细（账单接口，上游按 5 分钟批次结算，抓勤了也没用）
PIC_RETRY_GAP = 3600  # 图池失败后 1 小时内不再重试，避免每 5 分钟空烧资源点

FUNC_TIMEOUT = 120
BUDGET = 95          # 留 25 秒余量给写盘与冷启

T0 = time.time()


def left():
    return FUNC_TIMEOUT - (time.time() - T0)


def _log(*a):
    print(*a)


# ---------------------------------------------------------------- 主流程
def main_handler(event, context):
    # 调试入口：event={"action":"net"} 只测对外网络，不碰数据
    if isinstance(event, dict) and event.get("action") == "net":
        return _probe_net()
    # 调试入口：只跑 A 股模块，把每块的成败原样带回来
    if isinstance(event, dict) and event.get("action") == "astock":
        return astock.build(left=lambda: 60)
    # 调试入口：强制重抓天气（绕过 30 分钟节流）。带 save=true 时写回线上，
    # 用于改完取数逻辑立即生效，不必等下一个节流窗口。
    if isinstance(event, dict) and event.get("action") == "weather":
        try:
            w = wxmod.fetch()
            if event.get("save"):
                h2 = wspush.get_js(HOT_KEY, {}) or {}
                m2 = h2.get("meta") or {}
                h2["weather"] = w
                m2["wxAt"] = int(time.time())
                m2["ts"] = int(time.time())
                h2["meta"] = m2
                h2["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
                h2["updatedTs"] = int(time.time())
                wspush.put_js(HOT_KEY, h2, HOT_VAR, timeout=20)
            return {"ok": True, "src": w.get("src"), "saved": bool(event.get("save")),
                    "moonPhase": w.get("moonPhase"),
                    "moonIllum": w.get("moonIllum"), "moonAge": w.get("moonAge"),
                    "moonrise": w.get("moonrise"), "moonset": w.get("moonset"),
                    "sunrise": w.get("sunrise"), "sunset": w.get("sunset")}
        except Exception as e:
            return {"ok": False, "err": str(e)[:200]}

    # T0 必须在每次调用时重置：容器复用（热启动）不会重新执行模块顶层代码，
    # 沿用上一次的 T0 会让 left() 变成负数，所有步骤被误判成「预算不足」而跳过。
    global T0
    T0 = time.time()

    # credits 模块里的 cookie 也是模块级缓存，同样要每次调用清掉。
    # 不清的话：cookie 更新后，热容器仍拿上一次的旧 cookie 去请求，
    # 上游照样回 401，于是「推了新 cookie 却还是 AUTH_EXPIRED」，
    # 只能等容器回收 —— 上一次排查就是在这里绕了一圈。
    try:
        import credits as _cr
        _cr._cookie_cache["v"] = None
    except Exception:
        pass

    now = int(time.time())
    today = time.strftime("%Y-%m-%d")
    log = []

    hot = wspush.get_js(HOT_KEY, {}) or {}
    meta = hot.get("meta") or {}
    changed = False

    # ---------- 0. 积分：两档抓取 ----------
    # 余额走 get-user-resource-summary，是准实时的（实测：一轮对话刚结束，
    # 三分钟内余额掉了 5.76，而明细则一条没多）；明细走账单接口，
    # 上游按 5 分钟批次结算、还要再滞后十几分钟，抓再勤也出不来新数据。
    # 所以余额勤抓（T_CRED_LIGHT），明细按 10 分钟抓（T_CRED_FULL）。
    # 这块必须排在最前面：以前它在 handler 末尾且带 left()>20 的门槛，
    # 前面把 120 秒预算吃光时整块被静默跳过，积分就要再等一整个周期。
    cred_note = ""
    prev_c = {}
    try:
        prev_c = wspush.get_js(CRED_KEY, {}) or {}
        last_any = int(prev_c.get("updatedTs") or 0)
        last_full = int(prev_c.get("fullTs") or 0)
        if left() > 30:
            if now - last_full >= T_CRED_FULL:
                c = credits_fetch()
                c["fullTs"] = now
                c["updatedTs"] = now
                wspush.put_js(CRED_KEY, c, CRED_VAR, timeout=20)
                cred_note = "积分 %.2f / 今日 %.2f" % (c["balance"], c["todayUsed"])
            elif now - last_any >= T_CRED_LIGHT:
                c = credits_light(prev_c)
                c["updatedTs"] = now
                wspush.put_js(CRED_KEY, c, CRED_VAR, timeout=20)
                cred_note = "积分(余额) %.2f" % c["balance"]
    except Exception as e:
        msg = str(e)
        code = "NO_COOKIE" if "NO_COOKIE" in msg else (
            "AUTH_EXPIRED" if "AUTH_EXPIRED" in msg else msg[:80])
        try:
            bad = dict(prev_c)
            bad["ok"] = False
            bad["err"] = code
            bad["errAt"] = time.strftime("%Y-%m-%d %H:%M")
            bad["updatedTs"] = now
            wspush.put_js(CRED_KEY, bad, CRED_VAR, timeout=20)
        except Exception:
            pass
        cred_note = "积分失败: " + code

    # ---------- 1. 图池：占用整次调用，跑完就返回 ----------
    # 图池要下载二十多张图，和热榜挤在同一次调用里必然有一方被预算挡掉。
    # 热榜推迟 5 分钟没人察觉，图池今天错过就得等明天，所以图池优先独占。
    pic_day = meta.get("picDay") or ""
    pic_fail_at = int(meta.get("picFailAt") or 0)
    if pic_day != today and (now - pic_fail_at > PIC_RETRY_GAP):
        try:
            pool, images, tr, dropped = picpool.build(
                prev_pool=hot.get("picPool") or [], prev_hot=hot)
            if pool:
                for key, data in images.items():
                    try:
                        wspush.put(key, data, "image/jpeg", timeout=25)
                    except Exception as e:
                        log.append("put %s: %s" % (key, str(e)[:40]))
                for nid in dropped:
                    wspush.delete("pics/%s.jpg" % nid)
                hot["picPool"] = pool
                hot["pic"] = pool[0]
                hot["trCache"] = tr
                meta["picDay"] = today
                meta.pop("picFailAt", None)
                log.append("图池 %d 张，删旧 %d 张" % (len(pool), len(dropped)))
            else:
                meta["picFailAt"] = now
                log.append("图池构建为空，1 小时后再试")
        except Exception as e:
            meta["picFailAt"] = now
            log.append("图池失败: %s" % str(e)[:100])

        meta["ts"] = now
        hot["meta"] = meta
        hot["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        hot["updatedTs"] = now
        try:
            wspush.put_js(HOT_KEY, hot, HOT_VAR, timeout=20)
        except Exception as e:
            log.append("写 hot.json 失败: %s" % str(e)[:80])
        _log(" | ".join(log))
        return {"ok": True, "stage": "pic", "used": round(time.time() - T0, 2),
                "log": log, "left": round(left(), 1)}

    # ---------- 2. A 股行情（第 2 页的基线：指数/自选/板块/涨跌榜/分时）----------
    # 排在热榜之前：热榜一抓就是几十秒，以前 A 股在它后面，预算被吃掉后整块跳过，
    # 表现是「开盘了板块榜还是昨天的」而热榜却是新的。A 股整套实测只要 5.5 秒。
    # 只在交易时段刷新 —— 收盘后数据不再变化，频繁重抓纯属烧资源点。
    # 但首次部署（hot 里还没有 astock）无论什么时段都要抓一次，否则页面一片空白。
    if left() > 22 and (astock.market_open() or not hot.get("astock")):
        try:
            prev_a = hot.get("astock") or {}
            a = astock.build(left=left)
            # A 股一次要打二十来个接口，机房 IP 偶尔有一两个被断连。
            # 缺哪块就沿用上一轮的值 —— 十有八九只是差几秒的旧价格，
            # 远好过页面某个榜单整块变成「暂无数据」。
            reused = []
            for k in ("idx", "watch", "up", "down", "srup", "srdn", "trends"):
                if not a.get(k) and prev_a.get(k):
                    a[k] = prev_a[k]
                    reused.append(k)
            # 分时是逐档的，可能只掉一档：按索引补，别整块覆盖
            cur_tr, prev_tr = a.get("trends"), prev_a.get("trends") or []
            if cur_tr and len(prev_tr) == len(cur_tr):
                fixed = [c if c else prev_tr[i] for i, c in enumerate(cur_tr)]
                if fixed != cur_tr:
                    a["trends"] = fixed
                    reused.append("trends档")
            if reused:
                a["reuse"] = reused
            hot["astock"] = a
            meta["astockAt"] = now
            changed = True
            head = (a.get("idx") or [{}])[0]
            log.append("A股 %s %.2f%% / 板块 %d+%d / 分时 %d 档%s" % (
                head.get("name") or "--", head.get("pct") or 0,
                len(a.get("up") or []), len(a.get("down") or []),
                len([t for t in (a.get("trends") or []) if t]),
                (" / 沿用 " + ",".join(reused)) if reused else ""))
        except Exception as e:
            log.append("A股失败: %s" % str(e)[:90])

    # ---------- 3. 热榜 ----------
    if now - int(meta.get("hotAt") or 0) >= T_HOT and left() > 35:
        try:
            h, heros, note = fetchers.refresh_hot(prev_hot=hot.get("hot") or {})
            hot["hot"] = h
            # 榜首配图：文件名固定，靠页面的 ?t= 时间戳破缓存
            for key, data in heros.items():
                try:
                    wspush.put("pics/hero_%s.jpg" % key, data, "image/jpeg", timeout=20)
                    if h.get(key):
                        h[key][0]["img"] = "pics/hero_%s.jpg" % key
                except Exception:
                    pass
            meta["hotAt"] = now
            changed = True
            log.append("热榜 " + " ".join("%s:%s" % (k, v) for k, v in note.items()))
        except Exception as e:
            log.append("热榜失败: %s" % str(e)[:100])

    # ---------- 4. 天气 ----------
    if now - int(meta.get("wxAt") or 0) >= T_WX and left() > 25:
        try:
            hot["weather"] = wxmod.fetch()
            meta["wxAt"] = now
            changed = True
            w = hot["weather"]
            log.append("天气 %d°%s / %s %s" % (w["temp"], w["text"], w["city"], w.get("aqiCat") or "--"))
        except Exception as e:
            log.append("天气失败: %s" % str(e)[:80])

    # ---------- 5. 美股：账户（md 变了才解析）+ 行情快照 ----------
    try:
        acc_md = wspush.get_text("cfg/us_account.md")
        led_md = wspush.get_text("cfg/us_ledger.md")
        if acc_md and led_md:
            h = _hash(acc_md + led_md)
            if h != meta.get("usMdHash"):
                review = wspush.get_text("cfg/us_review.html")
                review_name = (wspush.get_text("cfg/us_review_name.txt") or "").strip()
                acct = usparse.build(acc_md, led_md, review, review_name)
                hot["usAccount"] = acct
                meta["usMdHash"] = h
                changed = True
                log.append("美股账户 %d 只 · 现金 %.2f" % (len(acct["pos"]), acct["cash"]))
        else:
            log.append("美股：缺少 cfg/us_account.md 或 us_ledger.md")
    except Exception as e:
        log.append("美股账户失败: %s" % str(e)[:100])

    if now - int(meta.get("quoteAt") or 0) >= T_QUOTE and left() > 15:
        try:
            pos = ((hot.get("usAccount") or {}).get("pos")) or []
            if pos:
                q = usparse.quotes(pos)
                if q:
                    hot["quote"] = q
                    hot["quoteAt"] = now
                    meta["quoteAt"] = now
                    changed = True
                    log.append("行情 %d 个标的最低价 %.2f" % (len(q), min(x["p"] for x in q.values())))
        except Exception as e:
            log.append("行情失败: %s" % str(e)[:80])


    # ---------- 落盘 hot.json ----------
    if changed:
        meta["ts"] = now
        hot["meta"] = meta
        hot["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        hot["updatedTs"] = now
        try:
            wspush.put_js(HOT_KEY, hot, HOT_VAR, timeout=20)
        except Exception as e:
            log.append("写 hot.json 失败: %s" % str(e)[:80])

    if cred_note:
        log.append(cred_note)

    _log(" | ".join(log) or "无事可做")
    return {"ok": True, "used": round(time.time() - T0, 2), "log": log,
            "left": round(left(), 1)}


def _hash(s):
    import hashlib
    return hashlib.md5(s.encode("utf-8")).hexdigest()[:16]


def credits_fetch():
    import credits
    return credits.fetch()


def credits_light(prev):
    """只刷余额与套餐，明细原样带过去。"""
    import credits
    return credits.fetch_summary(prev)


def _probe_net():
    """逐项探测云函数能否访问外部接口，定位「Remote end closed」这类失败到底是
    目标站拒绝、TLS 问题，还是根本没出去。"""
    import socket
    import urllib.error
    import urllib.request

    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")
    targets = [
        ("东财-https", "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                       "&fields=f2,f3,f12,f14,f18&secids=105.MSFT,100.DJIA"),
        ("东财-http", "http://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                      "&fields=f2,f3,f12,f14,f18&secids=105.MSFT,100.DJIA"),
        ("东财-82", "https://82.push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
                    "&fields=f2,f3,f12,f14,f18&secids=105.MSFT,100.DJIA"),
        ("微博", "https://weibo.com/ajax/side/hotSearch"),
        ("必应", "https://cn.bing.com/search?q=test&format=rss"),
        ("和风", "https://mr487qhfye.re.qweatherapi.com/v7/weather/now"
                 "?location=101280601&key=" + wxmod.KEY),
        ("workbuddy", "https://www.workbuddy.cn"),
    ]
    out = []
    for name, url in targets:
        t = time.time()
        rec = {"name": name}
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read()
                rec.update(ok=True, code=r.status, n=len(body),
                           head=body[:60].decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            rec.update(ok=False, code=e.code, err=("HTTP %s" % e.code))
        except Exception as e:
            rec.update(ok=False, code=0, err="%s: %s" % (type(e).__name__, str(e)[:90]))
            try:
                rec["ip"] = socket.gethostbyname(url.split("/")[2])
            except Exception:
                rec["ip"] = "DNS失败"
        rec["ms"] = round((time.time() - t) * 1000)
        out.append(rec)
    return {"action": "net", "results": out}
