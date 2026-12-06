import ast
import builtins
import hashlib
import importlib
import json
import keyword
import os
import re
import sys
from collections import defaultdict
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from services.llm_router import generate_completion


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
    guided_plan: Any | None = None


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
    structured_plan: StructuredRemediationPlan | None = None
    status: str = "open"
    ledger_id: int | None = None


class DebtReport(BaseModel):
    findings: list[DebtFinding] = Field(default_factory=list)
    model: str | None = None
    fallback_used: bool = False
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
# Constants & Helpers
# =====================================================================

SECRET_KEYWORDS = (
    "password",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "auth_token",
    "private_key",
    "secret_key",
)

SHADOWABLE_BUILTINS = {
    "list",
    "dict",
    "set",
    "str",
    "int",
    "float",
    "type",
    "id",
    "input",
    "format",
    "object",
    "min",
    "max",
    "sum",
    "dir",
    "hash",
    "all",
    "any",
}

BUILTIN_NAMES = set(dir(builtins))

WEAK_FUNCTION_PATTERNS = (
    "foo",
    "bar",
    "baz",
    "temp",
    "tmp",
    "dummy",
    "test_fn",
    "do_stuff",
    "do_something",
    "stuff",
    "magic",
)

_EXACT_WEAK_NAMES = {
    "foo", "bar", "baz", "temp", "tmp", "dummy", "stuff", "magic",
    "do_stuff", "do_something", "test_fn", "func", "fn", "helper",
}

_PLACEHOLDER_TOKENS = {"foo", "baz", "tmp", "dummy", "stuff"}

_DOCSTRING_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "in", "on", "with", "from", "by", "as",
    "at", "is", "are", "be", "was", "were", "and", "or", "that", "this", "it",
    "into", "via", "using", "function", "method", "helper", "returns", "return",
    "given", "input", "outputs", "output",
}

_GENERIC_NOUNS = {
    "self", "cls", "args", "kwargs", "x", "y", "z", "i", "j", "k", "n", "v",
    "val", "value", "tmp", "temp", "foo", "bar", "baz", "stuff", "dummy",
    "res", "result", "ret", "out", "output", "item", "obj", "data",
}

_KNOWN_SECRET_PLACEHOLDERS = {
    "password", "your-password", "your_password", "change-me", "change-me-now",
    "changeme", "secret", "your-secret", "your_secret", "example", "example-key",
    "test", "test-key", "test-secret", "dummy", "placeholder", "not-a-secret",
}


def _looks_like_placeholder_secret(value: str) -> bool:
    """Avoid reporting common examples and test fixtures as leaked credentials."""
    normalized = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    if normalized in _KNOWN_SECRET_PLACEHOLDERS:
        return True
    if re.fullmatch(r"(?:x{4,}|\*{4,}|0{8,}|1{8,})", value.strip(), re.IGNORECASE):
        return True
    return any(token in normalized for token in ("your-api-key", "replace-with", "insert-key-here", "example-secret"))

_LOAD_CALLS = {"open", "read", "load", "loads", "fetch", "get", "find", "select", "query", "read_text"}
_SAVE_CALLS = {"write", "save", "dump", "dumps", "insert", "update", "post", "send", "emit", "write_text"}
_CALC_CALLS = {"sum", "len", "min", "max", "round", "abs", "mean", "avg"}
_FORMAT_CALLS = {"format", "join", "strip", "split", "replace", "lower", "upper"}


def _is_weak_function_name(name: str) -> bool:
    if len(name) == 1 and not name.startswith("_"):
        return True
    base = re.sub(r"_*\d+$", "", name.strip("_").lower())
    if base in _EXACT_WEAK_NAMES:
        return True
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    if re.search(r"(?:^|_)(?:do_stuff|do_something|test_fn)(?:_|$|\d)", snake):
        return True
    tokens = [re.sub(r"\d+$", "", tok) for tok in re.findall(r"[a-z0-9]+", snake)]
    return any(tok in _PLACEHOLDER_TOKENS for tok in tokens)


def _call_tail(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _to_snake_identifier(raw: str) -> str:
    cleaned = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw).lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", cleaned).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    if not cleaned or not cleaned[0].isalpha():
        return ""
    return cleaned


def _docstring_candidate(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    doc = ast.get_docstring(fn_node) or ""
    if not doc:
        return ""
    first_line = doc.strip().splitlines()[0]
    words = [
        w.lower()
        for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", first_line)
        if w.lower() not in _DOCSTRING_STOPWORDS
    ]
    if not words:
        return ""
    return _to_snake_identifier("_".join(words[:4]))


def _infer_function_verb(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    has_loop = False
    has_math = False
    has_bool_return = False
    has_validation_raise = False
    has_format_return = False
    called_tails: set[str] = set()

    for sub in ast.walk(fn_node):
        if isinstance(sub, (ast.For, ast.AsyncFor, ast.ListComp, ast.DictComp, ast.SetComp)):
            has_loop = True
        elif isinstance(sub, ast.Call):
            tail = _call_tail(sub.func).lower()
            if tail:
                called_tails.add(tail)
        elif isinstance(sub, ast.BinOp) and isinstance(sub.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
            if not isinstance(sub.left, ast.Constant) and not isinstance(sub.right, ast.Constant):
                has_math = True
            elif isinstance(sub.right, ast.Constant) and isinstance(sub.right.value, (int, float)):
                has_math = True
        elif isinstance(sub, ast.Raise):
            has_validation_raise = True
        elif isinstance(sub, ast.Return) and sub.value is not None:
            if isinstance(sub.value, ast.Constant) and isinstance(sub.value.value, bool):
                has_bool_return = True
            elif isinstance(sub.value, (ast.Compare, ast.BoolOp)):
                has_bool_return = True
            elif isinstance(sub.value, (ast.Dict, ast.JoinedStr)):
                has_format_return = True

    if called_tails & _LOAD_CALLS:
        return "load"
    if "parse" in called_tails:
        return "parse"
    if called_tails & _SAVE_CALLS:
        return "save"
    if has_validation_raise or (has_bool_return and not has_math):
        return "validate"
    if (called_tails & _CALC_CALLS) or has_math:
        return "calculate"
    if (called_tails & _FORMAT_CALLS) or has_format_return:
        return "format"
    if has_loop:
        return "process"
    return "handle"


def _infer_function_noun(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, has_loop: bool) -> str:
    candidates: list[str] = []

    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Return) and sub.value is not None:
            if isinstance(sub.value, ast.Name):
                candidates.append(sub.value.id)
            elif isinstance(sub.value, ast.Attribute):
                candidates.append(sub.value.attr)
            elif isinstance(sub.value, ast.Subscript) and isinstance(sub.value.value, ast.Name):
                candidates.append(sub.value.value.id)

    for arg in [*fn_node.args.args, *fn_node.args.kwonlyargs]:
        if arg.arg not in ("self", "cls"):
            candidates.append(arg.arg)

    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Assign):
            for tgt in sub.targets:
                if isinstance(tgt, ast.Name):
                    candidates.append(tgt.id)
        elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and isinstance(sub.func.value, ast.Name):
            candidates.append(sub.func.value.id)

    for raw in candidates:
        snake = _to_snake_identifier(raw)
        if snake and snake not in _GENERIC_NOUNS and not _is_weak_function_name(snake) and snake not in SHADOWABLE_BUILTINS:
            return snake

    if has_loop:
        return "items"
    non_self_params = [a.arg for a in [*fn_node.args.args, *fn_node.args.kwonlyargs] if a.arg not in ("self", "cls")]
    return "input" if non_self_params else "record"


def _ensure_unique_identifier(candidate: str, old_name: str, existing_names: set[str] | None = None) -> str:
    blocked = set(existing_names or ()) - {old_name}
    base = _to_snake_identifier(candidate)
    if (
        not base
        or keyword.iskeyword(base)
        or base in SHADOWABLE_BUILTINS
        or _is_weak_function_name(base)
        or base == old_name
    ):
        base = "process_record" if old_name != "process_record" else "execute_task"

    name = base
    suffix = 2
    while name in blocked or name == old_name or keyword.iskeyword(name) or name in SHADOWABLE_BUILTINS:
        name = f"{base}_{suffix}"
        suffix += 1
    return name


def _suggest_descriptive_function_name(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    existing_names: set[str] | None = None,
) -> str:
    """Derive a general, PEP 8 snake_case function name from docstring or AST intent."""
    doc_name = _docstring_candidate(fn_node)
    if doc_name and not _is_weak_function_name(doc_name) and not keyword.iskeyword(doc_name) and doc_name != fn_node.name:
        return _ensure_unique_identifier(doc_name, fn_node.name, existing_names)

    verb = _infer_function_verb(fn_node)
    has_loop = any(isinstance(sub, (ast.For, ast.AsyncFor, ast.ListComp, ast.DictComp, ast.SetComp)) for sub in ast.walk(fn_node))
    noun = _infer_function_noun(fn_node, has_loop)
    combined = noun if noun.startswith(f"{verb}_") else f"{verb}_{noun}"
    return _ensure_unique_identifier(combined, fn_node.name, existing_names)


def extract_code_evidence(source: str, lineno: int | None, end_lineno: int | None = None, context: int = 2) -> str:
    """Extract code evidence with surrounding context lines and an indicator on the offending line."""
    if not source or lineno is None or lineno < 1:
        return ""
    lines = source.splitlines()
    total = len(lines)
    if lineno > total:
        return ""
    start = max(1, lineno - context)
    end = min(total, (end_lineno if end_lineno and end_lineno >= lineno else lineno) + context)
    formatted = []
    for num in range(start, end + 1):
        indicator = "▶ " if num == lineno else "  "
        line_content = lines[num - 1]
        formatted.append(f"{indicator}{num:4d} | {line_content}")
    return "\n".join(formatted)


# =====================================================================
# Cyclomatic Complexity & Nesting Visitors
# =====================================================================


class CyclomaticComplexityVisitor(ast.NodeVisitor):
    def __init__(self):
        self.complexity = 1

    def visit_If(self, node: ast.If):
        self.complexity += 1
        self.generic_visit(node)

    def visit_While(self, node: ast.While):
        self.complexity += 1
        self.generic_visit(node)

    def visit_For(self, node: ast.For):
        self.complexity += 1
        self.generic_visit(node)

    def visit_AsyncFor(self, node: ast.AsyncFor):
        self.complexity += 1
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler):
        self.complexity += 1
        self.generic_visit(node)

    def visit_With(self, node: ast.With):
        self.complexity += 1
        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith):
        self.complexity += 1
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert):
        self.complexity += 1
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp):
        self.complexity += 1
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp):
        self.complexity += max(0, len(node.values) - 1)
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension):
        self.complexity += len(node.ifs)
        self.generic_visit(node)


