# AUDITORIA TÉCNICA DE CÓDIGO E BANCO DE DADOS — AKITEM AI COMMERCE

**Escopo:** Revisão somente-leitura pós-reorganização modular (`app/frontend/`, `app/agents/`, `app/rag/`, `app/services/`) e pós-remediações de segurança/concorrência.
**Banco inspecionado:** `data/akitem.db` (SQLite WAL local, `mode=ro`).
**Suíte executada:** `.venv/bin/pytest -q` — **105 passed, 4 warnings em 47,37s** (0 falhas, 0 testes ignorados).

---

## Top 5 Achados de Maior Risco (Estado Atual)

> Todos os riscos críticos/altos da auditoria anterior (overselling no checkout/reserva, colisão de janela de entregas, exposição de PII na agenda pública, credenciais demo na tela `/admin/login`, revogação de token apenas em memória, falta de backup e portas `0.0.0.0` no Docker Compose) foram **corrigidos e cobertos por testes automatizados**. Abaixo estão os **5 maiores riscos remanescentes** para evolução além da POC local:

| Ordem | Risco | Achado | Arquivo / Linha | Próximo Passo Recomendado |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Médio** | Rate limiting (`SlidingWindowRateLimiter`) e cache de memória curta (`InMemoryTTLSessionStore`) vivem em RAM por processo Python. Com múltiplos workers (`--workers > 1`) ou réplicas, limites por IP e sessões quentes ficam divididos entre processos. | `app/services/rate_limiter.py:10-44`, `app/agents/session_memory.py:84-120` | Plugar implementação Redis no contrato `SessionMemoryStore` e mover contadores do rate limiter para Redis ao escalar horizontalmente. |
| **2** | **Médio** | Ausência de migrations versionadas (**Alembic**). Alterações de schema no SQLite dependem de `Base.metadata.create_all` e `_ensure_sqlite_incremental_upgrades()`; ao migrar para PostgreSQL em produção, alterações futuras em tabelas existentes exigem migration formal. | `app/database/session.py:93-134` | Inicializar Alembic (`alembic init`) gerenciando o `Base.metadata` para SQLite e PostgreSQL. |
| **3** | **Médio** | Operações em PDF + FAISS no disco e registros na tabela `documents` não compartilham commit atômico distribuído; falha de I/O entre gravação de arquivo/FAISS e `db.commit()` pode exigir reindexação manual. Além disso, `delete_document` apaga do banco e do índice em etapas distintas. | `app/rag/rag_service.py:120-216`, `app/rag/rag_service.py:284-305` | Enfileirar ingestão/exclusão assíncrona idempotente (worker + estado intermediário) e manter checksum/versão de índice por geração. |
| **4** | **Médio** | Busca de catálogo com `LIKE '%termo%'` e fallback em Python sem acentos (`_fold_text` carrega todos os produtos ativos quando `LIKE` retorna 0) não escala bem acima de ~5.000–10.000 produtos sem índice textual dedicado. | `app/services/catalog_service.py:127-164` | Usar SQLite **FTS5** (ou PostgreSQL `unaccent` + índice GIN trigram) para buscas textuais e filtros em catálogos extensos. |
| **5** | **Baixo / Estrutural** | Arquivos centrais de domínio concentram múltiplas responsabilidades (`operations_service.py` com 828 linhas em 5 domínios; `chat_service.py` com 818 linhas), dificultando evolução isolada por equipe. | `app/services/operations_service.py:1-828`, `app/agents/chat_service.py:1-818` | Fatiar `operations_service.py` em `recommendation_service.py`, `delivery_service.py`, `exchange_service.py` e `recruitment_service.py`. |

---

## PARTE I — Auditoria de Engenharia da Aplicação

### 1. Testes de Integração e Cobertura dos Fluxos Críticos

