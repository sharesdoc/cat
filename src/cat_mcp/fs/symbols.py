"""可选符号导航：``cat_list_symbols`` / ``cat_find_definition`` / ``cat_find_references``。

默认关闭（配置 ``[extensions] symbols = false``）；仅在开启时由 ``server.py`` 条件注册，
关闭时工具不存在、V1 行为不变。

实现方式（纯标准库，无新依赖，无语言服务进程）：

- Python：标准库 ``ast`` 提取符号，``tokenize`` 的 NAME 记号做引用匹配（精确到词法层面）。
- JavaScript / TypeScript / Java / Go：保守的“屏蔽注释与字符串 + 行扫描 + 花括号深度”启发式。
  **best-effort**：不做类型解析与作用域解析，可能漏报（宏、复杂泛型、多声明同一行等）
  或误报（同名不同作用域标识符）；结果里 ``analysis`` 字段标明 ``ast`` 或 ``heuristic``。
- 其它语言：返回 ``UNSUPPORTED_LANGUAGE``，不伪装支持。

引用查找是**按名字**的词法匹配，不区分同名的不同符号。

安全：所有路径经 ``SecurePathResolver``、读授权（``ReadAccess``）、敏感文件检查；
不跟随符号链接；无权/敏感文件不读取、不计数、不出现在结果中；整个调用在工作线程内执行
并占用每主体并发槽位（``run_read_audited_threaded``），并写读审计。
扫描有界：文件数、单文件大小、结果数、超时，超限时返回 ``truncated_reason``。

参考说明：仅研究了 Serena（GPL-3.0-or-later）与 octofs 的工具接口行为（工具名、入参出参形态），
未复制任何代码；本模块为独立实现。
"""
# 依据: Task-R-20261126012656471-P2 (CAT-39)

from __future__ import annotations

import ast
import io
import logging
import os
import re
import stat as stat_module
import time
import tokenize
from typing import Any, Iterator

from cat_mcp.errors import CatError, ErrorCode
from cat_mcp.fs.paths import (
    SecurePathResolver,
    _escapes_root,
    _normalize,
    _validate_path_format,
)
from cat_mcp.fs.searcher import _resolve_base, _walk_tree
from cat_mcp.fs.sensitive import SensitiveFileChecker
from cat_mcp.fs.sensitive import is_sensitive as _is_sensitive_fn

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 限额（模块级常量；测试可通过 monkeypatch 调整）
# ---------------------------------------------------------------------------

#: 单次扫描最多读取（解析）的文件数
MAX_SCAN_FILES = 2000
#: 单文件最大字节数，超过则跳过（计入 skipped_large）
MAX_FILE_BYTES = 1024 * 1024
#: C 系语言（JS/TS/Java/Go）文本单文件上限：超过则跳过（计入 skipped_large）。
#: 这些语言走启发式文本扫描而非 ast，限制更严以收紧最坏情况开销。
MAX_CLIKE_BYTES = 256 * 1024
#: cat_list_symbols 单次最多返回的符号数
MAX_LIST_SYMBOLS = 1000
#: 引用结果中 ``text`` 字段与符号 ``signature`` 字段的最大字符数
MAX_TEXT_CHARS = 200
#: 超长行不做声明匹配（防止压缩/生成代码上的正则退化）
_MAX_DECL_LINE = 500
#: 遍历时剪枝的目录名（依赖/构建产物），不进入
_IGNORED_DIRS = frozenset({
    "node_modules", ".git", "target", "dist", "build", "__pycache__",
    ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
})

#: 扩展名 → 语言
_EXT_LANG: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".java": "java",
    ".go": "go",
}
SUPPORTED_LANGUAGES = ("python", "javascript", "typescript", "java", "go")

_NAME_RE = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")


def detect_language(rel_path: str) -> str | None:
    """按扩展名判定语言。

    Args:
        rel_path: 文件相对路径。

    Returns:
        语言名；不支持返回 ``None``。
    """
    return _EXT_LANG.get(os.path.splitext(rel_path)[1].lower())


# ---------------------------------------------------------------------------
# 文本屏蔽（C 系语言）：单遍线性扫描器
# ---------------------------------------------------------------------------
#
# 旧实现用 ``/\*.*?\*/`` 之类的正则，遇到大量无终止的 ``/*`` 会出现平方级回溯（ReDoS）。
# 这里改为：用一个“只找起始符”的正则在文本上单向跳跃，遇到起始符后用 ``str.find`` 或
# 无歧义（各分支互斥）的展开式正则一次性找到结束位置；每个字符最多被扫描常数次，整体 O(n)。
# 无终止的块注释/模板串/文本块一律屏蔽到文件末；无终止的单行字符串屏蔽到行尾。

