# Guia Prático — Mercado Pago (Produção Real & Sandbox) no ALPHATRIX

Este guia mostra como configurar o **Mercado Pago Real (sem simulação)** com `Access Token` e `Public Key` diretamente no painel `/admin` protegido por **Step-Up 2FA**, além das opções OAuth2 e Sandbox para testes.

> **Proteção em duas camadas:** a aba **Mercado Pago** em `/admin → Configurações → Integrações → Pagamentos` fica protegido por **blur + verificação 2FA** (e validação Step-Up 2FA no backend). Em `APP_ENV=production`, qualquer simulação ou credencial `TEST-...` é bloqueada automaticamente.

---

## Opção 1 — Mercado Pago Real sem simulação (Access Token + Public Key no `/admin`)

1. No painel [Mercado Pago Developers](https://www.mercadopago.com.br/developers), abra **Suas integrações → sua aplicação**.
2. Em **Credenciais de produção**, copie:
   - **Access Token** (`APP_USR-...`)
   - **Public Key** (`APP_USR-...`)
3. Em **Webhooks**, aponte a URL pública HTTPS da sua loja:
   - `https://<seu-dominio>/api/v1/webhooks/mercadopago`
   - Selecione o evento **Pagamentos (`payment`)** e copie a **Assinatura secreta** (`x-signature`).
4. No ALPHATRIX, acesse `/admin → Configurações → Integrações → Pagamentos → Mercado Pago`:
   - Clique em **Verificar 2FA para Configurar** e informe seu código de 6 dígitos (ou chave `.txt`).
   - Mantenha selecionado **Conta real: cobra de verdade**.
   - Cole o **Access Token**, a **Public Key** e o **Webhook Secret** e salve com o código do autenticador.
   - O código 2FA precisa ser diferente do usado no login e libera a edição por 10 minutos, só naquela sessão. O login OAuth2 e o simulador também exigem esse 2FA.
   - O webhook sem assinatura secreta configurada é recusado em qualquer ambiente.
   - Ao terminar, clique em **Bloquear** no topo do card para encerrar a liberação.

> **Importante sobre HTTPS:** para receber a confirmação automática de pagamento via webhook e `auto_return`, exponha a loja em HTTPS público (domínio próprio na VPS ou túnel HTTPS durante homologação).

### Recusas, expiração e pagamentos fora do prazo

- **Contestação (chargeback ou mediação):** a equipe de vendas é avisada. No chargeback o pagamento passa a devolvido, mas um pedido já confirmado não é cancelado nem devolve estoque sozinho.
- **Conferência:** um pagamento só aprova o pedido se vendedor, valor, moeda e ambiente conferem com a cobrança.
- **Pagamento recusado:** o pedido continua pendente e o cliente pode tentar de novo pelo mesmo link (botão **Pagar agora** em `/pedidos`).
- **Pedido não pago:** expira após `MERCADOPAGO_ORDER_TTL_MINUTES` (padrão 60) mais 5 minutos de folga, e o estoque volta. Boleto e pagamentos em análise aguardam o desfecho do Mercado Pago por até 7 dias.
- **Aprovação após a expiração:** o pedido é reaberto se ainda houver estoque. Se não houver, se a loja já tiver cancelado o pedido ou se ele for pago duas vezes, a equipe de vendas é avisada. **O estorno é sempre manual**, no painel do Mercado Pago.

---

## Opção 2 — Entrar com Mercado Pago (recomendado)

Use **uma aplicação do Mercado Pago por loja**. Se a mesma aplicação servisse a várias lojas, o segredo dela ficaria copiado em todos os servidores.

1. No painel Mercado Pago Developers, crie a aplicação da loja, cadastre a URL de redirecionamento abaixo (idêntica) e habilite **PKCE** e o escopo **`offline_access`**. Sem esse escopo o acesso não se renova e vence em 180 dias.
2. Em **Webhooks**, cadastre `https://<seu-dominio>/api/v1/webhooks/mercadopago` com o evento **Pagamentos** e copie a assinatura secreta.
3. No `.env` do servidor:

```env
MERCADOPAGO_CLIENT_ID="app_id_desta_loja"
MERCADOPAGO_CLIENT_SECRET="client_secret_desta_loja"
MERCADOPAGO_REDIRECT_URI="https://<seu-dominio>/api/v1/admin/integrations/mercadopago/callback"
MERCADOPAGO_WEBHOOK_SECRET="assinatura_secreta"
MERCADOPAGO_SANDBOX_MODE=false
PAYMENT_OWNER_EMAIL="dono@loja.com.br"
SMTP_HOST="smtp.provedor.com"
SMTP_USERNAME="alertas@loja.com.br"
SMTP_PASSWORD="senha_do_smtp"
```

4. Em `/admin → Integrações`, libere o cartão com 2FA e clique em **Entrar com Mercado Pago**.

O acesso é renovado sozinho 30 dias antes de vencer. Se falhar, o dono recebe um e-mail para reconectar.

### Trocar a conta que recebe

- **Mesma conta:** a reconexão é imediata.
- **Conta diferente, em produção:** o dono recebe um e-mail, e a troca vale 24 horas depois do envio. Até lá, a loja recebe na conta atual.
- **Cancelar:** pelo link do e-mail (sem login) ou pelo botão no Admin.
- **Sem e-mail do dono configurado:** a troca é recusada.
- **Depois de desconectar:** a carência continua valendo para outra conta. Para não ficar sem receber, peça a troca sem desconectar antes.
- **Pedidos abertos na conta antiga:** continuam sendo confirmados por 90 dias; depois a credencial antiga é apagada. Se você desconectar a conta, ela é apagada na hora.

### Sair do token colado sem parar as vendas

1. Faça os passos 1 a 3 acima e reinicie a loja. Ela segue vendendo com o token atual.
2. Clique em **Entrar com Mercado Pago** e autorize **a mesma conta**. A mudança é imediata.
3. O formulário de token some sozinho nessa loja, e o servidor passa a recusar tokens colados. Para forçar, use `MERCADOPAGO_MANUAL_TOKEN_ENABLED=true` ou `false`.

---

## Opção 3 — Ambiente de Testes (Sandbox Local ou Token `TEST-...`)

1. **Sandbox Local (sem conta externa, apenas em `development`/`testing`):** em **Conta simulada**, digite o código do autenticador e clique em **Testar sem cobrar**.
2. **Credenciais de teste do Mercado Pago (recomendado):** em **Suas integrações → sua aplicação**, selecione o ambiente **Teste** e abra **Credenciais**. Copie a `Public Key` e o `Access Token` (`APP_USR-...`) e cole no painel com o ambiente **Sandbox**. Pague em janela anônima, entrando com a conta de teste **Comprador** (em **Contas de teste**). As credenciais de produção têm o mesmo prefixo `APP_USR-`: **confira se o ambiente Teste está selecionado, senão a cobrança pode ser verdadeira**.
3. **Token legado `TEST-...`:** ainda é aceito, mas abre o checkout antigo de sandbox, que pode mostrar uma página de erro mesmo com o pagamento aprovado.

### Página de resultado e testes no computador local

Depois de pagar, o cliente vai para `/checkout/mercadopago/resultado/<pedido>`, que consulta o Mercado Pago e mostra se o pagamento foi aprovado, está em análise, foi recusado ou expirou.

O Mercado Pago não redireciona automaticamente para `127.0.0.1` nem para o endereço do Wi-Fi (`192.168...`), e não envia webhook para eles. A loja cria a cobrança sem esse aviso e confere o pagamento quando o cliente volta. Para testar o fluxo completo, abra um túnel HTTPS e defina `PUBLIC_BASE_URL="https://seu-tunel"` no `.env`. Sem túnel, abra **Meus Pedidos → Já paguei, verificar**.
