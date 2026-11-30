"""搜索/查找/列目录不阻塞事件循环：并发慢搜索期间轻量调用不被拖慢、超限被拒、主体隔离。

经真实 ASGI 服务 + MCP 客户端（tests/_harness.py）；慢搜索通过替换
``TextSearcher.search`` 为带 sleep 的版本模拟（sleep 释放 GIL，等价于磁盘 IO 阻塞）。
"""
# 依据: 十万文件基准复现——同步搜索阻塞事件循环

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time

import pytest

from tests._harness import Server, start_server

SLOW = 1.5


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-nb-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(root)
    with open(os.path.join(root, "a.txt"), "w") as f:
        f.write("hello needle\n")
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {"alice": "read", "bob": "read"})
    yield srv
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture()
def slow_search(monkeypatch):
    """把 TextSearcher.search 换成慢版本，并记录执行线程与当时的 subject。"""
    from cat_mcp.fs import searcher as smod
    from cat_mcp.projects import get_current_subject

    seen: list[tuple[str, int]] = []
    orig = smod.TextSearcher.search

    def slow(self, *a, **kw):
        seen.append((get_current_subject(), threading.get_ident()))
        time.sleep(SLOW)
        return orig(self, *a, **kw)

    monkeypatch.setattr(smod.TextSearcher, "search", slow)
    return seen


def _search(srv, user, ws, out, idx):
    out[idx] = srv.call(f"tok-{user}", "cat_search_text",
                        {"workspace_id": ws, "query": "needle", "mode": "literal"})


def _run_searches(srv, user, ws, n):
    out: list = [None] * n
    ts = [threading.Thread(target=_search, args=(srv, user, ws, out, i)) for i in range(n)]
    for t in ts:
        t.start()
    return ts, out


def _wait_entered(seen, n, timeout=10.0):
    """等到 n 个慢搜索都已进入执行（即都已占住并发槽位），避免依赖固定 sleep 的时序。"""
    deadline = time.monotonic() + timeout
    while len(seen) < n and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(seen) >= n, f"仅 {len(seen)}/{n} 个慢搜索进入执行"


def test_light_call_not_blocked_by_slow_searches(env, slow_search):
    ws = env.open_ws("tok-alice", "p")
    ts, out = _run_searches(env, "alice", ws, 6)
    _wait_entered(slow_search, 6)
    t0 = time.monotonic()
    r = env.call("tok-bob", "cat_get_capabilities", {})
    lat = time.monotonic() - t0
    for t in ts:
        t.join()
    assert r["ok"], r
    # 若搜索阻塞事件循环，该调用至少要等 ~6*SLOW；放宽到明显小于单次慢搜索时长的 2 倍
    assert lat < SLOW, f"light call latency {lat:.2f}s"
    assert all(o and o["ok"] for o in out), out


def test_subject_context_propagates_to_thread(env, slow_search):
    ws_a = env.open_ws("tok-alice", "p")
    ws_b = env.open_ws("tok-bob", "p")
    ta, oa = _run_searches(env, "alice", ws_a, 1)
    tb, ob = _run_searches(env, "bob", ws_b, 1)
    for t in ta + tb:
        t.join()
    assert oa[0]["ok"] and ob[0]["ok"]
    subjects = sorted(s for s, _ in slow_search)
    assert subjects == ["alice", "bob"]
    assert threading.get_ident() not in {tid for _, tid in slow_search}


def test_concurrency_limit_rejects_not_queues_and_isolated(env, slow_search):
    ws_a = env.open_ws("tok-alice", "p")
    ws_b = env.open_ws("tok-bob", "p")
    limit = 8  # tests/_harness.py 中 max_concurrent_per_subject
    ts, out = _run_searches(env, "alice", ws_a, limit)
    _wait_entered(slow_search, limit)
    t0 = time.monotonic()
    extra = env.call("tok-alice", "cat_search_text",
                     {"workspace_id": ws_a, "query": "needle", "mode": "literal"})
    rej_lat = time.monotonic() - t0
    other = env.call("tok-bob", "cat_search_text",
                     {"workspace_id": ws_b, "query": "needle", "mode": "literal"})
    for t in ts:
        t.join()
    assert not extra["ok"] and extra["error"]["code"] == "LIMIT_EXCEEDED", extra
    assert rej_lat < SLOW, "超限应立即拒绝而非排队"
    assert other["ok"], other  # 另一主体不受 alice 配额影响
    assert all(o and o["ok"] for o in out)
    # 槽位已释放：再次搜索成功
    again = env.call("tok-alice", "cat_search_text",
                     {"workspace_id": ws_a, "query": "needle", "mode": "literal"})
    assert again["ok"], again
