# Godot 游戏开发资源库

一个「精选资源库」——每条内容都精挑细选、有明确来源、有中文介绍、分类清晰，不做机械的全量抓取。

## 内容

- **24 个主题**：草地/植被、地形/散布、水体、角色控制、摄像机、光照、天空/云、粒子/特效、后处理、复古/像素、渲染/Shader、音频、UI、动画/IK、网络/联机、对话/叙事、输入、AI/行为树、存档/数据、调试/性能、构建/发布、入门/综合、版本动态等
- **6 种形态**：资讯与版本动态、教程与深度文章、插件与编辑器工具、素材与模板、项目与作品展示、官方入口与文档
- **多种来源**：GitHub、官方、AssetLib、GodotShaders、官方文档、B站、教程博客等

## 数据来源与版权

- 官方资讯来自 [Godot 官方 RSS](https://godotengine.org/rss.xml)
- 插件来自 [Godot Asset Library 官方接口](https://godotengine.org/asset-library/api/asset)
- 开源项目来自 GitHub 检索接口，star 数为接口实时值
- 本站为内容聚合与导航站，只收录标题、简短摘要与来源链接，不缓存原文全文
- 所有内容版权归原作者所有，摘要仅供预览，点击跳转原始来源

## 更新流程（AI 自动精选，可独立运行）

本站用 GitHub Models（免费 AI）自动完成「抓取 → 筛选 → 精选 → 进站」，完全不依赖 WorkBuddy：

1. GitHub Actions 每日自动运行 `update.py`
2. **刷新 star**：把站内已有 GitHub 条目的 star 更新为最新值
3. **抓候选**，三个来源：
   - Godot 官方 RSS（近 30 天）
   - Godot Asset Library（近 30 天有更新的插件，只取 Godot 4.4+）
   - GitHub 检索（star ≥ 50、一年内有推送）
4. **前置过滤**：跳过引擎/文档本体、awesome 清单、归档仓库、fork、与 Godot 无关的项目；
   AI 工具类（MCP / Agent Skill）和游戏复刻/Mod 类每次各最多收 2 条，避免同质内容刷屏
5. 调 GitHub Models，让 AI 判断「值不值得收」并写中文标题与介绍
   （严格保留版本号、适用平台、功能状态、破坏性变更、前置条件，原文没有的不许编造）
6. AI 判定值得收的写进 `resources.json`，**每次最多新增 10 条、最多送审 40 条**
7. Cloudflare Pages 自动重新发布上线

### 入库日期与更新日志

每条资源带一个 `added` 字段（`YYYY-MM-DD`，**北京时间**），记录它哪天进站。
站内的「更新日志」按这个字段统计近 7 天每天新增了多少条：点日期看 7 天概览，
在弹窗里再点某一天就看当天具体收录了什么。

- 脚本跑在 GitHub Actions 的美国机器上，系统时区是 UTC；因为任务在北京时间 10:00 运行，
  日期统一按 UTC+8 换算（`CN_TZ` / `today_cn()`），否则会记成前一天。
- 排序的「按时间」也优先用 `added`，缺失时退回 `week`。
- 历史条目的 `added` 是按实际进站日期回填的（现有 173 条均为 2026-12-06 建站当天入库）。

**首次使用前**：去 github.com/marketplace/models 同意一次使用条款（免费），即可调用 GitHub Models。

### 可调参数（都在 `update.py` 顶部）

| 参数 | 默认 | 作用 |
|---|---|---|
| `MAX_NEW_PER_RUN` | 10 | 每次运行最多新增几条 |
| `MAX_AI_CALLS` | 40 | 每次最多送审几条给 AI（防撞免费额度） |
| `GH_MIN_STARS` | 50 | GitHub 收录门槛 |
| `GH_PUSHED_WITHIN_DAYS` | 365 | 多久内有推送才收 |
| `BUCKET_CAPS` | ai:2, game:2 | 同质类别每次上限 |
| `ASSET_GODOT_VERSIONS` | 4.4~4.7 | Asset Library 取哪些 Godot 版本 |

## 本地运行

```bash
# 需要设置 GITHUB_TOKEN 环境变量（一个 GitHub Personal Access Token）
export GITHUB_TOKEN=xxx
python update.py
```

不设 GITHUB_TOKEN 时脚本直接退出、不改动任何数据（AI 精选与 star 刷新都依赖它）。

需要 Python 3.8+，无第三方依赖（只用标准库）。
