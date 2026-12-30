# -*- coding: utf-8 -*-
"""run_fetch.py —— 在 GitHub Actions（或本机）跑一次取数，产物写进 Cloudflare R2。

背景：2026-11-23 起腾讯云体验版的免费额度耗尽，云函数变成
InsufficientBalance，整条取数链路停摆。页面与 APK 读的仍是静态托管域名，
所以只要有人按点把 hot.js / credits.js 生产出来并放到一个可公开读的地方，
前端一行都不用改。

这里做的就是把云函数的入口原样跑起来，只替换它脚下的存储层：
  1. 把 kv_store 注册成 sys.modules["wspush"]，index.py / credits.py / picpool.py
     里的 import wspush 会直接命中它，业务代码零改动；
  2. 把 cfg/ 下的配置（cookie、美股账户等）预置成本地缓存，因为 kv_store
     的 get_text 在公开域名读不到时会回落本地；
  3. 调 main_handler，再把结果留在 KV。

环境变量：
  WB_COOKIE        workbuddy 登录 cookie（敏感，走 Secrets）
  CFG_DIR          可选的 cfg 目录，缺省 ./cfg
  CF_*             见 kv_store.py；不给就落到 _cache/ 便于本机调试
  JOB_BUDGET       本轮时间预算（秒），本地可以放宽到 300
"""
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FN_DIR = os.path.join(REPO, "cloud", "functions", "fetchJob")
CLOUD_DIR = os.path.join(REPO, "cloud")

sys.path.insert(0, FN_DIR)
sys.path.insert(0, CLOUD_DIR)

import kv_store  # noqa: E402

# 关键：必须在 import index 之前把 wspush 换掉，否则 index 里拿到的是真 wspush，
# 它会去找云开发注入的临时密钥（本地根本没有），整轮直接抛异常。
sys.modules["wspush"] = kv_store


def seed_cfg():
    """把 cfg 下的文件预置进 kv_store 的本地缓存目录。

    credits.py 读的是 cfg/cookie.txt，usparse 读 cfg/us_account.md 等。
    线上它们本来就在存储里；CI 是全新环境，得先铺一遍，
    否则第一轮取数会因为「没有 cookie」直接跳过积分。
    """
    cfg_dir = os.environ.get("CFG_DIR") or os.path.join(REPO, "cfg")
    # 注意不能在没有 cfg 目录时直接 return —— CI 里就没有这个目录（含 cookie 的文件
    # 不进公开仓库），提前返回会把后面「从 Secrets 读 cookie」那段一起跳过，
    # 表现就是积分报 NO_COOKIE。
    if os.path.isdir(cfg_dir):
        for name in os.listdir(cfg_dir):
            src = os.path.join(cfg_dir, name)
            if not os.path.isfile(src):
                continue
            with open(src, "rb") as f:
                data = f.read()
            kv_store._local_write("cfg/" + name, data)
    else:
        print("  ! 没有 cfg 目录（%s），改从 Secrets 取配置" % cfg_dir)

    cookie_env = (os.environ.get("WB_COOKIE") or "").strip()
    if cookie_env:
        kv_store._local_write("cfg/cookie.txt", cookie_env)
        print("  cookie：来自 Secrets（%d 字节）" % len(cookie_env))
    elif os.path.exists(os.path.join(cfg_dir, "cookie.txt")):
        print("  cookie：来自 cfg/cookie.txt")
    else:
        print("  ! 没有 cookie（WB_COOKIE 未配置），积分会被跳过")

    # 美股持仓档案不进公开仓库（含仓位与成本），CI 里走 Secrets 注入
    for env, name in (("WB_US_ACCOUNT", "us_account.md"), ("WB_US_LEDGER", "us_ledger.md")):
        v = os.environ.get(env)
        if v and v.strip():
            kv_store._local_write("cfg/" + name, v)
            print("  %s：来自 Secrets" % name)


def main():
    seed_cfg()

    budget = int(os.environ.get("JOB_BUDGET") or 95)
    os.environ["TZ"] = "Asia/Shanghai"
    try:
        time.tzset()
    except Exception:
        pass

    import index  # noqa: E402  —— 必须在 wspush 替换完成之后

    # 云函数的 120 秒是平台硬超时；CI 与本机没有这个限制，放宽以免图池那块被跳过
    index.FUNC_TIMEOUT = budget + 25
    index.BUDGET = budget

    t0 = time.time()
    results = []
    # 云函数靠「每 2 分钟一轮」把各块摊开跑：图池当天首次构建会独占整轮后立即返回
    # （要下二十多张图，和热榜挤一起必有一方被预算挡掉）。
    # CI 一轮就是一次完整执行，所以这里连跑几次把后面的块补齐 —— 图池跑完第二轮
    # 就会跳过它，继续做 A 股 / 热榜 / 天气 / 美股。
    for i in range(3):
        try:
            res = index.main_handler({}, None)
        except Exception:
            print("!! 取数异常（第 %d 轮）" % (i + 1))
            traceback.print_exc()
            return 1
        results.append(res)
        print("第 %d 轮 %.2fs | %s" % (i + 1, time.time() - t0, res))
        if not isinstance(res, dict):
            break
        if res.get("stage") != "pic":
            break
        if float(res.get("left") or 0) < 5:
            print("  预算见底，下一轮再补")
            break

    ok = all(isinstance(r, dict) and r.get("ok") is not False for r in results)
    print("合计 %.2fs | %s" % (time.time() - t0, "成功" if ok else "有失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