_RE_START_JS = re.compile(r"/[/*]|[\"'`]")
_RE_START_JAVA = re.compile(r'/[/*]|"""|["\']')
_RE_START_GO = _RE_START_JS
#: 单行字符串体：展开式、各分支互斥，线性匹配（``\\.`` 允许转义换行）
_RE_STR_BODY = {
    '"': re.compile(r'[^"\\\n]*(?:\\.[^"\\\n]*)*', re.DOTALL),
    "'": re.compile(r"[^'\\\n]*(?:\\.[^'\\\n]*)*", re.DOTALL),
}
#: JS 模板串体（可跨行、可转义）
_RE_TPL_BODY = re.compile(r"[^`\\]*(?:\\.[^`\\]*)*", re.DOTALL)
#: Java 文本块体（直到 ``\"\"\"``）
_RE_JAVA_TEXT_BLOCK = re.compile(r'[^"\\]*(?:(?:\\.|"(?!""))[^"\\]*)*', re.DOTALL)
_RE_NOT_NL = re.compile(r"[^\n]+")
#: 每处理这么多个起始符检查一次截止时间
_DEADLINE_CHECK_EVERY = 512


class ScanTimeout(Exception):
    """单文件处理过程中超过扫描截止时间（由调用方转为 ``truncated_reason=timeout``）。"""


def _check_deadline(deadline: float | None) -> None:
    """超过 *deadline*（``time.monotonic`` 刻度）则抛 :class:`ScanTimeout`。"""
    if deadline is not None and time.monotonic() >= deadline:
        raise ScanTimeout()


def _blank(seg: str) -> str:
    """把片段中除换行外的字符替换为空格（保留长度与行列位置）。"""
    return _RE_NOT_NL.sub(lambda m: " " * len(m.group(0)), seg)


def _mask(text: str, language: str, deadline: float | None = None) -> str:
    """把注释与字符串字面量内容替换为空格（保留换行与长度，行列位置不变）。

    线性时间的手写扫描器，支持行注释、块注释、单/双引号字符串；JS/TS 的模板串、
    Java 的文本块、Go 的原始字符串。无终止的块注释/模板串/文本块屏蔽到文件末，
    无终止的单行字符串屏蔽到行尾。

    Args:
        text: 源码。
        language: ``javascript`` / ``typescript`` / ``java`` / ``go``。
        deadline: 可选截止时间（``time.monotonic`` 刻度），超过抛 :class:`ScanTimeout`。

    Returns:
        屏蔽后的文本。

    Raises:
        ScanTimeout: 超过 *deadline*。
    """
    start_re = {"java": _RE_START_JAVA, "go": _RE_START_GO}.get(language, _RE_START_JS)
    n = len(text)
    out: list[str] = []
    pos = 0  # 已输出到的位置
    cur = 0  # 扫描游标
    count = 0
    while True:
        m = start_re.search(text, cur)
        if m is None:
            break
        count += 1
        if count % _DEADLINE_CHECK_EVERY == 0:
            _check_deadline(deadline)
        i = m.start()
        tok = m.group(0)
        if tok == "//":
            end = text.find("\n", i)
            end = n if end < 0 else end
        elif tok == "/*":
            e = text.find("*/", i + 2)
            end = n if e < 0 else e + 2
        elif tok == '"""':
            body = _RE_JAVA_TEXT_BLOCK.match(text, i + 3)
            end = body.end()
            end = end + 3 if text.startswith('"""', end) else n
        elif tok == "`":
            if language == "go":
                e = text.find("`", i + 1)
                end = n if e < 0 else e + 1
            else:
                end = _RE_TPL_BODY.match(text, i + 1).end()
                end = end + 1 if end < n else n
        else:  # " 或 '
            end = _RE_STR_BODY[tok].match(text, i + 1).end()
            if end < n and text[end] == tok:
                end += 1  # 正常闭合；否则（遇换行/文件末）屏蔽到该处
        out.append(text[pos:i])
        out.append(_blank(text[i:end]))
        pos = cur = end
    out.append(text[pos:])
    return "".join(out)


# ---------------------------------------------------------------------------
# 符号提取：Python（ast）
# ---------------------------------------------------------------------------


def _sig(lines: list[str], lineno: int) -> str:
    """取第 *lineno* 行（1 基）去首尾空白并截断，作为签名摘要。"""
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()[:MAX_TEXT_CHARS]
    return ""


def _python_symbols(text: str) -> list[dict[str, Any]]:
    """用 ``ast`` 提取 Python 符号（类、函数、方法、模块/类级变量）。

    Args:
        text: 源码。

    Returns:
        符号字典列表。

    Raises:
        SyntaxError: 源码无法解析。
        ValueError: 源码含空字节等无法解析的内容。
    """
    tree = ast.parse(text)
    lines = text.splitlines()
    out: list[dict[str, Any]] = []

    def add(name: str, kind: str, node: ast.AST, container: str) -> None:
        line = getattr(node, "lineno", 0)
        out.append({
            "name": name, "kind": kind, "line": line,
            "end_line": getattr(node, "end_lineno", None) or line,
            "container": container, "signature": _sig(lines, line),
        })

    def visit(body: list[ast.stmt], container: str, in_class: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                add(node.name, "class", node, container)
                visit(node.body, f"{container}.{node.name}" if container else node.name, True)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(node.name, "method" if in_class else "function", node, container)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        add(tgt.id, "variable", node, container)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                add(node.target.id, "variable", node, container)
            elif isinstance(node, ast.If):
                visit(node.body, container, in_class)
                visit(node.orelse, container, in_class)
            elif isinstance(node, ast.Try):
                visit(node.body, container, in_class)
                for h in node.handlers:
                    visit(h.body, container, in_class)
                visit(node.orelse, container, in_class)
                visit(node.finalbody, container, in_class)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                visit(node.body, container, in_class)

    visit(tree.body, "", False)
    out.sort(key=lambda s: (s["line"], s["name"]))
    return out


# ---------------------------------------------------------------------------
# 符号提取：C 系语言（启发式）
# ---------------------------------------------------------------------------

_JS_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "return", "function", "super", "new",
    "else", "do", "try", "with", "typeof", "await", "yield", "throw", "delete", "void",
})
_JAVA_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "return", "new", "else", "do", "try",
    "throw", "synchronized", "assert", "case", "super", "this", "yield",
})

