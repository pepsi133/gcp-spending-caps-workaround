"""Tests for modules/spend-cap/scripts/spendcap.py against the fake server."""

import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "modules", "spend-cap", "scripts", "spendcap.py")
sys.path.insert(0, HERE)

from fake_gcp import FakeServer  # noqa: E402

ACCT = "000000-AAAAAA-BBBBBB"
PNUM = "123456789012"
VERTEX = "C7E2-9256-1C43"
TOKEN = "test-token-" + secrets.token_urlsafe(64)


def load_module():
    spec = importlib.util.spec_from_file_location("spendcap", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def workdir():
    base = os.environ.get("SPENDCAP_TEST_WORKDIR")
    if base:
        os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix="spendcap-test-", dir=base)


def cap_body(project=PNUM, service=VERTEX, units="100", currency="USD", name="cap"):
    return {
        "displayName": name,
        "budgetFilter": {"projects": ["projects/" + project], "services": ["services/" + service],
                         "creditTypesTreatment": "EXCLUDE_ALL_CREDITS", "calendarPeriod": "MONTH"},
        "amount": {"specifiedAmount": {"currencyCode": currency, "units": units}},
        "thresholdRules": [{"thresholdPercent": p, "spendBasis": "CURRENT_SPEND"} for p in (0.5, 0.8, 1.0)],
        "notificationsRule": {"enableProjectLevelRecipients": True},
    }


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeServer(TOKEN).start()
        cls.work = workdir()
        cls.bin = os.path.join(cls.work, "bin")
        os.makedirs(cls.bin, exist_ok=True)
        # A PATH with python only: no gcloud.
        os.symlink(sys.executable, os.path.join(cls.bin, "python3"))

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()
        shutil.rmtree(cls.work, ignore_errors=True)

    def setUp(self):
        self.fake.state.reset()
        self.st = self.fake.state

    def env(self, token=True, extra=None):
        e = {"PATH": self.bin, "HOME": self.work, "SPENDCAP_RETRY_BASE_DELAY": "0", "LANG": "C.UTF-8",
             "SPENDCAP_DELETE_CONFIRM_DELAY": "0",
             "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        if token:
            e["GOOGLE_OAUTH_ACCESS_TOKEN"] = TOKEN
        e.update(extra or {})
        return e

    def run_cli(self, *args, token=True, env=None, endpoints=True, stdin=None, target=True):
        argv = [sys.executable, SCRIPT] + list(args)
        if target:
            argv += ["--project-number", PNUM, "--billing-account", ACCT]
        if endpoints:
            argv += ["--budgets-endpoint", self.fake.url, "--crm-endpoint", self.fake.url,
                     "--billing-endpoint", self.fake.url]
        self.assertNotIn(TOKEN, " ".join(argv))
        p = subprocess.run(argv, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=self.env(token, env), timeout=60, universal_newlines=True)
        for stream in (p.stdout, p.stderr):
            self.assertNotIn(TOKEN, stream)
            self.assertNotIn(TOKEN[10:40], stream)
        return p

    def result(self, p):
        line = p.stdout.strip().splitlines()[-1]
        self.assertTrue(line.startswith("RESULT ") or line.startswith("{"), p.stdout)
        return line

    def writes(self):
        return self.st.writes()

    def caps(self):
        return [b for b in self.st.budgets.values() if "spendCap" in b]

    def add_cap(self, state="CONFIGURED", **kw):
        return self.st.add_budget(ACCT, cap_body(**kw), cap_state=state)


class AmountTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module()

    def test_valid(self):
        self.assertEqual(self.m.parse_amount("100"), ("100", 0))
        self.assertEqual(self.m.parse_amount("12.5"), ("12", 500000000))
        self.assertEqual(self.m.parse_amount("0.000000001"), ("0", 1))
        self.assertEqual(self.m.parse_amount("7.123456789"), ("7", 123456789))
        self.assertEqual(self.m.parse_amount("0"), ("0", 0))
        self.assertEqual(self.m.parse_amount("9223372036854775807.999999999"), ("9223372036854775807", 999999999))

    def test_invalid(self):
        for bad in ["-1", "-0.5", "1e3", "1.0000000001", "abc", "", "1,5", ".5", "5.", "NaN", "Infinity", "+1", "0x10",
                    "9223372036854775808"]:
            with self.assertRaises(self.m.Fail, msg=bad):
                self.m.parse_amount(bad)

    def test_format_roundtrip(self):
        for t in ["1", "1.5", "0.000000001", "12.34"]:
            u, n = self.m.parse_amount(t)
            self.assertEqual(self.m.format_amount(u, n), t)

    def test_services(self):
        self.assertEqual(self.m.parse_service("vertex-ai"), VERTEX)
        self.assertEqual(self.m.parse_service("services/AEFD-7695-64FA"), "AEFD-7695-64FA")
        with self.assertRaises(self.m.Fail):
            self.m.parse_service("aiplatform.googleapis.com")

    def test_classify(self):
        c = self.m.classify
        self.assertEqual(c(401, {}).cls, "unauthenticated")
        e = c(403, {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}})
        self.assertEqual((e.cls, e.reason), ("service_disabled", "SERVICE_DISABLED"))
        e = c(403, {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "IAM_PERMISSION_DENIED"}]}})
        self.assertEqual((e.cls, e.reason), ("permission_denied", "IAM_PERMISSION_DENIED"))
        self.assertEqual(c(400, {"error": {"status": "INVALID_ARGUMENT"}}).cls, "invalid_argument")
        self.assertEqual(c(400, {"error": {"status": "FAILED_PRECONDITION", "message": "Overlap detected"}}).cls, "overlap")
        self.assertEqual(c(400, {"error": {"status": "FAILED_PRECONDITION", "message": "x"}}).cls, "failed_precondition")
        self.assertEqual(c(404, {}).cls, "not_found")
        self.assertEqual(c(429, {}).cls, "quota")
        self.assertEqual(c(503, {}).cls, "server_error")


