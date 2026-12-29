# Segurança, AppSec e Privacidade — ALPHATRIX AI Commerce

Este guia reúne as defesas do **ALPHATRIX AI Commerce**. A revisão interna usou o OWASP Top 10, o OWASP API Security Top 10 e o MITRE ATT&CK como roteiro. Os testes reduzem o risco, mas não substituem uma auditoria externa antes de receber pagamentos reais. Os ataques da última revisão estão em [`test_owasp_mitre.py`](../tests/test_owasp_mitre.py), e o [`test_strange_input.py`](../tests/test_strange_input.py) manda dados sem sentido para todas as rotas da API.

---

## 1. Autenticação, Sessões e 2FA Multi-Worker

- **Senhas:** `scrypt` (`N=16384, r=8, p=1`) com salt aleatório de 16 bytes e comparação em tempo constante.
- **Tokens de sessão:** assinados via HMAC-SHA256 com `jti` único, claim `auth_ver` (invalidado automaticamente ao trocar senha ou rotacionar 2FA) e revogação persistida em SQL (`revoked_tokens`). Cookies usam `HttpOnly`, `SameSite=Lax` e `Secure` em produção.
- **Cliente entra com senha e código do WhatsApp:** quem compra pelo celular não consegue ler um QR Code na própria tela. Se o WhatsApp da loja estiver fora do ar, o código vai para o e-mail da conta, quando há SMTP. Sem os dois, só entra direto quem ainda não confirmou o número; conta confirmada nunca abre só com a senha. Cliente que já usava o autenticador continua com ele.
- **Cadastro em massa:** depois de 30 números novos em 10 minutos, a loja para de escrever para números não confirmados.
- **2FA do painel (TOTP RFC 6238):** exigido para administradores e equipe, com QR Code SVG gerado localmente (`segno`) e 8 códigos de recuperação de uso único disponibilizados apenas via download `.txt` (nunca renderizados em texto claro na tela). A validação aceita códigos com ou sem hífen (`123456` ou `123-456`) e impede replay na mesma janela de 30s.
- **Login em etapas:** e-mail, senha e código em telas separadas, na loja e no painel. E-mail inexistente e senha errada dão a mesma resposta ("Login ou senha errado"). Senhas comuns, ou com o nome ou e-mail da pessoa, são recusadas.
- **Código pelo WhatsApp:** 6 dígitos, 10 minutos, uso único e 5 tentativas. O reenvio espera 60 segundos e tem limite de 5 por hora. O banco guarda só um HMAC do código, que não aparece no painel nem nos logs.
- **Esqueci a senha:** exige o código do WhatsApp e, de quem usa o autenticador, também o 2FA. Troca só a senha, avisa a pessoa e encerra as sessões abertas. A resposta é igual para qualquer e-mail. A conta de administrador fica fora: usa chave de recuperação ou `scripts/recover_admin.py`. A tela de entrada não conta esses caminhos: a orientação vai só para o dono da conta, no aviso e no arquivo das chaves.
- **Redefinir acesso:** só administrador, com a aba Segurança e sistema aberta por 2FA (10 minutos) e um código novo a cada operação. Apaga senha e 2FA, encerra as sessões, avisa a pessoa e registra quem fez. Ver o telefone inteiro também fica registrado.
- **IA e acesso à conta:** a IA só orienta e abre um chamado. Ela não redefine contas nem envia códigos.
- **2FA na porta de Configurações:** entrar no painel não basta. Personalização, integrações, regras de venda e IA só respondem depois de um código novo, que vale 30 minutos e só na sessão que o digitou. A conferência é feita em cada rota, não só na tela, e um teste falha se uma rota nova ficar de fora. Criar conta da equipe, mudar permissão e ligar o WhatsApp de um gestor também passam por ela. Mercado Pago e Segurança e sistema pedem mais um código próprio. Bloquear revoga o acesso no servidor na hora.
- **Bloqueio progressivo compartilhado no Redis (2+ workers):** tentativas inválidas de login/2FA aplicam espera progressiva (`3 erros = 30s`, `5 erros = 1 min`, `10+ erros = 5 min`). Em `APP_ENV=production`, o backend **falha fechado** (`ConfigurationError` / `ExternalServiceError`) caso o Redis esteja ausente ou indisponível; o fallback em memória existe apenas em desenvolvimento e testes.
- **Limite conhecido:** a espera do login vale para o e-mail, venha de onde vier. Isso segura quem troca de IP, mas deixa alguém atrasar a entrada de uma conta errando a senha dela de propósito.

