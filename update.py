#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Godot 资源库 · AI 自动精选脚本（可离开 WorkBuddy 独立运行）

定位：这是一个「精选资源库」，每条进站的内容都要精挑细选、有来源、有中文介绍。
本脚本用智谱 GLM（免费档 AI）自动完成「候选 → 精选 → 进站」全流程。

三个来源：
  1. Godot 官方 RSS           —— 官方博客与版本资讯
  2. Godot Asset Library 接口 —— 官方插件库（带版本号、许可、适用 Godot 版本）
  3. GitHub 检索接口          —— 新出现/活跃的 Godot 开源项目（带真实 star）

流程：
  0. 刷新站内已有 GitHub 条目的 star、补发布时间、巡检死链
  1. 从三个来源抓候选（三个来源轮流送审，避免某一个把 AI 额度吃光）
  2. 去重（和已进站资源比对）
  3. 调智谱 GLM，让 AI 判断「值不值得收」并写中文标题与介绍
  4. 把 AI 判定值得收的写进 resources.json

设计为「可重复运行」：同一条目只会进站一次，重复运行不产生重复。
宁可少收，也不硬塞垃圾：AI 调用失败、撞额度、读不到关键信息时一律跳过。

依赖：
  - Python 3.8+（仅标准库，无第三方依赖）
  - 环境变量 GITHUB_TOKEN（GitHub Actions 里自动提供；本地跑需要自己 export）
  - 环境变量 AI_API_KEY（智谱开放平台密钥；不配就只刷新 star 和发布时间，不做 AI 精选）
