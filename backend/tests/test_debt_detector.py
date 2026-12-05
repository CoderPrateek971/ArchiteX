import os
import shutil
import tempfile
import unittest
from pathlib import Path

from database import ledger
from services.ast_parser import build_graph
from services.debt_detector import Severity, analyze_debt
from services.repair_engine import apply_automatic_repair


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


if __name__ == "__main__":
    unittest.main()
