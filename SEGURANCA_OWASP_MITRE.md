# Verificação de Segurança — OWASP Top 10 & MITRE ATT&CK

> Auditoria estática e estrutural executada após as melhorias de Onboarding, Status de Pedido, Lembretes de Reserva, Recorte Modular de Imagens, SKU Sequencial, Páginas de Erro sem Código HTTP e Margem de Segurança de Estoque (`-1`).

---

## 1. Matriz OWASP Top 10

| Categoria | Status | Evidência no código | Observação / Recomendação |
|---|---|---|---|
| **A01 — Broken Access Control** | **Protegido** | `app/routes/admin_rag.py` (`require_permission("operations.read")`, `operations.write`, `rag.manage`); `app/routes/website_manager.py` (`catalog.read`, `catalog.write`); `app/routes/deps.py` | RBAC verificado no backend em todas as rotas administrativas. 2FA obrigatório antes de `/admin` e step-up 2FA na área `Website`. |
| **A02 — Cryptographic Failures** | **Protegido** | Zero segredos hardcoded em `app/`; `app/routes/auth.py:50-52`, `cart.py:30-32`, `website_branding.py:109-111`, `multimodal.py:48-50`, `chat.py:79-81` (`httponly=True`, `samesite="lax"`, `secure=settings.app_env == "production"`) | Segredos TOTP/Wuzapi criptografados via `encrypt_secret` usando `SECRET_KEY` persistente do `.env`. Em produção, garanta `APP_ENV=production` e HTTPS (Caddy já em `deploy/caddy/`). |
| **A03 — Injection (SQL / XSS / Prompt)** | **Protegido** | Consultas SQLAlchemy parametrizadas; `text(f"...")` apenas em DDL estático interno de `app/database/session.py:136-204`; zero `eval`/`exec`/`pickle`/`shell=True`/`|safe` em `app/`; zero `innerHTML` com dados de usuário em `app/frontend/static/js/`; `detect_prompt_injection` e `sanitize_ai_output` em `app/agents/ai_security.py` e `app/rag/chains.py` | Conteúdo de PDFs é isolado em `<untrusted_document_context>`. |
| **A04 — Insecure Design** | **Protegido** | `app/services/operations_service.py` (update atômico condicional em `expire_overdue_reservations` e `notify_expiring_reservations` idempotente via `NotificationDispatchLog`); `app/services/catalog_admin_service.py` (geração sequencial de SKU sem colisão); margem de segurança `-1` em `app/rag/chains.py` | Limite máximo de 3 entregadores e ausência de fallback para WhatsApp da loja quando vazio (`app/services/staff_notifications.py`). |
| **A05 — Security Misconfiguration** | **Protegido** | `app/main.py:311-319` (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, CSP estrita `script-src 'self'`); `app/routes/website_manager.py:649-651` (sandbox em SVGs); `app/exceptions.py` + `app/frontend/templates/error.html` (oculta códigos HTTP em páginas HTML) | Evita fingerprinting de erros em navegações web; mantém JSON estruturado em `/api/`. |
| **A06 — Vulnerable & Outdated Components** | **Atenção (Baixo)** | `app/rag/vector_store.py:20` emite `DeprecationWarning` de `langchain-community` | Planejar migração futura do wrapper FAISS para pacote standalone quando a versão final for descontinuada. Não há CVE explorada no código auditado. |
| **A07 — Identification & Auth Failures** | **Protegido** | `app/services/totp_service.py`, `app/routes/deps.py:70,167` (`hmac.compare_digest`), 2FA obrigatório em login admin e cliente | Rate limiting ativo no `app/main.py` e cookie de sessão `HttpOnly`. |
| **A08 — Software & Data Integrity Failures** | **Protegido** | `app/core/channels/whatsapp_cloud.py:34,53` e `adapters.py:81` (`hmac.compare_digest`); `app/rag/vector_store.py:99` (validação HMAC do índice); `app/database/models/integrations.py` (`WebhookProcessedEvent`) | Evita desserialização insegura (`pickle` ausente) e duplicidade de webhooks/lembretes. |
| **A09 — Security Logging & Monitoring** | **Protegido** | `app/core/audit.py` (`record_audit_log` em expiração de reservas e troca de status de pedido); `NotificationDispatchLog`; `app/routes/admin_rag.py` (`/health-overview`); `app/logging_config.py` (`redact_sensitive_text`) | Segredos são mascarados em logs e falhas de integração ficam visíveis no selo de saúde do `/admin`. |
| **A10 — Server-Side Request Forgery (SSRF)** | **Recomendação (Médio)** | `WuzapiConfig.base_url` é configurável pelo admin autenticado para uso local (`127.0.0.1:8080`) ou VPS dedicada | Em implantações expostas na nuvem (AWS/GCP/Azure), adicione bloqueio explícito a endereços de metadados (`169.254.169.254`) caso permita admins não-confiáveis editarem URLs externas. |

