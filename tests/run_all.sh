#!/usr/bin/env bash
# One command for every check. Needs no credentials.
#
# The Terraform tests run only when a terraform or tofu binary is on PATH.
# Their terraform init needs network access to the provider registry.
#
# Environment:
#   PYTHON                 Python interpreter (default: python3)
#   TF_BIN                 terraform or tofu binary (default: terraform, then tofu)
#   SPENDCAP_TEST_WORKDIR  scratch directory (default: the system temporary directory)
#   TF_PLUGIN_CACHE_DIR    provider cache for terraform init (default: inside the scratch directory)
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
PY=${PYTHON:-python3}
export PYTHONDONTWRITEBYTECODE=1

cd "$ROOT"
"$PY" --version

# Syntax check of every Python file without writing byte code.
"$PY" -c 'import sys
for f in sys.argv[1:]:
    with open(f, encoding="utf-8") as h:
        compile(h.read(), f, "exec")
print("syntax ok:", len(sys.argv) - 1, "files")' modules/spend-cap/scripts/spendcap.py tests/*.py

if [ ! -x modules/spend-cap/scripts/spendcap.py ]; then
  echo "FAIL modules/spend-cap/scripts/spendcap.py is not executable"
  exit 1
fi

"$PY" -m unittest discover -s tests -p 'test_*.py' -v
