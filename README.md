# gcp-spending-caps-workaround

Manage a Google Cloud spend cap for one project and one service, next to normal Terraform. The main use is a cap on Vertex AI.

The project is not affiliated with or endorsed by Google.

## Why a stopgap

A spend cap is the `spendCap` field of a Cloud Billing budget. When the gross estimated cost of the service passes the budget amount, Google pauses that service in the project. The pause lasts until the next month or until someone lifts the cap. Both points are documented by Google.

The google provider cannot manage this field yet. The long-term home is `google_billing_budget.spend_cap`:

- issue [hashicorp/terraform-provider-google#28575](https://github.com/hashicorp/terraform-provider-google/issues/28575)
- pull request [GoogleCloudPlatform/magic-modules#20746](https://github.com/GoogleCloudPlatform/magic-modules/pull/20746)

When the provider releases that field, move to it and remove this repository from your configuration. See [Migration](#migration-to-google_billing_budgetspend_cap).

## What is in the repository

| Path | Purpose |
|---|---|
| [`modules/spend-cap/scripts/spendcap.py`](modules/spend-cap/scripts/spendcap.py) | Command line tool. One file, Python 3.9 or later, standard library only. |
| [`modules/spend-cap`](modules/spend-cap) | Terraform module that runs the tool with the token of the google provider. |
| [`examples/vertex-ai-cap`](examples/vertex-ai-cap) | The module plus a normal alerts budget that notifies an email channel. |
| [`examples/standalone-cli`](examples/standalone-cli) | Shell commands for any pipeline: plan, apply, lift and remove. |
| [`tests`](tests) | Tests against a local fake API. They need no credentials. |

## Quick start: Terraform module

```hcl
provider "google" {}

module "vertex_ai_cap" {
  source = "git::https://github.com/pepsi133/gcp-spending-caps-workaround.git//modules/spend-cap?ref=<commit-sha>"

  billing_account = "000000-AAAAAA-BBBBBB"
  project         = "my-project"
  service         = "vertex-ai"
  amount          = "100"
  currency        = "USD"
  display_name    = "vertex-ai cap my-project"
  report_dir      = "${path.root}/spend-cap-report"
}
```

Run `terraform init` and `terraform apply`. Read the result in `spend-cap-report/`.

Pin the module by a full commit SHA. The module runs a Python script on your runner with your access token. A pinned SHA makes sure that the script is the one you reviewed.

The currency must be the currency of the billing account. The API rejects any other currency with a bare 400 error.

## Quick start: command line

```sh
export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
S=modules/spend-cap/scripts/spendcap.py
T="--project my-project --billing-account 000000-AAAAAA-BBBBBB --quota-project my-project"

python3 "$S" status $T
python3 "$S" plan   $T --amount 100 --currency USD
python3 "$S" ensure $T --amount 100 --currency USD --display-name "vertex-ai cap"
```

The default service is `vertex-ai`. [`examples/standalone-cli`](examples/standalone-cli/README.md) shows the commands for each pipeline stage.

## Alerts notify, the cap enforces

A cap budget sends email to the billing account administrators and the project owners at 50, 80 and 100 percent. Documented by Google: the alerts and recipients of a cap budget cannot be customized.

For custom alerts, such as a Pub/Sub topic or a Cloud Monitoring channel, add a normal `google_billing_budget` in plain Terraform. Give it a filter that differs from the cap budget, for example the whole project without a service filter. Documented by Google: a deduplication policy prevents more than one budget with the same scope. Observed: a second cap budget with the same project and service fails with an overlap error. Not verified: the same error for an alerts-only budget next to a cap budget with the same scope. [`examples/vertex-ai-cap`](examples/vertex-ai-cap/main.tf) shows this pattern.

## Commands

| Command | Writes | What it does |
|---|---|---|
| `status` | no | Finds the cap budget and prints its amount, currency and state. |
| `plan` | no | Compares the desired cap with the actual one. Exit 0 in sync, 2 changes pending. `--state` takes `present`, `alerts_only` or `deleted`. |
| `ensure` | yes | Creates the cap budget, or updates the amount and display name in place. It never deletes or replaces a budget. A second run sends no write. |
| `lift` | yes | Sets `spendCap.inputState` to `AWAITING_NEXT_PERIOD`. Only an `ENFORCED` cap accepts this. |
| `remove` | yes | Removes the cap and keeps the budget as an alerts-only budget. `--delete-budget` deletes the budget. Both need `--yes`. |

`ensure` warns when the amount is 0, because such a cap pauses the service at the first billed use. `--display-name` takes 1 to 60 characters without control characters, DEL, C1 controls or line and paragraph separators.

`ensure`, `lift` and `remove` take `--dry-run`. A dry run prints the method, URL, update mask and body of the write. It sends read requests only.

### Behavior by cap state

The API reports the cap state in `spendCap.outputState`.

| Cap state | `ensure`, no change needed | `ensure`, change needed | `lift` | `remove --yes` |
|---|---|---|---|---|
| no cap budget | creates it (needs `--currency`) | creates it | exit 1, `not_found` | exit 0, `absent`, no request |
| `CONFIGURED` | exit 0, no request | PATCH in place | exit 3, `not_enforced` | PATCH or DELETE |
| `ENFORCED` | exit 0 with a warning. Exit 3 with `--fail-if-enforced` | exit 3, `enforced`, no request | PATCH `AWAITING_NEXT_PERIOD` | exit 3, `enforced`, no request |
| `AWAITING_NEXT_PERIOD` | exit 0 with a warning. Exit 3, `cap_lifted`, with `--fail-if-lifted` | PATCH with `inputState` `CONFIGURED` and a warning. If the cap is still lifted afterwards: a warning, and exit 3, `cap_lifted`, with `--fail-if-lifted` | exit 0, `already_lifted`, no request | PATCH or DELETE |
| missing or `STATE_UNSPECIFIED` | exit 0 with a warning | PATCH in place with a warning | exit 3, `not_enforced` | PATCH or DELETE |

Google does not allow edits or deletion of a cap budget while the cap is enforced. The update fails with `FAILED_PRECONDITION`. The tool refuses before it sends the request.

The result line always carries the state as `output_state=`. `status`, `ensure` and `plan --state present` print a warning for every state other than `CONFIGURED`. `plan --state alerts_only` and `plan --state deleted` warn only for `ENFORCED`.

After an update of a lifted cap, the tool reads the budget back. When it is still `AWAITING_NEXT_PERIOD`, the tool warns, and `--fail-if-lifted` makes it exit 3 with `cap_lifted`. The update itself stays applied.

### How the tool finds the cap budget

The cap budget is the budget on the billing account with a `spendCap` field. Its filter must hold exactly this project number and exactly this service. The display name never identifies a budget by itself.

- The tool lists the budgets with `scope=projects/NUMBER` and reads every page.
- More than one matching cap budget is an error. The tool prints all names and changes nothing.
- A cap budget for the scope with another shape is an error with the class `unmanaged_shape`. The tool changes nothing. The managed shape has no labels, subaccounts, resource ancestors, credit types or custom period. It has `EXCLUDE_ALL_CREDITS`, a monthly period and a `specifiedAmount` with a currency. Its `notificationsRule` is exactly `enableProjectLevelRecipients` `true`, as the real API returned for cap budgets that this tool created.
- `--project-number` alone skips Cloud Resource Manager. `--project` with an id always resolves the id to a number through Cloud Resource Manager v3. With both flags, the resolved number must equal `--project-number`. A mismatch fails with `invalid_argument` before any budget request.
- Without `--billing-account`, the tool reads the billing account of the project through the Cloud Billing API.

`remove --delete-budget` with no cap budget looks for an alerts-only budget with the same project and service. Its display name must equal `--display-name`, or the default name `spend cap <service alias>` that `ensure` uses on create. This lets you delete a budget that `remove` turned into an alerts-only budget earlier. The budget must also have the shape that `remove` leaves behind: the managed filter, a `specifiedAmount` and the thresholds 0.5, 0.8 and 1.0 on `CURRENT_SPEND`. Otherwise the tool exits 1 with `unmanaged_shape` and changes nothing. When alerts-only budgets with this scope exist and none has that name, the tool exits 1 with the class `unmatched_budgets` and lists their names.

## Lifecycle

### Apply

Set `amount` and `currency` and apply. The tool creates the budget with these fixed settings, which Google requires for a cap:

- one project and one eligible service
- `creditTypesTreatment` `EXCLUDE_ALL_CREDITS` and `calendarPeriod` `MONTH`
- threshold rules at 0.5, 0.8 and 1.0 on `CURRENT_SPEND`
- `notificationsRule.enableProjectLevelRecipients` `true`
- `spendCap.inputState` `CONFIGURED`

### Change the amount

Change `amount` and apply. The tool sends a PATCH with the update mask `amount.specifiedAmount,spendCap.inputState`. The budget name stays the same. The API reference text for `Budget.spendCap` requires `spendCap` or `spendCap.inputState` in the mask of every update of a cap budget. Observed against the real API: a mask without it fails with `400 Updating a spend cap budget requires 'spend_cap' or 'spend_cap.input_state' in the update mask.`

The currency cannot change. A different `currency` from the existing budget is an input error.

### Cap hit: lift, then apply again

1. The cap reaches 100 percent. Google pauses the service and sets the state to `ENFORCED`.
2. An apply with a changed amount now fails with exit 3 and `cap is enforced; run lift, then ensure again`.
3. Run `spendcap.py lift` with the same target flags. The state becomes `AWAITING_NEXT_PERIOD`. Recovery of the service can take up to one hour.
4. Raise the amount and apply again. The update sends `inputState` `CONFIGURED`, which the API requires for a lifted cap.

Google documents that a lifted cap does not trigger again for the rest of the budget period. The exception is an edit that increases the spend cap amount. At the start of the next month, the cap returns to `CONFIGURED` without any action.

### Remove

1. Set `cap_state = "alerts_only"` and `allow_destroy = true`, then apply. The budget stays and keeps its email alerts. The cap is gone.
2. Optional: set `cap_state = "deleted"` and apply. The tool deletes the budget. It finds the alerts-only budget by its project, service and display name. With `display_name = null`, it uses the default name from the create.
3. Remove the module block.

`cap_state = "deleted"` from `present` deletes the cap budget in one step.

Documented by Google, and observed: an existing alerts-only budget cannot become a cap budget. To cap the service again after `alerts_only`, delete the alerts-only budget first. Not verified: whether a create next to that alerts-only budget fails with an overlap error or succeeds.

### What `terraform destroy` does

`terraform destroy` and removing the module block send no request to Google. The cap stays in place. Terraform documents that a destroy-time provisioner can refer only to `self`, `count.index` and `each.key`. So it cannot read the ephemeral access token, and the module cannot act at destroy. Remove the cap through `cap_state` before you remove the module.

## Exit codes and output

| Exit | Meaning |
|---|---|
| 0 | Success, or in sync. |
| 1 | Error: input, authentication, API error, or more than one matching cap budget. |
| 2 | Changes pending: `plan` found a difference, `--dry-run` found a write, or `remove` ran without `--yes`. |
| 3 | Refused because of the cap state: the cap is `ENFORCED`, the cap is lifted with `--fail-if-lifted`, or `lift` on a cap that is not `ENFORCED`. |

Human messages go to standard error. The last line on standard output is the result line:

```text
RESULT ensure updated exit=0 billing_account=000000-AAAAAA-BBBBBB project_number=123456789012 service=C7E2-9256-1C43 budget=billingAccounts/000000-AAAAAA-BBBBBB/budgets/BUDGET_ID output_state=CONFIGURED amount=110 currency=USD display_name="vertex-ai cap" changes=1 warnings=0
```

The fields are `RESULT`, the command, the result class and `key=value` pairs. A value with a space, a quote, a backslash or `=` is a JSON string. `--json` prints one JSON object instead. `--report-file PATH` also writes that JSON object to a file.

Result classes:

| Class | Commands |
|---|---|
| `present`, `absent` | `status` |
| `in_sync`, `create`, `update`, `remove_cap`, `delete`, `unmatched_budgets` (exit 1, `--state deleted`) | `plan` |
| `created`, `updated`, `in_sync`, `would_create`, `would_update`, `enforced` (exit 3), `cap_lifted` (exit 3) | `ensure` |
| `lifted`, `already_lifted`, `would_lift`, `not_enforced` (exit 3), `not_found` (exit 1) | `lift` |
| `cap_removed`, `deleted`, `absent`, `needs_yes` (exit 2, also with `--dry-run` but without `--yes`), `would_remove_cap`, `would_delete`, `enforced` (exit 3), `unmatched_budgets` (exit 1) | `remove` |
| `invalid_input`, `usage`, `ambiguous`, `unmanaged_shape`, `bad_response`, `unknown_outcome`, `report_error`, `unauthenticated`, `permission_denied`, `service_disabled`, `invalid_argument`, `failed_precondition`, `overlap`, `not_found`, `quota`, `server_error`, `network`, `redirect`, `http_error`, `interrupted`, `internal` | errors, all commands, exit 1 |

`bad_response` means that the API answered with a success status, but the answer or a later read does not show the requested result. It also covers a budget name on another billing account and a negative amount in an answer. `report_error` means that the tool failed to write `--report-file`. It replaces the class of the run, and the exit code is 1. In the `--json` output, the field `run_class` holds the class that the run had, and a write can have taken effect. `unknown_outcome` means that a write got an unclear answer and the check read failed too. A change can have taken effect. Run `status` before you try again.

A `permission_denied` result carries the `ErrorInfo` reason when the API sends one, for example `reason=IAM_PERMISSION_DENIED`.

The API answers several mistakes with a bare `400 Request contains an invalid argument` and no details. For this answer to a write, the tool prints the known causes:

- the currency is not the currency of the billing account
- the billing account does not bill the project
- a create sends `spendCap.inputState` other than `CONFIGURED`
- a lift on a cap that is not `ENFORCED`

## Services

`--service` (module input `service`) takes a billing service id such as `C7E2-9256-1C43`, the form `services/C7E2-9256-1C43`, or an alias:

| Alias | Service id | Service |
|---|---|---|
| `vertex-ai` (default) | `C7E2-9256-1C43` | Vertex AI. Google now names it Gemini Enterprise Agent Platform. |
| `gemini-api` | `AEFD-7695-64FA` | Gemini API (`generativelanguage.googleapis.com`) |
| `cloud-run` | `152E-C115-5142` | Cloud Run |
| `cloud-run-functions` | `29E7-DA93-CA13` | Cloud Run functions |

The aliases match the list of eligible services on the Google Cloud page [Spend cap budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets-spend-caps) and the public Cloud Billing service catalog.

## Authentication

The module passes the access token of the configured google provider through the ephemeral `google_client_config` resource. Every authentication method of the provider therefore works with the module. The token never reaches the state or the plan.

The command line tool looks for a token in this order:

1. `GOOGLE_OAUTH_ACCESS_TOKEN` in the environment. The google provider reads the same variable. When the variable is set, the tool uses it and never falls through. An empty value fails.
2. `--token-file PATH`, or `--token-file -` for standard input.
3. The `google-auth` package, when it is installed: `GOOGLE_CREDENTIALS` (a path or the JSON content), `GOOGLE_APPLICATION_CREDENTIALS`, application default credentials and workload identity federation. `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT` adds service account impersonation.
4. `gcloud auth print-access-token`, when `gcloud` is on `PATH`. `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT` adds `--impersonate-service-account`.

The tool rejects a token with whitespace, control or non-ASCII characters, and a token shorter than 20 characters. It never puts the token in command arguments, messages, the result or the report file. It replaces the token with `[REDACTED]` in any API message that echoes it.

### Quota project

The tool sends the `x-goog-user-project` header from `--quota-project`, or from `GOOGLE_BILLING_PROJECT` when the flag is absent. Without both, it sends no header. User credentials need the header. The Budget API (`billingbudgets.googleapis.com`) must be enabled on that project. The billing account lookup also needs the Cloud Billing API (`cloudbilling.googleapis.com`) on that project. Pass `--billing-account` to skip it.

### Network

The tool sends HTTPS requests with certificate checks. It never follows a redirect. It retries 429, 5xx and network errors with backoff, 4 attempts by default. A success status alone never counts as success. The answer must be a JSON object without an `error` field. An answer to an update, a lift or a cap removal that names another budget fails with `bad_response`. An answer that names no budget counts only when the read back confirms the write. Then the tool succeeds with a warning. Otherwise it fails with `bad_response`. A create answer that names a budget on another billing account fails with `bad_response`. After every write, the tool reads the budget back through the budget list of the project and judges the result on that read. A GET can answer 403 to a caller with project access only, so the tool uses the list. Every budget name must belong to the requested billing account.

The tool never sends a write again blind. After an answer that leaves the outcome open, it reads the budget list first. A create looks for the cap budget. An update looks for the requested values. A lift looks for `AWAITING_NEXT_PERIOD`. A cap removal looks for the budget without a cap.

A delete with a clean 2xx answer needs one list read that no longer holds the budget. A delete with any other answer needs two list reads, a few seconds apart, that both lack the budget. An empty list read does not count when the list before the delete held other budgets. This rule applies to the read after a clean 2xx answer too, and then the tool fails with `unknown_outcome`. A list that hides the target budget from the caller defeats this confirmation. The tool cannot tell that case apart from a real delete. Without that proof, the tool fails with the class of the answer and says that the outcome is unknown.

Network options and variables:

| Name | Default | Meaning |
|---|---|---|
| `--timeout` | `60` | Seconds per HTTP request, more than 0 and at most 600. |
| `--attempts` | `4` | Attempts for 429, 5xx and network errors, 1 to 10. |
| `SPENDCAP_RETRY_BASE_DELAY` | `1` | Seconds before the first retry, 0 to 60. Each retry doubles the delay. |
| `SPENDCAP_DELETE_CONFIRM_DELAY` | `5` | Seconds between the two list reads that confirm a delete with an unclear answer, 0 to 60. |

An empty or whitespace-only value means the default. Any other value must be a plain decimal number such as `0` or `2.5`. Signs, exponents and underscores fail with `invalid_input` before a request.

The endpoint flags `--budgets-endpoint`, `--crm-endpoint` and `--billing-endpoint` exist for tests. The token goes to that host. The tool accepts only the Google default, `http://127.0.0.1:PORT` or `http://localhost:PORT`. An optional path holds letters, digits, `_` and `-`.

Requests to Google hosts honor the proxy variables of the Python standard library (`https_proxy`, `all_proxy` and `no_proxy`). Requests to a loopback test endpoint never use a proxy. The runner must be trusted. A hostile `python3` on `PATH`, a proxy with a trusted CA, or a process of the same user can read the token. The module starts Python with `-I`, so `PYTHONPATH`, the user site directory and the current directory do not load code.

## Permissions

| Permission | Needed for |
|---|---|
| `billing.budgets.configureSpendCap` on the billing account, or `billing.resourcebudgets.configureSpendCap` on the project | creating, changing, lifting and removing a cap |
| `billing.budgets.*` on the billing account, or `billing.resourcebudgets.read` and `billing.resourcebudgets.write` on the project | listing, creating, updating and deleting the budget |
| `resourcemanager.projects.get` on the project | resolving a project id to a number. Not needed with `project_number`. |
| `serviceusage.services.use` on the quota project | the `x-goog-user-project` header |

Documented by Google: the predefined role Billing Account Administrator, or Billing Account Costs Manager on the billing account plus Editor on each project.

Observed against the real API: a project owner with no role on the billing account can manage a cap budget for that project. This covers list, create, update, uncap and delete. The same caller gets 403 for a budget list without `scope` and for reading the billing account. The tool therefore always lists with `scope=projects/NUMBER`.

The same caller gets 403, not 404, for a budget that does not exist. Observed against the real API on 2026-12-11: 3 of 4 DELETE requests from this caller answered 403. Each time, the budget was gone from the budget list of the project afterwards. The tool therefore checks a delete through that list. A 403 or 404 to a delete counts as success, with a warning, only when two list reads no longer hold the budget.

## Known limits and unverified behavior

Limits:

- One budget per scope: documented by Google as a deduplication policy. Observed for two cap budgets with the same project and service. Not verified for an alerts-only budget and a cap budget with the same scope.
- An alerts-only budget cannot become a cap budget: documented by Google, and observed. The tool creates a new budget instead and never converts one.
- The module runs the tool only when an input changes. A change made outside Terraform, such as an amount edited in the console, does not show in `terraform plan`. Run `spendcap.py plan` in the pipeline, or change `rerun_nonce`, to catch drift.
- `fail_if_enforced` and `fail_if_lifted` act only when the module runs the tool. To watch the cap state, run `spendcap.py status` or `spendcap.py plan` on a schedule.
- `allow_destroy = false` with `cap_state` `alerts_only` or `deleted` fails every plan, by design. Keep `allow_destroy = true` while either state is set.
- Terraform hides the output of a successful provisioner, because its environment holds an ephemeral value. Set `report_dir` to see results. On failure, Terraform prints the output in the error. Terraform names the last argument, `--service=...`, in that error line.
- An access token lives about one hour. Nothing renews it during a run.
- Documented by Google: if the project moves to another billing account, Google deletes its cap budgets on the old account. Set the new `billing_account` and apply. With `billing_account = null`, the inputs do not change, so change `rerun_nonce` to run the tool again.
- Documented by Google: reseller billing accounts are out of scope for spend caps.

Verified against the real API, with a caller that owns the project and has no role on the billing account:

- Create, a second `ensure` with no write, and an amount change in place with the same budget name.
- `plan` with exit 0 and 2, `remove` to an alerts-only budget, and delete.
- Responses hold `spendCap.outputState` (`CONFIGURED` or `ENFORCED`) and never `spendCap.inputState`. A response leaves out `units` when it is 0.
- A second cap budget with the same project and service fails with `400 FAILED_PRECONDITION`. The message starts with `Overlap detected with existing cost view`. The tool reports it as `overlap`.
- Alerts-only budgets for the whole project, without a service filter, exist next to a cap budget on one service of that project.
- `remove` with `updateMask=spendCap` and an empty body removes the cap and keeps the budget.

Not verified against the real API. The tool follows the Google documentation or takes the cautious path:

| Behavior | What the tool does |
|---|---|
| An update of a lifted cap. Google documents that a lifted cap does not trigger again in the period unless an edit increases the amount. | Sends `CONFIGURED` as the API reference requires and prints a warning. The cap can arm again or stay lifted. |
| `lift` against the real API. The request follows the Google API guide. The guide shows `AWAITING_NEXT_PERIOD` with `reconciling` `true` in the answer. | Sends it only when the state is `ENFORCED`. Accepts `AWAITING_NEXT_PERIOD`, or `ENFORCED` with `reconciling` `true`, as a lift. |
| Delete or uncap while `ENFORCED`. Google documents that both fail. | Refuses before it sends the request. |
| The error for a reseller or other ineligible billing account. | Prints the API answer as it is. |
| The `google-auth` path and workload identity federation. The tests use a stand-in for `google-auth`. | Use `GOOGLE_OAUTH_ACCESS_TOKEN` or `--token-file` when in doubt. |
| A budget list that lags behind a create whose answer was lost. | Reads the list before each retry, and again after an overlap error on a retry. |
| The cause of the 403 answers to DELETE. | Checks the budget list of the project, as described in [Permissions](#permissions). |

## Migration to `google_billing_budget.spend_cap`

Do this after a google provider release supports `spend_cap`. Check the argument names in the provider documentation of that release. The pending pull request can still change before release.

1. Find the budget name:

   ```sh
   python3 modules/spend-cap/scripts/spendcap.py status --project my-project --billing-account 000000-AAAAAA-BBBBBB --json
   ```

   The `budget.name` field has the form `billingAccounts/000000-AAAAAA-BBBBBB/budgets/BUDGET_ID`.

2. Add the resource and an import block with the same values as the cap budget:

   ```hcl
   import {
     to = google_billing_budget.vertex_ai_cap
     id = "billingAccounts/000000-AAAAAA-BBBBBB/budgets/BUDGET_ID"
   }

   resource "google_billing_budget" "vertex_ai_cap" {
     billing_account = "000000-AAAAAA-BBBBBB"
     display_name    = "vertex-ai cap my-project"

     budget_filter {
       projects               = ["projects/123456789012"]
       services               = ["services/C7E2-9256-1C43"]
       credit_types_treatment = "EXCLUDE_ALL_CREDITS"
       calendar_period        = "MONTH"
     }

     amount {
       specified_amount {
         currency_code = "USD"
         units         = "100"
       }
     }

     threshold_rules {
       threshold_percent = 0.5
       spend_basis       = "CURRENT_SPEND"
     }
     threshold_rules {
       threshold_percent = 0.8
       spend_basis       = "CURRENT_SPEND"
     }
     threshold_rules {
       threshold_percent = 1.0
       spend_basis       = "CURRENT_SPEND"
     }

     all_updates_rule {
       enable_project_level_recipients = true
     }

     spend_cap {
       input_state = "CONFIGURED"
     }
   }
   ```

3. Run `terraform plan`. It must show one import and no change to the budget. Fix the values until it does.
4. Remove the `module` block of this repository in the same change. This removes the `terraform_data` resource from the state and sends no request.
5. Run `terraform apply`.

The pending provider change does not read `spendCap.inputState` back from the API. On import it sets `input_state` to `CONFIGURED`. Import while the cap is not lifted.

## Tests

All tests run on one machine against a local fake API and need no credentials. Run them with:

```sh
tests/run_all.sh
```

See [`tests/README.md`](tests/README.md).

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
