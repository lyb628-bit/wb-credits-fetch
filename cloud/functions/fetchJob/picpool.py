# -*- coding: utf-8 -*-
"""picpool.py —— 每日一图图池（云函数版）

和本地版的三个关键差异
----------------------
1. **先取 URL，选中再下载**。本地版是「抓一张存一张，靠文件大小判断好坏」，
   云端 24 张串行下载轻松超过 60 秒；改成两段式后只下真正要播的那批，再并发拉取。
2. **尺寸降一档**。页面是 800×360，1920px 的图属于纯浪费——ArchDaily 从
   large(1~4MB) 换 medium，必应从 1920 换 1280，ESA 从 screen 换 news。
3. **池子固定 24 张，旧的删掉**。静态托管免费额度只有 1GB，若按天累积，
   一年就是 2GB+。每次重建时比对新旧池，把出局的图从 COS 删掉，占用恒定。

页面拿到的是整个池子的元数据，本地 90 秒轮换一张 —— 这样手机端换图不发请求。
"""
import html
import json
import random
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import fetchers

UA = fetchers.UA
fetch = fetchers.fetch

CYCLE = 24                      # 每轮播放张数
SRC_W = {"bing": 3, "ad": 2, "nasa": 3, "fox": 2, "esa": 2}
MIN_BYTES = 25000               # 低于这个基本是占位图/防盗链的空白图
TR_CACHE_MAX = 400              # 翻译缓存条数上限，避免 hot.json 无限膨胀


# ---------------------------------------------------------------- 翻译
def _tr_load(prev):
    tr = (prev or {}).get("trCache") or {}
    if not isinstance(tr, dict):
        return {}
    return tr


def translate(text, cache, quota_out):
    """MyMemory 免费翻译。quota_out 为当天日期串时说明配额用完，直接放弃。"""
    import time
    text = (text or "").strip()
    if not text:
        return ""
    if text in cache:
        return cache[text]
    if quota_out == time.strftime("%Y-%m-%d"):
        return ""
    try:
        raw = fetch("https://api.mymemory.translated.net/get?langpair=en|zh-CN&q="
                    + urllib.parse.quote(text[:480]), timeout=12)
        d = json.loads(raw)
        out = (d.get("responseData") or {}).get("translatedText", "")
        if d.get("quotaFinished") or (out and ("MYMEMORY WARNING" in out or "LIMIT" in out.upper())):
            return ""
        out = out.strip()
        if out:
            cache[text] = out
        return out
    except Exception:
        return ""


def _clean_desc(desc):
    desc = re.sub(r"Release Date[^\n]*", "", desc or "")
    desc = re.sub(r"\s+", " ", desc).strip()
    m = re.match(r"(.{60,320}?[.!?])\s([A-Z].{40,240}?[.!?])", desc)
    if m:
        return m.group(1) + " " + m.group(2)
    return desc[:300]


# ---------------------------------------------------------------- 各源：只产出候选，不下载
def cand_bing():
    """必应每日一图：中文说明自带，可回溯 8 天"""
    out = []
    try:
        d = json.loads(fetch("https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=8&mkt=zh-CN",
                             timeout=15))
    except Exception:
        return out
    for im in d.get("images") or []:
        date = im.get("startdate") or ""
        base = im.get("urlbase") or ""
        if not date or not base:
            continue
        cn = (im.get("copyright") or "").strip()
        credit = ""
        m = re.search(r"[（(]\s*©([^)）]*)[)）]\s*$", cn)
        if m:
            credit = "©" + m.group(1).strip()
            cn = cn[:m.start()].strip(" ，,")
        # 1280×720 对 800×360 的屏足够，比 1920 省一半流量
        out.append({"nid": "bing_" + date, "s": "bing",
                    "u": "https://www.bing.com" + base + "_1280x720.jpg",
                    "t_cn": cn or "今日一图", "en": "",
                    "p_cn": credit, "p_en": "",
                    "src": "必应每日一图 · %s/%s" % (date[4:6], date[6:8])})
    return out


def cand_archdaily():
    """ArchDaily 中文版：取 medium_jpg（750px），原来 large_jpg 单张 1~4MB"""
    out = []
    try:
        s = fetch("https://www.archdaily.com/zh", timeout=25).decode("utf-8", "replace")
    except Exception:
        return out
    pat = re.compile(r'<a[^>]+href="(/zh/(\d+)/[^"\'#?]+)[^"]*"[^>]*?title="([^"]{4,140})"[^>]*>', re.S)
    seen = set()
    for m in pat.finditer(s):
        try:
            title = html.unescape(m.group(3)).strip()
            if title in seen:
                continue
            seen.add(title)
            seg = s[m.end():m.end() + 1600]
            im = re.search(r'https://images\.adsttc\.com/media/images/[^"\s]+?\.(?:jpg|jpeg|webp)', seg)
            if not im:
                continue
            url = re.sub(r"/(newsletter|large_jpg|thumb_jpg|mini_jpg)/", "/medium_jpg/", im.group(0))
            name, _, office = title.partition(" / ")
            out.append({"nid": "ad_" + m.group(2), "s": "ad", "u": url,
                        "t_cn": name.strip(), "en": office.strip(),
                        "p_cn": "", "p_en": "", "src": "ArchDaily 中文版"})
        except Exception:
            continue
        if len(out) >= 8:
            break
    return out


