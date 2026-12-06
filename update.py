#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Godot 资源库 · AI 自动精选脚本（可离开 WorkBuddy 独立运行）

定位：这是一个「精选资源库」，每条进站的内容都要精挑细选、有来源、有中文介绍。
本脚本用 GitHub Models（免费 AI）自动完成「候选 → 精选 → 进站」全流程：

  1. 抓取 Godot 官方 RSS 最新动态
  2. 过滤噪音（dev snapshot / beta / 旧的 RC）
  3. 去重（和已进站资源比对）
  4. 调 GitHub Models，让 AI 判断「这条值不值得收」并写一句中文介绍
  5. 把 AI 判定值得收的，写进 resources.json

设计为「可重复运行」：同一条目只会进站一次，重复运行不产生重复。

依赖：
  - Python 3.8+（仅标准库，无第三方依赖）
  - 环境变量 GITHUB_TOKEN（GitHub Actions 里自动提供；本地跑需要自己 export）
  - 已同意 GitHub Models 使用条款（首次用去 github.com/marketplace/models 点一次）
"""

import hashlib
import json
import os
import re
import ssl
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

RSS_URL = "https://godotengine.org/rss.xml"
JSON_PATH = "resources.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) resource-collector"

# GitHub Models 接口配置（免费）
# 模型可以换：DeepSeek-R1、gpt-4o-mini、Meta-Llama-3.1-8B-Instruct 等都行。
# 这里用 gpt-4o-mini：便宜、快、写短摘要质量稳定。
MODEL = "gpt-4o-mini"
GH_MODELS_ENDPOINT = "https://models.inference.ai.azure.com/chat/completions"

# 只看最近 N 天内的条目
LOOKBACK_DAYS = 30


def http_get(url, timeout=30, headers=None):
    ctx = ssl.create_default_context()
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read()


def http_post_json(url, payload, timeout=60, headers=None):
    ctx = ssl.create_default_context()
    h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s).strip()


def parse_date(text):
    if not text:
        return None
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(text)
    except Exception:
        return None


def iso_week(dt):
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def fetch_items():
    body = http_get(RSS_URL).decode("utf-8", "ignore")
    root = ET.fromstring(body)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=LOOKBACK_DAYS)

    items = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = strip_html(it.findtext("description") or "")
        summary = strip_html(it.findtext("summary") or "")

        date_text = ""
        for d in it.iter():
            if d.tag.endswith("date"):
                date_text = d.text or ""
                break
        if not date_text:
            date_text = it.findtext("pubDate") or ""

        dt = parse_date(date_text)
        if dt is None:
            continue
        if dt < cutoff:
            continue

        items.append({
            "title": title,
            "url": link,
            "date": dt.isoformat(),
            "desc": desc or summary,
        })

    items.sort(key=lambda x: x["date"], reverse=True)
    return items


def should_skip(title):
    """噪音过滤：中间测试版本跳过。"""
    t = title.lower()
    if "dev snapshot" in t:
        return True
    if " beta " in t:
        return True
    return False


def ai_curate(title, desc):
    """
    调 GitHub Models，让 AI 判断这条动态值不值得收，并写中文介绍。
    返回 (是否收录 bool, 中文介绍 str, 主题 str)。
    失败时返回 (False, "", "")，宁可跳过也不硬塞垃圾。
    """
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("  未检测到 GITHUB_TOKEN，跳过 AI 精选（本地测试时可不接 AI）", flush=True)
        return False, "", ""

    system = (
        "你是一个游戏开发资源库的编辑。你的任务：判断一条 Godot 官方动态是否值得收录进"
        "「精选资源库」，如果值得，写一句中文介绍。\n"
        "收录标准（宁缺毋滥）：只收真正有价值的内容——正式版发布、重要版本更新(RC 但接近正式)、"
        "重大公告(赞助/捐赠/收购/新平台支持)、年度 Showreel、有参考价值的作品展示。"
        "跳过：纯 beta/dev 测试版、重复性小更新、纯社区琐事。\n"
        "写介绍时必须遵守：\n"
        "1. 用 2~3 句中文，说人话，别堆术语。\n"
        "2. 必须保留关键信息：版本号、功能状态(稳定/实验/测试)、适用平台限制、是否破坏性变更。\n"
        "3. 原文没提到的要素，绝对不要编造。\n"
        "4. 输出纯文本，不要 Markdown 标题、不要序号。\n"
        "另外，给这条内容归类到一个主题（从这些里选一个）：版本动态、入门/综合、渲染/Shader、工具与工作流。"
    )

    user = f"标题：{title}\n摘要：{desc[:500]}\n\n请判断是否收录，并严格按下面 JSON 格式返回（不要输出别的）：\n"
    user += '{"include": true/false, "description": "中文介绍", "topic": "主题"}\n'

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.3,
        "max_tokens": 400,
    }

    try:
        resp = http_post_json(
            GH_MODELS_ENDPOINT, payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        content = resp["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"  AI 调用失败：{type(e).__name__}: {e}", flush=True)
        return False, "", ""

    # 解析 AI 返回的 JSON
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return False, "", ""
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return False, "", ""

    include = bool(obj.get("include"))
    desc_text = (obj.get("description") or "").strip()
    topic = (obj.get("topic") or "版本动态").strip()
    if include and not desc_text:
        include = False
    return include, desc_text, topic


def main():
    print("开始抓取 Godot 官方 RSS ...", flush=True)
    try:
        items = fetch_items()
    except Exception as e:
        print(f"抓取失败：{type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"抓到最近 {LOOKBACK_DAYS} 天内条目 {len(items)} 条", flush=True)

    # 读取已进站资源
    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    existing_urls = {r.get("url") for r in data.get("resources", [])}
    existing_ids = {r.get("id") for r in data.get("resources", [])}

    added = 0
    for it in items:
        if it["url"] in existing_urls:
            continue
        if should_skip(it["title"]):
            print(f"  - 跳过(测试版噪音): {it['title']}", flush=True)
            continue

        # 同一版本只保留最新 RC
        m = re.search(r"Godot\s*([\d.]+)[^\d]*RC\s*(\d+)", it["title"], re.I)
        if m:
            ver, rc_num = m.group(1), int(m.group(2))
            def rc_info(text):
                mm = re.search(r"Godot\s*([\d.]+)[^\d]*RC\s*(\d+)", text, re.I)
                return (mm.group(1), int(mm.group(2))) if mm else None
            newer_exists = False
            for r in data.get("resources", []):
                info = rc_info(r.get("title", ""))
                if info and info[0] == ver and info[1] >= rc_num:
                    newer_exists = True
                    break
            if newer_exists:
                print(f"  - 跳过(已有更新的 RC): {it['title']}", flush=True)
                continue

        # AI 判断是否收录 + 写中文介绍
        include, desc_text, topic = ai_curate(it["title"], it["desc"])
        if not include:
            print(f"  - 不收(AI判定): {it['title']}", flush=True)
            continue

        slug = hashlib.md5(it["url"].encode("utf-8")).hexdigest()[:10]
        new_id = f"news-{slug}"
        if new_id in existing_ids:
            new_id = f"news-{slug}-{len(existing_ids)}"

        dt = datetime.fromisoformat(it["date"])
        week = iso_week(dt)
        entry = {
            "id": new_id,
            "title": it["title"],
            "category": "资讯与版本动态",
            "topic": topic,
            "tags": ["官方资讯"],
            "url": it["url"],
            "description": desc_text,
            "week": week,
            "source": "官方",
            "stars": 0,
            "starsReal": False,
        }
        data["resources"].append(entry)
        existing_urls.add(it["url"])
        existing_ids.add(new_id)
        added += 1
        print(f"  + 收录: {it['title']}", flush=True)
        print(f"     介绍: {desc_text}", flush=True)

    # 更新元数据
    today = datetime.now().strftime("%Y-%m-%d")
    data["lastUpdated"] = today

    with open(JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"完成：新增 {added} 条，现有 {len(data['resources'])} 条，lastUpdated={today}", flush=True)


if __name__ == "__main__":
    main()