def compute_nesting_depth(node: ast.AST) -> int:
    max_depth = 0

    def walk(n: ast.AST, depth: int):
        nonlocal max_depth
        if depth > max_depth:
            max_depth = depth
        for child in ast.iter_child_nodes(n):
            inc = 1 if isinstance(child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.Try, ast.With, ast.AsyncWith)) else 0
            walk(child, depth + inc)

    walk(node, 0)
    return max_depth


# =====================================================================
# AST Code Auditor
# =====================================================================


def _iter_function_scope_nodes(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Collect AST nodes inside fn_node's own body without entering nested defs/classes/lambdas."""
    collected: list[ast.AST] = []
    stack: list[ast.AST] = list(reversed(fn_node.body))
    while stack:
        curr = stack.pop()
        collected.append(curr)
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        for child in reversed(list(ast.iter_child_nodes(curr))):
            stack.append(child)
    return collected


def _all_paths_exit(stmts: list[ast.stmt]) -> bool:
    """Return True if control flow through stmts always terminates via return or raise."""
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return True
        if isinstance(stmt, ast.If):
            if stmt.orelse and _all_paths_exit(stmt.body) and _all_paths_exit(stmt.orelse):
                return True
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if _all_paths_exit(stmt.body):
                return True
        elif isinstance(stmt, ast.Try):
            if _all_paths_exit(stmt.finalbody):
                return True
            if (
                _all_paths_exit(stmt.body)
                and all(_all_paths_exit(h.body) for h in stmt.handlers)
                and (not stmt.orelse or _all_paths_exit(stmt.orelse))
            ):
                return True
    return False


class _FunctionBindings(ast.NodeVisitor):
    """Collect names local to one function without entering nested scopes."""

    def __init__(self) -> None:
        self.bound: set[str] = set()
        self.declared_global: set[str] = set()
        self.declared_nonlocal: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bound.add(node.id)

    def visit_Global(self, node: ast.Global) -> None:
        self.declared_global.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.declared_nonlocal.update(node.names)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.bound.add(node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.bound.add(node.name)

    def visit_Import(self, node: ast.Import) -> None:
        self.bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.bound.update(alias.asname or alias.name for alias in node.names if alias.name != "*")

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type:
            self.visit(node.type)
        if node.name:
            self.bound.add(node.name)
        for statement in node.body:
            self.visit(statement)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        # Comprehension targets belong to the comprehension's implicit scope.
        self.visit(node.iter)
        for condition in node.ifs:
            self.visit(condition)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.pattern:
            self.visit(node.pattern)
        if node.name:
            self.bound.add(node.name)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self.bound.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        for key in node.keys:
            self.visit(key)
        for pattern in node.patterns:
            self.visit(pattern)
        if node.rest:
            self.bound.add(node.rest)


def _bind_target(target: ast.AST, assigned: set[str], read_expression) -> None:
    if isinstance(target, ast.Name):
        assigned.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _bind_target(element, assigned, read_expression)
    elif isinstance(target, ast.Starred):
        _bind_target(target.value, assigned, read_expression)
    else:
        read_expression(target, assigned)


def _find_unbound_local_reads(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[str, int]]:
    bindings = _FunctionBindings()
    for statement in function.body:
        bindings.visit(statement)
    params = {
        argument.arg
        for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    }
    if function.args.vararg:
        params.add(function.args.vararg.arg)
    if function.args.kwarg:
        params.add(function.args.kwarg.arg)
    locals_ = (bindings.bound | params) - bindings.declared_global - bindings.declared_nonlocal
    findings: dict[str, int] = {}

    def read_expression(node: ast.AST | None, assigned: set[str]) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id in locals_ and node.id not in assigned:
                findings.setdefault(node.id, node.lineno)
            return
        if isinstance(node, ast.NamedExpr):
            read_expression(node.value, assigned)
            _bind_target(node.target, assigned, read_expression)
            return
        if isinstance(node, ast.BoolOp):
            if node.values:
                read_expression(node.values[0], assigned)
            # Every later operand may be skipped by short-circuit evaluation.
            for operand in node.values[1:]:
                read_expression(operand, set(assigned))
            return
        if isinstance(node, ast.IfExp):
            read_expression(node.test, assigned)
            left = set(assigned)
            right = set(assigned)
            read_expression(node.body, left)
            read_expression(node.orelse, right)
            assigned.intersection_update(left & right)
            return
        if isinstance(node, ast.Lambda):
            for default in [*node.args.defaults, *(value for value in node.args.kw_defaults if value is not None)]:
                read_expression(default, assigned)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_assigned = set(assigned)
            for generator in node.generators:
                read_expression(generator.iter, comp_assigned)
                _bind_target(generator.target, comp_assigned, read_expression)
                for condition in generator.ifs:
                    read_expression(condition, comp_assigned)
            if isinstance(node, ast.DictComp):
                read_expression(node.key, comp_assigned)
                read_expression(node.value, comp_assigned)
            else:
                read_expression(node.elt, comp_assigned)
            return
        for child in ast.iter_child_nodes(node):
            read_expression(child, assigned)

    def merge_paths(paths: list[set[str] | None]) -> set[str] | None:
        live = [path for path in paths if path is not None]
        return set.intersection(*live) if live else None

    def has_loop_break(statements: list[ast.stmt]) -> bool:
        class BreakFinder(ast.NodeVisitor):
            found = False

            def visit_Break(self, node: ast.Break) -> None:
                self.found = True

            def visit_For(self, node: ast.For) -> None:
                return

            visit_AsyncFor = visit_For

            def visit_While(self, node: ast.While) -> None:
                return

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                return

            visit_AsyncFunctionDef = visit_FunctionDef
            visit_Lambda = visit_FunctionDef

        finder = BreakFinder()
        for statement in statements:
            finder.visit(statement)
        return finder.found

    def flow_block(statements: list[ast.stmt], incoming: set[str]) -> set[str] | None:
        state: set[str] | None = set(incoming)
        for statement in statements:
            if state is None:
                break
            state = flow_statement(statement, state)
        return state

    def flow_statement(statement: ast.stmt, incoming: set[str]) -> set[str] | None:
        assigned = set(incoming)
        if isinstance(statement, ast.If):
            read_expression(statement.test, assigned)
            body = flow_block(statement.body, assigned)
            other = flow_block(statement.orelse, assigned) if statement.orelse else set(assigned)
            return merge_paths([body, other])
        if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(statement, ast.While):
                read_expression(statement.test, assigned)
            else:
                read_expression(statement.iter, assigned)
            body_in = set(assigned)
            if not isinstance(statement, ast.While):
                _bind_target(statement.target, body_in, read_expression)
            flow_block(statement.body, body_in)
            after = flow_block(statement.orelse, assigned) if statement.orelse else set(assigned)
            if has_loop_break(statement.body):
                return merge_paths([after, set(assigned)])
            return after
        if isinstance(statement, (ast.With, ast.AsyncWith)):
            for item in statement.items:
                read_expression(item.context_expr, assigned)
                if item.optional_vars:
                    _bind_target(item.optional_vars, assigned, read_expression)
            return flow_block(statement.body, assigned)
        if isinstance(statement, ast.Try):
            body = flow_block(statement.body, assigned)
            normal = flow_block(statement.orelse, body) if body is not None and statement.orelse else body
            paths: list[set[str] | None] = [normal]
            for handler in statement.handlers:
                handler_in = set(assigned)
                read_expression(handler.type, handler_in)
                if handler.name:
                    handler_in.add(handler.name)
                handled = flow_block(handler.body, handler_in)
                if handler.name and handled is not None:
                    handled.discard(handler.name)
                paths.append(handled)
            merged = merge_paths(paths)
            return flow_block(statement.finalbody, merged) if merged is not None and statement.finalbody else merged
        if isinstance(statement, ast.Match):
            read_expression(statement.subject, assigned)
            paths: list[set[str] | None] = []
            exhaustive = False
            for case in statement.cases:
                case_in = set(assigned)
                # Match captures are assigned before a case guard is evaluated.
                for capture in ast.walk(case.pattern):
                    if isinstance(capture, (ast.MatchAs, ast.MatchStar)) and capture.name:
                        case_in.add(capture.name)
                    elif isinstance(capture, ast.MatchMapping) and capture.rest:
                        case_in.add(capture.rest)
                read_expression(case.guard, case_in)
                paths.append(flow_block(case.body, case_in))
                if case.guard is None and isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                    exhaustive = True
            if not exhaustive:
                paths.append(set(assigned))
            return merge_paths(paths)
        if isinstance(statement, (ast.Return, ast.Raise)):
            read_expression(statement.value if isinstance(statement, ast.Return) else statement.exc, assigned)
            if isinstance(statement, ast.Raise):
                read_expression(statement.cause, assigned)
            return None
        if isinstance(statement, (ast.Break, ast.Continue)):
            return None
        if isinstance(statement, ast.Assign):
            read_expression(statement.value, assigned)
            for target in statement.targets:
                _bind_target(target, assigned, read_expression)
            return assigned
        if isinstance(statement, ast.AnnAssign):
            read_expression(statement.annotation, assigned)
            read_expression(statement.value, assigned)
            if statement.value is not None:
                _bind_target(statement.target, assigned, read_expression)
            return assigned
        if isinstance(statement, ast.AugAssign):
            read_expression(statement.target, assigned)
            read_expression(statement.value, assigned)
            _bind_target(statement.target, assigned, read_expression)
            return assigned
        if isinstance(statement, ast.Delete):
            for target in statement.targets:
                read_expression(target, assigned)
                if isinstance(target, ast.Name):
                    assigned.discard(target.id)
            return assigned
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for expression in [*statement.decorator_list, *statement.args.defaults, *(v for v in statement.args.kw_defaults if v is not None)]:
                read_expression(expression, assigned)
            assigned.add(statement.name)
            return assigned
        if isinstance(statement, ast.ClassDef):
            for expression in [*statement.decorator_list, *statement.bases, *(kw.value for kw in statement.keywords)]:
                read_expression(expression, assigned)
            assigned.add(statement.name)
            return assigned
        if isinstance(statement, ast.Import):
            assigned.update(alias.asname or alias.name.split(".")[0] for alias in statement.names)
            return assigned
        if isinstance(statement, ast.ImportFrom):
            assigned.update(alias.asname or alias.name for alias in statement.names if alias.name != "*")
            return assigned
        if isinstance(statement, ast.Expr):
            read_expression(statement.value, assigned)
            return assigned
        if isinstance(statement, ast.Assert):
            read_expression(statement.test, assigned)
            read_expression(statement.msg, assigned)
            return assigned
        # Conservative fallback: inspect reads, then collect simple local writes.
        read_expression(statement, assigned)
        for child in ast.walk(statement):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                assigned.add(child.id)
        return assigned

    initially_assigned = set(params)
    flow_block(function.body, initially_assigned)
    return sorted(findings.items(), key=lambda item: item[1])


class ASTCodeAuditor(ast.NodeVisitor):
    def __init__(
        self,
        file_path: str,
        source_code: str,
        upstream_deps: list[str] | None = None,
        downstream_deps: list[str] | None = None,
        external_callers: dict[str, list[str]] | None = None,
    ):
        self.file_path = file_path
        self.source_code = source_code
        self.lines = source_code.splitlines()
        self.findings: list[dict[str, Any]] = []
        self.upstream_deps = upstream_deps or []
        self.downstream_deps = downstream_deps or []
        self.external_callers = external_callers or {}

        self.imported_names: set[str] = set()
        self.module_scope_names: set[str] = set()
        self.parent_map: dict[ast.AST, ast.AST] = {}
        self._current_class: str | None = None

    def audit(self, tree: ast.AST):
        # Build parent map
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parent_map[child] = parent

        # Pre-pass: collect imported names and module-level variables
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.imported_names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self.imported_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.module_scope_names.add(target.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.module_scope_names.add(node.name)

        self.visit(tree)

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
        affected_files: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ):
        code_ev = extract_code_evidence(self.source_code, line_number, end_line)
        aff_files = affected_files or ([self.file_path] + self.downstream_deps)
        entry = {
            "file_name": self.file_path,
            "title": title,
            "description": description,
            "severity": severity,
            "category": category,
            "line_number": line_number,
            "suggested_fix": suggested_fix,
            "root_cause": root_cause,
            "code_evidence": code_ev,
            "potential_impact": potential_impact,
            "affected_files": aff_files,
            "dependencies": dependencies or self.upstream_deps,
        }
        if extra:
            entry.update(extra)
        self.findings.append(entry)

    def visit_Call(self, node: ast.Call):
        func_name = self._get_name(node.func)

        # 1. Dynamic Code Execution
        if func_name in ("eval", "exec", "compile"):
            self.add_finding(
                title=f"Dangerous Dynamic Code Execution (`{func_name}`)",
                description=f"Direct call to `{func_name}()` at line {node.lineno} enables arbitrary code execution vulnerabilities.",
                severity=Severity.HIGH,
                category="Security",
                line_number=node.lineno,
                suggested_fix=f"Replace `{func_name}()` with safe static parsing (e.g. `ast.literal_eval`), structured dispatch, or domain handlers.",
                root_cause=f"Direct call to `{func_name}()` parses and evaluates arbitrary string inputs with interpreter privileges, bypassing static language boundaries.",
                potential_impact="Critical Remote Code Execution (RCE) vulnerability allowing hostile payload injection into the host process.",
            )

        # 2. Insecure Deserialization
        if func_name in ("pickle.loads", "pickle.load", "_pickle.loads", "_pickle.load", "yaml.load"):
            is_unsafe_yaml = func_name == "yaml.load" and not any(
                kw.arg == "Loader" and "Safe" in self._get_name(kw.value) for kw in node.keywords
            )
            if func_name != "yaml.load" or is_unsafe_yaml:
                self.add_finding(
                    title=f"Insecure Deserialization (`{func_name}`)",
                    description=f"Using `{func_name}()` at line {node.lineno} on untrusted data can lead to remote code execution.",
                    severity=Severity.HIGH,
                    category="Security",
                    line_number=node.lineno,
                    suggested_fix="Use a safe data serialization format such as JSON, Protocol Buffers, or safe YAML loaders (`yaml.safe_load`).",
                    root_cause=f"`{func_name}()` reconstructs arbitrary Python objects by calling constructors and `__reduce__` methods defined in the stream.",
                    potential_impact="Remote code execution when untrusted or tampered byte streams are deserialized.",
                )

        # 3. Command Injection
        if func_name in ("os.system", "os.popen"):
            self.add_finding(
                title=f"Potential Command Injection (`{func_name}`)",
                description=f"`{func_name}()` passes a command string through a shell at line {node.lineno}. This is exploitable only if an attacker can influence the command text.",
                severity=Severity.MEDIUM,
                category="Security",
                line_number=node.lineno,
                suggested_fix="Use `subprocess.run([...], check=True)` with argument lists instead of shell strings.",
                root_cause=f"`{func_name}()` invokes a shell; the scanner cannot determine from this call alone whether command text is attacker-controlled.",
                potential_impact="If untrusted input reaches the command string, shell metacharacters could run unintended commands.",
            )
        elif func_name.startswith("subprocess."):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    self.add_finding(
                        title="Potential Command Injection (`shell=True`)",
                        description=f"`subprocess` uses `shell=True` at line {node.lineno}. Review whether any part of the command contains untrusted input before treating this as exploitable.",
                        severity=Severity.MEDIUM,
                        category="Security",
                        line_number=node.lineno,
                        suggested_fix="Pass command arguments as an array of strings and remove `shell=True`.",
                        root_cause="`shell=True` enables shell parsing, but this call site alone does not prove that an attacker controls the command.",
                        potential_impact="If attacker-controlled text reaches the command, shell metacharacters could execute additional commands.",
                    )

        # 4. SQL Injection
        if func_name.endswith(".execute") or func_name.endswith(".executemany"):
            if node.args:
                first_arg = node.args[0]
                is_dynamic_sql = False
                if isinstance(first_arg, ast.JoinedStr):
                    is_dynamic_sql = True
                elif isinstance(first_arg, ast.BinOp) and isinstance(first_arg.op, ast.Mod):
                    is_dynamic_sql = True
                elif isinstance(first_arg, ast.Call) and self._get_name(first_arg.func).endswith(".format"):
                    is_dynamic_sql = True

                if is_dynamic_sql:
                    self.add_finding(
                        title="Potential SQL Injection: Dynamic Query Construction",
                        description=(f"The query passed to `{func_name}()` at line {node.lineno} is assembled dynamically. "
                                     "This becomes an SQL injection vulnerability if any interpolated value can be influenced by untrusted input."),
                        severity=Severity.MEDIUM,
                        category="Security",
                        line_number=node.lineno,
                        suggested_fix="Use parameterized query placeholders (`?` or `%s`) and pass variables as a tuple to `.execute()`.",
                        root_cause="Dynamic SQL bypasses parameter binding; exploitability depends on whether interpolated values can contain attacker-controlled data.",
                        potential_impact="If an interpolated value is attacker-controlled, it may alter the query and expose or modify database records.",
                    )

        # 5. Resource Leak: open() outside of with statement
        if func_name == "open":
            parent = self.parent_map.get(node)
            is_in_with = False
            curr = parent
            while curr:
                if isinstance(curr, (ast.With, ast.AsyncWith)):
                    is_in_with = True
                    break
                curr = self.parent_map.get(curr)

            if not is_in_with:
                self.add_finding(
                    title="Resource Leak: Unclosed File Handle (`open()`)",
                    description=f"Call to `open()` at line {node.lineno} is not managed by a `with` context manager.",
                    severity=Severity.MEDIUM,
                    category="Resource Leak",
                    line_number=node.lineno,
                    suggested_fix="Wrap file operations in a context manager: `with open(...) as f:`.",
                    root_cause="File handle opened without a context manager (`with`) or deterministic cleanup in `finally`. Descriptors remain open until garbage collected.",
                    potential_impact="OS descriptor exhaustion (`OSError: [Errno 24] Too many open files`) under sustained traffic, leading to process crash.",
                )

        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign):
        # 1. Hardcoded secrets
        for target in node.targets:
            if isinstance(target, ast.Name):
                name_lower = target.id.lower()
                if any(kw in name_lower for kw in SECRET_KEYWORDS):
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        val = node.value.value.strip()
                        if (len(val) >= 12
                                and not any(p in val.lower() for p in ("todo", "change_me", "dummy", "placeholder", "xxx", "example"))
                                and not _looks_like_placeholder_secret(val)):
                            self.add_finding(
                                title=f"Hardcoded Secret Credential (`{target.id}`)",
                                description=f"Potential hardcoded secret or token assigned to `{target.id}` at line {node.lineno}.",
                                severity=Severity.HIGH,
                                category="Security",
                                line_number=node.lineno,
                                suggested_fix=f"Load secret from environment: `os.getenv('{target.id.upper()}')`.",
                                root_cause="Sensitive secrets or cryptographic credentials committed into repository source code.",
                                potential_impact="Credential theft, lateral network penetration, and unauthorized access to cloud services.",
                            )

                # 2. Shadowed Builtins
                if target.id in SHADOWABLE_BUILTINS:
                    self.add_finding(
                        title=f"Shadowed Python Built-in (`{target.id}`)",
                        description=f"Variable name `{target.id}` at line {node.lineno} shadows Python built-in function or type.",
                        severity=Severity.LOW,
                        category="Code Quality",
                        line_number=node.lineno,
                        suggested_fix=f"Rename variable to avoid shadowing built-in `{target.id}` (e.g. `{target.id}_val` or domain name).",
                        root_cause=f"Assigning to `{target.id}` overrides the built-in `{target.id}` in this scope, blocking access to standard library built-ins.",
                        potential_impact=f"Runtime `TypeError: '{target.id}' object is not callable` when other code attempts to invoke the built-in.",
                    )
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp):
        # Division by zero literal
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if isinstance(node.right, ast.Constant) and node.right.value == 0:
                self.add_finding(
                    title="Division by Zero Bug",
                    description=f"Division or modulo by literal zero at line {node.lineno} will unconditionally raise `ZeroDivisionError` at runtime.",
                    severity=Severity.HIGH,
                    category="Runtime Error",
                    line_number=node.lineno,
                    suggested_fix="Ensure divisor is checked or guarded against zero before division.",
                    root_cause="Divisor expression evaluates statically to constant `0`. In Python, `x / 0` unconditionally raises `ZeroDivisionError`.",
                    potential_impact="Immediate process/request crash with unhandled `ZeroDivisionError` on execution.",
                )
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise):
        if node.exc:
            if isinstance(node.exc, ast.Constant) and isinstance(node.exc.value, str):
                self.add_finding(
                    title="Invalid Exception Raised (String Literal)",
                    description=f"Raising string literal `{node.exc.value}` at line {node.lineno} is invalid in Python 3 and raises `TypeError`.",
                    severity=Severity.HIGH,
                    category="Runtime Error",
                    line_number=node.lineno,
                    suggested_fix="Raise an `Exception` instance, e.g. `raise ValueError(...)`.",
                    root_cause="In Python 3, exceptions must inherit from `BaseException`. Raising a string literal triggers a `TypeError`.",
                    potential_impact="Uncaught `TypeError: exceptions must derive from BaseException` masking the true application error.",
                )
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try):
        for handler in node.handlers:
            # Bare except
            if handler.type is None:
                self.add_finding(
                    title="Bare `except:` Intercepts All System Signals",
                    description=f"Bare `except:` at line {handler.lineno} catches all exceptions including `SystemExit` and `KeyboardInterrupt`.",
                    severity=Severity.MEDIUM,
                    category="Runtime Error",
                    line_number=handler.lineno,
                    suggested_fix="Specify the expected exception class, e.g. `except Exception as exc:`.",
                    root_cause="Bare `except:` matches `BaseException`, intercepting signal exceptions (`KeyboardInterrupt`, `SystemExit`).",
                    potential_impact="Unkillable threads, inability to terminate workers, and masking of critical runtime faults.",
                )
            # Swallowed pass
            if len(handler.body) == 1:
                single_stmt = handler.body[0]
                if isinstance(single_stmt, ast.Pass) or (
                    isinstance(single_stmt, ast.Expr) and isinstance(single_stmt.value, ast.Constant) and single_stmt.value.value is Ellipsis
                ):
                    exc_name = self._get_name(handler.type) if handler.type else "Exception"
                    self.add_finding(
                        title=f"Silently Swallowed Exception (`{exc_name}`)",
                        description=f"Exception `{exc_name}` at line {handler.lineno} is caught and swallowed by `pass` without logging or remediation.",
                        severity=Severity.MEDIUM,
                        category="Logic Bug",
                        line_number=handler.lineno,
                        suggested_fix="Log the exception with `logging.exception(...)` or handle the failure gracefully.",
                        root_cause="Error handler catches exceptions but explicitly discards them with `pass`, hiding failure state.",
                        potential_impact="Silent data corruption and impossible production debugging as failures fail silently.",
                    )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare):
        # Literal identity comparison using `is`
        for op, comparator in zip(node.ops, node.comparators):
            if isinstance(op, (ast.Is, ast.IsNot)):
                if isinstance(comparator, ast.Constant) and isinstance(comparator.value, (str, int, float)):
                    self.add_finding(
                        title=f"Literal Identity Comparison (`is {repr(comparator.value)}`)",
                        description=f"Comparing value with literal `{comparator.value}` using `is` at line {node.lineno}. Use `==` instead, as identity is not guaranteed for literals.",
                        severity=Severity.MEDIUM,
                        category="Logic Bug",
                        line_number=node.lineno,
                        suggested_fix=f"Use `{'!=' if isinstance(op, ast.IsNot) else '=='}` instead of `{'is not' if isinstance(op, ast.IsNot) else 'is'}` for literal comparisons.",
                        root_cause="`is` tests object identity (`id(a) == id(b)`). Python only caches small integers and short strings; comparison fails unexpectedly on runtime data.",
                        potential_impact="Logic evaluation bugs and authentication bypasses when dynamic inputs have distinct memory identities.",
                    )
            elif isinstance(op, (ast.Eq, ast.NotEq)):
                if isinstance(comparator, ast.Constant) and comparator.value is None:
                    self.add_finding(
                        title="Comparison to `None` using `==`",
                        description=f"Comparing value to `None` with `==` at line {node.lineno} violates PEP 8 and can trigger custom `__eq__` bugs.",
                        severity=Severity.LOW,
                        category="Code Quality",
                        line_number=node.lineno,
                        suggested_fix="Use `is None` or `is not None` instead.",
                        root_cause="`== None` invokes the object's `__eq__` operator which may return truthy or raise exceptions, whereas `is None` checks singleton identity.",
                        potential_impact="Unintended boolean evaluation and violation of standard Python idiom.",
                    )
        self.generic_visit(node)

    def visit_For(self, node: ast.For):
        target_name = self._get_name(node.target)
        iter_name = self._get_name(node.iter)
        if iter_name:
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    called_name = self._get_name(child.func)
                    if called_name in (f"{iter_name}.remove", f"{iter_name}.pop", f"{iter_name}.append"):
                        self.add_finding(
                            title=f"Mutating Collection `{iter_name}` During Iteration",
                            description=f"Calling `{called_name}` at line {child.lineno} while iterating over `{iter_name}` alters iteration length and skips items.",
                            severity=Severity.MEDIUM,
                            category="Logic Bug",
                            line_number=child.lineno,
                            suggested_fix=f"Iterate over a shallow copy `for {target_name} in list({iter_name}):` or use a list comprehension.",
                            root_cause="Modifying a sequence while an active iterator traverses it causes index shifting, skipping elements or mutating length during iteration.",
                            potential_impact="Skipped data processing, incomplete validation, and non-deterministic logic errors.",
                        )
                        break
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        # Wildcard imports
        for alias in node.names:
            if alias.name == "*":
                self.add_finding(
                    title=f"Wildcard Import (`from {node.module or ''} import *`)",
                    description=f"Wildcard import at line {node.lineno} pollutes module namespace and conceals symbol definitions.",
                    severity=Severity.LOW,
                    category="Code Quality",
                    line_number=node.lineno,
                    suggested_fix="Explicitly import only the required symbols.",
                    root_cause="Wildcard import dumps all exported symbols into module scope, breaking static analysis and causing accidental symbol collisions.",
                    potential_impact="Unintended variable shadowing, increased memory footprint, and difficult refactoring.",
                )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._audit_function(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._audit_function(node)
        self.generic_visit(node)

    def _audit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef):
        # 1. Mutable default arguments
        for arg in node.args.defaults:
            if isinstance(arg, (ast.List, ast.Dict, ast.Set)):
                arg_type = type(arg).__name__.lower()
                self.add_finding(
                    title=f"Mutable Default Argument in `{node.name}`",
                    description=f"Function `{node.name}` at line {node.lineno} uses a mutable {arg_type} as default argument. This is shared across all function calls and retains side-effects.",
                    severity=Severity.MEDIUM,
                    category="Logic Bug",
                    line_number=node.lineno,
                    suggested_fix=f"Default to `None` in the signature and initialize with a new `{arg_type}` inside `{node.name}`.",
                    root_cause=f"Default parameter objects are evaluated once at module definition time. The identical {arg_type} instance is shared across all invocations.",
                    potential_impact="State leakage across distinct function invocations, corrupting shared data across requests.",
                )

        # 2. Parameter overload
        total_args = len(node.args.args)
        if total_args >= 6:
            self.add_finding(
                title=f"Parameter Overload in `{node.name}` ({total_args} arguments)",
                description=f"Function `{node.name}` at line {node.lineno} takes {total_args} parameters, creating high signature coupling.",
                severity=Severity.LOW,
                category="Code Quality",
                line_number=node.lineno,
                suggested_fix="Group related parameters into a dataclass, Pydantic model, or configuration dictionary.",
                root_cause="Function signature exceeds recommended parameter count, indicating missing domain abstraction.",
                potential_impact="High signature coupling, maintenance fragility, and increased probability of argument transposition bugs.",
            )

        # 3. Cyclomatic Complexity
        cc_vis = CyclomaticComplexityVisitor()
        for stmt in node.body:
            cc_vis.visit(stmt)
        if cc_vis.complexity >= 15:
            self.add_finding(
                title=f"Excessive Cyclomatic Complexity in `{node.name}` (CC = {cc_vis.complexity})",
                description=f"Function `{node.name}` at line {node.lineno} has cyclomatic complexity of {cc_vis.complexity}, exceeding critical threshold (15).",
                severity=Severity.HIGH,
                category="Excessive Complexity",
                line_number=node.lineno,
                suggested_fix="Decompose function into smaller cohesive helper functions or use the strategy pattern.",
                root_cause="Function contains too many branching paths, conditionals, and exception handlers in a single routine.",
                potential_impact="Untestable function with high defect rate; exponential increase in path testing combinations.",
            )
        elif cc_vis.complexity >= 10:
            self.add_finding(
                title=f"High Cyclomatic Complexity in `{node.name}` (CC = {cc_vis.complexity})",
                description=f"Function `{node.name}` at line {node.lineno} has cyclomatic complexity of {cc_vis.complexity}, exceeding threshold (10).",
                severity=Severity.MEDIUM,
                category="Excessive Complexity",
                line_number=node.lineno,
                suggested_fix="Extract sub-tasks into focused helper methods.",
                root_cause="Concentration of multiple decision branches violating Single Responsibility Principle.",
                potential_impact="Reduced maintainability, high cognitive load for code changes, and test fragility.",
            )

        # 4. Deep Nesting Depth
        depth = compute_nesting_depth(node)
        if depth >= 4:
            self.add_finding(
                title=f"Deep Nesting Depth in `{node.name}` (Level {depth})",
                description=f"Function `{node.name}` at line {node.lineno} has nesting depth of {depth}, creating 'arrow anti-pattern'.",
                severity=Severity.MEDIUM,
                category="Excessive Complexity",
                line_number=node.lineno,
                suggested_fix="Use guard clauses with early returns to flatten indentation.",
                root_cause="Nested procedural conditionals accumulated instead of early returns or functional decomposition.",
                potential_impact="Severe cognitive complexity, obscure logic flow, and elevated risk of regression bugs.",
            )

        # 5. Long Function
        start_l = node.lineno
        end_l = getattr(node, "end_lineno", start_l)
        fn_lines = end_l - start_l + 1
        if fn_lines > 60:
            self.add_finding(
                title=f"Long Function `{node.name}` ({fn_lines} lines)",
                description=f"Function length of {fn_lines} lines exceeds recommended size (60 lines).",
                severity=Severity.LOW,
                category="Code Smell",
                line_number=node.lineno,
                suggested_fix="Break down routine into smaller modular functions.",
                root_cause="Function combines multiple stages (input processing, business rules, presentation) into one routine.",
                potential_impact="Decreased readability, hard to unit test isolated steps, increased refactoring effort.",
            )

        # 6. Inconsistent Return Statements (strictly within `node`'s own scope)
        scope_nodes = _iter_function_scope_nodes(node)
        is_generator = any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in scope_nodes)
        if not is_generator:
            returns = [n for n in scope_nodes if isinstance(n, ast.Return)]
            val_returns = [r for r in returns if r.value is not None]
            none_returns = [r for r in returns if r.value is None]
            if val_returns and (none_returns or not _all_paths_exit(node.body)):
                self.add_finding(
                    title=f"Inconsistent Return Types in `{node.name}`",
                    description=f"Function `{node.name}` returns values in some paths but returns `None` or falls off end in others.",
                    severity=Severity.MEDIUM,
                    category="Logic Bug",
                    line_number=node.lineno,
                    suggested_fix="Ensure all exit branches return a consistent value or raise an exception.",
                    root_cause="Mismatched exit contracts: some execution branches return explicit values while others implicitly return `None`.",
                    potential_impact="Downstream `AttributeError: 'NoneType' object has no attribute ...` in caller modules.",
                )

        # 7. Local variables that may be read before assignment
        self._audit_unbound_locals(node)

        # 8. Missing docstring for public functions
        if not node.name.startswith("_") and not ast.get_docstring(node):
            self.add_finding(
                title=f"Missing Docstring in Public Function `{node.name}`",
                description=f"Public function `{node.name}` at line {node.lineno} lacks docstring documentation explaining its parameters, return type, and behavior.",
                severity=Severity.LOW,
                category="Code Quality",
                line_number=node.lineno,
                suggested_fix=f"Add a descriptive docstring to `{node.name}`.",
                root_cause="Public interface lacks formal specification of parameters, return types, and side effects.",
                potential_impact="Caller ambiguity, incorrect API consumption, and reduced developer productivity.",
            )

        # 9. Weak or non-descriptive naming
        if _is_weak_function_name(node.name):
            qual_name = f"{self._current_class}.{node.name}" if self._current_class else node.name
            ext_callers = sorted(
                set(self.external_callers.get(qual_name, []))
                | set(self.external_callers.get(node.name, []))
            )
            is_cross_file = len(ext_callers) > 0
            better_name = _suggest_descriptive_function_name(
                node,
                existing_names=self.module_scope_names | self.imported_names,
            )
            scope_note = (
                f" It is referenced across external file(s): {', '.join(ext_callers[:3])}, so renaming impacts multiple modules."
                if is_cross_file
                else " It is scoped to this file only."
            )
            self.add_finding(
                title=f"Weak or Non-Descriptive Naming in Function `{node.name}`",
                description=(
                    f"Function `{node.name}` at line {node.lineno} uses non-descriptive, informal, or poor naming."
                    f"{scope_note}"
                ),
                severity=Severity.MEDIUM if is_cross_file else Severity.LOW,
                category="Code Quality",
                line_number=node.lineno,
                suggested_fix=f"Rename `{node.name}` to `{better_name}` following PEP 8 conventions.",
                root_cause="Temporary or colloquial placeholder names left in place instead of meaningful domain vocabulary.",
                potential_impact=(
                    "Cross-file API ambiguity and multi-file refactoring risk across callers."
                    if is_cross_file
                    else "Obscured intent during code reviews, prolonged developer onboarding, and maintenance defects."
                ),
                affected_files=([self.file_path] + ext_callers) if is_cross_file else [self.file_path],
                extra={"proposed_name": better_name},
            )

        # 10. Unreachable code after return/raise
        for idx, stmt in enumerate(node.body[:-1]):
            if isinstance(stmt, (ast.Return, ast.Raise)):
                next_stmt = node.body[idx + 1]
                self.add_finding(
                    title=f"Unreachable Code in `{node.name}`",
                    description=f"Statement at line {next_stmt.lineno} immediately follows a `{type(stmt).__name__.lower()}` statement and can never be reached.",
                    severity=Severity.LOW,
                    category="Logic Bug",
                    line_number=next_stmt.lineno,
                    suggested_fix="Remove or relocate unreachable dead code.",
                    root_cause="Control flow unconditionally exits prior to this statement, rendering it dead code.",
                    potential_impact="Misleading dead code that clutters logic and confuses maintainers.",
                )
                break

    def _audit_unbound_locals(self, fn_node: ast.FunctionDef | ast.AsyncFunctionDef):
        findings = _find_unbound_local_reads(fn_node)
        for name, lineno in findings:
            self.add_finding(
                title=f"Potentially Unbound Local Variable (`{name}`)",
                description=f"Local variable `{name}` may be read before it is assigned on every execution path (first unsafe read at line {lineno}).",
                severity=Severity.HIGH,
                category="Runtime Error",
                line_number=lineno,
                suggested_fix=f"Ensure `{name}` is assigned on every path before this read, or restructure the control flow.",
                root_cause=f"Python treats `{name}` as local in this function, but at least one path reaches this read before assigning it.",
                potential_impact=f"Execution can raise `UnboundLocalError` when a path reaches line {lineno} without assigning `{name}`.",
            )

    def visit_ClassDef(self, node: ast.ClassDef):
        methods = [child for child in node.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))]

        # 1. God Class
        if len(methods) >= 12 or (getattr(node, "end_lineno", node.lineno) - node.lineno) >= 250:
            self.add_finding(
                title=f"God Class Detected (`{node.name}`)",
                description=f"Class `{node.name}` has {len(methods)} methods and {getattr(node, 'end_lineno', node.lineno) - node.lineno} lines, concentrating too many responsibilities.",
                severity=Severity.MEDIUM,
                category="Architecture",
                line_number=node.lineno,
                suggested_fix="Decompose class into cohesive helper components, services, or mixins.",
                root_cause="Class concentrates disparate domains and state into a single monolithic unit, violating Single Responsibility Principle.",
                potential_impact="High architectural coupling, cascading side-effects from modifications, and fragile inheritance.",
            )

        # 2. Missing docstring for public class
        if not node.name.startswith("_") and not ast.get_docstring(node):
            self.add_finding(
                title=f"Missing Docstring in Public Class `{node.name}`",
                description=f"Public class `{node.name}` at line {node.lineno} lacks a class docstring.",
                severity=Severity.LOW,
                category="Code Quality",
                line_number=node.lineno,
                suggested_fix=f"Add a docstring explaining the purpose and interface of `{node.name}`.",
                root_cause="Public class interface lacks specification explaining lifecycle, invariants, and contracts.",
                potential_impact="Developer misconfiguration and misuse of class APIs.",
            )

        # 3. Method protocol checks (__init__, missing self, missing cls)
        for m in methods:
            if m.name == "__init__":
                for child in ast.walk(m):
                    if isinstance(child, ast.Return) and child.value is not None:
                        self.add_finding(
                            title="`__init__()` Method Returns Non-None Value",
                            description=f"`__init__()` at line {child.lineno} attempts to return an explicit value.",
                            severity=Severity.HIGH,
                            category="Runtime Error",
                            line_number=child.lineno,
                            suggested_fix="Remove return value from `__init__()`. Store values in `self` attributes instead.",
                            root_cause="In Python, `__init__()` must return `None`. Returning an explicit value raises a runtime `TypeError` when instantiated.",
                            potential_impact="Instant `TypeError: __init__() should return None` preventing class instantiation.",
                        )

            has_staticmethod = any(self._get_name(dec) == "staticmethod" for dec in m.decorator_list)
            has_classmethod = any(self._get_name(dec) == "classmethod" for dec in m.decorator_list)

            if not has_staticmethod:
                if has_classmethod:
                    if not m.args.args or m.args.args[0].arg != "cls":
                        self.add_finding(
                            title=f"Class Method Missing `cls` in `{node.name}.{m.name}`",
                            description=f"`@classmethod` `{m.name}` at line {m.lineno} does not take `cls` as its first parameter.",
                            severity=Severity.HIGH,
                            category="Runtime Error",
                            line_number=m.lineno,
                            suggested_fix=f"Add `cls` as the first parameter to `{m.name}`.",
                            root_cause="Python passes the class object as the first positional argument to `@classmethod` functions.",
                            potential_impact="Runtime `TypeError` when invoking class method.",
                        )
                else:
                    if not m.args.args or m.args.args[0].arg != "self":
                        self.add_finding(
                            title=f"Instance Method Missing `self` in `{node.name}.{m.name}`",
                            description=f"Instance method `{m.name}` at line {m.lineno} does not have `self` as its first parameter.",
                            severity=Severity.HIGH,
                            category="Runtime Error",
                            line_number=m.lineno,
                            suggested_fix=f"Add `self` as the first parameter or decorate with `@staticmethod`.",
                            root_cause="Python passes the instance object as the first argument to instance methods. Missing `self` causes positional argument mismatch.",
                            potential_impact="Runtime `TypeError: takes 0 positional arguments but 1 was given` when invoked on an instance.",
                        )

        prev_class = self._current_class
        self._current_class = node.name
        try:
            self.generic_visit(node)
        finally:
            self._current_class = prev_class

    def _get_name(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{self._get_name(node.value)}.{node.attr}"
        return ""


# =====================================================================
# Duplicated Code Detector (Clone Detection)
# =====================================================================


def _collect_clone_skip_lines(code: str) -> set[int]:
    """Return 1-based line numbers for signatures, docstrings, and imports."""
    skip: set[int] = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return skip

    def _mark_span(start: int | None, end: int | None) -> None:
        if start and end and end >= start:
            skip.update(range(start, end + 1))

    def _mark_docstring(body: list[ast.stmt]) -> None:
        if body and isinstance(body[0], ast.Expr):
            val = body[0].value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                _mark_span(body[0].lineno, getattr(body[0], "end_lineno", body[0].lineno))

    _mark_docstring(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _mark_span(node.lineno, getattr(node, "end_lineno", node.lineno))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body:
                # Skip multi-line signature/class header lines before body starts
                header_end = node.body[0].lineno - 1
                if header_end >= node.lineno:
                    _mark_span(node.lineno, header_end)
                _mark_docstring(node.body)
            else:
                _mark_span(node.lineno, getattr(node, "end_lineno", node.lineno))

    return skip


def detect_code_clones(
    file_sources: dict[str, str],
    downstream_map: dict[str, set[str]],
    min_lines: int = 5,
) -> list[dict[str, Any]]:
    """Detect duplicate blocks of normalized executable code across all repository files."""
    line_blocks: dict[str, list[tuple[str, int, int, str]]] = defaultdict(list)
    findings: list[dict[str, Any]] = []

    for fpath, code in file_sources.items():
        if not code:
            continue
        skip_lines = _collect_clone_skip_lines(code)
        lines = code.splitlines()
        norm_lines = []
        raw_line_map = []
        for idx, line in enumerate(lines, start=1):
            if idx in skip_lines:
                continue
            stripped = line.strip()
            # Ignore empty lines, single braces/parentheses, or comments
            if not stripped or stripped.startswith("#") or stripped in (":", ")", "}", "]", "pass"):
                continue
            norm_lines.append(re.sub(r"\s+", " ", stripped))
            raw_line_map.append(idx)

        # Sliding window of min_lines
        n = len(norm_lines)
        if n >= min_lines:
            for i in range(0, n - min_lines + 1):
                window = tuple(norm_lines[i : i + min_lines])
                block_hash = hashlib.md5("\n".join(window).encode("utf-8")).hexdigest()
                start_l = raw_line_map[i]
                end_l = raw_line_map[i + min_lines - 1]
                snippet = "\n".join(lines[start_l - 1 : end_l])
                line_blocks[block_hash].append((fpath, start_l, end_l, snippet))

    seen_pairs: set[tuple[str, int, str, int]] = set()
    for b_hash, occurrences in line_blocks.items():
        if len(occurrences) > 1:
            primary = occurrences[0]
            for duplicate in occurrences[1:]:
                pair_key = (primary[0], primary[1], duplicate[0], duplicate[1])
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)

                is_cross_file = primary[0] != duplicate[0]
                affected = list({primary[0], duplicate[0]} | set(downstream_map.get(duplicate[0], set())))
                findings.append(
                    {
                        "file_name": duplicate[0],
                        "title": f"Duplicated Code Block ({min_lines}+ lines from {primary[0]}:L{primary[1]})",
                        "description": f"Identical code block of {min_lines}+ lines duplicated between {primary[0]}:L{primary[1]}-{primary[2]} and {duplicate[0]}:L{duplicate[1]}-{duplicate[2]}.",
                        "severity": Severity.MEDIUM if is_cross_file else Severity.LOW,
                        "category": "Duplicated Code",
                        "line_number": duplicate[1],
                        "root_cause": (
                            f"Identical algorithmic implementation is duplicate-copied between `{primary[0]}` (L{primary[1]}-{primary[2]}) and `{duplicate[0]}` (L{duplicate[1]}-{duplicate[2]}) without consolidating into a reusable helper function or shared module."
                        ),
                        "code_evidence": extract_code_evidence(file_sources.get(duplicate[0], ""), duplicate[1], duplicate[2]),
                        "potential_impact": "Maintenance hazards and technical debt. Fixes or patches applied to one copy leave duplicate copies broken or vulnerable.",
                        "affected_files": affected,
                        "dependencies": [primary[0]] if is_cross_file else [],
                        "suggested_fix": f"Extract duplicated logic into a shared helper function in a common utility module and import it into both `{primary[0]}` and `{duplicate[0]}`.",
                    }
                )
    return findings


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

    # Dependency relations
    upstream_adj: dict[str, set[str]] = defaultdict(set)    # A -> B (A imports B)
    downstream_adj: dict[str, set[str]] = defaultdict(set)  # B -> A (B is imported by A)

    path_by_node_id: dict[str, str] = {}
    for node in payload.nodes:
        data = node.get("data") or {}
        path = data.get("path") or data.get("label") or node.get("id")
        path_by_node_id[node["id"]] = path

    for edge in payload.edges:
        kind = (edge.get("data") or {}).get("kind") or edge.get("label") or ""
        src = edge.get("source")
        dst = edge.get("target")
        if kind == "import" and src and dst:
            src_path = path_by_node_id.get(src, src)
            dst_path = path_by_node_id.get(dst, dst)
            if src_path != dst_path:
                upstream_adj[src_path].add(dst_path)
                downstream_adj[dst_path].add(src_path)

    raw_findings: list[dict[str, Any]] = []

    # 2. Check for circular import cycles in the dependency graph
    cycles = _detect_import_cycles(upstream_adj)
    for cycle in cycles:
        primary_file = cycle[0]
        cycle_chain = " -> ".join(cycle)
        all_affected = list(set(cycle) | {d for f in cycle for d in downstream_adj.get(f, set())})
        raw_findings.append(
            {
                "file_name": primary_file,
                "title": f"Circular Import Cycle ({cycle_chain})",
                "description": f"Circular dependency cycle detected: {cycle_chain}. Mutual imports prevent clean initialization and cause runtime `ImportError`.",
                "severity": Severity.HIGH,
                "category": "Architecture",
                "line_number": 1,
                "suggested_fix": "Extract shared dependencies into a separate module or convert eager top-level imports to deferred function-scoped imports.",
                "root_cause": (
                    f"Modules form a mutual cyclic dependency: {cycle_chain}. When Python loads module `{cycle[0]}`, it pauses at top level to import `{cycle[1]}`, "
                    f"which in turn imports `{cycle[0]}` before its symbols are bound. This triggers `ImportError: cannot import name ... from partially initialized module`."
                ),
                "code_evidence": extract_code_evidence(file_sources.get(primary_file, ""), 1, 3),
                "potential_impact": "Application startup failure and fatal `ImportError` or `AttributeError` on first module access, preventing deployment.",
                "affected_files": all_affected,
                "dependencies": list(cycle),
            }
        )

    # 3. Parse Python ASTs once, detect external callers, and run AST Static Code Auditor
    parsed_trees: dict[str, ast.AST] = {}
    for file_path, source in file_sources.items():
        if not source:
            continue
        try:
            parsed_trees[file_path] = ast.parse(source, filename=file_path)
        except SyntaxError as exc:
            all_downstream = sorted(list(downstream_adj.get(file_path, set())))
            raw_findings.append(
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

    external_callers_map = _collect_external_function_callers(payload, parsed_trees, upstream_adj)

    for file_path, tree in parsed_trees.items():
        source = file_sources[file_path]
        file_ext_callers = {
            fn_name: sorted(callers)
            for fn_name, callers in external_callers_map.get(file_path, {}).items()
        }
        auditor = ASTCodeAuditor(
            file_path=file_path,
            source_code=source,
            upstream_deps=sorted(list(upstream_adj.get(file_path, set()))),
            downstream_deps=sorted(list(downstream_adj.get(file_path, set()))),
            external_callers=file_ext_callers,
        )
        auditor.audit(tree)
        raw_findings.extend(auditor.findings)

    # 4. Run Duplicated Code Clone Detector across the repository
    clone_findings = detect_code_clones(file_sources, downstream_adj, min_lines=5)
    raw_findings.extend(clone_findings)

    # 5. Attempt deep LLM analysis only if valid API keys are configured
    model_name = "Static AST & Architecture Engine"
    fallback_used = False

    has_api_keys = bool(
        os.getenv("ENABLE_LLM_DEBT_ANALYSIS", "false").lower() in ("true", "1")
        and (
            (os.getenv("OPENAI_API_KEY") and not os.getenv("OPENAI_API_KEY", "").startswith("sk-your"))
            or (os.getenv("GEMINI_API_KEY") and not os.getenv("GEMINI_API_KEY", "").startswith("your-"))
            or (os.getenv("OPENROUTER_API_KEY") and not os.getenv("OPENROUTER_API_KEY", "").startswith("your-"))
            or os.getenv("ANTHROPIC_API_KEY")
        )
    )

    if has_api_keys:
        import concurrent.futures
        try:
            summary = _summarize_for_llm(payload, file_sources, upstream_adj, cycles)
            llm_prompt = (
                "You are ArchiteX Deep Code Inspector. Analyze this repository architecture and source code for all bugs, "
                "security vulnerabilities, runtime errors, and technical debt.\n\n"
                f"{json.dumps(summary, indent=2)}"
            )
            llm_system = (
                "Report only concrete defects supported by the supplied source. Do not infer vulnerabilities from a pattern alone. "
                "For every finding, quote a short exact source fragment from the stated line in `evidence`; omit findings without direct code evidence. "
                "Return ONLY valid JSON matching this schema:\n"
                '{"findings":[{"file_name":string,"title":string,"description":string,"severity":"Low"|"Medium"|"High",'
                '"category":string,"line_number":int,"evidence":string,"suggested_fix":string,"root_cause":string,"potential_impact":string,"dependencies":[string]}]}'
            )
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                future = executor.submit(generate_completion, llm_prompt, system=llm_system, json_mode=True)
                raw = future.result(timeout=4.0)
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            llm_parsed = _parse_json(raw["content"])
            llm_items = (
                llm_parsed.get("findings", [])
                if isinstance(llm_parsed, dict)
                else (llm_parsed if isinstance(llm_parsed, list) else [])
            )

            for item in llm_items:
                file_p = str(item.get("file_name") or "").replace("\\", "/").strip()
                line_number = item.get("line_number")
                evidence = str(item.get("evidence") or "").strip()
                source_lines = file_sources.get(file_p, "").splitlines()
                # Treat the LLM as a candidate generator, never as proof. Require
                # a real file, a valid line, and a verbatim source anchor before
                # adding its result to the user's findings.
                if (file_p not in file_sources or not isinstance(line_number, int)
                        or line_number < 1 or line_number > len(source_lines) or not evidence):
                    continue
                normalize = lambda value: re.sub(r"\s+", " ", value).strip()
                if normalize(evidence) not in normalize(source_lines[line_number - 1]):
                    continue
                sev_str = str(item.get("severity", "Medium")).capitalize()
                severity = Severity.HIGH if sev_str == "High" else (Severity.LOW if sev_str == "Low" else Severity.MEDIUM)
                downstream = sorted(list(downstream_adj.get(file_p, set())))
                raw_findings.append(
                    {
                        "file_name": file_p,
                        "title": item.get("title") or item.get("description", "")[:50],
                        "description": item.get("description", ""),
                        "severity": severity,
                        "category": item.get("category", "Logic Bug"),
                        "line_number": line_number,
                        "suggested_fix": item.get("suggested_fix", ""),
                        "root_cause": item.get("root_cause") or "Identified via deep semantic analysis.",
                        "code_evidence": extract_code_evidence(file_sources[file_p], line_number),
                        "potential_impact": item.get("potential_impact") or "Runtime defect affecting caller reliability.",
                        "affected_files": [file_p] + downstream,
                        "dependencies": item.get("dependencies", []),
                    }
                )
            model_name = raw.get("model", "Hybrid AST + LLM Engine")
            fallback_used = raw.get("fallback_used", False)
        except Exception:
            fallback_used = True

    # 6. Deduplicate findings and prioritize actionable categories per severity
    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in raw_findings:
        key = f"{item['file_name']}:{item['title'].lower()}:{item.get('line_number')}"
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(item)

    deduped.sort(key=_finding_priority_sort_key)

    # 7. Build structured findings with Proposed Code and Structured Dependency Plans
    final_findings: list[DebtFinding] = []
    for idx, item in enumerate(deduped, start=1):
        finding_id = f"bug-{idx}"
        file_path = item["file_name"]
        severity = item["severity"]
        source = file_sources.get(file_path, "")

        upstream = sorted(list(upstream_adj.get(file_path, set())))
        downstream = sorted(list(downstream_adj.get(file_path, set())))

        # Build proposed code fix
        proposed_code = _generate_proposed_code(file_path, source, item, file_sources=file_sources)

        # Build structured remediation plan for Medium/High issues and any Low issue
        # that requires manual refactoring (no safe automatic patch).
        has_safe_auto_patch = bool(proposed_code and proposed_code != source)
        structured_plan = None
        if severity in (Severity.MEDIUM, Severity.HIGH) or not has_safe_auto_patch:
            structured_plan = _build_structured_plan(
                file_path=file_path,
                severity=severity,
                item=item,
                source=source,
                proposed_code=proposed_code,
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
                structured_plan=structured_plan,
                status="open",
            )
        )

    # Summary counts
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
        summary_counts=counts,
    )


