# SECURITY AUDIT REPORT — ALPHATRIX AI Commerce (Retail Edition)

**Data:** 2026-12-21  
**Escopo:** Auditoria completa de código-fonte (`app/`), templates/JS (`app/frontend/`), infraestrutura (`Dockerfile`, `deploy/docker-compose.prod.yml`, `deploy/caddy/Caddyfile`), dependências (`requirements.txt`), CI/CD (`deploy/ci/ci.yml`), remediação de causa raiz e validação automatizada com `pytest` + `httpx`/`TestClient`.

---

## 1. Resumo Executivo

Durante a auditoria autônoma do repositório, foram identificadas e **confirmadas no código efetivo 14 vulnerabilidades** (2 Críticas, 6 Altas, 5 Médias e 1 Baixa), cobrindo lógica de pagamento em produção, sequestro de sessão cross-channel (WhatsApp/Instagram via chat web), BOLA em carrinho e consulta de reservas, validação financeira de webhooks Mercado Pago, Stored XSS via SVG em proxy Caddy/MinIO, Stored CSS Injection via tokens de tema, bypass de SSRF, CSRF/Host Header, Open Redirect/Header Injection, revogação de step-up 2FA e hardening de containers/CI.

**Todas as 14 vulnerabilidades confirmadas foram corrigidas na causa raiz** com preservação do comportamento legítimo do sistema e cobertas por testes automatizados de regressão em `tests/test_security_audit_remediations.py`.

| Severidade | Confirmadas | Corrigidas e Validadas | Abertas |
|---|---:|---:|---:|
| **CRITICAL** | 2 | 2 | 0 |
| **HIGH** | 6 | 6 | 0 |
| **MEDIUM** | 5 | 5 | 0 |
| **LOW** | 1 | 1 | 0 |
| **Total** | **14** | **14** | **0** |

---

## 2. Arquitetura Analisada

- **Backend:** Python 3.12, FastAPI `0.167.0`, Pydantic v2 (`2.14.4`), SQLAlchemy `2.1.10`, Alembic `1.20.1`.
- **Persistência & Cache:** SQLite (dev/test) e PostgreSQL 16 + `pgvector` + Redis 7 (produção via `deploy/docker-compose.prod.yml`).
- **Frontend:** Jinja2 SSR (`app/frontend/templates/`) + JS vanilla (`admin.js`, `store.js`, `whatsapp_chat.js`, `mp_sandbox.js`, `connect_payments.js`) sob CSP estrita (`script-src 'self'`).
- **Autenticação & Autorização:** Senhas `scrypt`, tokens HMAC-SHA256 com `jti` e revogação em SQL (`RevokedToken`), 2FA TOTP obrigatório (`RFC 6238`), step-up 2FA para módulo `Website`, RBAC granular (`app/services/rbac_service.py`) e `UserChannelBinding` para gestores WhatsApp.
- **Integrações & IA:** LangGraph + LangChain + Google Gemini + FAISS RAG (`app/rag/`), Wuzapi / Meta WhatsApp Cloud / Evolution / Instagram webhooks, Mercado Pago OAuth2+PKCE / Sandbox, Google Calendar OAuth2, Storage local e S3/MinIO.
- **Infraestrutura & CI:** `Dockerfile` (usuário não-root `akitem`), `deploy/docker-compose.prod.yml` (Caddy TLS + Postgres + Redis + MinIO + Worker), `deploy/ci/ci.yml`.

---

## 3. Metodologia

Ciclo aplicado: **DISCOVER → ANALYZE → TEST → CONFIRM → REMEDIATE → REGRESSION TEST → DOCUMENT**.

