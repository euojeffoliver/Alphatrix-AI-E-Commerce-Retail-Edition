# Guia Operacional — Painel `/admin`, RAG, Wuzapi e Comandos

Este documento reúne os fluxos operacionais do **ALPHATRIX AI Commerce** movidos do `README.md` para consulta rápida de operação e implantação.

---

## 1. Estrutura do Painel Administrativo (`/admin`)

O painel é responsivo (desktop e mobile) e dividido em seis abas principais:

1. **Dashboard:** faturamento, vendas, clientes atendidos, conversas que viraram venda, gráfico SVG interativo e painel de saúde das integrações (`/api/v1/admin/health-overview`). Toda instalação limpa inicia zerada. Atualizar o status de um pedido dispara aviso opcional ao cliente via WhatsApp.
   - **Vendas realizadas:** só o que conta como venda no relatório. Reserva entra depois de paga.
   - **Clientes atendidos:** quem conversou ou comprou no período, cada pessoa uma vez. Conversa da equipe não conta. No chat do site, quem não entrou na conta é contado por conversa.
   - **Conversas que viraram venda:** de quem conversou no período, quantos compraram depois. A ligação é feita pela conta, pela reserva da conversa ou pelo telefone do WhatsApp. Quem conversa no site sem entrar na conta e compra depois não é ligado à compra, então o número real pode ser maior.
   - **Canal:** a venda é do WhatsApp quando nasceu de uma reserva feita na conversa. As outras são da loja online.
   - **Nota dos clientes:** média de todas as avaliações recebidas no período, inclusive as recusadas.
2. **Gestão de Estoque (`Produtos` | `Base PDF` | `Campanhas` | `Reposição e avaliações`):**
   - **Produtos:** upload de foto no topo, botão de microfone para ditar a descrição, gerador sequencial de SKU (`/products/next-sku`), ajuste rápido de saldo e revisão opcional de título/descrição via IA sem alterar preço, SKU ou estoque.
   - **Sob encomenda:** no cadastro do produto, marque **Vender sob encomenda quando o estoque acabar** e, se quiser, escreva o prazo estimado. Com estoque em zero, o cliente vê **Encomendar**, escreve o detalhe no chat (tamanho, cor) e paga pelo site. Exige o Mercado Pago conectado. Quando o estoque volta, a venda fica normal sem mexer em nada. Esse produto não entra no aviso de estoque baixo.
   - **Base PDF:** duas categorias. **Estoque e Catálogo** recebe a lista com o estoque inteiro (colunas nome, quantidade e preço); **Políticas e Regras** recebe troca, garantia e manuais. Ao enviar outra lista, o painel pergunta se ela substitui a anterior. A IA informa sempre 1 unidade a menos do que está na lista. Uma lista enviada antes de 26/12/2026 precisa de um clique em **Atualizar Leitura**.
   - **Campanhas:** **Colocar no ar** mostra a campanha em todas as páginas da loja, com qualquer tema: frase no topo, banner na página inicial, selo nos produtos e cores próprias. Só uma fica no ar por vez, e o último dia é opcional. O texto também pode ser copiado. O sistema não envia campanhas por mensagem.
     - **Campanha com desconto:** preencha **Desconto em tudo (%)**, **Último dia** e **Compras por cliente**. Vale para a loja inteira, por até 90 dias, e pede o código do autenticador para ir ao ar. Tirar do ar não pede código.
     - **Cupom do cliente:** o sistema cria um cupom para cada conta quando o cliente põe um produto no carrinho, e ele já entra sozinho no checkout. Quem não entrou na conta vê o convite para entrar.
     - **Fim da campanha:** no último dia, às 23h59 de Brasília, ou quando você tira do ar, o desconto para na hora. Pedido já feito mantém o preço até o prazo do pagamento.
     - **WhatsApp:** com limite de compras por cliente, ele precisa confirmar o número, então o WhatsApp da loja deve estar conectado. Sem isso, deixe **Compras por cliente** em branco.
     - **Uma campanha por data:** no ano seguinte, crie outra. Quem já usou o desconto de uma campanha não usa de novo na mesma.
     - **Reserva pelo chat:** não recebe o desconto da campanha. A IA orienta a comprar pelo site.
   - **Assistente:** botão no canto do painel, só para administradores. Envie a foto, escreva ou fale os dados do produto, peça uma alteração ou uma campanha, confira o cartão e salve.
