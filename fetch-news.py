#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日新闻抓取器：60s 主源（多链路）+ 中新网 RSS 补充 → 日报/表格/长图/邮件。

产出 daily/YYYY-MM-DD.md、table/每日新闻.csv、images/*.png；失败写告警文件、推 webhook、发告警邮件。
保留最近 retention_days 天（默认 14），每天跑完自动清理。
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parsedate_to_datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))
FALLBACK_MARK = "兜底源"
CSV_HEADER = ["日期", "类型", "序号", "内容", "来源"]
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
esc = html.escape
DIRS: dict[str, str] = {}
LOG_FILE = ""

# 60s 多链路，按顺序尝试
SOURCES_60S = [
    "https://raw.githubusercontent.com/vikiboss/60s-static-host/main/static/60s/{date}.json",
    "https://cdn.jsdelivr.net/gh/vikiboss/60s-static-host@main/static/60s/{date}.json",
    "https://cdn.jsdmirror.com/gh/vikiboss/60s-static-host@main/static/60s/{date}.json",
    "https://60s.viki.moe/v2/60s",
]

DEFAULT_CONFIG = {
    "min_news_count": 10, "retry_times": 12, "retry_interval_sec": 180,
    "download_image": True, "webhook": "", "backfill_days": 1, "retention_days": 14,
    "fallback_enabled": True, "merge_fallback": True,
    "fallback_max_items": 30, "fallback_lookback_hours": 40,
    "fallback_feeds": ["https://www.chinanews.com.cn/rss/scroll-news.xml",
                       "https://www.chinanews.com.cn/rss/china.xml"],
    "email": {"enabled": False, "smtp_host": "smtp.qq.com", "smtp_port": 465,
              "use_ssl": True, "user": "", "password": "", "sender_name": "每日新闻",
              "recipients": [], "send_on_failure": True, "attach_image": True},
    "dirs": {"daily": "daily", "table": "table", "images": "images", "logs": "logs"},
}

# ---------------- 基础设施 ----------------

def now_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")

def today_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")

def rel_path(rel: str) -> str:
    return os.path.join(BASE_DIR, rel)

def ensure_dir(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)

def log(msg: str, level: str = "INFO") -> None:
    line = f"[{now_str()}] [{level}] {msg}"
    print(line, flush=True)
    try:
        ensure_dir(LOG_FILE)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    path = rel_path("config.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"配置读取失败，使用默认配置：{e}")
    return cfg

def http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) daily-news-fetcher/1.2",
        "Accept": "application/json,application/xml,text/xml,image/*,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

# ---------------- 60s 主源 ----------------

def validate_60s(data: dict, target: str, cfg: dict) -> str:
    """返回问题描述，空串表示通过"""
    news = data.get("news")
    if not isinstance(news, list):
        return "缺少 news 列表"
    if len(news) < cfg["min_news_count"]:
        return f"新闻条数不足：{len(news)} < {cfg['min_news_count']}"
    got = str(data.get("date") or "")
    return f"日期不匹配：返回 {got}，期望 {target}" if got and got != target else ""

def fetch_60s(date_str: str, cfg: dict, retry: bool = False) -> tuple[dict | None, str]:
    """依次尝试各链路；retry=True 时按 retry_times 轮询，等当天数据发布"""
    attempts = cfg["retry_times"] if retry else 1
    err = ""
    for i in range(1, attempts + 1):
        errors = []
        for tpl in SOURCES_60S:
            url = tpl.format(date=date_str)
            try:
                data = json.loads(http_get(url).decode("utf-8"))
            except urllib.error.HTTPError as e:
                errors.append(f"{url} -> HTTP {e.code}")
                continue
            except Exception as e:
                errors.append(f"{url} -> {type(e).__name__}: {e}")
                continue
            problem = validate_60s(data, date_str, cfg)
            if problem:
                errors.append(f"{url} -> {problem}")
                continue
            log(f"主源成功，共 {len(data['news'])} 条，源：{url}")
            return data, url
        err = " || ".join(errors)
        log(f"抓取 60s {date_str} 第 {i}/{attempts} 次失败：{err}", "WARN")
        if i < attempts:
            log(f"{cfg['retry_interval_sec']} 秒后重试")
            time.sleep(cfg["retry_interval_sec"])
    return None, err

def download_image(data: dict, date_str: str) -> str | None:
    url = data.get("image") or data.get("cover")
    if not url:
        return None
    rel = f"{DIRS['images']}/{date_str}.png"
    path = rel_path(rel)
    ensure_dir(path)
    try:
        blob = http_get(url, timeout=60)
        if len(blob) < 1024:
            raise ValueError(f"图片过小（{len(blob)} 字节）")
        with open(path, "wb") as f:
            f.write(blob)
        return rel
    except Exception as e:
        log(f"长图下载失败（不影响正文）：{e}", "WARN")
        return None

# ---------------- 中新网补充 / 兜底源 ----------------

def fetch_fallback_items(cfg: dict) -> tuple[list[dict], str]:
    """从中新网 RSS 取最近新闻，按发布时间倒序，去重后取前 N 条"""
    now = datetime.now(CST)
    horizon = now - timedelta(hours=cfg["fallback_lookback_hours"])
    items: list[dict] = []
    seen: set[str] = set()
    errors = []
    for feed in cfg["fallback_feeds"]:
        try:
            root = ET.fromstring(http_get(feed, timeout=20))
        except Exception as e:
            errors.append(f"{feed} -> {type(e).__name__}: {e}")
            continue
        for it in root.iter("item"):
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", it.findtext("title") or "")).strip()
            if not title or title in seen:
                continue
            try:
                dt = parsedate_to_datetime((it.findtext("pubDate") or "").strip()).astimezone(CST)
            except Exception:
                dt = now
            if dt < horizon:
                continue
            seen.add(title)
            items.append({"title": title, "link": (it.findtext("link") or "").strip(), "dt": dt})
    items.sort(key=lambda x: x["dt"], reverse=True)
    return items[: cfg["fallback_max_items"]], " || ".join(errors)

def norm_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text or "")[:14]

def merge_extra(news: list[str], extra: list[dict]) -> list[dict]:
    """把中新网条目并进来，剔除与 60s 正文重复的部分"""
    keys = " ".join(norm_key(n) for n in news)
    return [it for it in extra
            if not (len(norm_key(it["title"])) >= 8 and norm_key(it["title"]) in keys)]

def item_md(it: dict) -> str:
    return f"[{it['title']}]({it['link']}) — {it['dt'].strftime('%m-%d %H:%M')}"

# ---------------- 日报版式 ----------------

def render_md(title: str, intro: str, items: list[str], footers: list[str]) -> str:
    """统一日报版式：# 标题 / > 导语 / ## 今日要闻 / 列表 / --- / 脚注"""
    lines = [f"# {title}", ""]
    if intro:
        lines += [f"> {intro}", ""]
    lines += ["## 今日要闻", ""] + [f"{i}. {s}" for i, s in enumerate(items, 1)]
    lines += ["", "---", ""] + [f"- {f}" for f in footers]
    return "\n".join(lines) + "\n"

def render_fallback_md(items: list[dict], date_str: str, reason: str) -> str:
    intro = (f"60s 数据源今日尚未提供内容，以下为中新网滚动新闻自动聚合，"
             f"按发布时间倒序取前 {len(items)} 条，未做人工筛选。")
    return render_md(f"每日新闻 · {date_str}（{FALLBACK_MARK}）", intro,
                     [item_md(it) for it in items],
                     ["数据来源：中新网 RSS（www.chinanews.com.cn）", f"兜底原因：{reason}",
                      f"抓取时间：{now_str()}",
                      "说明：60s 数据恢复后，本文件会被自动替换为正式日报"])

def render_digest_md(date_str: str, data: dict, extras: list[dict],
                     image_rel: str | None) -> str:
    """60s 正文 + 中新网补充快讯合成一份日报，条目不再截断在 15 条"""
    news = [str(n).strip() for n in data["news"]]
    footers = [f"原文：{data['link']}"] if data.get("link") else []
    if image_rel:
        footers.append(f"长图：{image_rel}")
    if data.get("created"):
        footers.append(f"数据发布时间：{data['created']}")
    footers.append(f"数据来源：vikiboss/60s-static-host（{len(news)} 条）")
    if extras:
        footers.append(f"补充快讯：中新网 RSS（{len(extras)} 条，按发布时间倒序）")
    footers.append(f"抓取时间：{now_str()}")
    return render_md(f"每天 60 秒读懂世界 · {date_str}", (data.get("tip") or "").strip(),
                     news + [item_md(it) for it in extras], footers)

# ---------------- 落盘：日报 / 表格 / 状态 ----------------

def write_daily(date_str: str, content: str) -> str:
    rel = f"{DIRS['daily']}/{date_str}.md"
    path = rel_path(rel)
    ensure_dir(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    log(f"已写入 {rel}")
    return rel

def is_fallback_file(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return FALLBACK_MARK in f.read(400)
    except Exception:
        return False

def csv_path() -> str:
    return rel_path(f"{DIRS['table']}/每日新闻.csv")

def read_csv_rows() -> list[dict]:
    path = csv_path()
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{k: (r.get(k) or "") for k in CSV_HEADER} for r in csv.DictReader(f) if r]

def write_csv_rows(rows: list[dict]) -> None:
    rows.sort(key=lambda r: (r["日期"], r["类型"],
                             int(r["序号"]) if str(r["序号"]).isdigit() else 0))
    path = csv_path()
    ensure_dir(path)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        for r in rows:
            w.writerow([r["日期"], r["类型"], r["序号"], r["内容"], r["来源"] or "60s"])

def upsert_csv(date_str: str, records: list[tuple[str, str, str, str]]) -> int:
    """records: (类型, 序号, 内容, 来源)；同日期旧行先删后写，保证幂等"""
    rows = [r for r in read_csv_rows() if r["日期"] != date_str]
    rows += [{"日期": date_str, "类型": typ, "序号": str(idx), "内容": content, "来源": src}
             for typ, idx, content, src in records]
    write_csv_rows(rows)
    return len(records)

def load_state() -> dict:
    path = rel_path("state.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_state(state: dict) -> None:
    with open(rel_path("state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def update_state(date_str: str, source: str) -> None:
    state = load_state()
    done = state.setdefault("done", {})
    done[date_str] = {"time": now_str(), "source": source}
    main_dates = [d for d, v in done.items()
                  if isinstance(v, dict) and v.get("source") == "60s"]
    state["last_success_date"] = max(main_dates) if main_dates else ""
    state["last_run"] = now_str()
    save_state(state)

def mail_sent_before(date_str: str) -> bool:
    return date_str in (load_state().get("mail_sent") or {})

def mark_mail_sent(date_str: str) -> None:
    state = load_state()
    state.setdefault("mail_sent", {})[date_str] = now_str()
    save_state(state)

# ---------------- 数据保留（默认 14 天） ----------------

def dated_files(sub: str, ext: str):
    folder = rel_path(sub)
    if not os.path.isdir(folder):
        return
    for name in os.listdir(folder):
        m = DATE_RE.match(name)
        if m and name.lower().endswith(ext):
            yield m.group(1), os.path.join(folder, name)

def remove_file(path: str) -> bool:
    try:
        os.remove(path)
        return True
    except OSError as e:
        log(f"删除失败 {os.path.basename(path)}：{e}", "WARN")
        return False

def prune_old_data(keep_days: int, dry_run: bool = False) -> dict:
    """删除 keep_days 天以前的日报、长图、CSV 行和状态记录；keep_days <= 0 表示不清理"""
    stat = {"md": 0, "png": 0, "csv": 0, "state": 0}
    if keep_days <= 0:
        log("数据保留未启用（retention_days <= 0），跳过清理")
        return stat
    cutoff = (datetime.now(CST) - timedelta(days=keep_days)).strftime("%Y-%m-%d")

    for sub, ext, key in ((DIRS["daily"], ".md", "md"), (DIRS["images"], ".png", "png")):
        for day, path in dated_files(sub, ext):
            if day >= cutoff:
                continue
            if not dry_run and not remove_file(path):
                continue
            stat[key] += 1

    rows = read_csv_rows()
    keep = [r for r in rows if r["日期"] >= cutoff]
    stat["csv"] = len(rows) - len(keep)
    if stat["csv"] and not dry_run:
        write_csv_rows(keep)

    state = load_state()
    for field in ("done", "mail_sent"):
        bucket = state.get(field)
        if isinstance(bucket, dict):
            for day in [d for d in bucket if DATE_RE.match(str(d)) and str(d) < cutoff]:
                bucket.pop(day, None)
                stat["state"] += 1
    if stat["state"] and not dry_run:
        save_state(state)

    tail = "（演练，不实际删除）" if dry_run else ""
    log(f"数据保留 {keep_days} 天，早于 {cutoff} 的已清理{tail}："
        f"日报 {stat['md']} 个、长图 {stat['png']} 张、表格 {stat['csv']} 行、"
        f"状态 {stat['state']} 条")
    return stat

# ---------------- 邮件 ----------------

MAIL_CSS = ("font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;"
            "color:#1f2328;line-height:1.75;font-size:15px")
MAIL_IMG = ('<img src="cid:dailyimage" alt="每日长图" '
            'style="width:100%;max-width:600px;border-radius:8px;margin-top:12px">')
IMG_ONLY = ('<div style="margin:0;padding:0"><img src="cid:dailyimage" alt="每日长图" '
            'style="display:block;width:100%;max-width:600px;height:auto;border:0"></div>')
LI = "margin:0 0 10px"
MUTED = "color:#8b949e;font-size:12px"
LINK = "color:#0969da;font-size:12px"

def ol(inner: str) -> str:
    return f'<ol style="padding-left:20px;margin:12px 0 0">{inner}</ol>'

def li_news(it: dict) -> str:
    """快讯列表项：标题 + 时间 + 原文链接"""
    return (f'<li style="{LI}">{esc(it["title"])} '
            f'<span style="{MUTED}">{it["dt"].strftime("%m-%d %H:%M")}</span><br>'
            f'<a href="{esc(it["link"])}" style="{LINK}">原文</a></li>')

def numbered(items: list[dict], start: int = 1) -> list[str]:
    """纯文本版编号条目：标题 + 时间，下一行放链接"""
    return [f"{start + i}. {it['title']}  {it['dt'].strftime('%m-%d %H:%M')}\n   {it['link']}"
            for i, it in enumerate(items)]

def head_html(kicker: str, title: str, sub: str = "", letter: bool = False) -> str:
    style = "color:#8b949e;font-size:13px" + (";letter-spacing:.5px" if letter else "")
    out = (f'<div style="{style}">{kicker}</div>'
           f'<h1 style="font-size:21px;margin:6px 0 0;font-weight:600">{title}</h1>')
    if sub:
        out += f'<div style="color:#8b949e;font-size:13px;margin-top:4px">{sub}</div>'
    return out

def mail_configured(cfg: dict) -> bool:
    ec = cfg.get("email") or {}
    return bool(ec.get("enabled") and (ec.get("user") or "").strip()
                and (ec.get("password") or "").strip() and (ec.get("recipients") or []))

def send_mail(cfg: dict, subject: str, text_body: str, html_body: str,
              image_path: str | None = None) -> bool:
    ec = cfg.get("email") or {}
    if not mail_configured(cfg):
        log("邮件未启用或配置不完整（user / password / recipients），跳过发送", "WARN")
        return False
    user = ec["user"].strip()
    recips = [r.strip() for r in ec["recipients"] if r.strip()]
    msg = EmailMessage()
    for key, val in (("Subject", subject),
                     ("From", formataddr((ec.get("sender_name") or "每日新闻", user))),
                     ("To", ", ".join(recips)),
                     ("Date", formatdate(localtime=True)),
                     ("Message-ID", make_msgid(domain=user.split("@")[-1]))):
        msg[key] = val
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    if image_path and ec.get("attach_image", True) and os.path.exists(image_path):
        try:
            with open(image_path, "rb") as f:
                msg.get_payload()[1].add_related(f.read(), maintype="image", subtype="png",
                                                 cid="<dailyimage>",
                                                 filename=os.path.basename(image_path))
        except Exception as e:
            log(f"长图附件添加失败：{e}", "WARN")
    try:
        if ec.get("use_ssl", True):
            server = smtplib.SMTP_SSL(ec.get("smtp_host"), int(ec.get("smtp_port", 465)), timeout=30)
        else:
            server = smtplib.SMTP(ec.get("smtp_host"), int(ec.get("smtp_port", 587)), timeout=30)
            server.starttls()
        server.login(user, ec["password"].strip())
        server.send_message(msg)
        server.quit()
    except smtplib.SMTPAuthenticationError:
        log("邮件登录被拒：多数邮箱要求填「授权码」而不是登录密码", "ERROR")
        return False
    except Exception as e:
        log(f"邮件发送失败：{type(e).__name__}: {e}", "ERROR")
        return False
    log(f"邮件已发送至 {', '.join(recips)}")
    return True

def mail_shell(inner: str, footer: str) -> str:
    return (f'<div style="{MAIL_CSS}max-width:640px;margin:0 auto;padding:4px">'
            f"{inner}"
            f'<div style="margin-top:22px;padding-top:12px;border-top:1px solid #e5e7eb;'
            f'color:#8b949e;font-size:12px;line-height:1.6">{footer}</div></div>')

def tip_block(tip: str) -> str:
    if not tip:
        return ""
    return (f'<div style="margin:16px 0;padding:12px 16px;background:#f6f8fa;'
            f'border-left:3px solid #d0d7de;color:#57606a;font-size:14px">'
            f"{esc(tip)}</div>")

def image_only_mail(cfg: dict, subject: str, image_rel: str | None) -> bool | None:
    """有长图且开启插图时，正文只放一张图；不适用返回 None 交由文字版处理"""
    path = rel_path(image_rel) if image_rel else None
    if path and os.path.exists(path) and (cfg.get("email") or {}).get("attach_image", True):
        return send_mail(cfg, subject, subject, IMG_ONLY, path)
    return None

def mail_report(cfg: dict, subject: str, text_lines: list[str], kicker: str, title: str,
                sub: str = "", tip: str = "", notice: str = "", list_html: str = "",
                image_rel: str | None = None, extra_html: str = "", footer: str = "",
                letter: bool = False) -> bool:
    """日报 / 兜底版共用的邮件骨架：标题块 + 微语 + 导语 + 列表 + 长图 + 补充块"""
    inner = (head_html(kicker, title, sub, letter) + tip_block(tip) + notice + list_html
             + (MAIL_IMG if image_rel else "") + extra_html)
    return send_mail(cfg, subject, "\n".join(text_lines), mail_shell(inner, footer),
                     rel_path(image_rel) if image_rel else None)

def mail_daily(cfg: dict, date_str: str, data: dict, image_rel: str | None,
               extras: list[dict] | None = None) -> bool:
    extras = extras or []
    subject = f"每天60秒读懂世界 · {date_str}"
    if not extras:
        sent = image_only_mail(cfg, subject, image_rel)
        if sent is not None:
            return sent

    tip = (data.get("tip") or "").strip()
    news = [str(n).strip() for n in data["news"]]
    lines = [f"每天 60 秒读懂世界 · {date_str}", ""]
    if tip:
        lines += [f"微语：{tip}", ""]
    lines += [f"{i}. {n}" for i, n in enumerate(news, 1)]
    if extras:
        lines += ["", f"补充快讯（中新网，{len(extras)} 条）："] + numbered(extras, len(news) + 1)
    if data.get("link"):
        lines += ["", f"原文：{data['link']}"]
    src = "数据来源：vikiboss/60s-static-host" + ("、中新网 RSS" if extras else "")
    lines += ["", src, f"抓取时间：{now_str()}"]

    extra_html = ""
    if extras:
        extra_html = ('<div style="margin-top:26px;color:#8b949e;font-size:13px">'
                      f'补充快讯 · 中新网（{len(extras)} 条）</div>'
                      + ol("".join(li_news(it) for it in extras)))
    footer = ""
    if data.get("link"):
        footer += f'<a href="{esc(data["link"])}" style="color:#0969da">查看原文</a><br>'
    footer += esc(src) + "<br>" + f"抓取时间：{now_str()}"
    return mail_report(cfg, subject, lines, "每日新闻", "每天 60 秒读懂世界", date_str,
                       tip=tip, list_html=ol("".join(f'<li style="{LI}">{esc(n)}</li>'
                                                     for n in news)),
                       image_rel=image_rel, extra_html=extra_html, footer=footer, letter=True)

def mail_fallback(cfg: dict, date_str: str, items: list[dict], reason: str) -> bool:
    subject = f"每日新闻 · {date_str}（兜底源）"
    lines = [subject, "", "60s 尚未提供当日内容，以下为中新网滚动新闻自动聚合：", ""]
    lines += numbered(items)
    notice = ('<div style="margin:14px 0;padding:12px 16px;background:#fff8e6;'
              'border-left:3px solid #f0b429;color:#7a5c00;font-size:13px">'
              "60s 数据源今日尚未更新，以下内容取自中新网滚动新闻，未做人工筛选。</div>")
    footer = f"兜底原因：{esc(reason)}<br>数据来源：中新网 RSS<br>抓取时间：{now_str()}"
    return mail_report(cfg, subject, lines, "每日新闻 · 兜底版", date_str, notice=notice,
                       list_html=ol("".join(li_news(it) for it in items)), footer=footer)

def parse_md(md: str) -> dict:
    """从日报 md 里取出标题、微语、条目、脚注和长图路径（用于 --mail-resend）"""
    out = {"title": "", "tip": "", "items": [], "footers": [], "image": None}
    for raw in md.splitlines():
        s = raw.strip()
        if not s or s.startswith(("## ", "!")) or s == "---":
            continue
        if s.startswith("# "):
            out["title"] = out["title"] or s[2:].strip()
        elif s.startswith("> "):
            out["tip"] = out["tip"] or s[2:].strip()
        elif s.startswith("- "):
            body = s[2:].strip()
            if body.startswith("长图："):
                out["image"] = body.split("：", 1)[1].strip()
            else:
                out["footers"].append(body)
        else:
            out["items"].append(s)
    return out

def mail_from_md(cfg: dict, date_str: str, md: str) -> bool:
    """把已生成的日报 md 转成邮件发出（用于 --mail-resend）"""
    parsed = parse_md(md)
    has_extra = any(f.startswith("补充快讯") for f in parsed["footers"])
    subject = parsed["title"] or f"每日新闻 · {date_str}"
    if FALLBACK_MARK in md[:400] and "兜底" not in subject:
        subject += "（兜底源）"
    if not has_extra:  # 合并版必须带上快讯正文，不能只发一张长图
        sent = image_only_mail(cfg, subject, parsed["image"])
        if sent is not None:
            return sent

    text_lines = [subject, ""]
    if parsed["tip"]:
        text_lines += [f"微语：{parsed['tip']}", ""]
    text_lines += parsed["items"]
    items_html = "".join(f'<div style="margin:0 0 8px">{esc(it)}</div>'
                         for it in parsed["items"])
    inner = (f'<h1 style="font-size:20px;margin:0 0 4px;font-weight:600">{esc(subject)}</h1>'
             f"{tip_block(parsed['tip'])}{items_html}"
             f'{MAIL_IMG if parsed["image"] else ""}')
    footer = "<br>".join(esc(f) for f in parsed["footers"]) or f"发送时间：{now_str()}"
    return send_mail(cfg, subject, "\n".join(text_lines), mail_shell(inner, footer))

def mail_alert(cfg: dict, date_str: str, detail: str) -> None:
    if not (cfg.get("email") or {}).get("send_on_failure", True):
        return
    subject = f"【抓取失败】每日新闻 · {date_str}"
    text_body = f"{now_str()} 每日新闻抓取失败\n目标日期：{date_str}\n原因：{detail}\n"
    inner = ('<h2 style="font-size:18px;margin:0 0 8px;color:#cf222e">每日新闻抓取失败</h2>'
             f'<div style="font-size:14px">目标日期：{date_str}</div>'
             f'<pre style="white-space:pre-wrap;background:#f6f8fa;padding:12px;'
             f'border-radius:6px;font-size:12px;color:#57606a">{esc(detail)}</pre>')
    send_mail(cfg, subject, text_body, mail_shell(inner, f"抓取时间：{now_str()}"))

# ---------------- 告警 ----------------

def send_webhook(cfg: dict, text: str) -> None:
    url = (cfg.get("webhook") or "").strip()
    if not url:
        return
    if "feishu" in url or "larksuite" in url:
        payload = {"msg_type": "text", "content": {"text": text}}
    else:
        payload = {"msgtype": "text", "text": {"content": text}}
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        log("告警已推送到 webhook")
    except Exception as e:
        log(f"webhook 推送失败：{e}", "WARN")

def raise_alert(cfg: dict, date_str: str, detail: str) -> None:
    stamp = datetime.now(CST).strftime("%Y-%m-%d_%H%M")
    path = rel_path(f"{DIRS['logs']}/告警-{date_str}-{stamp}.txt")
    ensure_dir(path)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{now_str()} 每日新闻抓取失败\n目标日期：{date_str}\n原因：{detail}\n")
    except Exception:
        pass
    log(f"已生成告警文件：{os.path.basename(path)}", "ERROR")
    send_webhook(cfg, f"【每日新闻抓取失败】{date_str}\n{detail}")
    try:
        mail_alert(cfg, date_str, detail)
    except Exception as e:
        log(f"告警邮件发送异常：{e}", "WARN")

# ---------------- 主流程 ----------------

def mail_once(cfg: dict, date_str: str, send) -> None:
    """当天日报只发一次信"""
    if date_str == today_str() and not mail_sent_before(date_str) and send():
        mark_mail_sent(date_str)

def process_date(date_str: str, cfg: dict, force: bool, retry: bool,
                 critical: bool = True, force_fallback: bool = False) -> bool:
    md_path = rel_path(f"{DIRS['daily']}/{date_str}.md")
    if os.path.exists(md_path) and not force:
        if not is_fallback_file(md_path):
            log(f"{date_str} 日报已存在，跳过")
            return True
        log(f"{date_str} 现有文件是兜底版，尝试升级为正式日报")

    data, last_err = (None, "")
    if not force_fallback:  # 1) 60s 主源
        data, last_err = fetch_60s(date_str, cfg, retry)

    if data:
        image_rel = download_image(data, date_str) if cfg["download_image"] else None
        news = [str(n).strip() for n in data["news"]]
        # 60s 正文之外再并一段中新网快讯；历史日期不回补当日之外的快讯
        extras: list[dict] = []
        if cfg.get("merge_fallback", True) and date_str == today_str():
            raw, fb_err = fetch_fallback_items(cfg)
            if fb_err:
                log(f"补充源部分失败：{fb_err}", "WARN")
            extras = merge_extra(news, raw)
            log(f"已合并中新网快讯 {len(extras)} 条（与 60s 去重后）")
        records = [("新闻", str(i), n, "60s") for i, n in enumerate(news, 1)]
        records += [("快讯", str(i), it["title"], "中新网") for i, it in enumerate(extras, 1)]
        if data.get("tip"):
            records.append(("微语", "", data["tip"].strip(), "60s"))
        write_daily(date_str, render_digest_md(date_str, data, extras, image_rel))
        upsert_csv(date_str, records)
        update_state(date_str, "60s")
        mail_once(cfg, date_str, lambda: mail_daily(cfg, date_str, data, image_rel, extras))
        return True

    if cfg.get("fallback_enabled", True):  # 2) 中新网兜底
        log(f"{date_str} 主源不可用，尝试中新网 RSS 兜底", "WARN")
        items, fb_err = fetch_fallback_items(cfg)
        if items:
            reason = "60s 数据源未获取到当日内容"
            write_daily(date_str, render_fallback_md(items, date_str, reason))
            upsert_csv(date_str, [("新闻", str(i), it["title"], "中新网")
                                  for i, it in enumerate(items, 1)])
            update_state(date_str, "fallback")
            log(f"已用兜底源生成 {date_str}，共 {len(items)} 条", "WARN")
            mail_once(cfg, date_str, lambda: mail_fallback(cfg, date_str, items, reason))
            return True
        last_err = f"{last_err} || 兜底源：{fb_err or '无可用条目'}"

    if critical:
        raise_alert(cfg, date_str, f"主源与兜底源均失败：{last_err}")
        return False
    log(f"{date_str} 无数据（历史日期不告警）：{last_err}", "WARN")
    return True

def send_test_mail(cfg: dict) -> int:
    if not mail_configured(cfg):
        log("邮件未配置：请先填写 config.json 的 email 段（enabled / user / password / recipients）",
            "ERROR")
        return 2
    demo = {"news": [f"这是第 {i} 条测试内容，用于确认邮件排版与换行正常。" for i in range(1, 4)],
            "tip": "测试邮件，无需处理。", "link": ""}
    ok = mail_daily(cfg, f"{today_str()} 测试", demo, None)
    log("测试邮件发送成功" if ok else "测试邮件发送失败", "INFO" if ok else "ERROR")
    return 0 if ok else 1

def resend_mail(cfg: dict, target: str) -> int:
    md_path = rel_path(f"{DIRS['daily']}/{target}.md")
    if not os.path.exists(md_path):
        log(f"{target} 没有日报文件，无法重发", "ERROR")
        return 1
    with open(md_path, encoding="utf-8") as f:
        md = f.read()
    ok = mail_from_md(cfg, target, md)
    if ok:
        mark_mail_sent(target)
    return 0 if ok else 1

def main() -> int:
    global DIRS, LOG_FILE
    parser = argparse.ArgumentParser(description="抓取每日新闻（60s 主源 + 中新网兜底）")
    parser.add_argument("--date", help="目标日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--backfill", type=int, default=None, help="补抓最近 N 天（含今天）")
    parser.add_argument("--force", action="store_true", help="已存在也重新生成")
    parser.add_argument("--no-retry", action="store_true", help="失败不重试")
    parser.add_argument("--no-image", action="store_true", help="不下载长图")
    parser.add_argument("--fallback", action="store_true", help="跳过主源，直接用兜底源")
    parser.add_argument("--mail-test", action="store_true", help="发送一封测试邮件后退出")
    parser.add_argument("--mail-resend", action="store_true",
                        help="忽略发送记录，把当天日报（含兜底版）重发一次")
    parser.add_argument("--prune", action="store_true",
                        help="只清理超过 retention_days 天的旧数据，不抓取")
    parser.add_argument("--prune-dry", action="store_true",
                        help="演练清理，只打印将删除的数量，不实际删除")
    args = parser.parse_args()

    cfg = load_config()
    DIRS = cfg["dirs"]
    LOG_FILE = rel_path(f"{DIRS['logs']}/run.log")
    if args.no_image:
        cfg["download_image"] = False
    for d in DIRS.values():
        os.makedirs(rel_path(d), exist_ok=True)

    today = today_str()
    keep_days = int(cfg.get("retention_days") or 0)

    if args.prune or args.prune_dry:
        prune_old_data(keep_days, dry_run=args.prune_dry)
        return 0
    if args.mail_test:
        return send_test_mail(cfg)
    if args.mail_resend:
        return resend_mail(cfg, args.date or today)

    if args.backfill:
        days = max(1, args.backfill)
        targets = [(datetime.now(CST) - timedelta(days=i)).strftime("%Y-%m-%d")
                   for i in range(days - 1, -1, -1)]
    else:
        targets = [args.date or today]

    wait_for_publish = not (args.backfill or args.date or args.no_retry or args.fallback)
    log(f"开始运行，目标：{', '.join(targets)}")
    ok_all = True
    for d in targets:
        if not process_date(d, cfg, args.force, wait_for_publish and d == today,
                            critical=wait_for_publish, force_fallback=args.fallback):
            ok_all = False

    # 每天跑完顺手清理过期数据，避免磁盘无限增长
    try:
        prune_old_data(keep_days)
    except Exception as e:
        log(f"数据清理异常：{e}", "WARN")

    if not ok_all:
        log("本次运行存在失败项", "ERROR")
        return 2
    log("全部完成")
    return 0

if __name__ == "__main__":
    sys.exit(main())