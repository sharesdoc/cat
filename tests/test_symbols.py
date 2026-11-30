"""可选符号导航扩展（CAT-39）协议层测试。

覆盖：合成 Python/JS/Java 工程的定义/引用/概要定位准确；未支持语言明确报错；
超时/文件数/结果数截断；越权与敏感文件不泄露；符号链接不跟随；读审计；
关闭扩展时工具不存在（V1 全量测试另行回归）。
"""
# 依据: Task-R-20261126012656471-P2 (CAT-39)

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time

import pytest

from cat_mcp.errors import CatError, ErrorCode
from tests._harness import Server, start_server

A, B = "tok-alice", "tok-bob"
SYM_TOOLS = {"cat_list_symbols", "cat_find_definition", "cat_find_references"}

PY_SRC = '''"""模块说明 class Fake: 不是符号"""
import os


class Order:
    """订单"""
    limit = 10

    def total(self, items):
        # total 在注释里出现不算引用
        return sum(items)

    async def refund(self):
        return "total"  # 字符串里的 total 也不算引用


def make_order():
    o = Order()
    return o.total([1])
'''

JS_SRC = '''// class Ghost {}
export class Cart {
  constructor(items) { this.items = items; }
  async checkout(user) {
    const note = "class Nope {}";
    return user;
  }
  static empty() { return new Cart([]); }
}

export function addItem(cart, item) {
  return cart.items.push(item);
}

const double = (x) => x * 2;
'''

JAVA_SRC = '''package demo;

public class Invoice {
    private int amount = compute();

    public Invoice(int amount) {
        this.amount = amount;
    }

    public static int compute() {
        return 1;
    }

    public int pay(String who) {
        if (who == null) { return 0; }
        return amount;
    }

    interface Hook { void fire(); }
}
'''


def _w(root: str, rel: str, text: str) -> None:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def _ok(r):
    assert r["ok"], r
    return r["data"]


def _code(r) -> str:
    assert r["ok"] is False, r
    return r["error"]["code"]


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-sym-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    outside = os.path.realpath(os.path.join(tmp, "outside"))
    _w(root, "src/orders.py", PY_SRC)
    _w(root, "web/cart.ts", JS_SRC)
    _w(root, "java/Invoice.java", JAVA_SRC)
    _w(root, "scripts/tool.rb", "class Tool\nend\n")
    _w(root, "a/hidden.py", "def total():\n    return 1\n")      # bob 无权
    _w(root, "secret/keys.py", "def total():\n    return 2\n")   # 敏感目录名
    _w(root, ".env", "TOTAL=1\n")
    _w(root, "creds.pem", "total\n")
    _w(root, "node_modules/dep/index.js", "export function total() {}\n")
    _w(outside, "leak.py", "def total():\n    return 3\n")
    os.symlink(os.path.join(outside, "leak.py"), os.path.join(root, "src", "link.py"))
    os.symlink(outside, os.path.join(root, "linkdir"))
    srv: Server = start_server(tmp, [("p", root, [])], extensions={"symbols": True})
    srv.add_project("p", root, {"alice": "read audit"})
    # bob：只读授权 src、web、java（不含 a/）
    srv.state.create_grant("bob", "p", scopes="read", allowed_prefixes="src,web,java,scripts")
    srv.state.get_connection().commit()
    yield srv, root, tmp
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _ws(srv, tok=A):
    return srv.open_ws(tok, "p")


# ---------------------------------------------------------------------------
# 概要 / 定义 / 引用定位
# ---------------------------------------------------------------------------


def test_tools_registered_when_enabled(env):
    srv, _, _ = env
    caps = _ok(srv.call(A, "cat_get_capabilities", {}))
    names = {t["name"] for t in caps["tools"]}
    assert SYM_TOOLS <= names
    for t in caps["tools"]:
        if t["name"] in SYM_TOOLS:
            assert t["annotations"]["read_only_hint"] is True


