#!/usr/bin/env python3
"""算扣减表 download-offsets.toml（核心仓库施工 DL-4，设计 54 第六节）。

GitHub 把收录下载包文件也算进发布资产的 download_count。收录程序在 DL-4 以前每趟把每个仓库最新的正式发布里的每个 .miyu
整个下载一遍读清单，所以一个文件被收录刷高的次数就是：

    它所在的发布是那个仓库最新的正式发布、它已经传上去、这个包已经被收录（names.toml 里占下了编号）的那段时间里，
    跑完「收」那一步的收录趟数。

一趟收录对同一个文件只下载一次（核心 crates/miyu-source/src/collect.rs 的 one_repo，miyu_http::get 不重试）。

用法（在本仓库根目录跑，要 gh 登录过）：

    tools/download-offsets.py [--until <时刻>] [--extra-run <时刻>]... [--out download-offsets.toml] [--table]

- --until：只算到这个时刻（RFC 3339，UTC）为止开跑的收录。DL-4 上线以后收录不再下载没变的文件，上线后的第一趟仍然整份
  下载一遍（那时还没有上一趟的 collect.json）：填那一趟结束以后的任一时刻。不填是现在。
- --extra-run：不在 Actions 里、但同样整份下载过的收录（例如本机实跑的 miyu-index build），照这个时刻算一趟。可写几次。
- --table：另在标准错误上印对照表：每个包现在索引里的下载数、要扣的、扣完剩的。

做法和取舍：
- 收录的运行记录照 Actions 的 collect.yml 全部取（GitHub 默认留 400 天，软件源 2026-10-19 起才有收录，取得全）。结论是
  success 的算一趟；不是 success 的（失败、取消）和重跑过的（run_attempt > 1，只有最后一次在列表里）逐次查 jobs，
  「收」那一步 success 的才算。
- 「最新的正式发布」照 GitHub 的规则：不是草稿、不是预发布、已经发布的里面 created_at 最晚的（作者手动指定 latest 的
  看不出来；脚本最后拿现在的 releases/latest 核对一遍，对不上的印出来）。删掉的发布看不到，它的下载次数也不在总数里，不碍事。
- 一趟收录从开跑到下载有几十秒：发布正好在这中间换版的那一趟可能算到相邻的版本上，同一个包的总数不变。
- 一个文件属于哪个包照文件名认（<编号>-<数字开头的版本>[-<系统>].miyu，同 miyu-index），编号照现在的索引。
- 请求数：运行记录每 100 趟一次，不是 success 的每次一次，每个来源仓库列发布一次（每 100 个发布一次）、核对 latest 一次。
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

REPO = "miyu-agent/packages"
INDEX = "https://miyu-agent.github.io/packages/index.json"
COLLECT_STEP = "收"

requests = 0


def api(path):
    """gh api 取一页 JSON，记下请求数。"""
    global requests
    requests += 1
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def pages(path, key=None):
    """翻页取全部（每页 100）。"""
    page, items = 1, []
    while True:
        sep = "&" if "?" in path else "?"
        got = api(f"{path}{sep}per_page=100&page={page}")
        batch = got[key] if key else got
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def when(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def collect_runs(until, extra):
    """跑完「收」那一步的收录：每趟（开跑时刻, 结束时刻）。"""
    runs = pages(f"repos/{REPO}/actions/workflows/collect.yml/runs", "workflow_runs")
    times = []
    for run in runs:
        start = when(run["run_started_at"])
        if start > until:
            continue
        attempts = run.get("run_attempt") or 1
        if run["conclusion"] == "success" and attempts == 1:
            times.append((start, when(run["updated_at"])))
            continue
        for attempt in range(1, attempts + 1):
            jobs = api(f"repos/{REPO}/actions/runs/{run['id']}/attempts/{attempt}/jobs")["jobs"]
            for job in jobs:
                for step in job.get("steps", []):
                    if step["name"] == COLLECT_STEP and step["conclusion"] == "success":
                        times.append((when(step["started_at"]), when(step["completed_at"])))
    times.extend((t, t) for t in extra)
    return sorted(times), len(runs)


def claimed_at():
    """编号第一次出现在 names.toml 里的提交时刻（本地 git，不费 API）：这一趟起收录才下载它。"""
    log = subprocess.run(
        ["git", "log", "--reverse", "--format=%H %cI", "origin/main", "--", "names.toml"],
        check=True, capture_output=True, text=True,
    ).stdout.split("\n")
    first = {}
    for line in filter(None, log):
        sha, time = line.split()
        text = subprocess.run(
            ["git", "show", f"{sha}:names.toml"], capture_output=True, text=True
        ).stdout
        for match in re.finditer(r'^([A-Za-z0-9._-]+)\s*=\s*"', text, re.M):
            first.setdefault(match.group(1), when(time))
    return first


def id_of(name, ids):
    """文件名属于哪个包：最长的、对得上 <编号>-<数字开头>…​.miyu 的编号。"""
    best = None
    for pid in ids:
        rest = name[len(pid) + 1:] if name.startswith(pid + "-") else None
        if rest and rest[0].isdigit() and name.endswith(".miyu"):
            if best is None or len(pid) > len(best):
                best = pid
    return best


def latest_at(releases, moment):
    """那一刻 GitHub 认的最新正式发布。"""
    shown = [
        r for r in releases
        if not r["draft"] and not r["prerelease"] and r.get("published_at")
        and when(r["published_at"]) <= moment
    ]
    return max(shown, key=lambda r: (r["created_at"], r["published_at"]), default=None)


def main():
    parser = argparse.ArgumentParser(description="算扣减表 download-offsets.toml")
    parser.add_argument("--until", help="只算到这个时刻开跑的收录（RFC 3339）")
    parser.add_argument("--extra-run", action="append", default=[], help="另算一趟整份下载的收录")
    parser.add_argument("--out", help="写到这个文件，不写的印到标准输出")
    parser.add_argument("--table", action="store_true", help="在标准错误上印对照表")
    args = parser.parse_args()
    until = when(args.until) if args.until else datetime.now(timezone.utc)
    extra = [when(t) for t in args.extra_run]

    index = json.load(urllib.request.urlopen(INDEX))
    runs, listed = collect_runs(until, extra)
    claims = claimed_at()
    by_origin = defaultdict(list)
    for entry in index["packages"]:
        by_origin[entry["origin"]].append(entry["id"])

    offsets = defaultdict(dict)   # 来源 -> 文件名 -> 次数
    counts = defaultdict(dict)    # 来源 -> 文件名 -> 现在的 download_count（同名的加起来）
    owner = {}                    # (来源, 文件名) -> 编号
    for origin, ids in sorted(by_origin.items()):
        repo = origin.removeprefix("github.com/")
        releases = pages(f"repos/{repo}/releases")
        for release in releases:
            for asset in release["assets"]:
                pid = id_of(asset["name"], ids)
                if pid is None:
                    continue
                owner[(origin, asset["name"])] = pid
                counts[origin][asset["name"]] = counts[origin].get(asset["name"], 0) + asset["download_count"]
        for moment, end in runs:
            latest = latest_at(releases, moment)
            if latest is None:
                continue
            for asset in latest["assets"]:
                pid = owner.get((origin, asset["name"]))
                if pid is None or when(asset["created_at"]) > moment:
                    continue
                # 占下编号的那一趟自己也下了：它在提交 names.toml 之前开跑、之后结束。
                claim = claims.get(pid)
                if claim is None or claim > end:
                    continue
                offsets[origin][asset["name"]] = offsets[origin].get(asset["name"], 0) + 1
        now = latest_at(releases, datetime.now(timezone.utc))
        try:
            real = api(f"repos/{repo}/releases/latest")
        except subprocess.CalledProcessError:
            real = None
        if (now or {}).get("id") != (real or {}).get("id"):
            print(f"warning: {repo}: latest release is {(real or {}).get('tag_name')}, "
                  f"computed {(now or {}).get('tag_name')}", file=sys.stderr)

    lines = [
        "# 扣减表（核心仓库施工 DL-4）：收录自己下载造成的下载次数，miyu-index build --github 求和时减掉。",
        f"# 由 tools/download-offsets.py 生成，算到 {until.strftime('%Y-%m-%dT%H:%M:%SZ')} 为止开跑的 {len(runs)} 趟收录。",
    ]
    for origin in sorted(offsets):
        lines.append("")
        lines.append(f'["{origin}"]')
        for name in sorted(offsets[origin]):
            lines.append(f'"{name}" = {offsets[origin][name]}')
    text = "\n".join(lines) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            out.write(text)
    else:
        sys.stdout.write(text)

    if args.table:
        shown = {e["id"]: e.get("downloads") for e in index["packages"]}
        rows = []
        for origin, ids in by_origin.items():
            for pid in ids:
                names = [n for (o, n), p in owner.items() if o == origin and p == pid]
                total = sum(counts[origin][n] for n in names)
                off = sum(offsets[origin].get(n, 0) for n in names)
                left = sum(max(0, counts[origin][n] - offsets[origin].get(n, 0)) for n in names)
                rows.append((left, pid, shown.get(pid), total, off))
        rows.sort(key=lambda r: (-r[0], r[1]))
        print("| 包 | 索引里显示的 | 现在 GitHub 上的 | 要扣的 | 扣完剩的 |", file=sys.stderr)
        print("|---|---:|---:|---:|---:|", file=sys.stderr)
        for left, pid, shown_n, total, off in rows:
            print(f"| {pid} | {shown_n} | {total} | {off} | {left} |", file=sys.stderr)
    print(f"{len(runs)} collect runs counted ({listed} listed), {requests} API requests", file=sys.stderr)


if __name__ == "__main__":
    main()
