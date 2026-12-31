"""Independent route and Hook evidence and opt-in local history."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/diagnose.py"
spec = importlib.util.spec_from_file_location("route_diagnostics", SCRIPT)
diagnose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnose)


class RouteDiagnostics(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cwd = self.home / "project"
        self.cwd.mkdir()
        self.log = self.home / ".config/magpie/usage.jsonl"
        self.log.parent.mkdir(parents=True)
        self.tid = str(uuid4())
        self.row = dict(native_session=self.tid, provider="pirten-fix", host="api.pirten.com",
                        ep="/v1/responses", model="test", kind="agent_created_thread", status=200)

    def write(self, *changes):
        self.log.write_bytes(b"\n".join(json.dumps(dict(self.row, **c)).encode() for c in changes))

    def health(self, rows, errors):
        return diagnose.route_health(self.log, self.tid, dict(route_requests=rows, errors=errors,
                                                              identified_hook_requests=rows-errors))

    def test_gap_requires_new_progress_and_comparable_evidence(self):
        def sample(routes, seen, errors=0, scope="matching_counts", failures=0):
            return diagnose.observation(dict(identified_hook_requests=seen, logged_hook_failures=failures,
                route_health=dict(scope=scope, rows=routes, errors=errors, by_reason={"transient": errors})))
        one = sample(67, 66)
        self.assertEqual("route_ahead", diagnose.compare_counts(one, None))
        self.assertEqual("unchanged", diagnose.compare_counts(one, one))
        self.assertEqual("caught_up", diagnose.compare_counts(sample(68, 68), one))
        self.assertEqual("still_ahead", diagnose.compare_counts(sample(68, 67), one))
        self.assertEqual("widening", diagnose.compare_counts(sample(70, 67), one))
        self.assertEqual("narrowing", diagnose.compare_counts(sample(71, 70), sample(70, 67)))
        self.assertEqual("hook_ahead", diagnose.compare_counts(sample(68, 69), one))
        self.assertEqual("discontinuous", diagnose.compare_counts(sample(65, 65), one))
        self.assertEqual("discontinuous", diagnose.compare_counts(sample(70, 70), sample(68, 67, 1)))
        for s in [sample(68, None), sample(68, True), sample(68, 68, scope="partial_or_changed"),
                  sample(0, 0, scope="no_rows"), diagnose.observation({})]:
            self.assertEqual("insufficient", diagnose.compare_counts(s, one))
        after = sample(68, 68, errors=1, failures=2)
        self.assertEqual("caught_up", diagnose.compare_counts(after, one))
        self.assertEqual((1, 2), (after["errors"], after["hook_failures"]))

    def test_reverse_gap_and_direction_changes_need_distinct_progress(self):
        def sample(routes, seen):
            return diagnose.observation(dict(identified_hook_requests=seen,
                route_health=dict(scope="matching_counts", rows=routes, errors=0)))
        base = sample(10, 12)
        for now, result in ((base, "unchanged"), (sample(11, 13), "hook_still_ahead"),
                            (sample(11, 14), "hook_widening"), (sample(11, 12), "hook_narrowing"),
                            (sample(13, 12), "route_ahead"), (sample(13, 13), "caught_up")):
            self.assertEqual(result, diagnose.compare_counts(now, base))

    def test_history_rejects_ambiguous_and_inconsistent_observations(self):
        path = self.home / "journal.json"
        sample = diagnose.observation(dict(route_health=dict(scope="matching_counts", rows=2,
            errors=1, trailing_errors=0, by_reason={"transient": 1})))
        item = dict(utc="2026-01-01T00:00:00+00:00", comparison="insufficient", sample=sample)
        for change in (dict(trailing_errors=2), dict(rows=0), dict(errors=0), dict(errors=True)):
            path.write_text(json.dumps([dict(item, sample=dict(sample, **change))]), encoding="utf-8")
            with self.assertRaises(ValueError):
                diagnose.read_history(path)
        raw = json.dumps([item]).replace('"rows": 2', '"rows": 5, "rows": 2')
        path.write_text(raw, encoding="utf-8")
        with self.assertRaises(ValueError):
            diagnose.record(path, lambda: sample)
        self.assertEqual(raw, path.read_text(encoding="utf-8"))

    def test_damaged_route_rows_prevent_an_apparent_match(self):
        self.write({})
        with self.log.open("ab") as log:
            log.write(b'\n{"session":"' + self.tid.encode() + b'","err":"PRIVATE')
        result = self.health(1, 0)
        self.assertEqual("partial_or_changed", result["scope"])
        self.assertEqual(1, result["invalid_rows"])
        self.assertIsNone(result["routes_minus_identified"])
        self.assertNotIn("PRIVATE", str(result))
        self.write({})
        with self.log.open("ab") as log:
            log.write(b'\n{"session":"' + str(uuid4()).encode() + b'"')
        self.assertEqual("matching_counts", self.health(1, 0)["scope"])

    def test_history_checks_semantics_before_writing_or_replaying(self):
        path = self.home / "journal.json"
        def sample(rows):
            return diagnose.observation(dict(identified_hook_requests=rows,
                route_health=dict(scope="matching_counts", rows=rows, errors=0, trailing_errors=0)))
        for n in (1, 2):
            diagnose.record(path, lambda: sample(n))
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            diagnose.record(path, lambda: dict(sample(3), errors=2))
        self.assertEqual(original, path.read_bytes())
        for change in ("comparison", "rows", "scope", "duplicate"):
            data = json.loads(original)
            if change == "comparison":
                data[1]["comparison"] = "caught_up"
            elif change == "duplicate":
                data[1]["sample"] = data[0]["sample"]
            else:
                data[1]["sample"][change] = 0 if change == "rows" else "no_rows"
            raw = json.dumps(data).encode()
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                diagnose.record(path, lambda: sample(3))
            self.assertEqual(raw, path.read_bytes())

    def test_observation_has_strict_output_fields(self):
        record = diagnose.observation(dict(directory="PRIVATE", last_failure="PRIVATE",
            route_health=dict(scope="matching_counts", rows=1, errors=1,
                              by_reason={"PRIVATE": 1, "transient": 1}, last_failure={"err": "PRIVATE"})))
        self.assertNotIn("PRIVATE", json.dumps(record))
        self.assertEqual({"transient": 1}, record["by_reason"])

    def test_history_cli_opt_in_and_no_disclosure(self):
        self.write(dict(status=502, err="unexpected EOF PRIVATE"), {})
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home),
                   CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.tid,
                   AGENT_SKILL_STATE_DIR=str(self.home / "state"))

        def cli(*args):
            proc = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT), *args],
                                  cwd=self.cwd, env=env, capture_output=True, timeout=12)
            self.assertEqual(0, proc.returncode, proc.stderr)
            for text in ("PRIVATE", self.tid, str(self.home), "pirten-fix"):
                self.assertNotIn(text, proc.stdout.decode())
            return json.loads(proc.stdout)

        self.assertEqual([], cli("--history")["history"])
        self.assertFalse((self.home / "state").exists())
        self.assertTrue(cli("--record")["saved"])
        self.assertFalse(cli("--record")["saved"])
        self.log.unlink()
        # No Hook database in the fixture. Replay needs only the local journal.
        history = cli("--history", "--thread", self.tid)["history"]
        self.assertEqual([], cli("--history", "--thread", str(uuid4()))["history"])
        self.assertEqual(1, len(history))
        self.assertEqual({"transient_eof": 1}, history[0]["sample"]["by_reason"])
        self.assertEqual("insufficient", history[0]["comparison"])

    def test_brief_prioritizes_delivery_and_active_failures(self):
        status = dict(auto_handoff="all", auto_blockers=["failed_turn", "offered"],
                      handoff_state="offered", last_failure={"recovery": "awaiting_tool"},
                      directory="PRIVATE", route_health={"scope": "no_rows"})
        def brief(**changes):
            value = diagnose.brief_status(dict(status, **changes))
            self.assertNotIn("PRIVATE", value)
            return value
        self.assertIn("等待工具", brief())
        self.assertIn("不要重复", brief(handoff_state="reserved"))
        self.assertIn("回执不符", brief(takeover="receipt_mismatch"))
        self.assertIn("已接手", brief(handoff_state="created", takeover="claimed"))
        self.assertIn("已关闭", brief(auto_handoff="off"))
        self.assertIn("额度", brief(hard_stop=True))
        self.assertIn("原交接", brief(auto_blockers=["offered", "handoff_pending"],
                                      last_failure={"recovery": "recovered"}))
        self.assertIn("已暂停", brief(auto_blockers=["pause_turn"]))
        self.assertIn("尚未达到", brief(auto_blockers=["below_threshold"]))
        self.assertIn("主机", brief(host_ready=False))
        self.assertIn("无需点击", brief(auto_blockers=["below_threshold"]))

    def test_brief_distinguishes_old_failure_and_inflight_cancellation(self):
        status = dict(auto_handoff="all", auto_blockers=["below_threshold"], failure_scope="historical",
                      last_failure={"recovery": "awaiting_success", "reason": "PRIVATE"})
        value = diagnose.brief_status(status)
        self.assertIn("历史", value)
        self.assertNotIn("等待请求恢复", value)
        self.assertNotIn("PRIVATE", value)
        self.assertIsNone(diagnose.observation(status)["recovery"])
        status.update(handoff_state="reserved", session_disabled=True, auto_blockers=["disabled", "reserved"])
        value = diagnose.brief_status(status)
        self.assertIn("取消", value)
        self.assertIn("不要重复", value)
        self.assertIn("原目标", value)
        status.update(handoff_state="created", session_disabled=False, auto_blockers=["delivery_input_changed"])
        self.assertIn("新输入", diagnose.brief_status(status))
        status.update(handoff_state="offered", auto_blockers=["offered", "offer_context_changed"])
        self.assertIn("模型", diagnose.brief_status(status))
        status.update(handoff_state="idle", auto_blockers=["unverified_turn", "runtime_unobserved"])
        self.assertIn("项目根目录", diagnose.brief_status(status))

    def test_compare_excludes_rotated_counters_and_incomplete_baselines(self):
        status = dict(identified_hook_requests=10, logged_hook_failures=2,
                      route_health=dict(scope="matching_counts", rows=10, errors=1,
                                        by_reason={"transient": 1}, trailing_errors=0))
        sample = diagnose.observation(status)
        for change in (dict(hook_failures=3), dict(identified=11),
                       dict(by_reason={"unknown": 1}), dict(errors=0, by_reason={})):
            prior = [dict(utc="2026-01-01T00:00:00+00:00", sample=dict(sample, **change))]
            result = diagnose.compare_latest(status, prior)
            self.assertEqual("discontinuous", result["comparison"])
            self.assertIsNone(result["delta"])
        prior = [dict(utc="2026-01-01T00:00:00+00:00", sample=dict(sample, scope="partial_or_changed"))]
        self.assertEqual("insufficient", diagnose.compare_latest(status, prior)["comparison"])

    def test_compare_cli_never_writes_and_suppresses_unreliable_deltas(self):
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home), CODEX_HOME=str(self.home),
                   CODEX_THREAD_ID=self.tid, AGENT_SKILL_STATE_DIR=str(self.home / "state"))
        def run(*args, ok=True):
            proc = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT), "--compare", *args],
                                  cwd=self.cwd, env=env, capture_output=True, timeout=12)
            self.assertEqual(0 if ok else 2, proc.returncode, proc.stderr)
            text = (proc.stdout if ok else proc.stderr).decode()
            for private in ("PRIVATE", self.tid, str(self.home), "pirten-fix"):
                self.assertNotIn(private, text)
            return text
        self.assertIn("--record", run("--brief"))
        self.assertFalse((self.home / "state").exists())
        for flag in ("--history", "--record"):
            run(flag, ok=False)
        with patch.object(os, "environ", env), patch.object(Path, "cwd", return_value=self.cwd):
            path = diagnose.journal_path(self.tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path.parent / "counts.db")
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE state(id INTEGER PRIMARY KEY, data TEXT)")
            db.execute("INSERT INTO state VALUES(1,?)", (json.dumps(dict(n=2, tokens=10)),))
            db.execute("CREATE TABLE seen(request,attempt)")
            db.executemany("INSERT INTO seen VALUES(?,1)", [("a",), ("b",)])
        db.close()
        prior = diagnose.observation(dict(identified_hook_requests=0, route_health=dict(
            scope="matching_counts", rows=1, errors=0, trailing_errors=0)))
        diagnose.record(path, lambda: prior)
        original = path.read_bytes()
        self.write({}, dict(status=502, err="PRIVATE"))
        result = json.loads(run())
        self.assertEqual("caught_up", result["comparison"])
        self.assertEqual((1, 2, 1), tuple(result["delta"][k] for k in ("rows", "identified", "errors")))
        self.assertIn("已追平", run("--brief"))
        self.assertIn("错误 +1", run("--brief"))
        self.log.unlink()
        self.assertIsNone(json.loads(run())["delta"])
        self.assertEqual(original, path.read_bytes())

    def test_brief_cli_empty_record_recent_and_invalid_combinations(self):
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home), CODEX_HOME=str(self.home),
                   CODEX_THREAD_ID=self.tid, AGENT_SKILL_STATE_DIR=str(self.home / "state"))
        def run(*args, ok=True):
            proc = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT), *args],
                                  cwd=self.cwd, env=env, capture_output=True, timeout=12)
            self.assertEqual(0 if ok else 2, proc.returncode, proc.stderr)
            text = (proc.stdout if ok else proc.stderr).decode()
            for private in ("PRIVATE", self.tid, str(self.home), "pirten-fix"):
                self.assertNotIn(private, text)
            return text
        self.assertIn("暂无记录", run("--brief", "--history"))
        self.assertIn("自动交接", run("--brief"))
        self.assertFalse((self.home / "state").exists())
        self.write(dict(status=503, err="PRIVATE"))
        self.assertIn("已记录", run("--brief", "--record"))
        self.assertIn("未重复", run("--brief", "--record"))
        self.write(dict(status=503, err="PRIVATE"), {})
        self.assertTrue(json.loads(run("--record"))["saved"])
        latest = json.loads(run("--history", "--limit", "1"))["history"]
        self.assertEqual([2], [v["sample"]["rows"] for v in latest])
        self.assertIn("最近 1 条", run("--brief", "--history", "--limit", "1"))
        self.assertEqual(2, len(json.loads(run("--history"))["history"]))
        for flags in (("--limit", "1"), ("--history", "--limit", "0"), ("--history", "--limit", "101")):
            self.assertIn("--history", run(*flags, ok=False))

    def test_history_invalid_file_preserved(self):
        path = self.home / "bad.json"
        original = '[{"secret":"PRIVATE"}]'
        path.write_text(original, encoding="utf-8")
        with self.assertRaises(ValueError):
            diagnose.record(path, lambda: diagnose.observation({}))
        self.assertEqual(original, path.read_text(encoding="utf-8"))

    def test_concurrent_record_serializes_sampling_and_deduplicates(self):
        path = self.home / "journal.json"
        entered, release, second = threading.Event(), threading.Event(), threading.Event()

        def sample(rows):
            if rows == 10:
                entered.set()
                self.assertTrue(release.wait(4))
            else:
                second.set()
            return diagnose.observation(dict(identified_hook_requests=rows, route_health=dict(
                scope="matching_counts", rows=rows, errors=0)))

        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(diagnose.record, path, lambda: sample(10))
            try:
                self.assertTrue(entered.wait(2))
                later = [pool.submit(diagnose.record, path, lambda: sample(11)) for _ in range(2)]
                self.assertFalse(second.wait(0.15))
            finally:
                release.set()
            self.assertTrue(first.result()["saved"])
            self.assertEqual(1, sum(task.result()["saved"] for task in later))
        self.assertEqual([10, 11], [item["sample"]["rows"] for item in diagnose.read_history(path)])

    def test_history_distinguishes_retry_recovery_and_error_totals(self):
        path = self.home / "journal.json"
        status = dict(handoff_state="offered", identified_hook_requests=83,
                      route_health=dict(scope="matching_counts", rows=83, errors=4,
                                        by_reason={"transient_eof": 4}, trailing_errors=0))
        for phase in ("awaiting_tool", "recovered"):
            status["last_failure"] = dict(recovery=phase, model="PRIVATE")
            self.assertTrue(diagnose.record(path, lambda: diagnose.observation(status))["saved"])
        history = diagnose.read_history(path)
        self.assertEqual(["awaiting_tool", "recovered"], [r["sample"]["recovery"] for r in history])
        self.assertEqual((4, 0, "offered"), tuple(history[-1]["sample"][key] for key in
                                                ("errors", "trailing_errors", "handoff_state")))
        self.assertNotIn("PRIVATE", path.read_text(encoding="utf-8"))

    def test_history_keeps_last_hundred_and_preserves_data_on_write_failure(self):
        path = self.home / "journal.json"
        def capture():
            return diagnose.observation(dict(identified_hook_requests=n))
        for n in range(101):
            diagnose.record(path, capture)
        self.assertEqual(list(range(1, 101)), [v["sample"]["identified"] for v in diagnose.read_history(path)])
        original = path.read_bytes()
        n = 101
        with patch.object(os, "replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            diagnose.record(path, capture)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual({path, self.cwd, self.log.parent.parent}, set(self.home.iterdir()))

    def test_history_refuses_shared_oversized_or_untrusted_data(self):
        path = self.home / "journal.json"
        shared = self.home / "other"
        shared.write_bytes(b"[]")
        os.link(shared, path)
        with self.assertRaises(ValueError):
            diagnose.read_history(path)
        with self.assertRaises(ValueError):
            diagnose.record(path, lambda: diagnose.observation({}))
        path.unlink()
        sample = diagnose.observation({})
        item = dict(utc="2026-01-01T00:00:00+00:00", sample=sample, comparison="insufficient")
        for payload in (b" " * 131073, json.dumps([dict(item, sample=dict(sample, recovery="PRIVATE"))]).encode(),
                        json.dumps([dict(item, utc="2026-01-01T00:00:00")]).encode()):
            path.write_bytes(payload)
            with self.assertRaises(ValueError):
                diagnose.record(path, lambda: sample)
            self.assertEqual(payload, path.read_bytes())

    def test_history_rejects_redirected_thread_directory(self):
        project = self.home / "state"
        with patch.object(Path, "cwd", return_value=self.cwd), patch.dict(
                os.environ, AGENT_SKILL_STATE_DIR=str(project)):
            folder = diagnose.relay.project_dir(self.home, self.cwd) / self.tid
            folder.parent.mkdir(parents=True)
            if os.name == "nt":
                subprocess.run(["powershell", "-NoProfile", "-Command",
                                "New-Item -ItemType Junction -Path $env:TEST_ALIAS -Target $env:TEST_PRIVATE"],
                               env=dict(os.environ, TEST_ALIAS=str(folder), TEST_PRIVATE=str(self.cwd)),
                               capture_output=True, check=True)
            else:
                folder.symlink_to(self.cwd, target_is_directory=True)
            with self.assertRaises(ValueError):
                diagnose.journal_path(self.tid)
            self.assertFalse(list(self.cwd.iterdir()))

    def test_endpoint_migration_keeps_history_and_detects_limit(self):
        self.write(dict(host="free.pirten.com", status=502), {},
                   dict(provider="pirten", status=400, err="累计调用已达 100 次上限"),
                   dict(host="api.pirten.com.invalid"), dict(ep="/v2/responses"),
                   dict(provider="other"), dict(native_session=str(uuid4())))
        routes = diagnose.relay.usage_stats(self.log, self.tid)
        self.assertEqual((3, 1, 2, True), (routes.total, routes.successful, routes.errors, routes.limited))
        health = self.health(3, 2)
        self.assertEqual("matching_counts", health["scope"])
        self.assertEqual("quota", health["last_failure"]["reason"])

    def test_hidden_transport_errors_and_retry_in_cli(self):
        self.write({}, dict(status=502, err="unexpected EOF"), dict(status=502, err="EOF PRIVATE"), {})
        original = self.log.read_bytes()
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home),
                   CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.tid,
                   AGENT_SKILL_STATE_DIR=str(self.home / "state"))
        command = [sys.executable, "-X", "utf8", "-I", "-B", str(SCRIPT)]
        proc = subprocess.run(command, cwd=self.cwd, env=env, capture_output=True, timeout=12)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertNotIn(b"PRIVATE", proc.stdout)
        status = json.loads(proc.stdout)
        self.assertIsNone(status["last_failure"])
        self.assertFalse(status["observed"])
        self.assertFalse(status["auto_eligible"])
        route = status["route_health"]
        self.assertEqual(("matching_counts", 4, 2), (route["scope"], route["rows"], route["errors"]))
        self.assertEqual(dict(at=3, reason="transient_eof", status=502, upstream_status=None,
                              later_success_at=4), route["last_failure"])
        self.assertIsNone(route["routes_minus_identified"])
        self.assertEqual(original, self.log.read_bytes())
        self.assertFalse((self.home / "state").exists())
        other = subprocess.run(command + ["--thread", str(uuid4())], cwd=self.cwd, env=env,
                               capture_output=True, timeout=12)
        self.assertNotEqual(0, other.returncode)
        self.assertFalse(other.stdout)

    def test_cross_session_and_different_stream_are_not_retry_evidence(self):
        self.write(dict(status=503), dict(native_session=str(uuid4())), dict(provider="unrelated"),
                   dict(host="other"), dict(ep="/other"), dict(model="other"),
                   dict(provider="pirten"), dict(kind="subagent"), dict(native_session=str(uuid4()), session=self.tid))
        health = self.health(5, 1)
        self.assertEqual("matching_counts", health["scope"])
        self.assertEqual(1, health["routes_minus_identified"])
        self.assertIsNone(health["last_failure"]["later_success_at"])

    def test_protected_failures_keep_their_reason_after_http_success(self):
        for code, error, reason in ((502, "insufficient_quota", "quota"), (503, "user cancelled", "cancelled"),
                                    (502, "certificate timeout", "permanent_certificate"), (403, "EOF", "permanent"),
                                    (499, "timeout", "client_closed"), (429, "unspecified", "unknown")):
            with self.subTest(code=code, reason=reason):
                self.write(dict(status=code, err=error), {})
                failure = self.health(2, 1)["last_failure"]
                self.assertEqual(reason, failure["reason"])
                self.assertEqual(2, failure["later_success_at"])
                self.assertNotIn("recovery", failure)

    def test_same_gateway_code_with_distinct_causes(self):
        self.write(dict(status=499, upstream_status=200), dict(status=502, err="EOF"),
                   dict(status=502, err="tls: failed to verify certificate: x509"), {})
        health = self.health(4, 3)
        self.assertEqual({"client_closed": 1, "transient_eof": 1, "permanent_certificate": 1},
                         health["by_reason"])
        self.assertEqual("permanent_certificate", health["last_failure"]["reason"])
        self.assertEqual(4, health["last_failure"]["later_success_at"])

    def test_upstream_failure_resets_success_and_partial_counts_are_visible(self):
        self.write(dict(status=502), {}, dict(upstream_status=504))
        health = self.health(17, 3)
        self.assertEqual("partial_or_changed", health["scope"])
        self.assertIsNone(health["routes_minus_identified"])
        self.assertEqual(dict(at=3, reason="transient", status=200, upstream_status=504,
                              later_success_at=None), health["last_failure"])

    def test_gateway_status_cannot_hide_explicit_refusal(self):
        for code, upstream in ((502, 403), (401, 503)):
            self.write(dict(status=code, upstream_status=upstream, err="EOF"))
            self.assertEqual("permanent", self.health(1, 1)["last_failure"]["reason"])

    def test_success_does_not_replace_existing_hook_failure(self):
        self.write(dict(status=502), {})
        hooks = dict(route_requests=2, errors=1, last_failure={"reason":"cancelled", "recovery":"blocked"})
        health = diagnose.route_health(self.log, self.tid, hooks)
        self.assertEqual(2, health["last_failure"]["later_success_at"])
        self.assertEqual({"reason":"cancelled", "recovery":"blocked"}, hooks["last_failure"])

    def test_missing_or_invalid_log_never_means_zero_failures(self):
        self.assertEqual("unavailable", self.health(4, 1)["scope"])
        self.log.write_bytes(b"{" + self.tid.encode() + b"\n[]\n")
        self.assertEqual("no_rows", self.health(4, 1)["scope"])
        self.write(dict(status="PRIVATE", upstream_status={}, t="PRIVATE", err={"message": "PRIVATE"}))
        self.assertNotIn("PRIVATE", str(self.health(1, 1)))

    def test_outage_stream_failures_agree_with_relay_and_reset_only_on_clean_end(self):
        self.write(dict(status=502, err="EOF"), dict(upstream_status=200, err="unexpected EOF PRIVATE"),
                   dict(stop="response.incomplete"), dict(stop="FAILED"), dict(stop="aborted"),
                   dict(stop="cancelled"), dict(err={"message":"x509: certificate is valid for PRIVATE, not OTHER"}),
                   dict(model="other"), dict(stop="completed", usage_unknown=True))
        stats = diagnose.relay.usage_stats(self.log, self.tid)
        health = self.health(9, 7)
        self.assertEqual((9, 2, 7), (stats.total, stats.successful, stats.errors))
        self.assertEqual(("matching_counts", 6, 7), (health["scope"], health["stream_errors"],
                                                    health["longest_error_run"]))
        self.assertEqual(2, health["by_reason"]["transient_eof"])
        self.assertEqual(2, health["by_reason"]["cancelled"])
        self.assertEqual("permanent_certificate", health["last_failure"]["reason"])
        self.assertEqual(9, health["last_failure"]["later_success_at"])
        self.assertNotIn("PRIVATE", str(health))

    def test_outage_interrupted_success_headers_never_close_a_gap(self):
        self.write(dict(status=503), dict(stop="error", upstream_status=200, err="connection reset PRIVATE"))
        health = self.health(2, 2)
        self.assertEqual(2, health["last_failure"]["at"])
        self.assertIsNone(health["last_failure"]["later_success_at"])
        self.assertEqual(2, health["trailing_errors"])
        self.assertNotIn("PRIVATE", str(health))
