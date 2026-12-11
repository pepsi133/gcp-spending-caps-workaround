#!/usr/bin/env python3
"""Manage a Cloud Billing spend cap for one project and one service.

A stopgap until the google provider manages google_billing_budget.spend_cap.
Standard library only. Python 3.9 or later.

Subcommands:
  status   Show the cap budget for the billing account, project and service.
  plan     Compare the desired cap with the actual one. Exit 0 in sync, 2 changes.
  ensure   Create the cap budget or update it in place.
  lift     Lift an enforced cap until the next period (AWAITING_NEXT_PERIOD).
  remove   Remove the cap (keep an alerts-only budget) or delete the budget.

Exit codes:
  0  success, or in sync
  1  error (input, authentication, API, more than one matching cap budget)
  2  changes pending: plan found a difference, --dry-run would send a write,
     or remove ran without --yes
  3  refused because of the cap state: the cap is ENFORCED (ensure with a
     change, remove, ensure --fail-if-enforced), the cap is lifted
     (ensure --fail-if-lifted), or lift on a cap that is not ENFORCED

Authentication, first match wins:
  1. GOOGLE_OAUTH_ACCESS_TOKEN in the environment
  2. --token-file PATH, or --token-file - for standard input
  3. the google-auth package, when installed: GOOGLE_CREDENTIALS (path or JSON),
     GOOGLE_APPLICATION_CREDENTIALS, application default credentials,
     GOOGLE_IMPERSONATE_SERVICE_ACCOUNT
  4. gcloud auth print-access-token, when gcloud is on PATH
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

DEFAULT_BUDGETS = "https://billingbudgets.googleapis.com"
DEFAULT_CRM = "https://cloudresourcemanager.googleapis.com"
DEFAULT_BILLING = "https://cloudbilling.googleapis.com"
# Only these loopback hosts. The pattern is used with fullmatch.
LOOPBACK_RE = re.compile(r"http://(127\.0\.0\.1|localhost):[0-9]{1,5}(/[A-Za-z0-9_-]+)*")

# Services that accept a spend cap, from the Google Cloud page "Spend cap budgets".
SERVICE_ALIASES = {
    "vertex-ai": "C7E2-9256-1C43",  # Gemini Enterprise Agent Platform (formerly Vertex AI)
    "gemini-api": "AEFD-7695-64FA",  # Gemini API (generativelanguage.googleapis.com)
    "cloud-run": "152E-C115-5142",  # Cloud Run
    "cloud-run-functions": "29E7-DA93-CA13",  # Cloud Run functions
}
SERVICE_RE = re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
BILLING_RE = re.compile(r"^[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$")
PROJECT_ID_RE = re.compile(
    r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$"
)
PROJECT_NUMBER_RE = re.compile(r"^[1-9][0-9]{0,19}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
AMOUNT_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
MAX_DISPLAY_NAME = 60
MIN_TOKEN_LENGTH = 20
BUDGET_NAME_RE = re.compile(r"billingAccounts/[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}/budgets/[A-Za-z0-9_-]+")
TRANSIENT = ("quota", "server_error", "network")
MAX_UNITS = 2**63 - 1

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CHANGES = 2
EXIT_REFUSED = 3

BARE_400_HINTS = [
    "The API answers this bare 400 when one of these holds:",
    "- the currency is not the currency of the billing account",
    "- the billing account does not bill the project",
    "- a create sends spendCap.inputState other than CONFIGURED",
    "- lift (AWAITING_NEXT_PERIOD) on a cap that is not ENFORCED",
]

_SECRETS = []


def scrub(text):
    """Replace every known secret in text."""
    s = str(text)
    for secret in _SECRETS:
        if secret:
            s = s.replace(secret, "[REDACTED]")
    return s


def log(msg):
    sys.stderr.write(scrub("spendcap: " + msg) + "\n")
    sys.stderr.flush()


class Fail(Exception):
    """An error that ends the run with a class and an exit code."""

    def __init__(self, cls, message, exit_code=EXIT_ERROR, hints=None, extra=None):
        super().__init__(message)
        self.cls = cls
        self.message = message
        self.exit_code = exit_code
        self.hints = hints or []
        self.extra = extra or {}


# ----------------------------------------------------------------- input parsing


def parse_amount(text):
    """Parse a decimal string into (units string, nanos int) without floats."""
    if text is None:
        raise Fail("invalid_input", "--amount is required")
    t = text.strip()
    if t.startswith("-"):
        raise Fail("invalid_input", "the amount must not be negative: %s" % t)
    if not AMOUNT_RE.fullmatch(t):
        raise Fail("invalid_input", "the amount must be a decimal number such as 100 or 12.50: %r" % text)
    frac = t.split(".", 1)[1] if "." in t else ""
    if len(frac) > 9:
        raise Fail("invalid_input", "the amount has more than 9 fractional digits: %s" % t)
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise Fail("invalid_input", "the amount is not a decimal number: %r" % text)
    units = int(d)
    nanos = int((d - units) * Decimal(10**9))
    if units > MAX_UNITS:
        raise Fail("invalid_input", "the amount is too large: %s" % t)
    return str(units), nanos


def format_amount(units, nanos):
    units = int(units or 0)
    nanos = int(nanos or 0)
    if nanos == 0:
        return str(units)
    return ("%d.%09d" % (units, nanos)).rstrip("0")


def parse_service(text):
    t = (text or "vertex-ai").strip()
    if t in SERVICE_ALIASES:
        return SERVICE_ALIASES[t]
    if t.startswith("services/"):
        t = t[len("services/"):]
    if not SERVICE_RE.fullmatch(t):
        raise Fail(
            "invalid_input",
            "--service must be a billing service id such as C7E2-9256-1C43, services/C7E2-9256-1C43, "
            "or one of the aliases %s" % ", ".join(sorted(SERVICE_ALIASES)),
        )
    return t


def parse_billing_account(text):
    t = text.strip()
    if t.startswith("billingAccounts/"):
        t = t[len("billingAccounts/"):]
    if not BILLING_RE.fullmatch(t):
        raise Fail("invalid_input", "--billing-account must look like 000000-AAAAAA-BBBBBB: %r" % text)
    return t


def parse_currency(text):
    if text is None:
        return None
    t = text.strip().upper()
    if not CURRENCY_RE.fullmatch(t):
        raise Fail("invalid_input", "--currency must be a three-letter ISO 4217 code such as USD or EUR: %r" % text)
    return t


def check_endpoint(name, value, default):
    v = (value or default).rstrip("/")
    if v == default:
        return default
    if LOOPBACK_RE.fullmatch(v):
        return v
    raise Fail(
        "invalid_input",
        "%s must be %s or a loopback test endpoint http://127.0.0.1:PORT or http://localhost:PORT. "
        "The access token goes to this host." % (name, default),
    )


# ----------------------------------------------------------------- authentication


def _check_token(token, source):
    if token is None:
        return None
    t = token.strip("\r\n")
    if not t:
        raise Fail("invalid_input", "the access token from %s is empty" % source)
    if any(ord(c) < 33 or ord(c) > 126 for c in t):
        raise Fail("invalid_input", "the access token from %s holds whitespace, control or non-ASCII characters" % source)
    if len(t) < MIN_TOKEN_LENGTH:
        raise Fail("invalid_input", "the access token from %s is shorter than %d characters" % (source, MIN_TOKEN_LENGTH))
    _SECRETS.append(t)
    return t


def _token_from_google_auth():
    """Return (token, source) from the google-auth package, or (None, reason)."""
    try:
        import google.auth  # noqa: F401
        import google.auth.transport.requests
    except Exception:  # not installed, or requests is missing
        return None, "google-auth is not installed"
    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    try:
        import google.auth
        raw = os.environ.get("GOOGLE_CREDENTIALS", "")
        source = "google-auth"
        if raw.strip():
            if raw.lstrip().startswith("{"):
                info = json.loads(raw)
                creds, _ = google.auth.load_credentials_from_dict(info, scopes=scopes)
                source = "google-auth GOOGLE_CREDENTIALS (JSON)"
            else:
                creds, _ = google.auth.load_credentials_from_file(raw, scopes=scopes)
                source = "google-auth GOOGLE_CREDENTIALS (file)"
        else:
            creds, _ = google.auth.default(scopes=scopes)
            source = "google-auth application default credentials"
        target = os.environ.get("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", "").strip()
        if target:
            from google.auth import impersonated_credentials

            creds = impersonated_credentials.Credentials(
                source_credentials=creds, target_principal=target, target_scopes=scopes
            )
            source += " impersonating a service account"
        creds.refresh(google.auth.transport.requests.Request())
        return creds.token, source
    except Exception as e:  # any credential failure: fall through to gcloud
        return None, "google-auth failed: %s" % type(e).__name__


def _token_from_gcloud():
    gcloud = shutil.which("gcloud")
    if not gcloud:
        return None, "gcloud is not on PATH"
    cmd = [gcloud, "auth", "print-access-token"]
    target = os.environ.get("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", "").strip()
    if target:
        cmd.append("--impersonate-service-account=" + target)
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=120)
    except Exception as e:
        return None, "gcloud failed: %s" % type(e).__name__
    if p.returncode != 0:
        return None, "gcloud auth print-access-token exited %d" % p.returncode
    out = p.stdout.decode("utf-8", "replace")
    if not out.strip():
        return None, "gcloud auth print-access-token printed no token"
    return out, "gcloud auth print-access-token"


def get_token(args):
    if "GOOGLE_OAUTH_ACCESS_TOKEN" in os.environ:
        # Set at all means use it: an empty value fails instead of falling through.
        env = os.environ["GOOGLE_OAUTH_ACCESS_TOKEN"]
        return _check_token(env, "GOOGLE_OAUTH_ACCESS_TOKEN"), "GOOGLE_OAUTH_ACCESS_TOKEN"
    if args.token_file:
        try:
            if args.token_file == "-":
                raw = sys.stdin.read()
            else:
                with open(args.token_file, "r", encoding="utf-8") as f:
                    raw = f.read()
        except OSError as e:
            raise Fail("invalid_input", "cannot read --token-file: %s" % e.strerror)
        return _check_token(raw, "--token-file"), "--token-file"
    reasons = []
    tok, why = _token_from_google_auth()
    if tok:
        return _check_token(tok, why), why
    reasons.append(why)
    tok, why = _token_from_gcloud()
    if tok:
        return _check_token(tok, why), why
    reasons.append(why)
    raise Fail(
        "unauthenticated",
        "no credentials found (%s). Provide one of: GOOGLE_OAUTH_ACCESS_TOKEN in the environment, "
        "--token-file PATH (or - for standard input), the google-auth package with GOOGLE_CREDENTIALS, "
        "GOOGLE_APPLICATION_CREDENTIALS or application default credentials, or gcloud on PATH "
        "with an active account" % "; ".join(reasons),
    )


# ----------------------------------------------------------------- HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())
# Loopback test endpoints never go through a proxy: the token goes to that host.
_OPENER_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _is_loopback(url):
    u = urllib.parse.urlsplit(url)
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")


class ApiError(Exception):
    def __init__(self, status, cls, message, reason=None, api_status=None, body=None):
        super().__init__(message)
        self.status = status
        self.cls = cls
        self.message = message
        self.reason = reason
        self.api_status = api_status
        self.body = body


def classify(status, payload):
    """Return ApiError for an HTTP error answer."""
    err = payload.get("error", {}) if isinstance(payload, dict) else {}
    if not isinstance(err, dict):
        err = {}
    message = str(err.get("message") or "HTTP %d" % status)
    api_status = err.get("status")
    reason = None
    for d in err.get("details") or []:
        if isinstance(d, dict) and str(d.get("@type", "")).endswith("google.rpc.ErrorInfo"):
            reason = d.get("reason")
            break
    if status == 401:
        cls = "unauthenticated"
    elif status == 403:
        cls = "service_disabled" if reason == "SERVICE_DISABLED" else "permission_denied"
    elif status == 404:
        cls = "not_found"
    elif status == 429 or api_status == "RESOURCE_EXHAUSTED":
        cls = "quota"
    elif status >= 500:
        cls = "server_error"
    elif api_status == "FAILED_PRECONDITION" or status == 409:
        cls = "overlap" if "verlap" in message else "failed_precondition"
    elif status == 400:
        cls = "invalid_argument"
    elif 300 <= status < 400:
        cls = "redirect"
    else:
        cls = "http_error"
    return ApiError(status, cls, message, reason, api_status, payload)


class Client:
    def __init__(self, token, quota_project, timeout, attempts, base_delay):
        self.token = token
        self.quota_project = quota_project
        self.timeout = timeout
        self.attempts = attempts
        self.base_delay = base_delay

    def _once(self, method, url, body):
        data = None
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json",
                   "User-Agent": "spendcap/" + VERSION}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.quota_project:
            headers["x-goog-user-project"] = self.quota_project
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            opener = _OPENER_DIRECT if _is_loopback(url) else _OPENER
            with opener.open(req, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            raise classify(e.code, payload)
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise ApiError(0, "network", "network error: %s" % scrub(reason))
        try:
            payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except ValueError:
            raise ApiError(status, "bad_response", "the API answered HTTP %d with a body that is not JSON" % status)
        # A success status with an error body, or a body that is not an
        # object, is an error, never a success.
        if not isinstance(payload, dict):
            raise ApiError(status, "bad_response", "the API answered HTTP %d with a body that is not a JSON object" % status)
        if "error" in payload:
            err = payload.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            if isinstance(code, int) and code >= 300:
                raise classify(code, payload)
            raise ApiError(status, "bad_response", "the API answered HTTP %d with an error body" % status, body=payload)
        return payload

    def call(self, method, url, body=None, retry=True):
        """Send a request. Retries 429, 5xx and network errors when retry is True."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._once(method, url, body)
            except ApiError as e:
                if not (retry and e.cls in TRANSIENT and attempt < self.attempts):
                    raise
                delay = self.base_delay * (2 ** (attempt - 1))
                log("%s %s answered %s, retry %d of %d in %.1fs" % (
                    method, scrub(url), e.cls, attempt, self.attempts - 1, delay))
                time.sleep(delay)

    def write(self, method, url, body, verify, what):
        """Send a write. Never resend it blind.

        After an answer that leaves the outcome unknown (429, 5xx, network,
        or a success status with a malformed body), verify() reads the
        current state. It returns the confirmed result, or None when the
        write has not taken effect. Returns (answer, confirmed_by_read).
        """
        uncertain = False
        for attempt in range(1, max(1, self.attempts) + 1):
            try:
                return self._once(method, url, body), False
            except ApiError as e:
                unknown = e.cls in TRANSIENT or e.cls == "bad_response"
                uncertain = uncertain or unknown
                if uncertain:
                    got = _checked(verify, what, e.cls)
                    if got is not None:
                        log("the %s took effect, although its answer was %s" % (what, e.cls))
                        return got, True
                if not (e.cls in TRANSIENT and attempt < self.attempts):
                    raise
                delay = self.base_delay * (2 ** (attempt - 1))
                log("%s answered %s and did not take effect. Retry %d of %d in %.1fs" % (
                    what, e.cls, attempt, self.attempts - 1, delay))
                time.sleep(delay)
        raise Fail("internal", "the write loop ended without a result")


