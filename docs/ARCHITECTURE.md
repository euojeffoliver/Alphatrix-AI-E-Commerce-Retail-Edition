# Arquitetura Técnica — AKITEM AI Commerce

Este documento detalha a arquitetura de software, os fluxos de execução, os limites de responsabilidade entre banco operacional e base vetorial, as garantias de confiabilidade e o modelo de segurança implementados no **AKITEM AI Commerce**.

---

## 1. Visão Macro do Sistema

A aplicação é estruturada em três interfaces sobre um backend modular em **FastAPI** (`app/main.py`), mantendo separação estrita entre camada visual (`frontend/`), rotas HTTP (`routes/`), regras de negócio (`services/`), dados transacionais (`database/`) e inteligência artificial (`agents/`, `rag/`, `tools/`, `multimodal/`).

```mermaid
flowchart TB
    subgraph Clients["Ambientes de Acesso"]
        Store["Loja Pública (Jinja2 + JS)"]
        WA["Widget WhatsApp Simulado (Texto / Foto / Áudio)"]
        Admin["Painel Administrativo Privado (RBAC)"]
    end

    subgraph Edge["Camada HTTP & Segurança (app/main.py)"]
        MW["Middleware: X-Request-ID, CSRF Origin Check, Rate Limiter, CSP"]
        Auth["Autenticação scrypt + Token HMAC + Revogação jti"]
    end

    subgraph Core["Camada de Serviços e Orquestração"]
        Ecom["Serviços de E-commerce (catalog, cart, order)"]
        ChatSvc["ChatService + ChannelAdapter + Memória TTL 10 min"]
        MultiSvc["MultimodalService (Vision, STT, TTS)"]
        RagSvc["RagService (Ingestão PDF + Busca Híbrida)"]
        OpsSvc["OperationsService (Regras de Negócio Validadas)"]
    end

    subgraph AI["Motor Multiagente & RAG"]
        Graph["LangGraph StateGraph (Orchestrator + 8 Especialistas + Handoff)"]
        Tools["Tool Registry (14+ Tools com Allowlist por Agente)"]
        LCEL["Chains LCEL (PromptTemplate, RunnableParallel, OutputParsers)"]
        Gemini["Google Gemini API (LLM + Embeddings + Vision/STT)"]
    end

    subgraph Storage["Persistência Separada"]
        SQL[("SQLite WAL / PostgreSQL\n19 Entidades Operacionais")]
        FAISS[("FAISS Local + Selo HMAC\nVetores Documentais")]
        Files[("Disco Local\nPDFs e Uploads Validados")]
    end

    Store --> MW
    WA --> MW
    Admin --> MW
    MW --> Auth

    Auth --> Ecom
    Auth --> ChatSvc
    Auth --> MultiSvc
    Auth --> RagSvc

    MultiSvc --> ChatSvc
    ChatSvc --> Graph
    Graph --> Tools
    Graph --> Gemini
    Tools --> OpsSvc
    Tools --> Ecom
    Tools --> RagSvc
    RagSvc --> LCEL
    LCEL --> Gemini

    Ecom --> SQL
    OpsSvc --> SQL
    ChatSvc --> SQL
    RagSvc --> SQL
    RagSvc --> FAISS
    RagSvc --> Files
    MultiSvc --> Files
```

### Princípio Arquitetural Central: Separação de Fontes de Verdade

| Tipo de Dado | Armazenamento | Papel no Sistema |
| :--- | :--- | :--- |
| **Dados Operacionais e Transacionais** | SQLite (WAL) / PostgreSQL via SQLAlchemy 2.0 | Fonte oficial única para estoque (`Inventory`), preços da loja, carrinhos, pedidos, reservas, agenda de entregas, trocas, candidatos, conversas e escalonamentos. |
| **Conhecimento Documental** | FAISS (`data/vector_store/`) + metadados na tabela `documents` | Recuperação semântica e lexical sobre PDFs de catálogo, manuais técnicos, políticas comerciais e regras do Grupo Fidelidade. Nunca substitui a consulta transacional de estoque. |
| **Memória Conversacional Quente** | `InMemoryTTLSessionStore` (interface `SessionMemoryStore`) | Cache em memória com janela deslizante de 10 minutos (`600s`, 24 mensagens), hidratado automaticamente do SQLite após reinícios e pronto para troca por Redis. |