class StatusTest(Base):
    def test_absent(self):
        p = self.run_cli("status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT status absent", p.stdout)

    def test_present_json(self):
        name = self.add_cap(units="250")
        p = self.run_cli("status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r["class"], "present")
        self.assertEqual(r["budget"]["name"], name)
        self.assertEqual(r["budget"]["amount"], "250")
        self.assertEqual(r["budget"]["output_state"], "CONFIGURED")
        self.assertEqual(self.writes(), [])

    def test_ignores_other_scopes_and_display_name(self):
        self.st.add_budget(ACCT, cap_body(service="AEFD-7695-64FA", name="spend cap vertex-ai"), cap_state="CONFIGURED")
        self.st.add_budget(ACCT, cap_body(name="spend cap vertex-ai"))  # alerts only, same scope
        p = self.run_cli("status", "--json")
        r = json.loads(p.stdout)
        self.assertEqual(r["class"], "absent")
        self.assertEqual(len(r["alerts_only_budgets"]), 1)

    def test_pagination(self):
        for i in range(5):
            self.st.add_budget(ACCT, cap_body(service="AEFD-7695-64FA", name="other %d" % i))
        name = self.add_cap()
        p = self.run_cli("status", "--json")
        self.assertEqual(json.loads(p.stdout)["budget"]["name"], name)
        lists = [r for r in self.st.requests if r["path"].endswith("/budgets") and r["method"] == "GET"]
        self.assertGreaterEqual(len(lists), 3)
        self.assertEqual(lists[0]["query"]["scope"], "projects/" + PNUM)

    def test_duplicates_fail_with_both_names(self):
        a = self.add_cap()
        b = self.add_cap()
        for cmd in (["status"], ["ensure", "--amount", "5"], ["remove", "--yes"], ["lift"]):
            p = self.run_cli(*cmd)
            self.assertEqual(p.returncode, 1, cmd)
            self.assertIn("ambiguous", p.stdout)
            self.assertIn(a, p.stderr)
            self.assertIn(b, p.stderr)
        self.assertEqual(self.writes(), [])

    def test_enforced_warns(self):
        self.add_cap(state="ENFORCED")
        p = self.run_cli("status")
        self.assertEqual(p.returncode, 0)
        self.assertIn("output_state=ENFORCED", p.stdout)
        self.assertIn("WARNING", p.stderr)


class EnsureTest(Base):
    def test_create_then_noop(self):
        p = self.run_cli("ensure", "--amount", "100", "--currency", "usd", "--display-name", "vertex cap")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT ensure created", p.stdout)
        posts = [r for r in self.st.requests if r["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        body = posts[0]["body"]
        self.assertEqual(body["spendCap"], {"inputState": "CONFIGURED"})
        self.assertEqual(body["budgetFilter"], {"projects": ["projects/" + PNUM], "services": ["services/" + VERTEX],
                                                "creditTypesTreatment": "EXCLUDE_ALL_CREDITS", "calendarPeriod": "MONTH"})
        self.assertEqual(body["amount"], {"specifiedAmount": {"currencyCode": "USD", "units": "100"}})
        self.assertEqual(body["notificationsRule"], {"enableProjectLevelRecipients": True})
        self.assertEqual(len(self.caps()), 1)
        n = len(self.writes())
        p = self.run_cli("ensure", "--amount", "100.0", "--display-name", "vertex cap")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT ensure in_sync", p.stdout)
        self.assertEqual(len(self.writes()), n)

    def test_create_needs_currency(self):
        p = self.run_cli("ensure", "--amount", "100")
        self.assertEqual(p.returncode, 1)
        self.assertIn("invalid_input", p.stdout)
        self.assertIn("currency of the billing account", p.stderr)
        self.assertEqual(self.writes(), [])

    def test_wrong_currency_bare_400_hints(self):
        p = self.run_cli("ensure", "--amount", "100", "--currency", "EUR")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure invalid_argument", p.stdout)
        self.assertIn("the currency is not the currency of the billing account", p.stderr)
        self.assertIn("does not bill the project", p.stderr)

    def test_project_not_billed_bare_400(self):
        argv = ["ensure", "--amount", "1", "--currency", "USD", "--project-number", "210987654321",
                "--billing-account", ACCT]
        p = self.run_cli(*argv, target=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("does not bill the project", p.stderr)

    def test_update_amount_in_place(self):
        name = self.add_cap(units="100")
        p = self.run_cli("ensure", "--amount", "110.25", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r["class"], "updated")
        self.assertEqual(r["budget"]["name"], name)
        w = self.writes()
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0]["method"], "PATCH")
        self.assertEqual(w[0]["query"]["updateMask"], "amount.specifiedAmount,spendCap.inputState")
        self.assertEqual(w[0]["body"]["spendCap"], {"inputState": "CONFIGURED"})
        self.assertEqual(self.st.budgets[name]["amount"]["specifiedAmount"], {"currencyCode": "USD", "units": "110", "nanos": 250000000})
        self.assertEqual(len(self.st.budgets), 1)

    def test_update_display_name(self):
        name = self.add_cap(name="old")
        p = self.run_cli("ensure", "--amount", "100", "--display-name", "new name")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.writes()[0]["query"]["updateMask"], "displayName,spendCap.inputState")
        self.assertEqual(self.st.budgets[name]["displayName"], "new name")

    def test_currency_change_refused(self):
        self.add_cap()
        p = self.run_cli("ensure", "--amount", "100", "--currency", "EUR")
        self.assertEqual(p.returncode, 1)
        self.assertIn("cannot change", p.stderr)
        self.assertEqual(self.writes(), [])

    def test_enforced(self):
        self.add_cap(state="ENFORCED")
        p = self.run_cli("ensure", "--amount", "100")
        self.assertEqual(p.returncode, 0)
        self.assertIn("WARNING", p.stderr)
        p = self.run_cli("ensure", "--amount", "100", "--fail-if-enforced")
        self.assertEqual(p.returncode, 3)
        self.assertIn("RESULT ensure enforced", p.stdout)
        p = self.run_cli("ensure", "--amount", "200")
        self.assertEqual(p.returncode, 3)
        self.assertIn("cap is enforced; run lift, then ensure again", p.stderr)
        self.assertEqual(self.writes(), [])

    def test_lifted_update_resends_configured(self):
        name = self.add_cap(state="AWAITING_NEXT_PERIOD")
        p = self.run_cli("ensure", "--amount", "100")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.writes(), [])
        p = self.run_cli("ensure", "--amount", "300")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("AWAITING_NEXT_PERIOD", p.stderr)
        self.assertEqual(self.writes()[0]["body"]["spendCap"], {"inputState": "CONFIGURED"})
        self.assertEqual(self.st.budgets[name]["spendCap"]["outputState"], "CONFIGURED")

    def test_overlap_with_alerts_only_budget(self):
        self.st.add_budget(ACCT, cap_body(name="alerts"))
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure overlap", p.stdout)
        self.assertIn("one budget per", p.stderr)

    def test_dry_run_create_and_update(self):
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD", "--dry-run", "--json")
        self.assertEqual(p.returncode, 2, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r["class"], "would_create")
        self.assertEqual(r["requests"][0]["method"], "POST")
        self.assertEqual(r["requests"][0]["body"]["spendCap"], {"inputState": "CONFIGURED"})
        self.assertEqual(self.writes(), [])
        self.add_cap()
        p = self.run_cli("ensure", "--amount", "5", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertIn("updateMask=amount.specifiedAmount,spendCap.inputState", p.stderr)
        self.assertEqual(self.writes(), [])


class LiftTest(Base):
    def test_lift(self):
        name = self.add_cap(state="CONFIGURED")
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 3)
        self.assertIn("not_enforced", p.stdout)
        self.assertEqual(self.writes(), [])
        self.st.set_cap_state(name, "ENFORCED")
        p = self.run_cli("lift", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.writes(), [])
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT lift lifted", p.stdout)
        w = self.writes()
        self.assertEqual(w[0]["query"]["updateMask"], "spendCap.inputState")
        self.assertEqual(w[0]["body"], {"spendCap": {"inputState": "AWAITING_NEXT_PERIOD"}})
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 0)
        self.assertIn("already_lifted", p.stdout)
        self.assertEqual(len(self.writes()), 1)

    def test_lift_absent(self):
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not_found", p.stdout)


