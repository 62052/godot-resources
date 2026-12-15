#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Godot 资源库 · AI 自动精选脚本（可离开 WorkBuddy 独立运行）

定位：这是一个「精选资源库」，每条进站的内容都要精挑细选、有来源、有中文介绍。
本脚本用智谱 GLM（免费档 AI）自动完成「候选 → 精选 → 进站」全流程。

四个来源：
  1. Godot Asset Library 接口 —— 官方插件库（带版本号、许可、适用 Godot 版本）
  2. GitHub 检索接口          —— 新出现/活跃的 Godot 开源项目（带真实 star）
  3. GodotShaders             —— 社区着色器站（WordPress feed，要带 ?post_type=shader）
  4. Reddit r/godot           —— 社区推荐的新项目（只收贴了外链资源的帖子）

  官方 RSS 已于 2026-12-07 停用：实测零产出（抓到的全是 beta/dev snapshot 公告，
  被噪音过滤挡掉）。函数和常量还留着，main() 里不再调用。

流程：
  0. 刷新站内已有 GitHub 条目的 star、补发布时间、巡检死链
  1. 从各来源抓候选（轮流送审，避免某一个把 AI 额度吃光）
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

# 备用模型：主模型堵死（1305「该模型当前访问量过大」）时自动换下一个，不用干等。
#
# 2026-12-07 实测（同一个 key、同一个接口，只换模型名）：
#   glm-4.7-flash        ❌ 429/1305 全天堵死，0.3 秒就被拒
#   glm-4-flash          ✅ 0.8 秒通
#   glm-4.5-flash        ✅ 3.0 秒通
#   glm-4.5-air          ✅ 0.5 秒通
#   glm-4-flashx         ✅ 0.5 秒通
#   glm-zero-preview     ✅ 0.5 秒通
#   glm-4.6-flash        ❌ 403 无权访问
# 也就是说 1305 是「这个模型大家都在用」，不是「我们的额度用完了」——换模型立刻就好。
#
# 判断质量对比（同一批条目）：
#   glm-4-flash   把 61 star 的新项目 maneki-vfx 判成「精选」——太宽
#   glm-4.5-air   把 maneki-vfx 判成「尚可」——更准，符合它该去新鲜库的定位
# 所以顺序是：先用判断最准的，堵了再退到次优的。
# 注意：我们的硬门槛（star ≥ 100、存在 ≥ 30 天、Godot 专有痕迹）都不靠 AI，
# 所以即使 AI 判宽了，也不会把不合格的东西放进精选库——这是这套设计能容忍 AI 偏宽的原因。
AI_MODEL_FALLBACKS = ["glm-4.5-air", "glm-4.5-flash", "glm-4-flash"]
# 智谱免费档并发只有 1，且单次约 15~25 秒，必须串行、不能并发。
AI_MIN_INTERVAL = 20.0             # 两次调用之间的间隔下限（秒）
AI_MAX_INTERVAL = 300.0            # 撞限流后间隔上限（秒）
AI_TIMEOUT = 90                    # 单次调用超时（秒），免费档慢
AI_MAX_RETRY = 2                   # 一般失败后的重试次数（超时等）
AI_MAX_RETRY_429 = 4               # 撞 429 拥堵时的重试次数。免费档的 429 是「大家都在用这个模型」，
                                   # 属于共享拥堵而不是我们超额，等几分钟就好，所以多给几次机会
AI_RETRY_BACKOFF = 30              # 重试前额外等待（秒）
# 送审阶段的总时间预算（秒）。超了就停手，已经收进来的照样写进库。
# 2026-12-07 实测拥堵时一轮要跑 40 分钟以上，不设上限可能白跑一整天。
AI_RUN_BUDGET_SEC = 3600
# 输出 token 上限。思考模式已关（见 ai_curate），这个值只用来容纳 JSON 正文。
AI_MAX_TOKENS = 900

# ---------------- 来源 1：官方 RSS（已停用）----------------
# 2026-12-07 停用：实测零产出。#13 抓到 10 条全是「Dev snapshot: Godot 4.8 beta 5」
# 这类测试版公告，被 should_skip_news() 挡掉；剩一条 JetBrains 赞助新闻被 AI 判「尚可」丢弃。
# 常量和函数都留着，以后想收官方发布公告可以打开，main() 里已不再调用。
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
GH_MIN_STARS = 10            # 检索门槛：star 太少的小仓库不进站
GH_PUSHED_WITHIN_DAYS = 365  # 一年内必须有推送
GH_NEW_REPO_DAYS = 90        # 「新建仓库」检索窗口
# 每条检索翻几页。1 页 = 50 条，三条检索共 150 条；实测几天内就被 seen.json 吃光，
# 候选池归零、精选库断更（2026-12-15 查出）。翻 3 页能多捞 229 条没见过的。
# 代价：每次运行多 6 次搜索请求（搜索接口限流 30 次/分，带 token），完全吃得下。
GH_SEARCH_PAGES = 3

# ---------------- 来源 4：GodotShaders（着色器站）----------------
# 2026-12-07 实测接入。注意 URL 必须是 `?post_type=shader`：
# 站是 WordPress，着色器是自定义文章类型，不走默认 feed——
# `/feed/` 能返回 200 但里面 0 条（1064 字节的空壳），别被 HTTP 200 骗了。
# 实测 `feed/?post_type=shader` 返回 39 条，字段有 title / link / pubDate / creator / description。
SHADER_FEED = "https://godotshaders.com/feed/?post_type=shader"
SHADER_LOOKBACK_DAYS = 30
# 着色器站一次提交常是「一个作者连发好几个」（实测 12-06 那天一个人连发 4 个），
# 不限额的话同一天全是同一个人的东西。跟 BUCKET_CAPS 一样按类限额。
SHADER_MAX_PER_RUN = 3

# AI 没给出有效 topic / category / tags 时，按来源类型兜底。
# 2026-12-07 加 GodotShaders 时发现原来这三处是写死的字典硬取（`{...}[cand["kind"]]`），
# 新加一种 kind 就会 KeyError 把整轮炸掉。改成查表 + 默认值，以后加来源不用再动这里。
#
# 注意 topics / categories 不是固定列表，是 main() 里从现有条目**动态提取**的
# （`sorted({r.get("topic") for r in resources ...})`），AI 只能在里面选。
# 所以这里的兜底值必须是站内**已经存在**的值，否则 `if topic not in topics` 会把它丢掉、
# 落回默认的「插件/工具」——着色器就会被错归成插件。
# 查了 28 条存量着色器条目：topic 多为「渲染/Shader」「后处理」「水体」等，
# category 绝大多数是「素材与模板」。所以兜底取这两个。
# 兜底映射的值必须是站内真实存在的 topic/category，否则前端会出现一个
# 点进去是空的幽灵筛选项（test_sources.py 就在盯这个）。
#
# news 原来映射到「版本动态 / 资讯与版本动态」，但官方 RSS 已经关掉，
# 站内那 5 条新闻也移进归档库了，这两个值现在站内一条都没有。
# news 的代码路径还完整留着（只是 main() 不再调用 RSS 抓取），
# 万一以后重开 RSS，落到这里就会造出幽灵分类，所以改指向真实存在的值。
KIND_TOPIC = {"news": "入门/综合", "asset": "插件/工具", "repo": "插件/工具",
              "shader": "渲染/Shader", "reddit": "入门/综合"}
KIND_CATEGORY = {"news": "官方入口与文档", "asset": "插件与编辑器工具",
                 "repo": "插件与编辑器工具", "shader": "素材与模板",
                 "reddit": "项目与作品展示"}
KIND_TAG = {"news": "官方资讯", "asset": "官方插件库", "repo": "开源项目",
            "shader": "社区着色器", "reddit": "社区推荐"}

# ---------------- 来源 5：Reddit r/godot ----------------
# 2026-12-07 加入。**注意：本机网络封锁 Reddit**（www/old/api.reddit.com 全部
# 连接被重置 exit 56，而同一时刻 api.github.com 正常），所以这个来源在本地跑不了，
# 只能在 GitHub Actions（美国数据中心）里验证。代码按 Reddit 公开的 JSON 结构写，
# 但「实际能不能抓到、字段对不对」必须看第一次 Actions 日志。
#
# 用 /new.json 而不是 /top.json：要的是新项目，不是上周的热门帖。
REDDIT_URL = "https://www.reddit.com/r/godot/new.json?limit=50"
REDDIT_LOOKBACK_DAYS = 7
# Reddit 对无 UA 的请求直接 429/403，必须带一个能说明身份的 UA。
REDDIT_UA = "godot-resource-bot/1.0 (Godot 资源精选站自动收录)"
# 只收「指向站外资源的帖子」。r/godot 大量帖子是纯讨论（"how do I do X"）、
# 求助帖、或者只贴了截图/视频（reddit.com/.../comments/... 或 i.redd.it），
# 这些都不是可收录的资源。真正的资源帖会贴 GitHub / itch.io / 自己的站点。
REDDIT_LINK_HOSTS_ALLOW = (
    "github.com", "gitlab.com", "codeberg.org", "itch.io", "godotengine.org",
)
REDDIT_LINK_HOSTS_DENY = (
    "reddit.com", "redd.it", "i.redd.it", "v.redd.it", "imgur.com", "youtube.com",
    "youtu.be", "twitter.com", "x.com", "discord.com",
)
REDDIT_MAX_PER_RUN = 4

