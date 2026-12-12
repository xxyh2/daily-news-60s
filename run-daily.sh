#!/usr/bin/env bash
# 每日新闻抓取入口：cron 与手动执行都走这里
set -u
cd "$(dirname "$0")" || exit 1
mkdir -p logs
python3 fetch-news.py "$@" >> logs/cron.log 2>&1