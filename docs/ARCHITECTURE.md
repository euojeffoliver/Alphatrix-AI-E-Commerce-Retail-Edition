# Arquitetura Técnica — ALPHATRIX AI Commerce (Retail Edition)

Este documento detalha a arquitetura de software, a separação de domínios, as fontes de verdade entre banco operacional e base vetorial, o motor multiagente e as garantias de concorrência do **ALPHATRIX AI Commerce**.

---

## 1. Visão Macro do Sistema

A aplicação segue o modelo **Modular Monolith** sobre **FastAPI** (`app/main.py`), organizada em três camadas lógicas:

- **CORE:** agentes LangGraph (`app/agents/`), registro de ferramentas (`app/tools/`), pipeline RAG (`app/rag/`), multimodal (`app/multimodal/`), cache/sessão Redis (`app/core/cache/`), filas/workers (`app/core/workers/`), storage S3/local (`app/core/storage/`) e adaptadores de canal (`app/core/channels/`).
- **RETAIL:** catálogo, estoque, reservas, entregas, trocas, recrutamento, campanhas, handoffs (`app/services/operations/`), carrinho (`cart_service.py`), checkout (`order_service.py`) e Website/WhatsApp Manager (`website_branding_service.py`, `catalog_admin_service.py`).
- **THEMES:** vitrine editorial responsiva (`app/frontend/templates/`), 9 temas fixos validados e painel administrativo modular (`app/frontend/static/js/admin.js` + `app/frontend/static/js/admin/*.js`).

```mermaid
flowchart TB
    subgraph Clients["Interfaces"]
        Store["Loja Pública (Jinja2 + JS)"]
        WA["Chat Web & WhatsApp (Wuzapi / Meta / Evolution)"]
        Admin["Painel Administrativo (/admin + 2FA)"]
    end

    subgraph Edge["Camada HTTP & Segurança (app/core/request_guard.py)"]
        MW["Middleware: X-Request-ID, CSRF Origin/Host, Rate Limiter, CSP"]
        Auth["scrypt + Token HMAC + jti Revocation + TOTP 2FA (Redis)"]
    end

    subgraph Services["Camada de Domínio (Backend Determinístico)"]
        Ecom["E-commerce (catalog, cart, order, mercadopago)"]
        Ops["Operações Modulares (app/services/operations/*)"]
        ChatSvc["ChatService + ChannelAdapter + Memória TTL 10 min"]
        RagSvc["RagService (Ingestão PDF + Busca Híbrida + Margem -1)"]
    end

    subgraph AI["Motor Multiagente & RAG"]
        Graph["LangGraph StateGraph (Orchestrator + Especialistas + Handoff)"]
        Tools["Tool Registry (Allowlist por Agente + Auth Backend)"]
        Models["llm_factory (modelo por agente, medidor de uso)"]
        Gemini["Google Gemini (conversa, foto, embeddings, áudio, pesquisa, imagem)"]
        Others["OpenAI (conversa, foto, imagem) e Anthropic (conversa, foto)"]
    end

    subgraph Storage["Persistência"]
        SQL[("PostgreSQL 16 + pgvector / SQLite WAL\nMigrations Alembic 0001-0026")]
        Redis[("Redis 7\nLockout 2FA, Sessão Chat, Rate Limit, Jobs")]
        FAISS[("FAISS + Selo HMAC\nConhecimento Documental PDF")]
    end

    Store --> MW
    WA --> MW
    Admin --> MW
    MW --> Auth
    Auth --> Ecom
    Auth --> Ops
    Auth --> ChatSvc
    Auth --> RagSvc
    ChatSvc --> Graph
    Graph --> Tools
    Graph --> Models
    Models --> Gemini
    Models --> Others
    Tools --> Ops
    Tools --> Ecom
    Tools --> RagSvc
    Ecom --> SQL
    Ops --> SQL
    ChatSvc --> Redis
    Auth --> Redis
    RagSvc --> FAISS
    RagSvc --> SQL
```

---

## 2. Separação de Fontes de Verdade

