# credits-fetch

「积分小屏」的数据生产端。每 5 分钟抓一次，结果写进 Cloudflare Workers KV，
页面经一个 Worker 直读。

## 为什么要单独一个仓库

原来跑在腾讯云开发的云函数上，那个环境的体验版免费额度在 2026-11-23 耗尽
（主要消耗是 CDN 出流量，约 120MB/天），函数被置为 `InsufficientBalance` 后整条链路停摆。

改成本仓库的理由：5 分钟一轮的定时任务只有在**公开仓库**下才不计费
（私有仓库的 Actions 免费额度是 2000 分钟/月，这个频率约需 8600 分钟）。
所以这里不放任何密钥，全部走 Repository Secrets。

## 为什么是 KV 而不是 R2

R2 即使只用免费额度，开通时也必须绑定银行卡或 PayPal。KV 属于 Workers 免费计划，
不绑卡即可使用，额度也够：写 1000 次/天（实际约 600）、读 10 万次/天（实际约 1500）、
存储 1GB（图池约 2.3MB）。`kv_store.py` 里先读回来比对 md5，内容没变就不写，
夜间能省下大部分写配额。

## 结构

```
cloud/functions/fetchJob/   取数逻辑（原云函数代码，业务逻辑未改）
cloud/kv_store.py           存储层：Workers KV 读写，接口与旧 wspush 对齐
cloud/worker.js             数据出口：把 KV 的 key 映射成 URL 路径
ci/run_fetch.py             入口：把 kv_store 注册成 wspush，调 main_handler
.github/workflows/fetch.yml 5 分钟一次的定时任务
```

`run_fetch.py` 不做业务改动，只做三件事：替换存储层、预置 cfg、连跑几轮
（云端原本靠「每 2 分钟一轮」把各块摊开，图池当天首次构建会独占整轮后返回）。

## 需要的 Secrets

| 名称 | 说明 |
|---|---|
| `CF_ACCOUNT_ID` | Cloudflare 账户 ID（控制台右下角可复制） |
| `CF_KV_NAMESPACE` | KV 命名空间的 ID |
| `CF_API_TOKEN` | API Token，权限：Workers KV Storage 编辑 |
| `CF_PUBLIC_BASE` | Worker 的公开地址，形如 `https://xxx.workers.dev` |
| `WB_COOKIE` | workbuddy.cn 的登录 cookie（过期后需更新） |
| `QWEATHER_KEY` | 和风天气 API key |
| `QWEATHER_HOST` | 和风专属 host |
| `WB_US_ACCOUNT` | 美股账户档案（可选，不配则跳美股） |
| `WB_US_LEDGER` | 美股流水（可选） |

## 手动跑一次

仓库页 → Actions → fetch → Run workflow。本地调试直接：

```bash
JOB_BUDGET=150 python ci/run_fetch.py
```

不给 KV 凭证时会落到 `_cache/`，行为和线上一致，用来先验证取数本身。