# 检索结果里混进来的「不是资源」的东西，直接挡掉，别浪费 AI 额度
EXCLUDE_REPOS = {
    "godotengine/godot",              # 引擎本体
    "godotengine/godot-docs",         # 官方文档仓库
    "godotengine/godot-website",
    "godotengine/godot-demo-projects",
    "godotengine/godot-builds",
    "redot-engine/redot-engine",      # 引擎分支
    # 通用游戏后端本体：不是 Godot 资源，只是「Godot 也能连」。
    # 它配套的 Godot 客户端已经单独收录（heroiclabs/nakama-godot），收本体等于重复又跑题。
    "heroiclabs/nakama",
}
EXCLUDE_NAME_RE = re.compile(r"^awesome-|^godot$", re.I)

# 通用后端 / 服务器本体：这类项目是给所有引擎用的，Godot 只是它支持的一环。
# 判定用「仓库名或描述自称是通用服务」+「主要语言不是 GDScript / C#」两个条件一起看，
# 单看任一条都会误伤——比如 Monke-Net 名字里有 server，但它就是给 Godot 写的（C#）。
GENERIC_BACKEND_RE = re.compile(
    r"\bgame (server|backend)\b|\bbackend (server|service)\b|\bauthoritative server\b|"
    r"\bmultiplayer (server|backend)\b|\bgame backend\b", re.I)
GODOT_LANGS = {"gdscript", "c#", "csharp"}

# Godot 专有痕迹：只有真的给 Godot 做过东西的仓库，README/描述里才会出现这些。
# 通用工具（通用后端、通用 AI 编程工具）哪怕支持 Godot，也只会提一句「支持 Godot」，
# 不会有插件目录、场景文件、GDScript 这些。
GODOT_MARK_RE = re.compile(
    r"addons/|plugin\.cfg|gdscript|\.gd\b|\.tscn\b|\.tres\b|gdextension|\.godot\b", re.I)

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
# 当时降到 5 条。2026-12-07 查明那次失败的真凶其实不是限流，而是模型把 600 token
# 全用在思考上、正式回答为空（已修，见 ai_curate 的 thinking 参数）。
#
# 2026-12-07 改成一天 3 次、每次送审 5 条；后来查明 1305 拥堵**换模型就能解决**
# （glm-4.7-flash 堵死时 glm-4-flash 0.8 秒就答），不用再靠「少送审」来规避，
# 所以加量到每次 10 条：3 次 × 10 = 30 条/天，比原来 15 条翻倍。
# 配合 03:23 的凌晨档（AI 最闲）+ 模型轮换，撞限流的概率大幅下降。
MAX_AI_CALLS = 10

# ---------------- 第二个库：「今日新鲜」 ----------------
# 新鲜库是「新项目的观察期」：存在不到 FRESH_YOUNG_DAYS 天的项目，不管 star 多少都收进来。
# 理由：新项目 star 天然少，用 star 卡它们是循环论证——没曝光就没 star，没 star 就没曝光。
# 2026-12-07 实测：检索门槛 50 → 10 能多捞 71 个候选（36 → 107），被挡在门外的里有
# tweens.gd、TressFX-Godot、pixelfx-godot 这种完全够格进精选库的。
#
# 留存 FRESH_KEEP_DAYS 天，到期后分流（见 promote_or_archive）：
#   star 不够 → 进「已归档」archived.json，标上原因
#   star 够 且 是成熟项目（存在 ≥ FRESH_MATURE_AGE_DAYS 天）→ 转精选库，**不要求还在更新**
#   star 够 且 是新项目 且 最近 FRESH_ACTIVE_DAYS 天还在更新 → 转精选库
#   star 够 但 是新项目 且 停更 → 归档（观察期就是看它活不活得下来）
#   仓库已 404 → 直接删
FRESH_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fresh.json")
ARCHIVED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archived.json")
FRESH_WITHIN_HOURS = 24        # 多久内新建/更新算「今日新鲜」（标题里那句「今日新建/更新」用）
FRESH_YOUNG_DAYS = 30          # 存在不到这么多天算「新项目」，进新鲜库观察
FRESH_KEEP_DAYS = 7            # 新鲜库只留这么多天，到期分流
FRESH_ACTIVE_DAYS = 30         # 到期时「还在更新」的判定窗口（只对年轻项目生效）
# 项目存在超过这么多天就算「成熟项目」，到期分流时**不再要求它还在更新**。
# 2026-12-07 用户指出：原来「star 够 且 最近 30 天有推送」是个「与」条件，
# 3000 star 的成熟插件只要三年没更新就被归档，而归档库 90 天后真删——
# 很多项目本来就该停更（功能做完、作者弃坑、被官方接手），停更不是缺点。
# 但活跃度不能完全不看，否则新项目观察期失去意义，所以按项目年龄分界。
FRESH_MATURE_AGE_DAYS = 365
FRESH_MAX_PER_RUN = 10         # 第二个库每次最多收几条（3 次 × 10 = 30 条/天）
ARCHIVED_KEEP_DAYS = 90        # 归档库只留这么多天，再往后真删掉

# ---------------- 一天多次运行 ----------------
# 一天跑 3 次（北京时间 10:00 / 15:00 / 20:00），每次少量送审。
# 为什么拆开：一次送审 15 条时，但凡中途撞上限流或网络抖一下，后面全废；
# 拆成 3 次、每次 5 条，单次失败只损失一小部分，而且总量还比原来多。
#
# 多次运行必须解决两件事，否则拆开反而更糟：
#   1. 被 AI 拒过的条目不能重复送审——不然每次都白烧额度在同一批垃圾上。
#      所以把送审过的链接记进 seen.json，多次运行之间共享。
#   2. star 刷新要挨个查 200 多个仓库，一天跑 3 次就是 3 倍 API 额度。
#      所以改成每天只在第一次运行时刷新（靠 seen.json 里记的日期判断）。
SEEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
SEEN_KEEP_DAYS = 14            # 送审记录留这么多天，旧的自动清掉
REFRESH_ONCE_PER_DAY = True    # star 刷新每天只做一次

# 精选库的硬门槛（不看 AI 怎么判，脚本自己卡）：
#   star 少于 MAIN_MIN_STARS，或者项目存在还不到 MAIN_MIN_AGE_DAYS 天，一律降为「尚可」。
# 理由：AI 判档位时偏宽，实测 15 条里 8 条给 5 分、0 条给 3 分，光靠它第二个库永远是空的。
MAIN_MIN_STARS = 100
MAIN_MIN_AGE_DAYS = 30
# 被硬门槛降档（star 不够 / 项目太新）时，分数封顶在这个值。
# 2026-12-08 之前是硬压到 3（当时 5 分制），现在 10 分制下封顶 7：
# 挡住「不够格却挂高分」的矛盾，同时保留 AI 判断的相对高低。
GATE_DOWNGRADE_CAP = 7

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

# 最近一次 AI 调用失败属于哪一类：
#   congestion = 429 拥堵（共享免费额度被别人占满，等一会儿就好，不算接口坏）
#   fatal      = 密钥错、端点没了、额度耗尽这类等也没用的错
_ai_error_kind = ""


def _set_ai_error_kind(kind):
    global _ai_error_kind
    _ai_error_kind = kind or ""


def _set_ai_note(note):
    global _ai_note
    _ai_note = (note or "").strip()


def http_get(url, timeout=30, headers=None, retries=2):
    """带重试的 GET。

    只重试网络层的错（握手失败、连接被中途掐断、读超时）。HTTP 错误码原样抛出去不重试——
    死链巡检就是靠 404 的 HTTPError 判断「仓库没了」，重试没有意义。

    2026-12-07 两次试跑都各有一条 GitHub 检索因为 SSL 连接被掐而整个失败，
    那一条查询的候选就全丢了，所以这里补上重试。
    """
    ctx = ssl.create_default_context()
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read()
        except urllib.error.HTTPError:
            raise
        except Exception as e:
            last = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise last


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