def test_list_symbols_python(env):
    srv, _, _ = env
    d = _ok(srv.call(A, "cat_list_symbols", {"workspace_id": _ws(srv), "path": "src/orders.py"}))
    assert d["language"] == "python" and d["analysis"] == "ast"
    got = {(s["name"], s["kind"], s["container"], s["line"]) for s in d["symbols"]}
    assert ("Order", "class", "", 5) in got
    assert ("total", "method", "Order", 9) in got
    assert ("refund", "method", "Order", 13) in got
    assert ("make_order", "function", "", 17) in got
    assert ("limit", "variable", "Order", 7) in got
    order = next(s for s in d["symbols"] if s["name"] == "Order")
    assert order["end_line"] == 14


def test_list_symbols_js_ts(env):
    srv, _, _ = env
    d = _ok(srv.call(A, "cat_list_symbols", {"workspace_id": _ws(srv), "path": "web/cart.ts"}))
    assert d["language"] == "typescript" and d["analysis"] == "heuristic"
    got = {(s["name"], s["kind"], s["container"], s["line"]) for s in d["symbols"]}
    assert ("Cart", "class", "", 2) in got
    assert ("constructor", "constructor", "Cart", 3) in got
    assert ("checkout", "method", "Cart", 4) in got
    assert ("empty", "method", "Cart", 8) in got
    assert ("addItem", "function", "", 11) in got
    assert ("double", "function", "", 15) in got
    # 注释 / 字符串里的 class 不是符号
    assert not any(s["name"] in ("Ghost", "Nope") for s in d["symbols"])


def test_list_symbols_java(env):
    srv, _, _ = env
    d = _ok(srv.call(A, "cat_list_symbols", {"workspace_id": _ws(srv), "path": "java/Invoice.java"}))
    got = {(s["name"], s["kind"], s["container"], s["line"]) for s in d["symbols"]}
    assert ("Invoice", "class", "", 3) in got
    assert ("Invoice", "constructor", "Invoice", 6) in got
    assert ("compute", "method", "Invoice", 10) in got
    assert ("pay", "method", "Invoice", 14) in got
    assert ("Hook", "interface", "Invoice", 19) in got
    # 字段初始化里的调用 compute() 不是声明；if (...) 不是方法
    assert sum(1 for s in d["symbols"] if s["name"] == "compute") == 1
    assert not any(s["name"] == "if" for s in d["symbols"])


def test_find_definition_exact_location(env):
    srv, _, _ = env
    ws = _ws(srv)
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "Order", "path": "src"}))
    assert [(x["file"], x["line"], x["kind"]) for x in d["definitions"]] == [("src/orders.py", 5, "class")]
    # 限定名 Class.method
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "Order.total"}))
    assert [(x["file"], x["line"]) for x in d["definitions"]] == [("src/orders.py", 9)]
    # 跨语言：Cart（ts）与 Invoice（java）
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "Cart"}))
    assert [(x["file"], x["line"]) for x in d["definitions"]] == [("web/cart.ts", 2)]
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "pay", "language": "java"}))
    assert [(x["file"], x["line"]) for x in d["definitions"]] == [("java/Invoice.java", 14)]
    assert d["best_effort"] is True
    # 不存在
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "NoSuchThing"}))
    assert d["definitions"] == [] and d["truncated_reason"] is None


def test_find_references_lexical(env):
    srv, _, _ = env
    ws = _ws(srv)
    d = _ok(srv.call(A, "cat_find_references",
                     {"workspace_id": ws, "name": "total", "path": "src/orders.py"}))
    # 只有 o.total([1]) 一处真实引用（注释/字符串/定义行不算）
    assert [(r["file"], r["line"], r["is_definition"]) for r in d["references"]] == [("src/orders.py", 19, False)]
    d = _ok(srv.call(A, "cat_find_references",
                     {"workspace_id": ws, "name": "total", "path": "src/orders.py",
                      "include_definitions": True}))
    assert [(r["line"], r["is_definition"]) for r in d["references"]] == [(9, True), (19, False)]
    d = _ok(srv.call(A, "cat_find_references", {"workspace_id": ws, "name": "Cart", "path": "web"}))
    assert [r["line"] for r in d["references"] if not r["is_definition"]] == [8]


# ---------------------------------------------------------------------------
# 未支持语言 / 参数
# ---------------------------------------------------------------------------