"""

import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

JSON_PATH = "resources.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) resource-collector"

# ---------------- AI 配置 ----------------
# 走 OpenAI 兼容接口，以后换服务商只改这三行（或用环境变量覆盖）。
# 当前用智谱 GLM：中文摘要质量最好，且 glm-4.7-flash 输入输出都是 0 元。
#   换 Groq：      base=https://api.groq.com/openai/v1      model=openai/gpt-oss-120b
#   换 OpenRouter：base=https://openrouter.ai/api/v1        model=见 openrouter.ai/models?max_price=0
# 注意：glm-4.5-flash 已于 2026-01-30 下线，别照抄旧教程。
AI_BASE = os.environ.get("AI_BASE", "https://open.bigmodel.cn/api/paas/v4")
AI_MODEL = os.environ.get("AI_MODEL", "glm-4.7-flash")
AI_ENDPOINT = AI_BASE.rstrip("/") + "/chat/completions"
AI_KEY_ENV = "AI_API_KEY"          # 仓库 Settings → Secrets 里加这个名字
# 智谱免费档并发只有 1，且单次约 15~25 秒，必须串行、不能并发。
AI_MIN_INTERVAL = 20.0             # 两次调用之间的间隔下限（秒）
AI_MAX_INTERVAL = 120.0            # 撞限流后间隔上限（秒）
AI_TIMEOUT = 90                    # 单次调用超时（秒），免费档慢
AI_MAX_RETRY = 2                   # 失败后重试次数（撞 429 限流时有用）
AI_RETRY_BACKOFF = 30              # 重试前额外等待（秒）
# 输出 token 上限。思考模式已关（见 ai_curate），这个值只用来容纳 JSON 正文。
AI_MAX_TOKENS = 900

# ---------------- 来源 1：官方 RSS ----------------
RSS_URL = "https://godotengine.org/rss.xml"
RSS_LOOKBACK_DAYS = 30

# ---------------- 来源 2：官方 Asset Library ----------------
ASSET_API = "https://godotengine.org/asset-library/api/asset"
# 注意：列表接口必须带 godot_version 参数，否则返回空；page 从 0 开始。
ASSET_GODOT_VERSIONS = ["4.4", "4.5", "4.6", "4.7"]
# 插件库更新频率比 GitHub 低得多，30 天窗口里往往只剩个位数候选，
# 放到 90 天才够挑。
ASSET_LOOKBACK_DAYS = 90

# ---------------- 来源 3：GitHub 检索 ----------------
GH_API = "https://api.github.com"
GH_MIN_STARS = 50            # 中等门槛：star 太少的小仓库不进站
GH_PUSHED_WITHIN_DAYS = 365  # 一年内必须有推送
GH_NEW_REPO_DAYS = 90        # 「新建仓库」检索窗口

# 检索结果里混进来的「不是资源」的东西，直接挡掉，别浪费 AI 额度
EXCLUDE_REPOS = {
    "godotengine/godot",              # 引擎本体
    "godotengine/godot-docs",         # 官方文档仓库
    "godotengine/godot-website",
    "godotengine/godot-demo-projects",
    "godotengine/godot-builds",
    "redot-engine/redot-engine",      # 引擎分支
}
EXCLUDE_NAME_RE = re.compile(r"^awesome-|^godot$", re.I)

# 同质内容太多会刷屏，按类别限额（每次运行）
AI_TOOL_RE = re.compile(
    r"\bmcp\b|model context protocol|agent skill|agentic|claude code|codex|"
    r"coding agent|ai coding|llm|prompt", re.I)
GAME_RE = re.compile(
    r"\bremake\b|mod menu|mod loader|modding|\bmmo\b|full game|"
    r"reverse-engineer", re.I)
BUCKET_CAPS = {"ai": 2, "game": 2}

# ---------------- 每日限额（防止撞 AI 额度、也防止站里刷屏） ----------------
MAX_NEW_PER_RUN = 10   # 一次运行最多新增几条
# 一次运行最多送审几条给 AI。
# 2026-12-06 实测：送审 15 条时全部撞限流，跑了 76 分钟后一条没收到、任务失败。
# 免费档撑不住这个量，所以降到 5 条——宁可每天少收几条，也别把时间耗在限流重试上。
MAX_AI_CALLS = 5

README_NAMES = ["README.md", "readme.md", "README.MD", "Readme.md", "README"]


# ============================================================
# 基础工具
# ============================================================

def token():
    """GitHub 令牌：只用于调 GitHub API（star 刷新、仓库检索）。"""
    return os.environ.get("GITHUB_TOKEN", "")


# ============================================================
# 本地密钥文件（.env.local）
# ============================================================
# 只在环境变量里没有的时候才读它，所以 GitHub Actions 里完全不受影响。
# .env.local 已写进 .gitignore，不会被提交。
# 格式（每行一个，# 开头是注释）：
#   AI_API_KEY=你的智谱密钥
#   GITHUB_TOKEN=你的GitHub令牌（可选，没有就跳过 star 刷新和仓库检索）

def load_local_env(path=".env.local"):
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        # 环境变量优先：已经设了就不覆盖
        if k and k not in os.environ:
            os.environ[k] = v


load_local_env()


def ai_key():
    """AI 服务商的 key：来自仓库 Secret AI_API_KEY。"""
    return os.environ.get(AI_KEY_ENV, "").strip()


# 记录上次 AI 调用时间与当前间隔，用于控制调用节奏（免费档并发只有 1）
_ai_last_call = 0.0
_ai_interval = AI_MIN_INTERVAL

# 最近一次 AI 给的判定理由（不收时打印出来，否则日志里只有「不收」两个字，没法排查）
_ai_note = ""


def _set_ai_note(note):
    global _ai_note
    _ai_note = (note or "").strip()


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


def gh_get_json(path, timeout=30):
    """调 GitHub API，带上 token 以获得更宽松的限额。"""
    h = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    t = token()
    if t:
        h["Authorization"] = f"Bearer {t}"
    url = path if path.startswith("http") else GH_API + path
    return json.loads(http_get(url, timeout=timeout, headers=h).decode("utf-8", "ignore"))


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
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=timezone.utc)
        except Exception:
            continue
    return None


# 站点面向国内用户、任务在北京时间 10:00 运行，日期一律按北京时间记，
# 否则 GitHub Actions 机器上的 UTC 日期会比国内早一天。
CN_TZ = timezone(timedelta(hours=8))


def today_cn():
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def cn_date(dt):
    """把带时区的时间转成北京时间的 YYYY-MM-DD。"""
    if not dt:
        return ""
    try:
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


def iso_week(dt):
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def slugify(s, maxlen=44):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:maxlen].strip("-") or "item"


def github_repo_from_url(url):
    """从 GitHub 链接里取出 owner/repo，取不出返回 None。"""
    m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", url or "", re.I)
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if repo.endswith(".git"):
        repo = repo[:-4]
    return owner, repo


def fetch_readme(owner, repo, limit=2500):
    """抓 README 原文，用来给 AI 提供事实依据（走 raw 域名，不占 API 额度）。"""
    for name in README_NAMES:
        url = f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{name}"
        try:
            txt = http_get(url, timeout=20).decode("utf-8", "ignore")
        except Exception:
            continue
        if len(txt.strip()) > 40:
            lines = [l.rstrip() for l in txt.splitlines()]
            clean = [l for l in lines if l.strip() and not re.match(
                r"^\s*(\[!\[|!\[|<img|<p |<div|<a |<br|</|\||-{3,})", l)]
            return "\n".join(clean)[:limit]
    return ""


# ============================================================
# 来源 1：Godot 官方 RSS
# ============================================================

def fetch_rss_candidates():
    body = http_get(RSS_URL).decode("utf-8", "ignore")
    root = ET.fromstring(body)
    cutoff = datetime.now(timezone.utc) - timedelta(days=RSS_LOOKBACK_DAYS)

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
        if dt is None or dt < cutoff:
            continue

        items.append({
            "kind": "news",
            "origin": "官方RSS",
            "title": title,
            "url": link,
            "date": dt,
            "desc": desc or summary,
        })

    items.sort(key=lambda x: x["date"], reverse=True)
    return items


def should_skip_news(title):
    """噪音过滤：中间测试版本跳过。"""
    t = title.lower()
    if "dev snapshot" in t:
        return True
    if " beta " in t:
        return True
    return False


def rc_info(text):
    m = re.search(r"Godot\s*([\d.]+)[^\d]*RC\s*(\d+)", text or "", re.I)
    return (m.group(1), int(m.group(2))) if m else None


# ============================================================
# 来源 2：Godot Asset Library（官方插件库）
# ============================================================

def fetch_asset_candidates(existing_urls):
    """列表接口只给元信息，描述要逐条调详情接口，所以只在通过去重后才取详情。

    两个坑：
      1. 同一个插件在插件库里会按 Godot 版本各有一条记录（asset_id 不同），
         不按链接去重就会把同一个插件送审多次，白白浪费 AI 额度。
      2. 详情接口偶尔握手/读取超时，超时一次就把条目丢了，所以要重试。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=ASSET_LOOKBACK_DAYS)
    seen_ids = set()
    seen_urls = {}      # url -> 已收候选在 out 里的下标
    out = []

    for gv in ASSET_GODOT_VERSIONS:
        q = urllib.parse.urlencode({
            "filter": "asset",
            "godot_version": gv,
            "max_results": 100,
            "page": 0,
        })
        try:
            data = json.loads(http_get(f"{ASSET_API}?{q}", timeout=45).decode("utf-8", "ignore"))
        except Exception as e:
            print(f"  AssetLib 列表抓取失败(godot {gv})：{type(e).__name__}: {e}", flush=True)
            continue

        for r in data.get("result", []):
            aid = str(r.get("asset_id"))
            if aid in seen_ids:
                continue
            seen_ids.add(aid)

            dt = parse_date(r.get("modify_date", ""))
            if dt is None or dt < cutoff:
                continue

            # 详情接口拿描述、源码地址（慢接口，最多试 3 次）
            detail = None
            for attempt in range(3):
                try:
                    detail = json.loads(http_get(f"{ASSET_API}/{aid}", timeout=45).decode("utf-8", "ignore"))
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"  AssetLib 详情失败({aid})：{type(e).__name__}: {e}", flush=True)
                    else:
                        time.sleep(3)

            if not detail:
                continue

            url = (detail.get("browse_url") or "").strip()
            if not url:
                continue
            key = url.rstrip("/").lower()
            if key in existing_urls:
                continue

            cand = {
                "kind": "asset",
                "origin": "AssetLib",
                "asset_id": aid,
                "title": detail.get("title", "").strip(),
                "url": url,
                "date": dt,
                "godot_version": detail.get("godot_version", ""),
                "version_string": detail.get("version_string", ""),
                "cost": detail.get("cost", ""),
                "author": detail.get("author", ""),
                "category_hint": detail.get("category", ""),
                "desc": strip_html(detail.get("description", ""))[:1200],
            }

            # 同一个插件被多个 Godot 版本各报了一次：只留最新那条
            if key in seen_urls:
                old = out[seen_urls[key]]
                if cand["date"] > old["date"]:
                    out[seen_urls[key]] = cand
                continue
            seen_urls[key] = len(out)
            out.append(cand)

    out.sort(key=lambda x: x["date"], reverse=True)
    return out


