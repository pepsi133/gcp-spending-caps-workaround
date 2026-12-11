variable "billing_account" {
  description = "Billing account id such as 000000-AAAAAA-BBBBBB. null reads it from the project through the Cloud Billing API."
  type        = string
  default     = null

  validation {
    condition     = var.billing_account == null || can(regex("^(billingAccounts/)?[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$", coalesce(var.billing_account, "x")))
    error_message = "The billing_account must look like 000000-AAAAAA-BBBBBB, with upper case letters."
  }
}

variable "project" {
  description = "Project id. The script always resolves it to a number through Cloud Resource Manager. With project_number set too, the two must name the same project, or the run fails."
  type        = string
  default     = null

  validation {
    condition     = var.project == null || can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$", coalesce(var.project, "x")))
    error_message = "The project must be a project id such as my-project."
  }
}

variable "project_number" {
  description = "Project number. Set it without project to skip the Cloud Resource Manager call. With project set too, the script checks that both name the same project."
  type        = string
  default     = null

  validation {
    condition     = var.project_number == null || can(regex("^[1-9][0-9]{0,19}$", coalesce(var.project_number, "x")))
    error_message = "The project_number must be a project number such as 123456789012."
  }
}

variable "service" {
  description = "Billing service id such as C7E2-9256-1C43, or an alias: vertex-ai, gemini-api, cloud-run, cloud-run-functions."
  type        = string
  default     = "vertex-ai"
  nullable    = false

  validation {
    condition     = contains(["vertex-ai", "gemini-api", "cloud-run", "cloud-run-functions"], var.service) || can(regex("^(services/)?[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$", var.service))
    error_message = "The service must be a billing service id such as C7E2-9256-1C43 or services/C7E2-9256-1C43, or one of vertex-ai, gemini-api, cloud-run, cloud-run-functions."
  }
}

variable "amount" {
  description = "Cap amount per month as a decimal string, for example \"100\" or \"12.50\". Needed when cap_state is present."
  type        = string
  default     = null

  validation {
    condition     = var.amount == null || can(regex("^[0-9]+(\\.[0-9]{1,9})?$", coalesce(var.amount, "x")))
    error_message = "The amount must be a non-negative decimal string with at most 9 fractional digits, for example \"100\" or \"12.50\"."
  }
}

variable "currency" {
  description = "Currency of the billing account, for example USD. Needed to create the cap budget. null keeps the currency of an existing cap budget."
  type        = string
  default     = null

  validation {
    condition     = var.currency == null || can(regex("^[A-Z]{3}$", coalesce(var.currency, "x")))
    error_message = "The currency must be a three-letter ISO 4217 code in upper case, for example USD."
  }
}

variable "display_name" {
  description = "Display name of the budget, at most 60 characters. null keeps the name of an existing budget and uses \"spend cap <service>\" on create."
  type        = string
  default     = null

  validation {
    condition     = var.display_name == null || try(trimspace(var.display_name) != "" && length(var.display_name) <= 60 && !can(regex("[\\x00-\\x1f\\x7f-\\x9f\\x{2028}\\x{2029}]", var.display_name)), false)
    error_message = "The display_name must hold 1 to 60 characters on one line, not only spaces, without control characters, DEL or line and paragraph separators. The script applies the same rule."
  }
}

variable "cap_state" {
  description = "present keeps a cap. alerts_only removes the cap and keeps the budget. deleted deletes the budget. The last two need allow_destroy = true."
  type        = string
  default     = "present"
  nullable    = false

  validation {
    condition     = contains(["present", "alerts_only", "deleted"], var.cap_state)
    error_message = "The cap_state must be present, alerts_only or deleted."
  }
}

variable "allow_destroy" {
  description = "Must be true when cap_state is alerts_only or deleted. With false, every plan fails while cap_state is alerts_only or deleted, by design."
  type        = bool
  default     = false
  nullable    = false
}

variable "fail_if_enforced" {
  description = "Fail the run when no change is needed and the cap is ENFORCED. The check runs only when the module runs the script, that is when an input changes."
  type        = bool
  default     = false
  nullable    = false
}

variable "fail_if_lifted" {
  description = "Fail the run when no change is needed and the cap is lifted (AWAITING_NEXT_PERIOD). The check runs only when the module runs the script, that is when an input changes."
  type        = bool
  default     = false
  nullable    = false
}

variable "quota_project" {
  description = "Project for the x-goog-user-project header. User credentials need it. null sends GOOGLE_BILLING_PROJECT from the environment, or no header."
  type        = string
  default     = null

  validation {
    condition     = var.quota_project == null || can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$", coalesce(var.quota_project, "x")))
    error_message = "The quota_project must be null or a valid project id."
  }
}

variable "python" {
  description = "Python 3.9 or later interpreter that runs the script. A bare name is looked up in PATH."
  type        = string
  default     = "python3"
  nullable    = false

  validation {
    condition     = length(var.python) > 0 && !can(regex("[\\x00-\\x1f]", var.python))
    error_message = "The python must be a non-empty command name or path on one line."
  }
}

variable "rerun_nonce" {
  description = "Change this value to run the script again with the same inputs."
  type        = string
  default     = ""
  nullable    = false
}

variable "report_dir" {
  description = "Directory for the JSON result file. Relative paths start at the Terraform working directory. null writes no file."
  type        = string
  default     = null

  validation {
    condition     = var.report_dir == null || try(length(var.report_dir) > 0 && !strcontains(var.report_dir, "\n") && !strcontains(var.report_dir, "\r"), false)
    error_message = "The report_dir must be null or a non-empty path on one line."
  }
}

variable "budgets_endpoint" {
  description = "For tests only. The access token goes to this host, so only the Google default or a loopback address is accepted."
  type        = string
  default     = "https://billingbudgets.googleapis.com"
  nullable    = false

  validation {
    condition     = var.budgets_endpoint == "https://billingbudgets.googleapis.com" || can(regex("^http://(127\\.0\\.0\\.1|localhost):[0-9]{1,5}(/[A-Za-z0-9_-]+)*$", var.budgets_endpoint))
    error_message = "The budgets_endpoint must be https://billingbudgets.googleapis.com or a loopback test endpoint such as http://127.0.0.1:PORT. The access token goes to this host."
  }
}

variable "crm_endpoint" {
  description = "For tests only. The access token goes to this host, so only the Google default or a loopback address is accepted."
  type        = string
  default     = "https://cloudresourcemanager.googleapis.com"
  nullable    = false

  validation {
    condition     = var.crm_endpoint == "https://cloudresourcemanager.googleapis.com" || can(regex("^http://(127\\.0\\.0\\.1|localhost):[0-9]{1,5}(/[A-Za-z0-9_-]+)*$", var.crm_endpoint))
    error_message = "The crm_endpoint must be https://cloudresourcemanager.googleapis.com or a loopback test endpoint such as http://127.0.0.1:PORT. The access token goes to this host."
  }
}

variable "billing_endpoint" {
  description = "For tests only. The access token goes to this host, so only the Google default or a loopback address is accepted."
  type        = string
  default     = "https://cloudbilling.googleapis.com"
  nullable    = false

  validation {
    condition     = var.billing_endpoint == "https://cloudbilling.googleapis.com" || can(regex("^http://(127\\.0\\.0\\.1|localhost):[0-9]{1,5}(/[A-Za-z0-9_-]+)*$", var.billing_endpoint))
    error_message = "The billing_endpoint must be https://cloudbilling.googleapis.com or a loopback test endpoint such as http://127.0.0.1:PORT. The access token goes to this host."
  }
}
