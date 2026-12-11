# spend-cap

Terraform module that keeps a Cloud Billing spend cap for one project and one service. It runs [`scripts/spendcap.py`](scripts/spendcap.py) in a `local-exec` provisioner. The access token comes from the configured google provider through the ephemeral `google_client_config` resource and never reaches the state.

The [repository README](../../README.md) describes the behavior, the exit codes, the permissions and the limits in full.

## Usage

```hcl
module "vertex_ai_cap" {
  source = "git::https://github.com/pepsi133/gcp-spending-caps-workaround.git//modules/spend-cap?ref=<commit-sha>"

  billing_account = "000000-AAAAAA-BBBBBB"
  project         = "my-project"
  amount          = "100"
  currency        = "USD"
  report_dir      = "${path.root}/spend-cap-report"
}
```

Pin the module by a full commit SHA. It runs a Python script on your runner with your access token.

## Requirements

| Name | Version |
|---|---|
| Terraform | >= 1.10 |
| hashicorp/google | >= 7.10.0 |
| OpenTofu (instead of Terraform) | >= 1.11. `versions.tf` cannot enforce this for OpenTofu. Not tested in this repository. |
| Runner | Python 3.9 or later as `python3`, or set `python`. Standard library only. Windows is not tested. |

The module declares no provider block. Configure the google provider in the root module.

## Inputs

| Name | Type | Default | Description |
|---|---|---|---|
| `billing_account` | `string` | `null` | Billing account id such as `000000-AAAAAA-BBBBBB`. `null` reads it from the project through the Cloud Billing API. |
| `project` | `string` | `null` | Project id. The script resolves it to a number through Cloud Resource Manager. Set `project`, `project_number` or both. |
| `project_number` | `string` | `null` | Project number. Alone, it skips the Cloud Resource Manager call. With `project` set too, both must name the same project, or the run fails with `invalid_argument`. |
| `service` | `string` | `"vertex-ai"` | Billing service id or alias: `vertex-ai`, `gemini-api`, `cloud-run`, `cloud-run-functions`. |
| `amount` | `string` | `null` | Monthly cap as a decimal string, for example `"100"` or `"12.50"`. Needed when `cap_state` is `present`. |
| `currency` | `string` | `null` | Currency of the billing account, for example `USD`. Needed to create the budget. `null` keeps the currency of an existing budget. |
| `display_name` | `string` | `null` | Budget display name, at most 60 characters. `null` keeps the existing name and uses `spend cap <service>` on create. |
| `cap_state` | `string` | `"present"` | `present`, `alerts_only` (remove the cap and keep the budget) or `deleted` (delete the budget). |
| `allow_destroy` | `bool` | `false` | Must be `true` for `alerts_only` and `deleted`. Otherwise every plan fails, by design. |
| `fail_if_enforced` | `bool` | `false` | Fail the run when no change is needed and the cap is `ENFORCED`. The check runs only when the module runs the script. |
| `fail_if_lifted` | `bool` | `false` | Fail the run when no change is needed and the cap is lifted (`AWAITING_NEXT_PERIOD`). The check runs only when the module runs the script. |
| `quota_project` | `string` | `null` | Value of the `x-goog-user-project` header. `null` uses `GOOGLE_BILLING_PROJECT` from the environment, or sends no header. User credentials need it. |
| `python` | `string` | `"python3"` | Interpreter that runs the script. |
| `rerun_nonce` | `string` | `""` | Change the value to run the script again with the same inputs. |
| `report_dir` | `string` | `null` | Directory for the JSON result file. The script creates it when it is missing. |
| `budgets_endpoint`, `crm_endpoint`, `billing_endpoint` | `string` | Google defaults | For tests only. Only the default or a loopback address `http://127.0.0.1:PORT` or `http://localhost:PORT` is accepted. |

A change to `billing_account`, `project`, `project_number`, `service`, `amount`, `currency`, `display_name`, `cap_state`, `fail_if_enforced`, `fail_if_lifted` or `rerun_nonce` runs the script again. To watch the cap state between changes, run `scripts/spendcap.py status` or `plan` on a schedule. `present` runs `ensure`. `alerts_only` runs `remove --yes`. `deleted` runs `remove --delete-budget --yes`.

## Outputs

| Name | Description |
|---|---|
| `request` | The inputs that describe the cap. This is the request, not the state of the budget. |
| `instance_id` | `terraform_data` id. A new id means that the script ran again. |
| `report_file` | Path of the JSON result file, or `null`. |

## Destroy

`terraform destroy` and removing the module block send no request. The cap stays in place. Set `cap_state` and apply before you remove the module.
