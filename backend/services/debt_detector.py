import ast
import builtins
import hashlib
import importlib
import json
import logging
import os
import re
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from services.llm_router import generate_completion

logger = logging.getLogger(__name__)


class Severity(str, Enum):
    LOW = "Low"
    MEDIUM = "Medium"
    HIGH = "High"


class RemediationStep(BaseModel):
    step_number: int
    phase: str
    file_name: str
    action: str
    details: str


class StructuredRemediationPlan(BaseModel):
    target_file: str
    severity: Severity
    upstream_dependencies: list[str] = Field(default_factory=list)
    downstream_dependencies: list[str] = Field(default_factory=list)
    affected_symbols: list[str] = Field(default_factory=list)
    steps: list[RemediationStep] = Field(default_factory=list)
    proposed_code: str = ""
    diff_summary: str = ""
    blast_radius: str = "Low risk"


class LinePatch(BaseModel):
    start_line: int
    end_line: int
    replacement: str


class DebtFinding(BaseModel):
    id: str
    file_name: str
    title: str
    description: str
    severity: Severity
    category: str
    line_number: int | None = None
    dependencies: list[str] = Field(default_factory=list)
    suggested_fix: str
    root_cause: str = ""
    code_evidence: str = ""
    potential_impact: str = ""
    affected_files: list[str] = Field(default_factory=list)
    proposed_code: str | None = None
    patch: LinePatch | None = None
    structured_plan: StructuredRemediationPlan | None = None
    status: str = "open"
    ledger_id: int | None = None


class DebtReport(BaseModel):
    findings: list[DebtFinding] = Field(default_factory=list)
    model: str | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None
    summary_counts: dict[str, int] = Field(default_factory=dict)


class GraphPayload(BaseModel):
    workspace_id: str | None = None
    repo_root: str | None = None
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    file_map: dict[str, str] = Field(default_factory=dict)
    validation_summary: dict[str, Any] | None = None
    git_info: dict[str, Any] | None = None


# =====================================================================
# Offline Structural AST Fallback (Only used when LLM is unavailable)
# =====================================================================