---

## 2. Arquitetura Multiagente (LangGraph)

O atendimento não é um chatbot monolítico. Ele é executado por um `StateGraph` compilado em `app/agents/graph.py` com estado tipado (`AgentState` em `app/agents/state.py`), nó central de roteamento (`orchestrator.py`), oito agentes especializados e nó terminal de escalonamento humano (`human_handoff.py`).

```mermaid
flowchart TD
    Start((START)) --> Orch["Orchestrator Agent\n(Intenção + Continuidade 10 min)"]

    Orch -->|Preços, carrinho, reserva, down-sell| Sales["Sales Agent"]
    Orch -->|Especificações, comparação, imagem| Prod["Product Agent"]
    Orch -->|Estoque SQL + PDFs RAG| Inv["Inventory Agent"]
    Orch -->|Agenda exclusiva 2h + calendário| Deliv["Delivery Agent"]
    Orch -->|Defeito / troca| Exch["Exchange Agent"]
    Orch -->|Vagas, DISC e Eneagrama| Rec["Recruitment Agent"]
    Orch -->|Campanhas sazonais| Comm["Communication Agent"]
    Orch -->|Horários, endereço, Fidelidade| Inst["Institutional Agent"]
    Orch -->|Reclamação grave / pedido humano| Handoff["Human-in-the-Loop"]

    Sales -->|Normal| EndNode((END))
    Sales -->|Exceção / limite de iteração| Handoff
    Prod --> EndNode
    Inv --> EndNode
    Deliv --> EndNode
    Deliv -->|Exceção| Handoff
    Exch -->|Sempre registra protocolo e escala| Handoff
    Rec --> EndNode
    Comm --> EndNode
    Inst --> EndNode
    Handoff --> EndNode
```

### Controle de Execução e Segurança de Ferramentas

1. **Allowlist por Agente (`AGENT_TOOL_PERMISSIONS` em `app/tools/registry.py`)**:
   - Cada agente enxerga e só pode executar as ferramentas do seu domínio. Por exemplo, o `Institutional Agent` recebe `TOOL_PERMISSION_DENIED` se tentar invocar `add_to_cart` ou `schedule_delivery`.
2. **Backend como Autoridade de Escrita**:
   - O Gemini solicita chamadas de função, mas a execução ocorre exclusivamente em `execute_authorized_tool()`, que valida o payload com Pydantic v2 (`app/tools/schemas.py`) e delega para `app/services/operations_service.py` ou `cart_service.py`.
3. **Prevenção de Ciclos Infinitos**:
   - Tanto o loop interno de tool calling (`max_tool_rounds=4` em `app/agents/base.py`) quanto o grafo LangGraph (`iteration_count` vs. `max_iterations=6` em `app/agents/graph.py`) possuem teto explícito; exceder o limite força encerramento seguro ou escalonamento humano.
4. **Continuidade Conversacional**:
   - Em mensagens curtas de acompanhamento (ex.: *"quero reservar"*, *"adiciona 2 no carrinho"*, *"tem em estoque?"*), o `Orchestrator` consulta a memória de trabalho (`last_agent`, `recent_entities`) dentro da janela de 10 minutos para manter o cliente no agente correto sem perder o produto em discussão.

---

## 3. Pipeline RAG e Busca Híbrida

O pipeline em `app/rag/` foi projetado para suportar desde manuais curtos até catálogos extensos (testado em produção local com PDF real de 117 páginas / 347 chunks) sem estourar limites de cota ou abrir brechas de Prompt Injection.

