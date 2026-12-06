import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import ledger
from services.ast_parser import build_graph
from services.debt_detector import Severity, analyze_debt
from services.llm_router import OptimizationStrategy, RouterResponse, TaskType
from services.repair_engine import apply_automatic_repair
from services.repair_planner import AIRepairFixRequest, generate_ai_guided_fix


class TestWeakNamingGeneralization(unittest.TestCase):
    def setUp(self):
        self.orig_db_env = os.environ.get("ARCHITEX_LEDGER_DB")
        self._tmp_dirs: list[Path] = []
        db_dir = Path(tempfile.mkdtemp())
        self._tmp_dirs.append(db_dir)
        self.db_file = db_dir / "test_ledger.db"
        os.environ["ARCHITEX_LEDGER_DB"] = str(self.db_file)
        ledger.init_db(self.db_file)

    def tearDown(self):
        if self.orig_db_env is not None:
            os.environ["ARCHITEX_LEDGER_DB"] = self.orig_db_env
        else:
            os.environ.pop("ARCHITEX_LEDGER_DB", None)
        for d in self._tmp_dirs:
            shutil.rmtree(d, ignore_errors=True)

    def _build_temp_repo(self, files: dict[str, str]) -> Path:
        tmp = Path(tempfile.mkdtemp())
        self._tmp_dirs.append(tmp)
        for rel, content in files.items():
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return tmp

    def test_docstring_and_ast_intent_naming_without_hardcoded_words(self):
        """Weak function names get general semantic names from docstrings or AST intent."""
        repo = self._build_temp_repo(
            {
                "pricing.py": (
                    "def foo(orders):\n"
                    "    \"\"\"Calculate total order revenue.\"\"\"\n"
                    "    return sum(orders)\n\n"
                    "def tmp(email):\n"
                    "    return '@' in email\n\n"
                    "def baz(prices):\n"
                    "    return sum(prices) * 1.1\n"
                )
            }
        )
        graph = build_graph(repo)
        graph["file_map"] = {"pricing.py": (repo / "pricing.py").read_text(encoding="utf-8")}
        report = analyze_debt(graph)

        naming_findings = {
            f.title: f for f in report.findings if "Weak or Non-Descriptive Naming" in f.title
        }
        self.assertIn("Weak or Non-Descriptive Naming in Function `foo`", naming_findings)
        self.assertIn("Weak or Non-Descriptive Naming in Function `tmp`", naming_findings)
        self.assertIn("Weak or Non-Descriptive Naming in Function `baz`", naming_findings)

        foo_fix = naming_findings["Weak or Non-Descriptive Naming in Function `foo`"].proposed_code or ""
        tmp_fix = naming_findings["Weak or Non-Descriptive Naming in Function `tmp`"].proposed_code or ""
        baz_fix = naming_findings["Weak or Non-Descriptive Naming in Function `baz`"].proposed_code or ""

        self.assertIn("def calculate_total_order_revenue(orders):", foo_fix)
        self.assertIn("def validate_email(email):", tmp_fix)
        self.assertIn("def calculate_prices(prices):", baz_fix)

    def test_same_file_weak_naming_is_low_and_auto_fixable(self):
        """Weakly named function called only in the same file is Low severity and auto-renames safely."""
        source = (
            "def tmp(amount):\n"
            "    return amount * 2\n\n"
            "def compute_invoice(subtotal):\n"
            "    \"\"\"Compute final invoice amount.\"\"\"\n"
            "    return tmp(subtotal)\n"
        )
        repo = self._build_temp_repo({"billing.py": source})
        graph = build_graph(repo)
        graph["file_map"] = {"billing.py": source}
        report = analyze_debt(graph)

        finding = next(f for f in report.findings if f.title == "Weak or Non-Descriptive Naming in Function `tmp`")
        self.assertEqual(finding.severity, Severity.LOW)
        self.assertIsNone(finding.structured_plan)
        self.assertIn("def calculate_amount(amount):", finding.proposed_code or "")

        res = apply_automatic_repair(
            issue_id=finding.id,
            file_path="billing.py",
            severity="low",
            proposed_code=finding.proposed_code or "",
            workspace_root=str(repo),
            approval=True,
            expected_original_code=source,
            rename_symbol_from="tmp",
            rename_symbol_to="calculate_amount",
        )
        self.assertTrue(res.success)
        updated = (repo / "billing.py").read_text(encoding="utf-8")
        self.assertIn("def calculate_amount(amount):", updated)
        self.assertIn("return calculate_amount(subtotal)", updated)

    def test_cross_file_weak_naming_is_medium_with_guided_plan(self):
        """Weakly named function called across files escalates to Medium with caller migration steps."""
        helpers_src = (
            "def foo(email):\n"
            "    return '@' in email\n"
        )
        service_src = (
            "from helpers import foo\n\n"
            "def register_user(email):\n"
            "    \"\"\"Register a user after validating email.\"\"\"\n"
            "    return foo(email)\n"
        )
        repo = self._build_temp_repo({"helpers.py": helpers_src, "service.py": service_src})
        graph = build_graph(repo)
        graph["file_map"] = {"helpers.py": helpers_src, "service.py": service_src}
        report = analyze_debt(graph)

        finding = next(f for f in report.findings if f.title == "Weak or Non-Descriptive Naming in Function `foo`")
        self.assertEqual(finding.severity, Severity.MEDIUM)
        self.assertIn("service.py", finding.affected_files)
        self.assertIsNotNone(finding.structured_plan)
        step_files = [s.file_path for s in finding.structured_plan.guided_plan.ordered_steps]
        self.assertIn("service.py", step_files)

    def test_no_false_positives_on_valid_domain_function_names(self):
        """Domain names like render_template or handle_bad_request must not trigger weak naming."""
        src = (
            "def render_template(template_name):\n"
            "    \"\"\"Render HTML template.\"\"\"\n"
            "    return template_name\n\n"
            "def get_temperature(sensor_id):\n"
            "    \"\"\"Read sensor temperature.\"\"\"\n"
            "    return sensor_id\n\n"
            "def plot_bar_chart(series):\n"
            "    \"\"\"Plot a bar chart.\"\"\"\n"
            "    return series\n\n"
            "def handle_bad_request(err):\n"
            "    \"\"\"Handle HTTP 400 error.\"\"\"\n"
            "    return err\n\n"
            "def check_magic_bytes(payload):\n"
            "    \"\"\"Verify binary file header.\"\"\"\n"
            "    return payload\n\n"
            "def do_stuff():\n"
            "    \"\"\"Perform miscellaneous action.\"\"\"\n"
            "    return 1\n"
        )
        repo = self._build_temp_repo({"views.py": src})
        graph = build_graph(repo)
        graph["file_map"] = {"views.py": src}
        report = analyze_debt(graph)

        weak_titles = [f.title for f in report.findings if "Weak or Non-Descriptive Naming" in f.title]
        self.assertEqual(weak_titles, ["Weak or Non-Descriptive Naming in Function `do_stuff`"])

    def test_wildcard_import_fix_works_for_stdlib_and_internal_modules(self):
        """Wildcard imports from stdlib (os/json) and internal repo modules resolve to explicit imports."""
        utils_src = (
            "__all__ = ['format_currency', 'TAX_RATE']\n"
            "TAX_RATE = 0.18\n\n"
            "def format_currency(amount):\n"
            "    \"\"\"Format monetary amount.\"\"\"\n"
            "    return f'${amount:.2f}'\n"
        )
        app_src = (
            "from os import *\n"
            "from utils import *\n\n"
            "def read_price():\n"
            "    \"\"\"Read price formatted with tax.\"\"\"\n"
            "    val = getenv('PRICE', '10')\n"
            "    return format_currency(float(val) * (1 + TAX_RATE))\n"
        )
        repo = self._build_temp_repo({"utils.py": utils_src, "app.py": app_src})
        graph = build_graph(repo)
        graph["file_map"] = {"utils.py": utils_src, "app.py": app_src}
        report = analyze_debt(graph)

        wildcards = [f for f in report.findings if "Wildcard Import" in f.title]
        self.assertEqual(len(wildcards), 2)
        os_fix = next(f for f in wildcards if "from os import *" in f.title).proposed_code or ""
        utils_fix = next(f for f in wildcards if "from utils import *" in f.title).proposed_code or ""

        self.assertIn("from os import getenv", os_fix)
        self.assertIn("from utils import TAX_RATE, format_currency", utils_fix)

    def test_low_severity_without_auto_patch_receives_guided_plan(self):
        """Low issues without an auto-patch (like Long Function) stay Low and get a Guided Repair Plan."""
        body_lines = "\n".join(f"    step_{i} = value + {i}" for i in range(62))
        core_src = (
            "def prepare_url(value):\n"
            "    \"\"\"Prepare normalized URL.\"\"\"\n"
            f"{body_lines}\n"
            "    return step_61\n"
        )
        caller_src = (
            "from models import prepare_url\n\n"
            "def send_request(url):\n"
            "    \"\"\"Dispatch request using prepared URL.\"\"\"\n"
            "    return prepare_url(url)\n"
        )
        repo = self._build_temp_repo({"models.py": core_src, "adapters.py": caller_src})
        graph = build_graph(repo)
        graph["file_map"] = {"models.py": core_src, "adapters.py": caller_src}
        report = analyze_debt(graph)

        long_fn = next(f for f in report.findings if "Long Function `prepare_url`" in f.title)
        self.assertEqual(long_fn.severity, Severity.LOW)
        self.assertEqual(long_fn.proposed_code, "")
        self.assertIsNotNone(long_fn.structured_plan)
        self.assertEqual(long_fn.structured_plan.proposed_code, "")
        self.assertIn("adapters.py", long_fn.structured_plan.downstream_dependencies)
        step_files = [s.file_path for s in long_fn.structured_plan.guided_plan.ordered_steps]
        self.assertIn("adapters.py", step_files)
        core_step = next(s for s in long_fn.structured_plan.guided_plan.ordered_steps if s.action_type.value == "CORE_REMEDIATION")
        self.assertEqual(core_step.proposed_code, "")

    def test_clone_detector_skips_signatures_and_docstrings_but_flags_bodies(self):
        """Identical multi-line signatures/docstrings are ignored; real duplicated bodies are flagged."""
        sig_only_a = (
            "def post(\n"
            "    self,\n"
            "    url: str,\n"
            "    data: dict | None = None,\n"
            "    json: dict | None = None,\n"
            "    **kwargs,\n"
            "):\n"
            "    \"\"\"Send a POST request.\n\n"
            "    :param url: Target URL.\n"
            "    :param data: Form payload.\n"
            "    :param json: JSON payload.\n"
            "    \"\"\"\n"
            "    return self.request('POST', url, data=data, json=json, **kwargs)\n"
        )
        sig_only_b = (
            "def post(\n"
            "    url: str,\n"
            "    data: dict | None = None,\n"
            "    json: dict | None = None,\n"
            "    **kwargs,\n"
            "):\n"
            "    \"\"\"Send a POST request.\n\n"
            "    :param url: Target URL.\n"
            "    :param data: Form payload.\n"
            "    :param json: JSON payload.\n"
            "    \"\"\"\n"
            "    return request('post', url, data=data, json=json, **kwargs)\n"
        )
        repo_sig = self._build_temp_repo({"sessions.py": sig_only_a, "api.py": sig_only_b})
        graph_sig = build_graph(repo_sig)
        graph_sig["file_map"] = {"sessions.py": sig_only_a, "api.py": sig_only_b}
        report_sig = analyze_debt(graph_sig)
        self.assertEqual([f for f in report_sig.findings if f.category == "Duplicated Code"], [])

        body_dup = (
            "def normalize_order_a(items):\n"
            "    \"\"\"Normalize order list.\"\"\"\n"
            "    cleaned = [x.strip().lower() for x in items if x]\n"
            "    unique = sorted(set(cleaned))\n"
            "    total = len(unique)\n"
            "    taxed = total * 1.18\n"
            "    return {'items': unique, 'score': taxed}\n"
        )
        body_dup_2 = body_dup.replace("normalize_order_a", "normalize_order_b")
        repo_body = self._build_temp_repo({"a.py": body_dup, "b.py": body_dup_2})
        graph_body = build_graph(repo_body)
        graph_body["file_map"] = {"a.py": body_dup, "b.py": body_dup_2}
        report_body = analyze_debt(graph_body)
        clones = [f for f in report_body.findings if f.category == "Duplicated Code"]
        self.assertGreaterEqual(len(clones), 1)
        self.assertEqual(clones[0].severity, Severity.MEDIUM)

    def test_generate_ai_guided_fix_validates_syntax_and_handles_fallback(self):
        """AI guided repair returns AST-valid Ollama fixes and rejects local engine fallback templates."""
        req = AIRepairFixRequest(
            file_path="models.py",
            issue_title="Long Function `prepare_url`",
            source_code="def prepare_url(url):\n    return url.strip()\n",
            downstream_files=["adapters.py"],
        )

        valid_reply = RouterResponse(
            content='{"proposed_code": "def _clean_url(url):\\n    return url.strip()\\n\\ndef prepare_url(url):\\n    return _clean_url(url)", "explanation": "Extracted _clean_url helper while keeping prepare_url signature intact."}',
            model="ollama/qwen2.5-coder:7b",
            provider="Ollama",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=False,
            latency_ms=120.0,
            estimated_cost=0.0,
        )
        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.repair_planner.route_and_generate", return_value=valid_reply),
        ):
            res = generate_ai_guided_fix(req)
        self.assertTrue(res.success)
        self.assertEqual(res.model_used, "ollama/qwen2.5-coder:7b")
        self.assertIn("def _clean_url", res.proposed_code)
        self.assertIn("Extracted _clean_url", res.explanation)

        fallback_reply = RouterResponse(
            content="def safe_execute(param=None): return param",
            model="architex-local-engine",
            provider="Local Offline",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=True,
            fallback_reason="Ollama is unreachable.",
            latency_ms=12.0,
            estimated_cost=0.0,
        )
        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.repair_planner.route_and_generate", return_value=fallback_reply),
        ):
            res_fb = generate_ai_guided_fix(req)
        self.assertFalse(res_fb.success)
        self.assertTrue(res_fb.fallback_used)
        self.assertEqual(res_fb.proposed_code, "")

    def test_guided_fix_uses_ollama_and_falls_back_without_calling_gemini(self):
        """Guided repair invokes Ollama first (never Gemini) and falls back cleanly on Ollama failure."""
        from types import SimpleNamespace
        from services.llm_router import HEALTH_TRACKER

        calls: list[dict] = []

        def fake_completion(**kwargs):
            calls.append(kwargs)
            if kwargs["model"].startswith("ollama/"):
                msg = SimpleNamespace(
                    content='{"target_snippet": "    return url", "replacement_snippet": "    return url.strip()", "explanation": "Stripped whitespace using local Ollama."}'
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=msg)])
            raise AssertionError(f"Unexpected model {kwargs['model']}")

        req = AIRepairFixRequest(
            file_path="models.py",
            issue_title="Long Function `prepare_url`",
            source_code="def prepare_url(url):\n    return url\n",
        )
        HEALTH_TRACKER.consecutive_failures.clear()
        with (
            patch("services.llm_router.LITELLM_AVAILABLE", True),
            patch("services.llm_router.completion", side_effect=fake_completion),
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.llm_router.is_ollama_configured", return_value=True),
            patch("services.llm_router.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.llm_router.get_ollama_api_base", return_value="http://localhost:11434"),
        ):
            res = generate_ai_guided_fix(req)

        self.assertTrue(res.success)
        self.assertFalse(res.fallback_used)
        self.assertEqual(res.model_used, "ollama/qwen2.5-coder:7b")
        self.assertIn("return url.strip()", res.proposed_code)
        self.assertEqual([c["model"] for c in calls], ["ollama/qwen2.5-coder:7b"])

        # Now simulate Ollama failing -> falls back to deterministic path (success=False, never calls Gemini)
        calls.clear()
        with (
            patch("services.llm_router.LITELLM_AVAILABLE", True),
            patch("services.llm_router.completion", side_effect=RuntimeError("connection refused")),
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.llm_router.is_ollama_configured", return_value=True),
            patch("services.llm_router.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
        ):
            res_down = generate_ai_guided_fix(req)

        self.assertFalse(res_down.success)
        self.assertTrue(res_down.fallback_used)
        self.assertEqual(res_down.proposed_code, "")
        self.assertTrue(all(c["model"].startswith("ollama/") for c in calls))

    def test_targeted_snippet_patch_splices_into_large_file_without_rewriting_all(self):
        """AI returns only target_snippet + replacement_snippet and Python splices it safely."""
        import json

        filler = "\n".join(f"def helper_{i}():\n    return {i}\n" for i in range(65))
        large_source = (
            '"""Module docstring."""\n'
            "import json\n\n"
            f"{filler}\n"
            "def target_fn():\n"
            '    API_KEY = "sk-hardcoded-123456"\n'
            "    return API_KEY\n"
        )
        target_line = large_source.splitlines().index('    API_KEY = "sk-hardcoded-123456"') + 1
        req = AIRepairFixRequest(
            file_path="big_service.py",
            issue_title="Hardcoded Secret Credential (`API_KEY`)",
            line_number=target_line,
            source_code=large_source,
        )

        captured_prompts: list[str] = []
        reply_payload = json.dumps(
            {
                "target_snippet": '    API_KEY = "sk-hardcoded-123456"',
                "replacement_snippet": "    API_KEY = os.getenv('API_KEY', '')",
                "extra_imports": ["import os"],
                "explanation": "Loaded API_KEY from environment while preserving target_fn signature.",
            }
        )
        mock_resp = RouterResponse(
            content=reply_payload,
            model="ollama/qwen2.5-coder:7b",
            provider="Ollama",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=False,
            latency_ms=45.0,
            estimated_cost=0.0,
        )

        def fake_route(prompt, **kwargs):
            captured_prompts.append(prompt)
            return mock_resp

        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:7b"),
            patch("services.repair_planner.route_and_generate", side_effect=fake_route),
        ):
            res = generate_ai_guided_fix(req)

        self.assertTrue(res.success)
        # Prompt only sent focused target_fn + imports, not all 65 unrelated helper functions
        self.assertIn("def target_fn():", captured_prompts[0])
        self.assertNotIn("def helper_0():", captured_prompts[0])
        # Resulting code retains all existing code, inserts `import os`, and splices the change
        self.assertIn("import os\n", res.proposed_code)
        self.assertIn("def helper_0():", res.proposed_code)
        self.assertIn("    API_KEY = os.getenv('API_KEY', '')", res.proposed_code)
        self.assertNotIn("sk-hardcoded-123456", res.proposed_code)
        # Updated snippet gives ONLY the changed block so developer can copy-paste easily
        self.assertIn("def target_fn():", res.updated_snippet)
        self.assertIn("    API_KEY = os.getenv('API_KEY', '')", res.updated_snippet)
        self.assertNotIn("def helper_0():", res.updated_snippet)
        self.assertTrue(res.target_line_range.startswith("Lines "))

    def test_import_only_or_unused_import_triggers_retry_and_requires_usage(self):
        """Guided fix rejects import-only patches and retries so developer gets imports + usage code."""
        import json

        class_source = (
            "class BaseAdapter:\n"
            "    def send(self, request):\n"
            "        raise NotImplementedError\n\n"
            "class HTTPAdapter(BaseAdapter):\n"
            "    def send(self, request):\n"
            "        proxy = request.headers.get('Proxy')\n"
            "        return proxy or request\n"
        )
        req = AIRepairFixRequest(
            file_path="adapters.py",
            issue_title="Duplicated Code Block",
            line_number=7,
            source_code=class_source,
        )

        # Attempt 1: import-only (like Ollama returning only `from .utils import send_request`)
        attempt_1 = RouterResponse(
            content=json.dumps({
                "replacement_code": "from .utils import send_request",
                "extra_imports": ["from .utils import send_request"],
                "explanation": "Moved send to utils.",
            }),
            model="ollama/qwen2.5-coder:3b",
            provider="Ollama",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=False,
            latency_ms=40.0,
            estimated_cost=0.0,
        )
        # Attempt 2: import + complete updated method showing how `send_request` is used
        attempt_2 = RouterResponse(
            content=json.dumps({
                "replacement_code": "    def send(self, request):\n        return send_request(self, request)",
                "extra_imports": ["from .utils import send_request"],
                "explanation": "Imported `send_request` and delegated HTTPAdapter.send to it.",
            }),
            model="ollama/qwen2.5-coder:3b",
            provider="Ollama",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=False,
            latency_ms=50.0,
            estimated_cost=0.0,
        )

        prompts: list[str] = []

        def fake_route(prompt, **kwargs):
            prompts.append(prompt)
            return attempt_1 if len(prompts) == 1 else attempt_2

        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:3b"),
            patch("services.repair_planner.route_and_generate", side_effect=fake_route),
        ):
            res = generate_ai_guided_fix(req)

        self.assertEqual(len(prompts), 2)
        self.assertIn("CORRECTION REQUIRED", prompts[1])
        self.assertTrue(res.success)
        self.assertIn("from .utils import send_request", res.updated_snippet)
        self.assertIn("return send_request(self, request)", res.updated_snippet)
        self.assertIn("def send(self, request):", res.updated_snippet)

        # If both attempts only return unused imports, fail cleanly into fallback
        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:3b"),
            patch("services.repair_planner.route_and_generate", return_value=attempt_1),
        ):
            res_bad = generate_ai_guided_fix(req)

        self.assertFalse(res_bad.success)
        self.assertTrue(res_bad.fallback_used)

    def test_finding_category_priority_ordering_in_high_and_medium(self):
        """High puts Security & Runtime Error first; Medium puts Logic Bug first."""
        sample = (
            "import subprocess\n\n"
            "def hub_fn():\n"
            "    return 1\n\n"
            "def complex_math(a, b, c, d, e, f):\n"
            "    total = 0\n"
            "    if a:\n"
            "        if b:\n"
            "            if c:\n"
            "                if d:\n"
            "                    if e:\n"
            "                        total += f\n"
            "    for i in range(3):\n"
            "        if i == a:\n"
            "            break\n"
            "    return total\n\n"
            "def run_cmd(user_cmd):\n"
            "    subprocess.run(user_cmd, shell=True)\n\n"
            "def check_flag(x):\n"
            "    if x == True:\n"
            "        return 1\n"
            "    return 0\n\n"
            "def risky_div(n):\n"
            "    return 10 / 0\n"
        )
        # Verify both _finding_priority_sort_key directly and end-to-end ordering
        from services.debt_detector import _finding_priority_sort_key

        unordered = [
            {"severity": Severity.MEDIUM, "category": "Code Quality"},
            {"severity": Severity.MEDIUM, "category": "Duplicated Code"},
            {"severity": Severity.MEDIUM, "category": "Logic Bug"},
            {"severity": Severity.HIGH, "category": "Architecture"},
            {"severity": Severity.HIGH, "category": "Runtime Error"},
            {"severity": Severity.HIGH, "category": "Security"},
            {"severity": Severity.HIGH, "category": "Excessive Complexity"},
        ]
        ordered = sorted(unordered, key=_finding_priority_sort_key)
        high_cats = [x["category"] for x in ordered if x["severity"] == Severity.HIGH]
        med_cats = [x["category"] for x in ordered if x["severity"] == Severity.MEDIUM]
        self.assertEqual(high_cats[:2], ["Security", "Runtime Error"])
        self.assertEqual(med_cats[0], "Logic Bug")

        # End-to-end scan check with high coupling/complexity + security + runtime error
        files = {
            "app.py": sample,
            **{f"c{i}.py": "from app import hub_fn\n" for i in range(6)},
        }
        repo = self._build_temp_repo(files)
        graph = build_graph(repo)
        graph["file_map"] = {rel: (repo / rel).read_text(encoding="utf-8") for rel in files}
        with patch("services.debt_detector.os.path.exists", return_value=True):
            report = analyze_debt(graph)

        high_report_cats = [f.category for f in report.findings if f.severity == Severity.HIGH]
        self.assertTrue(any(c in {"Security", "Runtime Error"} for c in high_report_cats))
        first_non_sec_runtime = next(
            (i for i, c in enumerate(high_report_cats) if c not in {"Security", "Runtime Error"}),
            len(high_report_cats),
        )
        for i, c in enumerate(high_report_cats):
            if c in {"Security", "Runtime Error"}:
                self.assertLess(i, first_non_sec_runtime)

        med_report_cats = [f.category for f in report.findings if f.severity == Severity.MEDIUM]
        first_non_logic = next(
            (i for i, c in enumerate(med_report_cats) if "logic" not in c.lower()),
            len(med_report_cats),
        )
        for i, c in enumerate(med_report_cats):
            if "logic" in c.lower():
                self.assertLess(i, first_non_logic)

    def test_instruction_mode_and_enriched_deterministic_guided_steps(self):
        """Guided Repair instruction_mode returns Ollama step-by-step instructions and rich fallback steps."""
        import json
        from services.repair_planner import generate_guided_repair_plan

        source = (
            "class Adapter:\n"
            "    def send(self, request, proxies=None):\n"
            "        proxy = proxies.get('http') if proxies else None\n"
            "        if proxy:\n"
            "            scheme = proxy.lower()\n"
            "            return f'{scheme}:{request}'\n"
            "        return request\n"
        )
        # 1. Enriched deterministic plan names signature & local symbols without dumping code
        plan = generate_guided_repair_plan(
            finding={
                "id": "bug-1",
                "file_name": "adapters.py",
                "title": "Duplicated Code Block",
                "category": "Duplicated Code",
                "severity": "Medium",
                "line_number": 4,
                "suggested_fix": "Extract proxy parsing into a shared helper.",
                "root_cause": "Proxy scheme logic duplicated across sessions.py and adapters.py.",
                "code_evidence": "if proxy:\n    scheme = proxy.lower()",
            },
            nodes=[{"id": "file:adapters.py"}, {"id": "file:sessions.py"}],
            edges=[{"source": "file:sessions.py", "target": "file:adapters.py", "edge_type": "import"}],
            file_sources={"adapters.py": source, "sessions.py": "from adapters import Adapter\n"},
        )
        self.assertGreaterEqual(len(plan.ordered_steps), 3)
        self.assertIn("Adapter.send", plan.ordered_steps[0].description)
        self.assertIn("1.", plan.ordered_steps[1].description)
        self.assertEqual(plan.ordered_steps[1].proposed_code, "")

        # 2. instruction_mode=True parses Ollama steps cleanly without compile-check brittleness
        req = AIRepairFixRequest(
            file_path="adapters.py",
            issue_title="Duplicated Code Block",
            issue_description="Duplicated proxy normalization block.",
            line_number=4,
            source_code=source,
            downstream_files=["sessions.py"],
            instruction_mode=True,
        )
        reply = RouterResponse(
            content=json.dumps({
                "target_line_range": "Lines 2-7",
                "explanation": "Extract shared proxy normalization while keeping Adapter.send signature unchanged.",
                "steps": [
                    {
                        "phase": "Prepare & Lock Contracts",
                        "title": "Keep Adapter.send signature stable",
                        "instruction": "1. Preserve `Adapter.send(self, request, proxies=None)`.\n2. Confirm `sessions.py` callers expect a string return.",
                        "reason": "Prevents breaking downstream imports.",
                        "risk": "Changing default proxies=None breaks positional calls.",
                    },
                    {
                        "phase": "Implement Core Fix",
                        "title": "Extract `_normalize_proxy` helper",
                        "instruction": "1. Create helper taking `proxies` and returning normalized scheme.\n2. Call it inside `Adapter.send` at Line 4 and in `sessions.py`.",
                        "reason": "Eliminates copy-paste drift.",
                        "risk": "Watch out for None proxies returning early.",
                    },
                ],
            }),
            model="ollama/qwen2.5-coder:3b",
            provider="Ollama",
            task_type=TaskType.CODE_REMEDIATION,
            strategy=OptimizationStrategy.BALANCED,
            fallback_used=False,
            latency_ms=35.0,
            estimated_cost=0.0,
        )
        with (
            patch("services.repair_planner.is_ollama_configured", return_value=True),
            patch("services.repair_planner.get_ollama_model", return_value="ollama/qwen2.5-coder:3b"),
            patch("services.repair_planner.route_and_generate", return_value=reply),
        ):
            res = generate_ai_guided_fix(req)

        self.assertTrue(res.success)
        self.assertEqual(res.model_used, "ollama/qwen2.5-coder:3b")
        self.assertEqual(len(res.instructions), 2)
        self.assertIn("_normalize_proxy", res.instructions[1].title)

    def test_inconsistent_returns_ignores_nested_mocks_and_complete_exit_paths(self):
        """Outer tests with inner returning mocks and full if/else/raise exits must not false-positive."""
        repo = self._build_temp_repo({
            "test_sample.py": (
                "def test_should_bypass_proxies_win_registry(ie_settings, proxy_val, override):\n"
                "    def QueryValueEx(key, value_name):\n"
                "        if key is ie_settings:\n"
                "            if value_name == 'ProxyEnable':\n"
                "                return [proxy_val]\n"
                "            elif value_name == 'ProxyOverride':\n"
                "                return [override]\n"
                "    assert callable(QueryValueEx)\n\n"
                "def resolve_port(flag):\n"
                "    if flag:\n"
                "        return 443\n"
                "    else:\n"
                "        return 80\n\n"
                "def require_token(token):\n"
                "    if token:\n"
                "        return token.strip()\n"
                "    raise ValueError('missing token')\n\n"
                "def stream_items(items):\n"
                "    for item in items:\n"
                "        yield item\n"
                "    return 'done'\n"
            )
        })
        graph = build_graph(repo)
        graph["file_map"] = {"test_sample.py": (repo / "test_sample.py").read_text(encoding="utf-8")}
        report = analyze_debt(graph)

        inconsistent_titles = {
            f.title for f in report.findings if "Inconsistent Return Types" in f.title
        }
        # Inner QueryValueEx truly falls off end after returning values -> flagged accurately
        self.assertIn("Inconsistent Return Types in `QueryValueEx`", inconsistent_titles)
        # Outer test, exhaustive if/else, raise-on-miss, and generators -> NOT false positives
        self.assertNotIn("Inconsistent Return Types in `test_should_bypass_proxies_win_registry`", inconsistent_titles)
        self.assertNotIn("Inconsistent Return Types in `resolve_port`", inconsistent_titles)
        self.assertNotIn("Inconsistent Return Types in `require_token`", inconsistent_titles)
        self.assertNotIn("Inconsistent Return Types in `stream_items`", inconsistent_titles)

    def test_unbound_local_analysis_respects_initialization_and_control_flow(self):
        """Only flag local reads that a feasible branch can reach before assignment."""
        source = (
            "def calculate_invoice(items, customer_type, coupon=None):\n"
            "    total = 0\n"
            "    for item in items:\n"
            "        total += item.get('price', 0) * item.get('quantity', 1)\n"
            "    if customer_type == 'premium':\n"
            "        total -= total * 0.10\n"
            "    elif customer_type == 'student':\n"
            "        total -= total * 0.05\n"
            "    elif customer_type == 'staff':\n"
            "        total -= total * 0.15\n"
            "    if coupon:\n"
            "        if coupon == 'SAVE10':\n"
            "            total -= total * 0.10\n"
            "        elif coupon == 'SAVE20':\n"
            "            total -= total * 0.20\n"
            "    tax = total * 0.18\n"
            "    shipping = 0 if total > 1000 else 79\n"
            "    grand_total = total + tax + shipping\n"
            "    if grand_total > 5000:\n"
            "        grand_total -= 100\n"
            "    return round(grand_total, 2)\n\n"
            "def genuinely_unbound(items):\n"
            "    if items:\n"
            "        total = 0\n"
            "    return total\n\n"
            "def assigned_on_both_paths(flag):\n"
            "    if flag:\n"
            "        result = 1\n"
            "    else:\n"
            "        result = 2\n"
            "    return result\n\n"
            "def named_expression_assigns_even_when_false(flag):\n"
            "    if (value := flag):\n"
            "        pass\n"
            "    return value\n\n"
            "def short_circuit_may_skip_assignment(flag):\n"
            "    flag and (value := 1)\n"
            "    return value\n\n"
            "def loop_target_may_be_unbound(items):\n"
            "    for item in items:\n"
            "        pass\n"
            "    return item\n"
        )
        repo = self._build_temp_repo({"invoice.py": source})
        graph = build_graph(repo)
        graph["file_map"] = {"invoice.py": source}
        report = analyze_debt(graph)
        unbound = [f for f in report.findings if "Potentially Unbound Local Variable" in f.title]

        self.assertEqual([f.title for f in unbound], [
            "Potentially Unbound Local Variable (`total`)",
            "Potentially Unbound Local Variable (`value`)",
            "Potentially Unbound Local Variable (`item`)",
        ])

    def test_weak_naming_with_earlier_function_preserves_target_line_name(self):
        """When an earlier function like `process` exists, weak naming still renames `do_stuff` to `handle_input`."""
        repo = self._build_temp_repo({
            "helpers.py": (
                "def process(items):\n"
                "    return [x for x in items]\n\n"
                "def do_stuff(a, b, c=None):\n"
                "    if c is None:\n"
                "        c = []\n"
                "    return c\n"
            )
        })
        graph = build_graph(repo)
        graph["file_map"] = {"helpers.py": (repo / "helpers.py").read_text(encoding="utf-8")}
        report = analyze_debt(graph)

        do_stuff_finding = next(
            f for f in report.findings if f.title == "Weak or Non-Descriptive Naming in Function `do_stuff`"
        )
        self.assertIn("`handle_input`", do_stuff_finding.suggested_fix)
        proposed_lines = (do_stuff_finding.proposed_code or "").splitlines()
        self.assertEqual(proposed_lines[0], "def process(items):")
        self.assertEqual(proposed_lines[do_stuff_finding.line_number - 1], "def handle_input(a, b, c=None):")


if __name__ == "__main__":
    unittest.main()