# ============================================================
# 来源 3：GitHub 检索
# ============================================================

def bucket_of(cand):
    """给候选分桶，用于同类限额。"""
    text = f"{cand.get('full_name', '')} {cand.get('desc', '')}"
    if AI_TOOL_RE.search(text):
        return "ai"
    if GAME_RE.search(text):
        return "game"
    return "other"


def is_godot_related(it):
    """必须和 Godot 明确相关：名字、描述或标签里出现 godot。"""
    blob = " ".join([
        it.get("name") or "",
        it.get("description") or "",
        " ".join(it.get("topics") or []),
    ]).lower()
    return "godot" in blob


def fetch_github_candidates(existing_urls):
    now = datetime.now(timezone.utc)
    d_new = (now - timedelta(days=GH_NEW_REPO_DAYS)).strftime("%Y-%m-%d")
    d_push = (now - timedelta(days=GH_PUSHED_WITHIN_DAYS)).strftime("%Y-%m-%d")
    d_recent = (now - timedelta(days=30)).strftime("%Y-%m-%d")

    queries = [
        # 新建仓库
        f"topic:godot created:>{d_new} stars:>={GH_MIN_STARS}",
        # 名字里带 godot 但没打 topic 的新仓库
        f"godot in:name created:>{d_push} stars:>={GH_MIN_STARS}",
        # 最近还在活跃的知名项目（大部分会和站内已有条目去重掉）
        f"topic:godot pushed:>{d_recent} stars:>={GH_MIN_STARS}",
    ]

    out = []
    seen = set()
    for q in queries:
        params = urllib.parse.urlencode({"q": q, "sort": "stars", "order": "desc", "per_page": 50})
        try:
            data = gh_get_json(f"/search/repositories?{params}")
        except Exception as e:
            print(f"  GitHub 检索失败({q})：{type(e).__name__}: {e}", flush=True)
            continue

        for it in data.get("items", []):
            url = (it.get("html_url") or "").strip()
            key = url.rstrip("/").lower()
            if not url or key in seen or key in existing_urls:
                continue
            if it.get("archived") or it.get("fork"):
                continue
            stars = int(it.get("stargazers_count") or 0)
            if stars < GH_MIN_STARS:
                continue
            full_name = it["full_name"]
            if full_name.lower() in EXCLUDE_REPOS:
                continue
            if EXCLUDE_NAME_RE.match(it.get("name") or ""):
                continue
            if not is_godot_related(it):
                continue
            pushed = parse_date(it.get("pushed_at", ""))
            if pushed is None or pushed < now - timedelta(days=GH_PUSHED_WITHIN_DAYS):
                continue
            seen.add(key)

            cand = {
                "kind": "repo",
                "origin": "GitHub检索",
                "full_name": full_name,
                "title": it["name"],
                "url": url,
                "date": pushed,
                "created": parse_date(it.get("created_at", "")),
                "stars": stars,
                "language": it.get("language") or "",
                "topics": it.get("topics") or [],
                "desc": (it.get("description") or "")[:600],
                "readme": "",   # 留到真要送审时再抓，省时间
            }
            cand["bucket"] = bucket_of(cand)
            out.append(cand)
        time.sleep(2)

    out.sort(key=lambda x: x["stars"], reverse=True)
    return out


