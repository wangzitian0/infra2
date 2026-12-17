# Generated from platform/openpanel by common.security.backends. Do not edit.

path "secret/data/platform/{{env}}/openpanel" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/openpanel" {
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