# =====================================================================
# Structured Plan & Code Fix Helpers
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
    source: str,
    proposed_code: str,
    upstream: list[str],
    downstream: list[str],
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    file_sources: dict[str, str] | None = None,
) -> StructuredRemediationPlan:
    steps: list[RemediationStep] = []

    # Phase 1: Upstream & Interface Check
    if upstream:
        steps.append(
            RemediationStep(
                step_number=1,
                phase="Phase 1: Interface & Dependency Verification",
                file_name=file_path,
                action="Verify imported interfaces and dependencies",
                details=f"Ensure changes in `{file_path}` remain compatible with upstream dependencies: {', '.join(upstream)}.",
            )
        )
    else:
        steps.append(
            RemediationStep(
                step_number=1,
                phase="Phase 1: Isolated Environment Preparation",
                file_name=file_path,
                action="Inspect file boundaries and signature contracts",
                details=f"Prepare remediation in `{file_path}`. No direct upstream internal modules are imported.",
            )
        )

    # Phase 2: Core Refactoring in Target File
    root_summary = f" Address Root Cause: {item.get('root_cause', '')}" if item.get("root_cause") else ""
    steps.append(
        RemediationStep(
            step_number=2,
            phase="Phase 2: Target File Remediation",
            file_name=file_path,
            action=f"Apply fix for {item['title']}",
            details=f"Implement proposed fix: {item['suggested_fix']} (Targeting line {item.get('line_number') or 'module scope'}).{root_summary}",
        )
    )

    # Phase 3: Dependent Verification & Regressions
    if downstream:
        steps.append(
            RemediationStep(
                step_number=3,
                phase="Phase 3: Downstream Callers & Regression Checks",
                file_name=downstream[0],
                action="Validate downstream modules and consumers",
                details=f"Test that downstream modules ({', '.join(downstream)}) function correctly without breaking changes. Potential impact to avert: {item.get('potential_impact', 'Runtime defect')}.",
            )
        )
    else:
        steps.append(
            RemediationStep(
                step_number=3,
                phase="Phase 3: Verification & Test Execution",
                file_name=file_path,
                action="Run unit tests and verify runtime behavior",
                details=f"Verify `{file_path}` compiles cleanly and passes all static checks without regressions.",
            )
        )

    blast_radius = (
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


def _extract_module_exports_from_ast(tree: ast.AST) -> set[str]:
    """Extract exported top-level symbol names from a parsed module without executing it."""
    for stmt in getattr(tree, "body", []):
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set)):
                    return {
                        elt.value
                        for elt in stmt.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }

    exports: set[str] = set()
    for stmt in getattr(tree, "body", []):
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.name.startswith("_"):
                exports.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                    exports.add(tgt.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if not stmt.target.id.startswith("_"):
                exports.add(stmt.target.id)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                exported = alias.asname or alias.name.split(".")[0]
                if exported != "*" and not exported.startswith("_"):
                    exports.add(exported)
    return exports


def _resolve_repo_wildcard_target(
    current_file: str,
    raw_module: str,
    file_sources: dict[str, str],
) -> str | None:
    """Resolve an absolute or relative wildcard import target to a file in file_sources."""
    if not file_sources:
        return None

    dots = len(raw_module) - len(raw_module.lstrip("."))
    mod_part = raw_module.lstrip(".")

    candidates: list[str] = []
    if dots:
        base_dir = Path(current_file).parent
        for _ in range(max(dots - 1, 0)):
            base_dir = base_dir.parent
        rel_mod = mod_part.replace(".", "/") if mod_part else ""
        prefix = (base_dir / rel_mod).as_posix().lstrip("./") if rel_mod else base_dir.as_posix().lstrip("./")
        if prefix and prefix != ".":
            candidates.extend([f"{prefix}.py", f"{prefix}/__init__.py"])
    else:
        rel_mod = mod_part.replace(".", "/")
        candidates.extend([f"{rel_mod}.py", f"{rel_mod}/__init__.py"])

    for cand in candidates:
        if cand in file_sources:
            return cand

    # Fallback: match relative path suffix when repo sits under src/ or a package root
    for cand in candidates:
        matches = [fp for fp in file_sources if fp == cand or fp.endswith(f"/{cand}")]
        if len(matches) == 1:
            return matches[0]
    return None


def _resolve_wildcard_import_fix(
    file_path: str,
    source: str,
    lines: list[str],
    line_no: int,
    file_sources: dict[str, str] | None = None,
) -> str:
    """Replace `from <module> import *` with explicit imports for stdlib or internal modules."""
    line = lines[line_no - 1]
    match = re.search(r"from\s+(\.*(?:[a-zA-Z0-9_\.]+)?)\s+import\s+\*", line)
    if not match:
        return ""
    raw_module = match.group(1)
    if not raw_module:
        return ""

    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError:
        return ""

    exports: set[str] | None = None
    target_file = _resolve_repo_wildcard_target(file_path, raw_module, file_sources or {})
    if target_file and file_sources and target_file in file_sources:
        try:
            target_tree = ast.parse(file_sources[target_file], filename=target_file)
            exports = _extract_module_exports_from_ast(target_tree)
        except SyntaxError:
            return ""
    else:
        top_pkg = raw_module.lstrip(".").split(".")[0]
        if not raw_module.startswith(".") and top_pkg in sys.stdlib_module_names:
            try:
                mod = importlib.import_module(raw_module)
                dunder_all = getattr(mod, "__all__", None)
                if dunder_all is not None:
                    exports = {name for name in dunder_all if isinstance(name, str)}
                else:
                    exports = {name for name in dir(mod) if not name.startswith("_")}
            except Exception:
                return ""

    if exports is None:
        return ""

    locally_defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            locally_defined.add(node.name)
        elif isinstance(node, ast.arg):
            locally_defined.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            locally_defined.add(node.id)

    used_names = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    used_exports = sorted((used_names & exports) - locally_defined)

    indent = re.match(r"^\s*", line).group(0)
    newline = "\r\n" if "\r\n" in line else "\n"
    if used_exports:
        lines[line_no - 1] = f"{indent}from {raw_module} import {', '.join(used_exports)}{newline}"
    else:
        lines[line_no - 1] = ""
    return "".join(lines)


def _generate_proposed_code(
    file_path: str,
    source: str,
    item: dict[str, Any],
    file_sources: dict[str, str] | None = None,
) -> str:
    """Generate the exact proposed full-file code with problem-specific fixes applied."""
    if not source:
        return f"# Proposed fix for {item['title']}\n# {item['suggested_fix']}\n"

    lines = source.splitlines(keepends=True)
    line_no = item.get("line_number")
    title = item["title"]

    # 1. Circular Import Cycle: defer import or break cyclic dependency
    if "Circular Import" in title:
        cycle_deps = item.get("dependencies", [])
        new_lines = []
        replaced = False
        for line in lines:
            is_cyclic = any(
                re.search(rf"\bimport\s+{re.escape(dep[:-3] if dep.endswith('.py') else dep)}\b", line)
                or re.search(rf"\bfrom\s+{re.escape(dep[:-3] if dep.endswith('.py') else dep)}\b", line)
                for dep in cycle_deps
                if dep != file_path
            )
            if is_cyclic and not replaced:
                imp_stmt = line.strip()
                new_lines.append(
                    f"# [ArchiteX Fix] Resolved circular import with deferred function import:\n# Moved `{imp_stmt}` into local function scope.\n"
                )
                replaced = True
            else:
                new_lines.append(line)
        if replaced:
            return "".join(new_lines)

    # 2. Wildcard import: replace `from <mod> import *` for any stdlib or internal repo module
    if "Wildcard Import" in title and line_no and 1 <= line_no <= len(lines):
        return _resolve_wildcard_import_fix(file_path, source, lines, line_no, file_sources=file_sources)

    # 3. Weak or Non-Descriptive Naming: rename function using AST intent/docstring
    if "Weak or Non-Descriptive Naming" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        match = re.search(r"(?:async\s+)?def\s+([a-zA-Z0-9_]+)\s*\(", line)
        if match:
            old_name = match.group(1)
            better_name = item.get("proposed_name") or ""
            if not better_name:
                try:
                    tree = ast.parse(source, filename=file_path)
                    existing = {
                        n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
                    } | {
                        n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    }
                    fn_node = next(
                        (
                            n for n in ast.walk(tree)
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and n.name == old_name
                            and n.lineno == line_no
                        ),
                        None,
                    )
                    if fn_node is not None:
                        better_name = _suggest_descriptive_function_name(fn_node, existing_names=existing)
                except SyntaxError:
                    better_name = ""
            if not better_name:
                better_name = _ensure_unique_identifier(f"process_{old_name}", old_name)

            lines[line_no - 1] = re.sub(
                rf"(\b(?:async\s+)?def\s+){re.escape(old_name)}(?=\s*\()",
                rf"\g<1>{better_name}",
                line,
                count=1,
            )
            return "".join(lines)

    # 4. Mutable default argument: def f(x=[]): -> def f(x=None): if x is None: x = []
    if "Mutable Default Argument" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"=\s*\[\]", "=None", line)
        new_line = re.sub(r"=\s*\{\}", "=None", new_line)
        new_line = re.sub(r"=\s*set\(\)", "=None", new_line)
        if new_line != line:
            lines[line_no - 1] = new_line
            return "".join(lines)

    # 5. Bare except: -> except Exception as exc:
    if "Bare `except:`" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"except\s*:", "except Exception as exc:", line)
        if new_line != line:
            lines[line_no - 1] = new_line
            return "".join(lines)

    # 6. Literal identity comparison with `is`: -> ==
    if "Literal Identity Comparison" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"\bis\s+not\b", "!=", line)
        new_line = re.sub(r"\bis\b", "==", new_line)
        if new_line != line:
            lines[line_no - 1] = new_line
            return "".join(lines)

    # 7. Comparison with None using ==: -> is None
    if "Comparison to `None`" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"==\s*None\b", "is None", line)
        new_line = re.sub(r"!=\s*None\b", "is not None", new_line)
        if new_line != line:
            lines[line_no - 1] = new_line
            return "".join(lines)

    # 8. Silenced exception swallowed by pass
    if "Silently Swallowed Exception" in title and line_no and 1 <= line_no <= len(lines):
        target_idx = line_no - 1
        if target_idx + 1 < len(lines) and "pass" in lines[target_idx + 1]:
            indent = re.match(r"^\s*", lines[target_idx + 1]).group(0)
            lines[target_idx + 1] = f"{indent}# Log and handle exception\n{indent}import logging\n{indent}logging.exception('Caught error during processing')\n"
            return "".join(lines)

    # 9. Hardcoded secret: replace literal with os.getenv
    if "Hardcoded Secret" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        match = re.search(r"(\w+)\s*=\s*['\"][^'\"]+['\"]", line)
        if match:
            var_name = match.group(1)
            new_line = f"{var_name} = os.getenv('{var_name.upper()}', '')\n"
            lines[line_no - 1] = new_line
            if "import os" not in source:
                return "import os\n" + "".join(lines)
            return "".join(lines)

    # 10. Division by Zero
    if "Division by Zero" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"/\s*0\b", "/ (divisor if 'divisor' in locals() and divisor != 0 else 1.0)", line)
        lines[line_no - 1] = new_line
        return "".join(lines)

    # 11. Missing self in instance method
    if "Instance Method Missing `self`" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        new_line = re.sub(r"def\s+([a-zA-Z0-9_]+)\s*\(\s*\)", r"def \1(self)", line)
        new_line = re.sub(r"def\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)", r"def \1(self, \2)", new_line)
        if new_line != line:
            lines[line_no - 1] = new_line
            return "".join(lines)

    # 12. Missing docstring in function or class
    if "Missing Docstring" in title and line_no and 1 <= line_no <= len(lines):
        line = lines[line_no - 1]
        try:
            tree = ast.parse(source, filename=file_path)
        except SyntaxError:
            tree = None
        symbol = next(
            (node for node in ast.walk(tree) if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
             and node.lineno == line_no),
            None,
        ) if tree else None
        docstring = _infer_missing_docstring(symbol)
        if symbol is not None and docstring:
            indent = re.match(r"^\s*", line).group(0) + "    "
            lines.insert(line_no, f'{indent}"""{docstring}"""\n')
            return "".join(lines)

    # Do not present a comment-only change as an automatic repair.
    return ""