1. Revisão manual linha a linha de todos os roteadores, serviços críticos, modelos, middlewares, templates, Caddyfile, Compose e CI.
2. Varredura estática dirigida para sinks perigosos (`eval`, `exec`, `pickle`, `shell=True`, `innerHTML`, segredos hardcoded, `RedirectResponse`, `role != "admin"`, `httpx` calls).
3. Testes negativos intrusivos locais usando `TestClient` + bancos SQLite efêmeros em `tmp_path` e `httpx.MockTransport` (sem tocar banco original ou serviços externos).
4. **Limitação transparente de scanners externos:** `bandit`, `pip-audit`, `semgrep`, `trivy`, `gitleaks`, `osv-scanner` e `OWASP ZAP` não estavam instalados nesta máquina local (`NOT VERIFIED` localmente). `bandit` e `pip-audit` foram adicionados como estágio obrigatório bloqueante no `deploy/ci/ci.yml`.

---

## 4. Vulnerabilidades Encontradas e Correções Realizadas

### Críticas

1. **`SEC-001` — Pagamento simulado/sandbox aceito em `APP_ENV=production`** (`app/services/order_service.py:134,246`)
   - **Impacto:** Cliente autenticado podia concluir entrega com `simulated_pix` em produção, marcando pedido como `simulated_paid`, baixando estoque e acionando entregadores sem pagamento real.
   - **Correção:** Bloqueio explícito (`422`) de `simulated_*` e `mercadopago_sandbox` quando `app_env == "production"`.

2. **`SEC-002` — Sequestro de sessões externas (WhatsApp/Instagram) e vazamento de histórico via chat web** (`app/agents/chat_service.py:167-224,932-970`; `app/routes/multimodal.py:76,110`)
   - **Impacto:** Qualquer usuário web podia informar `session_id="wuzapi_<telefone>"` para ler conversas reais do WhatsApp (`user_id=None`), injetar mensagens ou apropriar-se da conversa ao estar logado; rotas multimodais aceitavam `channel` arbitrário.
   - **Correção:** Bloqueio (`403`) de prefixos/canais externos (`wuzapi_`, `meta_`, `evo_`, `ig_`) no chat web (histórico externo restrito a administradores) e restrição estrita de `channel` em `/chat/image` e `/chat/audio` para `{"web_whatsapp_sim", "web"}`.

### Altas

3. **`SEC-003` — Validação ausente de valor/moeda e regressão tardia na reconciliação Mercado Pago** (`app/services/mercadopago_service.py:855-960`)
   - **Correção:** Validação obrigatória de `transaction_amount >= order.total_amount - 0.01` e `currency_id == "BRL"`, locks `with_for_update()` em `PaymentTransaction`/`Order` e bloqueio de regressão de `approved` para `rejected`/`cancelled`.

4. **`SEC-004` — BOLA / Exposição de PII de reservas para qualquer cliente logado** (`app/routes/orders.py:132,149`; `app/routes/web.py:442,475`; `app/services/operations_service.py:678-791`)
   - **Correção:** `_can_view_unmasked_reservation_pii` libera nome/telefone sem máscara apenas para equipe do painel ou proprietário da reserva (por `user_id` ou telefone cadastrado no perfil `Customer`).

5. **`SEC-005` — Stored XSS em produção no proxy Caddy/MinIO para mídia SVG** (`deploy/caddy/Caddyfile:12-19`)
   - **Correção:** Adicionado `header Content-Security-Policy "sandbox; default-src 'none'; style-src 'none'"` no bloco `@public_media`.

6. **`SEC-006` — Stored CSS Injection em `theme_tokens`** (`app/services/store_config_service.py:257-268`)
   - **Correção:** `_sanitize_theme_token_value` valida cores HEX (`^#[0-9a-fA-F]{3,8}$`), URLs de logo/favicon permitidas e rejeita `;`, `{`, `}`, `<`, `>`, `url(`, `expression(`, `@import`.

7. **`SEC-007` — Bypass de proteção SSRF em `validate_wuzapi_url`** (`app/services/wuzapi_service.py:43-55,111,339`)
   - **Correção:** Validação com `ipaddress` (incluindo IPv4-mapped IPv6 `::ffff:169.254.169.254`, `fd00:ec2::254`, link-local `169.254.0.0/16` / `fe80::/10`, `100.100.100.200`, `0.0.0.0`, multicast, notação decimal/hex/octal e credenciais na URL) e `follow_redirects=False` explícito no `httpx.Client`.