def cand_fox():
    """福克斯：media:content 把尺寸段换 1024/576（原 1920/1080 偏大）"""
    out = []
    feeds = (("科学", "https://moxie.foxnews.com/google-publisher/science.xml", 4),
             ("要闻", "https://moxie.foxnews.com/google-publisher/latest.xml", 2))
    for tag, url, per in feeds:
        try:
            s = fetch(url, timeout=20).decode("utf-8", "replace")
        except Exception:
            continue
        got = 0
        for it in re.findall(r"<item>(.*?)</item>", s, re.S):
            if got >= per:
                break
            try:
                t = re.search(r"<title>(.*?)</title>", it, re.S)
                d = re.search(r"<description>(.*?)</description>", it, re.S)
                g = re.search(r"<guid[^>]*>(.*?)</guid>", it, re.S)
                mc = re.search(r'<media:content[^>]+url="([^"]+)"', it)
                if not (t and mc):
                    continue
                title = html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).strip()
                img = re.sub(r"/\d+/\d+/(?=[^/]+\.(?:jpg|jpeg|png))", "/1024/576/",
                             html.unescape(mc.group(1)))
                slug = (g.group(1) if g else title).strip("/").split("/")[-1]
                desc = html.unescape(d.group(1)) if d else ""
                desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc)).strip()
                out.append({"nid": "fox_" + re.sub(r"[^a-z0-9]+", "_", slug.lower())[:40].strip("_"),
                            "s": "fox", "u": img, "t_cn": "", "en": title,
                            "p_cn": "", "p_en": desc, "src": "福克斯新闻 · " + tag})
                got += 1
            except Exception:
                continue
    return out


def cand_esa():
    """ESA 哈勃图库：news 尺寸（screen 是巨图）"""
    out = []
    try:
        s = fetch("https://esahubble.org/images/feed/", timeout=20).decode("utf-8", "replace")
    except Exception:
        return out
    for it in re.findall(r"<item>(.*?)</item>", s, re.S):
        if len(out) >= 6:
            break
        try:
            t = re.search(r"<title>(.*?)</title>", it, re.S)
            d = re.search(r"<description>(.*?)</description>", it, re.S)
            if not (t and d):
                continue
            m = re.search(r"cdn\.esahubble\.org/archives/images/(?:news|screen|large)/"
                          r"([\w.-]+\.(?:jpg|jpeg|png))", html.unescape(d.group(1)))
            if not m:
                continue
            fname = m.group(1)
            out.append({"nid": "esa_" + re.sub(r"[^a-z0-9]+", "_", fname.rsplit(".", 1)[0].lower()).strip("_"),
                        "s": "esa",
                        "u": "https://cdn.esahubble.org/archives/images/news/" + fname,
                        "t_cn": "", "en": html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).strip(),
                        "p_cn": "", "p_en": "", "src": "ESA 图库"})
        except Exception:
            continue
    return out


def cand_nasa(limit=10):
    """NASA 图库：medium 尺寸优先"""
    out = []
    queries = ["nebula", "galaxy", "saturn", "mars surface", "earth from space",
               "aurora", "comet", "milky way", "hubble deep field", "jupiter"]
    random.shuffle(queries)
    for q in queries[:4]:
        if len(out) >= limit:
            break
        try:
            raw = fetch("https://images-api.nasa.gov/search?q=%s&media_type=image&page_size=20&page=%d"
                        % (urllib.parse.quote(q), random.randint(1, 40)), timeout=15)
            items = json.loads(raw)["collection"]["items"]
            random.shuffle(items)
        except Exception:
            continue
        for it in items:
            if len(out) >= limit:
                break
            try:
                m = it["data"][0]
                desc = _clean_desc(m.get("description"))
                if len(desc) < 60 or len(m.get("title", "")) < 8:
                    continue
                nid = m["nasa_id"]
                out.append({"nid": "nasa_" + re.sub(r"[^a-z0-9]+", "_", nid.lower())[:50],
                            "s": "nasa",
                            "u": "https://images-assets.nasa.gov/image/%s/%s~medium.jpg" % (nid, nid),
                            "t_cn": "", "en": m["title"],
                            "p_cn": "", "p_en": desc,
                            "src": "NASA %s · %s" % (m.get("center", ""), (m.get("date_created") or "")[:10])})
            except Exception:
                continue
    return out