---

## 2. Autorização, Canais e Pagamentos

- **RBAC e proteção anti-BOLA/IDOR:** carrinhos, pedidos, sessões de chat, consultas de reserva (com máscara de PII para não-titulares) e agendamentos/reagendamentos de entregas validam titularidade ou permissão administrativa no backend.
- **Isolamento de canais:** sessões externas (`wuzapi_*`, `meta_*`, `evo_*`, `ig_*`) são bloqueadas (`403`) no chat web público.
- **Webhooks autenticados e idempotentes:** verificação de segredo/assinatura HMAC (Wuzapi, Meta `X-Hub-Signature-256`, Mercado Pago `x-signature`) + tabela `webhook_processed_events` com constraint única `(provider, event_id)`.
- **Pagamentos seguros:** simulações de pagamento são bloqueadas (`422`) em `APP_ENV=production`; a reconciliação do Mercado Pago valida vendedor, ambiente, valor e moeda (`BRL`) contra o pedido antes de marcar como pago.
- **Desconto de campanha:** só administrador, com código 2FA novo para ir ao ar ou mudar, e auditoria do percentual, prazo e limite. O cupom é pessoal, com código aleatório: na conta de outra pessoa, a resposta é a mesma de um código que não existe. O servidor confere campanha, dono e limite ao gravar o pedido.
- **Estorno:** só administrador, com um código 2FA novo por operação, valor limitado ao que foi pago, auditoria e aviso ao dono.
- **API oficial do WhatsApp:** só administrador, com código 2FA novo para conectar ou ligar. Token e App Secret são conferidos com a Meta, cifrados e nunca voltam para a tela.
- **Assistente do painel:** só administrador, com limite de requisições. A IA monta a proposta e quem grava é o administrador.
- **Link da equipe de vendas:** assinado (HMAC) por pedido, pessoa, telefone e prazo de 7 dias. O link sozinho não mostra dados: exige um código enviado ao número cadastrado, que vale 10 minutos e uma vez, com 5 tentativas e 3 envios por hora. O servidor aceita só avançar a situação; cancelar e estornar ficam no painel. Pessoa pausada, removida ou com outro número perde o acesso na hora. Cada acesso, código errado e mudança fica na auditoria, e a assinatura não aparece nos logs do sistema. Quem pegar o celular desbloqueado da pessoa consegue entrar.
- **Link do atendimento humano:** usa a mesma assinatura e o mesmo código do link de vendas, com cookie próprio, e vale para um atendimento e uma pessoa. Só quem assumiu lê a conversa e responde. O telefone do cliente aparece só no painel do administrador. O resumo passa por um filtro que esconde telefone, e-mail, documento, cartão e link antes de ir ao celular pessoal, mas não reconhece todo dado escrito por extenso.
- **Link do entregador:** assinado por pedido e por pessoa (HMAC), vale 30 dias e cai se ela for pausada ou se a loja escolher outra. Mostra só o necessário para a entrega e abrir a página não muda nada; é preciso tocar no botão.

---

## 3. Hardening Web, Infraestrutura e Logs sem PII