def is_fresh(cand, hours=FRESH_WITHIN_HOURS):
    """是不是「当天上传/更新」的内容。

    三种来源的判定方式不同：
      - GitHub 仓库：今天新建（created）或今天有推送（date = pushed_at）
      - 插件库条目：插件库的 modify_date 在窗口内
      - 官方资讯：RSS 的发布时间在窗口内
    用「最近 N 小时」而不是「自然日」，避免跨时区把昨天的东西算进来。
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    for field in ("created", "date"):
        dt = cand.get(field)
        if isinstance(dt, datetime) and dt >= cutoff:
            return True
    return False


def fresh_reason(cand):
    """给「今日新鲜」条目标一句是新建还是更新，前端好显示。"""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=FRESH_WITHIN_HOURS)
    created = cand.get("created")
    if isinstance(created, datetime) and created >= cutoff:
        return "今日新建"
    return "今日更新"


def score_cap_for(category, url):
    """按形态给分数封顶。返回 (上限, 原因)；不限时上限为 None。

    为什么要有：光靠提示词压不住。实测在提示词里写了正反例、写了「官方出品不等于
    开发者离不开」，AI 照样给「官方权威」这类空话理由、照样给高分——它从标题里
    「官方」二字就能认出来。文字提示有极限，那就用规则兜住。

    两条规则：
      - 资讯类（category = 资讯与版本动态）封顶 4 分。新闻、公告、赞助商消息、
        版本发布通知对开发者写代码毫无用处，不该跟 Terrain3D 这种领域标配并列。
      - 导航/入口页封顶 7 分。它本身不含内容，开发者点进去还得自己找。

    导航页怎么认：不能只看 category。「官方入口与文档」这一类里混着两种东西——
    GDScript 语言参考、着色器参考手册是**文档正文**，开发者天天查，9~10 分合理；
    官方资产库首页、论坛版块才是导航页。按 category 一刀切会把正文页误伤到 7 分。

    所以按 URL 判断：docs.godotengine.org 下有具体路径的是正文页，不限；
    其余（站点首页、列表页、论坛版块）按导航页封顶。

    特意豁免 docs.godotengine.org 根路径：它是文档主站，开发者天天从这进，
    10 分合理，跟「点进去还得自己找」的导航页不是一回事。
    """
    if category == "资讯与版本动态":
        return 4, "资讯类封顶 4"

    u = (url or "").rstrip("/").lower()
    if not u:
        return None, ""

    # 文档正文页：docs 域名下有足够深的路径，且不是语言版本目录本身
    if "docs.godotengine.org" in u:
        # 剥掉协议和域名后剩下的路径段数
        path = u.split("docs.godotengine.org", 1)[-1].strip("/")
        segs = [s for s in path.split("/") if s]
        # /en/stable/ 这种只有版本目录的算首页；再多一层就是具体页面
        if len(segs) >= 3:
            return None, ""
        # docs 根路径（文档主站）豁免
        if len(segs) == 0:
            return None, ""
        return 7, "文档目录页封顶 7"

    # 只有「官方入口与文档」这一类才可能是导航页，其他 category 不管
    if category != "官方入口与文档":
        return None, ""

    return 7, "入口/导航页封顶 7"


def apply_score_cap(score, category, url):
    """把分数压到形态允许的上限。返回 (新分数, 原因)。"""
    cap, why = score_cap_for(category, url)
    if cap is not None and score > cap:
        return cap, why
    return score, ""


def apply_main_gate(cand, tier, score, stars, stars_real):
    """精选库硬门槛：star 太少、或项目太新，一律降为「尚可」。

    不看 AI 怎么判，脚本自己卡——AI 判档位时偏宽（实测 15 条里 8 条给 5 分、0 条给 3 分），
    光靠它第二个库永远是空的。降档后只有「当天新建或更新」才收，进第二个库。

    两个门槛各自只认自己该认的字段：
      - star 门槛：只对**真实 star** 生效（`stars_real`）。着色器站、Reddit 帖子没有 star。
      - 年龄门槛：只认**项目创建时间** `cand["created"]`，不看 `published`。
        `published` 是展示字段，四个来源填的东西不一样：GitHub 填仓库创建日，
        着色器填提交日、Reddit 填帖子发布日。2026-12-07 实测发现拿它卡年龄会出事故：
        着色器抓取窗口正好 30 天，抓到的每一条都被判「才存在 N 天」降档，
        而着色器又不能进新鲜库（网页不是仓库，到期只会归档），结果一条都收不进来。
        发布日期跟项目年龄也是两回事：一个着色器 3 天前提交，可能人家早写了两个月。

    返回 (档位, 评分, 是否当天新鲜, 降档原因)；没降档时原因为空字符串。
    """
    fresh = is_fresh(cand)
    if tier != "精选":
        return tier, score, fresh, ""

    why = []
    if stars_real and stars < MAIN_MIN_STARS:
        why.append(f"star {stars} < {MAIN_MIN_STARS}")

    created = cand.get("created")
    if isinstance(created, datetime):
        age_days = (datetime.now(timezone.utc) - created).days
        if age_days < MAIN_MIN_AGE_DAYS:
            why.append(f"项目才存在 {age_days} 天")

    if why:
        # 降档时把分数封顶在 7，而不是像以前那样硬压到 3。
        # 脚本不该改 AI 对质量的判断，但也不能出现「被脚本判定不够格、却还挂着 9 分」
        # 这种自相矛盾。封顶 7 既挡住了矛盾，又保留了 AI 判断的相对高低（7 分和 4 分
        # 仍然有区别），这正是解绑的目的——分数要有区分度。
        return "尚可", min(score, GATE_DOWNGRADE_CAP), fresh, "、".join(why)
    return tier, score, fresh, ""


def is_young(cand, days=FRESH_YOUNG_DAYS):
    """是不是「新项目」（存在还不到 days 天）。没有创建时间的（插件库、官方资讯）算不算新？

    插件库和资讯没有 created，但它们本来就不走 star 门槛，所以一律当「不新」处理，
    免得它们被当成新项目塞进新鲜库。
    """
    created = cand.get("created")
    if not isinstance(created, datetime):
        return False
    return created >= datetime.now(timezone.utc) - timedelta(days=days)


def promote_or_archive(entry, info, now=None):
    """新鲜库条目到期了，判断该转精选、该删、还是该归档。

    info 是仓库接口返回的实时数据（star / pushed_at / created_at / 是否 404）；None 表示查不到。
    返回 ("promote" | "archive" | "delete", 原因)。

    规则：
      - 仓库 404（已删除或改名）→ delete，不留归档垃圾
      - star < MAIN_MIN_STARS → archive（star 不够，这条不因「停更」而变）
      - star 够 且 项目已存在 ≥ FRESH_MATURE_AGE_DAYS 天 → promote，**不要求它还在更新**
      - star 够 且 是新项目 且 最近 FRESH_ACTIVE_DAYS 天还在更新 → promote
      - star 够 但 是新项目 且 停更 → archive

    为什么成熟项目不要求活跃（2026-12-07 用户指出）：
    原来的规则是「star ≥ 100 **且** 最近 30 天有推送」，一个「与」条件。
    结果一个 3000 star、三年没更新的成熟插件会被归档，而归档库只留 90 天就真删——
    很多 Godot 项目本来就该停更：功能做完了、作者弃坑了、或者被官方接手了，
    它躺在那里依然好用。停更不是缺点。

    但活跃度不能完全不看，否则新鲜库这个「新项目观察期」就失去意义：
    新项目 star 停在 30、作者跑了，照样该归档。所以分界是**项目年龄**，不是活跃度本身。
    """
    now = now or datetime.now(timezone.utc)
    if info is None:
        return "archive", "仓库信息查不到（可能已改名或设为私有）"

    stars = int(info.get("stargazers_count") or 0)
    pushed = parse_date(info.get("pushed_at", ""))
    idle_days = (now - pushed).days if pushed else None
    active = pushed is not None and idle_days is not None and idle_days <= FRESH_ACTIVE_DAYS

    # 项目年龄：优先用接口返回的 created_at（实时、权威），退回条目里记的 published。
    # 查不到就当新项目处理（要求活跃）——宁可多观察一轮，也不能把成熟项目误归档。
    created = parse_date(info.get("created_at", "")) or parse_date(entry.get("published", ""))
    age_days = (now - created).days if created else None
    mature = age_days is not None and age_days >= FRESH_MATURE_AGE_DAYS

    if stars < MAIN_MIN_STARS:
        return "archive", f"star 停在 {stars}（精选库要 {MAIN_MIN_STARS}）"

    if mature:
        return "promote", f"star {stars}，项目已存在 {age_days} 天（成熟项目，不要求仍在更新）"

    if active:
        return "promote", f"star {stars}，最近 {idle_days} 天还在更新"

    if idle_days is None:
        return "archive", f"star {stars} 够，但最后更新时间查不到，无法确认是否还活着"
    return "archive", (f"star {stars} 够，但新项目已 {idle_days} 天没更新"
                       f"（观察期就是看它活不活得下来）")


def is_godot_project(cand):
    """仓库是不是「真的给 Godot 做过东西」，而不只是支持 Godot 的通用工具。

    靠 AI 判这件事不可靠——它会给通用后端写出「Godot 开发必备」这种话。
    所以用客观痕迹：主要语言是 GDScript / C#，或者 README、描述、标签里出现
    addons/、plugin.cfg、.gd、.tscn、GDExtension 这类只有 Godot 项目才有的东西。
    截断的 README 里找不到时，再抓一次全文找（走 raw 域名，不占 API 额度）。

    这个闸门放在送审之前：挡住误收，也省下 AI 额度。
    """
    if (cand.get("language") or "").strip().lower() in GODOT_LANGS:
        return True
    blob = " ".join([
        cand.get("readme") or "",
        cand.get("desc") or "",
        " ".join(cand.get("topics") or []),
    ])
    if GODOT_MARK_RE.search(blob):
        return True
    full_name = cand.get("full_name") or ""
    if "/" not in full_name:
        return True
    owner, repo = full_name.split("/", 1)
    full = fetch_readme(owner, repo, limit=30000)
    if not full:
        # README 抓不到（仓库没有 README，或网络没抓成功）就没有证据。
        # 没证据就不做判断，交给 AI——宁可多送审一条，也不能把 godot-rust/gdext
        # 这种 5000 多 star 的核心库因为 README 没抓到而误杀。
        return True
    return bool(GODOT_MARK_RE.search(full))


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
        # 每条检索翻 GH_SEARCH_PAGES 页。只取第一页是 2026-12-15 查出「精选库断更两天」的根因：
        # 第一页永远按 star 从高到低排，前 50 名几天内就全被 seen.json 记住了，
        # 于是候选池归零、每次跑都「一条都没得送审」，而后面几百条从没被看过。
        # 实测三条检索总命中 111 / 347 / 429 条，第一页全是见过的；翻 3 页能捞出 229 条新的。
        for page in range(1, GH_SEARCH_PAGES + 1):
            params = urllib.parse.urlencode({"q": q, "sort": "stars", "order": "desc",
                                             "per_page": 50, "page": page})
            try:
                data = gh_get_json(f"/search/repositories?{params}")
            except Exception as e:
                print(f"  GitHub 检索失败({q} 第{page}页)：{type(e).__name__}: {e}", flush=True)
                break

            items = data.get("items", [])
            if not items:      # 翻到头了，别再空转
                break

            for it in items:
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
                # 通用后端本体不收：自称是游戏服务器/后端，主要语言又不是 GDScript / C#，
                # 说明它是给所有引擎用的通用服务，Godot 只是它支持的一环。
                lang = (it.get("language") or "").strip().lower()
                if GENERIC_BACKEND_RE.search(f"{it.get('name', '')} {it.get('description') or ''}") \
                        and lang not in GODOT_LANGS:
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
# 来源 4：GodotShaders（着色器站）
# ============================================================

def fetch_shader_candidates(existing_urls):
    """从 GodotShaders 的 WordPress feed 抓着色器。

    三个坑（都是实测踩到的）：
      1. URL 必须带 `?post_type=shader`。`/feed/` 也返回 200，但里面 0 条——
         着色器是自定义文章类型，不走 WordPress 默认 feed。别被 200 骗了。
      2. 同一个人常连发好几个（实测 12-06 那天一人连发 4 个）。不限额的话
         一天收进来的全是同一个人的东西，所以按作者限额 SHADER_MAX_PER_RUN。
      3. 着色器没有 GitHub 仓库：没有 star、没有「项目年龄」。所以它不能走
         新鲜库（7 天后会因「不是 GitHub 仓库，无从判断」被归档，等于白收），
         AI 判「精选」就直接进精选库。这点在 main() 的分流里处理。
    """
    body = http_get(SHADER_FEED, timeout=45).decode("utf-8", "ignore")
    root = ET.fromstring(body)
    cutoff = datetime.now(timezone.utc) - timedelta(days=SHADER_LOOKBACK_DAYS)

    # creator 和 encoded 带 XML 命名空间，`findtext("creator")` 找不到它们
    # （实测会返回 None，作者全变「未知作者」、按作者限额直接失效；encoded 同理拿不到全文）。
    # ElementTree 的 findtext 要写完整 `{命名空间}标签名`。
    NS_DC = "{http://purl.org/dc/elements/1.1/}"
    NS_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"

    out = []
    per_author = {}
    seen = set()
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        key = link.rstrip("/").lower()
        if key in seen or key in existing_urls:
            continue

        dt = parse_date(it.findtext("pubDate") or "")
        if dt is None or dt < cutoff:
            continue

        author = (it.findtext(f"{NS_DC}creator") or "").strip() or "未知作者"
        if per_author.get(author, 0) >= SHADER_MAX_PER_RUN:
            continue

        seen.add(key)
        per_author[author] = per_author.get(author, 0) + 1
        out.append({
            "kind": "shader",
            "origin": "GodotShaders",
            "title": title,
            "url": link,
            "date": dt,
            "created": None,        # 没有「项目创建时间」这个概念
            "author": author,
            # description 是带 HTML 的摘要，encoded 是全文。都给 AI 当事实依据。
            "desc": strip_html(it.findtext("description") or "")[:600],
            "content": strip_html(it.findtext(f"{NS_CONTENT}encoded") or "")[:1500],
            "stars": 0,
            "readme": "",
            "bucket": "shader",
        })

    out.sort(key=lambda x: x["date"], reverse=True)
    return out


# ============================================================
# 来源 5：Reddit r/godot
# ============================================================

def _reddit_link_ok(url):
    """这个外链值不值得当资源收。

    r/godot 的帖子分三类：
      1. 贴了 GitHub / itch.io 等外链的「Show off my project」→ 要收
      2. 纯讨论 / 求助（self post，url 指向 reddit 自己的帖子页）→ 不收，没有可收录的东西
      3. 只贴了截图或视频（i.redd.it / v.redd.it / imgur / youtube）→ 不收，
         那是个图或一段视频，不是能用的资源
    """
    if not url:
        return False
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return False
    if host.startswith("www."):
        host = host[4:]
    if any(host == d or host.endswith("." + d) for d in REDDIT_LINK_HOSTS_DENY):
        return False
    return any(host == a or host.endswith("." + a) for a in REDDIT_LINK_HOSTS_ALLOW)


def fetch_reddit_candidates(existing_urls):
    """从 r/godot 的 new 列表里挑「贴了外链资源」的帖子。

    **本机跑不了**（2026-12-07 实测：Reddit 全部域名连接被重置，exit 56；
    同一时刻 api.github.com 正常，说明是网络封锁而不是脚本问题）。
    只能在 GitHub Actions 里验证。第一次跑要看日志确认：
      - 能不能拿到 200（Reddit 对 UA 很挑，403/429 就是 UA 或限流问题）
      - data.children 的结构跟下面写的一致
      - 外链白名单有没有漏掉常见站点
    """
    body = http_get(REDDIT_URL, timeout=45, headers={"User-Agent": REDDIT_UA})
    data = json.loads(body.decode("utf-8", "ignore"))
    cutoff = datetime.now(timezone.utc) - timedelta(days=REDDIT_LOOKBACK_DAYS)

    out = []
    seen = set()
    for child in (data.get("data") or {}).get("children") or []:
        d = child.get("data") or {}
        # 置顶帖是版规 / 每周讨论串，不是资源。
        # NSFW 不在这里挡：2026-12-07 改成「照收，但默认不显示」——收不收是内容质量问题，
        # 看不看是用户自己的选择，替用户决定不合适。标记带进条目，由前端设置里的
        # 「显示 NSFW 内容」开关控制（默认关，打开要过提醒和免责声明）。
        if d.get("stickied"):
            continue
        url = (d.get("url_overridden_by_dest") or d.get("url") or "").strip()
        if not _reddit_link_ok(url):
            continue
        key = url.rstrip("/").lower()
        if key in seen or key in existing_urls:
            continue

        dt = datetime.fromtimestamp(d.get("created_utc") or 0, tz=timezone.utc)
        if dt < cutoff:
            continue

        title = (d.get("title") or "").strip()
        if not title:
            continue

        seen.add(key)
        # 帖子的正文（selftext）常带项目说明，是 AI 写介绍的重要依据
        out.append({
            "kind": "reddit",
            "origin": "Reddit",
            "title": title,
            "url": url,
            "date": dt,
            "created": None,
            "author": (d.get("author") or "").strip(),
            "desc": title[:600],
            "content": (d.get("selftext") or "")[:1500],
            "stars": 0,
            "readme": "",
            "bucket": "reddit",
            # 留着分数让 AI 参考热度： upvotes 高的项目通常更值得收
            "ups": int(d.get("ups") or 0),
            # Reddit 的成人内容标记。前端默认隐藏，用户在设置里打开才显示。
            "nsfw": bool(d.get("over_18")),
        })
        if len(out) >= REDDIT_MAX_PER_RUN:
            break

    out.sort(key=lambda x: x["date"], reverse=True)
    return out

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
        "特别提醒：只在仓库标签里挂了个 godot、但本身是通用工具（通用后端服务器、通用 AI 编程工具、"
        "通用素材库等）的项目，不算 Godot 资源，不要收。\n"
        "godotUsage 这一栏必须写出**在 Godot 里具体怎么装、怎么调用**——"
        "用哪个插件 / 节点 / API、放在工程里哪个位置。只写「Godot 开发者必备」「对 Godot 有参考价值」"
        "这类空话不算数，写空字符串。判断依据只能是原材料里真实出现过的内容，不许推测。\n"
        "典型的不收：通用游戏后端 / 服务器本体（它是给所有引擎用的，Godot 只是能连上它；"
        "如果它有专门的 Godot 客户端或插件，该收的是那个，不是本体）。\n"
        "写标题与介绍必须遵守：\n"
        "1. 标题写成「中文名（英文原名）」的形式，中文名要让人一眼看懂它是干什么的。\n"
        "2. 介绍用 2~4 句中文，说人话，别堆术语。\n"
        "3. 必须保留原材料里出现过的关键信息：版本号、适用 Godot 版本、适用平台、功能状态"
        "（alpha/beta/实验/已停止维护）、破坏性变更、前置条件（需要自行编译、需要某个依赖等）。\n"
        "4. 原材料里没提到的要素，绝对不要编造。不确定就不写。\n"
        "5. 介绍里不要出现 star 数量。\n"
        "6. 输出纯文本，不要 Markdown 标题、不要序号。\n"
        "7. 如果原材料标了 NSFW（成人内容），介绍只写它是什么、怎么用，"
        "不写露骨细节、不复述成人内容本身。是否显示由用户在站点设置里自己决定。\n"
        "主题必须从给定的主题列表里选最贴切的一个，形态必须从给定的形态列表里选一个，"
        "tags 给 2~3 个简短中文标签（每个不超过 10 个字）。\n"
        "还要给两个判断：\n"
        "1. tier（档位），只能写「精选」或「尚可」两个字之一：\n"
        "   精选 = 成熟可用、有真实用户群（GitHub star 100 以上、插件库被广泛使用）、"
        "说明文档清楚、别人拿到就能上手用，而且已经存在 30 天以上。\n"
        "   尚可 = 看得出来有价值，但规模小 / 刚起步 / 文档少 / 只对特定场景有用 / 还没人验证过。\n"
        "   硬规则：GitHub star 少于 100、或者项目存在还不到 30 天，一律写「尚可」，不许写精选。\n"
        "   判断要严：一天里真正称得上「精选」的只有少数几条。拿不准、证据不足就写「尚可」，"
        "宁可低估不要高估。\n"
        "2. score（1~10 的整数），衡量这条资源对开发者的实用价值。\n"
        "   注意：score 和 tier 是两件事，不要互相迁就。tier 管「进哪个库」，"
        "score 管「质量在什么水平」。精选档里也完全应该有 6 分、7 分的东西——"
        "够格进精选库只说明它过了门槛，不代表它是同类里最好的。\n"
        "   分数是给正在做游戏的开发者看的，他要用它判断「值不值得我花时间」。"
        "所以衡量的是实用价值，不是权威性、不是名气、不是新闻价值。\n"
        "   打分锚点（照着这个给，不要一律给满分）：\n"
        "   10 = 开发者几乎离不开它：同类里没有替代品，或替代品明显更差。"
        "典型是官方文档主站、事实上的行业标准库。要极少给。\n"
        "   8~9 = 成熟好用、文档清楚、社区验证过，同类里的首选。遇到具体问题会先想到它。\n"
        "   6~7 = 能用、解决问题，但有短板（文档少 / 场景窄 / 维护不勤 / 替代品更好）\n"
        "   3~5 = 勉强可用，只在很特定的情况下才值得用\n"
        "   1~2 = 质量差或几乎没法用（正常情况下这种你该 include: false）\n"
        "   同一个来源里要拉开差距：如果连续几条都差不多，就该有的高有的低。\n"
        "   【重要】不要因为「官方」就给高分。官方出品不等于开发者离不开：\n"
        "     - 官方文档 / 教程 / 示例：开发者真会反复查、照着做 → 可以给 8~10\n"
        "     - 官方工具 / 插件：能直接装进项目用 → 按好用程度给 7~9\n"
        "     - 官方新闻 / 公告 / 赞助商消息 / 版本发布通知 / 捐赠 / 平台支持声明 / "
        "作品集视频：开发者不会拿它写代码，给 2~4 分，并且 include: false\n"
        "     - 拿不准时看它能不能帮开发者做出一行代码或解决一个具体问题，不能就给低分。\n"
        "   理由（reason）里不要用「官方出品」「权威」这类空话当主要依据，"
        "要写具体的：解决什么问题、为什么同类里首选、有什么短板。"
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
    if cand.get("nsfw"):
        material.append("内容标记：NSFW（成人内容）。介绍只描述它是什么、怎么用，不写露骨细节。")
    if cand.get("readme"):
        material.append(f"README 节选：\n{cand['readme']}")

    user = "\n".join(material)
    user += f"\n\n可选主题（必须选其一）：{'、'.join(topics)}"
    user += f"\n可选形态（必须选其一）：{'、'.join(categories)}"
    user += "\n\n严格按下面的 JSON 格式返回，不要输出任何别的东西：\n"
    user += '{"include": true/false, "tier": "精选"或"尚可", "score": 1到10的整数, '
    user += '"godotUsage": "Godot 开发者具体怎么用它（说不出来就写空字符串）", '
    user += '"reason": "一句话说明为什么收或不收（20 字以内）", '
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
    _set_ai_error_kind("")
    # 模型轮换：主模型堵死时换备用模型。实测 1305 是「这个模型大家都在用」，
    # 换模型名立刻就通（glm-4.7-flash 堵死时 glm-4-flash 0.8 秒就答），
    # 比干等 30 秒再重试快得多，所以优先换模型。
    models = [AI_MODEL] + [m for m in AI_MODEL_FALLBACKS if m != AI_MODEL]
    model_idx = 0
    tried_models = set()
    # 换模型和「等一轮再试」必须分开计数。共用一个 attempt 会互相吃额度：
    # 4 个模型各试一次就占掉 4 次 attempt，留给「所有模型都不行、等等再试」的
    # 只剩 1 轮（约 50 秒），等于几乎不等就判额度耗尽、整轮 AI 精选放弃。
    # 所以这里用总次数兜底，另外单独数等待轮次。
    waits = 0
    timeouts = 0
    # 预算是「每轮把每个模型都试一遍」×（等待轮数 + 超时轮数）。
    # 之前按 len(models)+重试数 给，4 模型 × 2 轮就把它用完了，
    # 结果等不满 4 轮就退出，fatal 判断形同虚设。
    max_attempts = len(models) * (AI_MAX_RETRY_429 + AI_MAX_RETRY + 1)
    for attempt in range(max_attempts):
        _ai_last_call = time.time()
        tried_models.add(models[model_idx])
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
            # 403「无权访问」也是换模型能解决的（glm-4.6-flash 就是这样）
            if e.code in (429, 503, 403):
                # 智谱的 429 有两种：1305「该模型当前访问量过大」和
                # 1302「您的账户已达到速率限制」。两者都是**这一秒不能打**，
                # 换个模型或等一会儿就好——实测 1302 时 glm-4-flash 0.5 秒就正常回答。
                #
                # 这里原来把 1302/1303 当成「额度真用完了，等也没用」直接 fatal 退出，
                # 是个实测出来的错判：结果是一旦撞上速率限制，那一轮的 AI 精选
                # 就整个不跑了，白白丢一次更新。现在改成跟 1305 一样换模型 + 拉长间隔，
                # 只有把所有模型都试过、还等过几轮依然不行，才认定是真没额度。
                _set_ai_error_kind("congestion")
                # 还有没用过的备用模型 → 直接换，不等
                nxt = next((i for i in range(len(models)) if models[i] not in tried_models), None)
                if nxt is not None:
                    print(f"  模型 {models[model_idx]} 不可用(HTTP {e.code})，换 {models[nxt]}"
                          + (f"：{detail[:80]}" if detail else ""), flush=True)
                    model_idx = nxt
                    payload["model"] = models[model_idx]
                    continue
                if waits < AI_MAX_RETRY_429:
                    waits += 1
                    wait = _ai_interval + AI_RETRY_BACKOFF * waits
                    # 撞限流说明当前间隔太短，直接加倍
                    _ai_interval = min(AI_MAX_INTERVAL, _ai_interval * 2)
                    print(f"  所有模型都不可用，{wait:.0f} 秒后重试"
                          f"（{waits}/{AI_MAX_RETRY_429}，下次间隔调为 {_ai_interval:.0f}s）"
                          + (f"：{detail[:80]}" if detail else ""), flush=True)
                    time.sleep(wait)
                    # 等完一轮，所有模型都可以重新试了
                    tried_models.clear()
                    model_idx = 0
                    payload["model"] = models[0]
                    continue
                # 模型全试过、也等满几轮了还是同一个错，才认定额度真没了
                if ("1302" in detail) or ("1303" in detail) or ("额度" in detail):
                    _set_ai_error_kind("fatal")
                    print(f"  AI 额度确实用尽：HTTP {e.code} {detail}", flush=True)
                    break
                print(f"  AI 拥堵重试 {AI_MAX_RETRY_429} 轮仍失败：HTTP {e.code} {detail}", flush=True)
                break
            # 400 多半是 thinking 这个参数服务端不认（比如换了别的模型）。
            # 去掉它再试一次，而不是整条候选作废。
            if e.code == 400 and payload.get("thinking"):
                print("  服务端不接受 thinking 参数，去掉后重试", flush=True)
                payload.pop("thinking", None)
                continue
            _set_ai_error_kind("fatal")
            print(f"  AI 调用失败：HTTP {e.code} {detail}", flush=True)
            break
        except Exception as e:
            last_err = e
            _set_ai_error_kind("congestion")   # 超时、连接被掐都属于「等一会儿再试」
            if timeouts < AI_MAX_RETRY and ("timed out" in str(e).lower() or "timeout" in str(e).lower()):
                timeouts += 1
                wait = AI_RETRY_BACKOFF * timeouts
                print(f"  AI 超时，{wait} 秒后重试（{timeouts}/{AI_MAX_RETRY}）", flush=True)
                time.sleep(wait)
                # 超时不代表这个模型不行，下一轮所有模型都可以重新试
                tried_models.clear()
                model_idx = 0
                payload["model"] = models[0]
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

    # score：AI 给的 1~10 分。缺失或非法时按 6 分算，避免因格式小错丢条目。
    try:
        score = int(obj.get("score"))
    except (TypeError, ValueError):
        score = 6
    score = max(1, min(10, score))

    # tier：档位，决定这条进精选库还是进「今日新鲜」。
    # 2026-12-07 实测：只让 AI 打 1~5 分时它几乎全给 5 分，第二个库一条都收不到。
    # 所以改成让 AI 做「精选 / 尚可」二选一，并给了明确的判定标准。
    #
    # 2026-12-08 解绑：原来还有一行 `score = min(score, 3) if tier == "尚可" else max(score, 4)`，
    # 把分数按档位夹死——精选档的条目分数被硬抬到至少 4，尚可档被硬压到最多 3。
    # 进精选库的前提就是档位为「精选」，于是精选库里只可能出现 4 或 5，
    # 而 AI 习惯性给满分，结果 6 条全是 5 分，一点鉴别意义都没有。
    # 现在分数只表示质量高低，档位只决定进哪个库，两者互不迁就。
    # tier 缺失时才用分数兜底推档位（这只是兜底，不是绑定）。
    tier = (obj.get("tier") or "").strip()
    if tier not in ("精选", "尚可"):
        tier = "精选" if score >= 7 else "尚可"

    # godotUsage：AI 必须说得出「Godot 开发者具体怎么用它」。
    # 说不出来说明它只是个挂了 godot 标签的通用工具（通用后端、通用 AI 编程工具等），不收。
    # 这是挡住 Nakama 那类误收的关键——只靠标签里有没有 godot 挡不住。
    usage = (obj.get("godotUsage") or "").strip()
    if not usage:
        _set_ai_note((note + "；" if note else "") + "AI 说不出 Godot 怎么用它，按通用工具处理")
        return None

    if not obj.get("include"):
        return None
    desc = (obj.get("description") or "").strip()
    if not desc:
        _set_ai_note(note + "（AI 说要收，但没写介绍）" if note else "AI 说要收，但没写介绍")
        return None

    title = (obj.get("title") or "").strip() or cand["title"]
    topic = (obj.get("topic") or "").strip()
    if topic not in topics:
        topic = KIND_TOPIC.get(cand["kind"], "插件/工具")
    category = (obj.get("category") or "").strip()
    if category not in categories:
        category = KIND_CATEGORY.get(cand["kind"], "插件与编辑器工具")

    tags = []
    for tg in (obj.get("tags") or [])[:3]:
        if isinstance(tg, str) and tg.strip():
            tags.append(tg.strip()[:12])
    if not tags:
        tags = [KIND_TAG.get(cand["kind"], "开源项目")]

    return {"title": title, "description": desc, "topic": topic, "category": category,
            "tags": tags, "score": score, "tier": tier, "godotUsage": usage}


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

    # 送审记录：一天跑多次时，靠它避免把同一批条目反复送审（白烧 AI 额度）。
    # 结构：{"urls": {链接: 日期}, "lastStarRefresh": "YYYY-MM-DD"}
    seen_data = {"urls": {}, "lastStarRefresh": ""}
    if os.path.exists(SEEN_PATH):
        try:
            with open(SEEN_PATH, "r", encoding="utf-8") as f:
                seen_data = json.load(f)
        except Exception as e:
            print(f"seen.json 读取失败，按空记录处理：{type(e).__name__}: {e}", flush=True)
    seen_urls = seen_data.get("urls") or {}
    # 清掉太久以前的记录，免得文件无限膨胀
    seen_cutoff = (datetime.now(CN_TZ) - timedelta(days=SEEN_KEEP_DAYS)).strftime("%Y-%m-%d")
    seen_urls = {k: v for k, v in seen_urls.items() if (v or "") >= seen_cutoff}
    if seen_urls:
        print(f"已有送审记录 {len(seen_urls)} 条（{SEEN_KEEP_DAYS} 天内），本次不再重复送审", flush=True)

    # 第二个库「今日新鲜」：读进来，到期的分流掉（转精选 / 归档 / 删）
    fresh_data = {"resources": [], "lastUpdated": ""}
    if os.path.exists(FRESH_PATH):
        try:
            with open(FRESH_PATH, "r", encoding="utf-8") as f:
                fresh_data = json.load(f)
        except Exception as e:
            print(f"fresh.json 读取失败，按空库处理：{type(e).__name__}: {e}", flush=True)
    fresh_items = fresh_data.get("resources", [])

    # 第三个库「已归档」：到期没达标的条目放这儿，前端能查
    archived_data = {"resources": [], "lastUpdated": ""}
    if os.path.exists(ARCHIVED_PATH):
        try:
            with open(ARCHIVED_PATH, "r", encoding="utf-8") as f:
                archived_data = json.load(f)
        except Exception as e:
            print(f"archived.json 读取失败，按空库处理：{type(e).__name__}: {e}", flush=True)
    archived_items = archived_data.get("resources", [])

    # 归档库自己也要清：超过 ARCHIVED_KEEP_DAYS 的真删掉，不然会无限膨胀
    arch_cutoff = (datetime.now(CN_TZ) - timedelta(days=ARCHIVED_KEEP_DAYS)).strftime("%Y-%m-%d")
    before_arch_prune = len(archived_items)
    archived_items = [r for r in archived_items if (r.get("archivedAt") or "") >= arch_cutoff]
    archived_pruned = before_arch_prune - len(archived_items)
    if archived_pruned:
        print(f"「已归档」清理超期条目：{before_arch_prune} → {len(archived_items)}", flush=True)

    # ---- 新鲜库到期分流 ----
    # 留够 FRESH_KEEP_DAYS 天的在库里观察；到期的查一次仓库实时数据再决定去向。
    keep_cutoff = (datetime.now(CN_TZ) - timedelta(days=FRESH_KEEP_DAYS)).strftime("%Y-%m-%d")
    still_fresh, due = [], []
    for r in fresh_items:
        (due if (r.get("added") or "") < keep_cutoff else still_fresh).append(r)

    promoted = archived_new = dropped = 0
    if due and not dry_run:
        print(f"== 新鲜库到期分流（{len(due)} 条到期）==", flush=True)
        for r in due:
            rr = github_repo_from_url(r.get("url", ""))
            info = None
            if rr:
                try:
                    info = gh_get_json(f"/repos/{rr[0]}/{rr[1]}")
                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        dropped += 1
                        print(f"  ✗ 删除(仓库已不存在)：{r.get('title')}", flush=True)
                        continue
                    print(f"  ? 查询失败 {rr[0]}/{rr[1]}：HTTP {e.code}，先留着下次再看", flush=True)
                    still_fresh.append(r)
                    continue
                except Exception as e:
                    print(f"  ? 查询失败 {rr[0]}/{rr[1]}：{type(e).__name__}，先留着下次再看", flush=True)
                    still_fresh.append(r)
                    continue
            else:
                # 插件库 / 官方资讯条目没有 GitHub 仓库可查，到期直接归档
                archived_new += 1
                item = dict(r)
                item["archivedAt"] = today_cn()
                item["archiveReason"] = "不是 GitHub 仓库，无从判断是否达标"
                archived_items.append(item)
                print(f"  · 归档：{r.get('title')}（不是 GitHub 仓库）", flush=True)
                continue

            act, why = promote_or_archive(r, info)
            if act == "promote":
                key = r.get("url", "").rstrip("/").lower()
                if key in existing_urls:
                    dropped += 1
                    print(f"  ✗ 删除(精选库已有)：{r.get('title')}", flush=True)
                    continue
                entry = dict(r)
                entry.pop("freshType", None)
                entry.pop("archiveReason", None)
                entry["id"] = r["id"] if r["id"] not in existing_ids else f"{r['id']}-{len(existing_ids)}"
                entry["stars"] = int(info.get("stargazers_count") or r.get("stars") or 0)
                entry["starsReal"] = True
                entry["promotedFrom"] = "fresh"     # 留个记号：它是从新鲜库升上来的
                resources.append(entry)
                existing_urls.add(key)
                existing_ids.add(entry["id"])
                promoted += 1
                print(f"  ↑ 转精选：{r.get('title')}（{why}）", flush=True)
            else:
                item = dict(r)
                item["archivedAt"] = today_cn()
                item["archiveReason"] = why
                item["stars"] = int(info.get("stargazers_count") or r.get("stars") or 0)
                archived_items.append(item)
                archived_new += 1
                print(f"  · 归档：{r.get('title')}（{why}）", flush=True)
        fresh_items = still_fresh
        if promoted or archived_new or dropped:
            print(f"分流结果：转精选 {promoted} 条，归档 {archived_new} 条，删除 {dropped} 条，"
                  f"继续观察 {len(still_fresh)} 条", flush=True)
    elif due and dry_run:
        print(f"试跑模式：有 {len(due)} 条新鲜条目到期，跳过分流（不查仓库、不改数据）", flush=True)

    fresh_urls = {r.get("url", "").rstrip("/").lower() for r in fresh_items}
    fresh_ids = {r.get("id") for r in fresh_items}
    fresh_added = 0

    topics = sorted({r.get("topic") for r in resources if r.get("topic")})
    categories = sorted({r.get("category") for r in resources if r.get("category")})

    # ---- 0. 刷新 star ----
    # 一天跑多次时，star 刷新每天只做一次：它要挨个查 200 多个仓库，
    # 跑 3 次就是 3 倍 API 额度，而且 star 一天之内也不会变。
    print("== 刷新已有条目的 star ==", flush=True)
    fresh_dead_changed = 0
    today = today_cn()
    already_refreshed = (seen_data.get("lastStarRefresh") or "") == today
    if dry_run:
        print("试跑模式：跳过 star 刷新（它要挨个查 200 多个仓库，很慢且和排查无关）", flush=True)
    elif REFRESH_ONCE_PER_DAY and already_refreshed:
        print(f"今天（{today}）已经刷新过 star，跳过——一天多次运行时只在第一次刷新", flush=True)
    else:
        try:
            n = refresh_stars(data)
            print(f"star / 发布时间 / 死链 有变化的条目：{n}", flush=True)
        except Exception as e:
            print(f"star 刷新整体失败（不影响新增）：{type(e).__name__}: {e}", flush=True)
        # 「今日新鲜」库同样要巡检：新鲜条目多是刚冒出来的新仓库，
        # 删得比老项目快得多，不巡检就会在库里留一堆点进去 404 的死链接。
        # refresh_stars 只查 starsReal 的条目，也就是 GitHub 仓库，插件库和资讯不受影响。
        if fresh_items:
            try:
                fresh_dead_changed = refresh_stars(fresh_data)
                print(f"「今日新鲜」库 star / 死链 有变化的条目：{fresh_dead_changed}", flush=True)
            except Exception as e:
                print(f"「今日新鲜」巡检失败（不影响新增）：{type(e).__name__}: {e}", flush=True)
        seen_data["lastStarRefresh"] = today

    # ---- 1. 抓候选 ----
    print("== 抓取候选 ==", flush=True)
    groups = []     # 每个来源一组，后面轮流送审

    # 官方 RSS 已停用（2026-12-07）：实测零产出。#13 抓到 10 条，全是
    # 「Dev snapshot: Godot 4.8 beta 5」这类测试版公告，被 should_skip_news() 挡掉；
    # 剩下一条 JetBrains 赞助新闻被 AI 判「尚可」丢弃。跑一次请求换不来任何收录。
    # 函数本体留着（以后想收官方发布公告可以打开），只是不再调用。
    # RSS_ENABLED = False

    try:
        assets = fetch_asset_candidates(existing_urls | fresh_urls)
        print(f"Asset Library：{len(assets)} 条", flush=True)
        groups.append(assets)
    except Exception as e:
        print(f"Asset Library 抓取失败：{type(e).__name__}: {e}", flush=True)

    try:
        repos = fetch_github_candidates(existing_urls | fresh_urls)
        print(f"GitHub 检索：{len(repos)} 条", flush=True)
        # GitHub 候选是按 star 从高到低排的。直接按这个顺序送审，前 15 条全是几千 star
        # 的老项目，star 10~50 的新项目排在百来条的尾巴上，永远轮不到 AI——
        # 「检索门槛降到 10」和「新鲜库收新项目」就都白改了。
        # 所以分三桶轮转：年轻新项目 / 成熟项目 / 当天更新的老项目。
        # 年轻的排最前——它们最需要曝光，也最难进精选库；
        # 「当天更新的老项目」放最后，它们本来多数也够格进精选库，不急。
        repos_young = [c for c in repos if is_young(c)]
        repos_old = [c for c in repos if not is_young(c) and not is_fresh(c)]
        repos_fresh = [c for c in repos if not is_young(c) and is_fresh(c)]
        repos = []
        for i in range(max(len(repos_young), len(repos_old), len(repos_fresh))):
            if i < len(repos_young):
                repos.append(repos_young[i])
            if i < len(repos_old):
                repos.append(repos_old[i])
            if i < len(repos_fresh):
                repos.append(repos_fresh[i])
        print(f"  其中年轻新项目 {len(repos_young)} 条、成熟项目 {len(repos_old)} 条、"
              f"当天更新的老项目 {len(repos_fresh)} 条，已按此顺序轮转", flush=True)
        groups.append(repos)
    except Exception as e:
        print(f"GitHub 检索失败：{type(e).__name__}: {e}", flush=True)

    try:
        shaders = fetch_shader_candidates(existing_urls | fresh_urls)
        print(f"GodotShaders：{len(shaders)} 条", flush=True)
        groups.append(shaders)
    except Exception as e:
        print(f"GodotShaders 抓取失败：{type(e).__name__}: {e}", flush=True)

    try:
        reds = fetch_reddit_candidates(existing_urls | fresh_urls)
        print(f"Reddit r/godot：{len(reds)} 条", flush=True)
        groups.append(reds)
    except Exception as e:
        # 本机网络封锁 Reddit，这里必然失败；Actions 里才看得到真实结果。
        print(f"Reddit 抓取失败：{type(e).__name__}: {e}", flush=True)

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
    ai_errors = 0        # 真·失败（密钥错、额度耗尽）连续计数
    ai_congestion = 0    # 拥堵/超时导致整条候选没送成的次数
    ai_broken = False
    bucket_used = {}
    ai_started = time.time()

    if ai_enabled and candidates:
        print(f"共 {len(candidates)} 条候选，最多送审 {MAX_AI_CALLS} 条、新增 {MAX_NEW_PER_RUN} 条", flush=True)
        print(f"模型 {AI_MODEL}，免费档限流较严，串行调用，预计耗时 {MAX_AI_CALLS * 60 // 60} 分钟以上"
              f"（总时间预算 {AI_RUN_BUDGET_SEC // 60} 分钟）", flush=True)

    for cand in candidates:
        if added >= MAX_NEW_PER_RUN:
            print(f"已达本次新增上限 {MAX_NEW_PER_RUN} 条，停止", flush=True)
            break
        if ai_calls >= MAX_AI_CALLS:
            print(f"已达本次 AI 调用上限 {MAX_AI_CALLS} 次，停止", flush=True)
            break
        # 时间预算：拥堵时一轮能跑 40 分钟以上，不设上限可能白跑一整天。
        if time.time() - ai_started > AI_RUN_BUDGET_SEC:
            print(f"送审已耗时 {AI_RUN_BUDGET_SEC // 60} 分钟，到时间预算，停止送审"
                  f"（已收到的内容照常入库）", flush=True)
            break
        # 连续 3 条都是「等也没用」的错（密钥错、额度耗尽）才认定接口不可用。
        # 拥堵和超时不算——那是共享免费额度被占满，等一会儿就好，不能撞一次就整轮放弃。
        if ai_errors >= 3:
            print("AI 连续 3 条都失败（不是拥堵），接口不可用，本次停止送审", flush=True)
            ai_broken = True
            break
        if ai_congestion >= 5:
            print(f"AI 连续 {ai_congestion} 条都因拥堵/超时没送成，本次停止送审"
                  f"（已收到的内容照常入库）", flush=True)
            break

        key = cand["url"].rstrip("/").lower()
        if key in existing_urls or key in fresh_urls:
            continue
        # 一天跑多次：前几天送审过的（不管当时收没收）不再重复送审，
        # 否则每次运行都从同一批候选开头，被拒的那批会一遍遍白烧 AI 额度。
        if key in seen_urls:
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

        # 通用工具挡在送审之前：仓库里找不到任何 Godot 专有痕迹，就不浪费 AI 额度了。
        # Reddit 帖子指向 GitHub 仓库时同样要过这道闸门——r/godot 里也会贴通用工具
        # （"我做了个支持 Godot 的 XX 工具"）。着色器站不用查：它整站都是 Godot 着色器。
        _rr = github_repo_from_url(cand.get("url", "")) if cand["kind"] == "reddit" else None
        if cand["kind"] == "repo" or _rr:
            if cand["kind"] == "reddit":
                # 借用仓库信息让 is_godot_project 有东西可查
                cand["full_name"] = f"{_rr[0]}/{_rr[1]}"
                cand["readme"] = fetch_readme(_rr[0], _rr[1])
                cand["language"] = ""
                cand["topics"] = []
            if not is_godot_project(cand):
                print(f"  - 不收(仓库里没有 Godot 专有痕迹，疑似通用工具): {cand['title']}", flush=True)
                seen_urls[key] = today_cn()   # 记下来，下次运行不再查它
                continue

        ai_calls += 1
        seen_urls[key] = today_cn()       # 送审前就记：即使这次调用失败，也不重复送
        result = ai_curate(cand, topics, categories)
        if result == "ERROR":
            # 拥堵/超时不算接口坏：只记次数，不触发「连续失败就整轮放弃」。
            # 真·失败（密钥错、额度耗尽）才累加 ai_errors。
            if _ai_error_kind == "fatal":
                ai_errors += 1
            else:
                ai_congestion += 1
            continue
        ai_errors = 0
        ai_congestion = 0
        if not result:
            note = f" —— {_ai_note}" if _ai_note else ""
            print(f"  - 不收(AI判定): {cand['title']}{note}", flush=True)
            continue

        score = result.get("score", 6)
        tier = result.get("tier", "尚可")
        fresh = is_fresh(cand)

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
                    # 同步 cand["created"]：年龄门槛只认这个字段。
                    # 不同步的话，查到了仓库真实创建时间却用不上，等于漏卡。
                    cand["created"] = parse_date(info.get("created_at", ""))
                except Exception:
                    pass
        elif cand["kind"] == "shader":
            # 着色器站是网页不是仓库：没有 star、没有项目创建时间。
            # 所以 apply_main_gate 两个门槛都不对它生效——stars_real=False 跳过 star 门槛，
            # cand["created"] 是 None 跳过年龄门槛。AI 判「精选」就进精选库。
            new_id = "sh-" + hashlib.md5(cand["url"].encode("utf-8")).hexdigest()[:10]
            stars, stars_real, source = 0, False, "GodotShaders"
            published = cn_date(cand.get("date"))   # 着色器的提交日期（仅用于展示）
        elif cand["kind"] == "reddit":
            # Reddit 帖子指向的外链多半是 GitHub 仓库：能查到就补上真实 star 和创建时间，
            # 查不到（itch.io、个人站点）就当普通网页处理，不走 star 和年龄门槛。
            new_id = "rd-" + hashlib.md5(cand["url"].encode("utf-8")).hexdigest()[:10]
            stars, stars_real, source = 0, False, "Reddit"
            published = cn_date(cand.get("date"))   # 帖子的发布时间（仅用于展示）
            rr = github_repo_from_url(cand["url"])
            if rr:
                try:
                    info = gh_get_json(f"/repos/{rr[0]}/{rr[1]}")
                    stars = int(info.get("stargazers_count") or 0)
                    stars_real = True
                    source = "GitHub"
                    published = cn_date(parse_date(info.get("created_at", "")))
                    # 同步 cand["created"]：查到了仓库真实创建时间就该照常卡年龄门槛，
                    # 不然「指向新仓库的帖子」会绕过门槛直接进精选库。
                    cand["created"] = parse_date(info.get("created_at", ""))
                except Exception:
                    pass
        else:
            new_id = "news-" + hashlib.md5(cand["url"].encode("utf-8")).hexdigest()[:10]
            stars, stars_real, source = 0, False, "官方"
            published = cn_date(cand.get("date"))   # RSS 的发布时间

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

        # ---- 精选库硬门槛：star 太少、或项目太新，一律降为「尚可」----
        tier, score, fresh, why = apply_main_gate(cand, tier, score, stars, stars_real)
        if why:
            print(f"  · 降档({why})，不够精选库门槛: {cand['title']}", flush=True)

        # ---- 形态限幅：资讯类封顶 4、导航页封顶 7 ----
        # 放在硬门槛之后：硬门槛管「够不够格进精选库」，限幅管「分数别虚高」。
        score, cap_why = apply_score_cap(score, entry["category"], entry["url"])
        if cap_why:
            print(f"  · 限幅({cap_why})：{cand['title']}", flush=True)

        # ---- AI 的评估结果写进条目本身（两个库都写）----
        # 以前只在「今日新鲜」的条目上写 score/tier/godotUsage/aiReason，直接进精选库的条目
        # 把 AI 写好的「怎么用」和判断理由全扔了；而且从新鲜库晋升上来的条目因为是整条复制
        # 反而带着这些字段，同一个库里两种规格。2026-12-07 统一成：先写进 entry，
        # 下面分流时不用再各自补一遍。
        entry["score"] = score
        entry["tier"] = tier
        entry["godotUsage"] = result.get("godotUsage", "")
        entry["aiReason"] = _ai_note or ""

        # NSFW 标记只在为真时才写：存量 216 条没有这个字段，只在真的时候写，
        # 就不会给它们凭空加上一个「NSFW」标记。
        if cand.get("nsfw"):
            entry["nsfw"] = True

        # ---- 分流 ----
        # 进「今日新鲜」的条件是「新」：要么 24 小时内新建/更新，要么是存在还不到
        # FRESH_YOUNG_DAYS 天的新项目（不管 star 多少——新项目 star 天然少，用 star 卡
        # 是循环论证）。评估通过（AI 说要收、说得出怎么用）就收。
        # 不是新的：只有「精选」且过了硬门槛才进精选库，其余丢掉。
        #
        # 例外：着色器**永远不进新鲜库**。新鲜库是「新项目观察期」，到期要查 GitHub 仓库
        # 判断 star 和活跃度；着色器是网页不是仓库，到期只会得到「不是 GitHub 仓库，
        # 无从判断是否达标」然后被归档——收进来 7 天就扔，白折腾。
        # 所以着色器只有两条路：AI 判「精选」→ 直接进精选库；判「尚可」→ 不收。
        young = is_young(cand)
        if cand["kind"] != "shader" and (fresh or young):
            if fresh_added >= FRESH_MAX_PER_RUN:
                print(f"  - 跳过(「今日新鲜」已达上限 {FRESH_MAX_PER_RUN}): {cand['title']}", flush=True)
                continue
            fid = new_id if new_id not in fresh_ids else f"{new_id}-{len(fresh_ids)}"
            fentry = dict(entry)
            fentry["id"] = fid
            # 标题里那句标记：24 小时内新建叫「今日新建」，24 小时内更新叫「今日更新」，
            # 只是「年轻」但今天没动静的叫「新项目·观察中」
            fentry["freshType"] = fresh_reason(cand) if fresh else "新项目·观察中"
            fresh_items.append(fentry)
            fresh_urls.add(key)
            fresh_ids.add(fid)
            fresh_added += 1
            print(f"  + 今日新鲜({fentry['freshType']} / 评分 {score}): {fentry['title']}  [{fentry['topic']}]", flush=True)
            print(f"     介绍: {fentry['description']}", flush=True)
            continue

        if tier != "精选":
            print(f"  - 不收(尚可，且不是新项目): {cand['title']}", flush=True)
            continue

        if new_id in existing_ids:
            new_id = f"{new_id}-{len(existing_ids)}"
        entry["id"] = new_id

        resources.append(entry)
        existing_urls.add(key)
        existing_ids.add(new_id)
        bucket_used[b] = bucket_used.get(b, 0) + 1
        added += 1
        print(f"  + 收录(精选 / 评分 {score}): {entry['title']}  [{entry['topic']} / {entry['source']}]", flush=True)
        print(f"     介绍: {entry['description']}", flush=True)
        if _ai_note:
            print(f"     理由: {_ai_note}", flush=True)

    data["resources"] = resources
    data["lastUpdated"] = today_cn()

    fresh_data["resources"] = fresh_items
    fresh_data["lastUpdated"] = today_cn()
    archived_data["resources"] = archived_items
    archived_data["lastUpdated"] = today_cn()

    # 新鲜库到期分流时列表会变（原条目被移走），所以这里用「是否动过」而不是长度比较
    fresh_changed = bool(fresh_added or fresh_dead_changed or promoted or archived_new or dropped
                         or len(due) > 0)

    if dry_run:
        print("【试跑模式】以下内容本该写进 resources.json，但没有写：", flush=True)
        for e in resources[len(resources) - added:]:
            print(f"  · {e['title']}  [{e['topic']} / {e['source']}]  {e['url']}", flush=True)
        print("【试跑模式】以下内容本该写进 fresh.json，但没有写：", flush=True)
        for e in fresh_items[len(fresh_items) - fresh_added:]:
            print(f"  · {e['title']}  [{e['freshType']} / 评分 {e['score']}]  {e['url']}", flush=True)
        print(f"【试跑模式】本次送审过 {len(seen_urls)} 条记录本该写进 seen.json，但没有写", flush=True)
    else:
        with open(JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        # 第二、三个库只在有变动时才写，避免每天产生无意义的空提交
        if fresh_changed or not os.path.exists(FRESH_PATH):
            with open(FRESH_PATH, "w", encoding="utf-8") as f:
                json.dump(fresh_data, f, ensure_ascii=False, indent=2)
        if archived_new or archived_pruned or not os.path.exists(ARCHIVED_PATH):
            with open(ARCHIVED_PATH, "w", encoding="utf-8") as f:
                json.dump(archived_data, f, ensure_ascii=False, indent=2)
        # 送审记录每次都要写：它就是多次运行之间「谁已经送过了」的唯一依据
        seen_data["urls"] = seen_urls
        with open(SEEN_PATH, "w", encoding="utf-8") as f:
            json.dump(seen_data, f, ensure_ascii=False, indent=2)

    print(f"完成：主库新增 {added} 条（另有 {promoted} 条从新鲜库升上来），"
          f"「今日新鲜」新增 {fresh_added} 条（库内 {len(fresh_items)} 条），"
          f"本次归档 {archived_new} 条（归档库共 {len(archived_items)} 条），"
          f"AI 调用 {ai_calls} 次（其中 {ai_congestion} 次因拥堵/超时没送成），"
          f"主库现有 {len(resources)} 条，lastUpdated={data['lastUpdated']}", flush=True)

    # AI 全程调不通（端点失效、额度耗尽等）时让任务显式失败，
    # 否则 Actions 会显示绿色成功，但你以为收录到了内容，其实一条都没收到。
    # 纯拥堵不算错：那是免费档被大家占满，今天没收成明天再来。
    if ai_broken and added == 0 and fresh_added == 0:
        print("错误：AI 接口不可用，本次没有收录任何内容", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
