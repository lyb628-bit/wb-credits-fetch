# -*- coding: utf-8 -*-
"""kv_store.py —— 把 Cloudflare Workers KV 当成原来的静态托管用。

为什么不用 R2：R2 即使只用免费额度，开通时也必须绑定银行卡/PayPal。
KV 属于 Workers 免费计划的一部分，不绑卡也能用 —— 这是这里的决定性因素。

免费额度是否够（2026-12 的实际用量）：
  写：hot.js + credits.js 每 5 分钟各一次 ≈ 576 次/天，加图池 23 张 ≈ 600 次/天
      （额度 1000 次/天）。夜间内容没变时靠 md5 比对跳过写入，实际更低。
  读：页面每 5 分钟各取一次 + 图片轮换，约 1500 次/天（额度 10 万次/天）。
  存储：图池 23 张 × ~100KB ≈ 2.3MB（额度 1GB）。

对外接口与旧 wspush 完全一致，runner 直接把它塞进 sys.modules["wspush"]。
"""
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.cloudflare.com/client/v4"


def _cfg():
    return {
        "account": os.environ.get("CF_ACCOUNT_ID", "").strip(),
        "ns": os.environ.get("CF_KV_NAMESPACE", "").strip(),
        "token": os.environ.get("CF_API_TOKEN", "").strip(),
        "public": (os.environ.get("CF_PUBLIC_BASE", "").strip() or "").rstrip("/"),
    }


def configured():
    c = _cfg()
    return all([c["account"], c["ns"], c["token"]])


def _req(method, path, body=None, ctype=None, timeout=60):
    c = _cfg()
    url = API + path
    headers = {"Authorization": "Bearer " + c["token"]}
    data = None
    if body is not None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        headers["Content-Type"] = ctype or "application/octet-stream"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        raw = r.read()
    return raw


def _kv_path(key):
    c = _cfg()
    return "/accounts/%s/storage/kv/namespaces/%s/values/%s" % (
        c["account"], c["ns"], urllib.parse.quote(key.lstrip("/"), safe="/-_.~"))


# ------------------------------------------------------------------ 对外接口
def put(key, data, content_type="application/octet-stream", timeout=60):
    """写对象。内容与上次完全相同时跳过（夜间没变化可省下大量写配额）。"""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    new_hash = hashlib.md5(raw).hexdigest()
    if _hash_cache.get(key) == new_hash:
        return 0
    if not configured():
        _local_write(key, raw)
        _hash_cache[key] = new_hash
        return 0

    # 先探一次现有值，避免无意义的写。读配额比写配额宽十倍。
    try:
        old = _req("GET", _kv_path(key), timeout=20)
        if hashlib.md5(old).hexdigest() == new_hash:
            _hash_cache[key] = new_hash
            return 0
    except Exception:
        pass

    _req("PUT", _kv_path(key), raw, content_type or "application/octet-stream", timeout)
    _hash_cache[key] = new_hash
    return 200


def delete(key, timeout=30):
    if not configured():
        _local_delete(key)
        _hash_cache.pop(key, None)
        return 0
    try:
        _req("DELETE", _kv_path(key), timeout=timeout)
        _hash_cache.pop(key, None)
        return 200
    except Exception:
        return 0


def get_text(key, timeout=15):
    """读回对象：优先走 Worker 的公开地址（页面也是从那儿读的，能验证同一份）。"""
    # cfg/ 是本地配置类文件（cookie、美股档案），本来就只在本机/CI 里由 Secrets 铺进来，
    # 绝不能也不该去 KV 找 —— 之前走远端 404 后直接 return ""，导致积分永远 NO_COOKIE。
    if key.startswith("cfg/"):
        return _local_read(key)

    c = _cfg()
    if c["public"]:
        url = "%s/%s" % (c["public"], urllib.parse.quote(key.lstrip("/"), safe="/-_.~"))
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(url, headers={"User-Agent": "wb-fetch"})
            with opener.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception:
            pass
    if configured():
        try:
            return _req("GET", _kv_path(key), timeout=timeout).decode("utf-8", "ignore")
        except Exception:
            return _local_read(key)
    return _local_read(key)


def get_json(key, default=None, timeout=15):
    txt = get_text(key, timeout)
    if not txt:
        return default
    try:
        return json.loads(txt)
    except Exception:
        return default


def get_js(key, default=None, timeout=15):
    txt = get_text(key, timeout)
    if not txt:
        return default
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j <= i:
        return default
    try:
        return json.loads(txt[i:j + 1])
    except Exception:
        return default


def put_json(key, obj, timeout=30):
    return put(key, json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
               "application/json; charset=utf-8", timeout)


def put_js(key, obj, var, timeout=30):
    body = "window.%s=%s;" % (var, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    return put(key, body, "application/javascript; charset=utf-8", timeout)


# ------------------------------------------------------------------ 本地兜底
_hash_cache = {}
_LOCAL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_cache")


def _local_path(key):
    return os.path.join(_LOCAL_DIR, key.lstrip("/").replace("/", os.sep))


def _local_write(key, data):
    p = _local_path(key)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def _local_read(key):
    p = _local_path(key)
    if not os.path.exists(p):
        return ""
    with open(p, "rb") as f:
        return f.read().decode("utf-8", "ignore")


def _local_delete(key):
    p = _local_path(key)
    if os.path.exists(p):
        os.remove(p)
