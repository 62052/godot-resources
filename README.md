# Godot 游戏开发资源库

一个「精选资源库」——每条内容都精挑细选、有明确来源、有推荐分、分类清晰，不做机械的全量抓取。

## 内容

- **8 大主题**：草地/植被、水体、光照、天空/云、粒子/特效、后处理、地形/散布、角色控制、复古/像素、入门/综合
- **5 大形态**：资讯与版本动态、教程与深度文章、插件与编辑器工具、素材与模板、项目与作品展示、官方入口与文档
- **多种来源**：GitHub、GodotShaders、官方文档、B站、教程博客等

## 数据来源与版权

- 资讯候选来自 [Godot 官方 RSS](https://godotengine.org/rss.xml)
- 本站为内容聚合与导航站，只收录标题、简短摘要与来源链接，不缓存原文全文
- 所有内容版权归原作者所有，摘要仅供预览，点击跳转原始来源

## 更新流程（AI 自动精选，可独立运行）

本站用 GitHub Models（免费 AI）自动完成「抓取 → 筛选 → 精选 → 进站」，完全不依赖 WorkBuddy：

1. GitHub Actions 每日自动运行 `update.py`
2. 抓取 Godot 官方 RSS 最新动态
3. 过滤噪音（dev snapshot / beta / 旧版 RC）
4. 调 GitHub Models，让 AI 判断「这条值不值得收」并写一句中文介绍（严格保留版本号、适用平台、不编造）
5. AI 判定值得收的，写进 `resources.json`
6. Cloudflare Pages 自动重新发布上线

**首次使用前**：去 github.com/marketplace/models 同意一次使用条款（免费），即可调用 GitHub Models。

## 本地运行

```bash
# 需要设置 GITHUB_TOKEN 环境变量（一个 GitHub Personal Access Token）
export GITHUB_TOKEN=xxx
python update.py
```

不设 GITHUB_TOKEN 时，脚本会跳过 AI 精选（只抓取、不写入），方便本地测试抓取部分。

需要 Python 3.8+，无第三方依赖（只用标准库）。