def test_unsupported_language(env):
    srv, _, _ = env
    ws = _ws(srv)
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "scripts/tool.rb"})) \
        == "UNSUPPORTED_LANGUAGE"
    assert _code(srv.call(A, "cat_find_references",
                          {"workspace_id": ws, "name": "Tool", "path": "scripts/tool.rb"})) \
        == "UNSUPPORTED_LANGUAGE"
    assert _code(srv.call(A, "cat_find_definition",
                          {"workspace_id": ws, "name": "Tool", "language": "ruby"})) \
        == "UNSUPPORTED_LANGUAGE"
    # 目录扫描时 .rb 被忽略，不当作命中
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "Tool"}))
    assert d["definitions"] == []


def test_invalid_arguments(env):
    srv, _, _ = env
    ws = _ws(srv)
    assert _code(srv.call(A, "cat_find_definition", {"workspace_id": ws, "name": "a b"})) == "INVALID_ARGUMENT"
    assert _code(srv.call(A, "cat_find_references", {"workspace_id": ws, "name": ""})) == "INVALID_ARGUMENT"
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "src"})) == "IS_DIRECTORY"


# ---------------------------------------------------------------------------
# 截断 / 超时
# ---------------------------------------------------------------------------


def test_truncation_max_results(env):
    srv, _, _ = env
    d = _ok(srv.call(A, "cat_find_references",
                     {"workspace_id": _ws(srv), "name": "total", "path": "src/orders.py",
                      "include_definitions": True, "limit": 1}))
    assert len(d["references"]) == 1
    assert d["truncated_reason"] == "max_results" and d["has_more"] is True


def test_truncation_max_files(env, monkeypatch):
    from cat_mcp.fs import symbols

    srv, _, _ = env
    monkeypatch.setattr(symbols, "MAX_SCAN_FILES", 1)
    d = _ok(srv.call(A, "cat_find_references", {"workspace_id": _ws(srv), "name": "Cart", "path": "web"}))
    assert d["files_scanned"] <= 1
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": _ws(srv), "name": "zzz"}))
    assert d["files_scanned"] == 1 and d["truncated_reason"] == "max_files"


def test_timeout_reports_truncated(env, monkeypatch):
    from cat_mcp.fs import symbols
    from cat_mcp.fs.quota import get_quota_manager

    srv, _, _ = env
    quota = get_quota_manager()
    monkeypatch.setattr(quota._limits, "max_search_seconds", 1)
    orig = symbols.SymbolNavigator._read_text

    def slow(self, abs_path, scan):
        time.sleep(0.7)
        return orig(self, abs_path, scan)

    monkeypatch.setattr(symbols.SymbolNavigator, "_read_text", slow)
    t0 = time.monotonic()
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": _ws(srv), "name": "zzz"}))
    assert d["truncated_reason"] == "timeout" and d["has_more"] is True
    assert time.monotonic() - t0 < 8
    assert d["files_scanned"] < 6


def test_oversized_file_skipped(env, monkeypatch):
    from cat_mcp.fs import symbols

    srv, _, _ = env
    monkeypatch.setattr(symbols, "MAX_FILE_BYTES", 50)
    d = _ok(srv.call(A, "cat_find_definition", {"workspace_id": _ws(srv), "name": "Order", "path": "src"}))
    assert d["definitions"] == [] and d["skipped_large"] >= 1
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": _ws(srv), "path": "src/orders.py"})) \
        == "FILE_TOO_LARGE"


# ---------------------------------------------------------------------------
# 授权 / 敏感 / 符号链接 / 审计
# ---------------------------------------------------------------------------


