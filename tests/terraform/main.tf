# Test root for tests/test_terraform.py. It calls the module with a fake
# access token and the fake server. It needs no credentials.

terraform {
  required_version = ">= 1.10"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 7.10.0"
    }
  }
}

# The fake token comes from TF_VAR_fake_access_token. An ephemeral variable
# keeps it out of the saved plan.
variable "fake_access_token" {
  type      = string
  ephemeral = true
  sensitive = true
}

provider "google" {
  access_token = var.fake_access_token
}

variable "endpoint" {
  type = string
}

variable "amount" {
  type    = string
  default = "100"
}

variable "currency" {
  type    = string
  default = "USD"
}

variable "display_name" {
  type    = string
  default = "vertex cap"
}

variable "fail_if_enforced" {
  type    = bool
  default = false
}

variable "fail_if_lifted" {
  type    = bool
  default = false
}

variable "cap_state" {
  type    = string
  default = "present"
}

variable "allow_destroy" {
  type    = bool
  default = false
}

variable "report_dir" {
  type    = string
  default = null
}

module "cap" {
  source = "../../modules/spend-cap"

  billing_account  = "000000-AAAAAA-BBBBBB"
  project          = "my-project"
  service          = "vertex-ai"
  amount           = var.amount
  currency         = var.currency
  display_name     = var.display_name
  cap_state        = var.cap_state
  allow_destroy    = var.allow_destroy
  fail_if_enforced = var.fail_if_enforced
  fail_if_lifted   = var.fail_if_lifted
  report_dir       = var.report_dir

  budgets_endpoint = var.endpoint
  crm_endpoint     = var.endpoint
  billing_endpoint = var.endpoint
}

output "request" {
  value = module.cap.request
}

output "report_file" {
  value = module.cap.report_file
}
