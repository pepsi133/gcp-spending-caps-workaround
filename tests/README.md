# Tests

All tests run on one machine and need no credentials. Run them with:

```sh
tests/run_all.sh
```

| Variable | Default | Meaning |
|---|---|---|
| `PYTHON` | `python3` | Python interpreter for the tests and the script. |
| `TF_BIN` | `terraform`, then `tofu` | Binary for the Terraform tests. |
| `SPENDCAP_TEST_WORKDIR` | system temporary directory | Scratch directory. The tests delete their files at the end. |
| `TF_PLUGIN_CACHE_DIR` | inside the scratch directory | Provider cache for `terraform init`. |

Requirements: Python 3.9 or later. The Terraform tests also need `terraform` or `tofu` and network access to the provider registry. Without a binary they are skipped and the run says so.

## Files

| File | Purpose |
|---|---|
| `run_all.sh` | Syntax check, then every test. |
| `fake_gcp.py` | Fake Budget, Cloud Resource Manager and Cloud Billing APIs on 127.0.0.1. |
| `test_spendcap.py` | Tests of the script as a separate process against the fake APIs. |
| `test_terraform.py` | `terraform fmt`, `validate` of the module and the example, and a module lifecycle against the fake APIs. |
| `terraform/main.tf` | Test root for the module lifecycle. |

## What the fake API enforces

The fake API follows the API behavior that the script depends on:

- A create needs one project billed by the account, the account currency and one eligible service. It also needs `EXCLUDE_ALL_CREDITS`, a monthly period, thresholds 0.5, 0.8 and 1.0, project-level recipients and `inputState` `CONFIGURED`. A wrong currency, an unbilled project and any other `inputState` get the bare 400 answer.
- A second budget with the same project and service fails with an overlap error, with or without a cap. The message text matches the real API. The real API was observed to refuse a second cap budget. For an alerts-only budget next to a cap budget, the fake is stricter than what was verified.
- Responses never hold `spendCap.inputState`. They hold `spendCap.outputState`.
- An update of a cap budget without `spendCap.inputState` or `spendCap` in the mask fails with the descriptive 400 message that the real API sends.
- `updateMask=spendCap` with no `spendCap` in the body removes the cap. A cap on an alerts-only budget fails, as Google documents and as observed.
- While `ENFORCED`, only `spendCap.inputState` can change, and delete fails. `AWAITING_NEXT_PERIOD` is accepted only while `ENFORCED`.
- A lifted cap arms again only when an update raises the amount and sends `CONFIGURED`.
- `lift_mode` "reconciling" keeps a lifted cap `ENFORCED` with `reconciling` `true`.
- `project_level_caller` answers 403 for a missing budget, and 403 after a DELETE that took effect, as the real API did toward a project owner.
- The budget list returns two budgets per page and honors `scope`.
- Tests can inject errors, redirects and answers that arrive after the write took effect.

## What the tests check

- Every command, its exit code and its result line.
- A second `ensure` sends no write. An amount or display name change keeps the budget name.
- More than one matching cap budget fails with all names and no write.
- `ENFORCED`: `ensure` with a change and `remove` exit 3 and send no write.
- `--dry-run` and `remove` without `--yes` send no write.
- A create with a lost answer is not sent twice. The script reads the list first.
- Create, update, lift and list treat some success answers as errors. These are an empty body, an error body, a body that is not an object, and a budget without the cap.
- A write that took effect but lost its answer: delete, lift, update and cap removal read the state and report success.
- A cap budget with another shape, or with `lastPeriodAmount`, gives `unmanaged_shape` and no write.
- `--project` with a mismatching `--project-number` fails with `invalid_argument` before any budget request.
- Lifted and unknown cap states warn. `--fail-if-lifted` exits 3.
- The delete fallback finds an alerts-only budget by the default display name, and lists other names when none matches.
- Short tokens, endpoints with a trailing line break or another loopback form, and display names with control or separator characters are rejected.
- A delete with a 403 and an empty list is not proof. A delete with an unclear answer needs two list reads. A lagging list fails.
- Update, lift and cap removal answers that look right but did not take effect fail on the read back. An answer that names another budget fails with `bad_response`. An answer that names no budget succeeds with a warning when the read back confirms the write, and fails with `bad_response` when it does not.
- An alerts-only budget or a cap budget whose `notificationsRule` is not exactly `enableProjectLevelRecipients` true is not managed. A clean delete followed by an empty list while other budgets existed fails with `unknown_outcome`.
- Also covered: budget names on another account, negative amounts from the API and a lost create with an unreadable list.
- Also covered: proxy variables with a loopback endpoint, option abbreviations, an empty token variable and bad delay values.
- Tests in `FakeRulesTest`, and `test_mask_without_input_state_message`, check the fake itself, not the script. A comment in each says so.
- Retries for 429, 5xx and network errors, and no redirect is followed.
- The token is absent from the script arguments, the output, the report file, the request bodies and the Terraform state. An API message that echoes the token is scrubbed.
- Endpoint flags accept only the Google default or a loopback address.
- Amount parsing without floats, and the input checks.
- Authentication: environment variable, token file, standard input, a fake `gcloud`, and a stand-in for the `google-auth` package.
- Terraform: the token is absent from a saved plan file and from `terraform show -json` of it.
- Terraform: create, a second apply with no request, an amount change in place and a refused change while `ENFORCED`. Also the `allow_destroy` check at plan time, `alerts_only`, and `deleted` with and without `display_name`. Also a flip of `fail_if_enforced` and `fail_if_lifted` that runs the check, and a destroy that sends no request.
