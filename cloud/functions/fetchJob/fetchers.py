# -*- coding: utf-8 -*-
"""fetchers.py —— 四榜热榜抓取 + 榜首增强（云函数版）

从 hot_fetch.py 移植。和本地版的唯一区别是**图片不再落盘**：
bing_img() 返回 bytes，由调用方决定是否上传到静态托管。
"""
import html
import json
import re
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from urllib.request import HTTPCookieProcessor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

# 抖音不下发 ttwid cookie 会直接 403，进程内保活即可（冷启重建无妨）
_DY_OPENER = urllib.request.build_opener(HTTPCookieProcessor(CookieJar()))


def fetch(url, headers=None, timeout=12, opener=None):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    src = opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)
    return src.read()


# ---------------------------------------------------------------- 微博
def hot_weibo():
    d = json.loads(fetch("https://weibo.com/ajax/side/hotSearch",
                         {"Referer": "https://weibo.com"}))
    out = []
    for it in d["data"]["realtime"][:10]:
        word = it.get("word") or it.get("note") or ""
        if not word:
            continue
        out.append({"t": word, "tag": it.get("label_name") or "", "v": it.get("num", 0)})
    return out


# ---------------------------------------------------------------- 抖音
def hot_douyin():
    try:
        fetch("https://www.douyin.com/hot", opener=_DY_OPENER)
    except Exception:
        pass
    d = json.loads(fetch(
        "https://www.douyin.com/aweme/v1/web/hot/search/list/?source=6&pc_client_type=1",
        {"Referer": "https://www.douyin.com/hot"}, opener=_DY_OPENER))
    out = []
    for it in d.get("data", {}).get("word_list", [])[:10]:
        w = it.get("word") or ""
        if not w:
            continue
        cover = (it.get("word_cover") or {}).get("url_list") or []
        out.append({"t": w, "tag": "", "v": it.get("hot_value", 0),
                    "cover": cover[0] if cover else ""})
    return out


# ---------------------------------------------------------------- 知乎
_ZH_LABEL = {"boiling": "沸", "hot": "热", "new": "新", "recommend": "荐", "follow": "追"}


def hot_zhihu():
    d = json.loads(fetch("https://api.zhihu.com/topstory/hot-list?limit=10"))
    out = []
    for it in d.get("data", [])[:10]:
        t = it.get("target", {})
        title = re.sub(r"<[^>]+>", "", t.get("title") or "")
        lab = (it.get("card_label") or {}).get("type")
        out.append({"t": title, "tag": _ZH_LABEL.get(lab, ""),
                    "v": it.get("detail_text", ""), "abs": (t.get("excerpt") or "")[:140]})
    return out


# ---------------------------------------------------------------- 虎扑
def hot_hupu():
    raw = fetch("https://bbs.hupu.com/hot").decode("utf-8", "ignore")
    titles = re.findall(r'class="t-title"[^>]*>([^<]{4,80})<', raw)
    labels = re.findall(r'class="t-label[^"]*"[^>]*>\s*<[^>]*>([^<]{1,6})<', raw)
    replies = re.findall(r'class="t-replies"[^>]*>([^<]{1,12})<', raw)
    out = []
    for i, t in enumerate(titles[:10]):
        t = html.unescape(t).strip()
        lab = html.unescape(labels[i]).strip() if i < len(labels) else ""
        rep = replies[i].strip() if i < len(replies) else ""
        out.append({"t": t, "tag": lab if lab in ("热帖", "热", "新", "精", "爆") else "",
                    "v": (rep + "回复") if rep else ""})
    return out


# ---------------------------------------------------------------- 榜首增强
def bing_abs(word, n=130):
    """必应网页搜索 RSS，取前两条描述拼摘要"""
    try:
        raw = fetch("https://cn.bing.com/search?q=%s&format=rss" % urllib.parse.quote(word)) \
            .decode("utf-8", "ignore")
        descs = re.findall(r"<description>(<!\[CDATA\[)?(.*?)(\]\]>)?</description>", raw)
        txt = " ".join(html.unescape(d[1]).strip() for d in descs[:2] if d[1].strip())
        txt = re.sub(r"^\s*搜索结果\s*", "", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        return txt[:n] if len(txt) > 25 else ""
    except Exception:
        return ""


def bing_img(word):
    """必应图片搜索第一张缩略图 → bytes（云端不落盘）

    候选数从 6 收到 3、超时从 10 收到 7：本地版循环跑，慢一点无所谓；
    云端是每次调用现算，4 个榜最坏 6×10×4=240 秒，直接把函数拖到超时。
    """
    try:
        raw = fetch("https://cn.bing.com/images/search?q=%s&form=HDRSC2"
                    % urllib.parse.quote(word), timeout=8).decode("utf-8", "ignore")
        for b in re.findall(r'class="iusc"[^>]*m="([^"]+)"', raw)[:3]:
            try:
                j = json.loads(html.unescape(b))
                turl = j.get("turl") or j.get("murl")
                if not turl:
                    continue
                data = fetch(turl, timeout=7)
                if len(data) > 8000:
                    return data
            except Exception:
                continue
    except Exception:
        pass
    return b""


def enhance_hero(hot, key, word, abs_fallback=""):
    """给每榜榜首补摘要与配图。返回配图 bytes（可能为空）。"""
    if not hot or hot[0] is None:
        return b""
    hero = hot[0]
    if not hero.get("abs"):
        hero["abs"] = bing_abs(word) or abs_fallback
    return bing_img(word)


FALLBACK = (("wb", "实时热点，全网讨论中"),
            ("dy", "短视频热点，正在热传"),
            ("zh", "知乎热榜，千万人在讨论"),
            ("hp", "步行街热帖，JRs 都在看"))


def refresh_hot(prev_hot=None):
    """抓四榜。返回 (hot_dict, hero_imgs_dict{key: bytes})

    单榜失败时沿用上一轮的内容，再不行才用占位文字——否则页面会突然退化成
    「实时热点，全网讨论中」四个灰块，看起来像整站挂了。
    """
    prev_hot = prev_hot or {}
    fns = {"wb": hot_weibo, "dy": hot_douyin, "zh": hot_zhihu, "hp": hot_hupu}
    hot, note = {}, {}
    for key, fallback in FALLBACK:
        try:
            lst = fns[key]()
            if lst:
                hot[key] = lst
                note[key] = "%d 条" % len(lst)
                continue
            note[key] = "空结果"
        except Exception as e:
            note[key] = "FAIL %s" % str(e)[:60]
        hot[key] = prev_hot.get(key) or [{"t": fallback, "tag": "", "v": ""}]
    # 榜首增强：摘要必做（便宜），配图并行抓 —— 串行 4 个榜会顶到函数超时
    heroes = {}
    keys = [k for k in ("wb", "dy", "hp", "zh")
            if (hot.get(k) or []) and (hot[k][0] or {}).get("t")]
    if keys:
        from concurrent.futures import ThreadPoolExecutor
        fbmap = dict(FALLBACK)

        def work(k):
            lst = hot[k]
            if not lst[0].get("abs"):
                lst[0]["abs"] = bing_abs(lst[0]["t"]) or fbmap.get(k, "")
            return k, bing_img(lst[0]["t"])

        with ThreadPoolExecutor(max_workers=4) as ex:
            for k, img in ex.map(work, keys):
                if img:
                    heroes[k] = img
    return hot, heroes, note