_RE_JS_DECLS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"),
     "class", "container"),
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?interface\s+([A-Za-z_$][\w$]*)"),
     "interface", "container"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)"),
     "enum", "container"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:namespace|module)\s+([A-Za-z_$][\w$.]*)"),
     "namespace", "container"),
    (re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^=]*>)?\s*="),
     "type", "none"),
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
     "function", "block"),
]
_RE_JS_ARROW_VAR = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
    r"(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"
)
_RE_JS_VAR = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\b")
_RE_JS_MEMBER = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|readonly|abstract|override|get|set|declare)\s+)*"
    r"\*?\s*(#?[A-Za-z_$][\w$]*)\s*(?:<[^()]*>)?\s*\("
)
_RE_JS_ARROW_PROP = re.compile(
    r"^\s*(?:(?:public|private|protected|static|readonly|override)\s+)*"
    r"(#?[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>"
)

_JAVA_MODS = r"(?:(?:public|protected|private|static|final|abstract|synchronized|native|default|strictfp|sealed|non-sealed)\s+)*"
_RE_JAVA_TYPE = re.compile(
    r"^\s*(?:@[\w.]+(?:\([^)]*\))?\s*)*" + _JAVA_MODS +
    r"(class|interface|enum|record|@interface)\s+([A-Za-z_$][\w$]*)"
)
_RE_JAVA_MEMBER = re.compile(
    r"^\s*(?:@[\w.]+(?:\([^)]*\))?\s*)*" + _JAVA_MODS +
    r"(?:<[^>]*>\s*)?(?:([\w.$\[\]]+(?:<.*?>)?(?:\[\])*)\s+)?([A-Za-z_$][\w$]*)\s*\("
)

_RE_GO_FUNC = re.compile(
    r"^func\s+(?:\(\s*(?:\w+\s+)?\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?([A-Za-z_]\w*)\s*[\[(]"
)
_RE_GO_TYPE = re.compile(r"^type\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)?(struct|interface)?")
_RE_GO_VAR = re.compile(r"^(?:const|var)\s+([A-Za-z_]\w*)\b")

_RE_BRACE = re.compile(r"[{};]")


def _match_decl(
    language: str, line: str, in_class: bool, class_name: str
) -> tuple[str, str, str, str] | None:
    """在一行（已屏蔽）上匹配声明。

    Args:
        language: 语言。
        line: 屏蔽后的单行文本。
        in_class: 当前是否处于类/接口/枚举/结构体成员层。
        class_name: 当前容器名（成员层有效）。

    Returns:
        ``(name, kind, body, container)``；``body`` 取 ``container`` / ``block`` / ``none``；
        无匹配返回 ``None``。
    """
    if len(line) > _MAX_DECL_LINE:
        return None
    if language == "go":
        m = _RE_GO_FUNC.match(line)
        if m:
            recv, name = m.group(1), m.group(2)
            return (name, "method" if recv else "function", "block", recv or "")
        m = _RE_GO_TYPE.match(line)
        if m:
            kind = m.group(2) or "type"
            return (m.group(1), kind, "container" if m.group(2) else "none", "")
        m = _RE_GO_VAR.match(line)
        if m:
            return (m.group(1), "variable", "none", "")
        return None
    if language == "java":
        m = _RE_JAVA_TYPE.match(line)
        if m:
            kind = "interface" if m.group(1) == "@interface" else m.group(1)
            return (m.group(2), kind, "container", class_name)
        if not in_class:
            return None
        m = _RE_JAVA_MEMBER.match(line)
        if not m:
            return None
        typ, name = m.group(1), m.group(2)
        if name in _JAVA_KEYWORDS or (typ and typ in _JAVA_KEYWORDS):
            return None
        head = line[: line.index("(")]
        if "=" in head:
            return None
        if typ is None:
            return (name, "constructor", "block", class_name) if name == class_name else None
        return (name, "method", "block", class_name)
    # javascript / typescript
    for pat, kind, body in _RE_JS_DECLS:
        m = pat.match(line)
        if m:
            return (m.group(1), kind, body, class_name if in_class else "")
    m = _RE_JS_ARROW_VAR.match(line)
    if m:
        return (m.group(1), "function", "block", "")
    m = _RE_JS_VAR.match(line)
    if m and not in_class:
        return (m.group(1), "variable", "none", "")
    if in_class:
        m = _RE_JS_ARROW_PROP.match(line)
        if m:
            return (m.group(1), "method", "block", class_name)
        m = _RE_JS_MEMBER.match(line)
        if m and m.group(1) not in _JS_KEYWORDS:
            name = m.group(1)
            return (name, "constructor" if name == "constructor" else "method", "block", class_name)
    return None


