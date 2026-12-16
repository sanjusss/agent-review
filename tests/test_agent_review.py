"""在临时项目中验证审核运行器；所有模型命令均由本地程序模拟。"""

import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "agent-review.sh"
MOCK = ROOT / "tests" / "mock_cli.py"
BOTH = "review_enabled = true\nsummary_enabled = true\n"


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-review-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "a.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("opencode", "codex", "kimi", "cursor-agent", "agy", "devin"):
            (self.bin / name).symlink_to(MOCK)
        self.tmpdir = self.root / "runs"
        self.tmpdir.mkdir()
        self.config = self.root / "models.ini"
        self.config.write_text(f"""[a]
model = mock/a
backend = opencode
{BOTH}[b]
model = mock/b
backend = codex
{BOTH}[c]
model = mock/c
backend = kimi
{BOTH}[d]
model = mock/d
backend = cursor
{BOTH}[e]
model = mock/e
backend = agycli
{BOTH}[f]
model = mock/f
backend = devin
{BOTH}[summarizer]
model = a
""", encoding="utf-8")
        self.control = self.root / "control.json"
        self.log = self.root / "calls.jsonl"
        self.child_pid = self.root / "child.pid"
        self.set_rules({})
        self.env = os.environ.copy()
        self.env.update({"PATH": str(self.bin) + os.pathsep + self.env["PATH"], "TMPDIR": str(self.tmpdir),
                         "MOCK_LOG": str(self.log), "MOCK_CONTROL": str(self.control),
                         "MOCK_CHILD_PID": str(self.child_pid), "OPENCODE_SERVER_PASSWORD": "mock-not-a-secret"})
        self.env.pop("AGENT_REVIEW_CONFIG", None)
        self.env.pop("AGENT_REVIEW_MODEL", None)
        self.env.pop("AGENT_REVIEW_ROLE", None)

    def set_rules(self, rules):
        self.control.write_text(json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8")

    def command(self, args, defaults=True):
        command = ["bash", str(ENTRY), "--config", str(self.config)]
        if defaults:
            command += ["--review-models", "a b", "--review-timeout", "5s", "--summary-timeout", "3s"]
        return command + list(args)

    def invoke(self, *args, defaults=True, timeout=30):
        return subprocess.run(self.command(args, defaults), cwd=self.project, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)

    def calls(self, kind=None):
        rows = []
        if self.log.exists():
            with self.log.open(encoding="utf-8") as stream:
                fcntl.flock(stream, fcntl.LOCK_SH)
                rows = [json.loads(line) for line in stream if line.strip()]
        return [row for row in rows if kind is None or row["request"]["kind"] == kind]

    def result(self, process, code=0, status=None):
        self.assertEqual(process.returncode, code, process.stdout)
        paths = re.findall(r"临时目录(?:保留于)?[：:]\s*(.+)", process.stdout)
        self.assertTrue(paths, process.stdout)
        run_dir = Path(paths[0].strip())
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        if status is not None:
            self.assertEqual(data["status"], status, process.stdout)
        return run_dir, data

    def test_default_report_is_unique_and_uses_tmpdir(self):
        first, data1 = self.result(self.invoke("审核代码"), status="complete")
        second, data2 = self.result(self.invoke("审核代码"), status="complete")
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, self.tmpdir)
        self.assertEqual(Path(data1["report_path"]), first / "report.md")
        self.assertEqual(Path(data2["report_path"]), second / "report.md")
        self.assertTrue((first / "report.md").is_file())
        self.assertEqual(len(self.calls("review")), 4)
        self.assertEqual(len(self.calls("summary")), 2)
        self.assertEqual(data1["version"], 3)

    def test_legacy_positionals_and_relative_report(self):
        report = self.project / "reports" / "review.md"
        _, data = self.result(self.invoke("审核代码", "reports/review.md"), status="complete")
        self.assertEqual(Path(data["report_path"]), report)
        self.assertTrue(report.read_text(encoding="utf-8").strip())

    def test_list_models_and_help_do_not_start_models(self):
        listed = self.invoke("--list-models", defaults=False)
        self.assertEqual(listed.returncode, 0, listed.stdout)
        for backend in ("opencode", "codex", "kimi", "cursor", "agycli", "devin"):
            self.assertIn(backend, listed.stdout)
        help_result = self.invoke("--help", defaults=False)
        self.assertEqual(help_result.returncode, 0, help_result.stdout)
        for option in ("--review-timeout", "--summary-timeout", "--review-models", "--summarizer-model"):
            self.assertIn(option, help_result.stdout)
        for option in ("--checkpoint", "--resume", "--task-file"):
            self.assertNotIn(option, help_result.stdout)
        self.assertEqual(self.calls(), [])

    def test_invalid_and_missing_time_arguments_fail_before_launch(self):
        for invalid in ("0", "-1", "0s", "1.5h", "20x", "99999999999999999999999999999999999999h"):
            with self.subTest(invalid=invalid):
                result = self.invoke("--review-timeout", invalid, "审核代码", defaults=False)
                self.assertNotEqual(result.returncode, 0, result.stdout)
        for option in ("--review-timeout", "--summary-timeout"):
            with self.subTest(option=option):
                result = self.invoke(option, defaults=False)
                self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.calls(), [])

    def test_supported_time_units(self):
        for duration in ("3", "3s", "1m", "1h"):
            with self.subTest(duration=duration):
                self.result(self.invoke("--review-models", "a", "--review-timeout", duration,
                                        "--summary-timeout", duration, "审核代码", defaults=False), status="complete")

    def test_all_backends_receive_same_content(self):
        self.result(self.invoke("--review-models", "a b c d e f", "审核代码"), status="complete")
        rows = self.calls("review")
        self.assertEqual(len(rows), 6)
        self.assertEqual({row["request"]["model"] for row in rows}, set("abcdef"))
        result_files = {row["result_file"] for row in rows}
        self.assertEqual(len(result_files), 6)
        prompts = {row["request"]["prompt"].replace(row["result_file"], "<RESULT_FILE>")
                   .replace(str(Path(row["result_file"]).parent.parent / "input" / "prompt.txt"), "<PROMPT_FILE>")
                   for row in rows}
        self.assertEqual(len(prompts), 1)
        self.assertIn("审核代码", prompts.pop())
        self.assertTrue(all(row["cwd"] == str(self.project) for row in rows))
        by_model = {row["request"]["model"]: row for row in rows}
        argv = {model: row["argv"] for model, row in by_model.items()}
        for model in ("b", "c", "d", "e"):
            result_dir = str(Path(by_model[model]["result_file"]).parent)
            self.assertIn("--add-dir", argv[model])
            self.assertEqual(argv[model][argv[model].index("--add-dir") + 1], result_dir)
        self.assertNotIn("-o", argv["b"])
        self.assertNotIn("-s", argv["b"])
        self.assertIn('default_permissions="agent_review"', argv["b"])
        self.assertTrue(any("permissions.agent_review=" in arg and str(Path(by_model["b"]["result_file"]).parent) in arg
                            for arg in argv["b"]))
        self.assertIn("--prompt", argv["c"])
        self.assertIn("--workspace", argv["d"])
        self.assertEqual(argv["e"][argv["e"].index("--mode") + 1], "accept-edits")
        self.assertIn("--print-timeout", argv["e"])
        self.assertIn("--respect-workspace-trust", argv["f"])
        self.assertIn("--permission-mode", argv["f"])
        self.assertEqual(argv["f"][argv["f"].index("--permission-mode") + 1], "dangerous")
        agy_limit = argv["e"][argv["e"].index("--print-timeout") + 1]
        match = re.fullmatch(r"(\d+)([smh]?)", agy_limit)
        self.assertIsNotNone(match, agy_limit)
        seconds = int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, 5)
        opencode = by_model["a"]
        self.assertIsNotNone(opencode["opencode_config"])
        opencode_cfg = json.loads(opencode["opencode_config"])
        a_result_dir = str(Path(opencode["result_file"]).parent)
        self.assertEqual(opencode_cfg["agent"]["code-reviewer"]["permission"]["edit"],
                         {"*": "deny", f"{a_result_dir}/*": "allow"})
        self.assertFalse(opencode["server_password_set"])

    def test_prompt_asks_for_free_text_without_json_protocol(self):
        self.result(self.invoke("审核代码"), status="complete")
        review_prompt = self.calls("review")[0]["request"]["prompt"]
        self.assertNotIn("AGENT_REVIEW_JSON", review_prompt)
        self.assertNotIn("run_id", review_prompt)
        self.assertIn("不要输出 JSON", review_prompt)
        self.assertIn("严重程度", review_prompt)
        self.assertIn("本次结果文件（唯一可写路径）：", review_prompt)
        summary_prompt = self.calls("summary")[0]["request"]["prompt"]
        self.assertIn("汇总", summary_prompt)
        self.assertIn("模型 a", summary_prompt)
        self.assertIn("重新读取本次结果文件逐项自检", summary_prompt)
        self.assertIn("本次结果文件（唯一可写路径）：", summary_prompt)
        self.assertNotIn("AGENT_REVIEW_JSON", summary_prompt)
        self.assertIn("未产出正文的模型：无", summary_prompt)
        self.assertIn("不要为了核实", summary_prompt)
        self.assertIn("按严重程度", summary_prompt)
        self.assertNotIn("所有模型", review_prompt)
        self.assertIn("本次提示词文件（只读）：", review_prompt)
        self.assertIn("无实际影响的代码风格偏好", review_prompt)
        self.assertNotIn("无效缺陷", review_prompt)

    def test_every_backend_can_summarize(self):
        for model in "abcdef":
            with self.subTest(model=model):
                run, _ = self.result(self.invoke("--summarizer-model", model, "审核代码"), status="complete")
                self.assertIn("汇总结论", (run / "report.md").read_text(encoding="utf-8"))
        self.assertEqual({row["request"]["model"] for row in self.calls("summary")}, set("abcdef"))

    def test_empty_output_fails_without_report(self):
        self.set_rules({"review": {"mode": "empty"}})
        run, _ = self.result(self.invoke("--review-models", "a", "审核代码"), code=1, status="failed")
        self.assertEqual(len(self.calls("review")), 2)
        self.assertFalse((run / "report.md").exists())
        self.assertEqual(self.calls("summary"), [])

    def test_backend_failure_is_retried_once(self):
        self.set_rules({"review:a": [{"mode": "fail"}, {}]})
        _, data = self.result(self.invoke("--review-models", "a", "审核代码"), status="complete")
        attempts = data["models"]["m1"]["attempts"]
        self.assertEqual([item["ok"] for item in attempts], [False, True])
        self.assertEqual(attempts[0]["rc"], 7)
        self.assertEqual(len(self.calls("review")), 2)

    def test_one_model_failure_marks_partial(self):
        self.set_rules({"review:b": {"mode": "empty"}})
        run, data = self.result(self.invoke("审核代码"), status="partial")
        self.assertEqual(data["models"]["m2"]["status"], "failed")
        report = (run / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("模型 b", report)
        self.assertIn("汇总结论", report)
        summary_prompt = self.calls("summary")[0]["request"]["prompt"]
        self.assertIn("模型 a", summary_prompt)
        self.assertNotIn("### 模型 b", summary_prompt)
        self.assertIn("未产出正文的模型：b（未生成结果文件）", summary_prompt)

    def test_summary_failure_does_not_replace_old_report(self):
        report = self.project / "report.md"
        for mode in ("fail", "empty", "write_then_fail"):
            with self.subTest(mode=mode):
                report.write_text("原有报告，不应替换\n", encoding="utf-8")
                self.set_rules({"summary": {"mode": mode}})
                before = len(self.calls("summary"))
                process = self.invoke("审核代码", str(report))
                _, data = self.result(process, code=2, status="summary_failed")
                self.assertEqual(report.read_text(encoding="utf-8"), "原有报告，不应替换\n")
                self.assertEqual(len(self.calls("summary")) - before, 1)
                self.assertIn("审核状态：summary_failed", process.stdout)
                self.assertIn("调用方需直接读取以下审核结果", process.stdout)
                for model in data["models"].values():
                    self.assertIn(model["answer"], process.stdout)
                    self.assertTrue(Path(model["answer"]).is_file())
                self.assertFalse(data["summary"]["complete"])
                self.assertTrue(data["summary"]["error"])

    def test_summary_timeout_does_not_publish(self):
        self.set_rules({"summary": {"mode": "sleep"}})
        run, data = self.result(self.invoke("--summary-timeout", "1s", "审核代码"), code=2, status="summary_failed")
        self.assertFalse((run / "report.md").exists())
        self.assertEqual(len(self.calls("review")), 2)
        self.assertEqual(len(self.calls("summary")), 1)
        self.assertEqual(data["summary"]["rc"], 124)

    def test_summary_is_not_retried(self):
        self.set_rules({"summary": [{"mode": "empty"}, {}]})
        process = self.invoke("审核代码")
        run, _ = self.result(process, code=2, status="summary_failed")
        self.assertEqual(len(self.calls("summary")), 1)
        self.assertFalse((run / "report.md").exists())
        self.assertIn("未产出正文的模型：无", process.stdout)

    def test_summary_failure_lists_partial_and_missing_models(self):
        self.set_rules({"review:a": {"mode": "partial_then_sleep"},
                        "review:b": {"mode": "empty"},
                        "summary": {"mode": "fail"}})
        process = self.invoke("--review-models", "a b c", "--review-timeout", "2s", "审核代码")
        _, data = self.result(process, code=2, status="summary_failed")
        self.assertIn(f"- a（未完成，正文可能中断）：{data['models']['m1']['answer']}", process.stdout)
        self.assertIn(f"- c（完成）：{data['models']['m3']['answer']}", process.stdout)
        self.assertIn("未产出正文的模型：b（未生成结果文件）", process.stdout)

    def test_large_answers_use_prompt_file(self):
        self.set_rules({"review": {"body_size": 30000}})
        self.result(self.invoke("--summarizer-model", "c", "审核代码"), status="complete")
        summary_rows = self.calls("summary")
        self.assertTrue(summary_rows)
        self.assertTrue(all(row["prompt_file"] for row in summary_rows))
        for row in summary_rows:
            self.assertTrue(all(len(arg.encode()) < 48000 for arg in row["argv"]))
            add_dirs = [row["argv"][i + 1] for i, arg in enumerate(row["argv"][:-1]) if arg == "--add-dir"]
            self.assertIn(str(Path(row["result_file"]).parent), add_dirs)
            self.assertIn(str(Path(row["prompt_file"]).parent), add_dirs)

    def test_models_can_revise_result_file_and_stdout_noise_is_ignored(self):
        self.set_rules({"review": {"mode": "revise"}, "summary": {"mode": "revise"}})
        run, data = self.result(self.invoke("审核代码"), status="complete")
        for model in data["models"].values():
            answer = Path(model["answer"]).read_text(encoding="utf-8")
            self.assertIn("空值导致请求失败", answer)
            self.assertNotIn("DELETED_FALSE_POSITIVE", answer)
            self.assertNotIn("正在检查调用方", answer)
            self.assertNotIn("已完成修订", answer)
        report = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("汇总结论", report)
        self.assertNotIn("DELETED_FALSE_POSITIVE", report)
        self.assertNotIn("正在检查调用方", report)

    def test_stdout_without_result_file_retries_and_fails(self):
        for mode, expected_error in (("stdout_only", "未生成结果文件"), ("empty_file", "结果文件为空")):
            with self.subTest(mode=mode):
                self.set_rules({"review": {"mode": mode}})
                before = len(self.calls("review"))
                run, data = self.result(self.invoke("--review-models", "a", "审核代码"), code=1, status="failed")
                self.assertEqual(len(self.calls("review")) - before, 2)
                self.assertEqual(data["models"]["m1"]["error"], expected_error)
                self.assertFalse((run / "report.md").exists())

    def test_retry_overwrites_longer_failed_draft_with_shorter_valid_revision(self):
        self.set_rules({"review:a": [{"mode": "write_then_fail", "body_size": 500}, {}]})
        _, data = self.result(self.invoke("--review-models", "a", "审核代码"), status="complete")
        answer = Path(data["models"]["m1"]["answer"]).read_text(encoding="utf-8")
        self.assertIn("空值导致请求失败", answer)
        self.assertNotIn("x" * 100, answer)

    def test_timeout_keeps_partial_answer(self):
        self.set_rules({"review:a": {"mode": "partial_then_sleep"}})
        _, data = self.result(self.invoke("--review-timeout", "2s", "审核代码"), status="partial")
        model = data["models"]["m1"]
        self.assertEqual(model["status"], "partial")
        self.assertTrue(model["answer"])
        self.assertTrue(Path(model["answer"]).is_file())
        summary_prompt = self.calls("summary")[0]["request"]["prompt"]
        self.assertIn("模型 a", summary_prompt)
        self.assertIn("可能中断", summary_prompt)

    def test_report_is_only_the_summary_body(self):
        run, _ = self.result(self.invoke("审核代码"), status="complete")
        report = (run / "report.md").read_text(encoding="utf-8")
        self.assertEqual(report.strip(), "## 汇总结论\n\n合并后的结论：空值处理需要补充校验，位置在 `src/a.py` 第 1-2 行。")
        for text in ("运行编号", "审核范围", "模型状态", "models/m", "answer.md", "空值导致请求失败"):
            self.assertNotIn(text, report)
        self.assertTrue((run / "summary" / "report-body.md").is_file())
        self.assertTrue((run / "summary" / "result" / "result.md").is_file())
        self.assertFalse((run / "summary" / "attempt-1").exists())

    def test_report_replaces_final_symlink_without_overwriting_its_target(self):
        target = self.root / "unrelated-old-report.md"
        target.write_text("保留原有内容\n", encoding="utf-8")
        report = self.project / "review.md"
        report.symlink_to(target)
        _, data = self.result(self.invoke("审核代码", "review.md"), status="complete")
        self.assertEqual(Path(data["report_path"]), report)
        self.assertFalse(report.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "保留原有内容\n")

    def test_sigint_stops_own_process_group_and_preserves_unrelated_process(self):
        self.set_rules({"review": {"mode": "descendant"}})
        unrelated = subprocess.Popen(["sleep", "90"])
        process = subprocess.Popen(self.command(["--review-models", "a", "审核代码"]), cwd=self.project,
                                   env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 8
            while not self.child_pid.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.025)
            self.assertTrue(self.child_pid.exists(), "模拟模型没有启动子进程")
            descendant = int(self.child_pid.read_text())
            process.send_signal(signal.SIGINT)
            output, _ = process.communicate(timeout=6)
            completed = subprocess.CompletedProcess(process.args, process.returncode, output)
            self.result(completed, code=130, status="interrupted")
            self.assertIsNone(unrelated.poll())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(descendant, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.025)
            else:
                self.fail(f"本次审核的子进程 {descendant} 仍存在")
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=8)
            unrelated.terminate()
            unrelated.wait(timeout=3)

    def test_agy_conversations_are_deleted_after_each_attempt(self):
        self.set_rules({"review:e": {"mode": "partial_then_sleep"}})
        run, _ = self.result(self.invoke("--review-models", "a e", "--summarizer-model", "e",
                                         "--review-timeout", "2s", "审核代码", defaults=False), status="partial")
        agy_rows = [row for row in self.calls() if row["request"]["model"] == "e"]
        self.assertEqual(len(agy_rows), 2)
        for row in agy_rows:
            self.assertIn("--disable-slash-commands", row["argv"])
            self.assertEqual(row["argv"][row["argv"].index("--output-format") + 1], "stream-json")
        cleaned = [json.loads(line) for line in (self.root / "cleaned.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted(args[-1] for args in cleaned), sorted(f"mock-{row['pid']}" for row in agy_rows))
        self.assertTrue(all(args[:3] == ["conversations", "clean", "--yes"] for args in cleaned))
        self.assertIn("已删除会话", (run / "run.log").read_text(encoding="utf-8"))

    def test_effort_is_passed_to_supported_backends(self):
        self.config.write_text(f"""[a]
model = mock/a
backend = opencode
effort = low
{BOTH}[b]
model = mock/b
backend = codex
effort = xhigh
{BOTH}[d]
model = mock/d
backend = cursor
effort = medium
{BOTH}[e]
model = mock/e
backend = agycli
effort = max
{BOTH}[g]
model = mock/g[context=1m]
backend = cursor
effort = high
{BOTH}[summarizer]
model = a
""", encoding="utf-8")
        self.result(self.invoke("--review-models", "a b d e g", "审核代码"), status="complete")
        argv = {row["request"]["model"]: row["argv"] for row in self.calls("review")}
        self.assertEqual(argv["a"][argv["a"].index("--model") + 1], "mock/a#low")
        self.assertIn('model_reasoning_effort="xhigh"', argv["b"])
        self.assertNotIn('model_reasoning_effort="high"', argv["b"])
        self.assertEqual(argv["d"][argv["d"].index("--model") + 1], "mock/d[effort=medium]")
        self.assertEqual(argv["e"][argv["e"].index("--effort") + 1], "max")
        self.assertEqual(argv["g"][argv["g"].index("--model") + 1], "mock/g[context=1m,effort=high]")
        summary_argv = self.calls("summary")[0]["argv"]
        self.assertEqual(summary_argv[summary_argv.index("--model") + 1], "mock/a#low")
        listed = self.invoke("--list-models", defaults=False)
        self.assertEqual(listed.returncode, 0, listed.stdout)
        a_row = next(line.split() for line in listed.stdout.splitlines() if line.split()[:1] == ["a"])
        self.assertEqual(a_row, ["a", "mock/a", "opencode", "low", "review,summary"])

    def test_effort_defaults_when_unset(self):
        text = self.config.read_text(encoding="utf-8")
        self.config.write_text(text.replace("backend = codex\n", "backend = codex\neffort =\n"),
                               encoding="utf-8")
        self.result(self.invoke("--review-models", "a b d e", "审核代码"), status="complete")
        argv = {row["request"]["model"]: row["argv"] for row in self.calls("review")}
        self.assertEqual(argv["a"][argv["a"].index("--model") + 1], "mock/a")
        self.assertIn('model_reasoning_effort="high"', argv["b"])
        self.assertEqual(argv["d"][argv["d"].index("--model") + 1], "mock/d")
        self.assertNotIn("--effort", argv["e"])
        listed = self.invoke("--list-models", defaults=False)
        self.assertEqual(listed.returncode, 0, listed.stdout)
        a_row = next(line.split() for line in listed.stdout.splitlines() if line.split()[:1] == ["a"])
        self.assertEqual(a_row[3], "-")

    def test_invalid_effort_fails_before_launch(self):
        sections = {
            "kimi": "model = mock/x\nbackend = kimi\neffort = high\n",
            "devin": "model = mock/x\nbackend = devin\neffort = high\n",
            "variant": "model = mock/x#high\nbackend = opencode\neffort = low\n",
            "param": "model = mock/x[effort=low]\nbackend = cursor\neffort = high\n",
            "space": "model = mock/x\nbackend = opencode\neffort = hi gh\n",
            "quote": 'model = mock/x\nbackend = opencode\neffort = high"\n',
            "hash": "model = mock/x\nbackend = opencode\neffort = high#x\n",
            "brackets": "model = mock/x\nbackend = opencode\neffort = a[b]\n",
        }
        for name, section in sections.items():
            with self.subTest(name=name):
                self.config.write_text(f"[a]\nmodel = mock/a\nbackend = opencode\n{BOTH}"
                                       f"[{name}]\n{section}{BOTH}"
                                       "[summarizer]\nmodel = a\n", encoding="utf-8")
                result = self.invoke("审核代码", defaults=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("错误：", result.stdout)
                self.assertIn(name, result.stdout)
                self.assertEqual(self.calls(), [])

    def write_role_config(self):
        self.config.write_text("""[a]
model = mock/a
backend = opencode
review_enabled = true
summary_enabled = true
[b]
model = mock/b
backend = codex
review_enabled = true
summary_enabled = false
[c]
model = mock/c
backend = kimi
review_enabled = false
summary_enabled = true
[d]
model = mock/d
backend = cursor
review_enabled = false
summary_enabled = false
[summarizer]
model = c
""", encoding="utf-8")

    def test_roles_select_default_reviewers_and_summarizer(self):
        self.write_role_config()
        _, data = self.result(self.invoke("--review-timeout", "5s", "--summary-timeout", "3s",
                                          "审核代码", defaults=False), status="complete")
        self.assertEqual({row["request"]["model"] for row in self.calls("review")}, {"a", "b"})
        self.assertTrue(self.calls("summary"))
        self.assertEqual({row["request"]["model"] for row in self.calls("summary")}, {"c"})
        self.assertEqual({model["name"] for model in data["models"].values()}, {"a", "b"})
        listed = self.invoke("--list-models", defaults=False)
        self.assertEqual(listed.returncode, 0, listed.stdout)
        rows = [line.split() for line in listed.stdout.splitlines()
                if line.split() and line.split()[0] in ("a", "b", "c", "d")]
        self.assertEqual([row[-1] for row in rows], ["review,summary", "review", "summary", "disabled"])
        self.assertIn("default_summarizer=c", listed.stdout)

    def test_default_summarizer_without_section_uses_first_summary_enabled(self):
        self.config.write_text("""[a]
model = mock/a
backend = opencode
review_enabled = true
summary_enabled = false
[b]
model = mock/b
backend = codex
review_enabled = false
summary_enabled = true
[c]
model = mock/c
backend = kimi
review_enabled = true
summary_enabled = true
[d]
model = mock/d
backend = cursor
review_enabled = false
summary_enabled = false
""", encoding="utf-8")
        _, data = self.result(self.invoke("--review-timeout", "5s", "--summary-timeout", "3s",
                                          "审核代码", defaults=False), status="complete")
        self.assertEqual({row["request"]["model"] for row in self.calls("review")}, {"a", "c"})
        self.assertEqual(data["summarizer"]["name"], "b")
        self.assertEqual({row["request"]["model"] for row in self.calls("summary")}, {"b"})

    def test_review_models_ignores_models_without_review_role(self):
        self.write_role_config()
        result = self.invoke("--review-models", "c d", "--review-timeout", "5s",
                             "--summary-timeout", "3s", "审核代码", defaults=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("未匹配到启用审核的模型", result.stdout)
        self.assertEqual(self.calls(), [])
        process = self.invoke("--review-models", "a c d", "--review-timeout", "5s",
                              "--summary-timeout", "3s", "审核代码", defaults=False)
        self.result(process, status="complete")
        self.assertIn("忽略未启用审核的模型 c", process.stdout)
        self.assertIn("忽略未启用审核的模型 d", process.stdout)
        self.assertEqual({row["request"]["model"] for row in self.calls("review")}, {"a"})

    def test_summarizer_must_have_summary_role(self):
        self.write_role_config()
        for name in ("b", "d"):
            with self.subTest(summarizer=name):
                result = self.invoke("--summarizer-model", name, "--review-timeout", "5s",
                                     "--summary-timeout", "3s", "审核代码", defaults=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("错误：", result.stdout)
                self.assertIn(f"模型 {name}", result.stdout)
                self.assertEqual(self.calls(), [])

    def test_invalid_role_config_fails_before_launch(self):
        cases = {
            "缺 review_enabled": ("[a]\nmodel = mock/a\nbackend = opencode\nsummary_enabled = true\n",
                                  ("a", "review_enabled")),
            "缺 summary_enabled": ("[a]\nmodel = mock/a\nbackend = opencode\nreview_enabled = true\n",
                                   ("a", "summary_enabled")),
            "review_enabled 取值 yes": ("[a]\nmodel = mock/a\nbackend = opencode\n"
                                        "review_enabled = yes\nsummary_enabled = true\n",
                                        ("review_enabled", "yes")),
            "summary_enabled 取值 True": ("[a]\nmodel = mock/a\nbackend = opencode\n"
                                          "review_enabled = true\nsummary_enabled = True\n",
                                          ("summary_enabled", "True")),
            "全部未启用审核": ("[a]\nmodel = mock/a\nbackend = opencode\n"
                              "review_enabled = false\nsummary_enabled = true\n",
                              ("review_enabled",)),
            "全部未启用汇总": ("[a]\nmodel = mock/a\nbackend = opencode\n"
                              "review_enabled = true\nsummary_enabled = false\n",
                              ("summary_enabled",)),
            "默认汇总模型未启用汇总": ("[a]\nmodel = mock/a\nbackend = opencode\n"
                                      "review_enabled = true\nsummary_enabled = false\n"
                                      "[b]\nmodel = mock/b\nbackend = codex\n"
                                      "review_enabled = false\nsummary_enabled = true\n"
                                      "[summarizer]\nmodel = a\n",
                                      ("默认汇总模型 a", "summary_enabled")),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name=name):
                self.config.write_text(text, encoding="utf-8")
                result = self.invoke("审核代码", defaults=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("错误：", result.stdout)
                for fragment in expected:
                    self.assertIn(fragment, result.stdout)
                listed = self.invoke("--list-models", defaults=False)
                self.assertEqual(listed.returncode, 1, listed.stdout)
                self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
