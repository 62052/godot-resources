#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给精选库里没有 AI 评分的老条目补分。

为什么需要它：2026-12-07 之前写入端根本没存 score 字段，所以精选库 216 条老条目
的 score 全是空的，只有之后新增的条目才有。分数是给人做参考的，一半条目没有就没意义。

用法（在仓库根目录跑）：
    python rescore.py                 # 评所有没分的条目
    python rescore.py --limit 20      # 只评 20 条（分批跑，免得一口气撞限流）
    python rescore.py --dry-run       # 只打印会评哪些，不调 AI、不写盘

特点：
  - 每评完一条就写盘，中断了也不丢已评的，重跑自动跳过有分的
  - 只补 score 和 aiReason，不动标题、介绍、档位、归属——重评是为了给人参考，
    不是借机把条目踢出精选库
  - 模型拥堵时自动换备用模型（和 update.py 同一套）
  - star 是重要信号：几千 star 的核心库和 100 star 的小插件不是一个水平，
    提示词里明确要求 AI 把这个算进去
"""
import json
import os
import re
import sys
import time
import urllib.error

import update as u

JSON_PATH = u.JSON_PATH

SYSTEM = (
    "你是一个 Godot 游戏开发资源库的编辑。给你一条已经收录的资源，"
    "请给它的质量打分（1~10 的整数）。\n"
    "\n"
    "先想清楚：这个分数是给**正在做游戏的开发者**看的，"
    "他要用它来判断「这东西值不值得我花时间」。"
    "所以分数衡量的是**对开发者的实用价值**，不是权威性、不是名气、不是新闻价值。\n"
    "\n"
    "打分锚点（照着这个给，不要一律给满分）：\n"
    "10 = 开发者几乎离不开它：同类里没有替代品，或替代品明显更差。"
    "典型是官方文档主站、事实上的行业标准库。\n"
    "8~9 = 成熟好用、文档清楚、社区验证过，同类里的首选。遇到具体问题我会先想到它。\n"
    "6~7 = 能用、解决问题，但有短板（文档少 / 场景窄 / 维护不勤 / 有更好的替代品）\n"
    "3~5 = 勉强可用，只在很特定的情况下才值得用\n"
    "1~2 = 质量差或几乎没法用\n"
    "\n"
    "要求：\n"
    "1. 只根据给的信息判断，不要编造。信息不足就往中间给（6 或 7），别给高分。\n"
    "2. 要拉开差距。绝大多数资源是「能用」到「成熟好用」之间，也就是 6~9 分；"
    "10 分要极少给，必须是「同类里真的没有替代品」才给。\n"
    "3. GitHub star 是重要参考：几千 star 说明社区验证过，100 star 说明只是小众工具。"
    "但别只看 star——star 少但文档清楚、解决具体问题的也能到 7 分。\n"
    "4. 介绍里提到的负面信息（alpha / beta / 已停止维护 / 需要自行编译 / 仅限某平台）"
    "要把分数往下压。\n"
    "\n"
    "5. 【重要】不要因为「官方」就给高分。「官方出品」不等于「开发者离不开」，"
    "这两件事没有必然关系。官方也可能发布对开发者没用的东西。"
    "标题里带「官方」二字不是给分理由——要看它具体是什么、开发者拿它干什么。\n"
    "   - 官方文档、官方教程、官方示例：开发者真会反复查、照着做 → 可以给 8~10\n"
    "   - 官方工具、官方插件：能直接装进项目用 → 按好用程度给 7~9\n"
    "   - 官方新闻、公告、赞助商消息、版本发布通知、捐赠、平台支持声明、"
    "作品集视频 → 开发者不会拿它写代码，给 2~4 分。理由要写「是资讯不是资源」\n"
    "   - 一个**入口/导航页**（论坛版块、资产库首页、资源合集列表）："
    "它本身不含内容，开发者点进去还得自己找 → 最多 7 分，别给 9。\n"
    "   - 拿不准是资源还是资讯时，看它能不能帮开发者**做出一行代码或解决一个具体问题**，"
    "不能就给低分。\n"
    "\n"
    "6. 理由里不要用「官方出品」「权威」「官方教程」这类空话当主要依据，"
    "要写具体的东西：它解决什么问题、为什么同类里首选、有什么短板。"
    "比如写「地形生成事实标准，生态成熟」而不是「官方出品」。\n"
    "   反例（不要这样写）：「官方权威，参数详解实用」「官方教程，标准实现」\n"
    "   正例（要这样写）：「讲透泛光/景深每个参数怎么调，查参数时离不开」\n"
    "\n"
    "7. 材料里没有来源站点，也没有推荐指数——只有真实 GitHub star 才算社区验证的"
    "硬证据。信息不足就往 6~7 给，不要因为「听起来很厉害」就往 9~10 猜。\n"
)


def build_material(r):
    """把条目里已有的信息拼成给 AI 的材料。

    刻意不给「来源站点」。实测发现这个字段在帮倒忙：AI 一看到「官方文档」
    就往「权威」上靠，理由全变成「官方出品」这类空话，分数也虚高。
    它是官方还是社区，跟「对开发者有多大用处」本来就没有必然关系。

    也不给非 GitHub 的「推荐指数」。那是我早年手工填的印象分（100、80、300
    之类），跟实际价值毫无关系——实测 AI 照样拿它当依据，于是出现
    「粒子系统文档 100 分」比「后处理文档 80 分」评分更高的荒唐结果。
    """
    m = [f"标题：{r.get('title', '')}", f"链接：{r.get('url', '')}"]
    if r.get("description"):
        m.append(f"介绍：{r['description']}")
    if r.get("topic"):
        m.append(f"主题：{r['topic']}")
    if r.get("category"):
        m.append(f"形态：{r['category']}")
    if r.get("tags"):
        m.append(f"标签：{'、'.join(r['tags'])}")
    # 只有真实 GitHub star 才给——它是社区验证的硬证据
    if r.get("starsReal") and r.get("stars"):
        m.append(f"GitHub star：{r['stars']}（真实值，社区验证程度的硬证据）")
    if r.get("godotUsage"):
        m.append(f"在 Godot 里怎么用：{r['godotUsage']}")
    return "\n".join(m)


def call_ai(material, model_idx=0):
    """调一次 AI。返回 (score, reason) 或 None。

    429/503/403 一律当成「这个模型现在忙」，换下一个备用模型。
    关键点：1302/1303（速率限制）**也要换模型**。第一次实测就是错在这里——
    智谱的 1302 说的是「您请求太频繁」，不是额度耗尽，换个模型立刻就通；
    当初把它当成额度用尽直接 return None，结果 214 条一条都评不出来。
    """
    models = [u.AI_MODEL] + [m for m in u.AI_MODEL_FALLBACKS if m != u.AI_MODEL]
    payload = {
        "model": models[model_idx],
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": material
             + '\n\n严格按 JSON 返回，不要输出别的东西：'
             + '{"score": 1到10的整数, "reason": "一句话理由（20字以内）"}'},
        ],
        "temperature": 0.3,
        "max_tokens": 200,          # 只要一个数字加一句话，用不着大配额
        "thinking": {"type": "disabled"},
    }
    tried = set()
    idx = model_idx
    for _ in range(len(models)):
        tried.add(models[idx])
        try:
            resp = u.http_post_json(u.AI_ENDPOINT, payload, timeout=u.AI_TIMEOUT, headers={
                "Authorization": f"Bearer {u.ai_key()}",
            })
            msg = resp["choices"][0]["message"]
            content = (msg.get("content") or "").strip() or \
                      (msg.get("reasoning_content") or "").strip()
            if not content:
                # 空回答可能是这个模型的问题，换下一个试试，别直接当失败
                nxt = next((i for i in range(len(models)) if models[i] not in tried), None)
                if nxt is None:
                    return None
                print(f"    {models[idx]} 回答为空，换 {models[nxt]}", flush=True)
                idx = nxt
                payload["model"] = models[idx]
                continue
            m = re.search(r"\{.*\}", content, re.S)
            if not m:
                nxt = next((i for i in range(len(models)) if models[i] not in tried), None)
                if nxt is None:
                    return None
                print(f"    {models[idx]} 没给 JSON，换 {models[nxt]}", flush=True)
                idx = nxt
                payload["model"] = models[idx]
                continue
            obj = json.loads(m.group(0))
            try:
                score = int(obj.get("score"))
            except (TypeError, ValueError):
                return None
            return max(1, min(10, score)), (obj.get("reason") or "").strip()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:160]
            except Exception:
                pass
            # 只有 429/503/403 是「换个模型可能就好」；其他状态码（401 密钥错、
            # 404 端点没了）换模型也白搭，直接放弃这条。
            if e.code not in (429, 503, 403):
                print(f"    AI 报错 HTTP {e.code}：{detail}，跳过这条", flush=True)
                return None
            nxt = next((i for i in range(len(models)) if models[i] not in tried), None)
            if nxt is None:
                print(f"    所有模型都不可用（HTTP {e.code} {detail}），稍后重试", flush=True)
                return None
            print(f"    {models[idx]} 不可用（{detail[:60]}），换 {models[nxt]}", flush=True)
            idx = nxt
            payload["model"] = models[idx]
        except Exception as e:
            # 超时、连接被掐、回答格式怪……全都不该让整轮崩掉。
            # 第一次实测就是漏了这个：ssl 读超时抛 TimeoutError，而这里只 catch 了
            # HTTPError，结果 211 条一条都没评完就整个脚本挂了。
            # 当成拥堵处理：还有没用过的模型就换一个，都试过就返回 None 交给外层等。
            nxt = next((i for i in range(len(models)) if models[i] not in tried), None)
            if nxt is None:
                print(f"    {type(e).__name__}: {str(e)[:80]}，稍后重试", flush=True)
                return None
            print(f"    {type(e).__name__}，换 {models[nxt]}", flush=True)
            idx = nxt
            payload["model"] = models[idx]
    return None


def save(data):
    """原子写：先写临时文件再替换，中途被 kill 也不会把 resources.json 写坏。

    缩进必须跟 update.py 一致（indent=2），否则整个文件会重排，
    git diff 变成几千行的格式噪音，真正的改动（多了 score）反而被淹没。
    """
    tmp = JSON_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, JSON_PATH)


def acquire_lock():
    """保证同一时间只有一个 rescore 在跑。返回锁文件路径，失败返回 None。

    为什么必须有：每条评完就把整个 resources.json 写一遍，而两个进程各自
    在内存里持有一份完整数据。先后写盘时，后写的会用自己那份（可能是几十分钟前
    读进来的）整个盖掉先写的——先写的那几条评分就悄悄丢了，文件还是合法的 JSON，
    git diff 里也看不出来。实测就撞过一次：重复启动的第二份把进度搅乱后退出了。

    做法是独占创建 .rescore.lock（O_EXCL，已存在就失败），进程结束时不删它——
    靠文件里的 PID 判断原进程还在不在，死了就允许接管，免得被 kill 后留个死锁。
    """
    lock = JSON_PATH + ".rescore.lock"
    # 先看一眼锁文件里是谁。文件存在但原进程已经死了 → 是残留锁，直接接管。
    # 这一步必须在 O_EXCL 之前：O_EXCL 只认「文件在不在」，不认「主人还活着吗」，
    # 只靠它的话，上次被 kill 留下的锁会让脚本永远起不来。
    if os.path.exists(lock):
        try:
            with open(lock, "r", encoding="utf-8") as f:
                pid = int((f.read() or "0").strip())
        except (ValueError, OSError):
            pid = 0
        if pid and pid != os.getpid() and _pid_alive(pid):
            print(f"已有一个 rescore 在跑（PID {pid}），本次不启动。", flush=True)
            print(f"（如果确定那个已经死了，删掉 {lock} 再跑）", flush=True)
            return None
        # 读不出 PID / 原进程已退出：残留锁，删掉重建
        try:
            os.remove(lock)
        except OSError:
            pass
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # 极小概率的并发抢锁（两个进程同时通过上面的检查），按「别人在跑」处理
        print(f"已有一个 rescore 在跑（锁文件 {lock} 刚被别人创建），本次不启动。", flush=True)
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    return lock


def _pid_alive(pid):
    """Windows 上没有 os.kill(pid, 0) 的等价物，用 OpenProcess 试一下。"""
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True     # 进程在，只是没权限问


def main():
    dry = "--dry-run" in sys.argv
    limit = None
    for i, a in enumerate(sys.argv):
        if a == "--limit" and i + 1 < len(sys.argv):
            try:
                limit = int(sys.argv[i + 1])
            except ValueError:
                print("--limit 后面要跟整数", flush=True)
                return 1

    if not u.ai_key():
        print(f"没检测到 {u.AI_KEY_ENV}，无法评分", flush=True)
        return 1

    lock = None
    if not dry:
        lock = acquire_lock()
        if lock is None:
            return 1

    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    resources = data.get("resources", [])

    # --rescore-official-high：只重评「官方来源且分数 ≥8」的条目。
    # 为什么需要：这些分是旧提示词给的，那版把「官方出品」当成免检通行证
    # （锚点写的是「10 = 官方出品或事实上的行业标准」），于是赞助商新闻、
    # 版本公告都拿了 9~10 分。新提示词改成看实用价值，这批必须重评。
    # 只挑官方来源，避免把社区里已经评得合理的分数再抖一遍——AI 评分有随机性，
    # 重复评只会让好分数无故变差。
    rescore_official = "--rescore-official-high" in sys.argv
    if rescore_official:
        todo = [r for r in resources
                if r.get("source") in ("官方", "官方文档")
                and (r.get("score") or 0) >= 8]
        print(f"重评模式：官方来源且 ≥8 分的条目，共 {len(todo)} 条", flush=True)
        for r in todo:
            print(f"  · {r.get('score')} 分 | {r.get('title', '')[:44]}", flush=True)
    else:
        todo = [r for r in resources if not r.get("score")]
        have = len(resources) - len(todo)
        print(f"精选库共 {len(resources)} 条：已有评分 {have} 条，待评 {len(todo)} 条", flush=True)

    if dry:
        for r in todo[:10]:
            print("  待评:", r.get("title", "")[:50])
        if len(todo) > 10:
            print(f"  …… 还有 {len(todo) - 10} 条")
        print("（试跑模式：没有调 AI，也没有改文件）", flush=True)
        return 0

    if not todo:
        print("没有需要评的条目。", flush=True)
        if lock:
            try:
                os.remove(lock)
            except OSError:
                pass
        return 0

    if limit:
        todo = todo[:limit]
        print(f"本次只评 {len(todo)} 条（--limit {limit}）", flush=True)

    done = failed = 0
    interval = u.AI_MIN_INTERVAL
    t0 = time.time()
    for i, r in enumerate(todo, 1):
        title = r.get("title", "")[:44]
        print(f"[{i}/{len(todo)}] {title}", flush=True)
        res = None
        for attempt in range(3):
            try:
                res = call_ai(build_material(r))
            except Exception as e:
                # 单条出任何意外都不该让整轮停掉：211 条要跑一个多小时，
                # 撞一次怪数据就全白跑。记下来跳过，下一条继续。
                print(f"    意外错误 {type(e).__name__}: {str(e)[:80]}，跳过这条", flush=True)
                res = None
                break
            if res is not None:
                break
            wait = interval + 30 * (attempt + 1)
            print(f"    {wait:.0f} 秒后重试（{attempt + 1}/3）", flush=True)
            time.sleep(wait)
        if res is None:
            failed += 1
            print("    放弃这条", flush=True)
            continue

        score, reason = res
        old = r.get("score")
        r["score"] = score
        r["tier"] = r.get("tier") or "精选"
        # 补分模式下不覆盖已有理由（那是当初送审时写的，可能比一句评分理由更详细）；
        # 重评模式下必须覆盖，否则分数变了、理由还留着旧提示词那句「官方出品」空话。
        if reason and (rescore_official or not r.get("aiReason")):
            r["aiReason"] = reason
        done += 1
        if rescore_official and old is not None and old != score:
            print(f"    → {old} → {score} 分  {reason}", flush=True)
        else:
            print(f"    → {score} 分  {reason}", flush=True)
        save(data)          # 每条都落盘，中断不丢

        # 间隔要跟「上一条什么时候发出去的」比，不是跟整轮开始比。
        # 原来写的是 interval - (time.time() - t0)，t0 是循环外取的固定值，
        # 第一条之后这个差值越滚越大、gap 恒为负，于是 sleep 一次都没执行——
        # 214 条请求背靠背连发，账号直接被打到 1302 限流。实测就是这里把整轮卡死的。
        elapsed = time.time() - t0
        if elapsed < interval:
            time.sleep(interval - elapsed)
        t0 = time.time()

    from collections import Counter
    dist = Counter(r.get("score") for r in resources if r.get("score"))
    print(f"\n本次评了 {done} 条，放弃 {failed} 条", flush=True)
    print("精选库当前分数分布：" + "  ".join(
        f"{k}分×{v}" for k, v in sorted(dist.items(), key=lambda x: -(x[0] or 0))), flush=True)

    # 正常跑完就主动放锁；被 kill 时来不及删，靠 acquire_lock 里的 PID 存活判断兜底
    if lock:
        try:
            os.remove(lock)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
