# AKITEM AI Commerce — Ecossistema Multiagente de IA para Varejo

Sistema desenvolvido originalmente para resolver um gargalo real de uma loja física com mais de 5.000 produtos: entre 30 e 40 mensagens diárias no WhatsApp ficavam sem resposta rápida porque a equipe atendia o balcão ao mesmo tempo. Este repositório reúne a reconstrução modular em **Python**, **FastAPI**, **LangGraph**, **LangChain** e **Google Gemini**, preservando as regras de operação do varejo com simuladores locais para execução sem serviços pagos.

<p align="center">
  <img src="docs/animations/akitem_tour.gif" alt="Demonstração animada do AKITEM AI Commerce" width="880" />
</p>

## Evolução do Projeto e Minha Atuação

A concepção da arquitetura, o levantamento das regras da loja e a implementação inicial do **Orquestrador**, dos fluxos base em **LangChain** e dos **agentes centrais** foram feitos manualmente por mim (além do protótipo anterior no n8n). Depois disso, usei ferramentas de IA para acelerar a expansão e o refinamento de módulos auxiliares, rotas, testes e interface, contando também com o **MCP do Figma** na vitrine e no dashboard. Todas as entregas passaram pela minha revisão técnica e validação em [AUDITORIA.md](AUDITORIA.md).

| Fase | Canal e IA | Dados e Memória | Escopo |
| :--- | :--- | :--- | :--- |
| **Protótipo inicial** | `n8n` + `Evolution API` | `Qdrant` (busca) + `Redis` (memória) | Prova de conceito para validar atendimento no WhatsApp com o gestor. |
| **Operação na loja** | Núcleo em `Python` + `Evolution API` | Estrutura anterior apoiada em `Firestore` | WhatsApp em produção para vendas, reservas no balcão, trocas, entregas e recrutamento (sem vitrine web pública). |
| **Reconstrução pública** | `FastAPI` + `LangGraph` + `LangChain` + `Gemini` | `SQLite` (WAL, `SQLAlchemy 2.0`) + `FAISS` local + `InMemoryTTLSessionStore` | E-commerce completo, widget simulado de WhatsApp (texto, foto e microfone) e painel `/admin` com métricas demonstrativas fictícias. |

O sistema não está ativo na empresa atualmente por decisão administrativa: o gestor encerrou os contratos de marketing (Instagram e Google Ads) para cortar custos; sem entrada contínua de tráfego, as vendas caíram e os servidores não foram renovados cerca de um a dois meses depois. O uso demonstrativo do case possui autorização prevista em contrato.

## Regras de Negócio e Arquitetura Multiagente

<p align="center">
  <img src="docs/animations/fluxo_multiagente.svg" alt="Fluxo animado do ecossistema multiagente AKITEM" width="900" />
</p>

- **Por que sem pagamento online:** Em reuniões de levantamento com o gestor e os colaboradores da loja, foi informado que a maioria dos compradores tinha perfil acima de 35 a 40 anos e preferia pagar na retirada. Por preferência do gestor, integrações como **Asaas** e **Stripe** ficaram fora do fluxo; o sistema captura nome e item para o estoque separar o pedido e concluir no balcão.
- **Orquestrador e memória de 10 minutos:** Um `StateGraph` (`LangGraph`) separa interpretação de linguagem (LLM) da execução de regras no backend (`operations_service.py` e `cart_service.py`). O contexto recente usa armazenamento híbrido: um cache quente em memória RAM (`InMemoryTTLSessionStore`, implementado sobre o contrato `SessionMemoryStore` para troca direta por Redis) mantém até **24 mensagens**, último agente e entidades recentes com **TTL deslizante de 10 minutos (`600s`)** renovado a cada interação. O histórico durável fica no **SQLite** (`conversations` e `messages`), permitindo reidratar automaticamente os últimos 10 minutos em caso de reinício do processo e descartando assunto expirado após inatividade.
- **Separação SQLite vs. FAISS (vs. Firestore original):** Enquanto a estrutura anterior usava **Firestore** na nuvem para dados e documentos, esta reconstrução separa explicitamente o **SQLite** (fonte única para saldo de `inventory`, pedidos, reservas, agenda e metadados em `documents`) do **FAISS** em disco, que indexa somente chunks de PDFs (`PyPDFLoader` + `RecursiveCharacterTextSplitter`) para **RAG**. Embeddings rodam em lotes de 20 blocos com pausa/backoff contra erro `429` e busca híbrida (vetorial + lexical sem acentos) para catálogos tabulares (validado localmente em PDF de 117 páginas e 347 vetores).
- **Vendas, saudações e down-sell:** Saudações ou imagens casuais ("Bom dia", figurinhas) recebem resposta natural sem forçar venda. Em consultas comerciais sem fechamento, item esgotado ou após 2 minutos de inatividade, o backend sugere até duas alternativas similares mais baratas em estoque.
- **Trocas e recebimento:** O fluxo de trocas exige nome, produto, fotos, número do pedido e forma de pagamento, além de embalagem intacta e Nota Fiscal para perícia na loja. O recebimento de fornecedores exige empresa, entregador, Nota Fiscal e agenda exclusiva de **2 em 2 horas** (`08h–18h`) bloqueada no banco contra colisões.
- **Recrutamento, vieses e LGPD:** A pré-entrevista registra nome, idade opcional e relato de estoque/vendas na tabela `candidates` (`SQLite`), acessível apenas no `/admin` autenticado (`require_admin`) e sem compartilhamento externo. A leitura preliminar de **DISC** e **Eneagrama** usa heurística de palavras-chave apenas como anotação inicial para apoiar o gestor: **não serve para pontuação, ranking, classificação eliminatória nem decisão automatizada**, exigindo análise humana por critérios objetivos do cargo para evitar vieses (inclusive etários ou linguísticos). Para uso contínuo em produção, o fluxo depende de definição formal de finalidade, base legal, transparência ao candidato e política de retenção dos dados.