def _clike_symbols(text: str, language: str, deadline: float | None = None) -> list[dict[str, Any]]:
    """启发式提取 JS/TS/Java/Go 符号（best-effort）。

    只识别顶层声明与类/接口/枚举/结构体的直接成员；函数体内的局部声明忽略。

    Args:
        text: 源码。
        language: 语言。
        deadline: 可选截止时间（``time.monotonic`` 刻度），超过抛 :class:`ScanTimeout`。

    Returns:
        符号字典列表（按行号排序）。
    """
    raw_lines = text.splitlines()
    masked = _mask(text, language, deadline).splitlines()
    out: list[dict[str, Any]] = []
    # 栈元素：(符号 dict 或 None, 开括号前的深度, 是否类型容器, 容器名)
    stack: list[tuple[dict[str, Any] | None, int, bool, str]] = []
    depth = 0
    pending: tuple[dict[str, Any], str] | None = None  # (符号, body 类型)

    for idx, mline in enumerate(masked, start=1):
        if idx % 2048 == 0:
            _check_deadline(deadline)
        at_level = (not stack and depth == 0) or (
            bool(stack) and stack[-1][2] and depth == stack[-1][1] + 1
        )
        top_is_type = bool(stack) and stack[-1][2] and stack[-1][0] is not None \
            and stack[-1][0]["kind"] in ("class", "interface", "enum", "record", "struct")
        if at_level and mline.strip() and pending is None:
            class_name = stack[-1][3] if stack else ""
            in_class = top_is_type and language != "go"
            d = _match_decl(language, mline, in_class, class_name)
            if d:
                name, kind, body, container = d
                sym = {
                    "name": name, "kind": kind, "line": idx, "end_line": idx,
                    "container": container, "signature": _sig(raw_lines, idx),
                }
                out.append(sym)
                if body != "none":
                    pending = (sym, body)
        if "{" in mline or "}" in mline or ";" in mline:
            for m in _RE_BRACE.finditer(mline):
                ch = m.group(0)
                if ch == "{":
                    if pending is not None:
                        sym, body = pending
                        stack.append((sym, depth, body == "container", sym["name"] if body == "container" else ""))
                        pending = None
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth < 0:
                        depth = 0
                    while stack and stack[-1][1] >= depth:
                        sym = stack.pop()[0]
                        if sym is not None:
                            sym["end_line"] = idx
                elif ch == ";" and pending is not None and pending[1] == "block":
                    pending = None  # 无函数体的声明（接口方法、抽象方法、表达式箭头）
    out.sort(key=lambda s: (s["line"], s["name"]))
    return out


def extract_symbols(text: str, language: str, deadline: float | None = None) -> list[dict[str, Any]]:
    """按语言提取符号。

    Args:
        text: 源码。
        language: ``SUPPORTED_LANGUAGES`` 之一。
        deadline: 可选截止时间（``time.monotonic`` 刻度），仅 C 系语言周期性检查。

    Returns:
        符号字典列表。

    Raises:
        CatError (UNSUPPORTED_LANGUAGE): 语言不受支持。
        ScanTimeout: 超过 *deadline*。
        SyntaxError / ValueError / RecursionError / MemoryError: Python 源码无法解析或
            过于病态（深嵌套/超大表达式），由调用方捕获并计入 parse_errors。
    """
    if language == "python":
        return _python_symbols(text)
    if language in SUPPORTED_LANGUAGES:
        return _clike_symbols(text, language, deadline)
    raise CatError(ErrorCode.UNSUPPORTED_LANGUAGE, f"Language not supported: {language}")


# ---------------------------------------------------------------------------
# 引用匹配
# ---------------------------------------------------------------------------


def find_name_occurrences(
    text: str, language: str, name: str, deadline: float | None = None
) -> list[tuple[int, int]]:
    """查找标识符 *name* 的所有词法出现位置（忽略注释与字符串）。

    Python 用 ``tokenize`` 的 NAME 记号；其它语言在屏蔽后的文本上做词边界匹配。

    Args:
        text: 源码。
        language: 语言。
        name: 简单标识符（不含 ``.``）。
        deadline: 可选截止时间（``time.monotonic`` 刻度），超过抛 :class:`ScanTimeout`。

    Returns:
        ``(行号, 列号)`` 列表，均为 1 基。

    Raises:
        ScanTimeout: 超过 *deadline*。
    """
    out: list[tuple[int, int]] = []
    if language == "python":
        try:
            for i, tok in enumerate(tokenize.generate_tokens(io.StringIO(text).readline)):
                if i % 4096 == 0:
                    _check_deadline(deadline)
                if tok.type == tokenize.NAME and tok.string == name:
                    out.append((tok.start[0], tok.start[1] + 1))
        except (tokenize.TokenError, IndentationError, SyntaxError, RecursionError, MemoryError):
            pass  # 已收集的记号仍有效；其后的内容放弃
        return out
    pat = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
    for idx, line in enumerate(_mask(text, language, deadline).splitlines(), start=1):
        if idx % 2048 == 0:
            _check_deadline(deadline)
        for m in pat.finditer(line):
            out.append((idx, m.start() + 1))
    return out


