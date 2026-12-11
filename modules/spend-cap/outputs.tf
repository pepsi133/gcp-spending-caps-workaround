output "request" {
  description = "The cap that the module was asked to apply. This describes the request, not the state of the budget. Read the report file for the result."
  value = {
    billing_account = var.billing_account
    project         = var.project
    project_number  = var.project_number
    service         = var.service
    amount          = var.amount
    currency        = var.currency
    display_name    = var.display_name
    cap_state       = var.cap_state
  }
}

output "instance_id" {
  description = "terraform_data id. A new id means that the script ran again."
  value       = terraform_data.spend_cap.id
}

output "report_file" {
  description = "Path of the JSON result file, or null when report_dir is null."
  value       = local.report_file
}
