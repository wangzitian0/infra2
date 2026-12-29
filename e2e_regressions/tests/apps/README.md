# Application Layer Tests

验证 L4 应用的健康状态、API 可用性及 SSO 集成。

## 📚 SSOT References

本测试套件关联以下 SSOT：
- [**SSO SSOT**](../../../docs/ssot/platform.sso.md)
- [**Vault Integration**](../../../docs/ssot/db.vault-integration.md)

## 测试矩阵

| 应用 | 测试 | 验证内容 |
|------|------|----------|
| **Portal** | `test_portal_sso` | Portal 登录重定向 |
| **Core** | `tests/smoke/test_smoke.py` (`test_deployment_complete_smoke`) | 6 个核心端点严格 TLS（`verify=True`）状态码验证 |

## 运行测试

```bash
uv run pytest tests/apps/ -v
```