def _checked(verify, what, cause):
    """Run a state check after an unclear write answer. A failed check is an unknown outcome."""
    try:
        return verify()
    except (ApiError, Fail) as e:
        raise Fail("unknown_outcome", "the %s answer was %s, and the check of the result failed (%s: %s). "
                   "The change may have taken effect. Run status before you try again."
                   % (what, cause, getattr(e, "cls", "error"), getattr(e, "message", e)))


# ----------------------------------------------------------------- Google APIs


def resolve_project_number(client, crm, project):
    url = "%s/v3/projects/%s" % (crm, urllib.parse.quote(project, safe=":"))
    try:
        p = client.call("GET", url)
    except ApiError as e:
        raise Fail(e.cls, "cannot resolve project %s to a number through Cloud Resource Manager (%s). "
                   "Pass only --project-number to skip this call." % (project, e.message), extra={"reason": e.reason})
    name = str(p.get("name", ""))
    m = re.fullmatch(r"projects/([0-9]+)", name)
    if not m:
        raise Fail("bad_response", "Cloud Resource Manager returned no project number for %s" % project)
    return m.group(1)


def discover_billing_account(client, billing, project):
    url = "%s/v1/projects/%s/billingInfo" % (billing, urllib.parse.quote(project, safe=":"))
    try:
        info = client.call("GET", url)
    except ApiError as e:
        raise Fail(e.cls, "cannot read the billing account of project %s (%s). Pass --billing-account." % (
            project, e.message), extra={"reason": e.reason})
    name = str(info.get("billingAccountName", ""))
    if not info.get("billingEnabled") or not name.startswith("billingAccounts/"):
        raise Fail("invalid_input", "project %s has no active billing account. Pass --billing-account." % project)
    return parse_billing_account(name)