| Tipo de Dado | Armazenamento | Papel no Sistema |
| :--- | :--- | :--- |
| **Dados Transacionais** | PostgreSQL 16 (produção) / SQLite WAL (dev) via SQLAlchemy 2.0 + Alembic | Fonte oficial única para estoque (`Inventory`), preços, carrinhos, pedidos, transações Mercado Pago, reservas com TTL, agenda de entregas, trocas, candidatos, conversas e logs de auditoria. |
| **Estado Compartilhado Multi-Worker** | Redis 7 (obrigatório em produção; fallback em memória apenas em dev/testes) | Controle progressivo de tentativas de login/2FA, rate limiting sliding-window, memória conversacional curta (10 min / 24 msgs) e fila de jobs assíncronos. |
| **Conhecimento Documental** | FAISS (`data/vector_store/`) + metadados SQL (`documents`) | Recuperação híbrida (vetorial + lexical) sobre a lista de estoque completa e as políticas e regras. Para produto da vitrine, preço e saldo vêm sempre do banco operacional. |

---

## 3. Arquitetura Multiagente (LangGraph)

O `StateGraph` em `app/agents/graph.py` roteia cada interação pelo `Orchestrator` (`app/agents/orchestrator.py`) para especialistas isolados:

```mermaid
flowchart TD
    Start((START)) --> Orch["Orchestrator Agent\n(Intenção + Memória 10 min)"]

    Orch -->|Preços, carrinho, reserva, down-sell| Sales["Sales Agent"]
    Orch -->|Especificações, comparação, imagem| Prod["Product Agent"]
    Orch -->|Estoque SQL + PDFs RAG| Inv["Inventory Agent"]
    Orch -->|Agenda exclusiva 2h| Recv["Receiving Schedule Agent"]
    Orch -->|Defeito / troca verificada| Exch["Exchange Agent"]
    Orch -->|Banco de talentos (coleta mínima)| Rec["Recruitment Agent"]
    Orch -->|Horários, endereço, saudações| Info["Operation Info Agent"]
    Orch -->|Gestão de catálogo (gestor verificado)| CatMgr["Catalog Manager Agent"]
    Orch -->|Reclamação / pedido humano| Handoff["Human-in-the-Loop"]

    Sales --> Check["Conferente\n(IA ou regra em código)"]
    Prod --> Check
    Inv --> Check
    Recv --> Check
    Exch --> Check
    Rec --> Check
    Info --> Check
    CatMgr --> Check
    Check -->|Resposta conferida| EndNode((END))
    Check -->|Fato sem origem, ou troca registrada| Handoff
    Handoff --> EndNode
```

### Assistente do painel

`app/agents/admin_assistant.py` fica fora deste grafo e só responde a administradores, em `/api/v1/admin/assistant`. As ferramentas dele consultam o catálogo e montam cartões (produto novo, alteração, publicação, campanha), sem gravar nada. Quem grava são as rotas normais do painel, depois da confirmação. Preço e estoque só entram no cartão se o administrador os escreveu.

### WhatsApp: dois canais, os mesmos agentes

- **Entrada:** `/webhooks/wuzapi` (QR Code) e `/webhooks/meta-whatsapp` (API oficial) entregam a mensagem ao mesmo orquestrador. A resposta sai pelo canal em que o cliente escreveu.
- **Conversa pelo WhatsApp (`whatsapp_conversation.py`):** vale para o QR Code e a API oficial, cada um com os próprios ajustes. Foto e áudio viram texto antes dos agentes. O tempo de leitura junta mensagens seguidas, e o tempo de resposta deixa a resposta pronta esperando na fila, sem ocupar banco nem vaga da IA.
- **Mensagens seguidas (`joined_message.py`):** texto, fotos e áudios mandados em sequência viram uma pergunta só, com a mesma regra no WhatsApp e no chat do site. No site a espera acontece no navegador, e tudo chega junto em `/api/v1/chat/turn` (`site_chat_turn.py`).
- **Avisos da loja:** `build_whatsapp_sender` (`app/services/whatsapp_cloud_service.py`) usa o canal escolhido no painel e, se ele estiver fora, o outro.
- **Regra das 24 horas:** pela API oficial, texto livre só vale até 24 horas depois da última mensagem da pessoa. Fora disso o aviso usa um modelo aprovado pela Meta.
- **Cliente sem telefone:** quem usa nome de usuário no WhatsApp pode chegar só com um ID da Meta. É atendido normalmente, nunca é tratado como gestor e, ao pedir um atendente, recebe o pedido de informar o telefone.

### Conferente