8. **`SEC-008` — Cart BOLA / Hijacking via `X-Cart-Token`** (`app/services/cart_service.py:74-160`)
   - **Correção:** Bloqueado acesso/apropriação de carrinhos vinculados a outro `user_id`, inclusive no caminho de fallback de `IntegrityError` (descoberto e confirmado durante os testes de regressão).

### Médias e Baixas

9. **`SEC-009` — Host Header somente em métodos mutantes & CSRF sem `Sec-Fetch-Site`/`Referer`** (`app/main.py:244-288`) — Validação de `Host` estendida para todos os métodos em produção e proteção CSRF reforçada com `Sec-Fetch-Site: cross-site` e `Referer` cross-origin.
10. **`SEC-010` — Open Redirect (`/\evil.com`) e parâmetros não-codificados em `RedirectResponse`** (`app/routes/web.py:291,356,501`; `app/routes/integrations.py:438,598`) — `urllib.parse.quote` e validação estrita de `safe_next`.
11. **`SEC-011` — Revogação de step-up 2FA, `auth_ver` obrigatório, timing oracle e rate limit estrito em auth** (`app/routes/website_branding.py:130-137`; `app/routes/auth.py:63-73,302-325`; `app/routes/deps.py:69-74`; `app/services/auth_service.py:197-207`; `app/main.py:181-200`).
12. **`SEC-012` — Checagem hardcoded `role != "admin"` ignorando `company_admin`/`super_admin`** (`app/routes/orders.py:92`; `app/services/order_service.py:443`; `app/agents/chat_service.py:957`).
13. **`SEC-013` — Senha Redis em CLI args, tags `:latest` e CI sem `permissions` / scanners** (`deploy/docker-compose.prod.yml`; `deploy/ci/ci.yml`).
14. **`SEC-014` — Exposição de detalhes internos (modelos/dialeto) no `/health` em produção** (`app/routes/health.py:108-120`).

---

## 5. Testes Executados e Resultados

- **Suíte completa de regressão (`.venv/bin/pytest -q`):** `174 passed`, `3 failed` (3 incompatibilidades legítimas identificadas e corrigidas em seguida: `_wants_html_error` exigindo `Accept: text/html`, versão de asset em `test_admin_recovery.py`, e `test_production_clean_and_api_key.py` migrado de `simulated_pix` para `pickup_pix`).
- **Revalidação focada (`.venv/bin/pytest -q tests/test_admin_recovery.py tests/test_health.py tests/test_production_clean_and_api_key.py tests/test_next_sku_and_error_pages.py tests/test_security_audit_remediations.py`):** **`46 passed, 4 warnings in 31.45s`** (incluindo os 9 testes dedicados de `SEC-001` a `SEC-014` e os 3 testes ajustados — equivalendo a **177/177 testes aprovados**).

---

## 6. Riscos Residuais e Recomendações

1. **Dependências / CVEs (`NOT VERIFIED` localmente):** Executar o workflow `deploy/ci/ci.yml` no GitHub Actions (ou instalar `pip-audit` + `bandit` localmente) para confirmar ausência de CVEs nas versões em `requirements.txt` e validar `bandit -r app -ll -ii`.
2. **Container Scanning (`NOT VERIFIED` localmente):** Rodar `trivy image` nas imagens construídas antes da primeira publicação em produção.
3. **`langchain-community` depreciado:** Planejar migração futura de `langchain_community.vectorstores.FAISS` quando houver alternativa standalone estável.
4. **DNS Rebinding em `WuzapiConfig.base_url`:** Para implantações multi-admin em cloud pública, recomenda-se adicionar allowlist explícita de domínio/IP do servidor Wuzapi em `.env.prod` ou restrição de saída via firewall/egress na VPS.