- **Ferramentas configuradas:** `pytest` (v9.2.0) + FastAPI `TestClient` + `httpx.AsyncClient` (`pytest.ini`).
- **Isolamento de banco:** Cada teste cria banco SQLite próprio em diretório temporário (`tmp_path / "data" / "test_akitem.db"`, `tests/conftest.py:18-32`), sem tocar `data/akitem.db`.
- **Comando e resultado verificado:** `.venv/bin/pytest -q` → **105 passed, 4 warnings em 47,37s** (warnings apenas de deprecation do `langchain_community` / `swig`).

| Fluxo Crítico | Como é Testado Hoje | Tipo / Verificação | Arquivo / Observação |
| :--- | :--- | :--- | :--- |
| **Cadastro e Login/Logout** | Rotas reais `/api/v1/auth/register`, `/login`, `/me`, `/logout`, RBAC `/admin`, senha fraca e revogação persistida em SQL `revoked_tokens`. | Integração HTTP real | `tests/test_auth.py` (5), `tests/test_security_hardening.py`, `tests/test_audit_remediation.py` |
| **Catálogo, Carrinho e Checkout** | Rotas reais `/api/v1/products`, `/cart/items`, `/checkout` com `Idempotency-Key`, concorrência de último item e merge anônimo→logado. | Integração HTTP real | `tests/test_ecommerce.py` (6), `tests/test_audit_remediation.py`, `tests/test_integration_e2e.py` |
| **Reservas e Entregas 2h** | Tool Calling real + `/api/v1/deliveries/slots` e `/schedule` sob concorrência (`ThreadPoolExecutor`), BOLA e sanitização de PII. | Integração HTTP + threads reais | `tests/test_agents_and_tools.py` (9), `tests/test_audit_remediation.py` |
| **Multiagente, Memória 10 min e RAG** | Upload de PDF real em rota HTTP `/admin/documents/upload`, FAISS real em `tmp_path` e grafo LangGraph completo. **Gemini LLM, Embeddings e STT usam fakes/stubs determinísticos nos testes** para evitar chamadas pagas/instabilidade em CI. | Integração HTTP + Mocks de provedor externo | `tests/test_rag.py` (7), `tests/test_multimodal.py` (10), `tests/test_session_memory.py` (3), `tests/test_readme_flows.py` (4) |
| **Webhooks / WhatsApp & Pagamento** | Canal WhatsApp é simulado por `WebWhatsAppSimAdapter` em `/api/v1/chat/message`; checkout é simulado sem gateway de pagamento externo (`payment_status="simulated_paid"`). | Integração no adaptador local (sem webhook externo nesta POC) | `app/agents/chat_service.py:72-89`, `app/routes/orders.py:23-40` |

### 2. Confiança no Cliente (Preços, Permissões, Segredos)

| Achado | Risco | Arquivo e Linha | Situação / Correção Sugerida |
| :--- | :--- | :--- | :--- |
| Preços, subtotal, frete grátis (>= R$ 299,90) e estoque são calculados 100% no servidor (`Decimal`), nunca lidos do payload do front-end. | Resolvido | `app/services/cart_service.py:180-349`, `app/services/order_service.py:146-170` | Mantido consistente no backend. |
| Autorização `/admin`, `/api/v1/admin/*` e `/api/v1/admin/handoffs*` exigem `require_admin` no FastAPI (`role == "admin"`), além de `admin/login.html` não expor senha demo no HTML. | Resolvido | `app/routes/deps.py:68-74`, `app/routes/web.py:285-296`, `app/frontend/templates/admin/login.html:1-46` | Validado em `test_complete_admin_rbac_matrix` e `test_admin_login_hides_password`. |
| `GOOGLE_API_KEY` e `SECRET_KEY` ficam encapsulados em `SecretStr` no servidor e filtrados por `sanitize_ai_output` + `redact_sensitive_text`; nenhuma chave vai ao HTML/JS. | Resolvido | `app/config.py:39-51`, `app/agents/ai_security.py:48-66`, `app/logging_config.py` | Validado em `test_health_never_exposes_google_api_key` e `test_sanitize_ai_output_scrubs_keys_secrets_and_paths`. |
| KPIs iniciais do Dashboard Admin (`/api/v1/admin/analytics`) mesclam números demonstrativos (`_PERIOD_CONFIG`, `_DEMO_ORDERS`) com deltas reais do banco para apresentação visual no portfólio. | **Baixo** | `app/services/analytics_service.py:14-120` | Aceitável em POC de portfólio; adicionar flag de configuração ou consulta 100% SQL ao entrar em produção real. |
| Widget do chat para visitante anônimo persiste `session_id` em `localStorage`; sessões com `user_id == None` não exigem login para reenviar no mesmo `session_id`, enquanto sessões logadas bloqueiam acesso de terceiros (BOLA). | **Baixo** | `app/frontend/static/js/whatsapp_chat.js:5,40-46`, `app/agents/chat_service.py:146-151,598-612` | Comportamento esperado de loja pública + chat sem login prévio; se exigir sigilo de sessões anônimas, vincular token assinado de conversa em cookie `HttpOnly`. |

