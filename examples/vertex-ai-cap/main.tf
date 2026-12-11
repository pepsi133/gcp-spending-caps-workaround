# A spend cap on Vertex AI for one project, plus a separate alerts budget
# that notifies a Cloud Monitoring email channel. The cap enforces. The
# alerts budget notifies.

terraform {
  required_version = ">= 1.10"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 7.10.0"
    }
  }
}

# Any authentication method of the google provider works. User credentials
# need a quota project for the Budget API.
provider "google" {
  billing_project       = var.quota_project
  user_project_override = var.quota_project != null
}

variable "project" {
  description = "Project id, for example my-project."
  type        = string
}

variable "billing_account" {
  description = "Billing account that bills the project, for example 000000-AAAAAA-BBBBBB."
  type        = string
}

variable "currency" {
  description = "Currency of the billing account, for example USD."
  type        = string
}

variable "cap_amount" {
  description = "Monthly Vertex AI spend cap, as a decimal string."
  type        = string
  default     = "100"
}

variable "alert_amount" {
  description = "Monthly amount of the alerts budget for the whole project, as a whole number."
  type        = string
  default     = "80"
}

variable "alert_email" {
  description = "Email address for the alerts budget notifications."
  type        = string
}

variable "quota_project" {
  description = "Project for the x-goog-user-project header. User credentials need it. null sends none."
  type        = string
  default     = null
}

data "google_project" "this" {
  project_id = var.project
}

module "vertex_ai_cap" {
  # Outside this repository use a pinned source:
  # git::https://github.com/pepsi133/gcp-spending-caps-workaround.git//modules/spend-cap?ref=<commit-sha>
  source = "../../modules/spend-cap"

  billing_account = var.billing_account
  project         = var.project
  project_number  = data.google_project.this.number
  service         = "vertex-ai"
  amount          = var.cap_amount
  currency        = var.currency
  display_name    = "vertex-ai cap ${var.project}"
  quota_project   = var.quota_project
  report_dir      = "${path.root}/spend-cap-report"
}

resource "google_monitoring_notification_channel" "billing_email" {
  project      = var.project
  display_name = "Billing alerts"
  type         = "email"

  labels = {
    email_address = var.alert_email
  }
}

# A normal budget for custom alerts. Google documents a deduplication policy
# of one budget per scope, so do not give it the project and service filter
# of the cap budget. This one tracks every service of the project. Observed:
# budgets for the whole project exist next to a cap budget on one service.
resource "google_billing_budget" "alerts" {
  billing_account = var.billing_account
  display_name    = "alerts ${var.project}"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }

  amount {
    specified_amount {
      currency_code = var.currency
      units         = var.alert_amount
    }
  }

  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "FORECASTED_SPEND"
  }

  all_updates_rule {
    monitoring_notification_channels = [google_monitoring_notification_channel.billing_email.id]
    disable_default_iam_recipients   = true
  }
}

output "spend_cap_report_file" {
  description = "JSON result of the last spend cap run."
  value       = module.vertex_ai_cap.report_file
}