# ---------------------------------------------------------------------------
# 扫描状态与导航器
# ---------------------------------------------------------------------------


class _Scan:
    """一次有界扫描的共享状态（限额、统计、截断原因）。"""

    def __init__(self, timeout_seconds: float, max_results: int) -> None:
        self.deadline = time.monotonic() + timeout_seconds
        self.max_results = max_results
        self.files_scanned = 0
        self.skipped_large = 0
        self.skipped_other = 0
        self.parse_errors = 0
        self.truncated_reason: str | None = None
        self.languages: set[str] = set()

    def timed_out(self) -> bool:
        """是否已超时（并记录截断原因）。"""
        if time.monotonic() >= self.deadline:
            self.truncated_reason = self.truncated_reason or "timeout"
            return True
        return False


class SymbolNavigator:
    """有界符号导航器（授权 + 敏感检查 + 不跟随符号链接）。

    Args:
        project_root: 工程根目录绝对路径。
        access: 读授权判定器（``ReadAccess``），必填。
        sensitive_checker: 可选敏感文件检查器；缺省用全局单例（未初始化则 fail closed）。
    """

    def __init__(
        self,
        project_root: str,
        access: Any,
        sensitive_checker: SensitiveFileChecker | None = None,
    ) -> None:
        self._resolver = SecurePathResolver(project_root)
        self._root = self._resolver.project_root
        self._access = access
        self._checker = sensitive_checker

    # -- 内部：安全/读取 ---------------------------------------------------

    def _is_sensitive(self, rel: str) -> bool:
        """路径是否敏感；检查器未初始化时 fail closed。"""
        if self._checker is not None:
            return self._checker.is_sensitive(rel)
        try:
            return _is_sensitive_fn(rel)
        except RuntimeError:
            raise CatError(ErrorCode.INTERNAL_ERROR, "Sensitive file checker not initialised")

    def _read_text(self, abs_path: str, scan: _Scan | None) -> str | None:
        """不跟随符号链接地读取普通文件并按 UTF-8 解码。

        不可读、过大、非文本，或存在多个硬链接（``st_nlink > 1``，可能是工程外文件的别名）
        时返回 ``None``；后者计入 ``scan.skipped_other``，不泄露任何内容。
        """
        try:
            fd = os.open(abs_path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat_module.S_ISREG(st.st_mode):
                return None
            if st.st_nlink > 1:
                # 硬链接可能指向工程外的文件（如 /etc 下的内容）：拒绝读取，只计数
                if scan is not None:
                    scan.skipped_other += 1
                return None
            if st.st_size > MAX_FILE_BYTES:
                if scan is not None:
                    scan.skipped_large += 1
                return None
            chunks: list[bytes] = []
            remaining = MAX_FILE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        except OSError:
            return None
        finally:
            os.close(fd)
        raw = b"".join(chunks)
        if len(raw) > MAX_FILE_BYTES:
            if scan is not None:
                scan.skipped_large += 1
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _resolve_start(self, path: str, base: str) -> tuple[str, bool]:
        """校验并解析起始路径；返回 ``(相对路径, 是否文件)``。

        顺序：词法规范化 → 读授权（先于触碰文件系统）→ SecurePathResolver →
        对解析结果再次授权 → 敏感检查。

        Raises:
            CatError: 路径非法/越界/无权/敏感/不存在。
        """
        _validate_path_format(path)
        _validate_path_format(base)
        rel = _normalize(path, base)
        if _escapes_root(rel):
            raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, f"Path escapes project root: {path}")
        self._access.require(rel)
        with self._resolver.resolve(rel, base=".") as rp:
            resolved = rp.resolved_path
            self._access.require(resolved)
            st = rp.stat(follow_symlinks=False)
        if resolved not in ("", ".") and self._is_sensitive(resolved):
            raise CatError(ErrorCode.FORBIDDEN, "Access to sensitive file is denied")
        if stat_module.S_ISDIR(st.st_mode):
            return resolved, False
        if stat_module.S_ISREG(st.st_mode):
            return resolved, True
        raise CatError(ErrorCode.UNSAFE_PATH, "Path is not a regular file or directory")

    def _iter_sources(
        self, start_rel: str, is_file: bool, language: str | None, scan: _Scan
    ) -> Iterator[tuple[str, str, str]]:
        """遍历起始路径下受支持语言的、有权且非敏感的源文件，产出 ``(相对路径, 语言, 文本)``。

        受 ``scan`` 的文件数/超时限制；无权与敏感文件被静默跳过（不读取、不计数）。
        """
        def candidates() -> Iterator[str]:
            if is_file:
                yield start_rel
                return
            root_abs = os.path.join(self._root, start_rel) if start_rel not in ("", ".") else self._root
            for rel_dir, dirnames, filenames in _walk_tree(root_abs, start_rel if start_rel else "."):
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                for fn in sorted(filenames):
                    yield os.path.normpath(os.path.join(rel_dir, fn))

        for rel in candidates():
            if scan.timed_out():
                return
            lang = detect_language(rel)
            if lang is None or (language is not None and lang != language):
                continue
            if not self._access.allowed(rel):
                continue
            if self._is_sensitive(rel):
                continue
            if scan.files_scanned >= MAX_SCAN_FILES:
                scan.truncated_reason = scan.truncated_reason or "max_files"
                return
            text = self._read_text(os.path.join(self._root, rel), scan)
            if text is None:
                continue
            if lang != "python" and len(text) > MAX_CLIKE_BYTES:
                scan.skipped_large += 1
                continue
            scan.files_scanned += 1
            scan.languages.add(lang)
            yield rel, lang, text

    @staticmethod
    def _analysis(language: str) -> str:
        """分析方式标记：Python 为 ``ast``，其余为 ``heuristic``（best-effort）。"""
        return "ast" if language == "python" else "heuristic"

    @staticmethod
    def _check_language(language: str | None) -> None:
        """校验可选的 language 过滤参数。"""
        if language is not None and language not in SUPPORTED_LANGUAGES:
            raise CatError(
                ErrorCode.UNSUPPORTED_LANGUAGE,
                f"Language not supported: {language!r}; supported: {', '.join(SUPPORTED_LANGUAGES)}",
            )

    # -- 公共接口 ----------------------------------------------------------

    def list_symbols(self, path: str, base: str = ".", *, limit: int = MAX_LIST_SYMBOLS) -> dict[str, Any]:
        """列出单个文件的符号概要。

        Args:
            path: 文件路径。
            base: 基准路径。
            limit: 最大符号数（上限 ``MAX_LIST_SYMBOLS``）。

        Returns:
            ``{file, language, analysis, symbols, truncated_reason, parse_error?}``。

        Raises:
            CatError: ``UNSUPPORTED_LANGUAGE`` / ``IS_DIRECTORY`` / 路径授权类错误 /
                ``FILE_TOO_LARGE`` / ``UNSUPPORTED_ENCODING``。
        """
        if limit < 1:
            raise CatError(ErrorCode.INVALID_ARGUMENT, f"limit must be >= 1, got {limit}")
        limit = min(limit, MAX_LIST_SYMBOLS)
        rel, is_file = self._resolve_start(path, base)
        if not is_file:
            raise CatError(ErrorCode.IS_DIRECTORY, "cat_list_symbols requires a file path")
        lang = detect_language(rel)
        if lang is None:
            raise CatError(
                ErrorCode.UNSUPPORTED_LANGUAGE,
                f"Language not supported for {os.path.splitext(rel)[1] or 'this file'}; "
                f"supported: {', '.join(SUPPORTED_LANGUAGES)}",
            )
        scan = _Scan(float("inf"), limit)
        text = self._read_text(os.path.join(self._root, rel), scan)
        if text is None:
            if scan.skipped_large:
                raise CatError(ErrorCode.FILE_TOO_LARGE, f"File exceeds {MAX_FILE_BYTES} bytes")
            if scan.skipped_other:
                raise CatError(ErrorCode.UNSAFE_PATH, "File has multiple hard links; refusing to read")
            raise CatError(ErrorCode.UNSUPPORTED_ENCODING, "File is not readable UTF-8 text")
        if lang != "python" and len(text) > MAX_CLIKE_BYTES:
            raise CatError(ErrorCode.FILE_TOO_LARGE, f"File exceeds {MAX_CLIKE_BYTES} bytes for {lang}")
        result: dict[str, Any] = {
            "file": rel, "language": lang, "analysis": self._analysis(lang),
            "symbols": [], "truncated_reason": None,
        }
        try:
            syms = extract_symbols(text, lang)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            result["parse_error"] = f"{type(exc).__name__}: {getattr(exc, 'msg', str(exc))}"[:200]
            return result
        if len(syms) > limit:
            syms = syms[:limit]
            result["truncated_reason"] = "max_results"
        result["symbols"] = syms
        return result

    def find_definitions(
        self,
        name: str,
        path: str = ".",
        base: str = ".",
        *,
        kind: str | None = None,
        language: str | None = None,
        max_results: int = 100,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """在范围内按名字查找定义（支持 ``Class.method`` 形式的限定名）。

        Args:
            name: 符号名（简单名或限定名）。
            path: 起始路径（文件或目录）。
            base: 基准路径。
            kind: 可选，限定符号种类（class/function/method/...）。
            language: 可选，限定语言。
            max_results: 结果上限。
            timeout_seconds: 超时秒数。

        Returns:
            ``{definitions, files_scanned, skipped_large, parse_errors, truncated_reason, ...}``。
        """
        self._validate_name(name)
        self._check_language(language)
        if max_results < 1:
            raise CatError(ErrorCode.INVALID_ARGUMENT, f"limit must be >= 1, got {max_results}")
        start, is_file = self._resolve_start(path, base)
        self._single_file_language_check(start, is_file, language)
        simple = name.rsplit(".", 1)[-1]
        qual_prefix = name.rsplit(".", 1)[0] if "." in name else None
        scan = _Scan(timeout_seconds, max_results)
        found: list[dict[str, Any]] = []
        for rel, lang, text in self._iter_sources(start, is_file, language, scan):
            try:
                syms = extract_symbols(text, lang, scan.deadline)
            except ScanTimeout:
                scan.truncated_reason = scan.truncated_reason or "timeout"
                break
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                scan.parse_errors += 1
                continue
            for s in syms:
                if s["name"] != simple or (kind and s["kind"] != kind):
                    continue
                if qual_prefix is not None and not (
                    s["container"] == qual_prefix or s["container"].endswith("." + qual_prefix)
                ):
                    continue
                if len(found) >= max_results:
                    scan.truncated_reason = "max_results"
                    break
                found.append({**s, "file": rel, "language": lang, "analysis": self._analysis(lang)})
            if scan.truncated_reason == "max_results":
                break
        return self._finish({"definitions": found}, scan)

    def find_references(
        self,
        name: str,
        path: str = ".",
        base: str = ".",
        *,
        language: str | None = None,
        include_definitions: bool = False,
        max_results: int = 100,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """在范围内按名字查找引用（词法匹配，忽略注释/字符串；不区分同名不同符号）。

        Args:
            name: 标识符（限定名取最后一段）。
            path: 起始路径（文件或目录）。
            base: 基准路径。
            language: 可选，限定语言。
            include_definitions: 是否把定义处本身也列出（默认否）。
            max_results: 结果上限。
            timeout_seconds: 超时秒数。

        Returns:
            ``{references, files_scanned, skipped_large, parse_errors, truncated_reason, ...}``。
        """
        self._validate_name(name)
        self._check_language(language)
        if max_results < 1:
            raise CatError(ErrorCode.INVALID_ARGUMENT, f"limit must be >= 1, got {max_results}")
        start, is_file = self._resolve_start(path, base)
        self._single_file_language_check(start, is_file, language)
        simple = name.rsplit(".", 1)[-1]
        scan = _Scan(timeout_seconds, max_results)
        found: list[dict[str, Any]] = []
        for rel, lang, text in self._iter_sources(start, is_file, language, scan):
            try:
                occ = find_name_occurrences(text, lang, simple, scan.deadline)
            except ScanTimeout:
                scan.truncated_reason = scan.truncated_reason or "timeout"
                break
            if not occ:
                continue
            def_lines: set[int] = set()
            try:
                def_lines = {
                    s["line"] for s in extract_symbols(text, lang, scan.deadline)
                    if s["name"] == simple
                }
            except ScanTimeout:
                scan.truncated_reason = scan.truncated_reason or "timeout"
                break
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                scan.parse_errors += 1
            lines = text.splitlines()
            for line_no, col in occ:
                is_def = line_no in def_lines
                if is_def and not include_definitions:
                    continue
                if len(found) >= max_results:
                    scan.truncated_reason = "max_results"
                    break
                found.append({
                    "file": rel, "line": line_no, "column": col,
                    "text": _sig(lines, line_no), "language": lang,
                    "analysis": self._analysis(lang), "is_definition": is_def,
                })
            if scan.truncated_reason == "max_results":
                break
        return self._finish({"references": found}, scan)

    # -- 辅助 -------------------------------------------------------------

    @staticmethod
    def _validate_name(name: str) -> None:
        """校验符号名为（可带点的）标识符且长度合理。"""
        if not isinstance(name, str) or not name or len(name) > 200 or not _NAME_RE.match(name):
            raise CatError(ErrorCode.INVALID_ARGUMENT, "name must be an identifier (optionally dotted)")

    @staticmethod
    def _single_file_language_check(start: str, is_file: bool, language: str | None) -> None:
        """起始路径为单个文件时，其语言必须受支持（且与 language 过滤一致）。"""
        if not is_file:
            return
        lang = detect_language(start)
        if lang is None:
            raise CatError(
                ErrorCode.UNSUPPORTED_LANGUAGE,
                f"Language not supported for {os.path.splitext(start)[1] or 'this file'}; "
                f"supported: {', '.join(SUPPORTED_LANGUAGES)}",
            )
        if language is not None and lang != language:
            raise CatError(ErrorCode.INVALID_ARGUMENT, "language filter does not match the file")

    @staticmethod
    def _finish(payload: dict[str, Any], scan: _Scan) -> dict[str, Any]:
        """补齐统计字段与截断原因。"""
        payload.update({
            "files_scanned": scan.files_scanned,
            "skipped_large": scan.skipped_large,
            "skipped_other": scan.skipped_other,
            "parse_errors": scan.parse_errors,
            "languages_scanned": sorted(scan.languages),
            "truncated_reason": scan.truncated_reason,
            "has_more": scan.truncated_reason is not None,
            "best_effort": any(lang != "python" for lang in scan.languages),
        })
        return payload


# ---------------------------------------------------------------------------
# MCP 工具注册
# ---------------------------------------------------------------------------


def _register_cat_symbol_tools(server: Any, workspace_mgr: Any, state: Any) -> None:
    """注册三个符号导航工具（仅在 ``[extensions] symbols = true`` 时由 server 调用）。

    Args:
        server: ``MCPServer`` 实例。
        workspace_mgr: ``WorkspaceManager``（校验 workspace 归属/过期）。
        state: ``StateManager``（取工程根）。
    """
    # 依据: Task-R-20261126012656471-P2
    from cat_mcp.fs.quota import get_quota_manager
    from cat_mcp.fs.reader import ReadAccess, run_read_audited_threaded
    from cat_mcp.fs.sensitive import get_checker
    from cat_mcp.projects import get_current_subject
    from cat_mcp.server import cat_tool

    def _context(workspace_id: str, path_base: str | None) -> tuple[str, str, str, str]:
        """返回 ``(subject, project_id, root_path, base)``。"""
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")
        project = state.get_project(project_id)
        if project is None:
            raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")
        root_path = project.get("root_path", "")
        if not root_path:
            raise CatError(ErrorCode.INTERNAL_ERROR, "Project root path not configured")
        return subject, project_id, root_path, _resolve_base(path_base, workspace)

    def _navigator(subject: str, project_id: str, root_path: str) -> SymbolNavigator:
        return SymbolNavigator(
            root_path, ReadAccess(subject, project_id), sensitive_checker=get_checker()
        )

    def _limit(limit: int | None) -> int:
        quota = get_quota_manager()
        return min(limit if limit is not None else 100, quota.max_search_results)

    @cat_tool(
        server,
        name="cat_list_symbols",
        description=(
            "列出单个源文件的符号概要（类、函数、方法、变量及起止行）。"
            "支持 Python（ast，精确）与 JavaScript/TypeScript/Java/Go（启发式 best-effort）；"
            "其它语言返回 UNSUPPORTED_LANGUAGE。只读，不跟随符号链接，敏感文件被拒绝。"
        ),
        read_only=True,
    )
    async def list_symbols_handler(
        workspace_id: str, path: str, path_base: str | None = None, limit: int | None = None,
    ) -> dict[str, Any]:
        """Handle ``cat_list_symbols``."""
        subject, project_id, root_path, base = _context(workspace_id, path_base)
        nav = _navigator(subject, project_id, root_path)
        return await run_read_audited_threaded(
            action="symbols.list", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=path, base=base,
            fn=lambda: nav.list_symbols(
                path, base, limit=limit if limit is not None else MAX_LIST_SYMBOLS
            ),
            bytes_of=lambda r: sum(len(s.get("signature", "")) for s in r.get("symbols", [])),
        )

    @cat_tool(
        server,
        name="cat_find_definition",
        description=(
            "按名字在工程范围内查找符号定义（支持 Class.method 限定名，可按 kind/language 过滤）。"
            "有界：文件数、单文件大小、结果数、超时，超限时返回 truncated_reason。"
            "Python 为 ast 精确，其余语言为启发式 best-effort。只读。"
        ),
        read_only=True,
    )
    async def find_definition_handler(
        workspace_id: str, name: str, path: str | None = None, path_base: str | None = None,
        kind: str | None = None, language: str | None = None, limit: int | None = None,
    ) -> dict[str, Any]:
        """Handle ``cat_find_definition``."""
        subject, project_id, root_path, base = _context(workspace_id, path_base)
        nav = _navigator(subject, project_id, root_path)
        scope = path if path is not None else "."
        timeout = float(get_quota_manager().max_search_seconds)
        return await run_read_audited_threaded(
            action="symbols.definition", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=scope, base=base,
            fn=lambda: nav.find_definitions(
                name, scope, base, kind=kind, language=language,
                max_results=_limit(limit), timeout_seconds=timeout,
            ),
            bytes_of=lambda r: sum(len(d.get("signature", "")) for d in r.get("definitions", [])),
        )

    @cat_tool(
        server,
        name="cat_find_references",
        description=(
            "按名字在工程范围内查找标识符引用位置（忽略注释与字符串）。"
            "仅做词法匹配，不区分同名的不同符号（不做作用域/类型解析）；有界并可能返回 truncated_reason。"
            "Python 为 tokenize 精确词法，其余语言为启发式 best-effort。只读。"
        ),
        read_only=True,
    )
    async def find_references_handler(
        workspace_id: str, name: str, path: str | None = None, path_base: str | None = None,
        language: str | None = None, include_definitions: bool | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Handle ``cat_find_references``."""
        subject, project_id, root_path, base = _context(workspace_id, path_base)
        nav = _navigator(subject, project_id, root_path)
        scope = path if path is not None else "."
        timeout = float(get_quota_manager().max_search_seconds)
        return await run_read_audited_threaded(
            action="symbols.references", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=scope, base=base,
            fn=lambda: nav.find_references(
                name, scope, base, language=language,
                include_definitions=bool(include_definitions),
                max_results=_limit(limit), timeout_seconds=timeout,
            ),
            bytes_of=lambda r: sum(len(x.get("text", "")) for x in r.get("references", [])),
        )
