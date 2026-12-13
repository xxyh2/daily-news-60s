# 每日新闻60秒

每天定时抓取「每天 60 秒读懂世界」的 15 条要闻，落地成 Markdown 日报、累计 CSV 表格和当日长图，可选推送到邮箱。主源不可用时自动切换中新网 RSS 兜底，失败会写告警文件并推送。

纯 Python 标准库实现，零第三方依赖，Linux / macOS / Windows 均可运行。

## 特性

- **多链路主源**：raw.githubusercontent → jsDelivr → jsdmirror → 官方接口，依次尝试，任一成功即返回
- **两会要闻合并**：60s 的 15 条正文之后，自动再并一段中新网滚动快讯，统一编号成一份日报，总条数不再卡在 15 条；与 60s 内容重复的条目会被剔除
- **自动兜底**：60s 当天完全没数据时，整篇改用中新网 RSS 生成，标题标注「兜底源」；主源恢复后下次运行自动升级成正版+快讯的合并版
- **幂等落盘**：同一天重复运行不会产生重复行，按日期先删后写
- **数据保留**：默认只保留 14 天，每天跑完自动清理过期日报、长图、表格行和状态记录
- **邮件推送**：正文只有当日长图，长图缺失时回退文字版；同一天只发一次
- **失败告警**：告警文件 + 可选 webhook（飞书 / 企业微信 / 钉钉）+ 可选告警邮件

## 快速开始

```bash
git clone <你的仓库地址> && cd 每日新闻60秒
cp config.example.json config.json      # 按需修改
python3 fetch-news.py                   # 抓今天
```

产物：

```
daily/YYYY-MM-DD.md      当日日报
table/每日新闻.csv        累计表格（UTF-8 BOM，Excel 可直接打开）
images/YYYY-MM-DD.png    当日长图
logs/run.log             运行日志
state.json               运行状态（最后成功日期、发信记录）
```

## 配置说明

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `min_news_count` | 10 | 少于这个条数视为异常，不入库 |
| `retry_times` / `retry_interval_sec` | 12 / 180 | 当天抓取失败的重试次数与间隔 |
| `download_image` | true | 是否下载当日长图 |
| `retention_days` | 14 | 数据保留天数，`0` 表示不清理 |
| `fallback_enabled` | true | 60s 完全失败时是否整篇改用中新网 |
| `merge_fallback` | true | 60s 正常时是否再并一段中新网快讯 |
| `fallback_max_items` / `fallback_lookback_hours` | 30 / 40 | 中新网取多少条、回看多少小时（默认 30 条，不再限 15） |
| `webhook` | 空 | 群机器人地址，留空不推送 |
| `email.*` | 关闭 | 填了 `user` / `password` / `recipients` 且 `enabled=true` 才发信 |

> 邮箱的 `password` 是**授权码**，不是登录密码。QQ 邮箱在「设置 → 账号 → POP3/SMTP 服务」开启后生成；163 在「设置 → POP3/SMTP/IMAP」里开启。
>
> `config.json` 含授权码，已在 `.gitignore` 里排除，不要提交。

## 命令行

```bash
python3 fetch-news.py                    # 抓今天（失败自动重试，最多 12 次 × 3 分钟）
python3 fetch-news.py --date 2026-12-12  # 抓指定日期
python3 fetch-news.py --date 2026-12-12 --force   # 已存在也重抓
python3 fetch-news.py --backfill 7       # 补最近 7 天
python3 fetch-news.py --fallback         # 跳过主源，直接走兜底
python3 fetch-news.py --no-image         # 不下载长图
python3 fetch-news.py --no-retry         # 不重试，失败即退出
python3 fetch-news.py --mail-test        # 发一封测试邮件
python3 fetch-news.py --mail-resend      # 把当天日报重发一次
python3 fetch-news.py --prune            # 立即清理超过 retention_days 天的旧数据
python3 fetch-news.py --prune-dry        # 演练清理，只打印数量
```

> 主源每天 09:30 前后才发布当天内容。在这之前用 `--force` 会把已有的正式日报覆盖成兜底版，请注意时机。

## 定时运行

> 路径约定：Linux 统一部署在 `/opt/daily-news`，Windows 统一放在 `D:\daily-news-60s`，下文示例按此约定书写。


cron（每天 10:00）：

```cron
0 10 * * * /opt/daily-news/run-daily.sh
```

或 systemd timer：

```ini
# /etc/systemd/system/daily-news.service
[Unit]
Description=每日新闻60秒抓取

[Service]
Type=oneshot
WorkingDirectory=/opt/daily-news
ExecStart=/usr/bin/python3 fetch-news.py
```

```ini
# /etc/systemd/system/daily-news.timer
[Unit]
Description=每天 10:00 运行每日新闻抓取

[Timer]
OnCalendar=*-*-* 10:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

## 数据来源

| 来源 | 接口 | 说明 |
| --- | --- | --- |
| 60s | `vikiboss/60s-static-host` 静态 JSON、`60s.viki.moe` | 主源，官方接口有每日配额 |
| 中新网 | `www.chinanews.com.cn/rss/*.xml` | 兜底，取标题、链接、发布时间 |

## 声明

- 抓取到的新闻正文与长图版权归原公众号、中新网等原始发布方，本工具只做抓取与整理，生成的内容仅供个人阅读；如需公开发布或商用，请自行取得原作者授权。
- 仓库里只有代码，不含任何抓取到的新闻数据：`daily/`、`images/`、`table/`、`state.json`、`config.json` 都写在 `.gitignore` 里。
- 抓取频率保持克制，主源失败会重试而不是高频轮询，避免给对方服务器造成压力。

## 许可证

- **代码**：MIT，见 [LICENSE](LICENSE)。可自由使用、修改、分发，包括商用，保留版权声明与许可声明即可。
- **数据与内容**：不适用 MIT。新闻正文与长图版权属原始发布方，本项目不打包、不再分发，也不授予任何转载权利。
- **上游**：`vikiboss/60s` 代码侧为 MIT；`vikiboss/60s-static-host` 数据侧 README 声明 MIT，但仓库内未见许可证文件，故本项目只在其公开静态文件上做运行时读取，不复制入库。