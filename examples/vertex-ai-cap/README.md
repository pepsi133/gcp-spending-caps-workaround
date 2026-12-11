# vertex-ai-cap

A spend cap on Vertex AI for one project, plus a normal alerts budget for the same project.

- The module `spend-cap` keeps the cap. Google pauses Vertex AI in the project when the monthly cost passes `cap_amount`. Google sends the cap emails to billing account administrators and project owners (documented by Google).
- `google_billing_budget.alerts` is a normal budget in plain Terraform. It sends alerts to a Cloud Monitoring email channel. It tracks every service of the project, so its filter differs from the cap budget. Google documents a deduplication policy of one budget per scope. Whether an alerts budget with exactly the cap scope is refused is not verified.

## Run

```sh
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars.
terraform init
terraform apply
cat spend-cap-report/*.json
```

The caller needs the permissions in the [repository README](../../README.md#permissions), plus the rights to create a notification channel in the project. With user credentials, set `quota_project` to a project with the Budget API and the Cloud Monitoring API enabled.

Observed against the real API: alerts budgets for the whole project exist next to a cap budget on one service of that project.
