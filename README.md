# ALPHATRIX AI Commerce — Plataforma Multiagente de Vendas, Estoque e Atendimento

Em uma loja física com mais de 5.000 itens, o problema costuma aparecer no horário de pico: chegam de 30 a 40 mensagens por dia no WhatsApp enquanto a equipe atende o balcão, e venda parada significa receita perdida. Este projeto nasceu para resolver esse gargalo e evoluiu para o **ALPHATRIX AI Commerce (Retail Edition)** — um ecossistema em **Python**, **FastAPI**, **LangGraph**, **LangChain** e **Google Gemini** que une atendimento automatizado no WhatsApp, vitrine digital personalizável, controle de estoque com margem de segurança, pagamentos simulados em **Sandbox do Mercado Pago** e segurança auditada de ponta a ponta.

<p align="center">
  <img src="docs/animations/telas_apresentacao.gif" alt="Apresentação animada em slides 16:9 do ecossistema ALPHATRIX AI Commerce" width="900" />
</p>

<details>
<summary>Abrir os 8 slides individuais do ecossistema ALPHATRIX em alta resolução (1280×720)</summary>

| 01/08 — Vitrine Editorial & Studio Hero | 02/08 — Catálogo por Categorias & Chat IA |
| :---: | :---: |
| ![Vitrine Editorial ALPHATRIX & Studio Hero](docs/screenshots/01_vitrine_editorial.png) | ![Catálogo por Categorias e Chat Multiagente IA](docs/screenshots/02_catalogo_chat_ia.png) |
| **03/08 — Dashboard Executivo & Saúde Operacional** | **04/08 — Estoque: Foto, Voz & SKU Sequencial** |
| ![Dashboard Executivo ALPHATRIX](docs/screenshots/03_admin_dashboard.png) | ![Cadastro com Foto, Voz e SKU Sequencial](docs/screenshots/04_estoque_voz_sku.png) |
| **05/08 — Base Vetorial RAG (PDF + Margem -1)** | **06/08 — Integrações & WhatsApp (Wuzapi)** |
| ![Base Vetorial RAG com Margem de Segurança](docs/screenshots/05_base_pdf_rag.png) | ![Configurações de Integrações e WhatsApp Wuzapi](docs/screenshots/06_integracoes_wuzapi.png) |
| **07/08 — Roteamento por Setor & Entregadores** | **08/08 — Website Manager (2FA) & 9 Temas Fixos** |
| ![Roteamento WhatsApp por Setor e Entregadores](docs/screenshots/07_setores_entregadores.png) | ![Website Manager com 9 Temas Visuais Fixos](docs/screenshots/08_website_temas_2fa.png) |

</details>

## Como Nasceu, Evoluiu e Minha Atuação

Comecei validando o atendimento com o gestor em um protótipo rápido no **n8n** (`Qdrant`, `Redis` e `Evolution API`). Depois da aprovação, concebi a arquitetura e escrevi manualmente o núcleo inicial do **Orquestrador**, dos fluxos base em **LangChain** e dos **agentes centrais** em Python. Na sequência, usei IA como acelerador para expandir módulos auxiliares, testes e interface (com apoio do **MCP do Figma** na vitrine e no painel), mantendo minha revisão técnica e validação em cada etapa.

| Fase | Canal, Pagamentos e IA | Dados e Infra | Escopo principal |
| :--- | :--- | :--- | :--- |
| **1. Protótipo inicial** | `n8n` + `Evolution API` | `Qdrant` + `Redis` | Prova de conceito para validar triagem e consulta de catálogo no WhatsApp. |
| **2. Operação na loja** | Núcleo `Python` + `Evolution API` | `Firestore` | WhatsApp em produção para vendas, reservas de balcão, trocas, entregas e pré-triagem de vagas. |
| **3. Reconstrução pública** | `FastAPI` + `LangGraph` + `LangChain` + `Gemini` + `Wuzapi` | `SQLite` (`WAL`) + `FAISS` + memória TTL | Vitrine web multimodal (texto, foto e voz), 2FA obrigatório, pareamento WhatsApp por QR Code e boot zerado. |
| **4. ALPHATRIX Retail Edition** | `Wuzapi` + `Mercado Pago` (Sandbox) + `Gemini` | `PostgreSQL 16 + pgvector` + `Alembic` (`0001`–`0007`) + `Redis` + `S3/MinIO` | Arquitetura modular instalável por lojista (`CORE`, `RETAIL`, `THEMES`), painel `/admin` reorganizado, 9 temas fixos com Step-Up 2FA, RAG com margem (`-1`), despacho para entregadores e hardening AppSec. |

