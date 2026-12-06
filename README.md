# Godot 游戏开发资源库

一个「精选资源库」——每条内容都精挑细选、有明确来源、有中文介绍、分类清晰，不做机械的全量抓取。

## 内容

- **26 个主题**：草地/植被、地形/散布、水体、角色控制、摄像机、光照、天空/云、粒子/特效、后处理、复古/像素、渲染/Shader、音频、UI、动画/IK、网络/联机、对话/叙事、输入、AI/行为树、存档/数据、调试/性能、构建/发布、物理、XR/虚拟现实、入门/综合、版本动态等
- **6 种形态**：资讯与版本动态、教程与深度文章、插件与编辑器工具、素材与模板、项目与作品展示、官方入口与文档
- **多种来源**：GitHub、官方、官方文档、GodotShaders、教程博客、B站等

## 数据来源与版权

- 官方资讯来自 [Godot 官方 RSS](https://godotengine.org/rss.xml)
- 插件来自 [Godot Asset Library 官方接口](https://godotengine.org/asset-library/api/asset)
- 开源项目来自 GitHub 检索接口，star 数为接口实时值
- 本站为内容聚合与导航站，只收录标题、简短摘要与来源链接，不缓存原文全文
- 所有内容版权归原作者所有，摘要仅供预览，点击跳转原始来源

## 更新流程（AI 自动精选，可独立运行）

本站用智谱 GLM（免费档 AI）自动完成「抓取 → 筛选 → 精选 → 进站」，完全不依赖 WorkBuddy：

1. GitHub Actions 每日自动运行 `update.py`
2. **刷新 star 与发布时间**：把站内已有 GitHub 条目的 star 更新为最新值，顺带补齐缺失的 `published`
3. **抓候选**，三个来源：
   - Godot 官方 RSS（近 30 天）
   - Godot Asset Library（近 30 天有更新的插件，只取 Godot 4.4+）
   - GitHub 检索（star ≥ 50、一年内有推送）
4. **前置过滤**：跳过引擎/文档本体、awesome 清单、归档仓库、fork、与 Godot 无关的项目；
   AI 工具类（MCP / Agent Skill）和游戏复刻/Mod 类每次各最多收 2 条，避免同质内容刷屏
5. 调智谱 GLM，让 AI 判断「值不值得收」并写中文标题与介绍
   （严格保留版本号、适用平台、功能状态、破坏性变更、前置条件，原文没有的不许编造）
6. AI 判定值得收的写进 `resources.json`，**每次最多新增 10 条、最多送审 5 条**
7. Cloudflare Pages 自动重新发布上线

### 入库日期与更新日志

每条资源带一个 `added` 字段（`YYYY-MM-DD`，**北京时间**），记录它哪天进站。
站内的「更新日志」按这个字段统计近 7 天每天新增了多少条：点日期看 7 天概览，
在弹窗里再点某一天就看当天具体收录了什么。

- 脚本跑在 GitHub Actions 的美国机器上，系统时区是 UTC；因为任务在北京时间 10:00 运行，
  日期统一按 UTC+8 换算（`CN_TZ` / `today_cn()`），否则会记成前一天。
- 排序的「按时间」也优先用 `added`，缺失时退回 `week`。
- 历史条目的 `added` 是按实际进站日期回填的（现有 173 条均为 2026-12-06 建站当天入库）。

### 发布时间

`published` 字段（`YYYY-MM-DD`，北京时间）记录**项目本身**什么时候发布，和「哪天进站」的 `added` 是两回事：

- GitHub 项目：取仓库创建日期（`created_at`）
- 官方资讯：取 RSS 里的发布时间
- 插件库条目：能定位到 GitHub 仓库就取仓库创建日期，否则留空

拿不到可靠发布时间的条目（着色器站、教程博客、B站视频、官方文档页等）该字段为空，
详情页显示「未记录」，左栏「项目新旧」筛选把它们归到「未记录发布时间」一档。
**不会**为了填满而编一个日期。

### 来源渠道（origin）

`source` 记的是「链接在哪个站点」，`origin` 记的是「我们从哪条渠道收进来的」：
`官方RSS` / `AssetLib` / `GitHub检索` / `人工整理`。

这两者经常不一样：插件库（Asset Library）接口返回的 `browse_url` 是插件的 GitHub 仓库地址，
拿到后能查到 star，`source` 就成了 `GitHub`。只看 `source` 会误以为插件库这条线没产出。

### 三个来源轮流送审

AI 额度有限（`MAX_AI_CALLS`），所以候选是**三个来源轮流各取一条**送审，
而不是一个来源取完再轮到下一个。顺序取的话 GitHub 检索的几十条会把额度吃光，
官方资讯和插件库永远轮不上——站内来源单一就是这么来的。

### 死链巡检

每日刷新 star 时顺带检查仓库是否还在：返回 404（改名或删除）就给条目标上
`dead: true` 和 `deadSince`，前端会把它从列表里隐藏。数据不删——万一仓库恢复，
下次运行查得到会自动去掉标记。

**密钥**：仓库 Settings → Secrets and variables → Actions 里需要两个
`GITHUB_TOKEN`（GitHub 接口，Actions 自动提供）和 `AI_API_KEY`（智谱开放平台密钥）。
只配 `GITHUB_TOKEN` 时脚本照常刷新 star 与发布时间，但不做 AI 精选。

### 可调参数（都在 `update.py` 顶部）

| 参数 | 默认 | 作用 |
|---|---|---|
| `MAX_NEW_PER_RUN` | 10 | 每次运行最多新增几条 |
| `MAX_AI_CALLS` | 5 | 每次最多送审几条给 AI（15 条实测会全部撞限流、跑 76 分钟后失败） |
| `AI_MIN_INTERVAL` / `AI_MAX_INTERVAL` | 20 / 120 秒 | AI 调用间隔，遇限流自动翻倍退避 |
| `GH_MIN_STARS` | 50 | GitHub 收录门槛 |
| `GH_PUSHED_WITHIN_DAYS` | 365 | 多久内有推送才收 |
| `BUCKET_CAPS` | ai:2, game:2 | 同质类别每次上限 |
| `ASSET_GODOT_VERSIONS` | 4.4~4.7 | Asset Library 取哪些 Godot 版本 |

## 本地运行

```bash
# GITHUB_TOKEN 必填；AI_API_KEY 不填就只刷新 star 和发布时间
export GITHUB_TOKEN=xxx
export AI_API_KEY=xxx
python update.py
```

不设 GITHUB_TOKEN 时脚本直接退出、不改动任何数据（AI 精选与 star 刷新都依赖它）。

需要 Python 3.8+，无第三方依赖（只用标准库）。
