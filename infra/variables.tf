variable "subscription_id" {
  type = string
}

variable "prefix" {
  description = "Short, lowercase, unique-ish name, e.g. pipeline-jl. Used in every resource name."
  type        = string
  default     = "pipeline-jl"
}

variable "location" {
  type    = string
  default = "uksouth"
}

variable "owner" {
  type    = string
  default = "justin"
}

variable "image_tag" {
  description = "Image tag to start with. CI/CD updates it after that."
  type        = string
  default     = "latest"
}