3. **Pedidos (`Pedidos` | `Separação` | `Retirada` | `Relatório` | `Transações`):** situação de cada pedido, estorno com 2FA, lista para separar, conferência no balcão pelo número do comprovante e vendas por dia, produto e forma de pagamento. Em **Transações**, só para administradores, ficam os pagamentos online; o Dashboard mostra o resumo.
   - **Encomendas:** o pedido pago fica em **Aguardando fornecedor** e só anda depois de **Chegou na loja**. Se o fornecedor não tiver, use **Fazer estorno**. O estorno só soma no estoque o que já tinha chegado.
4. **Calendário:** semana dos recebimentos de fornecedores, com agendar, reagendar, cancelar e bloquear horário.
5. **Central de Solicitações (`Atendimentos` | `Trocas` | `Reservas` | `Fornecedores` | `Vagas`):** o que espera a equipe fica à vista e o que terminou fica em uma lista fechada. Reúne reservas avulsas ativas/expiradas, agenda de recebimento de fornecedores (janelas exclusivas de 2h, `08h–18h` horário de Brasília), protocolos de troca, escalonamentos humanos (`handoffs`) e banco de talentos (nome, contato e experiência profissional — sem idade, DISC ou Eneagrama).
6. **Configurações (`Personalização` | `Integrações` | `Regras de venda` | `IA` | `Segurança e sistema`):** pede o código do 2FA na entrada e fica liberada por 30 minutos, ou até clicar em **Bloquear**, no topo de qualquer uma das abas. O botão tranca tudo, inclusive Segurança e sistema. Toda mudança mostra o mesmo aviso, “Deseja continuar?”, e só acontece com o “Sim”.
   - **Segurança e sistema (`Saúde do sistema` | `Logs` | `Acessos`):** só o administrador abre, com 2FA, por 10 minutos. O funcionário vê no lugar **Minha conta**, com o próprio 2FA.
     - **Logs:** em **O que aconteceu**, cada aviso ou erro vira uma frase com a quantidade, o horário e o que fazer. **Ver linhas originais** abre os registros que geraram a frase. Em **Registro original** ficam todas as linhas, com filtro e busca. Se alguém mexer no arquivo, a tela avisa.
     - **Redefinir acesso:** ligue para o número do cadastro, confirme quem é e clique em **Redefinir**. A pessoa recebe um código no WhatsApp, usa no lugar da senha, cria outra senha e lê um QR Code novo. Se o WhatsApp da loja estiver fora, o código aparece uma vez na tela.
   - **IA, Acompanhamento:** mensagens atendidas, tempo de resposta, conversas que foram para uma pessoa, erros e o que o conferente corrigiu. **Ver passos** mostra por onde a mensagem passou. Embaixo ficam os avisos ao dono e por quanto tempo o passo a passo é guardado.
   - **Integrações (`WhatsApp` | `Pagamentos`):** os avisos automáticos ficam dentro de WhatsApp e valem para as duas conexões. Em Pagamentos, **Mercado Pago** (conta real ou sandbox) e **Conta simulada**; salvar credencial pede um código novo de 2FA. Inclui pareamento do WhatsApp da loja por QR Code (**Wuzapi**), **API oficial do WhatsApp (Meta)**, destinatários por setor, entregadores (`courier`), histórico de disparos com retry de outbox, **Mercado Pago (Produção Real com `Access Token` + `Public Key` + `Webhook Secret`, OAuth2 e Sandbox — protegido por blur + Step-Up 2FA)**.
   - **Personalização (`Empresa` | `Logotipo e ícone` | `Cores e tema` | `Atendimento`):** dados da empresa, logotipo (enviado ou criado com IA), ícone da aba e **9 temas**. **Pré-visualizar** abre a loja com o tema em uma janela, sem mudar nada; **Aplicar** muda de fato. Em Atendimento, a loja melhora o jeito da IA responder.
   - **Regras de venda:** cupons, frete por faixa de CEP, prazo das reservas (padrão 5 minutos), mensagens do pedido e lembretes automáticos.
   - **IA (`Visão geral` | `Tom das respostas` | `Acompanhamento` | `Funções da IA` | `Chaves` | `Preços e limite` | `Avançado`):** gasto por dia, função e empresa, modelo de cada função e chaves dos provedores. O que é salvo aqui vale mais que o `.env`.
     - **Tom das respostas:** Formal, Informal, Casual, Técnico ou Corporativo, com o prompt que a IA segue. Escreva à mão ou use **Gerar automático**, que gasta uma chamada de IA e só sugere. Vale na próxima resposta depois de **Publicar**, com 2FA ([detalhes](AGENTES.md#tom-das-respostas)).
     - **Funções:** conversa com clientes, imagens e logotipo, pesquisa na internet, áudios e leitura de PDFs. O Google é o padrão de todas; a OpenAI faz todas e a Anthropic faz conversa e pesquisa.
     - **Testar conversa:** escreva como cliente e veja como cada modelo responde, sem gravar nada na loja. O uso é cobrado na sua chave.
     - **Trocar modelo** (ou **Configurar**, nas outras funções): conecte a chave da empresa, escolha o modelo, clique em **Testar modelo** e confirme com o 2FA. O teste é uma chamada real e pode ser cobrado.
     - **Pesquisa na internet:** só liga depois de passar no teste. Trocar a chave da empresa desliga a pesquisa até um novo teste. O plano gratuito do Google não inclui pesquisa.
     - **Leitura de PDFs:** trocar o modelo lê todos os documentos de novo. A busca continua no modelo antigo até terminar.
     - **Imagens desligadas:** os botões somem e o servidor recusa o pedido. Se o modelo falhar, nenhum outro é usado no lugar.
     - **Modelo por agente:** quem não tem um próprio usa o geral da conversa.
     - **Voltar ao anterior:** pede só o 2FA, sem novo teste. Não vale para pesquisa e PDFs.
     - Com mais de um processo, os outros aplicam a troca na próxima volta da manutenção.

---

## 2. Roteamento WhatsApp via Wuzapi (`asternic/wuzapi`)

O número da loja é conectado via QR Code no painel `/admin → Configurações → Integrações`. A partir dele, o backend envia avisos em texto plano (sem emojis) para os responsáveis cadastrados:

| Evento / Setor | Chave `event_type` | Quando dispara |
| :--- | :--- | :--- |
| Vendas & Reservas | `sales_reservation` | Nova reserva avulsa pelo chat ou pedido de retirada na sacola |
| Setor de Trocas | `exchange` | Protocolo de troca aberto após validação de pedido real pago |
| Gestor de Recebimentos | `delivery_manager` | Novo agendamento, reagendamento ou cancelamento de fornecedor, e estoque baixo |
| Atendimento Humano | `human_handoff` | Cliente solicita humano ou reclamação crítica é escalonada |
| Entregadores (até 3) | `courier` | Pedido com entrega marcado "Em preparação" (nunca em retirada). Só o escolhido recebe |

O **cliente** também é avisado, no telefone do cadastro, quando o pagamento online é aprovado e quando o status do pedido muda no painel.

- **QR Code:** só aparece depois do clique em **Gerar QR Code**. Abrir a tela não gera nada.
- **Atendimento pela IA:** fica logo abaixo do QR Code e vale só para esta conexão.
  - **A IA responde quem escreve neste WhatsApp:** desligada, só saem avisos, códigos e vendas, e as conversas não são guardadas.
  - **Mensagem da equipe:** quem está cadastrado em Equipe ou Entregadores, mesmo pausado, não é atendido como cliente: a IA não responde, não abre atendimento humano e não guarda a mensagem. Vale também para a API oficial. Continuam funcionando a aprovação de produto por gestor verificado e o comando SAIR. Para testar a IA, escreva de um número que não esteja na lista.
  - **Entender fotos** e **Entender áudios:** usam os modelos escolhidos em Configurações > IA, separados do modelo da conversa, e gastam a chave da loja. Áudio vai até 5 minutos. Se estiver desligado ou não der para entender, a IA pede para o cliente escrever.
  - **Tempo de leitura (padrão 15 segundos):** espera o cliente parar de escrever e responde tudo junto. Cada mensagem recomeça a espera, até 2 minutos.
  - **Tempo de resposta (padrão imediato):** tempo mínimo entre começar a responder e enviar. O tempo que a IA leva já conta.
  - **Mostrar "digitando...":** aparece enquanto a resposta é preparada, e não aparece com a equipe atendendo.
- **Chat do site:** fica em Configurações > Personalização > Chat do site, só para o administrador, e vale só para o atendimento dentro da loja.
  - **Mostrar o chat na loja:** desligado, somem o chat e os botões que abrem ele, como Reservar. O servidor também recusa mensagens de páginas que já estavam abertas.
  - **Receber fotos** e **Receber áudios:** ligam e desligam separados. O áudio é gravado na hora, até 90 segundos.
  - **Tempo de leitura (padrão 5 segundos):** espera o cliente parar de escrever e responde texto, fotos e áudios juntos. Cada mensagem, e também continuar digitando ou gravando, recomeça a espera, até 2 minutos. Os botões prontos, como Reservar, não esperam.
  - **Tempo de resposta (padrão imediato):** tempo mínimo mostrando "digitando..." antes de a resposta aparecer, de 3 a 30 segundos. O tempo que a IA leva já conta.
  - **Cliente que sai da página durante a espera:** o texto é enviado e a resposta aparece quando ele volta ao chat. Foto e áudio que ainda não tinham sido lidos não vão junto.
  - **Oferecer um produto mais em conta:** quando o cliente pergunta de um produto e para de responder, a IA mostra uma opção mais barata, uma vez por produto. O tempo vai de 2 a 30 minutos (padrão 2).
- **Aviso que não saiu:** sem WhatsApp conectado ou sem destinatário no setor, o aviso fica guardado. Se isso for resolvido em até 24 horas, ele é enviado marcado como `AVISO ATRASADO`. Destinatário pausado não recebe.
- **Atendimento humano:** quando o cliente pede uma pessoa, cada cadastrado em Atendimento Humano recebe no próprio WhatsApp o nome do cliente, um resumo da conversa e um link só dele. O número do cliente não vai no aviso. Fora do horário da loja, o aviso espera a abertura.
  - **Responder pelo link:** na primeira vez, a página envia um código de 6 números ao WhatsApp cadastrado e libera o celular por 7 dias. Quem toca em **Assumir atendimento** fica com o cliente, e os colegas veem quem está atendendo. A resposta sai pelo número da loja. Se o cliente escrever com a tela fechada, a pessoa recebe outro aviso. O chat mostra só o cliente e a equipe: do que a IA respondeu, aparece apenas o resumo.
  - **Responder pelo painel:** Central de Solicitações, aba Atendimentos, **Abrir conversa**. O gestor também pode encerrar ou liberar o atendimento para outra pessoa.
  - **Quando a IA para:** no WhatsApp e no Instagram, assim que o cliente pede uma pessoa. No chat do site, quando alguém assume ou responde. Ela volta quando o atendimento é encerrado, ou depois de 5 horas sem resposta da equipe. O tempo muda em Regras de venda > Mensagens, de 2 a 12 horas. Pedido de troca não pausa a IA.
  - **Limites:** sem o domínio da loja configurado, o aviso sai sem link e orienta a responder pelo celular da loja. O que for respondido por esse celular não aparece na tela. Na API oficial, a resposta livre só é aceita até 24 horas depois da última mensagem do cliente.
- **Cancelar pedido no painel:** devolve os itens ao estoque se o pedido ainda não saiu para entrega, e não pode ser desfeito. O dinheiro só volta ao cliente quando você faz o **Estorno** na tela do pedido.
- **Domínio da loja:** fica em Configurações, Personalização, com 2FA, e entra nos links enviados pelo WhatsApp. Em produção vale o `APP_DOMAIN` da instalação e o campo aparece travado. Fora dela dá para usar o endereço local, que só abre no próprio computador, ou um túnel. Isso não muda o endereço usado pelo Mercado Pago, que continua em `PUBLIC_BASE_URL`.
- **Mensagens do pedido:** a confirmação da compra e o "pronto para retirada" saem sempre. "Saiu para entrega" e "entregue" vêm desligadas.
- **Link da equipe de vendas:** quem está cadastrado em Vendas & Reservas recebe, no aviso de pedido do site, um link próprio para mudar a situação sem entrar no painel. Na primeira vez, a página envia um código de 6 números ao WhatsApp cadastrado e libera o celular por 7 dias. O link vale 7 dias, abre só aquele pedido e não cancela nem estorna. Pausar ou remover a pessoa corta o acesso na hora. Sem o domínio da loja configurado, o aviso sai sem link. Reservas feitas na conversa e trocas ainda não têm esse link.
- **Quem mudou o pedido:** a janela do pedido no painel mostra o histórico com data, situação e pessoa.
- **Lembretes:** só saem com o WhatsApp conectado. Pix não pago e estoque baixo vêm ligados; carrinho abandonado e recompra vêm desligados e só vão para quem aceitou receber, entre 9h e 20h.

> **Proteção contra grupos:** o webhook `/api/v1/webhooks/wuzapi` descarta mensagens de grupos (`@g.us`), listas (`@broadcast`), canais (`@newsletter`), mensagens próprias (`IsFromMe`) e eventos de protocolo/sync.

### API oficial do WhatsApp (Meta)

Funciona junto com o QR Code. Na prática, use um número em cada um. Falta validar com uma conta real.

1. No painel da Meta para desenvolvedores, crie um aplicativo com o produto WhatsApp e adicione o número.
2. Gere um token permanente de usuário do sistema, com `whatsapp_business_messaging` e `whatsapp_business_management`.
3. Em **Configurações → Integrações → API oficial do WhatsApp**, informe Phone number ID, WABA ID, token, App Secret e um código 2FA. O sistema confere tudo com a Meta antes de salvar.
4. Copie o endereço e o código de verificação que aparecem ali, cadastre na Meta e assine o campo `messages`. A loja precisa estar em um endereço público com HTTPS.
5. Crie na Meta o modelo sugerido na tela, categoria utilidade. Depois de aprovado, informe o nome dele. A Meta pode pedir ajustes no texto ou recusar.
6. Escolha por qual canal saem os avisos e envie uma mensagem de teste.

- **Sem modelo aprovado**, avisos para quem não escreveu nas últimas 24 horas ficam na fila, com o motivo no histórico.
- **Carrinho abandonado e recompra** só saem pelo QR Code, porque a Meta trata esses textos como propaganda.
- **Respostas do atendente:** na API oficial não há o aplicativo comum do WhatsApp para responder. O atendente usa outro número ou uma ferramenta ligada à conta da Meta.
- **Atendimento pela IA:** tem ajustes próprios para fotos, áudios, tempo de leitura, tempo de resposta e "digitando...". Funcionam como os do QR Code, e um não muda o outro. Diferenças:
  - Não há a chave "A IA responde": para ela parar aqui, desligue a API oficial.
  - Com o "digitando...", a Meta também marca a mensagem do cliente como lida.
- **Desligar** é imediato e não pede 2FA. Ligar de novo pede.

---

## 3. Evolução do Projeto

| Fase | Canal, Pagamentos e IA | Dados e Infra | Escopo |
| :--- | :--- | :--- | :--- |
| **1. Protótipo na loja** | `n8n` + `Evolution API` | `Qdrant` + `Redis` | Agentes de vendas e reservas, trocas e entregas no WhatsApp. |
| **2. Operação na loja** | `Python` + `LangChain` + `LangGraph` + `Evolution API` | `Firestore` | Atendimento no WhatsApp da loja, ainda sem orquestrador. |
| **3. Reconstrução pública** | `FastAPI` + `LangGraph` + `LangChain` + `Gemini` + `Wuzapi` | `SQLite WAL` + `FAISS` | Orquestrador com agentes especialistas, vitrine web multimodal, 2FA obrigatório, pareamento WhatsApp por QR Code e boot zerado. |
| **4. ALPHATRIX Retail Edition** | `Wuzapi` + `Mercado Pago (Sandbox)` + `Gemini` | `PostgreSQL 16 + pgvector` + `Alembic (0001–0028)` + `Redis` + disco ou `S3` | Instalação dedicada por lojista, painel modular, 9 temas fixos, privacidade LGPD no RH e hardening AppSec. |

---

## 4. Comandos Operacionais e de Recuperação

### Execução completa local
```bash
.venv/bin/python scripts/start_server.py
```

Para testar no celular ou em outro computador do mesmo Wi-Fi, ligue com `--rede`. O script mostra o endereço para abrir nos aparelhos:

```bash
.venv/bin/python scripts/start_server.py --rede
```

Banco e Wuzapi continuam fechados para a rede. Nesse modo a conexão é HTTP, sem criptografia: use só em um Wi-Fi de confiança. O navegador também não libera o microfone fora do computador da loja.

### Gestão de contas, MFA (2FA) e senhas (`scripts/recover_admin.py`)

Funciona com a loja ligada ou desligada. No PostgreSQL deste computador, o script liga o banco e desliga no fim.

```bash
# Listar todas as contas (admins e clientes)
.venv/bin/python scripts/recover_admin.py --list

# Listar apenas administradores (Linux/macOS)
.venv/bin/python scripts/recover_admin.py --list | grep -E "Role|admin"

# Listar apenas clientes (Linux/macOS)
.venv/bin/python scripts/recover_admin.py --list | grep -E "Role|customer"

# Resetar MFA (2FA) do administrador (gera novo QR Code no próximo login)
.venv/bin/python scripts/recover_admin.py --reset-2fa

# Resetar MFA (2FA) de um cliente específico (ele passa a entrar com o código do WhatsApp)
.venv/bin/python scripts/recover_admin.py --email cliente@exemplo.com --reset-2fa

# Resetar senha de admin ou cliente
.venv/bin/python scripts/recover_admin.py --email conta@exemplo.com --reset-password

# Reset completo (2FA + senha)
.venv/bin/python scripts/recover_admin.py --email conta@exemplo.com --reset-2fa --reset-password
```

### Telefones cifrados: antes de atualizar
A conversão roda sozinha ao iniciar a loja (SQLite) ou em `alembic upgrade head` (PostgreSQL). Faça um backup antes e guarde a chave (`SECRET_KEY` ou `DATA_ENCRYPTION_KEYS_FILE`) em outro lugar: sem ela, os telefones não voltam.

### Docker neste computador
```bash
# Criar o .env com senhas próprias (não sobrescreve um existente)
python3 scripts/create_docker_env.py

# Ligar a loja, o PostgreSQL e o WhatsApp
docker compose --profile whatsapp up -d --build

# Ver o que está acontecendo
docker compose logs -f alphatrix-app

# Desligar sem perder os dados
docker compose --profile whatsapp down
```
`docker compose down -v` apaga o banco, as fotos e a conexão do WhatsApp. Só use para recomeçar do zero.

### PostgreSQL no Mac
Com o Postgres.app (versão 16) na pasta Aplicativos e a loja desligada:
```bash
# Criar o banco, o usuário da loja e as tabelas
.venv/bin/python scripts/local_postgres.py setup

# Guardar um backup, passar os dados do SQLite e trocar o .env
.venv/bin/python scripts/local_postgres.py use
```
Depois disso, o `start_server.py` liga e desliga o banco junto com a loja. Ele só aceita conexão do próprio computador, e a loja entra com um usuário que não manda no servidor do banco. As senhas ficam em `~/Library/Application Support/ALPHATRIX/postgres`, fora do projeto.

### Limpeza, backup e testes
```bash
# Limpar todos os dados locais antes de subir ao Git (banco, PDFs, vetores, uploads, Wuzapi e caches)
.venv/bin/python scripts/reset_clean.py

# Backup do banco SQLite local com verificação
.venv/bin/python scripts/backup_sqlite.py

# Rodar a suíte completa de testes sem depender de .env ou SECRET_KEY
env -u SECRET_KEY .venv/bin/pytest -q

# Rodar todos os testes no PostgreSQL, como na loja
TEST_ALL_ON_POSTGRES=1 TEST_POSTGRES_URL="postgresql+psycopg://user:pass@127.0.0.1:5432/alphatrix_test" .venv/bin/pytest -q

# Rodar os testes de pedidos simultâneos também no PostgreSQL (pgvector/btree_gist e usuário que possa criar banco)
TEST_POSTGRES_URL="postgresql+psycopg://user:pass@127.0.0.1:5432/alphatrix_test" .venv/bin/pytest -q tests/test_pg_delivery_exclusion.py tests/test_simultaneous_requests.py
```