# ---------------------------------------------------------------- 选片与下载
def build_order(cands):
    """按权重平滑交错，一轮内不重复。

    用 nginx smooth WRR 的思路逐张选「欠账最多」的源，整轮都在换源，
    不会出现后半段全是同一种图的长串。
    """
    buckets = {}
    for i, p in enumerate(cands):
        buckets.setdefault(p.get("s", "nasa"), []).append(i)
    for v in buckets.values():
        random.shuffle(v)
    total_w = sum(SRC_W.get(k, 1) for k in buckets) or 1
    queues = {}
    for k, lst in buckets.items():
        q = max(1, int(round(CYCLE * SRC_W.get(k, 1) / total_w)))
        q = min(q, len(lst))
        queues[k] = lst[:q]
    cur = {k: 0 for k in queues}
    seq = []
    while queues:
        for k in cur:
            cur[k] += SRC_W.get(k, 1)
        best = max(cur.values())
        k = random.choice([x for x in cur if cur[x] == best])
        seq.append(queues[k].pop())
        cur[k] -= sum(SRC_W.get(x, 1) for x in cur)
        if not queues[k]:
            del queues[k]
            cur.pop(k, None)
            for x in cur:
                cur[x] = 0
    return seq


def _download(item):
    """下载单张，返回 (item, bytes) 或 None"""
    try:
        data = fetch(item["u"], timeout=12)
        if len(data) >= MIN_BYTES:
            return item, data
    except Exception:
        pass
    return None


def build(prev_pool=None, prev_hot=None, pool_size=CYCLE):
    """构建当天图池。

    返回 (pool_meta, images{key: bytes}, tr_cache, dropped_nids)
      pool_meta  —— 写进 hot.json 的条目（含本地轮换要用的字段）
      images     —— 待上传到静态托管的 {cos_key: bytes}
      dropped    —— 上一轮有、这一轮没有的 nid，调用方负责从 COS 删掉

    时间预算：云函数 120 秒硬超时，这里必须控制在 30 秒上下。
    所以三处并发 —— 抓候选、下图片、跑翻译。串行版本实测 68 秒，
    其中光 19 条翻译就要 28 秒。
    """
    # 1) 五个源并发抓候选
    srcs = (cand_bing, cand_archdaily, cand_fox, cand_esa, cand_nasa)
    cands = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        for got in ex.map(lambda f: _safe(f), srcs):
            cands.extend(got)

    if not cands:
        return (prev_pool or []), {}, {}, []

    order = build_order(cands)
    picked = [cands[i] for i in order[:pool_size]]

    # 2) 并发下载（并发 12、超时 12 秒：8/20 的组合实测会顶到 60 秒）
    results = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for r in ex.map(_download, picked):
            if r:
                results.append(r)

    if not results:
        return (prev_pool or []), {}, {}, []

    # 3) 翻译：先收集去重，再一次性并发翻，避免逐张等待
    tr = _tr_load(prev_hot)
    todo = set()
    for item, _data in results:
        if not item.get("t_cn") and item.get("en"):
            todo.add(item["en"])
        if not item.get("p_cn") and item.get("p_en"):
            todo.add(item["p_en"][:150])
    todo = [x for x in todo if x and x not in tr]
    if todo:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for text, out in zip(todo, ex.map(lambda s: _tr_once(s), todo)):
                if out:
                    tr[text] = out

    pool, images = [], {}
    for item, data in results:
        t_cn = item.get("t_cn") or tr.get(item.get("en") or "", "")
        p_cn = item.get("p_cn") or tr.get((item.get("p_en") or "")[:150], "")
        key = "pics/%s.jpg" % item["nid"]
        images[key] = data
        pool.append({"nid": item["nid"], "s": item.get("s", "nasa"),
                     "img": key, "t_cn": t_cn or item.get("en", ""),
                     "en": item.get("en", ""), "p_cn": p_cn,
                     "p_en": (item.get("p_en") or "")[:300],
                     "src": item.get("src", "")})

    # 轮转顺序按下载成功的实际条目重排，保持源交错
    by_nid = {p["nid"]: p for p in pool}
    seq = [cands[i]["nid"] for i in order if cands[i]["nid"] in by_nid]
    seen, final = set(), []
    for nid in seq:
        if nid not in seen:
            seen.add(nid)
            final.append(by_nid[nid])
    for p in pool:                       # 兜底：补上顺序表漏掉的
        if p["nid"] not in seen:
            final.append(p)

    # 翻译缓存瘦身，只留当前池子用到的，防止 hot.json 越来越大
    keep = {}
    for p in final:
        for k in (p.get("en"), (p.get("p_en") or "")[:150]):
            if k and k in tr:
                keep[k] = tr[k]
    if len(keep) > TR_CACHE_MAX:
        keep = dict(list(keep.items())[-TR_CACHE_MAX:])

    old = {p.get("nid") for p in (prev_pool or [])}
    dropped = [n for n in old if n and n not in seen]
    return final, images, keep, dropped


def _safe(fn):
    try:
        return fn()
    except Exception:
        return []


def _tr_once(text):
    """单条翻译，给并发池用（translate 内部会带配额判断，这里只要结果）"""
    try:
        raw = fetch("https://api.mymemory.translated.net/get?langpair=en|zh-CN&q="
                    + urllib.parse.quote(text[:480]), timeout=10)
        d = json.loads(raw)
        out = (d.get("responseData") or {}).get("translatedText", "")
        if d.get("quotaFinished") or (out and ("MYMEMORY WARNING" in out or "LIMIT" in out.upper())):
            return ""
        return out.strip()
    except Exception:
        return ""
