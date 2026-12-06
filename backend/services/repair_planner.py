import ast
import json
import logging
import os
import py_compile
import re
import subprocess
import sys
import textwrap
from collections import defaultdict, deque
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from services.llm_router import (
    TaskType,
    get_ollama_model,
    is_ollama_configured,
    route_and_generate,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Pydantic Schemas
# =====================================================================


class RepairActionType(str, Enum):
    CONTRACT_VERIFICATION = "CONTRACT_VERIFICATION"
    CORE_REMEDIATION = "CORE_REMEDIATION"
    CALLER_MIGRATION = "CALLER_MIGRATION"
    TEST_VALIDATION = "TEST_VALIDATION"


class RepairStep(BaseModel):
    order: int
    file_path: str
    phase_name: str
    action_type: RepairActionType
    action_title: str
    description: str
    proposed_code: str = ""
    diff_summary: str = ""
    reasoning: str
    potential_risks: str
    status: str = "pending"  # "pending", "applied", "verified"


class DownstreamImpact(BaseModel):
    file_path: str
    depth: int
    relationship: str
    symbols_used: list[str] = Field(default_factory=list)
    risk_level: str  # "High", "Medium", "Low"


class GuidedRepairPlan(BaseModel):
    finding_id: str
    target_file: str
    severity: str
    issue_title: str
    root_cause: str
    knowledge_graph_path: list[str] = Field(default_factory=list)
    blast_radius: str
    downstream_impacts: list[DownstreamImpact] = Field(default_factory=list)
    ordered_steps: list[RepairStep] = Field(default_factory=list)
    architectural_reasoning: str
    potential_risks: list[str] = Field(default_factory=list)
    test_validation_command: str


class TestValidationRequest(BaseModel):
    files_to_validate: list[str] = Field(default_factory=list)
    workspace_root: Optional[str] = None
    code_overrides: dict[str, str] = Field(default_factory=dict)
    run_pytest: bool = True


class TestValidationResult(BaseModel):
    passed: bool
    syntax_passed: bool
    tests_passed: bool
    total_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    output_log: str
    details: list[dict[str, Any]] = Field(default_factory=list)


class GuidedInstructionStep(BaseModel):
    phase: str = ""
    title: str
    instruction: str
    reason: str = ""
    risk: str = ""


class AIRepairFixRequest(BaseModel):
    file_path: str = Field(..., min_length=1)
    issue_title: str = Field(..., min_length=1)
    issue_description: str = ""
    root_cause: str = ""
    suggested_fix: str = ""
    line_number: Optional[int] = None
    source_code: str = Field(..., min_length=1)
    downstream_files: list[str] = Field(default_factory=list)
    instruction_mode: bool = False


class AIRepairFixResponse(BaseModel):
    success: bool
    proposed_code: str = ""
    updated_snippet: str = ""
    target_line_range: str = ""
    explanation: str = ""
    instructions: list[GuidedInstructionStep] = Field(default_factory=list)
    model_used: str = ""
    fallback_used: bool = False
    error: Optional[str] = None


# =====================================================================
# Knowledge Graph Analysis & Impact Engine
# =====================================================================


def analyze_downstream_impact(
    target_file: str,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    file_sources: dict[str, str],
) -> tuple[list[str], list[DownstreamImpact]]:
    """
    Traverses the knowledge graph starting from target_file to identify direct and
    transitive downstream dependent components, impacted symbols, and call paths.
    """
    clean_target = target_file.replace("file:", "")

    # Build adjacency: A -> B (A is imported by B => B depends on A)
    # Edge with kind 'import': source = importer, target = imported
    downstream_adj = defaultdict(set)
    path_by_node_id = {}
    for n in nodes:
        data = n.get("data") or {}
        p = data.get("path") or data.get("label") or n.get("id")
        path_by_node_id[n["id"]] = p

    for e in edges:
        kind = (e.get("data") or {}).get("kind") or e.get("label") or ""
        src = e.get("source")
        dst = e.get("target")
        if kind == "import" and src and dst:
            importer = path_by_node_id.get(src, src)
            imported = path_by_node_id.get(dst, dst)
            if importer and imported and importer != imported:
                downstream_adj[imported].add(importer)

    # Breadth-first search for all downstream dependents
    visited = set()
    queue = deque([(clean_target, 1)])
    impacts: list[DownstreamImpact] = []
    longest_path = [clean_target]

    while queue:
        curr, depth = queue.popleft()
        for dep in sorted(list(downstream_adj.get(curr, set()))):
            if dep not in visited and dep != clean_target:
                visited.add(dep)
                queue.append((dep, depth + 1))

                # Identify symbols used by dep from clean_target
                symbols = _find_imported_symbols(file_sources.get(dep, ""), clean_target)

                risk = "High" if depth == 1 else ("Medium" if depth == 2 else "Low")
                rel = "Direct Consumer (imports target)" if depth == 1 else f"Transitive Consumer (depth {depth})"

                impacts.append(
                    DownstreamImpact(
                        file_path=dep,
                        depth=depth,
                        relationship=rel,
                        symbols_used=symbols,
                        risk_level=risk,
                    )
                )

                if depth + 1 > len(longest_path):
                    longest_path.append(dep)

    return longest_path, impacts


def _find_imported_symbols(caller_source: str, target_file: str) -> list[str]:
    """Inspects AST of caller source to extract symbols imported from target file."""
    if not caller_source:
        return []
    base_name = Path(target_file).stem
    symbols = []
    try:
        tree = ast.parse(caller_source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module and (node.module == base_name or node.module.endswith(f".{base_name}")):
                    for alias in node.names:
                        symbols.append(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == base_name:
                        symbols.append(alias.asname or alias.name)
    except Exception:
        pass
    return symbols[:5]


# =====================================================================
# Guided Repair Plan Generator
# =====================================================================


def _inspect_issue_symbol_context(source: str, line_number: Optional[int]) -> dict[str, str]:
    """Extract enclosing class/function signature, local variables, and span around line_number."""
    ctx = {
        "scope_name": "module scope",
        "signature": "",
        "line_span": f"Line {line_number}" if line_number else "module scope",
        "local_symbols": "",
    }
    if not source.strip():
        return ctx

    lines = source.splitlines()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ctx

    target_node: ast.AST | None = None
    parent_class = ""
    for stmt in tree.body:
        stmt_end = getattr(stmt, "end_lineno", stmt.lineno)
        if line_number is not None and stmt.lineno <= line_number <= stmt_end:
            if isinstance(stmt, ast.ClassDef):
                parent_class = stmt.name
                for sub in stmt.body:
                    sub_end = getattr(sub, "end_lineno", sub.lineno)
                    if sub.lineno <= line_number <= sub_end and isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        target_node = sub
                        break
                if target_node is None:
                    target_node = stmt
            else:
                target_node = stmt
            break

    if isinstance(target_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = [a.arg for a in target_node.args.posonlyargs + target_node.args.args]
        if target_node.args.vararg:
            args.append(f"*{target_node.args.vararg.arg}")
        args.extend(a.arg for a in target_node.args.kwonlyargs)
        if target_node.args.kwarg:
            args.append(f"**{target_node.args.kwarg.arg}")
        qual = f"{parent_class}.{target_node.name}" if parent_class else target_node.name
        fn_end = getattr(target_node, "end_lineno", target_node.lineno)
        ctx["scope_name"] = f"`{qual}`"
        ctx["signature"] = f"{qual}({', '.join(args[:8])})"
        ctx["line_span"] = f"Lines {target_node.lineno}-{fn_end}"
    elif isinstance(target_node, ast.ClassDef):
        cls_end = getattr(target_node, "end_lineno", target_node.lineno)
        ctx["scope_name"] = f"class `{target_node.name}`"
        ctx["signature"] = f"class {target_node.name}"
        ctx["line_span"] = f"Lines {target_node.lineno}-{cls_end}"

    if line_number is not None and lines:
        w_start = max(0, line_number - 5)
        w_end = min(len(lines), line_number + 6)
        snippet = textwrap.dedent("\n".join(lines[w_start:w_end]))
        try:
            sub_tree = ast.parse(snippet)
            names = []
            for n in ast.walk(sub_tree):
                if isinstance(n, ast.Name) and n.id not in names and n.id not in {"True", "False", "None"}:
                    names.append(n.id)
                elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                    expr = f"{n.value.id}.{n.attr}"
                    if expr not in names:
                        names.append(expr)
            if names:
                ctx["local_symbols"] = ", ".join(f"`{x}`" for x in names[:7])
        except SyntaxError:
            pass
    return ctx


def _build_category_remediation_steps(
    target_file: str,
    title: str,
    category: str,
    line_num: Optional[int],
    suggested_fix: str,
    root_cause: str,
    code_evidence: str,
    ctx: dict[str, str],
    downstream_impacts: list[DownstreamImpact],
) -> list[RepairStep]:
    """Generate rich, category-specific, actionable step-by-step instructions."""
    cat = (category or "").lower()
    scope = ctx["scope_name"]
    sig = f"`{ctx['signature']}`" if ctx["signature"] else scope
    loc = f"Line {line_num}" if line_num else ctx["line_span"]
    syms = ctx["local_symbols"]
    sym_clause = f" Variables/calls active near {loc}: {syms}." if syms else ""
    evidence_clause = f" Flagged pattern: `{code_evidence.strip()[:120]}`." if code_evidence.strip() else ""

    if "duplicat" in cat:
        step2_desc = (
            f"1. Open `{target_file}` around {loc} inside {scope} ({ctx['line_span']}) and trace which values enter vs. leave the duplicated block.{sym_clause}\n"
            f"2. Extract the shared behavior into one single-purpose helper function taking only those inputs and returning the computed result (keep helpers pure unless shared state mutation is required).\n"
            f"3. Replace this block in `{target_file}` and every duplicate copy mentioned in the issue description with a call to the shared helper, keeping exception handling and return types identical."
        )
        step2_title = f"Extract shared helper and update call sites in `{target_file}`"
        step2_reason = "Centralizing duplicated behavior removes multi-file bug-fix drift so future patches apply in one place."
        step2_risk = "Capturing hidden local variables or altering subtle falsy/None edge behavior between copies can break one caller."
    elif "security" in cat:
        is_taint_dependent = title.lower().startswith("potential ")
        assessability = (
            "First trace each interpolated value back to its source. If every value is a fixed constant or validated internal value, document that evidence and do not treat this as a confirmed vulnerability. "
            if is_taint_dependent else "Confirm the reported sink and check whether the input is attacker-controlled. "
        )
        step2_desc = (
            f"1. Inspect the reported security-sensitive code at {loc} inside {scope}.{evidence_clause}{sym_clause}\n"
            f"2. {assessability} Follow the value into the sink and identify the trust boundary before changing code.\n"
            f"3. If the unsafe flow is confirmed, apply this targeted change: {suggested_fix} Keep untrusted values out of shell command strings, raw SQL, and dynamic code execution.\n"
            f"4. Add a regression test with a hostile input and a normal input; assert the hostile value is treated as data and the normal behavior remains unchanged."
        )
        step2_title = f"Eliminate security vulnerability at {loc} in `{target_file}`"
        step2_reason = f"Resolves the root cause directly at the trust boundary ({root_cause or title})."
        step2_risk = "Overly permissive fallback values or catching validation errors silently can leave the vulnerability reachable."
    elif "runtime" in cat:
        step2_desc = (
            f"1. Trace every execution path reaching {loc} in {scope} ({ctx['line_span']}).{evidence_clause}{sym_clause}\n"
            f"2. Add defensive precondition checks or resource management: {suggested_fix} Handle boundary values (`None`, `0`, empty collections, closed handles) explicitly before the risky operation runs.\n"
            f"3. Verify whether {sig} should raise a domain-specific exception or return a documented sentinel so callers never receive unexpected silent failures."
        )
        step2_title = f"Guard failure paths at {loc} in `{target_file}`"
        step2_reason = "Explicit guards and scoped cleanup prevent unhandled crashes and leaked descriptors under production edge inputs."
        step2_risk = "Swallowing errors with a broad `except Exception` masks real bugs and misleads upstream callers."
    elif "logic" in cat:
        step2_desc = (
            f"1. Review the control flow and state transitions at {loc} inside {scope}.{evidence_clause}{sym_clause}\n"
            f"2. Correct the defective condition or iteration pattern: {suggested_fix} Ensure comparisons (`is` vs `==`, truthiness), loop bounds, and variable scopes match the intended invariant.\n"
            f"3. Walk through boundary cases (`None`, `False`, `0`, `[]`, tie/equal inputs) to confirm both branches behave consistently with {sig}."
        )
        step2_title = f"Correct logical defect at {loc} in `{target_file}`"
        step2_reason = f"Addresses the underlying behavioral bug ({root_cause or title}) without changing the external contract."
        step2_risk = "Changing boolean precedence or iterator copies can invert an adjacent branch if callers depend on edge ordering."
    elif "complex" in cat or "architecture" in cat:
        step2_desc = (
            f"1. Break {scope} ({ctx['line_span']}) into cohesive logical phases (validation/setup, core transformation, I/O or formatting).{sym_clause}\n"
            f"2. Move distinct sub-steps into focused private helpers or separate cohesive modules so {sig} acts as a readable orchestrator; apply early returns to flatten nested branches.\n"
            f"3. If breaking circular imports, place shared data structures/protocols in a leaf types module imported one-way by both sides."
        )
        step2_title = f"Decompose {scope} into focused units in `{target_file}`"
        step2_reason = "Smaller, single-responsibility functions reduce cognitive load and prevent side effects from tangling across phases."
        step2_risk = "Moving helpers carelessly can introduce circular module imports or break patch targets in existing unit tests."
    else:
        step2_desc = (
            f"1. Inspect {loc} inside {scope} ({ctx['line_span']}).{evidence_clause}{sym_clause}\n"
            f"2. Apply the targeted refactoring: {suggested_fix}\n"
            f"3. Confirm `{root_cause or title}` is eliminated while preserving {sig}'s inputs, return values, and exceptions."
        )
        step2_title = f"Apply targeted fix at {loc} in `{target_file}`"
        step2_reason = f"Resolves the root cause directly in `{target_file}` while preserving public interfaces."
        step2_risk = "Renaming exported symbols or changing defaults without updating call sites breaks callers."

    downstream_note = (
        f"Check dependent files importing `{target_file}`: " + ", ".join(
            f"`{d.file_path}`" + (f" (imports {', '.join(d.symbols_used)})" if d.symbols_used else "")
            for d in downstream_impacts[:4]
        )
        if downstream_impacts
        else f"No internal downstream modules import `{target_file}`, so behavioral changes stay localized."
    )

    step1 = RepairStep(
        order=1,
        file_path=target_file,
        phase_name="Prepare & Lock Contracts",
        action_type=RepairActionType.CONTRACT_VERIFICATION,
        action_title=f"Lock signature & callers around {scope} in `{target_file}`",
        description=(
            f"1. Locate {scope} ({ctx['line_span']}) — signature {sig}.\n"
            f"2. Record every parameter default, side effect, exception, and return shape relied upon by callers.\n"
            f"3. {downstream_note}"
            + ("\n4. For this potential security finding, trace the reported value from its source to the sink. If it is constant or validated before use, record that evidence and reassess whether a fix is needed." if category.lower() == "security" and title.lower().startswith("potential ") else "")
        ),
        proposed_code="",
        diff_summary=f"Contract audit for {sig} in {target_file}",
        reasoning="Locking parameter and return contracts first ensures your refactor never breaks external callers or tests.",
        potential_risks="Altering parameter names, order, or return types silently breaks downstream call sites with TypeError/AttributeError.",
        status="pending",
    )

    step2 = RepairStep(
        order=2,
        file_path=target_file,
        phase_name="Implement Core Fix",
        action_type=RepairActionType.CORE_REMEDIATION,
        action_title=step2_title,
        description=step2_desc,
        proposed_code="",
        diff_summary=f"Fixes {title} in {target_file}",
        reasoning=step2_reason,
        potential_risks=step2_risk,
        status="pending",
    )

    steps: list[RepairStep] = [step1, step2]
    order = 3
    for impact in downstream_impacts[:4]:
        sym_str = ", ".join(f"`{s}`" for s in impact.symbols_used) if impact.symbols_used else "module attributes"
        steps.append(
            RepairStep(
                order=order,
                file_path=impact.file_path,
                phase_name=f"Verify Caller: {Path(impact.file_path).name}",
                action_type=RepairActionType.CALLER_MIGRATION,
                action_title=f"Audit `{impact.file_path}` usage of {sym_str}",
                description=(
                    f"1. Search `{impact.file_path}` for imports/calls referencing {sym_str} from `{target_file}`.\n"
                    f"2. Confirm every call site passes valid arguments matching {sig} and handles any updated exceptions or edge return values.\n"
                    f"3. Update any stale helper imports or mock patch paths if internal helpers were extracted or renamed."
                ),
                proposed_code="",
                diff_summary=f"Verify caller compatibility in {impact.file_path}",
                reasoning=f"`{impact.file_path}` ({impact.relationship}) depends directly on `{target_file}`.",
                potential_risks=f"Stale call assumptions or mocked helper paths in `{impact.file_path}` cause delayed runtime failures.",
                status="pending",
            )
        )
        order += 1

    affected_all = [target_file] + [d.file_path for d in downstream_impacts[:3]]
    steps.append(
        RepairStep(
            order=order,
            file_path=target_file,
            phase_name="Verify & Test",
            action_type=RepairActionType.TEST_VALIDATION,
            action_title=f"Compile-check and run regression tests for `{target_file}`",
            description=(
                f"1. Run `python3 -m py_compile {target_file}` to confirm valid syntax across modified scopes.\n"
                f"2. Execute targeted unit/integration tests covering {scope} (normal inputs, edge cases like `None`/`0`/empty, and error paths).\n"
                f"3. Smoke-test affected modules ({', '.join(f'`{f}`' for f in affected_all)}) end-to-end before marking the issue resolved."
            ),
            proposed_code="",
            diff_summary="Compile and test verification",
            reasoning="Behavioral verification catches edge-case regressions across all impacted callers before committing.",
            potential_risks="Passing happy-path checks while missing boundary inputs or mocked caller tests leaves subtle regressions behind.",
            status="pending",
        )
    )
    return steps


def generate_guided_repair_plan(
    finding: dict[str, Any],
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    file_sources: dict[str, str],
    proposed_code: str = "",
) -> GuidedRepairPlan:
    """
    Generates a structured, step-by-step repair plan specifying exact contracts,
    actionable implementation steps, downstream caller checks, and verification.
    """
    target_file = finding.get("file_name", "main.py").replace("file:", "")
    title = finding.get("title", "Detected Issue")
    category = str(finding.get("category", "Code Quality"))
    severity = str(finding.get("severity", "Medium"))
    root_cause = finding.get("root_cause") or finding.get("description", "")
    suggested_fix = finding.get("suggested_fix") or "Remediate detected defect"
    code_evidence = finding.get("code_evidence") or ""
    line_num = finding.get("line_number")
    source = file_sources.get(target_file, "")

    # 1. Trace knowledge graph downstream impact
    kg_path, downstream_impacts = analyze_downstream_impact(target_file, nodes, edges, file_sources)

    blast_radius = (
        f"High risk: Affects {len(downstream_impacts)} downstream dependent files ({', '.join([d.file_path for d in downstream_impacts[:2]])})"
        if len(downstream_impacts) > 1
        else (f"Moderate risk: Affects `{downstream_impacts[0].file_path}`" if downstream_impacts else "Isolated to target file: No downstream consumers")
    )

    ctx = _inspect_issue_symbol_context(source, line_num)
    steps = _build_category_remediation_steps(
        target_file=target_file,
        title=title,
        category=category,
        line_num=line_num,
        suggested_fix=suggested_fix,
        root_cause=root_cause,
        code_evidence=code_evidence,
        ctx=ctx,
        downstream_impacts=downstream_impacts,
    )

    arch_reasoning = (
        f"This repair plan follows dependency-safe ordering: first lock `{ctx['signature'] or target_file}` contracts, "
        f"then eliminate the root cause ({root_cause[:110]}), audit downstream consumers "
        f"({', '.join([d.file_path for d in downstream_impacts[:3]]) or 'None'}), and verify edge behavior with tests."
    )

    risks = [
        f"Signature or return-type mismatch breaking callers importing `{target_file}`.",
        "Edge-case divergence (`None`, empty values, or error exceptions) between old and refactored paths.",
        "Leaving unused imports, shadowed variables, or stale mock targets behind.",
    ]

    return GuidedRepairPlan(
        finding_id=finding.get("id", "bug-1"),
        target_file=target_file,
        severity=severity,
        issue_title=title,
        root_cause=root_cause,
        knowledge_graph_path=kg_path,
        blast_radius=blast_radius,
        downstream_impacts=downstream_impacts,
        ordered_steps=steps,
        architectural_reasoning=arch_reasoning,
        potential_risks=risks,
        test_validation_command=f"pytest -v",
    )


# =====================================================================
# Automated Test Validation Engine
# =====================================================================


def validate_repair_with_tests(
    req: TestValidationRequest,
) -> TestValidationResult:
    """
    Validates code changes across all specified files using Python AST compilation,
    py_compile byte-compilation, and executing existing unit tests or pytest.
    """
    output_lines: list[str] = []
    details: list[dict[str, Any]] = []
    syntax_passed = True
    tests_passed = True
    total_tests = 0
    passed_tests = 0
    failed_tests = 0

    output_lines.append("=" * 60)
    output_lines.append("🚀 ArchiteX Automated Test Validation Engine (Module 5)")
    output_lines.append("=" * 60)

    # 1. In-memory / Code Override Syntax & AST Validation
    for fpath, code in req.code_overrides.items():
        try:
            ast.parse(code, filename=fpath)
            output_lines.append(f"✅ AST Syntax Valid: {fpath}")
            details.append({"file": fpath, "check": "AST Parse", "status": "PASSED"})
        except SyntaxError as e:
            syntax_passed = False
            output_lines.append(f"❌ SyntaxError in {fpath} (Line {e.lineno}): {e.msg}")
            details.append({"file": fpath, "check": "AST Parse", "status": "FAILED", "error": f"{e.msg} at line {e.lineno}"})

    # 2. Disk / Workspace File Validation
    for fpath in req.files_to_validate:
        full_path = fpath
        if req.workspace_root and not os.path.isabs(fpath):
            full_path = os.path.join(req.workspace_root, fpath)

        if os.path.exists(full_path):
            try:
                py_compile.compile(full_path, doraise=True)
                output_lines.append(f"✅ Byte-Compile Passed: {fpath}")
                details.append({"file": fpath, "check": "py_compile", "status": "PASSED"})
            except py_compile.PyCompileError as e:
                syntax_passed = False
                output_lines.append(f"❌ Compilation Failed in {fpath}: {e.msg}")
                details.append({"file": fpath, "check": "py_compile", "status": "FAILED", "error": str(e.msg)})
        else:
            # If file not on disk (e.g. zip upload before saving), perform AST parse if in overrides
            if fpath not in req.code_overrides:
                output_lines.append(f"ℹ️ File boundary check passed (Virtual Sandbox): {fpath}")
                details.append({"file": fpath, "check": "Sandbox Boundary", "status": "PASSED"})

    # 3. Unit Test Execution (pytest / unittest)
    output_lines.append("-" * 60)
    output_lines.append("🧪 Running Regression Test Suite...")

    test_executed = False
    if req.workspace_root and os.path.exists(req.workspace_root):
        test_dir = os.path.join(req.workspace_root, "tests")
        has_tests = os.path.exists(test_dir) or any(
            f.startswith("test_") or f.endswith("_test.py")
            for root, _, files in os.walk(req.workspace_root)
            for f in files
        )

        if has_tests and req.run_pytest:
            test_executed = True
            try:
                # Let pytest honor the repository's own testpaths configuration.
                # Passing "." explicitly bypasses testpaths and can collect
                # application source modules (for example src/<package>/__version__.py)
                # as tests, producing import-file-mismatch errors unrelated to the fix.
                cmd = [sys.executable, "-m", "pytest", "-v"]
                affected_test_files = [
                    path
                    for path in req.files_to_validate
                    if Path(path).name.startswith("test_") or Path(path).name.endswith("_test.py")
                ]
                if affected_test_files:
                    # When a test module itself changed, run that module first.
                    # This avoids blocking a focused documentation fix on the
                    # entire repository suite (which may include slow/network tests).
                    cmd.extend(affected_test_files)
                test_env = os.environ.copy()
                source_root = os.path.join(req.workspace_root, "src")
                if os.path.isdir(source_root):
                    existing_pythonpath = test_env.get("PYTHONPATH", "")
                    test_env["PYTHONPATH"] = os.pathsep.join(
                        part for part in (source_root, existing_pythonpath) if part
                    )
                proc = subprocess.run(
                    cmd,
                    cwd=req.workspace_root,
                    env=test_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                output_lines.append(proc.stdout or proc.stderr)
                if proc.returncode == 0:
                    output_lines.append("🎉 All pytest suite tests PASSED!")
                    tests_passed = True
                else:
                    output_lines.append(f"⚠️ Test suite returned exit code {proc.returncode}")
                    tests_passed = False
            except Exception as exc:
                output_lines.append(f"⚠️ Pytest execution error: {exc}")
                tests_passed = False

    if not test_executed:
        # Syntax checks are not a substitute for executing a real test suite.
        tests_passed = False
        output_lines.append("⚠️ No runnable pytest suite was found; behavioral validation was not performed.")

    all_passed = syntax_passed and tests_passed

    output_lines.append("=" * 60)
    output_lines.append(f"🏁 Final Validation Verdict: {'PASSED (Zero Regressions)' if all_passed else 'FAILED (Review errors above)'}")
    output_lines.append("=" * 60)

    return TestValidationResult(
        passed=all_passed,
        syntax_passed=syntax_passed,
        tests_passed=tests_passed,
        total_tests=total_tests,
        passed_tests=passed_tests,
        failed_tests=failed_tests,
        output_log="\n".join(output_lines),
        details=details,
    )


def _strip_code_fences(text: str, lang_pattern: str = r"json|python") -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(rf"^```(?:{lang_pattern})?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    return cleaned


def _slice_long_function_around_line(
    func_node: ast.AST,
    line_number: Optional[int],
    max_lines: int = 45,
) -> tuple[int, int, str]:
    """Zoom into contiguous statements inside a long function/method instead of dumping 100+ lines."""
    func_start = func_node.lineno
    func_end = getattr(func_node, "end_lineno", func_start)
    if line_number is None or (func_end - func_start + 1) <= max_lines:
        return func_start, func_end, ""

    body = getattr(func_node, "body", None) or []
    win_start = line_number - 10
    win_end = line_number + 15
    picked = [
        stmt
        for stmt in body
        if getattr(stmt, "end_lineno", stmt.lineno) >= win_start and stmt.lineno <= win_end
    ]
    if not picked:
        picked = [
            stmt
            for stmt in body
            if stmt.lineno <= line_number <= getattr(stmt, "end_lineno", stmt.lineno)
        ]

    if picked:
        s_line = picked[0].lineno
        e_line = max(getattr(st, "end_lineno", st.lineno) for st in picked)
        if (e_line - s_line + 1) <= max_lines + 15:
            fn_name = getattr(func_node, "name", "function")
            return s_line, e_line, f"Inside `{fn_name}` (starts at line {func_start})"

    return max(func_start, line_number - 12), min(func_end, line_number + 25), ""


def _extract_focused_region(source_code: str, line_number: Optional[int]) -> tuple[str, str, int, int, str]:
    """Return (imports_preview, focused_code_block, start_line, end_line, enclosing_note)."""
    lines = source_code.splitlines()
    if not lines:
        return "", source_code, 1, 1, ""
    if line_number is None and len(lines) <= 25:
        return "", source_code, 1, len(lines), ""

    import_lines: list[str] = []
    start_l = max(1, (line_number or 1) - 25)
    end_l = min(len(lines), (line_number or 1) + 65)
    enclosing_note = ""

    try:
        tree = ast.parse(source_code)
        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                imp_end = getattr(stmt, "end_lineno", stmt.lineno)
                import_lines.extend(lines[stmt.lineno - 1 : imp_end])
            elif line_number is not None:
                stmt_end = getattr(stmt, "end_lineno", stmt.lineno)
                if stmt.lineno <= line_number <= stmt_end:
                    if isinstance(stmt, ast.ClassDef):
                        for sub in stmt.body:
                            sub_end = getattr(sub, "end_lineno", sub.lineno)
                            if sub.lineno <= line_number <= sub_end:
                                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                    start_l, end_l, enclosing_note = _slice_long_function_around_line(sub, line_number)
                                else:
                                    start_l, end_l = sub.lineno, sub_end
                                if enclosing_note:
                                    enclosing_note = f"In class `{stmt.name}`: {enclosing_note}"
                                else:
                                    enclosing_note = f"In class `{stmt.name}`"
                                break
                        else:
                            if (stmt_end - stmt.lineno) > 45:
                                start_l = max(stmt.lineno, line_number - 15)
                                end_l = min(stmt_end, line_number + 30)
                            else:
                                start_l, end_l = stmt.lineno, stmt_end
                    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        start_l, end_l, enclosing_note = _slice_long_function_around_line(stmt, line_number)
                    else:
                        start_l, end_l = stmt.lineno, stmt_end
    except SyntaxError:
        pass

    imports_block = "\n".join(import_lines[:30])
    focused_block = "\n".join(lines[start_l - 1 : end_l])
    return imports_block, focused_block, start_l, end_l, enclosing_note


def _splice_target_snippet(source_code: str, target_snippet: str, replacement_snippet: str) -> Optional[str]:
    """Replace target_snippet in source_code cleanly (exact match or normalized line match)."""
    if not target_snippet:
        return None
    if source_code.count(target_snippet) == 1:
        return source_code.replace(target_snippet, replacement_snippet, 1)

    target_lines = [ln.rstrip() for ln in target_snippet.splitlines()]
    while target_lines and not target_lines[0]:
        target_lines.pop(0)
    while target_lines and not target_lines[-1]:
        target_lines.pop()
    if not target_lines:
        return None

    src_lines = source_code.splitlines(keepends=True)
    src_norm = [ln.rstrip("\r\n").rstrip() for ln in src_lines]
    win = len(target_lines)
    matches: list[int] = []
    for i in range(0, len(src_norm) - win + 1):
        if src_norm[i : i + win] == target_lines:
            matches.append(i)

    if len(matches) != 1:
        return None

    idx = matches[0]
    newline = "\r\n" if "\r\n" in source_code else "\n"
    rep_text = replacement_snippet.strip("\r\n")
    rep_block = (rep_text + newline) if rep_text else ""
    return "".join(src_lines[:idx]) + rep_block + "".join(src_lines[idx + win :])


def _indent_to_match_range(
    source_code: str,
    start_line: int,
    end_line: int,
    replacement_code: str,
) -> str:
    """Re-indent replacement_code to match the leading indentation of lines start_line..end_line."""
    src_lines = source_code.splitlines()
    if not src_lines:
        return replacement_code
    s_idx = max(0, start_line - 1)
    e_idx = min(len(src_lines), end_line)
    orig_first = next((ln for ln in src_lines[s_idx:e_idx] if ln.strip()), "")
    base_indent = re.match(r"^\s*", orig_first).group(0) if orig_first else ""
    rep_lines = replacement_code.strip("\r\n").splitlines()
    first_rep = next((ln for ln in rep_lines if ln.strip()), "")
    rep_indent = re.match(r"^\s*", first_rep).group(0) if first_rep else ""
    if base_indent and not rep_indent:
        rep_lines = [f"{base_indent}{ln}" if ln.strip() else ln for ln in rep_lines]
    return "\n".join(rep_lines)


def _replace_focused_line_range(
    source_code: str,
    start_line: int,
    end_line: int,
    replacement_code: str,
) -> str:
    """Replace lines start_line..end_line in source_code, preserving original base indentation."""
    src_lines = source_code.splitlines(keepends=True)
    if not src_lines:
        return replacement_code
    s_idx = max(0, start_line - 1)
    e_idx = min(len(src_lines), end_line)
    newline = "\r\n" if "\r\n" in source_code else "\n"
    indented = _indent_to_match_range(source_code, start_line, end_line, replacement_code)
    rep_lines = indented.splitlines()
    rep_block = newline.join(rep_lines) + newline if rep_lines else ""
    return "".join(src_lines[:s_idx]) + rep_block + "".join(src_lines[e_idx:])


def _insert_extra_imports(code: str, extra_imports: list[str]) -> str:
    """Insert missing import lines near top of module (after module docstring / __future__)."""
    missing = [imp.strip() for imp in extra_imports if imp and imp.strip() and imp.strip() not in code]
    if not missing:
        return code
    newline = "\r\n" if "\r\n" in code else "\n"
    lines = code.splitlines(keepends=True)
    insert_at = 0
    try:
        tree = ast.parse(code)
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                insert_at = getattr(stmt, "end_lineno", stmt.lineno)
            elif isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                insert_at = getattr(stmt, "end_lineno", stmt.lineno)
            else:
                break
    except SyntaxError:
        pass
    import_text = "".join(f"{imp}{newline}" for imp in missing)
    return "".join(lines[:insert_at]) + import_text + "".join(lines[insert_at:])


def _extract_ai_fix_payload(
    raw_text: str,
    source_code: str = "",
    focus_range: tuple[int, int] | None = None,
) -> tuple[str, str, str, list[str], str]:
    """Parse AI response into (full_updated_code, updated_snippet, snippet_body, extra_imports, explanation)."""
    text = raw_text.strip()
    candidates = [_strip_code_fences(text), text]
    json_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if json_match:
        candidates.append(json_match.group(0))

    def _combine(body: str, extras: list[str]) -> str:
        filtered = [imp for imp in extras if imp not in body]
        if not filtered:
            return body
        prefix = "\n".join(filtered)
        return f"{prefix}\n\n{body}" if body.strip() else prefix

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if not isinstance(parsed, dict):
                continue
            explanation = str(parsed.get("explanation") or "").strip()
            extra = parsed.get("extra_imports")
            extra_list = [str(x).strip() for x in extra if str(x).strip()] if isinstance(extra, list) else []

            target = parsed.get("target_snippet")
            replacement = parsed.get("replacement_snippet") or parsed.get("replacement_code")
            if isinstance(target, str) and isinstance(replacement, str) and source_code:
                clean_target = _strip_code_fences(target, lang_pattern=r"python")
                clean_rep = _strip_code_fences(replacement, lang_pattern=r"python")
                spliced = _splice_target_snippet(source_code, clean_target, clean_rep)
                if spliced is not None:
                    snippet_body = clean_rep
                    if focus_range:
                        spliced_lines = spliced.splitlines()
                        delta = len(spliced_lines) - len(source_code.splitlines())
                        s_idx = max(0, focus_range[0] - 1)
                        e_idx = max(focus_range[0], focus_range[1] + delta)
                        sliced = "\n".join(spliced_lines[s_idx:e_idx]).rstrip()
                        if sliced:
                            snippet_body = sliced
                    return _insert_extra_imports(spliced, extra_list), _combine(snippet_body, extra_list), snippet_body, extra_list, explanation

            if isinstance(replacement, str) and replacement.strip() and source_code and focus_range:
                clean_rep = _strip_code_fences(replacement, lang_pattern=r"python")
                indented_rep = _indent_to_match_range(source_code, focus_range[0], focus_range[1], clean_rep)
                spliced = _replace_focused_line_range(source_code, focus_range[0], focus_range[1], indented_rep)
                return _insert_extra_imports(spliced, extra_list), _combine(indented_rep, extra_list), indented_rep, extra_list, explanation

            if isinstance(parsed.get("proposed_code"), str):
                code = _strip_code_fences(parsed["proposed_code"], lang_pattern=r"python")
                return _insert_extra_imports(code, extra_list), _combine(code, extra_list), code, extra_list, explanation
        except json.JSONDecodeError:
            pass

    code_match = re.search(r"```python\s*(.*?)```", text, flags=re.DOTALL)
    if code_match:
        explanation = re.sub(r"```python.*?```", "", text, flags=re.DOTALL).strip()
        code_block = code_match.group(1).strip()
        if source_code and focus_range:
            return _replace_focused_line_range(source_code, focus_range[0], focus_range[1], code_block), code_block, code_block, [], explanation
        return code_block, code_block, code_block, [], explanation
    return "", "", "", [], text


def _collect_imported_bound_names(tree: ast.Module) -> list[str]:
    """Return local symbol names bound by top-level imports (excluding * and __future__)."""
    names: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                names.append(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom) and stmt.module != "__future__":
            for alias in stmt.names:
                if alias.name != "*":
                    names.append(alias.asname or alias.name)
    return names


def _validate_ai_fix_snippet(
    proposed_code: str,
    file_path: str,
    focused_code: str,
    snippet_body: str,
    extra_imports: list[str],
    existing_imports_block: str,
) -> Optional[str]:
    """Ensure AI output compiles cleanly, preserves signatures, and shows executable usage (never import-only)."""
    try:
        compile(proposed_code, file_path, "exec")
    except SyntaxError as exc:
        return f"Failed Python compile check at line {exc.lineno}: {exc.msg}."

    dedented_body = textwrap.dedent(snippet_body).strip()
    extras_text = "\n".join(imp.strip() for imp in extra_imports if imp and imp.strip())
    combined_for_ast = f"{extras_text}\n\n{dedented_body}" if (extras_text and dedented_body) else (extras_text or dedented_body)
    try:
        snippet_tree = ast.parse(combined_for_ast, filename=file_path)
    except SyntaxError as exc:
        return f"Snippet syntax check failed: {exc.msg}."

    exec_stmts = [
        stmt
        for stmt in snippet_tree.body
        if not isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass))
        and not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
    ]
    if not exec_stmts:
        return "Snippet contained only imports with no updated code showing how to use them."

    # Signature check on the focused snippet itself (prevents another class's same-named method masking deletion)
    try:
        focused_tree = ast.parse(textwrap.dedent(focused_code))
        required_defs = {
            n.name
            for n in focused_tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        snippet_defs = {
            n.name
            for n in ast.walk(snippet_tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        missing_defs = sorted(required_defs - snippet_defs)
        if missing_defs:
            return f"Omitted signature for `{', '.join(missing_defs)}`."
    except SyntaxError:
        pass

    # Every newly added import must actually be referenced/used in the updated code
    existing_names: set[str] = set()
    if existing_imports_block.strip():
        try:
            existing_names.update(_collect_imported_bound_names(ast.parse(existing_imports_block)))
        except SyntaxError:
            pass

    new_imports = [n for n in _collect_imported_bound_names(snippet_tree) if n not in existing_names]
    if new_imports:
        used_names = {
            node.id
            for stmt in exec_stmts
            for node in ast.walk(stmt)
            if isinstance(node, ast.Name)
        }
        unused = [n for n in new_imports if n not in used_names]
        if unused:
            return f"Added import `{', '.join(unused)}` without showing code that calls or uses it."

    return None


def _extract_ai_instruction_plan(raw_text: str) -> tuple[list[GuidedInstructionStep], str, str]:
    """Parse AI response into (instruction_steps, explanation, target_line_range)."""
    text = raw_text.strip()
    candidates = [_strip_code_fences(text), text]
    json_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if json_match:
        candidates.append(json_match.group(0))

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if not isinstance(parsed, dict):
                continue
            explanation = str(parsed.get("explanation") or "").strip()
            line_range = str(parsed.get("target_line_range") or "").strip()
            raw_steps = parsed.get("steps")
            if not isinstance(raw_steps, list):
                continue
            cleaned_steps: list[GuidedInstructionStep] = []
            for idx, item in enumerate(raw_steps[:6], start=1):
                if isinstance(item, str) and item.strip():
                    cleaned_steps.append(
                        GuidedInstructionStep(
                            phase=f"Step {idx}",
                            title=f"Follow instruction {idx}",
                            instruction=item.strip(),
                        )
                    )
                elif isinstance(item, dict):
                    title = str(item.get("title") or item.get("action_title") or f"Step {idx}").strip()
                    instr = str(item.get("instruction") or item.get("description") or item.get("details") or "").strip()
                    # Strip any fenced code blocks so instructions stay concise and readable
                    instr = re.sub(r"```[\s\S]*?```", "", instr).strip()
                    if not instr:
                        continue
                    cleaned_steps.append(
                        GuidedInstructionStep(
                            phase=str(item.get("phase") or f"Step {idx}").strip(),
                            title=title,
                            instruction=instr,
                            reason=str(item.get("reason") or item.get("reasoning") or "").strip(),
                            risk=str(item.get("risk") or item.get("potential_risks") or "").strip(),
                        )
                    )
            if len(cleaned_steps) >= 2:
                return cleaned_steps, explanation, line_range
        except json.JSONDecodeError:
            pass
    return [], "", ""


def _generate_ai_instruction_plan(req: AIRepairFixRequest) -> AIRepairFixResponse:
    """Use local Ollama to produce detailed, symbol-specific step-by-step repair instructions (no code dumps)."""
    downstream_str = ", ".join(req.downstream_files[:10]) if req.downstream_files else "None"
    line_info = f"Line {req.line_number}" if req.line_number else "Module scope"
    imports_block, focused_code, start_l, end_l, enclosing_note = _extract_focused_region(req.source_code, req.line_number)
    ctx = _inspect_issue_symbol_context(req.source_code, req.line_number)
    imports_section = f"IMPORTS PRESENT:\n```python\n{imports_block}\n```\n\n" if imports_block else ""
    enclosing_section = f"ENCLOSING SCOPE: {enclosing_note or ctx['signature'] or ctx['scope_name']}\n"

    prompt = (
        f"You are ArchiteX Guided Repair Mentor. Write clear, thorough, step-by-step engineering instructions "
        f"explaining HOW a developer should fix this exact defect. Do NOT dump full code blocks; name real symbols, "
        f"variables, parameters, line numbers, edge cases, and tests so each step is immediately actionable.\n\n"
        f"TARGET FILE: {req.file_path} ({line_info}, focus Lines {start_l}-{end_l})\n"
        f"{enclosing_section}"
        f"ISSUE: {req.issue_title}\n"
        f"DESCRIPTION: {req.issue_description}\n"
        f"ROOT CAUSE: {req.root_cause}\n"
        f"INITIAL GUIDANCE: {req.suggested_fix}\n"
        f"DOWNSTREAM DEPENDENTS: {downstream_str}\n\n"
        f"{imports_section}"
        f"FOCUSED CODE (Lines {start_l}-{end_l}):\n```python\n{focused_code}\n```\n\n"
        f"Return ONLY valid JSON with 3 to 4 concrete ordered steps:\n"
        f'{{"target_line_range": "Lines {start_l}-{end_l}", '
        f'"explanation": "<1-2 sentence architectural summary of why this approach fixes the issue cleanly>", '
        f'"steps": ['
        f'{{"phase": "Prepare & Lock Contracts", "title": "<specific action title>", "instruction": "<1. ...\\n2. ... naming exact variables/signatures/lines>", "reason": "<why this step matters>", "risk": "<edge case to avoid>"}}, '
        f'{{"phase": "Implement Core Fix", "title": "<specific fix title>", "instruction": "<1. ...\\n2. ...\\n3. ... exact changes, helper names, inputs/outputs>", "reason": "<why>", "risk": "<pitfall>"}}, '
        f'{{"phase": "Check Callers & Verify", "title": "<specific test & caller check>", "instruction": "<1. ...\\n2. ... downstream files/edge cases/tests>", "reason": "<why>", "risk": "<regression risk>"}}'
        f']}}'
    )

    override = get_ollama_model() if is_ollama_configured() else "architex-local-engine"
    try:
        res = route_and_generate(
            prompt,
            system="You are a senior Python architect giving crisp, step-by-step remediation instructions without code dumps.",
            task_type=TaskType.CODE_REMEDIATION,
            json_mode=True,
            override_model=override,
        )
    except Exception as exc:
        return AIRepairFixResponse(
            success=False,
            model_used="architex-local-engine",
            fallback_used=True,
            error=f"Ollama guide request failed: {exc}",
        )

    if res.model == "architex-local-engine":
        return AIRepairFixResponse(
            success=False,
            model_used=res.model,
            fallback_used=True,
            error=res.fallback_reason or "Local Ollama is not reachable.",
        )

    steps, explanation, ai_range = _extract_ai_instruction_plan(res.content)
    if not steps:
        return AIRepairFixResponse(
            success=False,
            model_used=res.model,
            fallback_used=True,
            error="Ollama response could not be parsed into step-by-step instructions; showing structured deterministic plan.",
        )

    return AIRepairFixResponse(
        success=True,
        target_line_range=ai_range or f"Lines {start_l}-{end_l}",
        explanation=explanation or f"Step-by-step remediation guide generated with {res.model}.",
        instructions=steps,
        model_used=res.model,
        fallback_used=res.fallback_used,
    )


def generate_ai_guided_fix(req: AIRepairFixRequest) -> AIRepairFixResponse:
    """Use local Ollama to generate guided step-by-step instructions or a targeted patch, falling back cleanly."""
    if req.instruction_mode:
        return _generate_ai_instruction_plan(req)
    downstream_str = ", ".join(req.downstream_files[:10]) if req.downstream_files else "None"
    line_info = f"Line {req.line_number}" if req.line_number else "Module scope"
    imports_block, focused_code, start_l, end_l, enclosing_note = _extract_focused_region(req.source_code, req.line_number)
    imports_section = f"EXISTING IMPORTS:\n```python\n{imports_block}\n```\n\n" if imports_block else ""
    enclosing_section = f"ENCLOSING CONTEXT: {enclosing_note}\n" if enclosing_note else ""

    base_prompt = (
        f"You are ArchiteX Guided Repair AI. Rewrite ONLY the FOCUSED CODE block below to resolve the issue "
        f"while preserving public function/class signatures for downstream callers.\n\n"
        f"TARGET FILE: {req.file_path} ({line_info}, lines {start_l}-{end_l})\n"
        f"{enclosing_section}"
        f"ISSUE: {req.issue_title}\n"
        f"DESCRIPTION: {req.issue_description}\n"
        f"ROOT CAUSE: {req.root_cause}\n"
        f"GUIDANCE: {req.suggested_fix}\n"
        f"DOWNSTREAM DEPENDENTS: {downstream_str}\n\n"
        f"{imports_section}"
        f"FOCUSED CODE (lines {start_l}-{end_l}):\n```python\n{focused_code}\n```\n\n"
        f"RULES:\n"
        f"- NEVER return only `import` / `from ... import` lines.\n"
        f"- If you add an import in `extra_imports`, `replacement_code` MUST contain the updated executable code showing how that imported symbol is called and used.\n"
        f"- If FOCUSED CODE starts with `def ...:` or `class ...:`, keep that exact `def`/`class` signature in `replacement_code`.\n"
        f"- Return ONLY valid JSON:\n"
        f'{{"replacement_code": "<complete updated FOCUSED CODE block showing the usage>", '
        f'"extra_imports": ["<optional new import line if needed>"], '
        f'"explanation": "<1-3 sentence summary of what changed and why it preserves callers>"}}'
    )

    override = get_ollama_model() if is_ollama_configured() else "architex-local-engine"
    retry_hint = ""
    last_error = "AI response did not include usable updated Python source code."

    for attempt in range(2):
        prompt = f"{base_prompt}\n\n{retry_hint}".strip() if retry_hint else base_prompt
        try:
            res = route_and_generate(
                prompt,
                system="You are an expert Python software architect producing minimal, targeted, syntax-valid code patches.",
                task_type=TaskType.CODE_REMEDIATION,
                json_mode=True,
                override_model=override,
            )
        except Exception as exc:
            return AIRepairFixResponse(
                success=False,
                model_used="architex-local-engine",
                fallback_used=True,
                error=f"AI fix generation failed: {exc}",
            )

        if res.model == "architex-local-engine":
            return AIRepairFixResponse(
                success=False,
                model_used=res.model,
                fallback_used=True,
                error=res.fallback_reason or "Local Ollama is unavailable. Using deterministic repair plan.",
            )

        proposed_code, updated_snippet, snippet_body, extra_imports, explanation = _extract_ai_fix_payload(
            res.content,
            source_code=req.source_code,
            focus_range=(start_l, end_l),
        )
        if not proposed_code:
            last_error = "AI response did not include updated Python source code. Edit manually or retry."
            retry_hint = f"CORRECTION REQUIRED (attempt {attempt + 1} failed): {last_error} Return JSON with both imports and updated usage code in `replacement_code`."
            continue

        validation_err = _validate_ai_fix_snippet(
            proposed_code=proposed_code,
            file_path=req.file_path,
            focused_code=focused_code,
            snippet_body=snippet_body,
            extra_imports=extra_imports,
            existing_imports_block=imports_block,
        )
        if validation_err is None:
            return AIRepairFixResponse(
                success=True,
                proposed_code=proposed_code,
                updated_snippet=updated_snippet or proposed_code,
                target_line_range=f"Lines {start_l}-{end_l}",
                explanation=explanation or f"Generated dependency-aware guided fix using {res.model}.",
                model_used=res.model,
                fallback_used=res.fallback_used,
            )

        last_error = validation_err
        retry_hint = (
            f"CORRECTION REQUIRED: Your previous output failed validation ({validation_err}). "
            f"Return `extra_imports` PLUS complete `replacement_code` demonstrating how the imported/changed code is used."
        )

    return AIRepairFixResponse(
        success=False,
        model_used=res.model if "res" in locals() else "architex-local-engine",
        fallback_used=True,
        error=f"{last_error} Using deterministic repair plan.",
    )
