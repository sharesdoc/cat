"""工程概要与构建清单发现工具。

提供 ``cat_project_info`` MCP 只读工具，快速识别项目语言、
构建清单类型和重要文档名称。启发式扫描，不执行编译或脚本。
"""
# 依据: CAT-29

from __future__ import annotations

import logging
import os
from typing import Any

from cat_mcp.errors import CatError, ErrorCode

logger = logging.getLogger(__name__)


# 构建清单特征（文件名 → 语言/框架）
_BUILD_FILE_SIGNATURES: dict[str, tuple[str, str]] = {
    "pyproject.toml": ("Python", "Poetry/PEP 621"),
    "setup.py": ("Python", "setuptools"),
    "setup.cfg": ("Python", "setuptools"),
    "requirements.txt": ("Python", "pip"),
    "Pipfile": ("Python", "pipenv"),
    "Cargo.toml": ("Rust", "Cargo"),
    "Cargo.lock": ("Rust", "Cargo"),
    "package.json": ("JavaScript/TypeScript", "npm/yarn"),
    "yarn.lock": ("JavaScript/TypeScript", "yarn"),
    "pnpm-lock.yaml": ("JavaScript/TypeScript", "pnpm"),
    "go.mod": ("Go", "Go Modules"),
    "go.sum": ("Go", "Go Modules"),
    "pom.xml": ("Java", "Maven"),
    "build.gradle": ("Java/Kotlin", "Gradle"),
    "build.gradle.kts": ("Kotlin", "Gradle Kotlin DSL"),
    "Gemfile": ("Ruby", "Bundler"),
    "composer.json": ("PHP", "Composer"),
    "Makefile": ("Generic", "Make"),  # Generic 仅作构建清单，不计入语言估计
    "CMakeLists.txt": ("C/C++", "CMake"),
    "pubspec.yaml": ("Dart", "pub"),
    "mix.exs": ("Elixir", "Mix"),
    "Project.toml": ("Julia", "Pkg"),
    "stack.yaml": ("Haskell", "Stack"),
}

# 根目录条目数上限（超限则截断并返回 truncated:true）
_MAX_ROOT_ENTRIES = 5000

# 按扩展名估计语言的有界样本：最多访问文件数 / 最大目录深度
_MAX_SAMPLE_FILES = 2000
_MAX_SAMPLE_DEPTH = 3

# 样本扫描时跳过的目录（依赖/缓存/版本库内部）
_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "target",
    "dist", "build", ".idea", ".cat_backup", ".cat_trash",
})

# 扩展名 → 语言
_EXT_LANGUAGES: dict[str, str] = {
    ".py": "Python", ".js": "JavaScript/TypeScript", ".jsx": "JavaScript/TypeScript",
    ".ts": "JavaScript/TypeScript", ".tsx": "JavaScript/TypeScript",
    ".java": "Java", ".kt": "Kotlin", ".go": "Go", ".rs": "Rust",
    ".rb": "Ruby", ".php": "PHP", ".c": "C/C++", ".h": "C/C++",
    ".cc": "C/C++", ".cpp": "C/C++", ".cs": ".NET", ".dart": "Dart",
    ".ex": "Elixir", ".exs": "Elixir", ".jl": "Julia", ".hs": "Haskell",
}

# 重要文档名
_IMPORTANT_DOCS = frozenset({
    "README.md", "README", "README.rst", "README.txt",
    "CONTRIBUTING.md", "CHANGELOG.md", "CHANGELOG",
    "LICENSE", "LICENSE.md", "LICENSE.txt",
    "SECURITY.md", "CODE_OF_CONDUCT.md",
    "AGENTS.md", "CLAUDE.md",
})


def _sample_languages(project_root: str, access: Any = None) -> dict[str, int]:
    """按扩展名对工程做有界抽样，统计各语言文件数。

    仅 ``os.scandir`` 遍历，不跟随符号链接、不读文件内容；跳过依赖/缓存目录
    及敏感路径；文件数与深度均有上限。传入 *access* 时，无读授权的文件不计入
    （也不占用抽样配额），避免通过语言统计泄露无权路径的信息。

    Args:
        project_root: 工程根绝对路径。
        access: 可选读授权判定器（``ReadAccess``）。

    Returns:
        语言名 → 样本中的文件数。
    """
    from cat_mcp.fs.sensitive import is_sensitive

    counts: dict[str, int] = {}
    visited = 0
    stack: list[tuple[str, str, int]] = [(project_root, "", 0)]
    while stack and visited < _MAX_SAMPLE_FILES:
        abs_dir, rel_dir, depth = stack.pop()
        try:
            it = os.scandir(abs_dir)
        except OSError:
            continue
        with it:
            for ent in it:
                if visited >= _MAX_SAMPLE_FILES:
                    break
                rel = f"{rel_dir}/{ent.name}" if rel_dir else ent.name
                try:
                    if ent.is_symlink():
                        continue
                    if ent.is_dir(follow_symlinks=False):
                        if ent.name not in _SKIP_DIRS and depth + 1 < _MAX_SAMPLE_DEPTH:
                            stack.append((ent.path, rel, depth + 1))
                        continue
                    if not ent.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if access is not None and not access.allowed(rel):
                    continue
                visited += 1
                lang = _EXT_LANGUAGES.get(os.path.splitext(ent.name)[1].lower())
                if lang and not is_sensitive(rel):
                    counts[lang] = counts.get(lang, 0) + 1
    return counts