- **Defesas HTTP:** `Content-Security-Policy` estrita, sandbox para SVG, sanitização de tokens de tema contra CSS Injection, proteção CSRF (`Origin` / `Sec-Fetch-Site` / `Referer` / `Host`), validação anti-SSRF em URLs Wuzapi (bloqueando metadados cloud, link-local, IPv6 mapeado e IPs ofuscados) e páginas de erro amigáveis sem expor códigos HTTP internos.
- **Pedidos grandes demais:** o servidor para de ler assim que o envio passa do maior arquivo aceito mais 1 MB (32 MB no aviso do Wuzapi). A agenda e a busca públicas têm limite por IP, e ver o carrinho vazio não grava nada no banco.
- **Índice dos PDFs sem pickle:** textos em JSON e selo HMAC, conferido antes de abrir. O formato antigo só é lido com os dois tipos que o índice usa.
- **Contêineres sem privilégio:** a loja, o worker e a migração rodam sem root, sem capacidades do Linux e sem poder ganhar novas.
- **Criptografia de segredos em repouso:** tokens de Wuzapi, API oficial do WhatsApp, Google Calendar, Mercado Pago e segredos TOTP são cifrados com **Fernet**. Em produção, use uma chave própria em arquivo (`DATA_ENCRYPTION_KEYS_FILE`), separada da `SECRET_KEY` e com rotação; sem ela, a chave é derivada da `SECRET_KEY`.
- **Telefones cifrados no banco:** os campos de telefone e as conversas que os contêm usam AES-SIV, que ainda permite a busca pelo número completo (parte do número não encontra). Perder a chave significa perder os telefones. Quem copiar o servidor inteiro, com a chave junto, consegue ler: por isso guarde a chave fora do banco e dos backups. Backups feitos antes da conversão continuam com os telefones abertos.
- **Conta recebedora do Mercado Pago:** trocar de conta em produção exige 2FA novo, avisa o dono por e-mail e só vale 24 horas depois do aviso. O destino do alerta fica no servidor, fora do alcance do Admin. O dono cancela pelo link do e-mail, sem login. A troca é descartada se a senha ou o 2FA de quem pediu mudar.
- **Isolamento entre clientes:** cada loja tem servidor, banco, `SECRET_KEY`, chave de criptografia e aplicação do Mercado Pago exclusivos. Nunca reutilize esses valores entre lojas.
- **Log original selado (`app/core/event_log.py`):** cada linha leva um HMAC encadeado com a anterior, e o painel mostra se uma linha foi mudada, tirada ou trocada. Só abre com o 2FA de Segurança e sistema. Limite: apagar o fim ou o arquivo inteiro não aparece, e quem tem o `SECRET_KEY` pode refazer o selo.
- **Limite conhecido:** o log de auditoria não tem rota de edição, mas quem acessa o banco diretamente pode alterá-lo.
- **Logs sem credenciais nem PII (`app/logging_config.py`):** `SensitiveDataFilter` e `redact_sensitive_text` removem chaves API, tokens `Bearer`, senhas em URLs (`redis://`, `postgres://`), e-mails, CPFs, telefones BR/E.164 e JIDs do WhatsApp antes de emitir registros de log. Quebra de linha e caractere de controle saem como texto, para ninguém criar uma linha falsa.
- **Entradas no painel:** cada entrada e cada bloqueio por senha errada vão para a auditoria com o IP.

---

## 4. Segurança de IA e Privacidade (LGPD)

