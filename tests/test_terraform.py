"""Terraform-level tests for modules/spend-cap and the examples.

They run only when a terraform or tofu binary is on PATH (or TF_BIN names
one). terraform init needs network access to the provider registry. Plan and
apply run against the fake server with a fake token, and an unreachable proxy
blocks every other outbound request.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from fake_gcp import FakeServer  # noqa: E402
from test_spendcap import TOKEN, workdir  # noqa: E402


def find_tf():
    for name in [os.environ.get("TF_BIN", ""), "terraform", "tofu"]:
        if name and shutil.which(name):
            return shutil.which(name)
    return None


TF = find_tf()


@unittest.skipIf(TF is None, "no terraform or tofu binary on PATH")
class TerraformTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = workdir()
        tree = os.path.join(cls.work, "tree")
        os.makedirs(tree)
        for d in ("modules", "examples", "tests"):
            shutil.copytree(os.path.join(ROOT, d), os.path.join(tree, d),
                            ignore=shutil.ignore_patterns(".terraform", "*.tfstate*", "__pycache__", "*.tfvars"))
        cls.tree = tree
        cls.home = os.path.join(cls.work, "home")
        os.makedirs(cls.home)
        cache = os.environ.get("TF_PLUGIN_CACHE_DIR") or os.path.join(cls.work, "plugin-cache")
        os.makedirs(cache, exist_ok=True)
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("GOOGLE_", "CLOUDSDK_", "TF_", "HTTP", "http", "ALL_PROXY", "all_proxy"))}
        base.update({"HOME": cls.home, "TF_PLUGIN_CACHE_DIR": cache, "CHECKPOINT_DISABLE": "1",
                     "TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "SPENDCAP_RETRY_BASE_DELAY": "0",
                     "SPENDCAP_DELETE_CONFIRM_DELAY": "0"})
        cls.base_env = base
        cls.fake = FakeServer(TOKEN).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()
        shutil.rmtree(cls.work, ignore_errors=True)

    def tf(self, rel, *args, offline=True, extra=None, check=True):
        env = dict(self.base_env)
        if offline:
            env.update({"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
                        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                        "TF_VAR_fake_access_token": TOKEN, "TF_VAR_endpoint": self.fake.url})
        env.update(extra or {})
        p = subprocess.run([TF] + list(args) + ["-no-color"], cwd=os.path.join(self.tree, rel), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=600)
        self.assertNotIn(TOKEN, p.stdout)
        if check:
            self.assertEqual(p.returncode, 0, p.stdout[-4000:])
        return p

    def test_examples_validate(self):
        for rel in ("modules/spend-cap", "examples/vertex-ai-cap"):
            self.tf(rel, "init", "-backend=false", offline=False)
            self.tf(rel, "validate", offline=False)

    def test_fmt(self):
        self.tf(".", "fmt", "-check", "-recursive", "-diff", offline=False)

    def test_module_lifecycle(self):
        st = self.fake.state
        st.reset()
        rel = "tests/terraform"
        self.tf(rel, "init", "-input=false", offline=False)
        report_dir = os.path.join(self.work, "report")

        # Create.
        self.tf(rel, "apply", "-auto-approve", "-var", "report_dir=" + report_dir)
        caps = [b for b in st.budgets.values() if "spendCap" in b]
        self.assertEqual(len(caps), 1)
        name = caps[0]["name"]
        self.assertEqual(caps[0]["displayName"], "vertex cap")
        report = os.path.join(report_dir, "spend-cap-my-project-vertex-ai.json")
        with open(report) as f:
            r = json.load(f)
        self.assertEqual(r["class"], "created")
        for r_ in st.requests:
            self.assertEqual(r_["auth"], "Bearer " + TOKEN)

        # A second apply sends nothing.
        n = len(st.requests)
        p = self.tf(rel, "apply", "-auto-approve", "-var", "report_dir=" + report_dir)
        self.assertIn("0 added, 0 changed, 0 destroyed", p.stdout)
        self.assertEqual(len(st.requests), n)

        # Amount change: in place, same budget.
        self.tf(rel, "apply", "-auto-approve", "-var", "amount=150.5", "-var", "report_dir=" + report_dir)
        self.assertEqual(list(st.budgets), [name])
        self.assertEqual(st.budgets[name]["amount"]["specifiedAmount"], {"currencyCode": "USD", "units": "150", "nanos": 500000000})

        # Enforced: a change fails the apply and sends no write.
        st.set_cap_state(name, "ENFORCED")
        w = len(st.writes())
        p = self.tf(rel, "apply", "-auto-approve", "-var", "amount=200", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len(st.writes()), w)
        st.set_cap_state(name, "CONFIGURED")

        # Destructive states need allow_destroy, checked at plan time.
        p = self.tf(rel, "plan", "-var", "cap_state=alerts_only", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("allow_destroy", p.stdout)

        self.tf(rel, "apply", "-auto-approve", "-var", "amount=200", "-var", "cap_state=alerts_only",
                "-var", "allow_destroy=true")
        self.assertIn(name, st.budgets)
        self.assertNotIn("spendCap", st.budgets[name])

        # alerts_only to deleted with the display name given.
        self.tf(rel, "apply", "-auto-approve", "-var", "amount=200", "-var", "cap_state=deleted",
                "-var", "allow_destroy=true")
        self.assertEqual(st.budgets, {})

        # alerts_only to deleted with display_name null: the default name finds it.
        nullvars = os.path.join(self.work, "null.tfvars.json")
        with open(nullvars, "w") as f:
            json.dump({"display_name": None}, f)
        nul = ["-var-file", nullvars]
        p = self.tf(rel, "apply", "-auto-approve", *nul)
        self.assertEqual(len(st.budgets), 1, p.stdout[-3000:])
        self.assertEqual(list(st.budgets.values())[0]["displayName"], "spend cap vertex-ai")
        self.tf(rel, "apply", "-auto-approve", "-var", "cap_state=alerts_only", "-var", "allow_destroy=true", *nul)
        self.assertEqual(len([b for b in st.budgets.values() if "spendCap" not in b]), 1)
        self.tf(rel, "apply", "-auto-approve", "-var", "cap_state=deleted", "-var", "allow_destroy=true", *nul)
        self.assertEqual(st.budgets, {})

        # fail_if_enforced and fail_if_lifted are triggers: flipping one runs the check.
        self.tf(rel, "apply", "-auto-approve")
        cap = [b for b in st.budgets.values() if "spendCap" in b][0]["name"]
        st.set_cap_state(cap, "ENFORCED")
        p = self.tf(rel, "apply", "-auto-approve", "-var", "fail_if_enforced=true", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("RESULT ensure enforced", p.stdout.replace("\n", " "))
        st.set_cap_state(cap, "AWAITING_NEXT_PERIOD")
        p = self.tf(rel, "apply", "-auto-approve", "-var", "fail_if_lifted=true", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cap_lifted", p.stdout)
        st.set_cap_state(cap, "CONFIGURED")
        self.tf(rel, "apply", "-auto-approve")

        # Destroy sends no request and leaves the cap.
        self.assertEqual(len(st.budgets), 1)
        n = len(st.requests)
        self.tf(rel, "destroy", "-auto-approve")
        self.assertEqual(len(st.requests), n)
        self.assertEqual(len(st.budgets), 1)

        # A saved plan and its JSON form must not hold the token.
        self.tf(rel, "plan", "-var", "amount=321", "-out", "saved.tfplan")
        shown = self.tf(rel, "show", "-json", "saved.tfplan")
        self.assertIn("321", shown.stdout)
        with open(os.path.join(self.tree, rel, "saved.tfplan"), "rb") as f:
            self.assertNotIn(TOKEN.encode(), f.read())
        import zipfile
        with zipfile.ZipFile(os.path.join(self.tree, rel, "saved.tfplan")) as z:
            for n in z.namelist():
                self.assertNotIn(TOKEN.encode(), z.read(n), n)

        for path in ("terraform.tfstate", "terraform.tfstate.backup"):
            full = os.path.join(self.tree, rel, path)
            if os.path.exists(full):
                with open(full) as f:
                    self.assertNotIn(TOKEN, f.read())


if __name__ == "__main__":
    unittest.main()