def list_budgets(client, budgets, account, project_number):
    out = []
    token = ""
    pages = 0
    while True:
        q = {"pageSize": "100", "scope": "projects/" + project_number}
        if token:
            q["pageToken"] = token
        url = "%s/v1/billingAccounts/%s/budgets?%s" % (budgets, account, urllib.parse.urlencode(q))
        page = client.call("GET", url)
        items = page.get("budgets", [])
        if not isinstance(items, list) or not all(isinstance(b, dict) for b in items):
            raise Fail("bad_response", "the budget list answer has a budgets field that is not a list of objects")
        token = page.get("nextPageToken") or ""
        if not isinstance(token, str):
            raise Fail("bad_response", "the budget list answer has a nextPageToken that is not a string")
        out.extend(items)
        pages += 1
        if not token:
            return out
        if pages > 1000:
            raise Fail("server_error", "the budget list did not end after 1000 pages")


def same_scope(budget, project_number, service):
    f = budget.get("budgetFilter") or {}
    return f.get("projects") == ["projects/" + project_number] and f.get("services") == ["services/" + service]


def shape_problems(b):
    """Return why budget b does not have the shape that this tool manages."""
    probs = []
    f = b.get("budgetFilter") or {}
    for k in ("labels", "subaccounts", "resourceAncestors", "creditTypes", "customPeriod"):
        if f.get(k):
            probs.append("budgetFilter.%s is set" % k)
    if f.get("creditTypesTreatment") != "EXCLUDE_ALL_CREDITS":
        probs.append("budgetFilter.creditTypesTreatment is %s, not EXCLUDE_ALL_CREDITS" % f.get("creditTypesTreatment"))
    if f.get("calendarPeriod", "MONTH") != "MONTH":
        probs.append("budgetFilter.calendarPeriod is %s, not MONTH" % f.get("calendarPeriod"))
    amt = b.get("amount") or {}
    spec = amt.get("specifiedAmount")
    if not isinstance(spec, dict):
        probs.append("the amount is not a specifiedAmount (%s)" % ",".join(sorted(amt)) or "none")
    elif not spec.get("currencyCode"):
        probs.append("the amount has no currencyCode")
    # The real API returns exactly this rule for a cap budget that this tool
    # created (observed against the real API on 2026-12-11).
    rule = b.get("notificationsRule")
    if not (isinstance(rule, dict) and len(rule) == 1 and rule.get("enableProjectLevelRecipients") is True):
        probs.append("notificationsRule is not exactly enableProjectLevelRecipients true")
    return probs


def find(client, ctx):
    """Return (cap budget or None, list of alerts-only budgets with the same scope)."""
    allb = list_budgets(client, ctx["budgets"], ctx["account"], ctx["project_number"])
    ctx["last_list"] = allb
    scoped = [b for b in allb if same_scope(b, ctx["project_number"], ctx["service"])]
    for b in scoped:
        check_name(ctx, b.get("name"))
        check_amount(b)
    caps = [b for b in scoped if "spendCap" in b]
    plain = [b for b in scoped if "spendCap" not in b]
    if len(caps) > 1:
        raise Fail("ambiguous", "more than one cap budget matches the project and service: %s. "
                   "Delete the extra budgets by hand." % ", ".join(sorted(str(b.get("name", "?")) for b in caps)))
    for b in caps:
        probs = shape_problems(b)
        if probs:
            raise Fail("unmanaged_shape", "the cap budget %s has a shape that this tool does not manage: %s. "
                       "Nothing was changed." % (b.get("name"), "; ".join(probs)))
    return (caps[0] if caps else None), plain


def check_name(ctx, name):
    """A budget name must belong to the requested billing account."""
    if not BUDGET_NAME_RE.fullmatch(str(name or "")) or not str(name).startswith(
            "billingAccounts/%s/budgets/" % ctx["account"]):
        raise Fail("bad_response", "the API returned a budget name that is not on billing account %s: %r"
                   % (ctx["account"], name))
    return name


