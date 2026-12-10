import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree as ET

from app import (Handler, classify_failure, _output, Store, change_overlap, check_branches, cli, report_junit, report_markdown, run_command,
                 validate_annotations, validate_timeout)

PY = sys.executable.replace("\\", "/")


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(root: Path) -> Path:
    """A repository where each branch passes alone and the merge fails."""
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "config", "--local", "user.email", "test@example.com")
    git(repo, "config", "--local", "user.name", "Test")
    (repo / "config.py").write_text("RATE = 1\n", encoding="utf-8")
    (repo / "pricing.py").write_text("from config import RATE\n\n\ndef price(x):\n    return x * RATE\n", encoding="utf-8")
    (repo / "notes.txt").write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "branch", "-M", "main")
    git(repo, "checkout", "-qb", "rate")
    (repo / "config.py").write_text("RATE = 2\n", encoding="utf-8")
    (repo / "test_rate.py").write_text("import unittest\nfrom pricing import price\nclass T(unittest.TestCase):\n    def test_rate(self):\n        self.assertEqual(price(1), 2)\n", encoding="utf-8")
    (repo / "notes.txt").write_text("ONE\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "double the rate")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "price-test")
    (repo / "test_price.py").write_text("import unittest\nfrom pricing import price\nclass T(unittest.TestCase):\n    def test_price(self):\n        self.assertEqual(price(3), 3)\n", encoding="utf-8")
    (repo / "notes.txt").write_text("one\ntwo\nTHREE\nfour\nfive\nsix\nseven\neight\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "pin the price")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "docs")
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "docs")
    git(repo, "checkout", "-q", "main")
    return repo


class FeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.repo = make_repo(cls.root)
        cls.report = check_branches(str(cls.repo), "rate", "price-test", f"{PY} -m unittest discover -v", 60)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_check_confirms_the_interaction_with_durations(self):
        self.assertEqual(self.report["summary"]["confirmed"], 1)
        self.assertEqual([r["status"] for r in self.report["runs"]], ["passed", "passed", "failed"])
        self.assertTrue(all(isinstance(r["duration_ms"], int) for r in self.report["runs"]))
        self.assertEqual(self.report["environment"]["timeout_seconds"], 60)

    def test_markdown_and_junit_exports(self):
        md = report_markdown(self.report, {"test_command": "unittest", "notes": "rate change needs a migration"})
        self.assertIn("## MergeProof: Confirmed Conflict", md)
        self.assertIn("| Combined | test_failure |", md)
        self.assertIn("rate change needs a migration", md)
        suite = ET.fromstring(report_junit(self.report))
        self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("errors")), ("4", "1", "0"))
        self.assertIsNotNone(suite.find("testcase[@name='no merge interaction between the two changes']/failure"))

    def test_overlap_preview(self):
        repo = {"id": "r", "path": str(self.repo)}
        result = change_overlap(repo, "rate", "price-test")
        self.assertEqual(result["risk"], "high")
        self.assertEqual([f["file"] for f in result["shared_files"]], ["notes.txt"])
        self.assertIn("config.py", result["only_a"])
        self.assertEqual(change_overlap(repo, "rate", "docs")["risk"], "low")

    def test_cli_exit_codes_and_files(self):
        out = self.root / "out"
        out.mkdir(exist_ok=True)
        command = f"{PY} -m unittest discover -v"
        # confirmed conflict -> 1, with Markdown and JUnit written
        code = cli(["check", "--repo", str(self.repo), "--a", "rate", "--b", "price-test", "--command", command,
                    "--junit", str(out / "j.xml"), "--markdown", str(out / "r.md")])
        self.assertEqual(code, 1)
        self.assertIn("Confirmed Conflict", (out / "r.md").read_text(encoding="utf-8"))
        self.assertEqual(ET.parse(out / "j.xml").getroot().get("failures"), "1")
        # a branch without tests is inconclusive, never "no conflict" -> 2
        self.assertEqual(cli(["check", "--repo", str(self.repo), "--a", "rate", "--b", "docs", "--command", command]), 2)
        # bad input -> 2
        self.assertEqual(cli(["check", "--repo", str(self.repo), "--a", "rate", "--b", "rate"]), 2)
        self.assertEqual(cli(["overlap", "--repo", str(self.repo), "--a", "rate", "--b", "price-test"]), 0)

    def test_coloured_runner_output_is_still_classified(self):
        coloured = "\x1b[31mAssertionError\x1b[0m: \x1b[35m6 != 3\x1b[0m\nRan 2 tests\n\x1b[1;31mFAILED\x1b[0m (\x1b[1;31mfailures=1\x1b[0m)"
        self.assertEqual(classify_failure(coloured), "test_failure")
        self.assertEqual(_output(coloured.encode()), "AssertionError: 6 != 3\nRan 2 tests\nFAILED (failures=1)")

    def test_a_run_without_tests_is_not_a_pass(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        run = run_command(empty, f"{PY} -c \"print('Ran 0 tests in 0.000s'); print('OK')\"")
        self.assertEqual((run["status"], run["result_type"], run["zero_tests"]), ("no_tests", "no_tests", True))
        self.assertEqual(run_command(empty, f"{PY} -c \"print('built')\"")["status"], "passed")

    def test_validation_helpers(self):
        self.assertEqual(validate_timeout("120"), 120)
        for bad in (0, 4, 3601, "x", True, 2.5):
            with self.assertRaises(ValueError):
                validate_timeout(bad)
        self.assertEqual(validate_annotations({"tags": [" Hotfix ", "hotfix"]}, partial=True), {"tags": ["hotfix"]})
        with self.assertRaises(ValueError):
            validate_annotations({}, partial=True)
        self.assertIn("duration_ms", run_command(self.root, f"{PY} -c pass"))


class FeatureApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        class TestHandler(Handler):
            pass

        TestHandler.store = Store(self.root / "data.json")
        TestHandler.worker = None
        self.handler = TestHandler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if self.handler.worker is not None:
            self.handler.worker.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, payload=None, raw=False):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        body = json.dumps(payload).encode() if payload is not None else (b"{}" if method in ("POST", "PATCH") else None)
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, (data if raw else json.loads(data))

    def test_annotations_timeout_delete_and_export(self):
        repo = make_repo(self.root)
        status, saved = self.call("POST", "/api/repositories", {"path": str(repo)})
        self.assertEqual(status, 201)
        status, inv = self.call("POST", "/api/investigations", {"repository_id": saved["id"], "branch_a": "rate", "branch_b": "docs",
                                                                 "test_command": "python -m unittest", "timeout_seconds": 90, "tags": ["Release"]})
        self.assertEqual((status, inv["timeout_seconds"], inv["tags"]), (201, 90, ["release"]))
        self.assertEqual(self.call("POST", "/api/investigations", {"repository_id": saved["id"], "branch_a": "rate", "branch_b": "docs", "timeout_seconds": 1})[0], 400)

        status, patched = self.call("PATCH", f"/api/investigations/{inv['id']}", {"notes": "check with payments"})
        self.assertEqual((status, patched["notes"]), (200, "check with payments"))

        status, overlap = self.call("GET", f"/api/repositories/{saved['id']}/overlap?branch_a=rate&branch_b=price-test")
        self.assertEqual((status, overlap["risk"]), (200, "high"))

        self.assertEqual(self.call("DELETE", f"/api/repositories/{saved['id']}")[0], 409)
        status, export = self.call("GET", "/api/export")
        self.assertEqual(status, 200)
        self.assertEqual(len(export["investigations"]), 1)

        status, deleted = self.call("DELETE", f"/api/repositories/{saved['id']}?force=1")
        self.assertEqual((status, deleted["investigations"]), (200, 1))
        self.assertEqual(self.call("GET", f"/api/investigations/{inv['id']}")[0], 404)
        self.assertEqual(self.call("DELETE", "/api/repositories/sample")[0], 400)

    def test_matrix_on_sample_and_report_exports(self):
        status, result = self.call("POST", "/api/repositories/sample/matrix", {"branches": ["change_a", "change_b"], "start": False})
        self.assertEqual((status, result["count"]), (201, 1))
        self.assertEqual(self.call("POST", "/api/repositories/sample/matrix", {"branches": ["change_a"]})[0], 400)
        inv = result["created"][0]
        self.call("POST", f"/api/investigations/{inv['id']}/start")
        self.handler.get_worker().jobs.join()
        status, item = self.call("GET", f"/api/investigations/{inv['id']}")
        self.assertEqual(item["status"], "completed")
        status, md = self.call("GET", f"/api/reports/{item['report_id']}/markdown", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"Confirmed Conflict", md)
        status, xml = self.call("GET", f"/api/reports/{item['report_id']}/junit?download=1", raw=True)
        self.assertEqual(ET.fromstring(xml).get("failures"), "1")
        self.assertEqual(self.call("DELETE", f"/api/investigations/{inv['id']}")[1]["reports"], 1)


if __name__ == "__main__":
    unittest.main()