Hoje o sistema não está ativo na primeira loja por decisão administrativa: o gestor encerrou os contratos de tráfego pago (Instagram e Google Ads) para cortar custos; sem entrada contínua de clientes no WhatsApp, o volume caiu mesmo com elogios ao atendimento e os servidores não foram renovados. O uso demonstrativo possui autorização prevista em contrato.

## Visão de Negócio e Arquitetura Multiagente

<p align="center">
  <img src="docs/animations/fluxo_multiagente.svg" alt="Fluxo animado do ecossistema multiagente ALPHATRIX" width="900" />
</p>

Para quem olha resultado (CMO/CFO), a ideia é simples: o cliente recebe resposta rápida e natural, enquanto o estoque, os prazos e o dinheiro seguem travas rígidas do sistema. Para quem olha engenharia, o `StateGraph` (`LangGraph`) usa o LLM apenas para interpretar a conversa — toda decisão crítica roda de forma determinística no backend:

- **Memória curta de 10 minutos (`600s`):** Armazenamento híbrido (RAM local ou `Redis` + histórico SQL) que guarda até 24 mensagens por atendimento. Traduzindo: o agente não perde o fio se o servidor reiniciar e não mistura pedido antigo quando o cliente volta dias depois.
- **Reservas rápidas (TTL configurável) vs. Vendas no carrinho:** A reserva avulsa pelo chat segura **1 unidade real** para retirada no balcão sem exigir cadastro na largada (padrão de **5 minutos**, ajustável no `/admin`), envia lembrete perto do vencimento e devolve a peça ao estoque se expirar. Já compras pelo carrinho exigem login do cliente com 2FA.
- **Mercado Pago em Sandbox (pronto para produção):** Na primeira loja, o gestor preferiu retirada e pagamento no balcão pelo perfil do público (acima de 35–40 anos). Na versão **ALPHATRIX**, mantive a retirada na loja e integrei o **Mercado Pago** (`/admin/integrations/payments`). A conexão em tempo real é direta (OAuth2 + PKCE ou Access Token), mas **neste case usamos o Sandbox** para simular aprovações/recusas (PIX e cartão), devolução automática de estoque e disparos em tempo real para pós-venda, reservas, setores e entregadores — com trava que bloqueia qualquer simulação em `APP_ENV=production`.
- **Trocas, recebimentos e horário de Brasília:** O agente de trocas valida se o pedido realmente existe antes de abrir protocolo, agenda em horário oficial de Brasília (`America/Sao_Paulo`) e orienta embalagem original + Nota Fiscal. Fornecedores usam agenda exclusiva de **2 em 2 horas** (`08h–18h`) travada no banco contra conflitos.
- **Down-sell e pré-triagem de vagas (LGPD):** Saudações casuais recebem resposta natural; em item esgotado, o backend sugere até duas opções mais baratas em estoque. No recrutamento, os dados ficam restritos ao `/admin` e a leitura preliminar de **DISC/Eneagrama** serve apenas como anotação inicial para entrevista humana — nunca para pontuação, ranking ou eliminação automática.

## Painel Administrativo (`/admin`) e Pipeline RAG

O painel foi pensado para rodar bem no desktop e no celular do gestor, dividido em **quatro abas**:

1. **Dashboard:** Mostra faturamento, pedidos, clientes e saúde da operação em tempo real (`/api/v1/admin/health-overview`), nascendo zerado em toda nova instalação. Atualizar o status de um pedido já avisa o cliente no WhatsApp.
2. **Gestão de Estoque (`Produtos` | `Base PDF`):**
   - **Produtos:** Upload da foto no topo (com enquadramento centralizado na vitrine), botão de **microfone** para ditar a descrição por voz, gerador sequencial de **SKU** e revisão de título/descrição via Gemini sem deixar a IA alterar preço, saldo ou código. A vitrine pública agrupa os itens por categoria.
   - **Base PDF (RAG com trava `-1`):** O banco relacional (`SQLite WAL` local ou `PostgreSQL 16 + pgvector` em produção) é a fonte oficial de preço e saldo; o **FAISS** indexa apenas os textos dos PDFs enviados. A leitura aplica **margem de segurança automática (`-1` unidade)**: se o PDF mostra `10 unidades`, o atendimento informa `9`, preservando sempre uma peça extra contra atraso de baixa no balcão.
3. **Central de Solicitações:** Reúne reservas ativas, pedidos, entregas de fornecedores, protocolos de troca e banco de talentos.
4. **Configurações (`Geral` | `Integrações` | `Website`):**
   - **Geral:** Tempo de expiração das reservas avulsas e segurança 2FA da conta.
   - **Integrações (WhatsApp via Wuzapi + Entregadores):** Pareamento direto do WhatsApp da loja por QR Code com **Wuzapi** (`asternic/wuzapi`), sem API paga intermediária. Cada evento dispara uma mensagem limpa (texto direto, sem emojis) para o setor certo — **Vendas e Reservas**, **Trocas**, **Gestor de Recebimentos** e **Atendimento Humano** — e, separado abaixo, para até **3 Entregadores (`courier`)** apenas em vendas fechadas pelo carrinho. *(O card do Google Calendar segue marcado como Em desenvolvimento).*
   - **Website Manager (Step-Up 2FA):** Exige segunda confirmação 2FA para alterar nome da marca, slogan, logotipo, favicon e escolher entre **9 temas visuais fixos** com contraste e degradês calibrados. Pelo próprio WhatsApp vinculado, o gestor também opera o catálogo via **12 ferramentas determinísticas** e aprovação versionada (`DRAFT -> PUBLISHED`).

## Engenharia de Segurança, Hardening AppSec e Pentest de Prompt Injection

Eu (Jeff) venho estudando e praticando cibersegurança há bastante tempo, com base sólida e experiência prática auditando sistemas. Por isso, segurança aqui entrou desde a arquitetura — e não como ajuste de última hora:

- **Autenticação forte e 2FA em tudo:** Senhas com `scrypt`, tokens HMAC-SHA256 revogáveis em banco (`revoked_tokens`), rate limit no login e **2FA TOTP (RFC 6238)** obrigatório para clientes e admins (QR Code local + 8 códigos de recuperação disponíveis apenas por download `.txt`). Alterações visuais em **Configurações → Website** pedem **Step-Up 2FA** adicional.
- **Blindagem de canais, dados e pagamentos:** Bloqueio (`403`) contra sequestro de sessões externas no chat web, proteção anti-BOLA em carrinhos e reservas (com máscara de dados pessoais), trava no webhook **Wuzapi** contra grupos (`@g.us`) e canais (`@newsletter`), idempotência e locks atômicos no estoque/pedidos, e validação de valor/moeda (`BRL`) na reconciliação do Mercado Pago.
- **Defesas web e infraestrutura:** `Content-Security-Policy` estrita, sandbox para SVG contra XSS, sanitização de temas contra CSS Injection, validação anti-SSRF no cliente Wuzapi, proteção CSRF (`Origin`/`Sec-Fetch-Site`/`Host`), segredos de integrações criptografados com **Fernet** e páginas amigáveis de erro sem expor códigos HTTP internos.
- **Segurança de IA, RAG e pentest com E.V.O.N:** Nenhuma chave de exemplo ou dado real sobe no Git — tudo vem do `.env`, e sem `GOOGLE_API_KEY` válida o sistema devolve erro explícito de `API KEY`. Trechos de PDF entram isolados em `<untrusted_document_context>`, o índice FAISS valida assinatura `HMAC-SHA256` antes de carregar e testei resistência a prompt injection em binário e hexadecimal com minha ferramenta [E.V.O.N](https://github.com/euojeffoliver/E.V.O.N).
- **Testes automatizados (177):** A suíte (`Pytest` + `HTTPX`) valida regras de negócio, concorrência, MFA, Mercado Pago Sandbox, RAG (`-1`), Wuzapi e regressão das 14 correções de segurança (`SEC-001` a `SEC-014`). Testes reduzem risco, mas não garantem falha zero; `bandit` e `pip-audit` estão prontos em [deploy/ci/ci.yml](deploy/ci/ci.yml).

## Stack Tecnológica e Comandos Operacionais

- **Backend e Dados:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0, Alembic (`0001`–`0007`), SQLite `WAL` (local) e PostgreSQL 16 + `pgvector`, Redis 7 e S3/MinIO (produção em VPS).
- **IA e Integrações:** LangGraph, LangChain, Google Gemini, FAISS + busca híbrida, TOTP (`segno`), **Wuzapi** (`asternic/wuzapi`), **Mercado Pago** (Sandbox / OAuth2 + PKCE).
- **Front-end e Infra:** HTML5, CSS3, JavaScript, Jinja2, Docker ([deploy/docker-compose.prod.yml](deploy/docker-compose.prod.yml)), [Guia VPS](deploy/docs/INSTALL_VPS.md), [Backup/Restore](deploy/docs/BACKUP_RESTORE.md) e [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### 1. Instalação e execução completa (WhatsApp Wuzapi + Sandbox + RAG + Agentes)
```bash
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Defina sua GOOGLE_API_KEY no .env

# Sobe o ecossistema completo em 1 comando (baixa/compila o Wuzapi automaticamente via Go portátil ou Docker):
.venv/bin/python scripts/start_server.py
```

- **Vitrine e Chat:** `http://127.0.0.1:8000/` | **Login Cliente:** `/login`
- **Painel Admin:** `http://127.0.0.1:8000/admin/login` | **Conexão Mercado Pago Sandbox:** `/admin/integrations/payments`

### 2. Gestão de contas, MFA (2FA) e senhas (`scripts/recover_admin.py`)
```bash
# Listar todas as contas (admins e clientes)
.venv/bin/python scripts/recover_admin.py --list

# Listar apenas administradores (Linux/macOS)
.venv/bin/python scripts/recover_admin.py --list | grep -E "Role|admin"

# Listar apenas clientes (Linux/macOS)
.venv/bin/python scripts/recover_admin.py --list | grep -E "Role|customer"

# Resetar MFA (2FA) do administrador (gera novo QR Code no próximo login)
.venv/bin/python scripts/recover_admin.py --reset-2fa

# Resetar MFA (2FA) de um cliente específico
.venv/bin/python scripts/recover_admin.py --email cliente@exemplo.com --reset-2fa

# Resetar senha do administrador
.venv/bin/python scripts/recover_admin.py --email admin@exemplo.com --reset-password

# Resetar senha de um cliente específico
.venv/bin/python scripts/recover_admin.py --email cliente@exemplo.com --reset-password

# Reset completo de qualquer conta (MFA 2FA + senha juntos)
.venv/bin/python scripts/recover_admin.py --email conta@exemplo.com --reset-2fa --reset-password
```

### 3. Manutenção, limpeza pré-deploy e testes
```bash
# Zerar todos os dados locais antes de subir ao Git (banco, PDFs, vetores, uploads, Wuzapi e caches)
.venv/bin/python scripts/reset_clean.py

# Backup do banco SQLite local
.venv/bin/python scripts/backup_sqlite.py

# Rodar a suíte completa de testes automatizados
.venv/bin/pytest -q
```

Regra absoluta deste repositório: o sistema sempre sobe **100% zerado**, sem banco local, sem produtos fictícios, sem sessões de WhatsApp e sem chaves de API no código.

A maior lição prática aqui é direta: IA em operação comercial só funciona de verdade quando o modelo conversa bem na ponta, mas quem manda no dinheiro, no estoque e na segurança continua sendo engenharia determinística no backend.

Desenvolvido por Jeff Oliveira