## Telas do Projeto (Apresentação em Slides)

<p align="center">
  <img src="docs/animations/telas_apresentacao.gif" alt="Apresentação das telas do AKITEM AI Commerce em slides 16:9" width="880" />
</p>

<details>
<summary>Abrir os 5 prints individuais em alta resolução (todos padronizados em 1280×720)</summary>

| Vitrine Pública (`01/05`) | Atendimento Natural (`02/05`) |
| :---: | :---: |
| ![Vitrine pública da loja AKITEM](docs/screenshots/vitrine_produtos.png) | ![Resposta cordial a saudação sem oferta indevida](docs/screenshots/chat_natural.png) |
| **Consulta e Reserva (`03/05`)** | **Dashboard Comercial (`04/05`)** |
| ![Busca de produto no estoque com opção de reserva](docs/screenshots/whatsapp_chat.png) | ![Métricas simuladas e acompanhamento operacional no painel](docs/screenshots/admin_dashboard.png) |

**Base Vetorial e Upload de PDF (`05/05`)**

![Área de envio e reindexação de PDFs no FAISS](docs/screenshots/admin_vetores_upload.png)

</details>

## Confiabilidade, Segurança e Testes

- **Concorrência e idempotência:** Baixa de estoque e reserva usam `UPDATE` condicional atômico e `CheckConstraint` no SQL; entregas utilizam índice único parcial na janela de 2 horas. O **checkout simulado** (sem cobrança financeira real) suporta `Idempotency-Key` combinado com trava atômica de status do carrinho e índice único no banco para evitar **pedidos duplicados ou dupla baixa de estoque** em reenvios da requisição.
- **Defesas de aplicação e IA:** Autenticação com hash `scrypt` + tokens HMAC revogáveis em SQL (`revoked_tokens`), verificação CSRF de `Origin`, rate limiter por janela deslizante, isolamento anti-prompt-injection (`<untrusted_document_context>`), limite de 2.000 caracteres na entrada do chat (`422`), decodificação de payloads ofuscados em binário, hexadecimal e Base64 em `ai_security.py`, selo HMAC-SHA256 antes de carregar `pickle` do FAISS e bloqueio explícito com erro de `API KEY` quando `GOOGLE_API_KEY` não está configurada.
- **Redução de risco e limitações:** As correções da auditoria em [AUDITORIA.md](AUDITORIA.md) reduzem riscos operacionais e de concorrência, **sem garantir ausência absoluta de falhas**. Limitações conhecidas para escala multi-instância: memória de 10 min e rate limiter residem em RAM por processo (substituir por Redis em múltiplos workers), esquema gerenciado sem Alembic e busca de catálogo `LIKE` antes de FTS5.
- **Testes e Pentest de Prompt Injection (`tests/`):** Suíte com **112 testes automatizados** (`Pytest` + `HTTPX`) em banco SQLite isolado por execução, cobrindo concorrência de estoque/entregas, RBAC `/admin`, segurança de uploads, RAG, inicialização zerada sem dados demo, erro explícito de `API KEY` e multiagentes (com stubs determinísticos para chamadas pagas do Gemini). Também validei a resistência contra prompt injection usando payloads em binário e hexadecimal baseados no meu projeto [E.V.O.N](https://github.com/euojeffoliver/E.V.O.N), cobrindo desde o bloqueio de tamanho na borda HTTP até a detecção de trechos ofuscados antes do LLM, somados a testes manuais no navegador com áudio real e catálogo em PDF.

## Tecnologias e Execução Local

- **Backend e Dados:** Python 3.12, FastAPI, Uvicorn, Pydantic v2, SQLite com WAL utilizando SQLAlchemy 2.0 e uma camada de persistência estruturada para facilitar uma futura migração para PostgreSQL, além de scripts de limpeza ([reset_clean.py](scripts/reset_clean.py)) e backup ([backup_sqlite.py](scripts/backup_sqlite.py)).
- **IA e RAG:** LangGraph, LangChain (LCEL e Tool Calling), Google Gemini (`ChatGoogleGenerativeAI`, embeddings, visão e STT), PyPDFLoader, RecursiveCharacterTextSplitter e FAISS.
- **Front-end e Infra:** HTML5, CSS3, JavaScript, Jinja2, Pytest, HTTPX, Docker e [docker-compose.yml](docker-compose.yml).

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Defina `GOOGLE_API_KEY` no `.env` para ativar o chat IA, a busca/vetorização RAG e o processamento multimodal (sem uma chave válida, o chat e o RAG exibem erro explícito de `API KEY` sem fallback genérico). A aplicação sobe **100% zerada**, sem dados de teste, reservas ou catálogo pré-carregado. Com Docker: `docker compose up --build`.

- **Loja e chat:** `http://127.0.0.1:8000/` | **Cadastro/Login cliente:** `/login`
- **Admin:** `/admin/login` (primeiro acesso cria o administrador; ou defina `ADMIN_EMAIL` / `ADMIN_PASSWORD` no `.env`)
- **Testes:** `.venv/bin/pytest -q` | **Arquitetura detalhada:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

Desenvolvido por Jeff Oliveira