def check_amount(b):
    """A specifiedAmount from the API must hold whole non-negative numbers."""
    spec = (b.get("amount") or {}).get("specifiedAmount")
    if not isinstance(spec, dict):
        return
    try:
        units = int(spec.get("units", "0") or "0")
        nanos = int(spec.get("nanos", 0) or 0)
    except (TypeError, ValueError):
        raise Fail("bad_response", "the API returned an amount that is not a number for %s" % b.get("name"))
    if units < 0 or nanos < 0 or nanos > 999999999:
        raise Fail("bad_response", "the API returned a negative or invalid amount for %s" % b.get("name"))


def listed(client, ctx, name):
    """Read the budget back through the budget list of the project. None when absent."""
    allb = list_budgets(client, ctx["budgets"], ctx["account"], ctx["project_number"])
    for b in allb:
        if b.get("name") == name:
            return b
    return None


def cap_state(b):
    if b is None or "spendCap" not in b:
        return None
    sc = b.get("spendCap")
    if not isinstance(sc, dict):
        return "STATE_UNSPECIFIED"
    return sc.get("outputState") or "STATE_UNSPECIFIED"


def describe(b):
    if b is None:
        return None
    spec = (b.get("amount") or {}).get("specifiedAmount")
    d = {
        "name": b.get("name"),
        "display_name": b.get("displayName", ""),
        "amount": format_amount(spec.get("units"), spec.get("nanos")) if isinstance(spec, dict) else None,
        "currency": spec.get("currencyCode") if isinstance(spec, dict) else None,
        "output_state": cap_state(b),
        "reconciling": bool((b.get("spendCap") or {}).get("reconciling", False)) if "spendCap" in b else None,
    }
    return d


def budget_url(ctx, name):
    return "%s/v1/%s" % (ctx["budgets"], check_name(ctx, name))