def _git_overview(project_root: str) -> dict[str, Any]:
    """返回 Git 概况；复用 git_tools 的只读能力，不可用时明确 available=False。

    Args:
        project_root: 工程根绝对路径。

    Returns:
        ``{"available": bool, ...}``；可用时含 branch / head_commit_short，
        不可用时含 reason（不含内部路径或 stderr）。
    """
    from cat_mcp.fs import git_tools

    try:
        resolved = git_tools._check_is_git_repo(project_root)
        info = git_tools._get_branch_info(resolved)
    except CatError:
        return {"available": False, "reason": "not_a_git_repo_or_git_unavailable"}
    except Exception:
        logger.exception("Git overview failed")
        return {"available": False, "reason": "git_overview_failed"}
    return {
        "available": True,
        "branch": info.get("branch"),
        "head_commit_short": info.get("head_commit_short"),
    }


def _register_cat_project_info_tools(
    server: Any,
    workspace_mgr: Any,
    state: Any,
) -> None:
    """注册 ``cat_project_info`` 工具。"""
    from cat_mcp.server import cat_tool
    from cat_mcp.projects import get_current_subject

    @cat_tool(
        server,
        name="cat_project_info",
        description=(
            "快速分析工程的技术栈、构建工具和关键文档。"
            "仅做有界扫描，不执行任何脚本或编译命令。"
            "返回语言估计、构建清单路径、关键文档列表和 Git 概况；"
            "根目录条目超过上限时 truncated=true。"
        ),
        read_only=True,
    )
    async def project_info_handler(
        workspace_id: str,
    ) -> dict[str, Any]:
        """分析工程概要和构建清单。

        Args:
            workspace_id: 工作空间标识。

        Returns:
            language_estimate（已排序、不含 Generic）、build_files（按生态去重）、
            key_documents、git（概况）、git_available、truncated。

        Raises:
            CatError: 工作空间无效 / 无读授权 / 工程不存在 / 根目录不可读。
        """
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")

        project = state.get_project(project_id)
        if project is None:
            raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")

        project_root: str = project.get("root_path", "")
        if not project_root:
            raise CatError(ErrorCode.INTERNAL_ERROR, "Project root not configured")

        def _info() -> dict[str, Any]:
            """执行授权、扫描并组装结果（由 run_read_audited 统一审计）。"""
            # ACL：与相邻读工具一致，要求对工程根有 read 授权
            from cat_mcp.acl import get_access_checker

            if not get_access_checker().has_any_grant(subject, project_id, "read"):
                raise CatError(ErrorCode.FORBIDDEN, "Not authorized to read this project")

            # 扫描项目根目录（仅一层，os.scandir + 条目上限）；
            # 条目级读授权：无权条目不参与构建清单/文档/语言识别，也不计入上限
            from cat_mcp.fs.reader import ReadAccess

            access = ReadAccess(subject, project_id)
            entries: list[str] = []
            truncated = False
            try:
                with os.scandir(project_root) as it:
                    for ent in it:
                        if not access.allowed(ent.name):
                            continue
                        if len(entries) >= _MAX_ROOT_ENTRIES:
                            truncated = True
                            break
                        entries.append(ent.name)
            except OSError:
                raise CatError(ErrorCode.OPERATION_FAILED, "Cannot list project root")

            found_build: list[dict[str, str]] = []
            found_docs: list[str] = []
            languages: set[str] = set()
            seen_ecosystems: set[tuple[str, str]] = set()

            for entry in sorted(entries):
                sig = _BUILD_FILE_SIGNATURES.get(entry)
                if sig is None and entry.endswith(".csproj"):
                    sig = (".NET", "MSBuild")
                if sig is not None:
                    lang, framework = sig
                    # 按生态（语言+框架）去重，如 Cargo.toml/Cargo.lock 只留一条
                    if (lang, framework) not in seen_ecosystems:
                        seen_ecosystems.add((lang, framework))
                        found_build.append({
                            "file": entry,
                            "language": lang,
                            "framework": framework,
                        })
                    if lang != "Generic":
                        languages.add(lang)

                if entry in _IMPORTANT_DOCS:
                    found_docs.append(entry)

            # 扩展名抽样补充语言估计（构建清单缺失时仍可识别）
            languages.update(_sample_languages(project_root, access))

            git = _git_overview(project_root)
            return {
                "language_estimate": sorted(languages) if languages else ["Unknown"],
                "build_files": found_build,
                "key_documents": sorted(found_docs),
                "git": git,
                "git_available": git["available"],
                "truncated": truncated,
            }

        from cat_mcp.fs.reader import run_read_audited

        # 审计（只记工程相对路径，不含内容）：success / denied / failure
        return run_read_audited(
            action="read.project_info", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=".", base=".", fn=_info,
        )