```mermaid
sequenceDiagram
    actor Admin
    participant API as Admin RAG API
    participant Loader as document_loader.py
    participant Split as text_splitter.py
    participant Emb as RateLimitedEmbeddings
    participant FAISS as FaissVectorStoreManager
    participant DB as SQLite (documents)

    Admin->>API: POST /api/v1/admin/documents/upload (PDF)
    API->>API: read_upload_bounded (max 10MB) + magic bytes %PDF-
    API->>Loader: Valida SHA-256 (evita duplicata) e extrai páginas via PyPDFLoader
    Loader->>Split: RecursiveCharacterTextSplitter (chunk=1000, overlap=200)
    Split->>Emb: Envia em lotes de 20 chunks (pausa 1.5s + retry backoff 429)
    Emb-->>FAISS: Vetores 3072-dim (models/gemini-embedding-001)
    FAISS->>FAISS: Salva index.faiss + index.pkl + selo HMAC index.integrity.sha256
    FAISS->>DB: Atualiza status=indexed, page_count, chunk_count
    API-->>Admin: 201 Created (metadados + total de vetores)
```

### Decisões Críticas no RAG

- **Busca Híbrida (`vector_store.py`)**: PDFs de estoque em formato tabular (`NOME | QTD | PRECO`) sofrem degradação quando buscados apenas por distância vetorial em catálogos com milhares de linhas. O `FaissVectorStoreManager` combina a busca semântica do FAISS com um reforço lexical normalizado (sem acentos, ignorando stopwords) sobre o docstore local, elevando drasticamente a precisão em nomes exatos de produtos e SKUs.
- **Integridade antes da Desserialização (`index.integrity.sha256`)**: O `FAISS.load_local` do LangChain utiliza `pickle` para metadados do docstore. Antes de carregar do disco, `FaissVectorStoreManager._verify_disk_integrity()` valida um HMAC-SHA256 assinado com `SECRET_KEY`; qualquer adulteração local aborta a carga.
- **Isolamento contra Prompt Injection (`retriever.py` + `chains.py`)**: Todo trecho recuperado passa por `sanitize_untrusted_chunk()` e é encapsulado em `<untrusted_document_context>...</untrusted_document_context>`, instruindo o modelo a tratar documentos externos estritamente como dados.
- **Primitivas LCEL Reais (`chains.py`)**: O pipeline utiliza `PromptTemplate`, `ChatPromptTemplate`, `RunnablePassthrough`, `RunnableParallel`, `RunnableLambda`, `RunnableSequence`, `StrOutputParser` e `JsonOutputParser` com responsabilidades distintas (formatação de fonte, recuperação paralela, resposta em prosa e resposta estruturada auditável para o console administrativo).

---

## 4. Pipeline Multimodal Desacoplado

Todos os recursos multimodais em `app/multimodal/` expõem contratos `Protocol` independentes de provedor:

- **Visão (`vision.py`)**: Validação por magic bytes (`PNG`, `JPEG`, `WEBP`), análise visual pelo Gemini para extrair palavras-chave/materiais e roteamento direto ao `Product Agent` para busca de similares no catálogo.
- **Áudio de Entrada — STT (`audio_stt.py`)**: Gravação direta pelo microfone do dispositivo (`MediaRecorder`), validação de cabeçalho binário (`WAV`, `MP3`, `OGG`, `WEBM`, `M4A`, `MP4`), normalização de MIME com codecs, transcrição via Gemini e resposta em texto limpo pelo agente correspondente.
- **Áudio de Saída — TTS (`audio_tts.py`)**: Geração local de resposta falada em `.wav` com proteção contra injeção de flags (`--` em subprocessos), validação estrita de nome de arquivo contra path traversal no download e interface pronta para troca por APIs neurais de voz.

---

## 5. Modelo de Dados Operacional (19 Entidades)

