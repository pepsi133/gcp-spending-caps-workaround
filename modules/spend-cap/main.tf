locals {
  subcommand  = var.cap_state == "present" ? "ensure" : "remove"
  report_key  = replace(coalesce(var.project, var.project_number, "project"), ":", "_")
  report_file = var.report_dir == null ? null : "${var.report_dir}/spend-cap-${local.report_key}-${replace(var.service, "/", "_")}.json"

  # The script gets every input as a separate argument, so no shell parses
  # them. The last element becomes the local-exec command, the rest the
  # interpreter. The last element is always the --service argument.
  argv = concat(
    # -I: isolated mode. Python ignores PYTHON* variables, the user site
    # directory and the current directory.
    [var.python, "-I", "${path.module}/scripts/spendcap.py", local.subcommand],
    var.project == null ? [] : ["--project", var.project],
    var.project_number == null ? [] : ["--project-number", var.project_number],
    var.billing_account == null ? [] : ["--billing-account", var.billing_account],
    var.display_name == null ? [] : ["--display-name", var.display_name],
    var.quota_project == null ? [] : ["--quota-project", var.quota_project],
    local.report_file == null ? [] : ["--report-file", local.report_file],
    var.cap_state != "present" ? [] : concat(
      ["--amount", coalesce(var.amount, "0")],
      var.currency == null ? [] : ["--currency", var.currency],
      var.fail_if_enforced ? ["--fail-if-enforced"] : [],
      var.fail_if_lifted ? ["--fail-if-lifted"] : [],
    ),
    var.cap_state == "present" ? [] : ["--yes"],
    var.cap_state == "deleted" ? ["--delete-budget"] : [],
    ["--budgets-endpoint", var.budgets_endpoint, "--crm-endpoint", var.crm_endpoint, "--billing-endpoint", var.billing_endpoint],
    ["--service=${var.service}"],
  )
}

# The access token of the configured google provider. Ephemeral values never
# reach the state or the plan.
ephemeral "google_client_config" "current" {}

resource "terraform_data" "spend_cap" {
  triggers_replace = {
    billing_account  = var.billing_account
    project          = var.project
    project_number   = var.project_number
    service          = var.service
    amount           = var.amount
    currency         = var.currency
    display_name     = var.display_name
    cap_state        = var.cap_state
    fail_if_enforced = var.fail_if_enforced
    fail_if_lifted   = var.fail_if_lifted
    rerun_nonce      = var.rerun_nonce
  }

  lifecycle {
    precondition {
      condition     = var.project != null || var.project_number != null
      error_message = "Set project, project_number or both."
    }
    precondition {
      condition     = var.cap_state != "present" || var.amount != null
      error_message = "cap_state = \"present\" needs amount."
    }
    precondition {
      condition     = var.cap_state == "present" || var.allow_destroy
      error_message = "cap_state = \"${var.cap_state}\" removes the cap or deletes the budget. Set allow_destroy = true to confirm."
    }
  }

  provisioner "local-exec" {
    interpreter = slice(local.argv, 0, length(local.argv) - 1)
    command     = local.argv[length(local.argv) - 1]

    environment = {
      GOOGLE_OAUTH_ACCESS_TOKEN = ephemeral.google_client_config.current.access_token
    }
  }
}
