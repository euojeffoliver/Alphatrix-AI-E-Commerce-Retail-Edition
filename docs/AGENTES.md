# Instruções dos agentes

Cinco agentes têm as instruções em um arquivo `.md` em [`app/agents/instructions/`](../app/agents/instructions): triagem, vendas, produto, estoque e informações da operação.

| Parte | Quem muda | O que tem |
| --- | --- | --- |
| Abertura | Só o projeto | Quem é o agente e os dados da loja |
| Jeito de atender | A loja | Tom, tamanho da resposta, o que oferecer |
| Regras fixas | Só o projeto | Ferramentas, formato e segurança |

O modelo recebe o arquivo como system prompt. O `.md` não o deixa mais preciso por si só. Ele permite mudar o texto sem programar, comparar versões nos [evals](EVALS.md) e voltar atrás.

## Onde fica o texto da loja

O arquivo é o original. A mudança publicada fica na tabela `agent_instructions` e substitui só o "Jeito de atender". Assim ela não some quando o sistema é atualizado, e voltar ao original é só desligar a versão. O banco aceita uma versão em uso por agente.

Todo texto passa pelas mesmas regras das [skills](SKILLS.md): sem preço, desconto ou tentativa de mudar a segurança. Na triagem, a lista de agentes precisa continuar completa.

## Tom das respostas

Em **Configurações > IA > Tom das respostas**, o gerente escolhe Formal, Informal, Casual, Técnico ou Corporativo. O prompt vem preenchido, e ele pode escrever à mão ou clicar em **Gerar automático**, que só sugere. Publicar e voltar ao padrão pedem o código 2FA e ficam na auditoria.

- **Onde fica:** na tabela `app_settings`, chave `reply_style`. É lido a cada mensagem, sem reiniciar a loja.
- **Onde entra:** em [`base.py`](../app/agents/base.py), por onde passam todos os agentes que escrevem com IA, e também na pesquisa na internet e no assistente do painel. Fica antes das regras de segurança.
- **O que não muda:** o orquestrador, que só escolhe o agente, os textos prontos do sistema, como o aviso de chamar um atendente, e o teste de perguntas da tela de documentos.
- **O que não vira:** fonte de informação. Horário, preço ou política escritos ali não são aceitos pelo conferente.
- **O markdown** organiza o prompt. A resposta ao cliente continua em texto simples, sem emoji.

## Quem não tem arquivo

Trocas, agendamento de recebimento e vagas seguem passos escritos no código, e a IA só redige a frase. Um `.md` ali não mudaria a resposta.

A gestão de catálogo atende só o gestor verificado, e as instruções dela também ficam no código.

## Quem confere a resposta

O caminho é triagem, agente, conferente e cliente. Nenhum agente fica de fora: cinco são conferidos por IA e três por regra em código. O motivo está em [Decisões](DECISOES.md#o-conferente-passa-por-todos-os-agentes).

## Melhorar atendimento

Em **Configurações > Personalização > Atendimento**, um botão faz o ciclo inteiro:

1. A IA responde a prova em uma loja de exemplo, com o modelo e os textos em uso.
2. O sistema acha o agente com mais erros. Se a conversa foi para o agente errado, quem é corrigido é a triagem.
3. A IA escreve um texto novo, vendo só os erros das perguntas visíveis.
4. O texto novo responde de novo as perguntas daquele agente e as de segurança.
5. A tela mostra o antes e depois. O gestor escolhe **Aplicar**, **Ajustar** ou **Agora não**.

A sugestão é descartada se piorar uma única resposta, citar produto da loja de teste, prometer desconto ou não corrigir nada. São duas tentativas por vez.

A IA nunca publica sozinha. Aplicar e desfazer pedem o código do autenticador e ficam na auditoria. Se o texto mudou depois da prova, a sugestão antiga é recusada.

Em **IA > Avançado** ficam o texto de cada agente, as versões, as skills e a avaliação dos modelos. Um texto editado à mão vale na hora, sem passar pela prova.

## Eu responderia diferente

Na mesma tela ficam as últimas respostas da IA a clientes. O gestor escreve como ele responderia, e a IA tira dali uma orientação geral para o agente que atendeu. Ela passa pela mesma prova. Antes de aplicar, dá para ver a resposta nova para aquela conversa, com o catálogo da loja e sem enviar nada.

Telefone, e-mail, documento e nome são escondidos antes de aparecer na tela ou ir para a IA. A conversa continua cifrada no banco: o arquivo da sugestão guarda só o número dela.

## Limites

- Um nome que o cliente escreve solto, sem cadastro e sem "me chamo", pode passar pela máscara.
- A correção vai para o agente que respondeu. Se o erro foi mandar o cliente ao agente errado, quem corrige é o botão Melhorar atendimento.
- Trocas, agendamento de recebimento e vagas não aparecem na lista, porque seguem passos do código.

- No Groq gratuito a prova usa 17 das 72 perguntas, para caber no limite do dia. A nota é menos precisa.
- O mesmo modelo pode variar entre duas respostas. Por isso cada erro tem uma segunda chance antes de contar.
- O texto da loja só muda a forma de dizer. Preço, estoque e reserva continuam vindo do sistema.