### 3. Condições de Corrida (Race Conditions)

| Trecho Crítico | Proteção Existente Hoje | O Banco Sozinho Resolve? | Arquivo e Linha |
| :--- | :--- | :--- | :--- |
| **Checkout simultâneo / último item em estoque** | `UPDATE carts SET status='converting' WHERE id=:id AND status='active'` + débito condicional `UPDATE inventory SET quantity_available = quantity_available - :qty WHERE product_id=:pid AND (quantity_available - quantity_reserved) >= :qty` + `CheckConstraint(quantity_reserved <= quantity_available)`. | Sim (validado por threads concorrentes em `test_concurrent_checkouts_for_last_stock_never_oversell`). | `app/services/order_service.py:101-145`, `app/database/models/catalog.py:71-74` |
| **Reserva simultânea acima do estoque vendável** | `UPDATE inventory SET quantity_reserved = quantity_reserved + :qty WHERE product_id=:pid AND (quantity_available - quantity_reserved) >= :qty` + tratamento de `IntegrityError`. | Sim (validado em `test_concurrent_reservations_cannot_exceed_available_stock`). | `app/services/operations_service.py:215-258` |
| **Agendamento simultâneo de entrega na mesma janela de 2h** | Índice único parcial no SQLite/Postgres `uq_deliveries_active_slot_start` sobre `scheduled_start` para status ativos + captura de `IntegrityError`. | Sim (validado em `test_concurrent_delivery_schedule_prevents_double_booking`). | `app/database/models/operations.py:26-32`, `app/services/operations_service.py:443-460` |
| **Inserção simultânea do mesmo item no carrinho** | `UniqueConstraint("cart_id", "product_id")` + retry em `IntegrityError` em `add_item_to_cart`. **Ressalva menor:** `update_cart_item_quantity` faz leitura + gravação sem `UPDATE` condicional, podendo sofrer *lost update* entre duas abas do mesmo usuário (o checkout ainda barra excesso). | `UniqueConstraint` protege duplicação; usar `UPDATE` condicional em `update_cart_item_quantity` para rigor total. | `app/services/cart_service.py:222-243`, `app/services/cart_service.py:246-283` |
| **Rate limiter e Memória de 10 min do Chat** | Ambos usam `threading.Lock` / `RLock` em RAM no processo local (`SlidingWindowRateLimiter`, `InMemoryTTLSessionStore`). | Não para múltiplos workers; requer Redis em arquitetura multi-instância. | `app/services/rate_limiter.py:17-44`, `app/agents/session_memory.py:98-120` |

### 4. Idempotência e Webhooks

