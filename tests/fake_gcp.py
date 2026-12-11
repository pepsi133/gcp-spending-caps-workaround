"""Fake Cloud Billing Budget, Cloud Resource Manager and Cloud Billing APIs.

The server runs on 127.0.0.1 and enforces the API rules that spendcap.py
depends on. It is for tests only.
"""

import copy
import json
import re
import threading
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BARE_400 = (400, {"error": {"code": 400, "message": "Request contains an invalid argument.", "status": "INVALID_ARGUMENT"}})
ELIGIBLE = {"services/C7E2-9256-1C43", "services/AEFD-7695-64FA", "services/152E-C115-5142", "services/29E7-DA93-CA13"}


def err(code, message, status, reason=None):
    e = {"code": code, "message": message, "status": status}
    if reason:
        e["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return code, {"error": e}


class State:
    def __init__(self, token):
        self.lock = threading.RLock()
        self.token = token
        self.reset()

    def reset(self):
        with self.lock:
            self.accounts = {"000000-AAAAAA-BBBBBB": {"currency": "USD", "projects": {"123456789012"}}}
            self.projects = {"my-project": "123456789012", "other-project": "210987654321"}
            self.billing = {"my-project": "000000-AAAAAA-BBBBBB", "123456789012": "000000-AAAAAA-BBBBBB"}
            self.budgets = {}
            self.requests = []
            self.page_size = 2
            self.faults = []
            # "lifted": a lift sets AWAITING_NEXT_PERIOD with reconciling, as in
            # the Google API guide. "reconciling": the cap stays ENFORCED with
            # reconciling true.
            self.lift_mode = "lifted"
            # True: behave as the real API toward a caller with access to the
            # project only. A GET of a missing budget answers 403, and DELETE
            # deletes the budget and then answers 403 (observed against the real API
            # on 2026-12-11).
            self.project_level_caller = False

    # Helpers for tests.
    def add_budget(self, account, body, cap_state=None):
        with self.lock:
            b = copy.deepcopy(body)
            b["name"] = "billingAccounts/%s/budgets/%s" % (account, uuid.uuid4())
            if cap_state:
                b["spendCap"] = {"outputState": cap_state}
            else:
                b.pop("spendCap", None)
            self.budgets[b["name"]] = b
            return b["name"]

    def set_cap_state(self, name, state):
        with self.lock:
            self.budgets[name]["spendCap"] = {"outputState": state}

    def writes(self):
        return [r for r in self.requests if r["method"] != "GET"]


def project_number(state, p):
    p = p[len("projects/"):] if p.startswith("projects/") else p
    return state.projects.get(p, p)


class Handler(BaseHTTPRequestHandler):
    server_version = "fake"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, payload, headers=None):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self, method):
        st = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._send(*err(400, "bad json", "INVALID_ARGUMENT"))
        with st.lock:
            st.requests.append({
                "method": method, "path": parsed.path, "query": query,
                "headers": {k.lower(): v for k, v in self.headers.items() if k.lower() != "authorization"},
                "auth": self.headers.get("Authorization", ""), "body": body, "raw": raw.decode("utf-8", "replace"),
            })
            fault = None
            for f in st.faults:
                if f["method"] == method and re.search(f["path"], parsed.path) and f["times"] > 0:
                    if f.get("skip", 0) > 0:
                        f["skip"] -= 1
                        continue
                    f["times"] -= 1
                    fault = f
                    break
        if self.headers.get("Authorization") != "Bearer " + st.token:
            return self._send(*err(401, "Request had invalid authentication credentials.", "UNAUTHENTICATED"))
        if fault and not fault.get("apply"):
            return self._send(fault["status"], fault.get("body", {}), fault.get("headers"))
        with st.lock:
            code, payload = self.route(st, method, parsed.path, query, body)
        if fault:
            return self._send(fault["status"], fault.get("body", {}), fault.get("headers"))
        return self._send(code, payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    # ------------------------------------------------------------- routes
    def route(self, st, method, path, query, body):
        m = re.match(r"^/v3/projects/([^/]+)$", path)
        if m and method == "GET":
            pid = urllib.parse.unquote(m.group(1))
            if pid not in st.projects:
                return err(403, "The caller does not have permission", "PERMISSION_DENIED", "IAM_PERMISSION_DENIED")
            return 200, {"name": "projects/" + st.projects[pid], "projectId": pid}
        m = re.match(r"^/v1/projects/([^/]+)/billingInfo$", path)
        if m and method == "GET":
            p = urllib.parse.unquote(m.group(1))
            acct = st.billing.get(p)
            info = {"name": "projects/%s/billingInfo" % p, "projectId": p, "billingEnabled": bool(acct)}
            if acct:
                info["billingAccountName"] = "billingAccounts/" + acct
            return 200, info
        m = re.match(r"^/v1/billingAccounts/([^/]+)/budgets$", path)
        if m:
            acct = m.group(1)
            if acct not in st.accounts:
                return err(403, "The caller does not have permission", "PERMISSION_DENIED")
            if method == "GET":
                return self.list(st, acct, query)
            if method == "POST":
                return self.create(st, acct, body or {})
        m = re.match(r"^/v1/(billingAccounts/[^/]+/budgets/[^/]+)$", path)
        if m:
            name = m.group(1)
            if name not in st.budgets:
                if st.project_level_caller:
                    return err(403, "The caller does not have permission", "PERMISSION_DENIED")
                return err(404, "Budget not found", "NOT_FOUND")
            if method == "GET":
                return 200, copy.deepcopy(st.budgets[name])
            if method == "PATCH":
                return self.patch(st, name, query, body or {})
            if method == "DELETE":
                b = st.budgets[name]
                if (b.get("spendCap") or {}).get("outputState") == "ENFORCED":
                    return err(400, "Cannot delete a spend cap budget while it is enforced.", "FAILED_PRECONDITION")
                del st.budgets[name]
                if st.project_level_caller:
                    return err(403, "The caller does not have permission", "PERMISSION_DENIED")
                return 200, {}
        return err(404, "no such method", "NOT_FOUND")

    def list(self, st, acct, query):
        items = [b for n, b in st.budgets.items() if n.startswith("billingAccounts/%s/" % acct)]
        scope = query.get("scope")
        if scope:
            num = project_number(st, scope)
            items = [b for b in items if "projects/" + num in ((b.get("budgetFilter") or {}).get("projects") or [])]
        size = min(int(query.get("pageSize", "100")), st.page_size)
        start = int(query.get("pageToken") or 0)
        page = items[start:start + size]
        out = {}
        if page:
            out["budgets"] = copy.deepcopy(page)
        if start + size < len(items):
            out["nextPageToken"] = str(start + size)
        return 200, out

    def _amount_ok(self, st, acct, amount):
        spec = (amount or {}).get("specifiedAmount")
        if spec is None:
            return None, err(400, "Spend Cap must use a specified amount", "INVALID_ARGUMENT")
        cur = spec.get("currencyCode")
        if cur is not None and cur != st.accounts[acct]["currency"]:
            return None, BARE_400
        units = str(int(spec.get("units", "0")))
        nanos = int(spec.get("nanos", 0))
        if int(units) < 0 or nanos < 0:
            return None, err(400, "amount must be non-negative", "INVALID_ARGUMENT")
        out = {"currencyCode": st.accounts[acct]["currency"], "units": units}
        if nanos:
            out["nanos"] = nanos
        return {"specifiedAmount": out}, None

    def create(self, st, acct, body):
        f = copy.deepcopy(body.get("budgetFilter") or {})
        projects = [project_number(st, p) for p in f.get("projects") or []]
        for p in projects:
            if p not in st.accounts[acct]["projects"]:
                return BARE_400
        f["projects"] = ["projects/" + p for p in projects]
        amount, e = self._amount_ok(st, acct, body.get("amount"))
        if e:
            return e
        cap = "spendCap" in body
        if cap:
            if len(projects) != 1:
                return err(400, "Spend Cap must be limited to a single project", "INVALID_ARGUMENT")
            if len(f.get("services") or []) != 1:
                return err(400, "Spend Cap must be limited to a single service", "INVALID_ARGUMENT")
            if f["services"][0] not in ELIGIBLE:
                return err(400, "Service %s is not supported for spend caps" % f["services"][0], "INVALID_ARGUMENT")
            if f.get("creditTypesTreatment") != "EXCLUDE_ALL_CREDITS":
                return err(400, "Spend Cap cannot select credits", "INVALID_ARGUMENT")
            if f.get("calendarPeriod", "MONTH") != "MONTH":
                return err(400, "Spend Cap budget must have a monthly time period", "INVALID_ARGUMENT")
            rules = [(r.get("thresholdPercent"), r.get("spendBasis", "CURRENT_SPEND")) for r in body.get("thresholdRules") or []]
            if sorted(rules) != [(0.5, "CURRENT_SPEND"), (0.8, "CURRENT_SPEND"), (1.0, "CURRENT_SPEND")]:
                return err(400, "Spend Caps must have exactly three thresholds: 50%, 80%, and 100%", "INVALID_ARGUMENT")
            if not (body.get("notificationsRule") or {}).get("enableProjectLevelRecipients"):
                return err(400, "Spend Caps must have project level notifications enabled", "INVALID_ARGUMENT")
            if (body.get("spendCap") or {}).get("inputState") != "CONFIGURED":
                return BARE_400
        for other in st.budgets.values():
            of = other.get("budgetFilter") or {}
            # One budget per scope, with or without a cap.
            if of.get("projects") == f["projects"] and of.get("services") == f.get("services"):
                # Message text as observed against the real API on 2026-12-11.
                return err(400, "Overlap detected with existing cost view '%s' (ID: %s) for project %s, service %s." % (
                    other.get("displayName", ""), other["name"].rsplit("/", 1)[1], projects[0] if projects else "",
                    (f.get("services") or [""])[0]), "FAILED_PRECONDITION")
        b = {"displayName": body.get("displayName", ""), "budgetFilter": f, "amount": amount,
             "thresholdRules": body.get("thresholdRules") or [],
             "notificationsRule": body.get("notificationsRule") or {},
             "etag": uuid.uuid4().hex}
        if cap:
            b["spendCap"] = {"outputState": "CONFIGURED"}
        b["name"] = "billingAccounts/%s/budgets/%s" % (acct, uuid.uuid4())
        st.budgets[b["name"]] = b
        return 200, copy.deepcopy(b)

    def patch(self, st, name, query, body):
        mask = [m for m in (query.get("updateMask") or "").split(",") if m]
        if not mask:
            return err(400, "fake: updateMask is required", "INVALID_ARGUMENT")
        b = copy.deepcopy(st.budgets[name])
        acct = name.split("/")[1]
        capped = "spendCap" in b
        mset = set(mask)
        if capped:
            if not (mset & {"spendCap", "spendCap.inputState"}):
                # Observed against the real API on 2026-12-11: a descriptive message,
                # not the bare 400.
                return err(400, "Updating a spend cap budget requires 'spend_cap' or 'spend_cap.input_state' in the "
                           "update mask.", "INVALID_ARGUMENT")
            out = b["spendCap"].get("outputState")
            if out == "ENFORCED" and mset - {"spendCap.inputState"}:
                return err(400, "Only spend_cap.input_state can be modified while the spend cap is enforced.", "FAILED_PRECONDITION")
            if "spendCap" in mset and "spendCap" not in body:
                if out == "ENFORCED":
                    return err(400, "Cannot modify an enforced spend cap.", "FAILED_PRECONDITION")
                b.pop("spendCap")
                capped = False
        elif mset & {"spendCap", "spendCap.inputState"} and "spendCap" in body:
            return err(400, "Cannot transition a regular budget to a spend cap budget.", "FAILED_PRECONDITION")
        old_units = (int(b["amount"]["specifiedAmount"].get("units", "0")), int(b["amount"]["specifiedAmount"].get("nanos", 0)))
        for m in mask:
            if m == "displayName":
                b["displayName"] = body.get("displayName", "")
            elif m in ("amount", "amount.specifiedAmount"):
                amount, e = self._amount_ok(st, acct, body.get("amount"))
                if e:
                    return e
                b["amount"] = amount
            elif m in ("spendCap", "spendCap.inputState"):
                pass
            else:
                return err(400, "fake: unsupported mask field %s" % m, "INVALID_ARGUMENT")
        if capped and (mset & {"spendCap", "spendCap.inputState"}):
            want = (body.get("spendCap") or {}).get("inputState")
            out = b["spendCap"].get("outputState")
            new_units = (int(b["amount"]["specifiedAmount"].get("units", "0")), int(b["amount"]["specifiedAmount"].get("nanos", 0)))
            if want == "AWAITING_NEXT_PERIOD":
                if out != "ENFORCED":
                    return BARE_400
                if st.lift_mode == "reconciling":
                    b["spendCap"] = {"outputState": "ENFORCED", "reconciling": True}
                else:
                    b["spendCap"] = {"outputState": "AWAITING_NEXT_PERIOD", "reconciling": True}
            elif want == "CONFIGURED":
                if out == "AWAITING_NEXT_PERIOD" and new_units > old_units:
                    b["spendCap"] = {"outputState": "CONFIGURED"}
            else:
                return BARE_400
        b["etag"] = uuid.uuid4().hex
        st.budgets[name] = b
        return 200, copy.deepcopy(b)


class FakeServer:
    def __init__(self, token):
        self.state = State(token)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.state = self.state
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