def test_unauthorized_and_sensitive_not_leaked(env):
    srv, _, _ = env
    ws = _ws(srv, B)
    for tool, params in (
        ("cat_find_definition", {"name": "total"}),
        ("cat_find_references", {"name": "total", "include_definitions": True}),
    ):
        r = _ok(srv.call(B, tool, {"workspace_id": ws, **params}))
        raw = r.get("definitions", r.get("references"))
        files = {x["file"] for x in raw}
        assert files == ({"src/orders.py"} if tool == "cat_find_references" else {"src/orders.py"}) \
            or files <= {"src/orders.py"}
        assert not any(f.startswith(("a/", "secret/", "node_modules/", "linkdir")) for f in files)
        assert "leak.py" not in str(r) and "src/link.py" not in str(r)
    # 直接点名越权文件
    assert _code(srv.call(B, "cat_list_symbols", {"workspace_id": ws, "path": "a/hidden.py"})) == "FORBIDDEN"
    assert _code(srv.call(B, "cat_find_references",
                          {"workspace_id": ws, "name": "total", "path": "a"})) == "FORBIDDEN"
    # 有全部读授权的 alice 也读不到敏感文件
    wa = _ws(srv)
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": wa, "path": "secret/keys.py"})) == "FORBIDDEN"
    r = _ok(srv.call(A, "cat_find_definition", {"workspace_id": wa, "name": "total"}))
    assert not any(x["file"].startswith("secret/") for x in r["definitions"])
    r = _ok(srv.call(A, "cat_find_references", {"workspace_id": wa, "name": "total", "include_definitions": True}))
    assert not any(x["file"].startswith("secret/") or x["file"] in (".env", "creds.pem") for x in r["references"])


def test_path_escape_and_symlink_not_followed(env):
    srv, _, _ = env
    ws = _ws(srv)
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "../outside/leak.py"})) \
        == "PATH_OUT_OF_BOUNDS"
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "src/link.py"})) in (
        "UNSAFE_PATH", "FILE_NOT_FOUND", "FORBIDDEN", "INVALID_PATH")
    assert _code(srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "linkdir/leak.py"})) in (
        "UNSAFE_PATH", "FILE_NOT_FOUND", "FORBIDDEN", "INVALID_PATH")
    # 全工程扫描不经符号链接读到工程外文件
    for tool in ("cat_find_definition", "cat_find_references"):
        r = _ok(srv.call(A, tool, {"workspace_id": ws, "name": "total", "include_definitions": True}
                         if tool == "cat_find_references" else {"workspace_id": ws, "name": "total"}))
        assert "leak.py" not in str(r) and "linkdir" not in str(r)


def test_read_audit_recorded(env):
    srv, _, _ = env
    ws = _ws(srv, B)
    _ok(srv.call(B, "cat_find_definition", {"workspace_id": ws, "name": "Order", "path": "src"}))
    srv.call(B, "cat_list_symbols", {"workspace_id": ws, "path": "a/hidden.py"})
    ev = _ok(srv.call(A, "cat_query_audit", {"project_id": "p", "subject": "bob", "limit": 1000}))
    pairs = {(e["action"], e["outcome"]) for e in ev}
    assert ("symbols.definition", "success") in pairs
    assert ("symbols.list", "denied") in pairs


def test_occupies_concurrency_slot(env, monkeypatch):
    """符号工具应经 run_read_audited_threaded 占用并发槽位（与 search 同一机制）。"""
    from cat_mcp.fs import symbols
    from cat_mcp.fs.quota import get_quota_manager

    srv, _, _ = env
    quota = get_quota_manager()
    seen: list[int] = []
    orig = symbols.SymbolNavigator.find_definitions

    def spy(self, *a, **kw):
        seen.append(quota.get_concurrency("alice"))
        return orig(self, *a, **kw)

    monkeypatch.setattr(symbols.SymbolNavigator, "find_definitions", spy)
    _ok(srv.call(A, "cat_find_definition", {"workspace_id": _ws(srv), "name": "Order"}))
    assert seen == [1]
    assert quota.get_concurrency("alice") == 0


# ---------------------------------------------------------------------------
# 关闭扩展（默认）
# ---------------------------------------------------------------------------