O banco operacional em `app/database/models/` separa claramente autenticação, catálogo, comércio, operações departamentais e rastreabilidade de IA:

```mermaid
erDiagram
    USERS ||--o| CUSTOMERS : "perfil"
    USERS ||--o{ CARTS : "possui"
    USERS ||--o{ ORDERS : "realiza"
    CATEGORIES ||--o{ PRODUCTS : "agrupa"
    PRODUCTS ||--|| INVENTORY : "estoque oficial"
    CARTS ||--o{ CART_ITEMS : "contem"
    PRODUCTS ||--o{ CART_ITEMS : "item"
    ORDERS ||--o{ ORDER_ITEMS : "itens imutaveis"
    PRODUCTS ||--o{ RESERVATIONS : "reservado"
    CUSTOMERS ||--o{ RESERVATIONS : "solicita"
    CUSTOMERS ||--o{ DELIVERIES : "agenda"
    CUSTOMERS ||--o{ EXCHANGE_REQUESTS : "abre troca"
    PRODUCTS ||--o{ EXCHANGE_REQUESTS : "produto"
    CONVERSATIONS ||--o{ MESSAGES : "historico"
    CONVERSATIONS ||--o{ HUMAN_HANDOFFS : "escalona"
    CUSTOMERS ||--o{ CONVERSATIONS : "conversa"
```

Entidades adicionais independentes: `candidates` (pré-entrevista + perfis DISC/Eneagrama), `campaigns` (campanhas sazonais preparadas), `documents` (controle de hash SHA-256, status de vetorização e quantidade de páginas/chunks) e `revoked_tokens` (persistência de tokens `jti` revogados no logout).

---

## 6. Confiabilidade, Concorrência e Segurança

| Camada | Mecanismo Implementado | Localização no Código |
| :--- | :--- | :--- |
| **Resiliência de IA** | Lotes de 20 embeddings com pausa de `1.5s`, backoff exponencial para HTTP `429` e fallback determinístico caso a API do Gemini esteja indisponível. | `app/rag/embeddings.py`, `app/agents/base.py` |
| **Integridade de Estoque & Checkout** | Trava atômica no carrinho (`active -> converting`), baixa condicional SQL (`available - reserved >= qty`), `CHECK (quantity_reserved <= quantity_available)` e suporte a `Idempotency-Key`. | `app/services/order_service.py`, `app/services/operations_service.py`, `app/database/models/catalog.py` |
| **Agenda de Entregas** | Janelas exclusivas de 2 horas (`08h`–`18h`) com índice único parcial `uq_deliveries_active_slot_start` no banco e sanitização de PII na consulta pública. | `app/services/operations_service.py`, `app/database/models/operations.py`, `app/routes/chat.py` |
| **Concorrência SQLite & Backup** | `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`, permissão `0o600` e utilitário `scripts/backup_sqlite.py` WAL-safe com verificação de restore. | `app/database/session.py`, `scripts/backup_sqlite.py` |
| **Autenticação & Sessão** | Hash `scrypt` com salt aleatório de 16 bytes, token HMAC-SHA256 com `jti` único, cookie `HttpOnly` + `SameSite=Lax` e revogação persistida em SQL (`revoked_tokens`). | `app/services/security.py`, `app/routes/auth.py`, `app/database/models/users.py` |
| **Defesa Web & API** | Middleware CSRF (`Origin` vs. `Host` + bloqueio de `Origin: null`), rate limiter sliding-window com poda de memória (`429` + `Retry-After`), CSP restrita, `Permissions-Policy` com `microphone=(self)`, leitura limitada de uploads (`64 KiB` streaming + `run_in_threadpool`), BOLA/IDOR no chat/agenda e filtro de segredos em logs/saídas de IA. | `app/main.py`, `app/agents/ai_security.py`, `app/services/upload_security.py`, `app/logging_config.py` |
