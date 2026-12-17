# Generated from platform/postgres by common.security.backends. Do not edit.

path "secret/data/platform/{{env}}/postgres" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/postgres" {
  capabilities = ["read", "list"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}
