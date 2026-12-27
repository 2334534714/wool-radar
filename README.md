# wool-radar · 云端薅羊毛雷达

对应 X 推文 [@facaishijia](https://x.com/facaishijia/status/2136706319575056620) 的 10 个来源，在 GitHub Actions 上每 30 分钟采集一次，输出结构化、去重、过滤过期/失效后的 JSON，供私有仓库 `cloud-checkin` 的每日 8:00 日报与手机端日报读取。

## 10 个来源的落地方式

| # | 来源 | 方式 | 状态 |
|---|---|---|---|
| 1 | [找羊毛 Skill](https://github.com/gyf2026/zhao-yang-mao) | Actions 内下载其 MIT 源码，直接运行 `smzdm_feed.py` / `v2ex_feed.py` / `iqnew_feed.py`（纯标准库） | 真实条目 |
| 2 | [Freebie Radar](https://github.com/ZiChuanLan/freebie-radar) | 自托管 Node 聚合器（116 源 + AI 定级 + DB + 推送），Actions 无法常驻，在线演示需管理密码；只监控仓库 release 并记录原因 | 工具状态 |
| 3 | [线报酷 MCP](https://new.xianbao.fun/agent.html) | 公开 MCP 端点 `POST https://new.xianbao.fun/api/mcp`，调用 `xianbao_daily_digest` + `xianbao_latest_deals` | 真实条目 |
| 4 | [ChangeDetection](https://github.com/dgtlmoon/changedetection.io) | 自托管、需持久 DB + 浏览器，Actions 无常驻；由本雷达 30 分钟轮询 + seen 去重作为轻量替代，监控 release | 工具状态 |
| 5 | [Price Monitor](https://github.com/Kumagt/price-monitor) | 自托管，需商品关注清单与买手 API 邀请码，当前未配置；监控 release | 工具状态（未配置） |
| 6 | [ValuSee](https://github.com/biheto/ValuSee) | 自托管 FastAPI + React 比价/保价，需具体商品需求；监控 release | 工具状态（未配置） |
| 7 | [LINUX DO 福利区](https://linux.do/c/welfare/36) | 抓 RSS（JSON 被 Cloudflare 403，RSS 用 curl 可读），保留 72h 内 | 真实条目 |
| 8 | [Free for Dev](https://github.com/ripienaar/free-for-dev) | 解析 README 分类与条目，和上次基线 diff 输出新增 | 真实条目 |
| 9 | [OpenRouter 免费模型](https://openrouter.ai/collections/free-models) | 官方 `/api/v1/models` 筛选 prompt/completion/request 均为 0，diff 新增/移除 | 真实条目 |
| 10 | [Epic 免费游戏](https://store.epicgames.com/zh-CN/free-games) | 官方 `freeGamesPromotions` API，解析当前免费与即将免费窗口 | 真实条目 |

## 输出

- `data/latest.json`：最近一次完整快照（sources / items / new_items / alerts / stats）
- `data/YYYY-MM-DD.json`：当日累积（new_items / alerts / runs），保留 30 天
- `alerts/latest.json`：最近 72h 未过期提醒（手机端轮询并推送 Android 通知）
- `alerts/YYYY-MM-DD.json`：当日新增提醒
- `state/seen.json`：跨轮去重（uid 首次出现时间），30 天清理
- `state/free_for_dev.json` / `state/openrouter.json`：清单基线
- `state/repos.json`：工具仓库 release 缓存（每天最多查一次 GitHub API）

统一字段：`uid/source/title/url/summary/price/published_at/expires_at/tags/notify/reason/confidence/first_seen/is_new`。

过滤：标题含「已结束/已失效/已抢光/已下架/活动结束/已过期」丢弃；过期窗口丢弃；跨源按规范化 URL 与标题去重；每条保留来源链接。所有数据均为公开信息，仓库内不含任何凭据。

## 手动运行

```bash
python3 radar/collect.py
```

或 GitHub Actions → wool-radar → Run workflow。

## 限制

- GitHub Actions 的 `*/30` 是尽力而为，高峰可能延迟数分钟到十几分钟，不是精确定时器。
- 线报酷公开 MCP 限流 120 次/分共享桶；本脚本每轮 2 次调用。
- GitHub 匿名 API 60 次/小时；工具仓库 release 每天查一次并缓存。
- 自托管的 4 个来源（2/4/5/6）需要常驻服务/凭据/商品关注清单，未在本仓库部署；原因写在各自 source 的 `note` 里，日报会展示。