- **Por IA (`answer_check.py`):** vendas, produto, estoque, informações da operação e gestão de catálogo. Roda dentro do nó de cada agente, em `graph.py`, e o uso aparece como `conferente` no medidor.
- **Dúvida no meio do formulário (`side_question.py`):** em trocas, recebimento e vagas, a IA consulta a loja com `read_only=True`, a resposta passa pelo conferente por IA e o agente acrescenta o que falta.
- **Por regra (`fact_check.py`):** trocas, agendamento de recebimento e vagas. Um campo extraído pela IA só entra se estiver no que o cliente escreveu, e a frase reescrita não pode trazer número, link ou e-mail novo. A mesma regra vale para as saudações e para os textos prontos de vendas.

### Acompanhamento e logs

- **Passo a passo (`turn_trace.py`, `ai_quality_service.py`):** `recorded_turn` abre o registro da mensagem, e cada etapa se anota nele. Como no medidor, a gravação passa por uma fila, fora da transação do atendimento. Foto e áudio entram no mesmo registro. As avaliações rodam em outro processo e não contam.
- **Alertas e limpeza:** rodam no processo de fundo (`store_maintenance.py`). O passo a passo fica pelo prazo escolhido no painel, e o medidor de uso e as pesquisas ficam 400 dias.
- **Log original (`event_log.py`):** um arquivo por processo e por dia em `data/logs`, com selo encadeado por HMAC. Fica até 30 dias ou 50 MB. A limpeza apaga arquivos inteiros e nunca edita um.
- **Explicação (`log_explainer.py`):** regras em ordem, da mais específica para a mais geral, e uma conferência que relê o texto cru.

### Triagem

As regras em código decidem primeiro. No que sobra, o modelo chama `escolher_atendente` (`orchestrator.py`), com a lista fixa de agentes. Resposta inválida cai nas regras, e o agente de catálogo nem aparece na lista. Um modelo que recusa ferramentas responde em JSON no texto.

### Garantias de execução
1. **Allowlist por agente (`AGENT_TOOL_PERMISSIONS`):** cada agente só pode invocar ferramentas do seu domínio.
2. **Autorização no backend:** validação de titularidade (`user_id` / `customer_id`), RBAC e vínculo WhatsApp verificado (para `catalog_manager`) acontecem nos serviços Python — nunca no prompt.
3. **Limites de iteração:** `max_tool_rounds=4` e `max_iterations=6` impedem ciclos infinitos.

---

## 4. Organização Modular de Serviços e Front-end

- **Serviços operacionais (`app/services/operations/`):** divididos por domínio em `common.py`, `recommendations.py`, `reservations.py`, `deliveries.py`, `exchanges.py`, `recruitment.py`, `campaigns.py` e `handoffs.py`, com fachada compatível em `app/services/operations_service.py`.
- **Painel `/admin` (`app/frontend/static/js/`):** núcleo compartilhado (autenticação/2FA, `adminApi`, gravação de voz e abas) em `admin.js`, com controladores por domínio em `admin/dashboard.js`, `admin/rag.js`, `admin/operations.js`, `admin/integrations.js`, `admin/catalog.js` e `admin/website.js`. As abas novas usam as peças de `admin/ui.js`: `admin/orders.js` (pedidos), `admin/store_ops.js` (calendário, reposição, cupons, frete e lembretes) e `admin/ai.js` (uso, chave e pesquisa).
- **Preço do pedido (`pricing_service.py`):** cupom e frete por CEP são sempre recalculados no backend; a tela só mostra uma prévia.
- **Desconto da campanha (`campaign_coupon_service.py`):** `live_offer`, em `site_campaign_service.py`, lê do banco a campanha no ar e é a única fonte do percentual, do prazo e do limite. As rotas do carrinho criam um cupom por conta e campanha (índice único `uq_coupons_campaign_user`), e `pricing_service.py` confere dono, campanha e uso, com as contas da mesma pessoa travadas ao gravar o pedido.
- **Estorno (`refund_service.py`):** a tentativa é gravada antes da chamada ao Mercado Pago e repetida com a mesma chave de idempotência. Só um estorno por pedido pode estar em andamento.
- **Medidor da IA (`ai_usage_service.py`):** as chamadas entram em uma fila na memória e vão ao banco em lote, para não abrir outra escrita no meio do atendimento. Uma queda do processo perde só o que ainda não foi gravado.
- **Falta de informação (`agents/knowledge_gap.py`):** o agente de produto devolve um marcador quando o catálogo não responde. O sistema chama um atendente ou, se a loja ligou, faz uma pesquisa isolada, sem ferramentas nem dados de clientes. Só vale no chat do site, porque o Google exige mostrar as sugestões de pesquisa dele e o WhatsApp não consegue exibi-las.
- **Tarefas automáticas (`store_maintenance.py`):** lembretes, estoque baixo, recompra, uso da IA, backup e cópia cifrada do backup fora do servidor (`offsite_backup_service.py`). Cada aviso é reservado no banco antes do envio, para dois processos não repetirem a mensagem.

