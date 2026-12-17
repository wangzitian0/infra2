# Generated from platform/minio by common.security.backends. Do not edit.

path "secret/data/platform/{{env}}/minio" {
  capabilities = ["read"]
}

path "secret/metadata/platform/{{env}}/minio" {
  capabilities = ["read", "list"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}
