import json
import os
import unittest
from unittest.mock import patch

from services.debt_detector import GraphPayload, Severity, analyze_debt


class TestDebtDetector(unittest.TestCase):
    def setUp(self):
        self.sample_payload = GraphPayload(
            nodes=[
                {"id": "file:a.py", "type": "file", "data": {"kind": "file", "path": "a.py"}},
                {"id": "file:b.py", "type": "file", "data": {"kind": "file", "path": "b.py"}},
            ],
            edges=[
                {"id": "e1", "source": "file:a.py", "target": "file:b.py", "data": {"kind": "import"}},
                {"id": "e2", "source": "file:b.py", "target": "file:a.py", "data": {"kind": "import"}},
            ],
            files=["a.py", "b.py"],
            file_map={
                "a.py": "import b\nstripe_live_key = 'rk_live_9876543210'\n",
                "b.py": "import a\ndef helper():\n    return 1\n",
            },
        )

    @patch.dict(os.environ, {"GEMINI_API_KEY": "real-test-gemini-key"}, clear=False)
    @patch("services.debt_detector.generate_completion")
    def test_llm_driven_detection_and_fix_generation(self, mock_complete):
        llm_response_payload = {
            "findings": [
                {
                    "file_name": "a.py",
                    "title": "Exposed Stripe Credential",
                    "description": "Live credential literal stored directly in a.py.",
                    "severity": "High",
                    "category": "Security",
                    "line_number": 2,
                    "suggested_fix": "Load stripe_live_key from environment variables.",
                    "dependencies": ["b.py"],
                    "proposed_code": "import os\nimport b\nstripe_live_key = os.getenv('STRIPE_LIVE_KEY', '')\n",
                    "blast_radius": "Affects b.py which imports a.py",
                    "remediation_steps": [
                        {
                            "phase": "Externalize Secret",
                            "action": "Move credential to environment variable",
                            "details": "Use os.getenv('STRIPE_LIVE_KEY', '') and rotate the exposed key.",
                        }
                    ],
                },
                {
                    "file_name": "a.py",
                    "title": "Mutual Import Cycle between a.py and b.py",
                    "description": "a.py and b.py import each other at module top level.",
                    "severity": "High",
                    "category": "Architecture",
                    "line_number": 1,
                    "suggested_fix": "Extract shared logic or defer import inside functions.",
                    "dependencies": ["a.py", "b.py"],
                    "proposed_code": "def use_b():\n    import b\n    return b.helper()\n",
                    "blast_radius": "Impacts startup initialization of a.py and b.py",
                    "remediation_steps": [
                        {
                            "phase": "Break Cycle",
                            "action": "Defer import into function scope",
                            "details": "Import b inside the function that needs it instead of at module level.",
                        }
                    ],
                },
            ]
        }
        mock_complete.return_value = {
            "content": json.dumps(llm_response_payload),
            "model": "gemini/gemini-1.5-flash",
            "fallback_used": False,
        }

        report = analyze_debt(self.sample_payload)

        self.assertTrue(mock_complete.called)
        self.assertEqual(report.model, "gemini/gemini-1.5-flash")
        self.assertFalse(report.fallback_used)
        self.assertEqual(report.summary_counts["High"], 2)
        self.assertEqual(report.findings[0].title, "Exposed Stripe Credential")
        self.assertIn("os.getenv", report.findings[0].proposed_code)
        self.assertEqual(report.findings[1].structured_plan.blast_radius, "Impacts startup initialization of a.py and b.py")
        # Ensure LLM prompt included the detected cycle and numbered source code
        sent_prompt = mock_complete.call_args[0][0]
        self.assertIn("detected_import_cycles", sent_prompt)
        self.assertIn("2: stripe_live_key", sent_prompt)

    @patch.dict(
        os.environ,
        {"GEMINI_API_KEY": "your-gemini-key", "OPENAI_API_KEY": "sk-your-openai-key", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": ""},
        clear=False,
    )
    def test_fallback_without_hardcoded_secret_or_fake_code_edits(self):
        report = analyze_debt(self.sample_payload)
        self.assertTrue(report.fallback_used)
        self.assertEqual(report.model, "Static AST Fallback")
        # Graph cycle is still structurally flagged without hardcoded fake code rewrites
        titles = [f.title for f in report.findings]
        self.assertTrue(any("Circular Import Cycle" in t for t in titles))
        # No hardcoded SECRET_KEYWORDS finding or fake commented-out code edit
        self.assertFalse(any("Hardcoded Secret" in t for t in titles))
        for finding in report.findings:
            if finding.proposed_code:
                self.assertNotIn("[ArchiteX Fix] Resolved circular import", finding.proposed_code)

    @patch.dict(
        os.environ,
        {"GEMINI_API_KEY": "your-gemini-key", "OPENAI_API_KEY": "sk-your-openai-key", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": ""},
        clear=False,
    )
    def test_fallback_catches_static_ast_issues_accurately(self):
        code = (
            "from math import *\n"
            "def div_var(b):\n"
            "    x = 0\n"
            "    return b / x\n"
            "def div_expr(b):\n"
            "    return b / (5 - 5)\n"
            "def div_conditional_safe(b, flag):\n"
            "    x = 0\n"
            "    if flag:\n"
            "        x = 2\n"
            "    return b / x\n"
            "def kw_mutable(*, items=[], cache=dict()):\n"
            "    return items\n"
            "def swallowed():\n"
            "    try:\n"
            "        div_var(1)\n"
            "    except Exception:\n"
            "        pass\n"
            "def last_element(nums):\n"
            "    return nums[len(nums)]\n"
            "def mixed(flag):\n"
            "    if flag:\n"
            "        return 1\n"
            "    return\n"
            "def dead():\n"
            "    return 1\n"
            "    x = 2\n"
            "def bad_assert(a, b):\n"
            "    assert (a == b, 'mismatch')\n"
        )
        payload = GraphPayload(
            nodes=[{"id": "file:checks.py", "type": "file", "data": {"kind": "file", "path": "checks.py"}}],
            edges=[],
            files=["checks.py"],
            file_map={"checks.py": code},
        )
        report = analyze_debt(payload)
        self.assertTrue(report.fallback_used)

        titles_with_lines = [(f.title, f.line_number) for f in report.findings]
        titles = [t for t, _ in titles_with_lines]

        # Variable div-by-zero (line 4) and expression div-by-zero (line 6), but NOT line 11
        div_lines = [ln for t, ln in titles_with_lines if "Division by Zero" in t]
        self.assertIn(4, div_lines)
        self.assertIn(6, div_lines)
        self.assertNotIn(11, div_lines)

        # kw_defaults & dict() constructor mutable defaults
        mutable_findings = [t for t in titles if "Mutable Default Argument" in t]
        self.assertEqual(len(mutable_findings), 2)

        # Swallowed Exception (`except Exception: pass`)
        self.assertTrue(any("Silently Swallowed Exception" in t and "Exception" in t for t in titles))

        # Out-of-bounds nums[len(nums)]
        self.assertTrue(any("Out-of-Bounds Index Access" in t for t in titles))

        # Mixed returns, unreachable code, always-true tuple assert, wildcard import
        self.assertTrue(any("Inconsistent Return Statements" in t for t in titles))
        self.assertTrue(any("Unreachable Code Detected" in t for t in titles))
        self.assertTrue(any("Always-True Tuple Assertion" in t for t in titles))
        self.assertTrue(any("Wildcard Import" in t for t in titles))

    @patch.dict(
        os.environ,
        {"GEMINI_API_KEY": "real-test-gemini-key", "DEBT_BATCH_MAX_CHARS": "1200"},
        clear=False,
    )
    @patch("services.debt_detector.generate_completion")
    def test_large_file_chunking_compact_patch_and_cross_batch_context(self, mock_complete):
        # 420-line file (would previously be cut off after line 300)
        long_lines = [f"val_{i} = {i}" for i in range(1, 419)]
        long_lines.append("secret_token = 'tok_live_987654321'")  # line 419
        long_lines.append("def compute():\n    return val_1")     # lines 420-421
        long_source = "\n".join(long_lines) + "\n"

        helper_source = "def helper_fn(x):\n    return x / 0\n"

        payload = GraphPayload(
            nodes=[
                {"id": "file:long_mod.py", "type": "file", "data": {"kind": "file", "path": "long_mod.py"}},
                {"id": "file:helper.py", "type": "file", "data": {"kind": "file", "path": "helper.py"}},
            ],
            edges=[
                {"id": "e1", "source": "file:long_mod.py", "target": "file:helper.py", "data": {"kind": "import"}},
            ],
            files=["long_mod.py", "helper.py"],
            file_map={"long_mod.py": long_source, "helper.py": helper_source},
        )

        def side_effect(prompt, **kwargs):
            # Every batch must receive global import_graph and repo_symbol_index
            self.assertIn("repo_symbol_index", prompt)
            self.assertIn("long_mod.py", prompt)
            self.assertIn("helper.py", prompt)
            if "419: secret_token" in prompt:
                return {
                    "content": json.dumps({
                        "findings": [{
                            "file_name": "long_mod.py#lines_276_421",
                            "title": "Exposed Secret Below Line 300",
                            "description": "Secret literal found at line 419.",
                            "severity": "High",
                            "category": "Security",
                            "line_number": 419,
                            "suggested_fix": "Use os.getenv('SECRET_TOKEN').",
                            "dependencies": [],
                            "patch": {
                                "start_line": 419,
                                "end_line": 419,
                                "replacement": "secret_token = os.getenv('SECRET_TOKEN', '')",
                            },
                            "blast_radius": "Isolated",
                            "remediation_steps": [],
                        }]
                    }),
                    "model": "gemini/gemini-3-flash-preview",
                    "fallback_used": False,
                }
            if "helper.py" in prompt and "helper_fn" in prompt and "1: def helper_fn" in prompt:
                raise RuntimeError("Simulated batch error for helper.py")
            return {"content": json.dumps({"findings": []}), "model": "gemini/gemini-3-flash-preview", "fallback_used": False}

        mock_complete.side_effect = side_effect
        report = analyze_debt(payload)

        # Must have invoked LLM across multiple batches/chunks
        self.assertGreaterEqual(mock_complete.call_count, 2)

        # Line 419 issue detected and canonical file_name restored
        secret_findings = [f for f in report.findings if f.file_name == "long_mod.py" and f.line_number == 419]
        self.assertEqual(len(secret_findings), 1)
        # Full 421-line proposed_code reconstructed cleanly from compact 1-line patch
        reconstructed = secret_findings[0].proposed_code
        self.assertIsNotNone(reconstructed)
        self.assertIn("val_1 = 1", reconstructed)
        self.assertIn("secret_token = os.getenv('SECRET_TOKEN', '')", reconstructed)
        self.assertIn("def compute():", reconstructed)

        # Failed helper.py batch gracefully fell back to _FallbackStructuralAuditor (caught `x / 0`)
        self.assertTrue(report.fallback_used)
        self.assertTrue(any(f.file_name == "helper.py" and "Division by Zero" in f.title for f in report.findings))

    @patch.dict(
        os.environ,
        {"GEMINI_API_KEY": "your-gemini-key", "OPENAI_API_KEY": "sk-your-openai-key", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": ""},
        clear=False,
    )
    def test_calls_inherits_blast_radius_more_than_20_cycles_and_context_aware_rules(self):
        # 1. Verify >20 cycles are not truncated
        from services.debt_detector import _detect_import_cycles, _has_configured_llm_key

        adj = {f"m{i}.py": {f"n{i}.py"} for i in range(25)}
        for i in range(25):
            adj[f"n{i}.py"] = {f"m{i}.py"}
        cycles = _detect_import_cycles(adj)
        self.assertEqual(len(cycles), 25)

        # 2. Verify Ollama / other LiteLLM providers are recognized
        with patch.dict(os.environ, {"PRIMARY_LLM_MODEL": "ollama/llama3"}, clear=False):
            self.assertTrue(_has_configured_llm_key())

        # 3. Verify calls & inherits edges propagate to downstream_dependencies and context-aware fallback skips __init__.py
        payload = GraphPayload(
            nodes=[
                {"id": "file:base.py", "type": "file", "data": {"kind": "file", "path": "base.py"}},
                {"id": "file:child.py", "type": "file", "data": {"kind": "file", "path": "child.py"}},
                {"id": "file:pkg/__init__.py", "type": "file", "data": {"kind": "file", "path": "pkg/__init__.py"}},
                {"id": "file:tests/test_app.py", "type": "file", "data": {"kind": "file", "path": "tests/test_app.py"}},
            ],
            edges=[
                {"id": "e1", "source": "file:child.py", "target": "file:base.py", "data": {"kind": "inherits"}},
                {"id": "e2", "source": "file:tests/test_app.py", "target": "file:base.py", "data": {"kind": "calls"}},
            ],
            files=["base.py", "child.py", "pkg/__init__.py", "tests/test_app.py"],
            file_map={
                "base.py": "def f(items=[]):\n    return items\n",
                "child.py": "class Child:\n    pass\n",
                "pkg/__init__.py": "from .core import *\n",
                "tests/test_app.py": "def test_eval():\n    eval('1+1')\n",
            },
        )
        report = analyze_debt(payload)
        self.assertTrue(report.fallback_used)
        self.assertIsNotNone(report.fallback_reason)

        # __init__.py wildcard import must NOT be flagged
        self.assertFalse(any(f.file_name == "pkg/__init__.py" for f in report.findings))

        # eval() inside tests/test_app.py must be downgraded to Low
        test_eval = [f for f in report.findings if f.file_name == "tests/test_app.py"]
        self.assertEqual(len(test_eval), 1)
        self.assertEqual(test_eval[0].severity, Severity.LOW)

        # base.py finding must include child.py (inherits) & tests/test_app.py (calls) in downstream blast radius
        base_finding = next(f for f in report.findings if f.file_name == "base.py")
        self.assertIn("child.py", base_finding.structured_plan.downstream_dependencies)
        self.assertIn("tests/test_app.py", base_finding.structured_plan.downstream_dependencies)


if __name__ == "__main__":
    unittest.main()