---

## 5. Concorrência e Integridade no Banco de Dados

- **Estoque e reservas:** atualizações condicionais atômicas (`quantity_available - quantity_reserved >= qty`), `CHECK (quantity_reserved <= quantity_available)`, expiração automática de reservas vencidas e idempotência (`Idempotency-Key`).
- **Agenda exclusiva de entregas (2h):**
  - Lock transacional por dia (`pg_advisory_xact_lock` no PostgreSQL + lock em processo no SQLite) combinado com `SELECT ... FOR UPDATE`;
  - Restrição de exclusão no PostgreSQL (`ex_deliveries_no_active_overlap` via `btree_gist` em `tstzrange(scheduled_start, scheduled_end, '[)') WITH &&` para status ativos, criada na migration `0004`);
  - Diferenciação explícita entre colisão de agenda (`SQLSTATE 23P01` → mensagem clara com horários livres) e corrida de `idempotency_key` (`uq_deliveries_idempotency_key` → replay idempotente).
- **Migrations Alembic (`0001`–`0026`):** evolução versionada sem editar migrations anteriores. A migration `0008` remove as colunas legadas `disc_profile`/`enneagram_profile` e higieniza chaves de idade/perfil comportamental de registros antigos em `candidates`; a `0009` habilita `connection_mode = 'production_token'` em `mercadopago_connections`; a `0011` cria configurações do painel, estornos, uso da IA, pesquisas na internet, cupons, faixas de frete e avaliações; a `0012` aumenta o campo do destinatário dos avisos para caber o ID da Meta; a `0018` liga o cupom à campanha e à conta do cliente; a `0019` troca o nome de dois agentes no que já estava gravado; a `0020` cria o passo a passo das mensagens (`ai_turn_traces`); a `0021` cria a fila dos avisos de pedido (`pending_order_notices`), gravada na mesma transação da mudança; a `0022` guarda a mensagem do WhatsApp até a resposta sair (`pending_inbound_messages`); a `0023` faz o banco recusar desconto negativo, cupom acima de 100% e total diferente da soma, e cria índices; a `0024` guarda o código que abre o link da equipe de vendas (`staff_access_codes`); a `0025` guarda quem leva cada entrega (`order_couriers`); a `0026` guarda o resumo do atendimento, quem assumiu e quando a tela foi vista.
- **Usuário do banco:** em produção a aplicação entra no PostgreSQL com um usuário próprio, dono só das tabelas da loja (`deploy/postgres/app-user.sh`). O administrador fica para backup e restauração.

---

## 6. Pipeline RAG e Evolução Planejada

- Upload PDF validado por extensão, limite de tamanho streaming (`64 KiB`) e magic bytes `%PDF-`.
- Chunks recuperados passam por sanitização linha a linha (`app/rag/retriever.py` + `app/agents/ai_security.py`) e são encapsulados em `<untrusted_document_context>`.
- O índice FAISS é compartilhado entre os processos pelo disco: o selo HMAC indica quando a cópia em memória ficou velha, e uma trava de arquivo permite uma alteração por vez.
- A lista de estoque é lida pela posição das colunas (`app/rag/stock_table.py`), e a margem `-1` só mexe no saldo.
- A pergunta do cliente é corrigida contra as palavras dos PDFs ("sufitie" encontra "sulfite"), e a palavra mais rara pesa mais (`app/text_match.py`).
- Produto que só existe na lista pode ser reservado (`app/services/stock_list_service.py`). Ele é cadastrado como rascunho, fora da vitrine, e o saldo passa a ser controlado no banco. Uma lista nova atualiza preço e saldo.
- Antes de falar de produto, a loja pergunta o nome uma vez (`app/agents/customer_name.py`). Quantidade, entrega e contato são conduzidos pelo código (`app/agents/sales_reservation.py`).
- A ferramenta de reservar não é oferecida à IA. Se ela escrever que reservou ou inventar um código, a resposta é trocada (`app/agents/product_answer.py`).
- Os trechos dos PDFs são gravados em JSON, sem pickle.