def create_body(ctx, display_name, units, nanos, currency):
    amount = {"currencyCode": currency, "units": units}
    if nanos:
        amount["nanos"] = nanos
    return {
        "displayName": display_name,
        "budgetFilter": {
            "projects": ["projects/" + ctx["project_number"]],
            "services": ["services/" + ctx["service"]],
            "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
            "calendarPeriod": "MONTH",
        },
        "amount": {"specifiedAmount": amount},
        "thresholdRules": [
            {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
            {"thresholdPercent": 0.8, "spendBasis": "CURRENT_SPEND"},
            {"thresholdPercent": 1.0, "spendBasis": "CURRENT_SPEND"},
        ],
        "notificationsRule": {"enableProjectLevelRecipients": True},
        "spendCap": {"inputState": "CONFIGURED"},
    }


# ----------------------------------------------------------------- desired state


def desired_changes(cap, want):
    """Return the list of (field, old, new) that differ between cap and want."""
    d = describe(cap)
    changes = []
    if want.get("display_name") is not None and want["display_name"] != d["display_name"]:
        changes.append(("display_name", d["display_name"], want["display_name"]))
    if d["amount"] is None:
        changes.append(("amount", None, format_amount(want["units"], want["nanos"])))
    elif (want["units"], want["nanos"]) != parse_amount(d["amount"]):
        changes.append(("amount", d["amount"], format_amount(want["units"], want["nanos"])))
    if want.get("currency") is not None and want["currency"] != d["currency"]:
        changes.append(("currency", d["currency"], want["currency"]))
    return changes


def good_cap(b, ctx, want):
    """True when b is a cap budget for this scope that matches want."""
    return (isinstance(b, dict) and BUDGET_NAME_RE.fullmatch(str(b.get("name", ""))) is not None
            and "spendCap" in b and same_scope(b, ctx["project_number"], ctx["service"])
            and not shape_problems(b) and not desired_changes(b, want))


MANAGED_THRESHOLDS = [(0.5, "CURRENT_SPEND"), (0.8, "CURRENT_SPEND"), (1.0, "CURRENT_SPEND")]


def alerts_only_problems(b):
    """Why an alerts-only budget is not one that this tool left behind."""
    probs = shape_problems(b)
    rules = b.get("thresholdRules") or []
    try:
        got = sorted((float(r.get("thresholdPercent")), r.get("spendBasis", "CURRENT_SPEND")) for r in rules)
    except (TypeError, ValueError, AttributeError):
        got = None
    if got != MANAGED_THRESHOLDS:
        probs.append("the threshold rules are not 0.5, 0.8 and 1.0 on CURRENT_SPEND")
    if "spendCap" in b:
        probs.append("the budget has a spend cap")
    return probs


def lift_done(b):
    """True when b shows a lifted cap, or a lift that the API still processes."""
    sc = (b or {}).get("spendCap")
    if not isinstance(sc, dict):
        return False
    return sc.get("outputState") == "AWAITING_NEXT_PERIOD" or (
        sc.get("outputState") == "ENFORCED" and sc.get("reconciling") is True)


def default_display_name(ctx):
    alias = next((k for k, v in SERVICE_ALIASES.items() if v == ctx["service"]), ctx["service"])
    return ("spend cap %s" % alias)[:MAX_DISPLAY_NAME]


def want_from_args(args, cap):
    units, nanos = parse_amount(args.amount)
    currency = parse_currency(args.currency)
    if cap is not None:
        cur = describe(cap)["currency"]
        if currency is None:
            currency = cur
        elif currency != cur:
            raise Fail("invalid_input", "--currency %s differs from the currency %s of the existing cap budget. "
                       "The currency must be the currency of the billing account and cannot change." % (currency, cur))
    return {"units": units, "nanos": nanos, "currency": currency, "display_name": args.display_name}


def state_warnings(run, d):
    """Warn about a cap state that needs attention."""
    s = d["output_state"]
    if s == "ENFORCED":
        run.warn("the cap is ENFORCED: usage of the service is paused until the next period or a lift")
    elif s == "AWAITING_NEXT_PERIOD":
        run.warn("the cap is lifted (AWAITING_NEXT_PERIOD): it does not pause the service until the next period")
    elif s not in ("CONFIGURED",):
        run.warn("the cap state is %s: the API did not report a known state" % s)


# ----------------------------------------------------------------- commands


class Run:
    def __init__(self, action, args):
        self.action = action
        self.args = args
        self.result = {"action": action, "version": VERSION, "warnings": [], "requests": []}

    def warn(self, msg):
        self.result["warnings"].append(msg)
        log("WARNING: " + msg)

    def planned(self, method, url, mask=None, body=None):
        req = {"method": method, "url": url}
        if mask is not None:
            req["update_mask"] = mask
        if body is not None:
            req["body"] = body
        self.result["requests"].append(req)
        log("%s %s %s" % ("would send" if self.args.dry_run else "sending", method, url))
        if mask is not None:
            log("  updateMask=%s" % mask)
        if body is not None:
            log("  body=%s" % json.dumps(body, sort_keys=True))


def valid_display_name(s):
    if not s.strip() or len(s) > MAX_DISPLAY_NAME:
        return False
    for c in s:
        o = ord(c)
        if o < 32 or 127 <= o < 160 or o in (0x2028, 0x2029):
            return False
    return True


def env_seconds(name, default):
    """A delay in seconds from the environment, 0 to 60."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw.strip()):
        raise Fail("invalid_input", "%s must be a number of seconds from 0 to 60" % name)
    v = float(raw.strip())
    if not (0 <= v <= 60):
        raise Fail("invalid_input", "%s must be a number of seconds from 0 to 60" % name)
    return v


def setup(args, run):
    ctx = {}
    ctx["budgets"] = check_endpoint("--budgets-endpoint", args.budgets_endpoint, DEFAULT_BUDGETS)
    ctx["crm"] = check_endpoint("--crm-endpoint", args.crm_endpoint, DEFAULT_CRM)
    ctx["billing"] = check_endpoint("--billing-endpoint", args.billing_endpoint, DEFAULT_BILLING)
    ctx["service"] = parse_service(args.service)
    if args.display_name is not None and not valid_display_name(args.display_name):
        raise Fail("invalid_input", "--display-name must hold 1 to %d characters on one line, without control "
                   "characters" % MAX_DISPLAY_NAME)
    project = (args.project or "").strip()
    pnum = (args.project_number or "").strip()
    project_id = None
    if pnum and not PROJECT_NUMBER_RE.fullmatch(pnum):
        raise Fail("invalid_input", "--project-number must be a project number such as 123456789012")
    if project and PROJECT_NUMBER_RE.fullmatch(project):
        if pnum and pnum != project:
            raise Fail("invalid_argument", "--project %s and --project-number %s name different projects" % (project, pnum))
        pnum = project
    elif project:
        if not PROJECT_ID_RE.fullmatch(project):
            raise Fail("invalid_input", "--project must be a project id such as my-project or a project number")
        project_id = project
    if not project and not pnum:
        raise Fail("invalid_input", "--project or --project-number is required")
    ctx["project"] = project or pnum
    # Check the amount and the currency before any request.
    if getattr(args, "amount", None) is not None:
        parse_amount(args.amount)
    parse_currency(getattr(args, "currency", None))
    quota = args.quota_project if args.quota_project is not None else os.environ.get("GOOGLE_BILLING_PROJECT", "")
    quota = (quota or "").strip() or None
    if quota and not (PROJECT_ID_RE.fullmatch(quota) or PROJECT_NUMBER_RE.fullmatch(quota)):
        raise Fail("invalid_input", "--quota-project must be a project id or number")
    if not (1 <= args.attempts <= 10):
        raise Fail("invalid_input", "--attempts must be a whole number from 1 to 10")
    if not (0 < args.timeout <= 600):
        raise Fail("invalid_input", "--timeout must be more than 0 and at most 600 seconds")
    env_seconds("SPENDCAP_RETRY_BASE_DELAY", 1.0)
    env_seconds("SPENDCAP_DELETE_CONFIRM_DELAY", 5.0)
    run.result.update({"service": ctx["service"], "project": ctx["project"]})

    token, source = get_token(args)
    log("credentials: %s" % source)
    client = Client(token, quota, args.timeout, args.attempts, env_seconds("SPENDCAP_RETRY_BASE_DELAY", 1.0))
    ctx["confirm_delay"] = env_seconds("SPENDCAP_DELETE_CONFIRM_DELAY", 5.0)
    if project_id:
        # A project id is always resolved. With --project-number too, the
        # two must name the same project.
        resolved = resolve_project_number(client, ctx["crm"], project_id)
        if pnum and pnum != resolved:
            raise Fail("invalid_argument", "--project %s has the number %s, but --project-number is %s. "
                       "Pass matching values, or only one of them." % (project_id, resolved, pnum))
        pnum = resolved
    ctx["project_number"] = pnum
    if args.billing_account:
        ctx["account"] = parse_billing_account(args.billing_account)
    else:
        ctx["account"] = discover_billing_account(client, ctx["billing"], project or pnum)
        log("billing account of the project: %s" % ctx["account"])
    run.result.update({"project_number": pnum, "billing_account": ctx["account"]})
    return client, ctx


def cmd_status(args, run, client, ctx):
    cap, plain = find(client, ctx)
    run.result["budget"] = describe(cap)
    run.result["alerts_only_budgets"] = [b.get("name") for b in plain]
    if cap is None:
        log("no cap budget for project %s and service %s" % (ctx["project_number"], ctx["service"]))
        return "absent", EXIT_OK
    d = describe(cap)
    log("cap budget %s: %s %s, state %s" % (d["name"], d["amount"], d["currency"], d["output_state"]))
    state_warnings(run, d)
    return "present", EXIT_OK


def _delete_target(args, ctx, plain):
    """Alerts-only budget that remove --delete-budget deletes when no cap exists."""
    name = args.display_name or default_display_name(ctx)
    hits = [b for b in plain if b.get("displayName") == name]
    if len(hits) > 1:
        raise Fail("ambiguous", "more than one alerts-only budget with this project, service and display name: %s"
                   % ", ".join(sorted(str(b.get("name", "?")) for b in hits)))
    if not hits and plain:
        raise Fail("unmatched_budgets", "no cap budget, and no alerts-only budget with the display name %r. "
                   "Alerts-only budgets with this project and service: %s. Pass --display-name to pick one."
                   % (name, ", ".join(sorted(str(b.get("name", "?")) for b in plain))))
    if hits:
        probs = alerts_only_problems(hits[0])
        if probs:
            raise Fail("unmanaged_shape", "the alerts-only budget %s does not have the shape that this tool leaves "
                       "behind: %s. Nothing was changed." % (hits[0].get("name"), "; ".join(probs)))
    return hits[0] if hits else None


def cmd_plan(args, run, client, ctx):
    cap, plain = find(client, ctx)
    run.result["budget"] = describe(cap)
    state = args.state
    if state == "present":
        want = want_from_args(args, cap)
        if (want["units"], want["nanos"]) == ("0", 0):
            run.warn("the amount is 0: the cap pauses the service at the first billed use")
        if cap is None:
            if want["currency"] is None:
                run.warn("no --currency given: ensure fails until it gets the billing account currency")
            run.result["changes"] = [{"field": "budget", "old": None, "new": "create"}]
            if plain:
                run.warn("budgets without a cap with the same project and service exist: %s. The API allows one "
                         "budget per scope (documented by Google), so the create can fail with an overlap error." % ", ".join(
                             str(b.get("name")) for b in plain))
            log("plan: create a cap budget of %s %s" % (format_amount(want["units"], want["nanos"]), want["currency"] or "?"))
            return "create", EXIT_CHANGES
        d = describe(cap)
        changes = desired_changes(cap, want)
        run.result["changes"] = [{"field": f, "old": o, "new": n} for f, o, n in changes]
        state_warnings(run, d)
        if not changes:
            log("plan: in sync")
            return "in_sync", EXIT_OK
        for f, o, n in changes:
            log("plan: %s %r -> %r" % (f, o, n))
        if d["output_state"] == "ENFORCED":
            run.warn("ensure refuses this change while the cap is ENFORCED. Run lift, then ensure again.")
            run.result["blocked"] = "enforced"
        return "update", EXIT_CHANGES
    if cap is None:
        if state == "deleted":
            target = _delete_target(args, ctx, plain)
            if target:
                run.result["changes"] = [{"field": "budget", "old": target.get("name"), "new": "delete"}]
                log("plan: delete the alerts-only budget %s" % target.get("name"))
                return "delete", EXIT_CHANGES
        log("plan: in sync (no cap budget)")
        return "in_sync", EXIT_OK
    verb = "remove_cap" if state == "alerts_only" else "delete"
    run.result["changes"] = [{"field": "spend_cap" if verb == "remove_cap" else "budget", "old": cap.get("name"), "new": verb}]
    if describe(cap)["output_state"] == "ENFORCED":
        run.warn("the cap is ENFORCED: remove refuses. Run lift first.")
        run.result["blocked"] = "enforced"
    log("plan: %s on %s" % (verb, cap.get("name")))
    return verb, EXIT_CHANGES


def _create(args, run, client, ctx, want):
    if want["currency"] is None:
        raise Fail("invalid_input", "--currency is required to create a cap budget. It must be the currency of "
                   "the billing account, for example USD or EUR. The API rejects any other currency with a bare 400.")
    if want["display_name"] is None:
        want = dict(want, display_name=default_display_name(ctx))
    body = create_body(ctx, want["display_name"], want["units"], want["nanos"], want["currency"])
    url = "%s/v1/billingAccounts/%s/budgets" % (ctx["budgets"], ctx["account"])
    run.planned("POST", url, body=body)
    if args.dry_run:
        return "would_create", EXIT_CHANGES

    def verify():
        cap, _ = find(client, ctx)
        return cap

    resp, _ = client.write("POST", url, body, verify, "create")
    # Judge the create on the budget list, not on the answer alone.
    try:
        cap, _ = find(client, ctx)
    except (ApiError, Fail) as e:
        raise Fail("unknown_outcome", "the create was answered, but the budget list cannot be read (%s). A budget "
                   "may exist. Run status." % getattr(e, "message", e))
    if cap is None or not good_cap(cap, ctx, want):
        raise Fail("bad_response", "the API answered the create, but the budget list shows %s. Check the budget "
                   "by hand." % ("no cap budget" if cap is None else "a cap budget that differs: %s" % (
                       desired_changes(cap, want),)))
    if isinstance(resp, dict) and resp.get("name") is not None:
        try:
            check_name(ctx, resp.get("name"))
        except Fail as e:
            raise Fail("bad_response", "%s The budget list shows that the cap budget %s exists. Run status." % (
                e.message, cap.get("name")))
    if not (isinstance(resp, dict) and resp.get("name") == cap.get("name")):
        run.warn("the create answer did not name the budget that the list shows: %s" % cap.get("name"))
    run.result["budget"] = describe(cap)
    log("created %s" % cap.get("name"))
    return "created", EXIT_OK


def _read_back(client, ctx, name, what):
    """Read a budget back after a write. A failed read is an unknown outcome."""
    try:
        return listed(client, ctx, name)
    except (ApiError, Fail) as e:
        raise Fail("unknown_outcome", "the %s was answered, but the budget list cannot be read (%s). Run status."
                   % (what, getattr(e, "message", e)))


def _answer_names(resp, name, what):
    """Fail when the answer names another budget. Returns False when it names none.

    An answer without a name counts only when the read back confirms the write.
    """
    got = resp.get("name") if isinstance(resp, dict) else None
    if got is not None and got != name:
        raise Fail("bad_response", "the %s answer names another budget: %r, not %s" % (what, got, name))
    return got is not None


def _warn_unnamed(run, named, what):
    if not named:
        run.warn("the %s answer named no budget. The read back of the budget list confirms the %s" % (what, what))


def cmd_ensure(args, run, client, ctx):
    cap, plain = find(client, ctx)
    want = want_from_args(args, cap)
    if (want["units"], want["nanos"]) == ("0", 0):
        run.warn("the amount is 0: the cap pauses the service at the first billed use")
    if cap is None:
        if plain:
            run.warn("budgets without a cap with the same project and service exist: %s. The API allows one budget "
                     "per scope (documented by Google), so the create can fail with an overlap error."
                     % ", ".join(str(b.get("name")) for b in plain))
        return _create(args, run, client, ctx, want)
    d = describe(cap)
    run.result["budget"] = d
    changes = desired_changes(cap, want)
    run.result["changes"] = [{"field": f, "old": o, "new": n} for f, o, n in changes]
    if not changes:
        state_warnings(run, d)
        if d["output_state"] == "ENFORCED" and args.fail_if_enforced:
            return "enforced", EXIT_REFUSED
        if d["output_state"] == "AWAITING_NEXT_PERIOD" and args.fail_if_lifted:
            return "cap_lifted", EXIT_REFUSED
        log("in sync: %s" % d["name"])
        return "in_sync", EXIT_OK
    if d["output_state"] == "ENFORCED":
        raise Fail("enforced", "cap is enforced; run lift, then ensure again. Google does not allow edits "
                   "of a spend cap budget while it is enforced.", EXIT_REFUSED)
    mask = []
    body = {"spendCap": {"inputState": "CONFIGURED"}}
    for f, _, _ in changes:
        if f == "display_name":
            mask.append("displayName")
            body["displayName"] = want["display_name"]
        elif f == "amount":
            mask.append("amount.specifiedAmount")
            amt = {"currencyCode": want["currency"], "units": want["units"]}
            if want["nanos"]:
                amt["nanos"] = want["nanos"]
            body["amount"] = {"specifiedAmount": amt}
    mask.append("spendCap.inputState")
    if d["output_state"] == "AWAITING_NEXT_PERIOD":
        run.warn("the cap is lifted (AWAITING_NEXT_PERIOD). The API requires inputState CONFIGURED in this update. "
                 "Google documents that a lifted cap does not trigger again in this period unless an edit "
                 "increases the amount. Whether this update arms the cap again is not verified.")
    elif d["output_state"] != "CONFIGURED":
        state_warnings(run, d)
    url = budget_url(ctx, d["name"])
    full = url + "?" + urllib.parse.urlencode({"updateMask": ",".join(mask)})
    run.planned("PATCH", full, mask=",".join(mask), body=body)
    if args.dry_run:
        return "would_update", EXIT_CHANGES

    def verify():
        b = listed(client, ctx, d["name"])
        return b if good_cap(b, ctx, want) else None

    resp, _ = client.write("PATCH", full, body, verify, "update")
    named = _answer_names(resp, d["name"], "update")
    b = _read_back(client, ctx, d["name"], "update")
    if not good_cap(b, ctx, want):
        raise Fail("bad_response", "the API answered the update, but the budget list does not show the requested "
                   "values. Check %s by hand." % d["name"])
    _warn_unnamed(run, named, "update")
    run.result["budget"] = describe(b)
    log("updated %s" % d["name"])
    if cap_state(b) == "AWAITING_NEXT_PERIOD":
        run.warn("the update is done, but the cap is still lifted (AWAITING_NEXT_PERIOD)")
        if args.fail_if_lifted:
            return "cap_lifted", EXIT_REFUSED
    return "updated", EXIT_OK


def cmd_lift(args, run, client, ctx):
    cap, _ = find(client, ctx)
    if cap is None:
        raise Fail("not_found", "no cap budget for project %s and service %s" % (ctx["project_number"], ctx["service"]))
    d = describe(cap)
    run.result["budget"] = d
    if d["output_state"] == "AWAITING_NEXT_PERIOD":
        log("the cap is already lifted until the next period: %s" % d["name"])
        return "already_lifted", EXIT_OK
    if d["output_state"] != "ENFORCED":
        raise Fail("not_enforced", "the cap is %s, not ENFORCED. The API accepts a lift only while the cap is "
                   "ENFORCED." % d["output_state"], EXIT_REFUSED)
    mask = "spendCap.inputState"
    url = budget_url(ctx, d["name"]) + "?" + urllib.parse.urlencode({"updateMask": mask})
    body = {"spendCap": {"inputState": "AWAITING_NEXT_PERIOD"}}
    run.planned("PATCH", url, mask=mask, body=body)
    if args.dry_run:
        return "would_lift", EXIT_CHANGES

    def verify():
        b = listed(client, ctx, d["name"])
        return b if lift_done(b) else None

    resp, _ = client.write("PATCH", url, body, verify, "lift")
    named = _answer_names(resp, d["name"], "lift")
    b = _read_back(client, ctx, d["name"], "lift")
    if not lift_done(b):
        raise Fail("bad_response", "the API answered the lift, but the budget list does not show "
                   "AWAITING_NEXT_PERIOD. Check %s by hand." % d["name"])
    _warn_unnamed(run, named, "lift")
    run.result["budget"] = describe(b)
    if cap_state(b) == "ENFORCED":
        run.warn("the API still processes the lift (reconciling). Run status later.")
    log("lift sent; the cap state is now %s. Service usage can take up to one hour to recover." % cap_state(b))
    return "lifted", EXIT_OK


def _confirm_gone(client, ctx, name, before):
    """True when two list reads, ctx["confirm_delay"] seconds apart, both lack the budget.

    A read that is empty while the list before the delete held other budgets
    is not proof: the list can hide budgets from the caller.
    """
    others = [b for b in before if b.get("name") != name]
    for i in range(2):
        if i:
            time.sleep(ctx["confirm_delay"])
        allb = list_budgets(client, ctx["budgets"], ctx["account"], ctx["project_number"])
        if any(b.get("name") == name for b in allb):
            return False
        if others and not allb:
            return False
    return True


def cmd_remove(args, run, client, ctx):
    cap, plain = find(client, ctx)
    before = list(ctx.get("last_list") or [])
    run.result["budget"] = describe(cap)
    target = cap
    if cap is None:
        if args.delete_budget:
            target = _delete_target(args, ctx, plain)
        if target is None:
            log("no cap budget for project %s and service %s: nothing to remove" % (ctx["project_number"], ctx["service"]))
            return "absent", EXIT_OK
        run.result["budget"] = describe(target)
    d = describe(target)
    if d["output_state"] == "ENFORCED":
        raise Fail("enforced", "cap is enforced; run lift, then remove again. Google does not allow edits or "
                   "deletion of a spend cap budget while it is enforced.", EXIT_REFUSED)
    url = budget_url(ctx, d["name"])
    if args.delete_budget:
        method, full, mask, body, verb = "DELETE", url, None, None, "delete"
    else:
        mask = "spendCap"
        method, full, body, verb = "PATCH", url + "?" + urllib.parse.urlencode({"updateMask": mask}), {}, "remove_cap"
    run.planned(method, full, mask=mask, body=body)
    if not args.yes:
        log("%s needs --yes. Nothing was sent." % ("deleting the budget" if verb == "delete" else "removing the cap"))
        return "needs_yes", EXIT_CHANGES
    if args.dry_run:
        return "would_" + verb, EXIT_CHANGES
    if verb == "delete":
        # The budget list of the project is the check. A caller with access
        # to the project only gets 403, not 404, for a budget that is gone,
        # and the real API answered 403 to deletes that took effect.
        def verify():
            return True if _confirm_gone(client, ctx, d["name"], before) else None

        try:
            client.write(method, full, body, verify, "delete")
        except ApiError as e:
            if e.cls not in ("permission_denied", "not_found"):
                raise
            try:
                gone = _confirm_gone(client, ctx, d["name"], before)
            except (ApiError, Fail) as e2:
                raise Fail("unknown_outcome", "the delete answered %s, and the budget list cannot be read (%s). "
                           "Run status." % (e.cls, getattr(e2, "message", e2)))
            if not gone:
                raise Fail(e.cls, "the delete answered %s (%s), and the budget list does not prove that the budget "
                           "is gone. The outcome is unknown. Run status." % (e.cls, e.message),
                           extra={"reason": e.reason})
            run.warn("the API answered %s to the delete, but two reads of the budget list no longer show the "
                     "budget" % e.cls)
            log("deleted %s" % d["name"])
            return "deleted", EXIT_OK
        try:
            after = list_budgets(client, ctx["budgets"], ctx["account"], ctx["project_number"])
        except (ApiError, Fail) as e:
            raise Fail("unknown_outcome", "the delete was answered, but the budget list cannot be read (%s). "
                       "Run status." % getattr(e, "message", e))
        if any(b.get("name") == d["name"] for b in after):
            raise Fail("bad_response", "the API answered the delete, but the budget %s is still listed" % d["name"])
        if not after and any(b.get("name") != d["name"] for b in before):
            raise Fail("unknown_outcome", "the API answered the delete, but the budget list is now empty although it "
                       "held other budgets before. That is not proof of the delete. Run status.")
        log("deleted %s" % d["name"])
        return "deleted", EXIT_OK

    def uncapped(b):
        return isinstance(b, dict) and b.get("name") == d["name"] and "spendCap" not in b

    def verify():
        b = listed(client, ctx, d["name"])
        return b if uncapped(b) else None

    resp, _ = client.write(method, full, body, verify, "cap removal")
    named = _answer_names(resp, d["name"], "cap removal")
    b = _read_back(client, ctx, d["name"], "cap removal")
    if not uncapped(b):
        raise Fail("bad_response", "the API answered the cap removal, but the budget list shows %s"
                   % ("no such budget" if b is None else "the budget still with a spend cap"))
    _warn_unnamed(run, named, "cap removal")
    run.result["budget"] = describe(b)
    log("removed the cap; %s is now an alerts-only budget" % d["name"])
    return "cap_removed", EXIT_OK


# ----------------------------------------------------------------- output


def result_line(res):
    def q(v):
        s = "" if v is None else str(v)
        if s == "" or re.search(r'[\s"=\\]', s):
            return json.dumps(s)
        return s
    parts = ["RESULT", res["action"], res["class"]]
    b = res.get("budget") or {}
    kv = [
        ("exit", res.get("exit_code")),
        ("billing_account", res.get("billing_account")),
        ("project_number", res.get("project_number")),
        ("service", res.get("service")),
        ("budget", b.get("name")),
        ("output_state", b.get("output_state")),
        ("amount", b.get("amount")),
        ("currency", b.get("currency")),
        ("display_name", b.get("display_name")),
        ("changes", len(res.get("changes") or [])),
        ("warnings", len(res.get("warnings") or [])),
        ("reason", res.get("reason")),
    ]
    for k, v in kv:
        if v is not None and v != "":
            parts.append("%s=%s" % (k, q(v)))
    return scrub(" ".join(parts))


def write_report(path, res):
    path = os.path.abspath(path)
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".spendcap-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(scrub(json.dumps(res, indent=2, sort_keys=True)) + "\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        raise Fail("usage", message)


def build_parser():
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    g = common.add_argument_group("target")
    g.add_argument("--project", help="project id or number. With --project-number, both must name the same project")
    g.add_argument("--project-number", help="project number. Alone, it skips the Cloud Resource Manager call")
    g.add_argument("--billing-account", help="billing account id 000000-AAAAAA-BBBBBB; read from the project when absent")
    g.add_argument("--service", default="vertex-ai",
                   help="billing service id or alias (%s); default vertex-ai" % ", ".join(sorted(SERVICE_ALIASES)))
    g.add_argument("--display-name", help="budget display name, at most 60 characters")
    a = common.add_argument_group("access")
    a.add_argument("--token-file", help="file with an access token, or - for standard input")
    a.add_argument("--quota-project", help="project for x-goog-user-project; default GOOGLE_BILLING_PROJECT, else none")
    a.add_argument("--budgets-endpoint", default=DEFAULT_BUDGETS, help=argparse.SUPPRESS)
    a.add_argument("--crm-endpoint", default=DEFAULT_CRM, help=argparse.SUPPRESS)
    a.add_argument("--billing-endpoint", default=DEFAULT_BILLING, help=argparse.SUPPRESS)
    a.add_argument("--timeout", type=float, default=60.0, help="seconds per HTTP request (default 60)")
    a.add_argument("--attempts", type=int, default=4, help="attempts for 429, 5xx and network errors (default 4)")
    o = common.add_argument_group("output")
    o.add_argument("--json", action="store_true", help="print the result as one JSON line on stdout")
    o.add_argument("--report-file", help="also write the result as JSON to this file")

    p = _Parser(prog="spendcap.py", description="Manage a Cloud Billing spend cap for one project and one service.",
                allow_abbrev=False)
    p.add_argument("--version", action="version", version="spendcap " + VERSION)
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def add(name, help_text):
        return sub.add_parser(name, parents=[common], help=help_text, description=help_text, allow_abbrev=False)

    s = add("status", "show the cap budget (read only)")
    s.set_defaults(dry_run=False)
    s = add("plan", "compare the desired cap with the actual one (read only): exit 0 in sync, 2 changes")
    s.add_argument("--state", choices=["present", "alerts_only", "deleted"], default="present")
    s.add_argument("--amount")
    s.add_argument("--currency")
    s.set_defaults(dry_run=False)
    s = add("ensure", "create or update the cap budget in place")
    s.add_argument("--amount", required=True, help="cap amount as a decimal string, for example 100 or 12.50")
    s.add_argument("--currency", help="currency of the billing account; needed to create")
    s.add_argument("--fail-if-enforced", action="store_true", help="exit 3 when no change is needed and the cap is ENFORCED")
    s.add_argument("--fail-if-lifted", action="store_true",
                   help="exit 3 when no change is needed and the cap is lifted (AWAITING_NEXT_PERIOD)")
    s.add_argument("--dry-run", action="store_true", help="print the write request and send nothing but reads")
    s = add("lift", "lift an ENFORCED cap until the next period")
    s.add_argument("--dry-run", action="store_true")
    s = add("remove", "remove the cap and keep an alerts-only budget, or delete the budget")
    s.add_argument("--delete-budget", action="store_true", help="delete the budget instead of keeping it alerts-only")
    s.add_argument("--yes", action="store_true", help="confirm the removal; without it nothing is sent")
    s.add_argument("--dry-run", action="store_true")
    return p


COMMANDS = {"status": cmd_status, "plan": cmd_plan, "ensure": cmd_ensure, "lift": cmd_lift, "remove": cmd_remove}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    args = None
    run = Run(argv[0] if argv and argv[0] in COMMANDS else "usage", None)
    try:
        args = parser.parse_args(argv)
        run = Run(args.command, args)
        if args.command == "plan" and args.state == "present" and args.amount is None:
            raise Fail("usage", "plan --state present needs --amount")
        client, ctx = setup(args, run)
        cls, code = COMMANDS[args.command](args, run, client, ctx)
        run.result.update({"class": cls, "exit_code": code, "ok": code in (EXIT_OK, EXIT_CHANGES)})
    except Fail as e:
        log("ERROR [%s] %s" % (e.cls, e.message))
        for h in e.hints:
            log("  " + h)
        run.result.update({"class": e.cls, "exit_code": e.exit_code, "ok": False, "message": scrub(e.message)})
        if e.extra.get("reason"):
            run.result["reason"] = e.extra["reason"]
    except ApiError as e:
        hints = []
        mutating = run.action in ("ensure", "lift", "remove")
        if e.cls == "invalid_argument" and mutating and e.message.strip().rstrip(".") == "Request contains an invalid argument":
            hints = BARE_400_HINTS
        elif e.cls == "overlap":
            hints = ["The API allows one budget per project and service scope. Another budget, with or without "
                     "a cap, already has this scope. Delete it or change its scope, then run ensure again."]
        elif e.cls == "service_disabled":
            hints = ["Enable the named API on the quota project, or pass another --quota-project."]
        elif e.cls == "permission_denied":
            hints = ["The caller needs billing.budgets.* on the billing account or billing.resourcebudgets.* "
                     "on the project. User credentials also need --quota-project."]
        log("ERROR [%s] HTTP %s: %s" % (e.cls, e.status, e.message))
        for h in hints:
            log("  " + h)
        run.result.update({"class": e.cls, "exit_code": EXIT_ERROR, "ok": False, "message": scrub(e.message),
                           "http_status": e.status})
        if e.reason:
            run.result["reason"] = e.reason
        if hints:
            run.result["hints"] = hints
    except KeyboardInterrupt:
        run.result.update({"class": "interrupted", "exit_code": EXIT_ERROR, "ok": False})
    except Exception as e:  # never print a traceback: it could hold request data
        log("ERROR [internal] %s: %s" % (type(e).__name__, scrub(e)))
        run.result.update({"class": "internal", "exit_code": EXIT_ERROR, "ok": False,
                           "message": scrub("%s: %s" % (type(e).__name__, e))})
    res = run.result
    if args is not None and getattr(args, "report_file", None):
        try:
            write_report(args.report_file, res)
        except OSError as e:
            log("ERROR cannot write the report file: %s" % e.strerror)
            res.update({"run_class": res.get("class"), "class": "report_error", "exit_code": EXIT_ERROR,
                        "ok": False})
    if args is not None and getattr(args, "json", False):
        sys.stdout.write(scrub(json.dumps(res, sort_keys=True)) + "\n")
    else:
        sys.stdout.write(result_line(res) + "\n")
    sys.stdout.flush()
    return res["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
