#!/usr/bin/env python3
"""Cat MCP 服务端性能基准（CAT-37）：合成工程生成 + 经 MCP 协议实测。

由 ``./benchmark`` 调用，也可单独运行：

    python tests/bench_service.py generate --dir DIR --files 100000 --levels 4
    python tests/bench_service.py run --dir DIR --out result.json

设计要点：
- ``generate``：生成确定性合成工程（固定目录扇出，不使用随机目录名），
  含一个 5000 文件的宽目录（分页压力）、若干 >64KiB 的大文件（64KiB 读取）、
  以及搜索用的稀有/常见/不存在词。
- ``run``：自举一个真实的 ``python -m cat_mcp`` 子进程（require_auth=false，
  仅回环），通过 MCP Streamable HTTP 客户端调用真实工具；耗时为回环往返
  （含 MCP 编解码，不含公网），因此是服务端耗时的上界。同时采样服务进程 RSS。

依据: CAT-37
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WORDS = ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu "
         "nu xi omicron pi rho sigma tau upsilon phi chi psi omega").split()


# ---------------------------------------------------------------------------
# 生成合成工程
# ---------------------------------------------------------------------------


def _text(seed: int, size: int) -> str:
    """生成确定性文本（约 size 字节，多行，每行 ~60 字符）。"""
    out, n, i = [], 0, seed
    while n < size:
        line = " ".join(WORDS[(i + k * 7) % len(WORDS)] for k in range(9)) + f" {i}\n"
        out.append(line)
        n += len(line)
        i += 1
    return "".join(out)


def generate(root: Path, files: int, levels: int) -> dict:
    """生成合成工程并返回统计。

    布局：``d0..d9`` 嵌套 ``levels`` 层（每层 10 个子目录）作为叶目录放小文件；
    ``wide/`` 放 min(5000, files//20) 个文件；``big/`` 放大文件（>64KiB）。
    """
    root.mkdir(parents=True, exist_ok=True)
    wide_n = min(5000, files // 20)
    big_n = 200 if files >= 100000 else 50
    tree_n = files - wide_n - big_n
    leaves = 10 ** levels
    per_leaf = -(-tree_n // leaves)
    made = 0
    t0 = time.perf_counter()
    for leaf in range(leaves):
        digits = f"{leaf:0{levels}d}"
        d = root.joinpath(*[f"d{c}" for c in digits])
        d.mkdir(parents=True, exist_ok=True)
        for j in range(per_leaf):
            if made >= tree_n:
                break
            (d / f"f{j:03d}.txt").write_text(_text(made, 1200 if made % 10 else 9000))
            made += 1
    wide = root / "wide"
    wide.mkdir(exist_ok=True)
    for j in range(wide_n):
        (wide / f"w{j:05d}.txt").write_text(_text(j, 600))
    big = root / "big"
    big.mkdir(exist_ok=True)
    for j in range(big_n):
        (big / f"b{j:04d}.txt").write_text(_text(j, 100 * 1024))
    # 搜索用词：稀有词 3 个文件；常见词 "alpha" 几乎所有文件都有；不存在词无
    for j, p in enumerate(sorted((root / "d0").rglob("*.txt"))[:3]):
        with open(p, "a") as f:
            f.write("NEEDLE_RARE_7f3a here\n")
    total = made + wide_n + big_n
    return {"files": total, "seconds": round(time.perf_counter() - t0, 1)}


# ---------------------------------------------------------------------------
# 服务自举与 MCP 调用
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _rss_kb(pid: int) -> int:
    """读取进程 RSS（KiB）；失败返回 0。"""
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout
        return int(out.strip() or 0)
    except Exception:
        return 0


def _pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, int(len(s) * p))]


def _stats(vals: list[float]) -> dict:
    return {
        "n": len(vals), "p50_ms": round(statistics.median(vals), 2),
        "p95_ms": round(_pct(vals, 0.95), 2), "max_ms": round(max(vals), 2),
        "min_ms": round(min(vals), 2),
    }


async def _bench(url: str, pid: int, root: str, wide_exists: bool, res: dict, flush) -> None:
    """跑全部基准，结果写入传入的 *res*；NF11/12/13 完成即 ``flush()`` 落盘，并发段异常记 failed。"""
    import httpx
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    peak = {"rss": _rss_kb(pid)}
    stop = threading.Event()

    def sampler() -> None:
        while not stop.is_set():
            peak["rss"] = max(peak["rss"], _rss_kb(pid))
            time.sleep(0.2)

    threading.Thread(target=sampler, daemon=True).start()
    res["rss_idle_kb"] = peak["rss"]

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as hc:
        async with streamable_http_client(url, http_client=hc) as st:
            async with ClientSession(st[0], st[1]) as s:
                await s.initialize()

                async def call(name: str, args: dict) -> tuple[dict, float, int]:
                    t = time.perf_counter()
                    r = await s.call_tool(name, args)
                    ms = (time.perf_counter() - t) * 1000
                    text = "".join(getattr(c, "text", "") for c in r.content)
                    return json.loads(text), ms, len(text.encode())

                ws, _, _ = await call("cat_open_workspace", {"project_id": "bench"})
                wsid = ws["data"]["workspace_id"]

                # --- 基线：协议往返开销（不触碰文件系统的最轻工具） ---
                await call("cat_get_capabilities", {})
                ts = []
                for _ in range(50):
                    _r, ms, _sz = await call("cat_get_capabilities", {})
                    ts.append(ms)
                res["baseline_get_capabilities"] = _stats(ts)

                # --- NF11 目录浏览 ---
                async def dir_case(label: str, args: dict, n: int = 50) -> None:
                    first, cold, size = await call("cat_list_directory", {"workspace_id": wsid, **args})
                    assert first["ok"], first
                    ts = []
                    for _ in range(n):
                        r, ms, _sz = await call("cat_list_directory", {"workspace_id": wsid, **args})
                        ts.append(ms)
                    d = first["data"]
                    res[label] = {
                        "cold_ms": round(cold, 2), **_stats(ts), "resp_bytes": size,
                        "entries_returned": len(d.get("entries", [])),
                        "has_more": d.get("has_more"),
                        "truncated_reason": d.get("truncated_reason"),
                    }

                await dir_case("list_root_depth1", {"path": ".", "depth": 1, "limit": 200})
                if wide_exists:
                    await dir_case("list_wide5000_depth1_page", {"path": "wide", "depth": 1, "limit": 200})
                await dir_case("list_leaf_depth1", {"path": "d0", "depth": 1, "limit": 200})
                await dir_case("list_depth3_from_d0", {"path": "d0", "depth": 3, "limit": 200}, n=20)

                # 完整翻页宽目录
                if wide_exists:
                    t = time.perf_counter()
                    cursor, pages, total = None, 0, 0
                    while True:
                        args = {"workspace_id": wsid, "path": "wide", "depth": 1, "limit": 200}
                        if cursor:
                            args["cursor"] = cursor
                        r, _, _ = await call("cat_list_directory", args)
                        pages += 1
                        total += len(r["data"]["entries"])
                        cursor = r["data"].get("next_cursor")
                        if not r["data"].get("has_more") or not cursor:
                            break
                    res["list_wide_full_paging"] = {
                        "pages": pages, "entries": total,
                        "total_ms": round((time.perf_counter() - t) * 1000, 1),
                    }

                # --- NF12 文件读取 64KiB ---
                big_files = [f"big/b{j:04d}.txt" for j in range(0, 50)]
                cold_r, cold_ms, _ = await call("cat_read_file", {
                    "workspace_id": wsid, "path": big_files[0], "max_bytes": 65536})
                assert cold_r["ok"], cold_r
                ts = []
                for i in range(200):
                    r, ms, sz = await call("cat_read_file", {
                        "workspace_id": wsid, "path": big_files[i % len(big_files)],
                        "max_bytes": 65536})
                    assert r["ok"], r
                    ts.append(ms)
                d = cold_r["data"]
                res["read_64kib"] = {
                    "cold_ms": round(cold_ms, 2), **_stats(ts),
                    "content_bytes": len(d["content"].encode()),
                    "has_more": d.get("has_more"),
                    "truncated_reason": d.get("truncated_reason"),
                }

                # --- NF13 搜索 ---
                async def search_case(label: str, query: str, n: int) -> None:
                    ts, last = [], None
                    for _ in range(n):
                        r, ms, sz = await call("cat_search_text", {
                            "workspace_id": wsid, "query": query, "mode": "literal", "limit": 100})
                        assert r["ok"], r
                        ts.append(ms)
                        last = (r["data"], sz)
                    d, sz = last
                    res[label] = {
                        **_stats(ts), "matches_returned": len(d.get("matches", d.get("results", []))),
                        "has_more": d.get("has_more"),
                        "truncated_reason": d.get("truncated_reason"),
                        "resp_bytes": sz,
                    }

                await search_case("search_rare_literal", "NEEDLE_RARE_7f3a", 3)
                await search_case("search_common_literal_alpha", "alpha", 3)
                await search_case("search_absent_literal_full_scan", "ZZZ_ABSENT_TOKEN_9q", 3)

        res["rss_peak_kb"] = peak["rss"]
        flush()  # NF11/12/13 结果先落盘，再做并发段


        # --- NF15 并发：每个任务各开会话，同一主体（loopback 默认主体）
        async def conc_task(i: int) -> tuple[bool, float, str]:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as hc2:
                async with streamable_http_client(url, http_client=hc2) as st2:
                    async with ClientSession(st2[0], st2[1]) as s2:
                        await s2.initialize()
                        t = time.perf_counter()
                        r = await s2.call_tool("cat_search_text", {
                            "workspace_id": wsid, "query": "ZZZ_ABSENT_TOKEN_9q",
                            "mode": "literal", "limit": 100})
                        ms = (time.perf_counter() - t) * 1000
                        j = json.loads("".join(getattr(c, "text", "") for c in r.content))
                        code = (j.get("error") or {}).get("code", "") if not j.get("ok") else ""
                        return bool(j.get("ok")), ms, code
        try:
            outs = await asyncio.gather(*[conc_task(i) for i in range(8)])
            res["concurrency_8_parallel_searches"] = {
                "ok": sum(1 for o in outs if o[0]),
                "rejected": [o[2] for o in outs if not o[0]],
                "latency_ms": [round(o[1], 1) for o in outs],
            }
        except BaseException as exc:  # noqa: BLE001 - 并发段失败不得丢失前面结果
            res["concurrency_8_parallel_searches"] = {
                "failed": True, "error": f"{type(exc).__name__}: {exc}"[:500],
            }

    stop.set()
    res["rss_peak_kb"] = max(res.get("rss_peak_kb", 0), peak["rss"])


def run(root: Path, out: Path) -> dict:
    """自举服务并跑全部基准，返回结果字典。"""
    port = _free_port()
    res: dict = {}
    with tempfile.TemporaryDirectory(prefix="catbench-srv-") as tmp:
        cfg = Path(tmp) / "config.toml"
        cfg.write_text(
            f'[server]\nlisten = "127.0.0.1:{port}"\npublic_url = "http://127.0.0.1:{port}"\n'
            f'[auth]\nrequire_auth = false\n'
            f'[[projects]]\nid = "bench"\nroot = "{root}"\naccess = ["read"]\n'
        )
        env = dict(os.environ, CAT_DB_PATH=str(Path(tmp) / "state.db"))
        log = open(Path(tmp) / "server.log", "w")
        proc = subprocess.Popen([sys.executable, "-m", "cat_mcp", "--config", str(cfg)],
                                stdout=log, stderr=log, env=env)
        try:
            import urllib.request
            for _ in range(100):
                try:
                    if urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).read() == b"ok":
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                raise RuntimeError("server did not start: " + (Path(tmp) / "server.log").read_text()[-500:])
            def flush() -> None:
                out.write_text(json.dumps(res, indent=2, ensure_ascii=False))

            try:
                asyncio.run(_bench(f"http://127.0.0.1:{port}/mcp", proc.pid, str(root),
                                   (root / "wide").is_dir(), res, flush))
            except BaseException as exc:  # noqa: BLE001 - 任意异常都保留已得结果
                res["bench_failed"] = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
    res["environment"] = {"platform": sys.platform, "python": sys.version.split()[0],
                          "cpu_count": os.cpu_count()}
    out.write_text(json.dumps(res, indent=2, ensure_ascii=False))
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["generate", "run"])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--files", type=int, default=100000)
    ap.add_argument("--levels", type=int, default=4)
    ap.add_argument("--out", default="bench-service.json")
    a = ap.parse_args()
    root = Path(a.dir)
    if a.cmd == "generate":
        print(json.dumps(generate(root, a.files, a.levels)))
    else:
        print(json.dumps(run(root, Path(a.out)), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
