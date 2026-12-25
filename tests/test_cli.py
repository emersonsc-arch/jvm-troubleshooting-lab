"""Testes de CLI/relatórios: smoke, JSON, códigos de saída."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from jvm_lab.cli import main

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def run_cli(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class CliTest(unittest.TestCase):
    def test_threaddump_markdown(self):
        code, out, _ = run_cli(
            ["threaddump", str(EXAMPLES / "thread-dump-deadlock.txt")]
        )
        self.assertEqual(code, 0)
        self.assertIn("Deadlock 1", out)
        self.assertIn("order-service-1", out)
        self.assertIn("Próximos passos", out)

    def test_threaddump_json_is_valid(self):
        code, out, _ = run_cli(
            ["threaddump", str(EXAMPLES / "thread-dump-deadlock.txt"),
             "--format", "json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["analysis"]["thread_count"], 13)
        self.assertEqual(len(payload["analysis"]["deadlocks"]), 1)
        self.assertTrue(payload["next_steps"])

    def test_fail_on_deadlock_exit_code(self):
        code, _, _ = run_cli(
            ["threaddump", str(EXAMPLES / "thread-dump-deadlock.txt"),
             "--fail-on-deadlock"]
        )
        self.assertEqual(code, 1)

    def test_gclog_markdown_and_json(self):
        code, out, _ = run_cli(["gclog", str(EXAMPLES / "gc.log")])
        self.assertEqual(code, 0)
        self.assertIn("Full GC: **2**", out)
        self.assertIn("Throughput estimado", out)

        code, out, _ = run_cli(
            ["gclog", str(EXAMPLES / "gc.log"), "--format", "json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["analysis"]["event_count"], 15)

    def test_fail_on_full_gc_exit_code(self):
        code, _, _ = run_cli(
            ["gclog", str(EXAMPLES / "gc.log"), "--fail-on-full-gc"]
        )
        self.assertEqual(code, 1)

    def test_compare_markdown(self):
        code, out, _ = run_cli(
            ["compare", str(EXAMPLES / "thread-dump-deadlock.txt"),
             str(EXAMPLES / "thread-dump-depois.txt")]
        )
        self.assertEqual(code, 0)
        self.assertIn("Suspeitas de travamento", out)
        self.assertIn("http-nio-8080-exec-1", out)

    def test_missing_file_exit_2(self):
        code, _, err = run_cli(["threaddump", "/nao/existe/dump.txt"])
        self.assertEqual(code, 2)
        self.assertIn("não encontrado", err)

    def test_unparseable_file_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lixo.txt"
            path.write_text("isto não é um thread dump\n", encoding="utf-8")
            code, _, err = run_cli(["threaddump", str(path)])
            self.assertEqual(code, 2)
            self.assertIn("nenhuma thread", err)

            code, _, err = run_cli(["gclog", str(path)])
            self.assertEqual(code, 2)
            self.assertIn("nenhum evento", err)

    def test_output_to_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "relatorio.md"
            code, out, _ = run_cli(
                ["gclog", str(EXAMPLES / "gc.log"), "--output", str(target)]
            )
            self.assertEqual(code, 0)
            self.assertEqual(out, "")
            self.assertIn("GC log", target.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