- **Prompt Injection:** camada multilíngue (PT/EN) em `app/agents/ai_security.py` e sanitização linha a linha de chunks de PDF em `app/rag/retriever.py`, combinadas com allowlist de ferramentas e validação de autorização no backend. Consulte a suíte de avaliação, taxas antes/depois e classes residuais em [AI_SECURITY_EVAL.md](AI_SECURITY_EVAL.md).
- **Minimização de dados no Recrutamento:** o fluxo de banco de talentos coleta apenas nome, contato opcional e experiência profissional — sem coleta de idade e sem classificação comportamental DISC ou Eneagrama (removidos do modelo, prompts, UI e dados legados via migration `0008`).
- **Chaves de IA (Google, OpenAI e Anthropic):** salvas pelo painel com 2FA, conferidas com o provedor, cifradas no banco e exibidas só com os 4 últimos caracteres. São apagadas dos logs e das respostas da IA.
- **Troca de modelo:** exige administrador, teste aprovado nos últimos 30 minutos com a mesma chave e um código 2FA novo. O resultado do teste fica no servidor. Toda troca vai para a auditoria e avisa o dono.
- **Endereços fixos:** o painel não aceita endereço de provedor digitado, que permitiria desviar as conversas para outro servidor.
- **Privacidade:** antes de usar OpenAI ou Anthropic, o administrador aceita um aviso com o nome da empresa que vai receber as conversas. Na OpenAI, as conversas são enviadas com `store=false`.
- **Provedor fora do ar:** o sistema não troca de empresa sozinho. Pelo WhatsApp, o cliente vai para um atendente; no site, aparece o erro.
- **Medidor da IA:** guarda números, nunca o texto. A conversa vira um código irreversível.
- **Pesquisa na internet:** desligada por padrão; ligar exige um teste aprovado, aceitar o aviso e um código 2FA. Telefone, documento e e-mail saem da pergunta antes do envio, e respostas com preço, garantia ou sem fonte são descartadas.
- **Lembretes comerciais:** só para quem aceitou. Responder `SAIR` no WhatsApp cancela.

---

## 5. Repositório, CI e publicação

**Antes do commit e do envio.** O [`check_before_push.py`](../scripts/check_before_push.py) procura chaves, senhas do `.env` local e arquivos barrados pelo `.gitignore`, inclusive nas versões antigas. Ele mostra o arquivo e a linha, nunca o valor. Para rodar sozinho em cada commit e envio, ligue uma vez:

```bash
git config core.hooksPath .githooks
```

**A cada push e pull request** ([`ci.yml`](../.github/workflows/ci.yml)):

- Busca de segredos em todo o histórico, com o verificador do projeto e o Gitleaks. Os alarmes falsos já conferidos ficam em [`.gitleaks.toml`](../.gitleaks.toml), pelo valor exato.
- Análise dos próprios fluxos (zizmor), do código (Bandit e CodeQL) e das dependências (pip-audit).
- Migrações e testes completos, em SQLite e em PostgreSQL 16 com `pgvector`.
- Imagem Docker montada, ligada com PostgreSQL, com backup e restauração.

**Código de terceiros travado.** Ações do GitHub presas ao commit, pacotes Python com hash e imagens Docker com impressão digital. O Dependabot propõe a atualização depois de 7 dias; correção de segurança não espera. [`test_repository_security.py`](../tests/test_repository_security.py) falha se algo novo entrar solto.

**Publicação** ([`release.yml`](../.github/workflows/release.yml)). Uma etiqueta como `v1.0.0` repete o CI, espera a aprovação do dono e publica a imagem no GitHub com a origem assinada. Não substitui uma versão publicada e não entra em servidor: atualizar o cliente continua manual. Para conferir a origem:

```bash
gh attestation verify oci://ghcr.io/USUARIO/REPOSITORIO:v1.0.0 --repo USUARIO/REPOSITORIO
```

**O que só o dono liga, nas configurações do repositório no GitHub:**

| Onde | O quê |
| --- | --- |
| Advanced Security | Alertas do Dependabot, *secret scanning*, *push protection* e aviso privado de falhas. O CodeQL fica no modo do arquivo, não no padrão |
| Rules | Na `main`: pull request obrigatório, CI aprovado, sem *force push* e sem apagar. Nas etiquetas `v*`: sem mudar nem apagar |
| Actions | Ações presas ao commit, token só de leitura e aprovação para quem é de fora |
| Environments | `publicacao`: dono como revisor, só etiquetas `v*`, e a variável `PUBLICACAO_LIBERADA` com `sim` |
| Environments | `evals-ia`: dono como revisor, só a `main`, e as chaves de IA guardadas aqui |

**Encontrou uma falha?** Avise em particular pela aba *Security* do repositório, sem abrir uma *issue*.
