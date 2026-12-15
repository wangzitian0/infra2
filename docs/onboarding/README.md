# Infra 文档首页

> **Scope**: the home page of the docs site and the reading path for a new App author. Site build: `docs/mkdocs.yml`.

## 你是谁？

- **应用开发者**：read the pages below in order.
- **基础设施维护者**：start at the [docs index](../README.md) and the [SSOT index](../ssot/README.md).

## 🚀 开发者接入路径 (Onboarding)

按顺序完成以下场景：

1. **[5 分钟快速开始](./01.quick-start.md)** - 了解平台能力与基本流程
2. **[部署第一个应用](./02.first-app.md)** - 端到端发布流程
3. **[使用数据库](./03.database.md)** - PostgreSQL/Redis 接入
4. **[管理密钥](./04.secrets.md)** - secrets in 1Password and Vault
5. **[接入 SSO](./05.sso.md)** - Authentik OIDC
6. **[监控和分析](./06.observability.md)** - SigNoz/OTel 接入与告警（含 [SigNoz 部署指南](./signoz.md)）
7. **[新增服务 SOP](./07.new-service-sop.md)** - 新服务上线检查清单

## ✍️ 文档维护

- Templates: [docs/ssot/template.md](../ssot/template.md) for an SSOT topic, [docs/README_template.md](../README_template.md) for a directory README.