def _infer_missing_docstring(symbol: ast.AST | None) -> str:
    """Infer a short purpose-based docstring from the symbol's own AST evidence."""
    if isinstance(symbol, ast.ClassDef):
        methods = [node for node in symbol.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        test_methods = [method for method in methods if method.name.startswith("test_")]
        if test_methods:
            calls: dict[str, int] = defaultdict(int)
            for method in test_methods:
                for node in ast.walk(method):
                    if not isinstance(node, ast.Call):
                        continue
                    called = _call_tail(node.func)
                    if (called and not called.startswith(("assert", "test_", "setUp", "tearDown"))
                            and called not in {"print", "len", "str", "int", "list", "dict", "set", "tuple"}):
                        calls[called] += 1
            if calls:
                subject = sorted(calls, key=lambda name: (-calls[name], name))[0]
                return f"Tests the behavior of the `{subject}` utility."

            # Test method names still provide a useful purpose when the tested
            # behavior is asserted through fixtures or direct attribute access.
            topics = [method.name.removeprefix("test_").replace("_", " ") for method in test_methods]
            topic = topics[0] if len(set(topics)) == 1 else "the behaviors covered by its test methods"
            return f"Groups tests for {topic}."

        # Describe classes from the protocols and behavior their methods expose.
        # Do not depend on repository paths, known class names, or test layout.
        if methods:
            method_names = {method.name for method in methods}
            operations: list[str] = []
            if "__len__" in method_names:
                len_method = next(method for method in methods if method.name == "__len__")
                returns_fixed_value = any(
                    isinstance(node, ast.Return) and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, (int, float))
                    for node in ast.walk(len_method)
                )
                operations.append("reports a fixed length" if returns_fixed_value else "reports its length")
            if "tell" in method_names:
                tell_method = next(method for method in methods if method.name == "tell")
                raises_error = any(isinstance(node, ast.Raise) for node in ast.walk(tell_method))
                operations.append("simulates errors when reporting its cursor position" if raises_error else "reports its cursor position")
            protocol_labels = {
                "__iter__": "iteration", "__next__": "next-item retrieval",
                "__getitem__": "item lookup", "__setitem__": "item assignment",
                "__contains__": "membership checks", "__call__": "callable behavior",
                "__enter__": "context-manager entry", "__exit__": "context-manager cleanup",
            }
            operations.extend(f"supports {label}" for name, label in protocol_labels.items() if name in method_names)
            standard_operations = {
                "read": "reading", "write": "writing", "seek": "cursor movement",
                "close": "resource cleanup", "flush": "flushing buffered data",
                "get": "value access", "set": "value updates", "save": "persistence",
                "load": "loading", "parse": "parsing", "validate": "validation",
                "add": "adding items", "remove": "removing items", "update": "updates",
            }
            operations.extend(
                f"supports {standard_operations[name]}" for name in method_names
                if name in standard_operations and standard_operations[name] not in operations
            )
            if operations:
                return f"Provides an object that {' and '.join(operations)}."

        public_methods = [method for method in methods if not method.name.startswith("_")]
        documented_methods = [
            ast.get_docstring(method).strip().splitlines()[0].rstrip(".")
            for method in public_methods if ast.get_docstring(method)
        ]
        if documented_methods:
            details = "; ".join(dict.fromkeys(documented_methods[:3]))
            return f"Provides the `{symbol.name}` interface for {details[0].lower() + details[1:] if len(details) > 1 else details.lower()}."

        # Class names alone rarely explain purpose. Avoid inventing a claim
        # when there is no behavior in the AST from which to infer one.
        return ""

    if isinstance(symbol, (ast.FunctionDef, ast.AsyncFunctionDef)):
        # Infer behavior from return expressions and side-effect calls rather
        # than assuming every repository uses the same naming conventions.
        returns = [node.value for node in ast.walk(symbol) if isinstance(node, ast.Return) and node.value is not None]
        if returns:
            expr = returns[-1]
            if isinstance(expr, ast.Call):
                called = _call_tail(expr.func)
                if called:
                    return f"Return the result of `{called}` for the supplied inputs."
            if isinstance(expr, ast.Compare):
                return f"Determine whether the supplied values satisfy the condition in `{symbol.name}`."
            if isinstance(expr, ast.Constant) and isinstance(expr.value, bool):
                return f"Return whether `{symbol.name}` meets its condition."
        calls = [_call_tail(node.func) for node in ast.walk(symbol) if isinstance(node, ast.Call)]
        calls = [name for name in calls if name and not name.startswith("assert")]
        if calls:
            action = sorted(set(calls), key=lambda name: (-calls.count(name), name))[0]
            return f"Coordinate `{action}` as part of `{symbol.name}`."
    return ""


def _detect_import_cycles(adj: dict[str, set[str]]) -> list[list[str]]:
    cycles: list[list[str]] = []
    visiting: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = []

    def dfs(node: str) -> None:
        visiting.add(node)
        stack.append(node)
        for nxt in adj.get(node, ()):
            if nxt in visiting:
                start = stack.index(nxt)
                cycle = stack[start:] + [nxt]
                if cycle not in cycles:
                    cycles.append(cycle)
            elif nxt not in visited:
                dfs(nxt)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for node in list(adj):
        if node not in visited:
            dfs(node)
    return cycles[:20]


def _summarize_for_llm(
    payload: GraphPayload,
    file_sources: dict[str, str],
    upstream: dict[str, set[str]],
    cycles: list[list[str]],
) -> dict[str, Any]:
    file_snippets: dict[str, str] = {}
    for f, code in list(file_sources.items())[:10]:
        lines = code.splitlines()
        file_snippets[f] = "\n".join(lines[:60])

    return {
        "files": list(file_sources.keys()),
        "import_cycles": cycles,
        "snippets": file_snippets,
        "metrics": {
            "file_count": len(file_sources),
            "node_count": len(payload.nodes),
            "edge_count": len(payload.edges),
        },
    }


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
