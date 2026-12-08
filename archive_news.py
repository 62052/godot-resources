#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把精选库里的官方新闻移到「已归档」。

为什么需要它：官方 RSS 早先抓过一批 godotengine.org 的博客文章（赞助商、
版本发布、年度作品集之类）。它们是**新闻**，不是开发资源——开发者打开这个站
是来找插件、shader、教程的，赞助商公告对他毫无用处。

而且它们还会污染评分：AI 提示词里写了「官方出品可以从 9 分起评」，于是
「Manus 成为白金赞助商」这种新闻也拿了 9 分，跟 Terrain3D、Dialogue Manager
这些真正的领域标配平起平坐，分数就没法用来挑东西了。

现在官方 RSS 已经关掉，不会再有新的进来，只剩这批存量需要清理。

用法（务必在 rescore.py 跑完之后执行，否则会被它整份覆盖）：
    python archive_news.py --dry-run    # 先看会动哪些
    python archive_news.py              # 真改

只动 category == "资讯与版本动态" 的条目。「官方入口与文档」那类留着——
官方文档、官方资产库是实打实的资源，不该一起清掉。
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
JSON_PATH = os.path.join(HERE, "resources.json")
ARCHIVED_PATH = os.path.join(HERE, "archived.json")

TARGET_CATEGORY = "资讯与版本动态"
REASON = "官方新闻，不是开发资源（官方 RSS 已关闭，不会再新增）"


def load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        print(f"读取 {os.path.basename(path)} 失败：{type(e).__name__}: {e}")
        sys.exit(1)


def atomic_write(path, data):
    """先写临时文件再替换，中途被打断也不会把 JSON 写坏。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        # 缩进跟 update.py / rescore.py 保持一致（indent=2），否则整个文件重排，
        # git diff 变成几千行格式噪音，真正的改动反而被淹没。
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def rescore_running():
    """重评进程是否在跑。

    不能只靠锁文件：正在跑的那一轮 rescore 是在加锁功能之前启动的，
    它根本不产锁文件，光看锁等于没看。所以直接扫进程表，
    看到命令行里带 rescore.py 就认。
    """
    lock = JSON_PATH + ".rescore.lock"
    if os.path.exists(lock):
        try:
            with open(lock, "r", encoding="utf-8") as f:
                pid = int((f.read() or "0").strip())
        except (ValueError, OSError):
            pid = 0
        if pid and pid != os.getpid() and _pid_alive(pid):
            return pid
    # 锁文件靠不住，扫进程表兜底。
    # 不用 wmic：它在新版 Windows 上已被弃用，而且本机安全策略直接禁用它，
    # 调不通就会静默返回 0，等于保护形同虚设——试过，就是这个结果。
    # PowerShell 的 Get-CimInstance 是现役方案。
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
             "| ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"],
            capture_output=True, text=True, timeout=30,
        ).stdout
    except Exception as e:
        # 扫不出来时不能当「没在跑」放行——那正是最需要拦住的情况。
        print(f"无法确认 rescore.py 是否在跑（{type(e).__name__}）。")
        print("为安全起见不执行，请手动确认没有重评进程后再加 --force 运行。")
        return -1
    me = str(os.getpid())
    for line in out.splitlines():
        line = line.strip()
        if "rescore.py" not in line:
            continue
        pid_txt = line.split("|", 1)[0].strip()
        if pid_txt.isdigit() and pid_txt != me:
            return int(pid_txt)
    return 0


def main():
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv

    # 保险：重评进程还在跑的话，它每评完一条就整份覆盖 resources.json，
    # 这里改了也白改，等于没改还容易让人以为改好了。
    pid = rescore_running()
    if pid == -1 and not force:
        return 1
    if pid > 0 and not force:
        print(f"rescore.py 还在跑（PID {pid}），它会覆盖本脚本的改动。")
        print("等它跑完再执行（确实要强改就加 --force）。")
        return 1

    data = load(JSON_PATH, {"resources": [], "lastUpdated": ""})
    resources = data.get("resources", [])

    move = [r for r in resources if r.get("category") == TARGET_CATEGORY]
    keep = [r for r in resources if r.get("category") != TARGET_CATEGORY]

    print(f"精选库共 {len(resources)} 条，其中「{TARGET_CATEGORY}」{len(move)} 条：")
    for r in move:
        print(f"  · {r.get('title', '')[:48]}"
              f"（当前 {r.get('score', '未评')} 分）")
    print(f"保留 {len(keep)} 条。")

    if not move:
        print("\n没有需要移动的条目。")
        return 0

    if dry:
        print("\n（试跑模式：没有改动任何文件）")
        return 0

    arch = load(ARCHIVED_PATH, {"resources": [], "lastUpdated": ""})
    arch_items = arch.get("resources", [])

    # 归档库里可能已经有同一条（之前被归档过又升回来），按 url 去重，别存两份。
    exist = {(r.get("url") or "").rstrip("/").lower() for r in arch_items}
    import datetime
    today = datetime.date.today().strftime("%Y-%m-%d")

    added = 0
    for r in move:
        key = (r.get("url") or "").rstrip("/").lower()
        if key in exist:
            print(f"  归档库已有，跳过：{r.get('title', '')[:40]}")
            continue
        item = dict(r)
        item["archivedAt"] = today
        item["archiveReason"] = REASON
        # 分数留着，但它是按「官方权威」给的，对新闻没参考价值，标一下免得误导
        if item.get("score") is not None:
            item["scoreNote"] = "按官方权威性打分，非资源实用价值，仅供参考"
        arch_items.append(item)
        exist.add(key)
        added += 1

    data["resources"] = keep
    arch["resources"] = arch_items
    arch["lastUpdated"] = today

    atomic_write(JSON_PATH, data)
    atomic_write(ARCHIVED_PATH, arch)

    print(f"\n已从精选库移出 {len(move)} 条，写入归档库 {added} 条。")
    print(f"精选库：{len(resources)} → {len(keep)} 条")
    return 0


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
        return True


if __name__ == "__main__":
    sys.exit(main())
