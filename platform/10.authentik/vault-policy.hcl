# Generated from platform/authentik by common.security.backends. Do not edit.

path "secret/data/platform/{{env}}/authentik" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/authentik" {
  capabilities = ["read", "list"]
}

path "secret/data/platform/{{env}}/postgres" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/postgres" {
  capabilities = ["read", "list"]
}

path "secret/data/platform/{{env}}/redis" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/redis" {
  capabilities = ["read", "list"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}
