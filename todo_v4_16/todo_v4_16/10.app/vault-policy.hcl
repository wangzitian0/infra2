# Generated from todo_v4_16/app by common.security.backends. Do not edit.

path "secret/data/todo_v4_16/{{env}}/app" {
  capabilities = ["read"]
}

path "secret/metadata/todo_v4_16/{{env}}/app" {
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