class RemoveTest(Base):
    def test_needs_yes(self):
        self.add_cap()
        p = self.run_cli("remove")
        self.assertEqual(p.returncode, 2)
        self.assertIn("needs_yes", p.stdout)
        p = self.run_cli("remove", "--delete-budget")
        self.assertEqual(p.returncode, 2)
        p = self.run_cli("remove", "--yes", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertIn("would_remove_cap", p.stdout)
        self.assertEqual(self.writes(), [])

    def test_alerts_only_then_delete(self):
        name = self.add_cap(name="my cap")
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("cap_removed", p.stdout)
        w = self.writes()
        self.assertEqual((w[0]["method"], w[0]["query"]["updateMask"], w[0]["body"]), ("PATCH", "spendCap", {}))
        self.assertIn(name, self.st.budgets)
        self.assertNotIn("spendCap", self.st.budgets[name])
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 0)
        self.assertIn("absent", p.stdout)
        # No cap, an alerts-only budget with another name: exit 1 with its name.
        p = self.run_cli("remove", "--yes", "--delete-budget")
        self.assertEqual(p.returncode, 1)
        self.assertIn("unmatched_budgets", p.stdout)
        self.assertIn(name, p.stderr)
        self.assertIn(name, self.st.budgets)
        self.assertEqual(len(self.writes()), 1)
        p = self.run_cli("remove", "--yes", "--delete-budget", "--display-name", "other")
        self.assertEqual(p.returncode, 1)
        self.assertIn(name, self.st.budgets)
        p = self.run_cli("remove", "--yes", "--delete-budget", "--display-name", "my cap")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT remove deleted", p.stdout)
        self.assertEqual(self.st.budgets, {})

    def test_delete_budget(self):
        other = self.st.add_budget(ACCT, cap_body(service="AEFD-7695-64FA"), cap_state="CONFIGURED")
        self.add_cap()
        p = self.run_cli("remove", "--yes", "--delete-budget")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(list(self.st.budgets), [other])
        self.assertEqual([w["method"] for w in self.writes()], ["DELETE"])

    def test_enforced_refused(self):
        self.add_cap(state="ENFORCED")
        for extra in ([], ["--delete-budget"]):
            p = self.run_cli("remove", "--yes", *extra)
            self.assertEqual(p.returncode, 3)
            self.assertIn("run lift", p.stderr)
        self.assertEqual(self.writes(), [])


class PlanTest(Base):
    def test_plan(self):
        p = self.run_cli("plan", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 2)
        self.assertIn("RESULT plan create", p.stdout)
        self.add_cap(units="100")
        p = self.run_cli("plan", "--amount", "100")
        self.assertEqual(p.returncode, 0)
        self.assertIn("in_sync", p.stdout)
        p = self.run_cli("plan", "--amount", "120")
        self.assertEqual(p.returncode, 2)
        self.assertIn("RESULT plan update", p.stdout)
        p = self.run_cli("plan", "--state", "alerts_only")
        self.assertEqual(p.returncode, 2)
        self.assertIn("remove_cap", p.stdout)
        p = self.run_cli("plan", "--state", "deleted")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.writes(), [])

    def test_plan_enforced_change(self):
        self.add_cap(state="ENFORCED")
        p = self.run_cli("plan", "--amount", "999", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["blocked"], "enforced")

    def test_plan_absent_removal(self):
        p = self.run_cli("plan", "--state", "deleted")
        self.assertEqual(p.returncode, 0)

    def test_plan_error_exit_1(self):
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 403, "times": 1,
                               "body": {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}})
        p = self.run_cli("plan", "--amount", "1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("permission_denied", p.stdout)


class RetryTest(Base):
    def test_list_retry(self):
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 503, "times": 2})
        p = self.run_cli("status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("retry", p.stderr)

    def test_retry_gives_up(self):
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 500, "times": 10})
        p = self.run_cli("status", "--attempts", "4")
        self.assertEqual(p.returncode, 1)
        self.assertIn("server_error", p.stdout)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "GET"]), 4)

    def test_create_unknown_outcome_no_duplicate(self):
        # The server creates the budget, then answers 503.
        self.st.faults.append({"method": "POST", "path": "/budgets$", "status": 503, "times": 1, "apply": True})
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("created", p.stdout)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 1)
        self.assertEqual(len(self.caps()), 1)

    def test_create_unknown_outcome_list_lags(self):
        # The create takes effect and answers 503. The next list does not show
        # it yet, so the retry POST gets the overlap error. The script then
        # reads the list again and finds the budget.
        self.st.faults.append({"method": "POST", "path": "/budgets$", "status": 503, "times": 1, "apply": True})
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 200, "times": 1, "skip": 1,
                               "body": {}})
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("the create took effect", p.stderr)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 2)
        self.assertEqual(len(self.caps()), 1)

    def test_create_failed_then_retried(self):
        self.st.faults.append({"method": "POST", "path": "/budgets$", "status": 429, "times": 1})
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 2)
        self.assertEqual(len(self.caps()), 1)

    def test_patch_retry(self):
        self.add_cap()
        self.st.faults.append({"method": "PATCH", "path": "/budgets/", "status": 502, "times": 1})
        p = self.run_cli("ensure", "--amount", "7")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_no_redirect(self):
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 302, "times": 1,
                               "headers": {"Location": self.fake.url + "/redirected"}})
        p = self.run_cli("status")
        self.assertEqual(p.returncode, 1)
        self.assertIn("redirect", p.stdout)
        self.assertFalse([r for r in self.st.requests if r["path"] == "/redirected"])