| Fluxo | Situação Verificada | Risco | Arquivo e Linha |
| :--- | :--- | :--- | :--- |
| **Checkout simulado (`POST /api/v1/checkout`)** | Suporta header opcional `Idempotency-Key` + `UniqueConstraint("user_id", "idempotency_key")` em `orders`. Reenvio retorna o mesmo pedido sem debitar estoque novamente. **Observação:** chamadas sem o header dependem apenas do status do carrinho (`converting`/`converted`). | **Baixo** | `app/routes/orders.py:26`, `app/services/order_service.py:80-92,190-204` |
| **Down-sell proativo (2 min inatividade)** | Grava `inactivity_downsell_for_sku` na sessão e valida timestamp real no banco (`func.max(Message.created_at)`), evitando reenvio duplicado. | Resolvido | `app/agents/chat_service.py:638-661` |
| **Webhooks externos (Evolution API / Gateway de Pagamento)** | **Não aplicável na POC atual** — comunicação WhatsApp usa simulador web (`WebWhatsAppSimAdapter`) e pagamentos são simulados localmente. Ao conectar webhooks reais, será mandatório validar HMAC sobre o corpo bruto + registrar `event_id` único no banco. | Informativo (Pré-produção) | `app/agents/chat_service.py:72-89` |

### 5. Separação de Responsabilidades (Módulos Mais Longos Pós-Reorganização)

Após a reorganização modular (`app/frontend/`, `app/agents/`, `app/rag/`, `app/tools/`, `app/services/`, `app/routes/`, `app/database/`), todos os ativos visuais estão agrupados em `app/frontend/` e os motores de agente e RAG consolidados em `app/agents/` e `app/rag/`. Os arquivos mais extensos do projeto hoje são:

| Arquivo | Linhas | Responsabilidades Presentes | Avaliação |
| :--- | :--- | :--- | :--- |
| `app/services/operations_service.py` | **828** | Recomendações (`upsell`/`downsell`), reservas de estoque, agenda de entregas 2h, trocas, avaliação DISC/Eneagrama + recrutamento e preparação de campanhas. | **Candidato nº 1 a refatorar** em 4 serviços menores por domínio caso o projeto cresça. |
| `app/agents/chat_service.py` | **818** | Adaptador de canal, sessão/BOLA, hidratação da memória 10 min, guarda anti-prompt-injection, execução do LangGraph, down-sell proativo e fila de handoffs. | Coeso no fluxo de conversação; extrair `inactivity_downsell` / `handoff` em submódulo se passar de ~900 linhas. |
| `app/tools/registry.py` | **572** | Allowlist RBAC por agente + wrapper seguro de 14+ tools do LangChain delegando aos serviços de domínio. | Boa separação (validação Pydantic isolada em `schemas.py`). |
| `app/agents/sales_agent.py` | **566** | Prompts comerciais, formatação de resposta sem markdown, fallback determinístico de busca/carrinho/reserva e down-sell. | Aceitável; concentra regras de texto do agente comercial. |
| `app/agents/orchestrator.py` | **535** | Classificação de intenção (regras + LLM JSON), continuidade contextual e roteamento condicional. | Aceitável; núcleo de orquestração do `StateGraph`. |
| `app/frontend/static/css/styles.css` | **2989** | Tokens de cor AKITEM, Hero Showcase, cards de departamento, grid de produtos, modal de estúdio, página de detalhe, drawer de carrinho e chat WhatsApp. | Já limpo de classes mortas na revisão; pode ser dividido em `tokens.css` / `chat.css` futuramente sem urgência. |

---

## PARTE II — Auditoria Somente-Leitura do Banco de Dados

### 1. Porta Aberta, Credenciais e Controle de Acesso por Tabela

- **Exposição de rede:** SQLite (`data/akitem.db`) é arquivo local sem socket TCP aberto e com permissão restrita `0o600` (verificado via `os.stat`). O `docker-compose.yml` vincula Postgres (`5432`) e Redis (`6379`) opcionais estritamente a `127.0.0.1` com senha obrigatória.
- **Vazamento em front/git:** `.env` e `data/*.db*` estão listados no `.gitignore`; nenhuma senha admin ou chave Gemini é enviada ao front-end (`GOOGLE_API_KEY` verificada via `SecretStr` e filtros de saída). Repositório `.git` ainda não inicializado no diretório.
- **Acesso público vs. autenticado às 19 tabelas (`data/akitem.db`):**

