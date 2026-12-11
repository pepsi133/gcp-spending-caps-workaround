terraform {
  # Ephemeral resources and ephemeral values in provisioners need Terraform 1.10.
  required_version = ">= 1.10"

  required_providers {
    google = {
      source = "hashicorp/google"
      # The ephemeral google_client_config resource needs 7.10.0 or later.
      version = ">= 7.10.0"
    }
  }
}
