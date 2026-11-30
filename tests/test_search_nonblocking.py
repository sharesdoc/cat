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
def gate():
    """慢搜索的放行闸门：默认放行；需要“占住槽位”的用例先 ``gate.clear()``，断言完再 ``gate.set()``。

    用事件闸门代替固定 ``sleep(SLOW)``：槽位被占住的时长由测试控制，
    不受 CPU 负载下 MCP 握手耗时波动影响（原先握手 > SLOW 时槽位会提前释放，导致超限用例偶发失败）。
    """
    ev = threading.Event()
    ev.set()
    yield ev
    ev.set()  # 兜底：无论断言是否失败都放行，避免残留线程拖死服务关闭


@pytest.fixture()
def slow_search(monkeypatch, gate):
    """把 TextSearcher.search 换成可阻塞版本，并记录执行线程与当时的 subject。"""
    from cat_mcp.fs import searcher as smod
    from cat_mcp.projects import get_current_subject

    seen: list[tuple[str, int]] = []
    orig = smod.TextSearcher.search

    def slow(self, *a, **kw):
        seen.append((get_current_subject(), threading.get_ident()))
        gate.wait(30)  # 由测试放行；30s 仅为防挂死的安全上限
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


def test_light_call_not_blocked_by_slow_searches(env, slow_search, gate):
    ws = env.open_ws("tok-alice", "p")
    gate.clear()  # 6 个搜索全部卡在线程里，直到本用例放行
    ts, out = _run_searches(env, "alice", ws, 6)
    _wait_entered(slow_search, 6)
    # 搜索仍被占住时轻量调用必须完成：若搜索阻塞了事件循环，此处会卡到 httpx 超时而失败。
    # 以“搜索未放行时已返回”代替绝对耗时阈值，避免 CPU 负载下的误报。
    r = env.call("tok-bob", "cat_get_capabilities", {})
    still_running = all(t.is_alive() for t in ts)
    gate.set()
    for t in ts:
        t.join()
    assert r["ok"], r
    assert still_running, "轻量调用返回时慢搜索应仍在执行"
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


def test_concurrency_limit_rejects_not_queues_and_isolated(env, slow_search, gate):
    ws_a = env.open_ws("tok-alice", "p")
    ws_b = env.open_ws("tok-bob", "p")
    limit = 8  # tests/_harness.py 中 max_concurrent_per_subject
    gate.clear()  # 8 个槽位一直占住，直到下面的断言所需调用全部完成
    ts, out = _run_searches(env, "alice", ws_a, limit)
    _wait_entered(slow_search, limit)
    # 槽位被占住期间：超限请求必须“立即拒绝而非排队”——能在搜索未放行时拿到 LIMIT_EXCEEDED 即证明未排队
    # （排队则会等到放行才返回，且结果为成功）。不再断言绝对耗时，避免负载下握手变慢误报。
    extra = env.call("tok-alice", "cat_search_text",
                     {"workspace_id": ws_a, "query": "needle", "mode": "literal"})
    # 另一主体不受 alice 配额影响：alice 8 槽占满期间 bob 的搜索应能进入执行（第 limit+1 个进入者）
    ts_b, out_b = _run_searches(env, "bob", ws_b, 1)
    _wait_entered(slow_search, limit + 1)
    entered = len(slow_search)
    gate.set()
    for t in ts + ts_b:
        t.join()
    other = out_b[0]
    assert entered == limit + 1, f"bob 的搜索应在 alice 占满期间进入执行: {entered}"
    assert not extra["ok"] and extra["error"]["code"] == "LIMIT_EXCEEDED", extra
    assert other["ok"], other
    assert all(o and o["ok"] for o in out)
    # 槽位已释放：再次搜索成功
    again = env.call("tok-alice", "cat_search_text",
                     {"workspace_id": ws_a, "query": "needle", "mode": "literal"})
    assert again["ok"], again