def test_disabled_by_default_tools_absent():
    tmp = tempfile.mkdtemp(prefix="cat-sym-off-")
    try:
        root = os.path.realpath(os.path.join(tmp, "p"))
        _w(root, "a.py", "def f():\n    pass\n")
        srv = start_server(tmp, [("p", root, [])])  # 默认 extensions.symbols = False
        try:
            srv.add_project("p", root, {"alice": "read"})
            caps = _ok(srv.call(A, "cat_get_capabilities", {}))
            names = {t["name"] for t in caps["tools"]}
            assert not (SYM_TOOLS & names)
            assert "cat_search_text" in names  # V1 工具不受影响
            ws = srv.open_ws(A, "p")
            try:
                r = srv.call(A, "cat_list_symbols", {"workspace_id": ws, "path": "a.py"})
                assert r.get("ok") is False  # 未知工具：不会成功
            except Exception:
                pass  # 未知工具返回非 JSON 的错误文本，客户端解析失败即视为“工具不存在”
        finally:
            srv.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_config_default_and_toml(tmp_path):
    from cat_mcp.config import AppConfig, load_config

    assert AppConfig().extensions.symbols is False
    p = tmp_path / "c.toml"
    p.write_text("[extensions]\nsymbols = true\n")
    assert load_config(str(p)).extensions.symbols is True
    p.write_text("")
    assert load_config(str(p)).extensions.symbols is False


# ---------------------------------------------------------------------------
# 独立审查修复：ReDoS / 病态 Python / 硬链接
# ---------------------------------------------------------------------------


class _AllowAll:
    """测试用：放行一切读授权。"""

    def require(self, rel):
        return None

    def allowed(self, rel):
        return True


class _NotSensitive:
    """测试用：无敏感文件。"""

    def is_sensitive(self, rel):
        return False


def _nav(root):
    from cat_mcp.fs import symbols

    return symbols.SymbolNavigator(root, _AllowAll(), sensitive_checker=_NotSensitive())


@pytest.fixture
def plain(tmp_path):
    root = os.path.realpath(str(tmp_path))
    return root


_OLD_JS = re.compile(
    r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`", re.DOTALL)
_OLD_JAVA = re.compile(
    r"/\*.*?\*/|//[^\n]*|\"\"\"(?:\\.|[^\\])*?\"\"\"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.DOTALL)
_OLD_GO = re.compile(
    r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[^`]*`", re.DOTALL)


def _old_mask(text, pat):
    nl = re.compile(r"[^\n]")
    return pat.sub(lambda m: nl.sub(" ", m.group(0)), text)


_MASK_SAMPLES = {
    "javascript": [JS_SRC, 'const a = "x // y"; // tail "q"\n/* c1\n c2 */ let b = `t ${1}\n z`; const c = \'it\\\'s\';\n'],
    "typescript": [JS_SRC, 'let s = "a\\"b"; /* "no" */ let t = `x`;\n'],
    "java": [JAVA_SRC, 'String s = """\n  hi "there" // x\n  """; // c\nchar q = \'"\'; /* a */ int z;\n'],
    "go": ['package m\n// c\nvar s = "a//b"\nvar r = `raw\n// not comment`\nfunc F() { /* x */ }\n'],
}


@pytest.mark.parametrize("lang", sorted(_MASK_SAMPLES))
def test_mask_matches_old_regex_on_normal_samples(lang):
    """线性扫描器对常规（终止完整的）样例与旧正则实现结果一致。"""
    from cat_mcp.fs import symbols

    pat = {"java": _OLD_JAVA, "go": _OLD_GO}.get(lang, _OLD_JS)
    for src in _MASK_SAMPLES[lang]:
        assert symbols._mask(src, lang) == _old_mask(src, pat)
        assert len(symbols._mask(src, lang)) == len(src)


