# Jeitos de atender (skills)

Uma skill é uma ficha que o gerente escreve em português para ensinar a IA a atender uma situação, como "cliente procurando presente". Fica em **Configurações > IA > Avançado > Jeitos de atender**.

## Como funciona

1. O agente recebe só o **nome** e o **quando usar** de cada ficha publicada.
2. Quando o assunto combina, ele abre a ficha com a ferramenta `abrir_jeito_de_atender` e lê os passos.
3. As fichas que não têm a ver com a conversa não entram, e por isso não gastam tokens à toa.

Usam fichas os agentes de vendas, produto, estoque e informações da operação.

## Do rascunho ao cliente

- **Escrever:** nos campos, a partir de um exemplo ou em texto livre, que a IA organiza.
- **Testar:** a mesma pergunta é respondida sem a ficha e com ela, usando o catálogo de verdade. Nesse teste, a IA não reserva nem chama atendente.
- **Publicar:** pede o código 2FA. Editar uma ficha em uso também.
- **Voltar:** a versão anterior fica guardada, e desligar vale na hora.

Tudo fica registrado na auditoria.

## O que a ficha não pode fazer

- **Preço e desconto:** a tela recusa valores no texto. Eles vêm do cadastro e dos cupons.
- **Regras de segurança:** texto que tenta mudá-las é recusado, e a ficha não dá nenhuma ferramenta nova ao agente.
- **Aparecer para o cliente:** o texto da ficha não é enviado ao navegador.

## Limites

- São até 12 publicadas. A lista vai em toda mensagem, e fichas demais encarecem a conversa e confundem a escolha.
- Quem decide abrir a ficha é o modelo. Um "quando usar" vago faz ele errar, e por isso o teste avisa quando a ficha não foi usada.
- A recusa de preço procura valores escritos. Uma promessa vaga, como "dê um bom desconto", ainda depende do conferente e das ferramentas.
