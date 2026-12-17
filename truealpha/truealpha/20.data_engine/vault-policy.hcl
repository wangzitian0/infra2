# Generated from truealpha/data_engine by common.security.backends. Do not edit.

path "secret/data/truealpha/{{env}}/data_engine" {
  capabilities = ["read"]
}

path "secret/metadata/truealpha/{{env}}/data_engine" {
  capabilities = ["read", "list"]
}

path "secret/data/truealpha/{{env}}/postgres" {
  capabilities = ["read"]
}

path "secret/metadata/truealpha/{{env}}/postgres" {
  capabilities = ["read", "list"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}