class ResolveTest(Base):
    def test_project_id_resolution(self):
        p = self.run_cli("status", "--project", "my-project", "--billing-account", ACCT, target=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue([r for r in self.st.requests if r["path"] == "/v3/projects/my-project"])

    def test_project_number_skips_crm(self):
        self.run_cli("status")
        self.run_cli("status", "--project", PNUM, "--billing-account", ACCT, target=False)
        self.assertTrue(self.st.requests)
        self.assertFalse([r for r in self.st.requests if r["path"].startswith("/v3/")])

    def test_project_and_number_cross_checked(self):
        # Matching pair: resolved and accepted.
        p = self.run_cli("status", "--project", "my-project")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue([r for r in self.st.requests if r["path"] == "/v3/projects/my-project"])
        # Mismatch: invalid_argument, no budget request.
        self.st.reset()
        p = self.run_cli("ensure", "--amount", "1", "--currency", "USD", "--project", "other-project")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure invalid_argument", p.stdout)
        self.assertIn("210987654321", p.stderr)
        self.assertFalse([r for r in self.st.requests if "/budgets" in r["path"]])
        p = self.run_cli("status", "--project", "210987654321", target=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("invalid_argument", p.stdout)

    def test_crm_denied(self):
        p = self.run_cli("status", "--project", "unknown-project", "--billing-account", ACCT, target=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("--project-number", p.stderr)
        self.assertIn("reason=IAM_PERMISSION_DENIED", p.stdout)

    def test_billing_discovery(self):
        p = self.run_cli("status", "--project", "my-project", target=False, )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("billing_account=" + ACCT, p.stdout)
        p = self.run_cli("status", "--project", "other-project", target=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("no active billing account", p.stderr)

    def test_bad_inputs(self):
        cases = [["status", "--project", "Bad_Project", "--billing-account", ACCT],
                 ["status", "--project-number", "12ab", "--billing-account", ACCT],
                 ["status", "--project-number", PNUM, "--billing-account", "123"],
                 ["status", "--project-number", PNUM, "--billing-account", ACCT, "--service", "compute"],
                 ["ensure", "--project-number", PNUM, "--billing-account", ACCT, "--amount", "-1"],
                 ["ensure", "--project-number", PNUM, "--billing-account", ACCT, "--amount", "1", "--display-name", "x" * 61],
                 ["status"],
                 ["nosuchcommand"]]
        for c in cases:
            p = self.run_cli(*c, target=False)
            self.assertEqual(p.returncode, 1, c)
        self.assertEqual(self.st.requests, [])


class SecurityTest(Base):
    def test_endpoint_override_rejected(self):
        for ep in ["https://example.com", "http://127.0.0.1.example.com:80", "http://10.0.0.1:80",
                   "http://localhost:80/a?b", "https://billingbudgets.googleapis.com.example.com",
                   "http://user@127.0.0.1:80"]:
            argv = ["status", "--budgets-endpoint", ep]
            p = self.run_cli(*argv, endpoints=False)
            self.assertEqual(p.returncode, 1, ep)
            self.assertIn("loopback", p.stderr)
        self.assertEqual(self.st.requests, [])

    def test_token_not_in_output_report_or_requests(self):
        report = os.path.join(self.work, "r", "report.json")
        self.add_cap()
        p = self.run_cli("ensure", "--amount", "9", "--report-file", report)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(report) as f:
            text = f.read()
        self.assertNotIn(TOKEN, text)
        self.assertEqual(json.loads(text)["class"], "updated")
        for r in self.st.requests:
            self.assertEqual(r["auth"], "Bearer " + TOKEN)
            self.assertNotIn(TOKEN, json.dumps(r["headers"]) + r["raw"] + r["path"] + json.dumps(r["query"]))

    def test_error_echoing_token_is_scrubbed(self):
        self.st.faults.append({"method": "GET", "path": "/budgets$", "status": 400, "times": 1,
                               "body": {"error": {"code": 400, "message": "bad token " + TOKEN, "status": "INVALID_ARGUMENT"}}})
        report = os.path.join(self.work, "r2.json")
        p = self.run_cli("status", "--report-file", report, "--json")
        self.assertEqual(p.returncode, 1)
        self.assertIn("[REDACTED]", p.stderr)
        with open(report) as f:
            self.assertNotIn(TOKEN, f.read())

    def test_quota_project_header(self):
        self.run_cli("status", "--quota-project", "quota-project")
        self.assertTrue(self.st.requests)
        self.assertTrue(all(r["headers"].get("x-goog-user-project") == "quota-project" for r in self.st.requests))
        self.st.reset()
        self.run_cli("status", env={"GOOGLE_BILLING_PROJECT": "env-project"})
        self.assertTrue(self.st.requests)
        self.assertTrue(all(r["headers"].get("x-goog-user-project") == "env-project" for r in self.st.requests))
        self.st.reset()
        self.run_cli("status")
        self.assertTrue(self.st.requests)
        self.assertFalse([r for r in self.st.requests if "x-goog-user-project" in r["headers"]])


class AuthTest(Base):
    def gcloud_dir(self, exit_code=0):
        d = tempfile.mkdtemp(dir=self.work)
        tok = os.path.join(d, "token")
        with open(tok, "w") as f:
            f.write(TOKEN + "\n")
        argv_log = os.path.join(d, "argv.log")
        path = os.path.join(d, "gcloud")
        with open(path, "w") as f:
            # Shell builtins only: PATH holds no cat.
            f.write("#!/bin/sh\nprintf '%%s\\n' \"$*\" >> '%s'\nread -r t < '%s'\nprintf '%%s\\n' \"$t\"\nexit %d\n"
                    % (argv_log, tok, exit_code))
        os.chmod(path, 0o755)
        return d, argv_log

    def shadow_google(self, ok):
        d = tempfile.mkdtemp(dir=self.work)
        g = os.path.join(d, "google")
        os.makedirs(os.path.join(g, "auth", "transport"))
        open(os.path.join(g, "__init__.py"), "w").close()
        if not ok:
            with open(os.path.join(g, "auth", "__init__.py"), "w") as f:
                f.write("raise ImportError('stub: not installed')\n")
            return d
        with open(os.path.join(g, "auth", "__init__.py"), "w") as f:
            f.write(textwrap.dedent('''
                import os
                class _C:
                    def __init__(self, src):
                        self.src = src
                        self.token = None
                    def refresh(self, request):
                        self.token = os.environ["STUB_TOKEN_VALUE"]
                        with open(os.environ["STUB_LOG"], "a") as f:
                            f.write(self.src + "\\n")
                def default(scopes=None):
                    return _C("default"), None
                def load_credentials_from_file(path, scopes=None):
                    return _C("file:" + path), None
                def load_credentials_from_dict(info, scopes=None):
                    return _C("dict:" + info["type"]), None
            '''))
        with open(os.path.join(g, "auth", "impersonated_credentials.py"), "w") as f:
            f.write(textwrap.dedent('''
                from google.auth import _C
                class Credentials(_C):
                    def __init__(self, source_credentials, target_principal, target_scopes):
                        _C.__init__(self, source_credentials.src + "+impersonate:" + target_principal)
            '''))
        open(os.path.join(g, "auth", "transport", "__init__.py"), "w").close()
        with open(os.path.join(g, "auth", "transport", "requests.py"), "w") as f:
            f.write("class Request:\n    pass\n")
        return d

    def test_gcloud_fallback(self):
        d, argv_log = self.gcloud_dir()
        shadow = self.shadow_google(False)
        p = self.run_cli("status", token=False, env={"PATH": d + ":" + self.bin, "PYTHONPATH": shadow})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("gcloud auth print-access-token", p.stderr)
        with open(argv_log) as f:
            args = f.read()
        self.assertEqual(args.strip(), "auth print-access-token")
        self.assertNotIn(TOKEN, args)

    def test_gcloud_impersonation_flag(self):
        d, argv_log = self.gcloud_dir()
        shadow = self.shadow_google(False)
        self.run_cli("status", token=False, env={"PATH": d + ":" + self.bin, "PYTHONPATH": shadow,
                                                  "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "sa@my-project.iam.gserviceaccount.com"})
        with open(argv_log) as f:
            self.assertIn("--impersonate-service-account=sa@my-project.iam.gserviceaccount.com", f.read())

    def test_token_file_and_stdin(self):
        tf = os.path.join(self.work, "tok.txt")
        with open(tf, "w") as f:
            f.write(TOKEN + "\n")
        p = self.run_cli("status", "--token-file", tf, token=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.run_cli("status", "--token-file", "-", token=False, stdin=TOKEN + "\n")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_env_token_wins(self):
        p = self.run_cli("status", "--token-file", "/nonexistent")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("credentials: GOOGLE_OAUTH_ACCESS_TOKEN", p.stderr)

    def test_bad_token_rejected_without_echo(self):
        for bad in [TOKEN[:20] + " " + TOKEN[20:], TOKEN[:20] + "\x01" + TOKEN[20:], TOKEN + "\nX-Injected: 1"]:
            p = self.run_cli("status", token=False, env={"GOOGLE_OAUTH_ACCESS_TOKEN": bad})
            self.assertEqual(p.returncode, 1)
            self.assertIn("whitespace", p.stderr)
            self.assertNotIn(TOKEN[:20], p.stderr + p.stdout)
        self.assertEqual(self.st.requests, [])

    def test_no_credentials(self):
        shadow = self.shadow_google(False)
        p = self.run_cli("status", token=False, env={"PYTHONPATH": shadow})
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT status unauthenticated", p.stdout)
        for word in ("GOOGLE_OAUTH_ACCESS_TOKEN", "--token-file", "google-auth", "GOOGLE_APPLICATION_CREDENTIALS", "gcloud"):
            self.assertIn(word, p.stderr)
        self.assertEqual(self.st.requests, [])

    def test_google_auth_paths(self):
        shadow = self.shadow_google(True)
        log = os.path.join(self.work, "stub.log")
        base = {"PYTHONPATH": shadow, "STUB_TOKEN_VALUE": TOKEN, "STUB_LOG": log}
        cases = [({}, "default"),
                 ({"GOOGLE_CREDENTIALS": '{"type": "external_account"}'}, "dict:external_account"),
                 ({"GOOGLE_CREDENTIALS": "/creds/file.json"}, "file:/creds/file.json"),
                 ({"GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "sa@my-project.iam.gserviceaccount.com"},
                  "default+impersonate:sa@my-project.iam.gserviceaccount.com")]
        for extra, expect in cases:
            if os.path.exists(log):
                os.unlink(log)
            env = dict(base)
            env.update(extra)
            p = self.run_cli("status", token=False, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log) as f:
                self.assertEqual(f.read().strip(), expect)


class MalformedAnswerTest(Base):
    """A success status never counts as success by itself."""

    def fault(self, method, path, status, body, apply=False, times=1, skip=0):
        self.st.faults.append({"method": method, "path": path, "status": status, "body": body,
                               "times": times, "apply": apply, "skip": skip})

    def test_create_empty_body_nothing_created(self):
        self.fault("POST", "/budgets$", 200, {})
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("RESULT ensure bad_response", p.stdout)
        self.assertEqual(self.caps(), [])

    def test_create_empty_body_but_created(self):
        self.fault("POST", "/budgets$", 200, {}, apply=True)
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT ensure created", p.stdout)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 1)

    def test_create_error_body_with_200(self):
        self.fault("POST", "/budgets$", 200, {"error": {"code": 400, "message": "boom", "status": "INVALID_ARGUMENT"}})
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure invalid_argument", p.stdout)

    def test_create_answer_without_cap_other_amount(self):
        body = cap_body(units="100")
        body["name"] = "billingAccounts/%s/budgets/x1" % ACCT
        self.fault("POST", "/budgets$", 200, body)
        p = self.run_cli("ensure", "--amount", "999", "--currency", "USD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("bad_response", p.stdout)

    def test_create_non_object_body(self):
        self.fault("POST", "/budgets$", 200, ["not", "an", "object"])
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("bad_response", p.stdout)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 1)

    def test_update_empty_body(self):
        name = self.add_cap()
        self.fault("PATCH", "/budgets/", 200, {})
        p = self.run_cli("ensure", "--amount", "7")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure bad_response", p.stdout)
        self.assertEqual(self.st.budgets[name]["amount"]["specifiedAmount"]["units"], "100")

    def test_update_empty_body_but_applied(self):
        # No name in the answer: success only because the read back confirms it.
        self.add_cap()
        self.fault("PATCH", "/budgets/", 200, {}, apply=True)
        p = self.run_cli("ensure", "--amount", "7")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT ensure updated", p.stdout)
        self.assertIn("named no budget", p.stderr)

    def test_lift_empty_body(self):
        name = self.add_cap(state="ENFORCED")
        self.fault("PATCH", "/budgets/", 200, {})
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT lift bad_response", p.stdout)
        self.assertEqual(self.st.budgets[name]["spendCap"]["outputState"], "ENFORCED")

    def test_lift_reconciling(self):
        name = self.add_cap(state="ENFORCED")
        self.st.lift_mode = "reconciling"
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT lift lifted", p.stdout)
        self.assertIn("reconciling", p.stderr)
        self.assertEqual(self.st.budgets[name]["spendCap"], {"outputState": "ENFORCED", "reconciling": True})

    def test_list_error_body_with_200(self):
        self.fault("GET", "/budgets$", 200, {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}})
        p = self.run_cli("status")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT status permission_denied", p.stdout)

    def test_list_bad_shapes(self):
        for body in (["x"], {"budgets": "x"}, {"budgets": ["x"]}, {"budgets": [], "nextPageToken": 5}, {"error": "x"}):
            self.st.faults = []
            self.fault("GET", "/budgets$", 200, body)
            p = self.run_cli("status")
            self.assertEqual(p.returncode, 1, body)
            self.assertIn("bad_response", p.stdout, body)


class LostWriteAnswerTest(Base):
    """A write that took effect but lost its answer is not a failure."""

    def lost(self, method):
        self.st.faults.append({"method": method, "path": "/budgets", "status": 503, "body": {}, "times": 1, "apply": True})

    def test_delete(self):
        self.add_cap()
        self.lost("DELETE")
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT remove deleted", p.stdout)
        self.assertEqual(self.st.budgets, {})

    def test_lift(self):
        name = self.add_cap(state="ENFORCED")
        self.lost("PATCH")
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT lift lifted", p.stdout)
        self.assertEqual(self.st.budgets[name]["spendCap"]["outputState"], "AWAITING_NEXT_PERIOD")
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "PATCH"]), 1)

    def test_update(self):
        self.add_cap()
        self.lost("PATCH")
        p = self.run_cli("ensure", "--amount", "55")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT ensure updated", p.stdout)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "PATCH"]), 1)

    def test_remove_cap(self):
        name = self.add_cap()
        self.lost("PATCH")
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("cap_removed", p.stdout)
        self.assertNotIn("spendCap", self.st.budgets[name])


class StateWarningTest(Base):
    def test_lifted_in_sync(self):
        self.add_cap(state="AWAITING_NEXT_PERIOD")
        for cmd in (["ensure", "--amount", "100"], ["plan", "--amount", "100"], ["status"]):
            p = self.run_cli(*cmd)
            self.assertEqual(p.returncode, 0, cmd)
            self.assertIn("WARNING: the cap is lifted", p.stderr)
            self.assertIn("output_state=AWAITING_NEXT_PERIOD", p.stdout)
        p = self.run_cli("ensure", "--amount", "100", "--fail-if-lifted")
        self.assertEqual(p.returncode, 3)
        self.assertIn("RESULT ensure cap_lifted", p.stdout)
        self.assertEqual(self.writes(), [])

    def test_unknown_state(self):
        for sc in ({}, {"outputState": "STATE_UNSPECIFIED"}):
            self.st.reset()
            name = self.add_cap()
            self.st.budgets[name]["spendCap"] = sc
            p = self.run_cli("ensure", "--amount", "100")
            self.assertEqual(p.returncode, 0)
            self.assertIn("did not report a known state", p.stderr)
            self.assertIn("output_state=STATE_UNSPECIFIED", p.stdout)

    def test_amount_zero_warns(self):
        p = self.run_cli("ensure", "--amount", "0", "--currency", "USD", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertIn("the amount is 0", p.stderr)


class DeleteFallbackTest(Base):
    def test_default_display_name(self):
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.run_cli("remove", "--yes")
        self.assertEqual(len(self.st.budgets), 1)
        p = self.run_cli("plan", "--state", "deleted")
        self.assertEqual(p.returncode, 2)
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT remove deleted", p.stdout)
        self.assertEqual(self.st.budgets, {})

    def test_other_name_lists_budgets(self):
        name = self.st.add_budget(ACCT, cap_body(name="someone else"))
        for cmd in (["remove", "--delete-budget", "--yes"], ["plan", "--state", "deleted"]):
            p = self.run_cli(*cmd)
            self.assertEqual(p.returncode, 1, cmd)
            self.assertIn("unmatched_budgets", p.stdout)
            self.assertIn(name, p.stderr)
        self.assertIn(name, self.st.budgets)
        self.assertEqual(self.writes(), [])


class ShapeTest(Base):
    def test_unmanaged_shapes(self):
        cases = [{"labels": {"env": {"values": ["prod"]}}}, {"creditTypesTreatment": "INCLUDE_ALL_CREDITS"},
                 {"calendarPeriod": "QUARTER"}, {"subaccounts": ["billingAccounts/111111-AAAAAA-BBBBBB"]},
                 {"resourceAncestors": ["folders/1"]}, {"customPeriod": {"startDate": {"year": 2026}}}]
        for extra in cases:
            self.st.reset()
            body = cap_body()
            body["budgetFilter"].update(extra)
            self.st.add_budget(ACCT, body, cap_state="CONFIGURED")
            for cmd in (["status"], ["ensure", "--amount", "100"], ["remove", "--yes"], ["plan", "--amount", "100"]):
                p = self.run_cli(*cmd)
                self.assertEqual(p.returncode, 1, (extra, cmd))
                self.assertIn("unmanaged_shape", p.stdout, (extra, cmd))
            self.assertEqual(self.writes(), [])

    def test_last_period_amount_never_zero(self):
        body = cap_body()
        body["amount"] = {"lastPeriodAmount": {}}
        self.st.add_budget(ACCT, body, cap_state="CONFIGURED")
        for cmd in (["ensure", "--amount", "0"], ["ensure", "--amount", "5", "--dry-run", "--json"]):
            p = self.run_cli(*cmd)
            self.assertEqual(p.returncode, 1, cmd)
            self.assertIn("unmanaged_shape", p.stdout)
            self.assertNotIn('"currencyCode": null', p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])


class InputHardeningTest(Base):
    def test_short_token(self):
        for tok in ("0", '"', "e", "aaa", "x" * 19):
            p = self.run_cli("status", "--json", token=False, env={"GOOGLE_OAUTH_ACCESS_TOKEN": tok})
            self.assertEqual(p.returncode, 1, tok)
            r = json.loads(p.stdout)
            self.assertEqual(r["class"], "invalid_input")
        self.assertEqual(self.st.requests, [])

    def test_endpoint_fullmatch_and_hosts(self):
        for ep in [self.fake.url + "\n", "http://[::1]:80", "HTTP://127.0.0.1:80", "http://127.1:80",
                   "http://127.0.0.1:80#@evil.example", "http://127.0.0.1@evil.example:80"]:
            p = self.run_cli("status", "--budgets-endpoint", ep, endpoints=False)
            self.assertEqual(p.returncode, 1, repr(ep))
            self.assertIn("loopback", p.stderr)
        self.assertEqual(self.st.requests, [])

    def test_display_name_characters(self):
        for dn in ["a\u2028b", "a\u2029b", "a\x7fb", "a\x85b", "a\tb", "x" * 60 + "́"]:
            p = self.run_cli("ensure", "--amount", "1", "--currency", "USD", "--display-name", dn, "--dry-run")
            self.assertEqual(p.returncode, 1, repr(dn))
        p = self.run_cli("ensure", "--amount", "1", "--currency", "USD", "--display-name", "é" * 60, "--dry-run")
        self.assertEqual(p.returncode, 2)


class ProjectLevelCallerTest(Base):
    # test_mask_without_input_state_message checks the fake itself against the
    # message seen on the real API. The other tests check the script.
    """Observed against the real API on 2026-12-11: DELETE answers 403 for a caller with access to the
    project only, and the budget is gone."""

    def test_delete_403_but_gone(self):
        self.st.project_level_caller = True
        self.add_cap()
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT remove deleted", p.stdout)
        self.assertIn("answered permission_denied", p.stderr)
        self.assertEqual(self.st.budgets, {})

    def test_delete_403_still_listed(self):
        self.add_cap()
        self.st.faults.append({"method": "DELETE", "path": "/budgets/", "status": 403, "times": 1,
                               "body": {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}})
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("permission_denied", p.stdout)
        self.assertEqual(len(self.st.budgets), 1)

    def test_mask_without_input_state_message(self):
        import urllib.request
        name = self.add_cap()
        req = urllib.request.Request(self.fake.url + "/v1/" + name + "?updateMask=displayName", method="PATCH",
                                     data=b'{"displayName": "x"}', headers={"Authorization": "Bearer " + TOKEN})
        try:
            urllib.request.urlopen(req)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            try:
                self.assertIn("requires 'spend_cap' or 'spend_cap.input_state'", e.read().decode())
            finally:
                e.close()


class FakeRulesTest(Base):
    # These tests check the fake itself, so that it keeps the API rules the
    # script tests depend on. They do not run the script.
    def post(self, body):
        import urllib.request
        req = urllib.request.Request(self.fake.url + "/v1/billingAccounts/%s/budgets" % ACCT, method="POST",
                                     data=json.dumps(body).encode(), headers={"Authorization": "Bearer " + TOKEN})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def test_second_alerts_only_budget_same_scope_refused(self):
        import urllib.error  # noqa: F401
        s, _ = self.post(cap_body(name="a"))
        self.assertEqual(s, 200)
        s, b = self.post(cap_body(name="b"))
        self.assertEqual(s, 400)
        self.assertIn("Overlap detected", b["error"]["message"])
        s, _ = self.post(cap_body(name="c", service="AEFD-7695-64FA"))
        self.assertEqual(s, 200)


class ReadBackAndProofTest(Base):
    """Delete proof, read back after writes, name and shape checks, and input hardening."""

    def fault(self, method, path, status, body=None, apply=False, times=1, skip=0):
        self.st.faults.append({"method": method, "path": path, "status": status, "body": body if body is not None else {},
                               "times": times, "apply": apply, "skip": skip})

    def denied(self):
        return {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}

    # 1: delete proof
    def test_delete_403_then_empty_list_is_not_proof(self):
        self.st.add_budget(ACCT, cap_body(service="AEFD-7695-64FA", name="other"))
        name = self.add_cap()
        self.fault("DELETE", "/budgets/", 403, self.denied())
        self.fault("GET", "/budgets$", 200, {}, skip=1)
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("RESULT remove permission_denied", p.stdout)
        self.assertIn("outcome is unknown", p.stderr)
        self.assertIn(name, self.st.budgets)

    def test_delete_403_needs_two_reads(self):
        self.st.project_level_caller = True
        self.add_cap()
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        dels = [i for i, r in enumerate(self.st.requests) if r["method"] == "DELETE"]
        lists_after = [r for r in self.st.requests[dels[0] + 1:] if r["method"] == "GET" and r["path"].endswith("/budgets")]
        self.assertGreaterEqual(len(lists_after), 2)

    def test_delete_403_lagging_list_fails(self):
        name = self.add_cap()
        stale = {"budgets": [dict(self.st.budgets[name])]}
        self.fault("DELETE", "/budgets/", 403, self.denied(), apply=True)
        self.fault("GET", "/budgets$", 200, stale, skip=1)
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("permission_denied", p.stdout)

    def test_delete_clean_2xx_but_still_listed(self):
        name = self.add_cap()
        self.fault("DELETE", "/budgets/", 200, {})
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT remove bad_response", p.stdout)
        self.assertIn(name, self.st.budgets)

    # 2: fallback shape
    def test_fallback_target_needs_managed_shape(self):
        cases = [("labels", {"labels": {"team": {"values": ["a"]}}}),
                 ("credits", {"creditTypesTreatment": "INCLUDE_ALL_CREDITS"}),
                 ("subaccounts", {"subaccounts": ["billingAccounts/111111-AAAAAA-BBBBBB"]})]
        for label, extra in cases:
            self.st.reset()
            body = cap_body(name="spend cap vertex-ai")
            body["budgetFilter"].update(extra)
            self.st.add_budget(ACCT, body)
            for cmd in (["remove", "--delete-budget", "--yes"], ["plan", "--state", "deleted"]):
                p = self.run_cli(*cmd)
                self.assertEqual(p.returncode, 1, (label, cmd))
                self.assertIn("unmanaged_shape", p.stdout, label)
            self.assertEqual(self.writes(), [], label)
        self.st.reset()
        body = cap_body(name="spend cap vertex-ai")
        body["thresholdRules"] = [{"thresholdPercent": 0.9}]
        self.st.add_budget(ACCT, body)
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("unmanaged_shape", p.stdout)

    # 3: lifted cap, change, still lifted
    def test_lifted_change_stays_lifted(self):
        name = self.add_cap(state="AWAITING_NEXT_PERIOD")
        p = self.run_cli("ensure", "--amount", "50")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("still lifted", p.stderr)
        self.assertIn("output_state=AWAITING_NEXT_PERIOD", p.stdout)
        p = self.run_cli("ensure", "--amount", "40", "--fail-if-lifted")
        self.assertEqual(p.returncode, 3)
        self.assertIn("RESULT ensure cap_lifted", p.stdout)
        self.assertEqual(self.st.budgets[name]["amount"]["specifiedAmount"]["units"], "40")

    # 4: consistent lies and read-back
    def test_update_consistent_lie(self):
        name = self.add_cap()
        lie = json.loads(json.dumps(self.st.budgets[name]))
        lie["amount"]["specifiedAmount"]["units"] = "200"
        self.fault("PATCH", "/budgets/", 200, lie)
        p = self.run_cli("ensure", "--amount", "200")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure bad_response", p.stdout)

    def test_update_answer_names_other_budget(self):
        name = self.add_cap()
        other = json.loads(json.dumps(self.st.budgets[name]))
        other["name"] = "billingAccounts/%s/budgets/other" % ACCT
        self.fault("PATCH", "/budgets/", 200, other, apply=True)
        p = self.run_cli("ensure", "--amount", "100", "--display-name", "x")
        self.assertEqual(p.returncode, 1)
        self.assertIn("names another budget", p.stderr)

    def test_lift_consistent_lie(self):
        name = self.add_cap(state="ENFORCED")
        lie = json.loads(json.dumps(self.st.budgets[name]))
        lie["spendCap"] = {"outputState": "AWAITING_NEXT_PERIOD"}
        self.fault("PATCH", "/budgets/", 200, lie)
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT lift bad_response", p.stdout)

    def test_remove_consistent_lie(self):
        name = self.add_cap()
        lie = json.loads(json.dumps(self.st.budgets[name]))
        lie.pop("spendCap")
        self.fault("PATCH", "/budgets/", 200, lie)
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT remove bad_response", p.stdout)
        self.assertIn("spendCap", self.st.budgets[name])

    # 5: account pinning
    def test_name_on_other_account(self):
        b = cap_body()
        b["name"] = "billingAccounts/111111-AAAAAA-BBBBBB/budgets/x"
        b["spendCap"] = {"outputState": "CONFIGURED"}
        self.fault("GET", "/budgets$", 200, {"budgets": [b]})
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("bad_response", p.stdout)
        self.assertIn("not on billing account", p.stderr)
        self.assertEqual(self.writes(), [])

    # 6: proxy
    def test_loopback_ignores_proxy_env(self):
        self.add_cap()
        env = {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
               "NO_PROXY": "", "no_proxy": ""}
        p = self.run_cli("status", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RESULT status present", p.stdout)

    # 7: abbreviations
    def test_no_abbreviations(self):
        self.add_cap()
        for cmd in (["remove", "--del", "--y"], ["remove", "--delete-budget", "--y"], ["ensure", "--am", "5"],
                    ["status", "--proj", "my-project"]):
            p = self.run_cli(*cmd)
            self.assertEqual(p.returncode, 1, cmd)
            self.assertIn("usage", p.stdout)
        self.assertEqual(self.writes(), [])
        self.assertEqual(len(self.st.budgets), 1)

    # 8: lost create, unreadable list
    def test_lost_create_unreadable_list(self):
        self.fault("POST", "/budgets$", 500, {}, apply=True)
        self.fault("GET", "/budgets$", 500, {}, times=50, skip=1)
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD", "--attempts", "2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure unknown_outcome", p.stdout)
        self.assertIn("Run status", p.stderr)
        self.assertEqual(len([r for r in self.st.requests if r["method"] == "POST"]), 1)

    # 11: empty token variable
    def test_empty_env_token_does_not_fall_through(self):
        d = tempfile.mkdtemp(dir=self.work)
        log = os.path.join(d, "called")
        with open(os.path.join(d, "gcloud"), "w") as f:
            f.write("#!/bin/sh\nprintf x > '%s'\nprintf '%%s\\n' '%s'\n" % (log, TOKEN))
        os.chmod(os.path.join(d, "gcloud"), 0o755)
        p = self.run_cli("status", token=False, env={"GOOGLE_OAUTH_ACCESS_TOKEN": "", "PATH": d + ":" + self.bin})
        self.assertEqual(p.returncode, 1)
        self.assertIn("invalid_input", p.stdout)
        self.assertFalse(os.path.exists(log))
        self.assertEqual(self.st.requests, [])

    # 12: environment and option checks
    def test_bad_env_delay_and_options(self):
        for env, extra in (({"SPENDCAP_RETRY_BASE_DELAY": "abc"}, []), ({"SPENDCAP_RETRY_BASE_DELAY": "-1"}, []),
                           ({"SPENDCAP_DELETE_CONFIRM_DELAY": "1e9"}, []), ({}, ["--attempts", "0"]),
                           ({}, ["--timeout", "0"]), ({}, ["--attempts", "99"])):
            p = self.run_cli("status", *extra, env=env)
            self.assertEqual(p.returncode, 1, (env, extra))
            self.assertIn("invalid_input", p.stdout, (env, extra))
            self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(self.st.requests, [])

    # 14: negative amount from the API
    def test_negative_amount_from_api(self):
        name = self.add_cap()
        self.st.budgets[name]["amount"]["specifiedAmount"]["units"] = "-5"
        p = self.run_cli("ensure", "--amount", "5")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure bad_response", p.stdout)
        self.assertEqual(self.writes(), [])


class ShapeAndProofDetailTest(Base):
    """Notification rule shape, delete read back, answer names, delay values and report errors."""

    def fault(self, method, path, status, body=None, apply=False, times=1, skip=0):
        self.st.faults.append({"method": method, "path": path, "status": status, "body": body if body is not None else {},
                               "times": times, "apply": apply, "skip": skip})

    def test_alerts_only_with_custom_notifications_not_deleted(self):
        for rule in ({"enableProjectLevelRecipients": True, "pubsubTopic": "projects/my-project/topics/t"},
                     {"enableProjectLevelRecipients": True,
                      "monitoringNotificationChannels": ["projects/my-project/notificationChannels/1"]},
                     {"monitoringNotificationChannels": ["projects/my-project/notificationChannels/1"]}, {}):
            self.st.reset()
            body = cap_body(name="spend cap vertex-ai")
            body["notificationsRule"] = rule
            name = self.st.add_budget(ACCT, body)
            for cmd in (["remove", "--delete-budget", "--yes"], ["plan", "--state", "deleted"]):
                p = self.run_cli(*cmd)
                self.assertEqual(p.returncode, 1, (rule, cmd))
                self.assertIn("unmanaged_shape", p.stdout)
                self.assertIn("notificationsRule", p.stderr)
            self.assertIn(name, self.st.budgets)
            self.assertEqual(self.writes(), [])

    def test_cap_with_custom_notifications_unmanaged(self):
        body = cap_body()
        body["notificationsRule"] = {"enableProjectLevelRecipients": True, "pubsubTopic": "projects/my-project/topics/t"}
        self.st.add_budget(ACCT, body, cap_state="CONFIGURED")
        p = self.run_cli("ensure", "--amount", "5")
        self.assertEqual(p.returncode, 1)
        self.assertIn("unmanaged_shape", p.stdout)
        self.assertEqual(self.writes(), [])

    def test_clean_delete_then_empty_list_is_not_proof(self):
        self.st.add_budget(ACCT, cap_body(service="AEFD-7695-64FA", name="other"))
        self.add_cap()
        self.fault("DELETE", "/budgets/", 200, {}, apply=True)
        self.fault("GET", "/budgets$", 200, {}, skip=1)
        p = self.run_cli("remove", "--delete-budget", "--yes")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT remove unknown_outcome", p.stdout)

    def test_unnamed_answer_not_confirmed(self):
        name = self.add_cap(state="ENFORCED")
        self.fault("PATCH", "/budgets/", 200, {"spendCap": {"outputState": "AWAITING_NEXT_PERIOD"}})
        p = self.run_cli("lift")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT lift bad_response", p.stdout)
        self.assertEqual(self.st.budgets[name]["spendCap"]["outputState"], "ENFORCED")

    def test_unnamed_answer_confirmed(self):
        self.add_cap()
        self.fault("PATCH", "/budgets/", 200, {"etag": "x"}, apply=True)
        p = self.run_cli("remove", "--yes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("cap_removed", p.stdout)
        self.assertIn("named no budget", p.stderr)

    def test_create_answer_on_other_account(self):
        body = cap_body()
        body["name"] = "billingAccounts/111111-AAAAAA-BBBBBB/budgets/x"
        body["spendCap"] = {"outputState": "CONFIGURED"}
        self.fault("POST", "/budgets$", 200, body, apply=True)
        p = self.run_cli("ensure", "--amount", "100", "--currency", "USD")
        self.assertEqual(p.returncode, 1)
        self.assertIn("RESULT ensure bad_response", p.stdout)
        self.assertIn("not on billing account", p.stderr)

    def test_dry_run_without_yes_needs_yes(self):
        self.add_cap()
        p = self.run_cli("remove", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertIn("RESULT remove needs_yes", p.stdout)

    def test_delay_values(self):
        for bad in ("1_0", "0x5", "1e1", "nan", "inf", "+1", "-0"):
            p = self.run_cli("status", env={"SPENDCAP_RETRY_BASE_DELAY": bad})
            self.assertEqual(p.returncode, 1, bad)
            self.assertIn("invalid_input", p.stdout, bad)
        for ok in ("", "   ", "0", " 0.5 "):
            p = self.run_cli("status", env={"SPENDCAP_DELETE_CONFIRM_DELAY": ok, "SPENDCAP_RETRY_BASE_DELAY": ok or "0"})
            self.assertEqual(p.returncode, 0, repr(ok))

    def test_report_write_failure(self):
        blocker = os.path.join(self.work, "not-a-dir")
        with open(blocker, "w") as f:
            f.write("x")
        p = self.run_cli("status", "--report-file", os.path.join(blocker, "r.json"), "--json")
        self.assertEqual(p.returncode, 1)
        r = json.loads(p.stdout)
        self.assertEqual((r["class"], r["exit_code"]), ("report_error", 1))


if __name__ == "__main__":
    unittest.main()