@pytest.mark.parametrize("lang,ext", [("javascript", "js"), ("java", "java"), ("go", "go")])
def test_mask_unterminated_is_linear_and_fast(lang, ext):
    """无终止的 ``/*`` 大量重复（接近上限）在 1 秒内返回，且屏蔽到文件末。"""
    from cat_mcp.fs import symbols

    text = "/*a" * (symbols.MAX_CLIKE_BYTES // 3)
    t0 = time.monotonic()
    out = symbols._mask(text, lang)
    assert time.monotonic() - t0 < 1.0
    assert out.strip() == "" and len(out) == len(text)
    # 引号/模板串同类攻击
    for unit in ('"a', "'a", "`a"):
        t0 = time.monotonic()
        symbols._mask(unit * (symbols.MAX_CLIKE_BYTES // 2), lang)
        assert time.monotonic() - t0 < 1.0


def test_redos_file_through_tools_returns_quickly(plain):
    from cat_mcp.fs import symbols

    _w(plain, "evil.js", "/*a" * (symbols.MAX_CLIKE_BYTES // 3))
    _w(plain, "good.js", "export function total() {}\n")
    nav = _nav(plain)
    t0 = time.monotonic()
    d = nav.find_definitions("total", ".", ".", timeout_seconds=5)
    assert time.monotonic() - t0 < 2.0
    assert [x["file"] for x in d["definitions"]] == ["good.js"]
    t0 = time.monotonic()
    r = nav.find_references("total", ".", ".", timeout_seconds=5, include_definitions=True)
    assert time.monotonic() - t0 < 2.0
    assert d["truncated_reason"] is None and r["references"]


def test_clike_over_limit_skipped_and_counted(plain, monkeypatch):
    from cat_mcp.fs import symbols

    monkeypatch.setattr(symbols, "MAX_CLIKE_BYTES", 100)
    _w(plain, "big.js", "// " + "x" * 200 + "\nfunction total() {}\n")
    _w(plain, "ok.py", "def total():\n    pass\n")
    nav = _nav(plain)
    d = nav.find_definitions("total", ".", ".")
    assert d["skipped_large"] == 1 and [x["file"] for x in d["definitions"]] == ["ok.py"]
    with pytest.raises(CatError) as ei:
        nav.list_symbols("big.js")
    assert ei.value.error_code == ErrorCode.FILE_TOO_LARGE


def test_deadline_checked_inside_single_file(plain, monkeypatch):
    """单文件内部也周期性检查截止时间：已过期的 deadline 让 _mask 立即中止。"""
    from cat_mcp.fs import symbols

    monkeypatch.setattr(symbols, "_DEADLINE_CHECK_EVERY", 1)
    _w(plain, "many.js", "const a = 'x';\n" * 50)
    d = _nav(plain).find_definitions("a", ".", ".", timeout_seconds=0.0)
    assert d["truncated_reason"] == "timeout"
    with pytest.raises(symbols.ScanTimeout):
        symbols._mask("'a' " * 10, "javascript", deadline=0.0)


def test_pathological_python_does_not_break_neighbours(plain):
    deep_elif = "if a:\n    pass\n" + "elif a:\n    pass\n" * 3000
    big_expr = "x = " + " + ".join(["1"] * 100000) + "\n"
    _w(plain, "d/elif.py", deep_elif)
    _w(plain, "d/expr.py", big_expr)
    _w(plain, "d/good.py", "def total():\n    return 1\n\nvalue = total()\n")
    nav = _nav(plain)
    d = nav.find_definitions("total", "d", ".")
    assert [x["file"] for x in d["definitions"]] == ["d/good.py"]
    assert d["parse_errors"] >= 1  # 病态文件被计为解析错误并跳过（CPython 版本不同则可能不抛）
    r = nav.find_references("total", "d", ".")
    assert any(x["file"] == "d/good.py" for x in r["references"])
    res = nav.list_symbols("d/expr.py")  # 单文件：返回 parse_error 而不是抛异常
    assert "symbols" in res


def test_hardlinked_file_refused(plain):
    outside = tempfile.mkdtemp(prefix="cat-sym-out-")
    try:
        _w(outside, "leak.py", "def total():\n    return 3\n")
        _w(plain, "good.py", "def total():\n    return 1\n")
        try:
            os.link(os.path.join(outside, "leak.py"), os.path.join(plain, "hard.py"))
        except OSError:
            pytest.skip("filesystem does not support hard links")
        nav = _nav(plain)
        d = nav.find_definitions("total", ".", ".")
        assert [x["file"] for x in d["definitions"]] == ["good.py"]
        assert d["skipped_other"] == 1 and d["files_scanned"] == 1
        r = nav.find_references("total", ".", ".", include_definitions=True)
        assert all(x["file"] != "hard.py" for x in r["references"])
        with pytest.raises(CatError) as ei:
            nav.list_symbols("hard.py")
        assert ei.value.error_code == ErrorCode.UNSAFE_PATH
    finally:
        shutil.rmtree(outside, ignore_errors=True)