| Tabela(s) | Quem Lê via API | Quem Escreve via API | Proteção |
| :--- | :--- | :--- | :--- |
| `categories`, `products`, `inventory` | Público (`GET /api/v1/products`, `/categories`, `/`) | Nenhuma rota pública escreve; baixa atômica só em `/checkout` ou `create_reservation` | Somente leitura pública |
| `carts`, `cart_items` | Sessão dona do `akitem_cart` / `X-Cart-Token` ou usuário logado | Dono da sessão do carrinho | Token `24 bytes` aleatório + cookie `HttpOnly` |
| `orders`, `order_items`, `customers` | Usuário autenticado (apenas próprios pedidos) ou `admin` | Usuário autenticado em `POST /api/v1/checkout` | `get_current_user` + check `order.user_id == user.id` |
| `users`, `revoked_tokens` | `/auth/me` (próprio usuário autenticado) | `/auth/register`, `/auth/login`, `/auth/logout` | `scrypt` + token HMAC + blacklist `jti` em SQL |
| `reservations`, `deliveries`, `exchange_requests`, `candidates`, `campaigns` | `/admin/operations` (só `admin`); `/deliveries/slots` retorna apenas horários sem PII | Chat multiagente (`Tool Calling` validado por allowlist) e `POST /deliveries/schedule` | `require_admin` no painel; PII removida de `/deliveries/slots` |
| `conversations`, `messages` | Dono autenticado da sessão (`user_id`/`customer_id`) ou anônimo pelo `session_id` | Chat (`/api/v1/chat/*`) | Validação de posse (`BOLA`) quando `user_id`/`customer_id` vinculados |
| `human_handoffs`, `documents` | `require_admin` (`/api/v1/admin/*`) | Escrita de handoffs pelo chat/agentes; escrita de `documents` apenas `admin` | `require_admin` estrito no backend |

### 2. Backup e Teste de Restauração

- **Implementação existente:** `scripts/backup_sqlite.py` gera snapshots consistentes em modo WAL via `sqlite3.Connection.backup()` em `data/backups/` com permissão `0o600` e possui rotina `--verify-restore` em pasta temporária.
- **Validação realizada nesta auditoria (somente-leitura):** `verify_backup_restore` executado sobre snapshot WAL-safe (`akitem_backup_20261212T151107Z.db`, removido após a validação na limpeza pré-GitHub) retornou `integrity_check='ok'`, `tables_count=19`, `users_count=2`, `products_count=10`. O diretório `data/backups/` permanece limpo com `.gitkeep`.
- **Lacuna operacional:** A execução do script ainda é manual (não há agendador cron/systemd nem envio off-site configurados). **Risco: Médio para operação real.**

### 3. Custo e Padrões de Consulta

- `app/services/catalog_service.py:148-163`: se `LIKE '%q%'` não retornar resultados (comum em buscas sem acento no SQLite), carrega os produtos ativos para filtrar `_fold_text()` em memória. Seguro para dezenas/centenas de itens; **Risco Médio** em catálogos grandes (>5.000 itens).
- `app/routes/admin_rag.py:151-171`: consultas administrativas usam `.limit(50)` + `joinedload` controlado, evitando carregamento ilimitado ou N+1.
- `app/services/analytics_service.py`: usa agregações `func.count()`/`func.sum()` e limites curtos em queries do painel.

### 4. Transações