---

## 2. Mapeamento MITRE ATT&CK

| Técnica MITRE | Risco Aplicável | Controle Verificado no Projeto | Status |
|---|---|---|---|
| **T1190 — Exploit Public-Facing Application** | Injeção SQL/XSS, upload malicioso ou prompt injection | SQLAlchemy parametrizado, CSP estrita (`script-src 'self'`), validação de extensão/magic-bytes de imagem/PDF (`app/services/upload_security.py`), sandbox em SVG e isolamento `<untrusted_document_context>`. | Mitigado |
| **T1078 — Valid Accounts** | Uso indevido de credenciais válidas de admin ou cliente | 2FA obrigatório via TOTP (QR Code + códigos de recuperação), step-up 2FA para alterar `Website`, `auth_version` checado via `hmac.compare_digest`. | Mitigado |
| **T1110 — Brute Force** | Tentativas repetidas de login ou código 2FA | Rate limit por IP/rota em `app/main.py` e proteção contra replay de passo TOTP (`totp_last_step`). | Mitigado |
| **T1552 — Unsecured Credentials** | Vazamento de chaves de API, senhas ou tokens | Zero chaves hardcoded em `app/`; leitura exclusiva via `.env`; `redact_sensitive_text` nos logs; páginas HTML de erro não exibem stack traces nem códigos internos. | Mitigado |
| **T1059 — Command & Scripting Interpreter** | Execução remota de código ou XSS | Zero `os.system`, `eval`, `exec` ou `subprocess(..., shell=True)` em `app/`; zero `innerHTML` interpolando entrada externa. | Mitigado |
| **T1565 — Data Manipulation** | Alteração de estoque, preço ou pedido sem rastreio | Update atômico em `Inventory`, `Order.status` validado por `CheckConstraint` e `AuditLog`, recorte de imagem preserva arquivo original se falhar, e margem `-1` impede venda/exibição acima do físico seguro. | Mitigado |
| **T1090 / T1046 — Proxy / Internal Service Probing (SSRF)** | Admin comprometido apontando `WuzapiConfig.base_url` para serviço interno/metadados | Rota restrita a admin autenticado com 2FA. Recomenda-se bloquear `169.254.169.254` em deploy cloud. | Atenção (Médio) |

---

## 3. Verificação Geral & Próximos Passos de Hardening

1. **Nenhuma vulnerabilidade crítica ou alta aberta** foi encontrada na varredura estática do diretório `app/`.
2. **Hardening recomendado para produção (VPS dedicada):**
   - Garantir `APP_ENV=production` no `.env.prod` (ativa flag `Secure` em todos os cookies).
   - Usar `deploy/docker-compose.prod.yml` com Caddy (HTTPS automático) e manter portas `5432` (PostgreSQL), `6379` (Redis) e `8080` (Wuzapi) bindadas em `127.0.0.1` / rede interna Docker.
   - Bloquear endereços de metadados de nuvem (`169.254.169.254`) em validações de URL caso o cliente hospede em cloud pública.
   - Planejar substituição futura do import depreciado `langchain_community.vectorstores.FAISS`.