# ============================================================
# AI 精选
# ============================================================

def ai_curate(cand, topics, categories):
    """
    调 AI 服务判断是否收录，并生成中文标题、介绍、主题、形态、标签。
    返回 dict 或 None（None = 不收 / 调用失败）。
    """
    key = ai_key()
    system = (
        "你是一个 Godot 游戏开发资源库的编辑。给你一条候选资源，请判断是否值得收录进「精选资源库」，"
        "并写中文标题与介绍。\n"
        "收录标准（宁缺毋滥）：只收真正对 Godot 开发者有价值的东西——成熟插件、有参考价值的开源工程、"
        "高质量教程、正式版发布或重大公告。跳过：内容空洞的个人练习、明显未完成且无说明的半成品、"
        "与 Godot 关系很弱的项目、纯广告。\n"
        "写标题与介绍必须遵守：\n"
        "1. 标题写成「中文名（英文原名）」的形式，中文名要让人一眼看懂它是干什么的。\n"
        "2. 介绍用 2~4 句中文，说人话，别堆术语。\n"
        "3. 必须保留原材料里出现过的关键信息：版本号、适用 Godot 版本、适用平台、功能状态"
        "（alpha/beta/实验/已停止维护）、破坏性变更、前置条件（需要自行编译、需要某个依赖等）。\n"
        "4. 原材料里没提到的要素，绝对不要编造。不确定就不写。\n"
        "5. 介绍里不要出现 star 数量。\n"
        "6. 输出纯文本，不要 Markdown 标题、不要序号。\n"
        "主题必须从给定的主题列表里选最贴切的一个，形态必须从给定的形态列表里选一个，"
        "tags 给 2~3 个简短中文标签（每个不超过 10 个字）。"
    )

    material = [f"来源类型：{cand['kind']}", f"原始标题：{cand['title']}", f"链接：{cand['url']}"]
    if cand.get("godot_version"):
        material.append(f"适用 Godot 版本：{cand['godot_version']}")
    if cand.get("version_string"):
        material.append(f"插件版本：{cand['version_string']}")
    if cand.get("cost"):
        material.append(f"许可：{cand['cost']}")
    if cand.get("author"):
        material.append(f"作者：{cand['author']}")
    if cand.get("category_hint"):
        material.append(f"官方分类：{cand['category_hint']}")
    if cand.get("stars"):
        material.append(f"GitHub star：{cand['stars']}（不要写进介绍）")
    if cand.get("language"):
        material.append(f"主要语言：{cand['language']}")
    if cand.get("topics"):
        material.append(f"仓库标签：{', '.join(cand['topics'][:8])}")
    if cand.get("desc"):
        material.append(f"原始描述：{cand['desc']}")
    if cand.get("readme"):
        material.append(f"README 节选：\n{cand['readme']}")

    user = "\n".join(material)
    user += f"\n\n可选主题（必须选其一）：{'、'.join(topics)}"
    user += f"\n可选形态（必须选其一）：{'、'.join(categories)}"
    user += "\n\n严格按下面的 JSON 格式返回，不要输出任何别的东西：\n"
    user += '{"include": true/false, "reason": "一句话说明为什么收或不收（20 字以内）", '
    user += '"title": "中文名（英文原名）", "description": "中文介绍", '
    user += '"topic": "主题", "category": "形态", "tags": ["标签1", "标签2"]}'

    payload = {
        "model": AI_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.3,
        "max_tokens": AI_MAX_TOKENS,
        # glm-4.7-flash 默认会先输出一大段思考过程（reasoning_content），
        # 实测 600 token 配额被思考吃光（597/600），正式回答 content 是空字符串，
        # 于是每条都被判「没按 JSON 格式回答」。这里显式关掉思考。
        "thinking": {"type": "disabled"},
    }

    # 免费档限流按分钟算（实测两次成功之间要隔 50~150 秒），
    # 所以用自适应间隔：撞限流就拉长，连续成功再慢慢缩回来。
    global _ai_last_call, _ai_interval
    gap = _ai_interval - (time.time() - _ai_last_call)
    if gap > 0:
        time.sleep(gap)

    last_err = None
    for attempt in range(AI_MAX_RETRY + 1):
        _ai_last_call = time.time()
        try:
            resp = http_post_json(AI_ENDPOINT, payload, timeout=AI_TIMEOUT, headers={
                "Authorization": f"Bearer {key}",
            })
            msg = resp["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            if not content:
                # 万一思考没关掉、正式回答还是空的，就从思考内容里兜底捞 JSON
                content = (msg.get("reasoning_content") or "").strip()
                if content:
                    print("  （正式回答为空，改从思考内容里找 JSON）", flush=True)
            last_err = None
            # 成功一次就把间隔往回缩，但不低于下限
            _ai_interval = max(AI_MIN_INTERVAL, _ai_interval * 0.8)
            break
        except urllib.error.HTTPError as e:
            last_err = e
            # 把服务端返回的正文打出来，才能看清是限流还是别的问题
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            if attempt < AI_MAX_RETRY and e.code in (429, 503):
                wait = _ai_interval + AI_RETRY_BACKOFF * (attempt + 1)
                # 撞限流说明当前间隔太短，直接加倍
                _ai_interval = min(AI_MAX_INTERVAL, _ai_interval * 2)
                print(f"  AI 限流(HTTP {e.code})，{wait:.0f} 秒后重试"
                      f"（{attempt + 1}/{AI_MAX_RETRY}，下次间隔调为 {_ai_interval:.0f}s）"
                      + (f"：{detail}" if detail else ""), flush=True)
                time.sleep(wait)
                continue
            # 400 多半是 thinking 这个参数服务端不认（比如换了别的模型）。
            # 去掉它再试一次，而不是整条候选作废。
            if e.code == 400 and payload.get("thinking"):
                print("  服务端不接受 thinking 参数，去掉后重试", flush=True)
                payload.pop("thinking", None)
                continue
            print(f"  AI 调用失败：HTTP {e.code} {detail}", flush=True)
            break
        except Exception as e:
            last_err = e
            if attempt < AI_MAX_RETRY and ("timed out" in str(e).lower() or "timeout" in str(e).lower()):
                wait = AI_RETRY_BACKOFF * (attempt + 1)
                print(f"  AI 超时，{wait} 秒后重试（{attempt + 1}/{AI_MAX_RETRY}）", flush=True)
                time.sleep(wait)
                continue
            break

    if last_err is not None:
        if not isinstance(last_err, urllib.error.HTTPError):
            print(f"  AI 调用失败：{type(last_err).__name__}: {last_err}", flush=True)
        return "ERROR"

    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        _set_ai_note("AI 没按 JSON 格式回答")
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        _set_ai_note("AI 回答的 JSON 解析失败")
        return None

    # 无论收不收，都把 AI 给的理由记下来；不收时主循环会打印，方便排查「为什么一条都没加」
    note = (obj.get("reason") or "").strip()
    _set_ai_note(note)

    if not obj.get("include"):
        return None
    desc = (obj.get("description") or "").strip()
    if not desc:
        _set_ai_note(note + "（AI 说要收，但没写介绍）" if note else "AI 说要收，但没写介绍")
        return None

    title = (obj.get("title") or "").strip() or cand["title"]
    topic = (obj.get("topic") or "").strip()
    if topic not in topics:
        topic = {"news": "版本动态", "asset": "插件/工具", "repo": "插件/工具"}[cand["kind"]]
    category = (obj.get("category") or "").strip()
    if category not in categories:
        category = {"news": "资讯与版本动态", "asset": "插件与编辑器工具",
                    "repo": "插件与编辑器工具"}[cand["kind"]]

    tags = []
    for tg in (obj.get("tags") or [])[:3]:
        if isinstance(tg, str) and tg.strip():
            tags.append(tg.strip()[:12])
    if not tags:
        tags = [{"news": "官方资讯", "asset": "官方插件库", "repo": "开源项目"}[cand["kind"]]]

    return {"title": title, "description": desc, "topic": topic, "category": category, "tags": tags}


# ============================================================
# 刷新已有条目的 star，并补齐缺失的发布时间
# ============================================================

def refresh_stars(data):
    """每次运行都过一遍站内 GitHub 条目：更新 star，顺手补上缺的 published。

    两者用的是同一个仓库接口返回的数据，所以不额外消耗 API 额度。

    顺带做死链巡检：仓库返回 404（改名或删除）时给条目标上 `dead: true`，
    前端会把它从列表里隐藏。数据不删——万一仓库只是改名后又恢复，
    下次运行查得到就会自动把标记去掉。
    """
    changed = 0
    for r in data.get("resources", []):
        if not r.get("starsReal"):
            continue
        rr = github_repo_from_url(r.get("url", ""))
        if not rr:
            continue
        owner, repo = rr
        try:
            info = gh_get_json(f"/repos/{owner}/{repo}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                if not r.get("dead"):
                    r["dead"] = True
                    r["deadSince"] = today_cn()
                    changed += 1
                    print(f"  死链（仓库已不存在，前端隐藏）：{owner}/{repo}", flush=True)
            else:
                print(f"  star 刷新失败 {owner}/{repo}：HTTP {e.code}", flush=True)
            continue
        except Exception as e:
            print(f"  star 刷新失败 {owner}/{repo}：{type(e).__name__}", flush=True)
            continue

        if r.get("dead"):
            r.pop("dead", None)
            r.pop("deadSince", None)
            changed += 1
            print(f"  死链已恢复：{owner}/{repo}", flush=True)

        new = int(info.get("stargazers_count") or 0)
        if new and new != r.get("stars"):
            print(f"  star 更新 {owner}/{repo}: {r.get('stars')} -> {new}", flush=True)
            r["stars"] = new
            changed += 1
        if not r.get("published"):
            pub = cn_date(parse_date(info.get("created_at", "")))
            if pub:
                r["published"] = pub
                changed += 1
    return changed


# ============================================================
# 主流程
# ============================================================

def main():
    # --dry-run：只跑流程打印结果，不写 resources.json。排查「为什么一条都没加」时用它，
    # 免得在本地试的时候把线上数据改乱。
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        print("【试跑模式】只打印结果，不会改动 resources.json", flush=True)

    if not token() and not dry_run:
        print("未检测到 GITHUB_TOKEN：star 刷新和仓库检索都依赖它，本次不改动任何数据。", flush=True)
        print("（GitHub Actions 里会自动提供；本地测试请先 export GITHUB_TOKEN=你的令牌）", flush=True)
        return
    if not token():
        print("未检测到 GITHUB_TOKEN：试跑模式下继续，GitHub 接口按未认证额度走（很紧，可能不够用）", flush=True)

    # 没配 AI key 时：star 刷新照常做（它不依赖 AI），但不做 AI 精选。
    ai_enabled = bool(ai_key())
    if not ai_enabled:
        print(f"未检测到 {AI_KEY_ENV}：本次只刷新 star，不做 AI 精选。", flush=True)
        print(f"（去仓库 Settings → Secrets and variables → Actions 添加名为 {AI_KEY_ENV} 的密钥）", flush=True)

    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    resources = data.get("resources", [])

    existing_urls = {r.get("url", "").rstrip("/").lower() for r in resources}
    existing_ids = {r.get("id") for r in resources}

    topics = sorted({r.get("topic") for r in resources if r.get("topic")})
    categories = sorted({r.get("category") for r in resources if r.get("category")})

    # ---- 0. 刷新 star ----
    print("== 刷新已有条目的 star ==", flush=True)
    if dry_run:
        print("试跑模式：跳过 star 刷新（它要挨个查 200 多个仓库，很慢且和排查无关）", flush=True)
    else:
        try:
            n = refresh_stars(data)
            print(f"star / 发布时间 / 死链 有变化的条目：{n}", flush=True)
        except Exception as e:
            print(f"star 刷新整体失败（不影响新增）：{type(e).__name__}: {e}", flush=True)

    # ---- 1. 抓候选 ----
    print("== 抓取候选 ==", flush=True)
    groups = []     # 每个来源一组，后面轮流送审

    try:
        news = fetch_rss_candidates()
        print(f"官方 RSS：{len(news)} 条", flush=True)
        groups.append(news)
    except Exception as e:
        print(f"官方 RSS 抓取失败：{type(e).__name__}: {e}", flush=True)

    try:
        assets = fetch_asset_candidates(existing_urls)
        print(f"Asset Library：{len(assets)} 条", flush=True)
        groups.append(assets)
    except Exception as e:
        print(f"Asset Library 抓取失败：{type(e).__name__}: {e}", flush=True)

    try:
        repos = fetch_github_candidates(existing_urls)
        print(f"GitHub 检索：{len(repos)} 条", flush=True)
        groups.append(repos)
    except Exception as e:
        print(f"GitHub 检索失败：{type(e).__name__}: {e}", flush=True)

    # 三个来源轮流送审（各取一条交替），而不是「一个来源取完再轮到下一个」。
    # AI 额度有限，顺序取的话 GitHub 检索的几十条会把额度吃光，
    # 官方资讯和插件库永远轮不上——之前站内来源单一就是这么来的。
    candidates = []
    for i in range(max((len(g) for g in groups), default=0)):
        for g in groups:
            if i < len(g):
                candidates.append(g[i])

    # ---- 2. 逐条精选 ----
    if not ai_enabled:
        # 没 key 就别抓候选白跑一趟，直接收尾
        print("跳过 AI 精选（未配置 key）", flush=True)
        candidates = []

    print("== AI 精选 ==", flush=True)
    added = 0
    ai_calls = 0
    ai_errors = 0
    ai_broken = False
    bucket_used = {}

    if ai_enabled and candidates:
        print(f"共 {len(candidates)} 条候选，最多送审 {MAX_AI_CALLS} 条、新增 {MAX_NEW_PER_RUN} 条", flush=True)
        print(f"模型 {AI_MODEL}，免费档限流较严，串行调用，预计耗时 {MAX_AI_CALLS * 60 // 60} 分钟以上", flush=True)

    for cand in candidates:
        if added >= MAX_NEW_PER_RUN:
            print(f"已达本次新增上限 {MAX_NEW_PER_RUN} 条，停止", flush=True)
            break
        if ai_calls >= MAX_AI_CALLS:
            print(f"已达本次 AI 调用上限 {MAX_AI_CALLS} 次，停止", flush=True)
            break
        # 单条失败已经重试过 2 次了，连续 3 条都失败才认定接口不可用。
        # （限流是常态，不能撞一次就整轮放弃。）
        if ai_errors >= 3:
            print("AI 连续 3 条都失败，接口不可用，本次停止送审", flush=True)
            ai_broken = True
            break

        key = cand["url"].rstrip("/").lower()
        if key in existing_urls:
            continue

        # 同类内容限额：AI 工具、游戏复刻这类容易刷屏的，每次最多收几条
        b = cand.get("bucket", "other")
        cap = BUCKET_CAPS.get(b)
        if cap is not None and bucket_used.get(b, 0) >= cap:
            print(f"  - 跳过({b} 类已达上限 {cap}): {cand['title']}", flush=True)
            continue

        # 官方资讯的噪音过滤
        if cand["kind"] == "news":
            if should_skip_news(cand["title"]):
                print(f"  - 跳过(测试版噪音): {cand['title']}", flush=True)
                continue
            info = rc_info(cand["title"])
            if info:
                newer = False
                for r in resources:
                    ri = rc_info(r.get("title", ""))
                    if ri and ri[0] == info[0] and ri[1] >= info[1]:
                        newer = True
                        break
                if newer:
                    print(f"  - 跳过(已有更新的 RC): {cand['title']}", flush=True)
                    continue

        # GitHub 项目送审前才抓 README，作为 AI 写介绍的事实依据
        if cand["kind"] == "repo" and not cand.get("readme"):
            owner, repo = cand["full_name"].split("/", 1)
            cand["readme"] = fetch_readme(owner, repo)

        ai_calls += 1
        result = ai_curate(cand, topics, categories)
        if result == "ERROR":
            ai_errors += 1
            continue
        ai_errors = 0
        if not result:
            note = f" —— {_ai_note}" if _ai_note else ""
            print(f"  - 不收(AI判定): {cand['title']}{note}", flush=True)
            continue

        # ---- 3. 生成条目 ----
        published = ""   # 项目本身的发布时间（北京时间日期）
        if cand["kind"] == "repo":
            new_id = "gh-" + slugify(cand["full_name"].replace("/", "-"))
            stars, stars_real, source = cand["stars"], True, "GitHub"
            published = cn_date(cand.get("created"))
        elif cand["kind"] == "asset":
            new_id = f"al-{cand['asset_id']}"
            stars, stars_real, source = 0, False, "AssetLib"
            rr = github_repo_from_url(cand["url"])
            if rr:
                try:
                    info = gh_get_json(f"/repos/{rr[0]}/{rr[1]}")
                    stars = int(info.get("stargazers_count") or 0)
                    stars_real = True
                    source = "GitHub"
                    published = cn_date(parse_date(info.get("created_at", "")))
                except Exception:
                    pass
        else:
            new_id = "news-" + hashlib.md5(cand["url"].encode("utf-8")).hexdigest()[:10]
            stars, stars_real, source = 0, False, "官方"
            published = cn_date(cand.get("date"))   # RSS 的发布时间

        if new_id in existing_ids:
            new_id = f"{new_id}-{len(existing_ids)}"

        entry = {
            "id": new_id,
            "title": result["title"],
            "category": result["category"],
            "tags": result["tags"],
            "url": cand["url"],
            "description": result["description"],
            "week": iso_week(cand["date"]),
            "added": today_cn(),   # 入站日期（北京时间），用于站内「更新日志」
            "published": published,  # 项目本身的发布时间，用于详情页展示
            "origin": cand.get("origin", ""),  # 从哪条渠道收进来的（官方RSS / AssetLib / GitHub检索）
            "stars": stars,
            "starsReal": stars_real,
            "source": source,
            "topic": result["topic"],
        }
        resources.append(entry)
        existing_urls.add(key)
        existing_ids.add(new_id)
        bucket_used[b] = bucket_used.get(b, 0) + 1
        added += 1
        print(f"  + 收录: {entry['title']}  [{entry['topic']} / {entry['source']}]", flush=True)
        print(f"     介绍: {entry['description']}", flush=True)
        if _ai_note:
            print(f"     理由: {_ai_note}", flush=True)

    data["resources"] = resources
    data["lastUpdated"] = today_cn()

    if dry_run:
        print("【试跑模式】以下内容本该写进 resources.json，但没有写：", flush=True)
        for e in resources[len(resources) - added:]:
            print(f"  · {e['title']}  [{e['topic']} / {e['source']}]  {e['url']}", flush=True)
    else:
        with open(JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"完成：新增 {added} 条，AI 调用 {ai_calls} 次，现有 {len(resources)} 条，"
          f"lastUpdated={data['lastUpdated']}", flush=True)

    # AI 全程调不通（端点失效、额度耗尽等）时让任务显式失败，
    # 否则 Actions 会显示绿色成功，但你以为收录到了内容，其实一条都没收到。
    if ai_broken and added == 0:
        print("错误：AI 接口不可用，本次没有收录任何内容", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