- **Checkout (`order_service.py:101-210`):** Trava carrinho (`active -> converting`), debita `inventory`, cria `Order` e `OrderItem`s e marca carrinho como `converted` na mesma transação com `db.rollback()` em qualquer erro.
- **Reserva (`operations_service.py:215-258`) e Entrega (`443-460`):** `UPDATE`/`INSERT` protegidos com `IntegrityError` → `db.rollback()`.
- **Documento PDF + FAISS (`rag_service.py:120-216, 284-305`):** SQLite e índice FAISS em disco não participam de uma transação única (two-phase commit). Se falhar gravação em disco ou API de embeddings após gravar arquivo no servidor, o registro fica marcado como `failed` para reindexação manual. **Risco: Médio.**

### 5. Constraints e Modelagem

- **Dinheiro:** Todas as colunas de valor (`products.price`, `cart_items.unit_price`, `orders.subtotal/shipping_fee/total_amount`, `order_items.unit_price/line_total`) usam `Numeric(10, 2)` + `Decimal`. Nenhuma coluna usa `Float`.
- **Datas:** `TimestampMixin` (`base.py:23-33`), `deliveries`, `reservations`, `documents` e `campaigns` usam `DateTime(timezone=True)` com `utc_now()`. Como o driver SQLite retorna datetimes *naive*, serviços usam helper `_ensure_utc()` (`operations_service.py:44-47`).
- **Constraints ativas:** `ck_products_price_non_negative`, `ck_inventory_available_non_negative`, `ck_inventory_reserved_non_negative`, `ck_inventory_reserved_lte_available`, `ck_inventory_min_non_negative`, `ck_cart_items_*`, `ck_orders_*`, `ck_order_items_*`, `ck_reservations_quantity_positive`, `ck_deliveries_end_after_start`, `ck_users_valid_role`, `uq_orders_user_idempotency_key` e `uq_deliveries_active_slot_start`.
- **Lacuna de modelagem (Risco Baixo):** Estados de negócio (`orders.status`, `deliveries.status`, `exchange_requests.status`, `human_handoffs.status`, `documents.status`) são validados apenas por Pydantic/código Python e ainda não possuem `CheckConstraint` no banco.

### 6. Migrations e Separação de Ambientes

- Criação e evolução de schema ocorrem por `Base.metadata.create_all()` + `_ensure_sqlite_incremental_upgrades()` (`app/database/session.py:93-134`), **sem Alembic**.
- Dev (`data/akitem.db`), Testes (`tmp_path/data/test_akitem.db`) e Produção (`Settings.validate_cross_field_rules` em `app/config.py:79-88` bloqueando `sqlite:///./data/akitem.db` e `SECRET_KEY` padrão quando `APP_ENV=production`) estão corretamente separados.

### 7. Performance e Índices

- **Inspeção `PRAGMA` direta nas 19 tabelas de `data/akitem.db`:** **0 Foreign Keys sem índice** em todo o schema.
- **SQLite WAL ativo:** `PRAGMA journal_mode` verificado = `wal`; `PRAGMA busy_timeout=5000` e `PRAGMA foreign_keys=ON` configurados por conexão (`app/database/session.py:64-71`).
- Paginação pública limitada (`limit <= 100`, `offset <= 1000` em `app/routes/catalog.py:43-44`).
- Única limitação de índice observada é a busca `ilike("%termo%")` em `catalog_service.py:130-135`, que exige scan da tabela em buscas por substring (substituível por FTS5/GIN se o catálogo crescer para milhares de linhas no SQL).

---

## Por Onde Começar Antes de Ir para Produção Real

Para publicação no GitHub e execução como portfólio/POC local, o projeto já está **seguro, organizado, testado (105 testes passando) e pronto para commit**. Antes de colocar no ar com múltiplos usuários em servidor real:

1. **Adotar Redis** para `RateLimiter` e `SessionMemoryStore` caso suba com mais de 1 worker Uvicorn.
2. **Configurar Alembic** antes da primeira migração para PostgreSQL em produção.
3. **Automatizar `scripts/backup_sqlite.py --verify-restore`** em rotina agendada externa se continuar usando SQLite em produção simples.
4. **Refatorar `operations_service.py`** em serviços menores por setor caso novas regras comerciais aumentem o arquivo.