class _FallbackStructuralAuditor(ast.NodeVisitor):
    """Basic offline AST fallback used only when no LLM is reachable."""

    _MUTABLE_CONSTRUCTORS = {
        "list": "list",
        "dict": "dict",
        "set": "set",
        "defaultdict": "defaultdict",
        "collections.defaultdict": "defaultdict",
        "deque": "deque",
        "collections.deque": "deque",
    }

    def __init__(self, file_path: str):
        self.file_path = file_path
        self.findings: list[dict[str, Any]] = []
        self._scopes: list[dict[str, int | float | None]] = [{}]
        p = Path(file_path.replace("\\", "/"))
        parts_lower = {part.lower() for part in p.parts}
        name_lower = p.name.lower()
        self.is_package_init = name_lower == "__init__.py"
        self.is_test_file = (
            name_lower.startswith("test_")
            or name_lower.endswith("_test.py")
            or name_lower == "conftest.py"
            or bool(parts_lower & {"tests", "test", "fixtures", "mocks"})
        )

    def add_finding(
        self,
        title: str,
        description: str,
        severity: Severity,
        category: str,
        line_number: int | None,
        suggested_fix: str,
        root_cause: str,
        potential_impact: str,
        end_line: int | None = None,
        dependencies: list[str] | None = None,
    ) -> None:
        self.findings.append(
            {
                "file_name": self.file_path,
                "title": title,
                "description": description,
                "severity": severity,
                "category": category,
                "line_number": line_number,
                "suggested_fix": suggested_fix,
                "dependencies": dependencies or [],
            }
        )

    def _current_scope(self) -> dict[str, int | float | None]:
        return self._scopes[-1]

    def _eval_numeric_const(self, node: ast.AST | None) -> int | float | None:
        """Evaluate literal arithmetic and known constant variables in the current scope."""
        if node is None:
            return None
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            return None
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            for scope in reversed(self._scopes):
                if node.id in scope:
                    return scope[node.id]
            return None
        if isinstance(node, ast.UnaryOp):
            operand = self._eval_numeric_const(node.operand)
            if operand is None:
                return None
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.UAdd):
                return +operand
            return None
        if isinstance(node, ast.BinOp):
            left = self._eval_numeric_const(node.left)
            right = self._eval_numeric_const(node.right)
            if left is None or right is None:
                return None
            try:
                if isinstance(node.op, ast.Add):
                    return left + right
                if isinstance(node.op, ast.Sub):
                    return left - right
                if isinstance(node.op, ast.Mult):
                    return left * right
                if isinstance(node.op, ast.Div):
                    return left / right if right != 0 else None
                if isinstance(node.op, ast.FloorDiv):
                    return left // right if right != 0 else None
                if isinstance(node.op, ast.Mod):
                    return left % right if right != 0 else None
            except Exception:
                return None
        return None

    def _invalidate_assigned_names(self, stmts: list[ast.stmt]) -> None:
        """Clear tracked constants for variables reassigned inside branches or loops."""
        scope = self._current_scope()
        for stmt in stmts:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                    scope[sub.id] = None

    def visit_Assign(self, node: ast.Assign) -> None:
        val = self._eval_numeric_const(node.value)
        scope = self._current_scope()
        for target in node.targets:
            if isinstance(target, ast.Name):
                scope[target.id] = val
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            self._current_scope()[node.target.id] = self._eval_numeric_const(node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name):
            scope = self._current_scope()
            cur = self._eval_numeric_const(ast.Name(id=node.target.id, ctx=ast.Load()))
            rhs = self._eval_numeric_const(node.value)
            if cur is not None and rhs is not None:
                scope[node.target.id] = self._eval_numeric_const(
                    ast.BinOp(left=ast.Constant(value=cur), op=node.op, right=ast.Constant(value=rhs))
                )
            else:
                scope[node.target.id] = None
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        self._check_unreachable(node.body)
        self._check_unreachable(node.orelse)
        saved = dict(self._current_scope())
        for stmt in node.body:
            self.visit(stmt)
        self._scopes[-1] = dict(saved)
        for stmt in node.orelse:
            self.visit(stmt)
        self._scopes[-1] = saved
        self._invalidate_assigned_names(node.body + node.orelse)

    def visit_While(self, node: ast.While) -> None:
        self._invalidate_assigned_names(node.body + node.orelse)
        self._check_unreachable(node.body)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_name = self._get_name(node.func)
        sec_sev = Severity.LOW if self.is_test_file else Severity.HIGH
        ctx_note = " (in test/fixture file)" if self.is_test_file else ""
        if func_name in ("eval", "exec", "compile"):
            self.add_finding(
                title=f"Dynamic Code Execution (`{func_name}`)",
                description=f"Call to `{func_name}()` at line {node.lineno}{ctx_note} can execute arbitrary code.",
                severity=sec_sev,
                category="Security",
                line_number=node.lineno,
                suggested_fix=f"Replace `{func_name}()` with safe parsing or explicit handlers.",
            )
        elif func_name in ("pickle.loads", "pickle.load", "_pickle.loads", "_pickle.load"):
            self.add_finding(
                title=f"Insecure Deserialization (`{func_name}`)",
                description=f"Using `{func_name}()` at line {node.lineno}{ctx_note} on untrusted input risks remote code execution.",
                severity=sec_sev,
                category="Security",
                line_number=node.lineno,
                suggested_fix="Use JSON or another safe serialization format instead of pickle.",
            )
        elif func_name in ("os.system", "os.popen"):
            self.add_finding(
                title=f"Command Injection Risk (`{func_name}`)",
                description=f"Direct shell invocation `{func_name}()` at line {node.lineno}{ctx_note} allows shell injection.",
                severity=sec_sev,
                category="Security",
                line_number=node.lineno,
                suggested_fix="Use `subprocess.run([...], check=True)` with an argument list.",
            )
        elif func_name.startswith("subprocess."):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    self.add_finding(
                        title="Subprocess Invocation with `shell=True`",
                        description=f"`subprocess` called with `shell=True` at line {node.lineno}{ctx_note} enables command injection.",
                        severity=sec_sev,
                        category="Security",
                        line_number=node.lineno,
                        suggested_fix="Pass command arguments as a list and remove `shell=True`.",
                    )
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            divisor_val = self._eval_numeric_const(node.right)
            if divisor_val is not None and divisor_val == 0:
                rhs_text = ast.unparse(node.right) if hasattr(ast, "unparse") else "0"
                self.add_finding(
                    title="Division by Zero Bug",
                    description=(
                        f"Divisor `{rhs_text}` evaluates to `0` at line {node.lineno}, "
                        "raising `ZeroDivisionError` at runtime."
                    ),
                    severity=Severity.HIGH,
                    category="Runtime Error",
                    line_number=node.lineno,
                    suggested_fix="Guard the divisor against zero before performing division.",
                )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        out_of_bounds_expr = self._detect_len_oob(node)
        if out_of_bounds_expr:
            target_text = ast.unparse(node.value) if hasattr(ast, "unparse") else "sequence"
            self.add_finding(
                title=f"Out-of-Bounds Index Access (`{target_text}[{out_of_bounds_expr}]`)",
                description=(
                    f"Indexing `{target_text}` with `{out_of_bounds_expr}` at line {node.lineno} "
                    "is out of bounds for 0-indexed sequences and raises `IndexError`."
                ),
                severity=Severity.HIGH,
                category="Runtime Error",
                line_number=node.lineno,
                suggested_fix=f"Use `{target_text}[-1]` or `{target_text}[len({target_text}) - 1]` (when non-empty).",
            )
        self.generic_visit(node)

    def _detect_len_oob(self, node: ast.Subscript) -> str | None:
        """Detect `seq[len(seq)]` and `seq[len(seq) + k]` (k >= 0) off-by-one accesses."""
        sl = node.slice
        offset = 0
        len_call: ast.AST = sl

        if isinstance(sl, ast.BinOp) and isinstance(sl.op, ast.Add):
            rhs_const = self._eval_numeric_const(sl.right)
            if rhs_const is not None and rhs_const >= 0:
                len_call = sl.left
                offset = rhs_const
            else:
                lhs_const = self._eval_numeric_const(sl.left)
                if lhs_const is not None and lhs_const >= 0:
                    len_call = sl.right
                    offset = lhs_const

        if (
            isinstance(len_call, ast.Call)
            and isinstance(len_call.func, ast.Name)
            and len_call.func.id == "len"
            and len(len_call.args) == 1
            and ast.dump(len_call.args[0]) == ast.dump(node.value)
            and offset >= 0
        ):
            return ast.unparse(sl) if hasattr(ast, "unparse") else "len(...)"
        return None

    def visit_Module(self, node: ast.Module) -> None:
        self._check_unreachable(node.body)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._audit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._audit_function(node)

    def _audit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._check_defaults(node)
        self._check_unreachable(node.body)
        self._check_mixed_returns(node)
        self._scopes.append({})
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scopes.pop()

    def _is_mutable_default(self, expr: ast.expr | None) -> str | None:
        if expr is None:
            return None
        if isinstance(expr, (ast.List, ast.Dict, ast.Set)):
            return type(expr).__name__.lower()
        if isinstance(expr, (ast.ListComp, ast.DictComp, ast.SetComp)):
            return "comprehension"
        if isinstance(expr, ast.Call):
            name = self._get_name(expr.func)
            if name in self._MUTABLE_CONSTRUCTORS:
                return f"{self._MUTABLE_CONSTRUCTORS[name]}()"
        return None

    def _check_defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        pos_args = list(node.args.posonlyargs) + list(node.args.args)
        pos_defaults = list(node.args.defaults)
        offset = len(pos_args) - len(pos_defaults)
        paired: list[tuple[str, ast.expr | None]] = [
            (pos_args[offset + idx].arg if 0 <= offset + idx < len(pos_args) else "arg", expr)
            for idx, expr in enumerate(pos_defaults)
        ]
        for kw_arg, expr in zip(node.args.kwonlyargs, node.args.kw_defaults):
            paired.append((kw_arg.arg, expr))

        for arg_name, default_expr in paired:
            mutable_kind = self._is_mutable_default(default_expr)
            if mutable_kind:
                lineno = getattr(default_expr, "lineno", node.lineno)
                self.add_finding(
                    title=f"Mutable Default Argument `{arg_name}` in `{node.name}`",
                    description=(
                        f"Parameter `{arg_name}` in `{node.name}` at line {lineno} uses a mutable `{mutable_kind}` default "
                        "that is created once and shared across all calls."
                    ),
                    severity=Severity.MEDIUM,
                    category="Logic Bug",
                    line_number=lineno,
                    suggested_fix=f"Default `{arg_name}` to `None` and initialize a fresh `{mutable_kind}` inside `{node.name}`.",
                )

    def _check_unreachable(self, stmts: list[ast.stmt]) -> None:
        for idx, stmt in enumerate(stmts[:-1]):
            if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                next_stmt = stmts[idx + 1]
                self.add_finding(
                    title="Unreachable Code Detected",
                    description=(
                        f"Statement at line {next_stmt.lineno} follows `{type(stmt).__name__.lower()}` "
                        "and can never execute."
                    ),
                    severity=Severity.LOW,
                    category="Logic Bug",
                    line_number=next_stmt.lineno,
                    suggested_fix="Remove or relocate unreachable statements.",
                )
                break

    def _check_mixed_returns(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Flag functions mixing value `return x` with bare `return` (ignoring nested defs)."""
        has_value_return = False
        bare_return_line: int | None = None

        def walk_node(cur: ast.AST) -> None:
            nonlocal has_value_return, bare_return_line
            for child in ast.iter_child_nodes(cur):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(child, ast.Return):
                    if child.value is not None:
                        has_value_return = True
                    elif bare_return_line is None:
                        bare_return_line = child.lineno
                else:
                    walk_node(child)

        walk_node(node)
        if has_value_return and bare_return_line is not None:
            self.add_finding(
                title=f"Inconsistent Return Statements in `{node.name}`",
                description=(
                    f"`{node.name}` returns a value on some paths but uses a bare `return` "
                    f"(returning `None`) at line {bare_return_line}."
                ),
                severity=Severity.MEDIUM,
                category="Logic Bug",
                line_number=bare_return_line,
                suggested_fix="Return an explicit value (or `return None` consistently) across all exit paths.",
            )

    def visit_Try(self, node: ast.Try) -> None:
        self._check_unreachable(node.body)
        self._check_unreachable(node.orelse)
        self._check_unreachable(node.finalbody)
        self._invalidate_assigned_names(node.body)

        seen_catch_all = False
        for handler in node.handlers:
            self._check_unreachable(handler.body)
            if seen_catch_all:
                self.add_finding(
                    title="Unreachable Exception Handler",
                    description=f"`except` block at line {handler.lineno} is shadowed by an earlier catch-all handler.",
                    severity=Severity.MEDIUM,
                    category="Logic Bug",
                    line_number=handler.lineno,
                    suggested_fix="Order more specific exception handlers before broader ones.",
                )

            if handler.type is None:
                seen_catch_all = True
                self.add_finding(
                    title="Bare `except:` Catches All Exceptions",
                    description=f"Bare `except:` at line {handler.lineno} masks `SystemExit` and `KeyboardInterrupt`.",
                    severity=Severity.MEDIUM,
                    category="Runtime Error",
                    line_number=handler.lineno,
                    suggested_fix="Catch a specific exception type, such as `except Exception:`.",
                )
            elif self._get_name(handler.type) in ("Exception", "BaseException"):
                seen_catch_all = True

            if len(handler.body) == 1:
                single = handler.body[0]
                if isinstance(single, ast.Pass) or (
                    isinstance(single, ast.Expr)
                    and isinstance(single.value, ast.Constant)
                    and single.value.value is Ellipsis
                ):
                    exc_name = self._get_name(handler.type) if handler.type else "all exceptions"
                    self.add_finding(
                        title=f"Silently Swallowed Exception (`{exc_name}`)",
                        description=(
                            f"Exception handler for `{exc_name}` at line {handler.lineno} "
                            "silently ignores failures with `pass`/`...`."
                        ),
                        severity=Severity.MEDIUM,
                        category="Logic Bug",
                        line_number=handler.lineno,
                        suggested_fix="Log the error or handle/re-raise the exception instead of ignoring it.",
                    )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        for op, comparator in zip(node.ops, node.comparators):
            if isinstance(op, (ast.Is, ast.IsNot)):
                if (
                    isinstance(comparator, ast.Constant)
                    and isinstance(comparator.value, (str, int, float, bytes))
                    and not isinstance(comparator.value, bool)
                ):
                    self.add_finding(
                        title="Literal Identity Comparison (`is` with literal)",
                        description=f"Comparing with literal `{comparator.value!r}` using `is` at line {node.lineno}; use `==`/`!=`.",
                        severity=Severity.LOW,
                        category="Logic Bug",
                        line_number=node.lineno,
                        suggested_fix="Replace `is` / `is not` with `==` / `!=` for value comparisons.",
                    )
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._invalidate_assigned_names(node.body + node.orelse)
        self._check_unreachable(node.body)
        iter_name = self._get_name(node.iter)
        if iter_name:
            mutating = {
                f"{iter_name}.remove",
                f"{iter_name}.pop",
                f"{iter_name}.append",
                f"{iter_name}.insert",
                f"{iter_name}.clear",
                f"{iter_name}.extend",
            }
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and self._get_name(child.func) in mutating:
                    self.add_finding(
                        title=f"Mutating Collection `{iter_name}` During Iteration",
                        description=f"Modifying `{iter_name}` at line {child.lineno} while iterating over it skips or duplicates items.",
                        severity=Severity.MEDIUM,
                        category="Logic Bug",
                        line_number=child.lineno,
                        suggested_fix=f"Iterate over a copy `list({iter_name})` or build a new list.",
                    )
                    break
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        if isinstance(node.test, ast.Tuple):
            self.add_finding(
                title="Always-True Tuple Assertion (`assert (...)`)",
                description=f"Assertion at line {node.lineno} tests a non-empty tuple, which is always truthy in Python.",
                severity=Severity.LOW if self.is_test_file else Severity.MEDIUM,
                category="Logic Bug",
                line_number=node.lineno,
                suggested_fix="Remove the outer parentheses around the assertion condition and message.",
            )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        # __init__.py commonly uses wildcard imports for intentional package barrel re-exports
        if self.is_package_init:
            self.generic_visit(node)
            return
        for alias in node.names:
            if alias.name == "*":
                self.add_finding(
                    title=f"Wildcard Import (`from {node.module or ''} import *`)",
                    description=f"Wildcard import at line {node.lineno} pollutes the module namespace and hides symbol origins.",
                    severity=Severity.LOW,
                    category="Code Quality",
                    line_number=node.lineno,
                    suggested_fix="Import only the explicitly required symbols.",
                )
        self.generic_visit(node)

    def _get_name(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{self._get_name(node.value)}.{node.attr}"
        return ""


# =====================================================================
# LLM Configuration & Dynamic Issue Detection
# =====================================================================


def _has_configured_llm_key() -> bool:
    """Return True if any supported LiteLLM API key, local model, or custom LLM endpoint is configured."""
    provider_env_vars: list[tuple[str, tuple[str, ...]]] = [
        ("OPENAI_API_KEY", ("sk-your",)),
        ("GEMINI_API_KEY", ("your-",)),
        ("GOOGLE_API_KEY", ("your-",)),
        ("ANTHROPIC_API_KEY", ("your-", "sk-ant-your")),
        ("GROQ_API_KEY", ("your-", "gsk_your")),
        ("AZURE_API_KEY", ("your-",)),
        ("COHERE_API_KEY", ("your-",)),
        ("MISTRAL_API_KEY", ("your-",)),
        ("DEEPSEEK_API_KEY", ("your-",)),
        ("TOGETHERAI_API_KEY", ("your-",)),
        ("OPENROUTER_API_KEY", ("your-",)),
        ("HUGGINGFACE_API_KEY", ("your-",)),
        ("REPLICATE_API_TOKEN", ("your-",)),
        ("VERTEXAI_PROJECT", ("your-",)),
    ]
    for env_var, placeholders in provider_env_vars:
        val = (os.getenv(env_var) or "").strip()
        if val and not any(val.lower().startswith(p) for p in placeholders):
            return True

    # Support local / keyless LiteLLM providers (e.g. Ollama, vLLM, LM Studio, Bedrock)
    if (os.getenv("OLLAMA_API_BASE") or os.getenv("LLM_API_BASE") or "").strip():
        return True
    primary = (os.getenv("PRIMARY_LLM_MODEL") or "").strip().lower()
    if any(primary.startswith(p) for p in ("ollama/", "ollama_chat/", "lm_studio/", "vllm/", "bedrock/", "vertex_ai/")):
        return True

    return False


def _chunk_numbered_source(
    file_path: str,
    source: str,
    max_lines_per_chunk: int = 300,
    overlap_lines: int = 25,
) -> list[tuple[str, str]]:
    """Split source into overlapping 1-based line-numbered chunks so large files are never truncated."""
    lines = source.splitlines()
    if not lines:
        return []
    if len(lines) <= max_lines_per_chunk:
        numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
        return [(file_path, numbered)]

    chunks: list[tuple[str, str]] = []
    step = max(1, max_lines_per_chunk - overlap_lines)
    start = 0
    while start < len(lines):
        end = min(len(lines), start + max_lines_per_chunk)
        numbered = "\n".join(
            f"{idx}: {line}" for idx, line in enumerate(lines[start:end], start=start + 1)
        )
        chunk_key = f"{file_path}#lines_{start + 1}_{end}"
        chunks.append((chunk_key, numbered))
        if end >= len(lines):
            break
        start += step
    return chunks


def _build_repo_symbol_index(parsed_trees: dict[str, ast.AST]) -> dict[str, dict[str, Any]]:
    """Build a compact cross-file symbol summary (classes and function signatures) for global context."""
    index: dict[str, dict[str, Any]] = {}
    for file_path, tree in parsed_trees.items():
        classes: list[str] = []
        functions: list[str] = []
        for node in getattr(tree, "body", []):
            if isinstance(node, ast.ClassDef):
                methods = [
                    child.name
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                classes.append(f"{node.name}({', '.join(methods[:8])})" if methods else node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [a.arg for a in node.args.args]
                functions.append(f"{node.name}({', '.join(args[:6])})")
        index[file_path] = {"classes": classes[:20], "functions": functions[:30]}
    return index


def _order_files_by_dependency(
    file_sources: dict[str, str],
    upstream_adj: dict[str, set[str]],
    downstream_adj: dict[str, set[str]],
) -> list[str]:
    """Order files by connected import clusters so related modules stay in the same batch."""
    ordered: list[str] = []
    visited: set[str] = set()
    for start in file_sources:
        if start in visited:
            continue
        queue: deque[str] = deque([start])
        visited.add(start)
        while queue:
            cur = queue.popleft()
            ordered.append(cur)
            neighbors = sorted(upstream_adj.get(cur, set()) | downstream_adj.get(cur, set()))
            for nxt in neighbors:
                if nxt in file_sources and nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
    return ordered


def _build_llm_batches(
    file_sources: dict[str, str],
    upstream_adj: dict[str, set[str]],
    downstream_adj: dict[str, set[str]],
    cycles: list[list[str]],
    syntax_errors: list[dict[str, Any]],
    parsed_trees: dict[str, ast.AST] | None = None,
    max_chars_per_batch: int | None = None,
    max_lines_per_chunk: int | None = None,
) -> list[dict[str, Any]]:
    """Group full-repo overlapping file chunks into dependency-aware batches with global context."""
    char_limit = max_chars_per_batch or int(os.getenv("DEBT_BATCH_MAX_CHARS", "60000"))
    chunk_lines = max_lines_per_chunk or int(os.getenv("DEBT_CHUNK_LINES", "300"))

    global_import_graph = {k: sorted(v) for k, v in upstream_adj.items() if v}
    repo_symbol_index = _build_repo_symbol_index(parsed_trees or {})
    ordered_files = _order_files_by_dependency(file_sources, upstream_adj, downstream_adj)

    batches: list[dict[str, Any]] = []
    current_files: dict[str, str] = {}
    current_base_files: set[str] = set()
    current_chars = 0

    def flush_batch() -> None:
        if not current_files:
            return
        batches.append(
            {
                "batch_files": sorted(current_base_files),
                "import_graph": global_import_graph,
                "repo_symbol_index": repo_symbol_index,
                "detected_import_cycles": [
                    c for c in cycles if any(f in current_base_files for f in c)
                ],
                "syntax_errors": [
                    e for e in syntax_errors if e["file_name"] in current_base_files
                ],
                "files": dict(current_files),
            }
        )

    for file_path in ordered_files:
        source = file_sources.get(file_path, "")
        if not source:
            continue
        for chunk_key, numbered in _chunk_numbered_source(
            file_path, source, max_lines_per_chunk=chunk_lines
        ):
            entry_len = len(chunk_key) + len(numbered) + 64
            if current_files and current_chars + entry_len > char_limit:
                flush_batch()
                current_files = {}
                current_base_files = set()
                current_chars = 0

            current_files[chunk_key] = numbered
            current_base_files.add(file_path)
            current_chars += entry_len

    flush_batch()
    return batches


def _apply_line_patch(original_source: str, patch: Any) -> str | None:
    """Apply a compact 1-based inclusive line patch onto original_source to build full proposed_code."""
    if not original_source or not isinstance(patch, dict):
        return None
    replacement = patch.get("replacement")
    if replacement is None:
        return None
    try:
        start_line = int(patch.get("start_line"))
        end_line = int(patch.get("end_line"))
    except (TypeError, ValueError):
        return None

    lines = original_source.splitlines(keepends=True)
    if start_line < 1 or end_line < start_line or start_line > len(lines):
        return None
    end_line = min(end_line, len(lines))

    rep_text = str(replacement)
    if rep_text and not rep_text.endswith("\n") and lines[end_line - 1].endswith("\n"):
        rep_text += "\n"

    updated = lines[: start_line - 1] + [rep_text] + lines[end_line:]
    return "".join(updated)


def _normalize_finding_file(raw_name: Any, batch_files: list[str]) -> str:
    """Strip chunk suffixes like `app.py#lines_301_600` back to the canonical file path."""
    name = str(raw_name or "").strip()
    if "#lines_" in name:
        name = name.split("#lines_", 1)[0]
    if name in batch_files or not batch_files:
        return name or "unknown.py"
    return name or batch_files[0]


def _inspect_single_batch(
    batch: dict[str, Any],
    llm_system: str,
    file_sources: dict[str, str],
) -> tuple[list[dict[str, Any]], str, bool]:
    """Run LLM inspection on one batch and reconstruct full proposed_code from compact patches."""
    llm_prompt = (
        "Analyze ONLY the source code in `files` (using `import_graph` and `repo_symbol_index` for cross-file context) "
        "and return all findings as JSON:\n\n"
        f"{json.dumps(batch, indent=2)}"
    )
    raw = generate_completion(llm_prompt, system=llm_system, json_mode=True)
    model_name = raw.get("model") or "LLM"
    fallback_used = bool(raw.get("fallback_used", False))

    parsed = _parse_json(raw["content"])
    items = (
        parsed.get("findings", [])
        if isinstance(parsed, dict)
        else (parsed if isinstance(parsed, list) else [])
    )
    batch_files = batch.get("batch_files") or []

    collected: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        file_name = _normalize_finding_file(item.get("file_name"), batch_files)
        sev_str = str(item.get("severity", "Medium")).capitalize()
        severity = Severity.HIGH if sev_str == "High" else (Severity.LOW if sev_str == "Low" else Severity.MEDIUM)
        raw_line = item.get("line_number")
        try:
            line_num = int(raw_line) if raw_line is not None else None
        except (TypeError, ValueError):
            line_num = None

        original_source = file_sources.get(file_name, "")
        raw_patch = item.get("patch")
        normalized_patch: dict[str, Any] | None = None
        if isinstance(raw_patch, dict) and raw_patch.get("replacement") is not None:
            try:
                s_line = int(raw_patch.get("start_line"))
                e_line = int(raw_patch.get("end_line"))
                if s_line >= 1 and e_line >= s_line:
                    normalized_patch = {
                        "start_line": s_line,
                        "end_line": e_line,
                        "replacement": str(raw_patch.get("replacement")),
                    }
            except (TypeError, ValueError):
                normalized_patch = None

        proposed_code = _apply_line_patch(original_source, normalized_patch)
        if proposed_code is None and isinstance(item.get("proposed_code"), str) and item["proposed_code"].strip():
            proposed_code = item["proposed_code"]

        collected.append(
            {
                "file_name": file_name,
                "title": item.get("title") or (item.get("description", "")[:60] or "Detected Issue"),
                "description": item.get("description", ""),
                "severity": severity,
                "category": item.get("category", "Code Issue"),
                "line_number": line_num,
                "suggested_fix": item.get("suggested_fix", ""),
                "dependencies": item.get("dependencies") or [],
                "proposed_code": proposed_code,
                "patch": normalized_patch,
                "blast_radius": item.get("blast_radius") or None,
                "remediation_steps": item.get("remediation_steps") or None,
            }
        )

    return collected, model_name, fallback_used


def _run_llm_debt_analysis(
    file_sources: dict[str, str],
    upstream_adj: dict[str, set[str]],
    downstream_adj: dict[str, set[str]],
    cycles: list[list[str]],
    syntax_errors: list[dict[str, Any]],
    parsed_trees: dict[str, ast.AST] | None = None,
) -> tuple[list[dict[str, Any]], str, bool, set[str], str | None]:
    """Use the configured LLM to autonomously detect issues across all file chunks with compact patches."""
    batches = _build_llm_batches(
        file_sources=file_sources,
        upstream_adj=upstream_adj,
        downstream_adj=downstream_adj,
        cycles=cycles,
        syntax_errors=syntax_errors,
        parsed_trees=parsed_trees,
    )
    if not batches:
        return [], "LLM", False, set(), None

    llm_system = (
        "You are ArchiteX Deep Code Inspector, an expert security auditor, code-quality reviewer, and software architect.\n"
        "Perform a thorough audit across ALL THREE severity levels (`High`, `Medium`, AND `Low`)—do NOT omit Medium or Low issues.\n"
        "Note: Large files may be split into numbered chunks like `app.py#lines_301_600`; always report the clean file path (e.g. `app.py`) in `file_name` and exact 1-based line numbers.\n"
        "Use `import_graph` and `repo_symbol_index` to understand cross-file relationships even when a referenced module is in another batch.\n"
        "Report EVERY distinct issue across:\n"
        "- HIGH: Hardcoded secrets, credentials, API keys, tokens, or passwords (judge by context and value; ignore safe env lookups or obvious dummy placeholders); "
        "circular imports & architectural cycles (propose real structural fixes such as extracting a shared module or deferred local import—never just comment out an import); "
        "security vulnerabilities (code execution, injection, unsafe deserialization, path traversal); syntax errors and crash bugs (division by zero, out-of-bounds access).\n"
        "- MEDIUM: Logic bugs (mutable defaults, mutating collections while iterating, bare `except:`, silently swallowed exceptions with `pass`, inconsistent returns), "
        "resource leaks, missing error handling, God classes, tight coupling.\n"
        "- LOW: Poor, vague, informal, or non-descriptive function/class/variable naming (names that fail to describe intent), "
        "wildcard imports (`from ... import *`), missing docstrings on public functions/classes, excessive parameters, dead/unreachable code, `is` vs `==` literal comparisons.\n\n"
        "Emit a SEPARATE finding entry for each distinct issue rather than merging unrelated issues into one finding.\n"
        "Do NOT repeat the entire file in JSON. Instead, for each fixable issue provide a compact `patch` object with `start_line`, `end_line` (1-based inclusive), "
        "and `replacement` containing ONLY the replacement lines for that range (or `null` if multi-file manual refactoring is required), plus tailored `remediation_steps` and `blast_radius`.\n"
        "Return ONLY valid JSON matching this exact schema:\n"
        '{"findings":[{'
        '"file_name":string,'
        '"title":string,'
        '"description":string,'
        '"severity":"Low"|"Medium"|"High",'
        '"category":string,'
        '"line_number":int|null,'
        '"suggested_fix":string,'
        '"dependencies":[string],'
        '"patch":{"start_line":int,"end_line":int,"replacement":string}|null,'
        '"blast_radius":string,'
        '"remediation_steps":[{"phase":string,"action":string,"details":string}]'
        "}]}"
    )

    collected: list[dict[str, Any]] = []
    model_name = "LLM"
    any_fallback = False
    failed_files: set[str] = set()
    failure_reasons: list[str] = []

    if len(batches) == 1:
        try:
            items, model_name, any_fallback = _inspect_single_batch(batches[0], llm_system, file_sources)
            collected.extend(items)
        except Exception as exc:
            logger.warning("LLM batch failed (%s).", exc)
            failed_files.update(batches[0].get("batch_files") or [])
            failure_reasons.append(f"{type(exc).__name__}: {str(exc)[:140]}")
            any_fallback = True
    else:
        max_workers = min(4, len(batches))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {
                pool.submit(_inspect_single_batch, batch, llm_system, file_sources): batch
                for batch in batches
            }
            for future in as_completed(future_map):
                batch = future_map[future]
                try:
                    items, batch_model, batch_fb = future.result()
                    collected.extend(items)
                    model_name = batch_model
                    any_fallback = any_fallback or batch_fb
                except Exception as exc:
                    logger.warning("LLM batch failed (%s); marking batch files for fallback.", exc)
                    failed_files.update(batch.get("batch_files") or [])
                    failure_reasons.append(f"{type(exc).__name__}: {str(exc)[:140]}")
                    any_fallback = True

    failure_reason = "; ".join(dict.fromkeys(failure_reasons)) if failure_reasons else None
    return collected, model_name, any_fallback, failed_files, failure_reason


# =====================================================================
# Main Analysis & Plan Generation
# =====================================================================


def _collect_external_function_callers(
    payload: GraphPayload,
    parsed_trees: dict[str, ast.AST],
    upstream_adj: dict[str, set[str]],
) -> dict[str, dict[str, set[str]]]:
    """
    Map target_file -> {func_or_qual_name -> set of external caller file paths}.
    Uses both graph `calls` edges and cross-file AST import/call inspection.
    """
    external_callers: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    node_info_by_id: dict[str, tuple[str, str]] = {}
    for node in payload.nodes:
        data = node.get("data") or {}
        path = data.get("path") or ""
        label = data.get("label") or ""
        if path:
            node_info_by_id[node["id"]] = (path, label)

    # 1. Graph `calls` edges emitted by ast_parser
    for edge in payload.edges:
        kind = (edge.get("data") or {}).get("kind") or edge.get("label") or ""
        if kind != "calls":
            continue
        src_info = node_info_by_id.get(edge.get("source", ""))
        dst_info = node_info_by_id.get(edge.get("target", ""))
        if not src_info or not dst_info:
            continue
        caller_path, _ = src_info
        callee_path, callee_label = dst_info
        if caller_path and callee_path and caller_path != callee_path and callee_label:
            external_callers[callee_path][callee_label].add(caller_path)
            external_callers[callee_path][callee_label.split(".")[-1]].add(caller_path)

    # 2. Index defined function/method names and module stems per file
    defined_funcs: dict[str, set[str]] = defaultdict(set)
    module_to_file: dict[str, str] = {}
    for fpath, tree in parsed_trees.items():
        mod_rel = fpath[:-3] if fpath.endswith(".py") else fpath
        if mod_rel.endswith("/__init__"):
            mod_rel = mod_rel[: -len("/__init__")]
        dotted = mod_rel.replace("/", ".")
        module_to_file[dotted] = fpath
        module_to_file.setdefault(Path(fpath).stem, fpath)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined_funcs[fpath].add(node.name)

    # 3. Inspect imports & calls in every other parsed file
    for caller_path, caller_tree in parsed_trees.items():
        imported_targets = set(upstream_adj.get(caller_path, set()))
        imported_symbols_for: dict[str, set[str]] = defaultdict(set)
        called_names: set[str] = set()

        for node in ast.walk(caller_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = module_to_file.get(alias.name) or module_to_file.get(alias.name.split(".")[-1])
                    if target and target != caller_path:
                        imported_targets.add(target)
            elif isinstance(node, ast.ImportFrom) and node.module:
                target = module_to_file.get(node.module) or module_to_file.get(node.module.split(".")[-1])
                if target and target != caller_path:
                    imported_targets.add(target)
                    for alias in node.names:
                        if alias.name != "*":
                            imported_symbols_for[target].add(alias.name)
            elif isinstance(node, ast.Call):
                tail = _call_tail(node.func)
                if tail:
                    called_names.add(tail)

        for target_file in imported_targets:
            if target_file == caller_path:
                continue
            target_defs = defined_funcs.get(target_file, set())
            for sym in imported_symbols_for.get(target_file, ()):
                if sym in target_defs:
                    external_callers[target_file][sym].add(caller_path)
            for called in called_names:
                if called in target_defs:
                    external_callers[target_file][called].add(caller_path)

    return external_callers


def analyze_debt(graph: dict[str, Any] | GraphPayload) -> DebtReport:
    """Analyze a repository graph using the configured LLM, with an AST structural fallback."""
    payload = graph if isinstance(graph, GraphPayload) else GraphPayload.model_validate(graph)
    if not payload.nodes:
        return DebtReport(findings=[])

    # 1. Build file-to-source mapping and dependency graph
    file_sources: dict[str, str] = dict(payload.file_map)
    for node in payload.nodes:
        data = node.get("data") or {}
        path = data.get("path")
        source = data.get("source")
        if path and source and path not in file_sources:
            file_sources[path] = source

    import_adj: dict[str, set[str]] = defaultdict(set)      # Strictly import edges (for cycle detection)
    upstream_adj: dict[str, set[str]] = defaultdict(set)    # All cross-file deps: import, calls, inherits
    downstream_adj: dict[str, set[str]] = defaultdict(set)  # Reverse deps for blast radius

    path_by_node_id: dict[str, str] = {}
    for node in payload.nodes:
        data = node.get("data") or {}
        path = data.get("path") or data.get("label") or node.get("id")
        path_by_node_id[node["id"]] = path

    for edge in payload.edges:
        kind = str((edge.get("data") or {}).get("kind") or edge.get("label") or "").lower()
        src = edge.get("source")
        dst = edge.get("target")
        if src and dst and kind in ("import", "calls", "inherits"):
            src_path = path_by_node_id.get(src, src)
            dst_path = path_by_node_id.get(dst, dst)
            if src_path != dst_path:
                upstream_adj[src_path].add(dst_path)
                downstream_adj[dst_path].add(src_path)
                if kind == "import":
                    import_adj[src_path].add(dst_path)

    # 2. Collect graph cycles & parse-time syntax errors as structural context
    cycles = _detect_import_cycles(import_adj)
    syntax_errors: list[dict[str, Any]] = []
    parsed_trees: dict[str, ast.AST] = {}

    for file_path, source in file_sources.items():
        if not source:
            continue
        try:
            parsed_trees[file_path] = ast.parse(source, filename=file_path)
            parsed_trees[file_path] = ast.parse(source, filename=file_path)
        except SyntaxError as exc:
            syntax_errors.append(
                {
                    "file_name": file_path,
                    "title": f"Syntax / Parse Error in `{file_path}`",
                    "description": f"Syntax error at line {exc.lineno}: {exc.msg}. File cannot be executed by Python.",
                    "severity": Severity.HIGH,
                    "category": "Syntax Error",
                    "line_number": exc.lineno,
                    "suggested_fix": f"Correct syntax near line {exc.lineno}: {exc.text or exc.msg}.",
                    "root_cause": f"Invalid Python syntax at line {exc.lineno} violating language grammar ({exc.msg}).",
                    "code_evidence": extract_code_evidence(source, exc.lineno),
                    "potential_impact": "Uncaught SyntaxError prevents module compilation and halts program startup.",
                    "affected_files": [file_path] + all_downstream,
                    "dependencies": [],
                }
            )

    # 3. Primary Path: Autonomous AI/LLM Detection & Remediation
    raw_findings: list[dict[str, Any]] = []
    model_name = "Static AST Fallback"
    fallback_used = False
    fallback_reason: str | None = None
    llm_succeeded = False
    failed_files: set[str] = set()

    if _has_configured_llm_key():
        try:
            llm_findings, model_name, fallback_used, failed_files, batch_err = _run_llm_debt_analysis(
                file_sources=file_sources,
                upstream_adj=upstream_adj,
                downstream_adj=downstream_adj,
                cycles=cycles,
                syntax_errors=syntax_errors,
                parsed_trees=parsed_trees,
            )
            if batch_err:
                fallback_reason = batch_err
            if llm_findings or not failed_files:
                raw_findings.extend(llm_findings)
                llm_succeeded = True
            else:
                model_name = "Static AST Fallback"
        except Exception as exc:
            logger.warning("LLM debt analysis failed (%s). Falling back to structural AST checks.", exc)
            fallback_used = True
            fallback_reason = f"{type(exc).__name__}: {str(exc)[:140]}"
    else:
        fallback_used = True
        fallback_reason = "No LLM provider API key or local model configured in .env."

    # Ensure syntax errors are never missed even if LLM didn't emit them
    if llm_succeeded and syntax_errors:
        existing_syntax_files = {
            f["file_name"] for f in raw_findings if "syntax" in str(f.get("category", "")).lower()
        }
        for err in syntax_errors:
            if err["file_name"] not in existing_syntax_files:
                raw_findings.append(err)

    # 4. Fallback Path (full repo if LLM failed completely, or only failed_files on partial batch errors)
    fallback_targets = set(parsed_trees.keys()) if not llm_succeeded else failed_files
    if not llm_succeeded:
        for cycle in cycles:
            raw_findings.append(
                {
                    "file_name": cycle[0],
                    "title": f"Circular Import Cycle ({' -> '.join(cycle)})",
                    "description": f"Circular dependency detected: {' -> '.join(cycle)}.",
                    "severity": Severity.HIGH,
                    "category": "Architecture",
                    "line_number": 1,
                    "suggested_fix": "Extract shared symbols into a separate module or defer one import inside a function.",
                    "dependencies": list(cycle),
                }
            )
        raw_findings.extend(syntax_errors)

    for file_path in fallback_targets:
        tree = parsed_trees.get(file_path)
        if tree is None:
            continue
        auditor = _FallbackStructuralAuditor(file_path)
        auditor.visit(tree)
        raw_findings.extend(auditor.findings)

    # 5. Normalized semantic deduplication (handles chunk-overlap & slightly varied titles on same line/category)
    deduped = _deduplicate_findings(raw_findings)

    # 6. Build final DebtFindings with AI-generated fixes & dependency plans
    final_findings: list[DebtFinding] = []
    for idx, item in enumerate(deduped, start=1):
        finding_id = f"bug-{idx}"
        file_path = item["file_name"]
        severity = item["severity"]

        upstream = sorted(list(upstream_adj.get(file_path, set())))
        downstream = sorted(list(downstream_adj.get(file_path, set())))
        proposed_code = item.get("proposed_code")
        patch_obj = LinePatch(**item["patch"]) if isinstance(item.get("patch"), dict) else None

        structured_plan = None
        if severity in (Severity.MEDIUM, Severity.HIGH) or not has_safe_auto_patch:
            structured_plan = _build_structured_plan(
                file_path=file_path,
                severity=severity,
                item=item,
                proposed_code=proposed_code or "",
                upstream=upstream,
                downstream=downstream,
                nodes=payload.nodes,
                edges=payload.edges,
                file_sources=file_sources,
            )

        final_findings.append(
            DebtFinding(
                id=finding_id,
                file_name=file_path,
                title=item["title"],
                description=item["description"],
                severity=severity,
                category=item["category"],
                line_number=item.get("line_number"),
                dependencies=item.get("dependencies") or upstream,
                suggested_fix=item["suggested_fix"],
                root_cause=item.get("root_cause", ""),
                code_evidence=item.get("code_evidence", ""),
                potential_impact=item.get("potential_impact", ""),
                affected_files=item.get("affected_files") or ([file_path] + downstream),
                proposed_code=proposed_code,
                patch=patch_obj,
                structured_plan=structured_plan,
                status="open",
            )
        )

    counts = {
        "High": sum(1 for f in final_findings if f.severity == Severity.HIGH),
        "Medium": sum(1 for f in final_findings if f.severity == Severity.MEDIUM),
        "Low": sum(1 for f in final_findings if f.severity == Severity.LOW),
        "Total": len(final_findings),
    }

    return DebtReport(
        findings=final_findings,
        model=model_name,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        summary_counts=counts,
    )


# =====================================================================
# Structured Plan & Graph Helpers
# =====================================================================


def _finding_priority_sort_key(item: dict[str, Any]) -> tuple[int, int]:
    """Order findings by severity (High->Medium->Low) and category priority within High/Medium."""
    severity = item.get("severity")
    cat = str(item.get("category") or "").strip().lower()
    sev_rank = 0 if severity == Severity.HIGH else (1 if severity == Severity.MEDIUM else 2)

    if severity == Severity.HIGH:
        if "security" in cat:
            cat_rank = 0
        elif "runtime" in cat:
            cat_rank = 1
        else:
            cat_rank = 2
    elif severity == Severity.MEDIUM:
        cat_rank = 0 if "logic" in cat else 1
    else:
        cat_rank = 0

    return (sev_rank, cat_rank)


def _build_structured_plan(
    file_path: str,
    severity: Severity,
    item: dict[str, Any],
    proposed_code: str,
    upstream: list[str],
    downstream: list[str],
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    file_sources: dict[str, str] | None = None,
) -> StructuredRemediationPlan:
    steps: list[RemediationStep] = []
    ai_steps = item.get("remediation_steps")

    if isinstance(ai_steps, list) and ai_steps:
        for idx, st in enumerate(ai_steps, start=1):
            if isinstance(st, dict):
                steps.append(
                    RemediationStep(
                        step_number=idx,
                        phase=str(st.get("phase") or f"Step {idx}"),
                        file_name=str(st.get("file_name") or file_path),
                        action=str(st.get("action") or "Apply remediation"),
                        details=str(st.get("details") or item.get("suggested_fix", "")),
                    )
                )

    if not steps:
        steps = _generate_context_specific_steps(
            file_path=file_path,
            item=item,
            upstream=upstream,
            downstream=downstream,
        )

    blast_radius = item.get("blast_radius") or (
        f"High risk: Affects {len(downstream)} downstream dependent files ({', '.join(downstream[:3])})"
        if len(downstream) > 1
        else (f"Moderate: Affects `{downstream[0]}`" if downstream else "Isolated to target file: No downstream consumers")
    )

    guided_plan = None
    try:
        from services.repair_planner import generate_guided_repair_plan
        guided_plan = generate_guided_repair_plan(
            finding=item,
            nodes=nodes or [],
            edges=edges or [],
            file_sources=file_sources or {},
            proposed_code=proposed_code,
        )
    except Exception as e:
        logger.warning("Failed to generate guided repair plan: %s", e)

    return StructuredRemediationPlan(
        target_file=file_path,
        severity=severity,
        upstream_dependencies=upstream,
        downstream_dependencies=downstream,
        affected_symbols=item.get("dependencies", []),
        steps=steps,
        proposed_code=proposed_code,
        diff_summary=f"Fixes {item['title']}: {item['suggested_fix']}",
        blast_radius=blast_radius,
        guided_plan=guided_plan,
    )


def _generate_context_specific_steps(
    file_path: str,
    item: dict[str, Any],
    upstream: list[str],
    downstream: list[str],
) -> list[RemediationStep]:
    """Generate category- and dependency-tailored remediation steps when LLM steps are omitted."""
    cat = str(item.get("category") or "").lower()
    title = str(item.get("title") or "Detected Issue")
    line_ref = f"line {item['line_number']}" if item.get("line_number") else "module scope"
    deps = item.get("dependencies") or upstream
    fix_hint = item.get("suggested_fix") or "Apply the recommended fix."

    if "security" in cat:
        steps = [
            RemediationStep(
                step_number=1,
                phase="Audit Exposure & Attack Surface",
                file_name=file_path,
                action=f"Isolate security vulnerability at {line_ref}",
                details=f"Inspect `{title}` in `{file_path}` ({line_ref}) and rotate/revoke any exposed credentials or untrusted inputs.",
            ),
            RemediationStep(
                step_number=2,
                phase="Apply Hardened Replacement",
                file_name=file_path,
                action="Replace unsafe construct",
                details=fix_hint,
            ),
        ]
    elif "architecture" in cat or "circular" in title.lower():
        involved = ", ".join(deps) if deps else file_path
        steps = [
            RemediationStep(
                step_number=1,
                phase="Map Mutual Dependencies",
                file_name=file_path,
                action="Identify shared symbols in cycle",
                details=f"Review mutual imports across `{involved}` to isolate shared types/helpers.",
            ),
            RemediationStep(
                step_number=2,
                phase="Decouple Module Graph",
                file_name=file_path,
                action="Break circular import",
                details=fix_hint,
            ),
        ]
    elif "syntax" in cat:
        steps = [
            RemediationStep(
                step_number=1,
                phase="Fix Python Syntax",
                file_name=file_path,
                action=f"Resolve parse failure at {line_ref}",
                details=fix_hint,
            ),
        ]
    else:
        steps = [
            RemediationStep(
                step_number=1,
                phase="Inspect Logic & Boundary Conditions",
                file_name=file_path,
                action=f"Locate `{title}` ({line_ref})",
                details=(
                    f"Check interactions with upstream dependencies ({', '.join(upstream)}) before editing."
                    if upstream
                    else f"Review `{file_path}` around {line_ref}."
                ),
            ),
            RemediationStep(
                step_number=2,
                phase="Patch Target Code",
                file_name=file_path,
                action="Apply fix",
                details=fix_hint,
            ),
        ]

    if downstream:
        steps.append(
            RemediationStep(
                step_number=len(steps) + 1,
                phase="Verify Downstream Callers & Tests",
                file_name=downstream[0],
                action="Regression-check dependent modules",
                details=f"Run tests and verify callers/subclasses in: {', '.join(downstream)}.",
            )
        )
    else:
        steps.append(
            RemediationStep(
                step_number=len(steps) + 1,
                phase="Verify Module Behavior",
                file_name=file_path,
                action="Run syntax & unit checks",
                details=f"Confirm `{file_path}` parses cleanly and passes tests.",
            )
        )
    return steps


def _deduplicate_findings(raw_findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge duplicate or differently worded findings targeting the same file/line/issue."""
    deduped: list[dict[str, Any]] = []
    seen_exact: dict[str, int] = {}
    seen_line_cat: dict[tuple[str, int, str], int] = {}

    def richness(entry: dict[str, Any]) -> tuple[int, int, int]:
        return (
            1 if entry.get("patch") else 0,
            1 if entry.get("proposed_code") else 0,
            len(str(entry.get("description") or "")),
        )

    for item in raw_findings:
        file_name = str(item.get("file_name") or "")
        line_no = item.get("line_number")
        norm_title = re.sub(r"[^a-z0-9]+", " ", str(item.get("title") or "").lower()).strip()
        norm_cat = re.sub(r"[^a-z0-9]+", " ", str(item.get("category") or "").lower()).strip()

        exact_key = f"{file_name}:{norm_title}:{line_no}"
        if exact_key in seen_exact:
            idx = seen_exact[exact_key]
            if richness(item) > richness(deduped[idx]):
                deduped[idx] = item
            continue

        # Also merge findings on the exact same line & category when one title subsumes the other
        if line_no is not None and norm_cat:
            lc_key = (file_name, int(line_no), norm_cat)
            if lc_key in seen_line_cat:
                idx = seen_line_cat[lc_key]
                raw_existing_title = str(deduped[idx].get("title") or "")
                raw_new_title = str(item.get("title") or "")
                existing_syms = set(re.findall(r"`([^`]+)`", raw_existing_title))
                new_syms = set(re.findall(r"`([^`]+)`", raw_new_title))
                # Do not merge findings targeting different named symbols on the same line
                if existing_syms and new_syms and existing_syms != new_syms:
                    seen_exact[exact_key] = len(deduped)
                    deduped.append(item)
                    continue

                existing_title = re.sub(r"[^a-z0-9]+", " ", raw_existing_title.lower()).strip()
                existing_tokens = set(existing_title.split())
                new_tokens = set(norm_title.split())
                overlap = len(existing_tokens & new_tokens)
                min_len = max(1, min(len(existing_tokens), len(new_tokens)))
                if overlap / min_len >= 0.6:
                    if richness(item) > richness(deduped[idx]):
                        deduped[idx] = item
                    continue
            else:
                seen_line_cat[lc_key] = len(deduped)

        seen_exact[exact_key] = len(deduped)
        deduped.append(item)

    return deduped


def _detect_import_cycles(adj: dict[str, set[str]]) -> list[list[str]]:
    """Find all unique canonical import cycles across the dependency graph."""
    cycles: list[list[str]] = []
    seen_canonical: set[tuple[str, ...]] = set()
    visiting: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = []

    def canonicalize(cycle: list[str]) -> tuple[str, ...]:
        ring = cycle[:-1]
        if not ring:
            return tuple(cycle)
        min_idx = min(range(len(ring)), key=lambda i: ring[i])
        rotated = ring[min_idx:] + ring[:min_idx]
        return tuple(rotated + [rotated[0]])

    def dfs(node: str) -> None:
        visiting.add(node)
        stack.append(node)
        for nxt in sorted(adj.get(node, ())):
            if nxt in visiting:
                start = stack.index(nxt)
                canon = canonicalize(stack[start:] + [nxt])
                if canon not in seen_canonical:
                    seen_canonical.add(canon)
                    cycles.append(list(canon))
            elif nxt not in visited:
                dfs(nxt)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for node in sorted(adj):
        if node not in visited:
            dfs(node)
    return cycles


def _parse_json(content: str) -> Any:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}|\[.*\]", text, flags=re.DOTALL)
        if not match:
            raise ValueError("LLM did not return valid JSON.")
        return json.loads(match.group(0))
