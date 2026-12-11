# standalone-cli

Shell commands that keep a spend cap from any pipeline. They need Python 3.9 or later and nothing else.

## Setup

Copy `modules/spend-cap/scripts/spendcap.py` from a pinned commit, or check out this repository at a pinned commit.

```sh
S=modules/spend-cap/scripts/spendcap.py
T="--project my-project --billing-account 000000-AAAAAA-BBBBBB --service vertex-ai --quota-project my-project"
CAP="--amount 100 --currency USD --display-name vertex-ai-cap"
```

Give the job a token through `GOOGLE_OAUTH_ACCESS_TOKEN`. Any of these works:

```sh
export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
# or: python3 "$S" status $T --token-file /path/to/token
# or: the google-auth package with GOOGLE_APPLICATION_CREDENTIALS
```

Do not run the job with shell tracing (`set -x`). Tracing prints the token.

## Plan stage

```sh
set +e
python3 "$S" plan $T $CAP --report-file plan.json
rc=$?
set -e
case $rc in
  0) echo "spend cap in sync" ;;
  2) echo "spend cap changes pending" ;;
  *) exit "$rc" ;;
esac
```

Exit 0 means in sync. Exit 2 means changes pending. Exit 1 means an error.

## Apply stage

```sh
python3 "$S" ensure $T $CAP --report-file ensure.json
```

A second run sends no write. Add `--fail-if-enforced` to fail the job while the cap is `ENFORCED`. Add `--fail-if-lifted` to fail it while the cap is lifted. For monitoring, run `status` on a schedule. Add `--dry-run` to print the write request and send nothing.

## Lift an enforced cap

```sh
python3 "$S" status $T
python3 "$S" lift $T
```

`lift` exits 3 with `not_enforced` when the cap is `CONFIGURED`. It exits 1 with `not_found` when no cap budget exists. It exits 0 with `already_lifted` when the cap is already lifted. After the lift, raise the amount and run `ensure` again.

## Remove

```sh
# Keep the budget for its alerts and remove the cap.
python3 "$S" remove $T --yes

# Or delete the budget.
python3 "$S" remove $T --delete-budget --yes

# Delete an alerts-only budget that an earlier remove left behind.
python3 "$S" remove $T --delete-budget --display-name vertex-ai-cap --yes
```

Without `--yes`, `remove` prints the request, sends nothing and exits 2.
