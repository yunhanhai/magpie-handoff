"""Independent route and Hook evidence for the read-only project command."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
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
