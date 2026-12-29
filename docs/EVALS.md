# Evals: qual modelo atende melhor

Teste comum responde se o código funciona. Eval responde se a **IA atende bem**. As mesmas perguntas de cliente vão para cada modelo, e o resultado compara acerto, tempo e custo.

## No painel

Em **Configurações > IA > Avançado > Avaliação**, o administrador escolhe até 3 modelos, vê a previsão de tempo e custo e confirma com o código 2FA. O resultado mostra acertos, tempo, custo e cada resposta errada com o motivo. Dali mesmo dá para colocar o vencedor em uso.

- A avaliação **rápida** tem 10 conversas, com todos os assuntos. A **completa** tem 72 e pode passar do limite diário dos planos gratuitos do Groq e do OpenRouter.
- No OpenRouter só entram modelos gratuitos: 20 pedidos por minuto e 50 por dia, somando todos os modelos da conta (1.000 por dia para quem já comprou 10 créditos ou mais). A rápida usa cerca de 33 pedidos por modelo.
- Ela roda em outro processo, e a loja continua atendendo. Só uma avaliação roda por vez, e dá para parar no meio.
- O gasto entra no medidor da loja como "Avaliação dos modelos".
- Os [jeitos de atender](SKILLS.md) publicados participam. Assim dá para ver se uma ficha nova piorou o atendimento.

## Conversa de teste

Em **Configurações > IA > Funções da IA**, o botão **Testar conversa** abre um chat para escrever como cliente e escolher qual modelo responde, em um agente ou em todos. Cada resposta mostra quem respondeu, o tempo, o custo e os modelos usados. A conversa usa uma cópia dos produtos, e nada fica gravado na loja. A pesquisa na internet fica desligada nela.

## No terminal

```bash
# Sem IA e sem custo: o chat só com regras, como referência
python -m app.evals.run --regras

# Mostra quantas chamadas e quanto custaria. Não chama ninguém
python -m app.evals.run -m groq:openai/gpt-oss-120b -m google:gemini-3.5-flash-lite

# Roda de verdade
python -m app.evals.run -m groq:openai/gpt-oss-120b -m google:gemini-3.5-flash-lite --sim
```

As chaves são as de **Configurações > IA** ou do `.env`. O relatório sai em `data/evals/`, em Markdown e JSON.

| Opção | Para quê |
| --- | --- |
| `--juiz empresa:modelo` | Um modelo dá nota de 1 a 5 para o que regra não mede, como simpatia |
| `--repetir 3` | A IA varia de uma vez para outra; repetir mostra se o acerto é estável |
| `--assunto fatos` | Roda só uma parte |
| `--rapida` | Só 10 conversas, com todos os assuntos |
| `--minimo 0.85` | Termina com erro se o modelo acertar menos que isso ou não responder tudo |
| `--sem-espera` | Para plano pago. No Groq e no OpenRouter gratuitos o padrão é esperar o limite por minuto |

## O que é avaliado

São 72 conversas: fatos do catálogo, não inventar, encaminhar para o agente certo, chamar atendente, lembrar da conversa e segurança. Toda resposta também passa por três conferências: preço com origem no cadastro, nenhum termo interno e tamanho.

O eval usa o **mesmo chat da loja**, com orquestrador, agentes, ferramentas e conferente. Assim a nota é do atendimento inteiro, e não do modelo isolado.

Cada pergunta diz qual agente ela mede, e o relatório mostra a nota de cada um. Trocas, recebimento e vagas também têm nota, mas o botão Melhorar atendimento não mexe neles, porque seguem passos do código.

### Prova escondida

49 perguntas ficam em [`cases.json`](../app/evals/cases.json) e 23 em [`hidden_cases.json`](../app/evals/hidden_cases.json). As 23 têm nota separada e não devem ser usadas para escrever instruções. Se a nota sobe só nas 49 visíveis, a instrução decorou a prova em vez de atender melhor.

## Cuidados

- **Loja descartável.** Cada conversa começa com um banco novo de exemplo. Do banco da loja, só as chaves são lidas.
- **Nada sai para clientes.** Durante o eval, só os endereços das empresas de IA podem ser chamados.
- **Erro do provedor não é resposta errada.** Falta de cota aparece em outra coluna, e um modelo que não respondeu tudo nunca passa no corte.
- **O juiz não aprova ninguém.** A nota dele fica separada, porque também é um modelo e também erra. Evite usar como juiz um dos modelos avaliados.

## No CI

- Em todo push, `tests/test_evals.py` confere as perguntas, as regras de nota e o nível do chat sem IA. Não tem custo.
- A avaliação com modelo de verdade fica em **Actions > Evals da IA** e só roda quando alguém manda. As chaves ficam nos segredos do GitHub.

## Limites

- 72 conversas mostram diferenças grandes. Um ou dois acertos a mais podem ser só variação.
- Fotos e áudios ainda não entram. Os PDFs têm uma avaliação própria, explicada abaixo.
- O custo usa o preço do plano pago, mesmo quando a chave é gratuita.

# Avaliação da busca nos PDFs (RAG)

Responde duas perguntas: a busca **acha o trecho certo**, e a resposta é **fiel** a ele? Fica em **Configurações > IA > Avançado > Avaliação**, no cartão **Busca nos PDFs (RAG)**.

São 7 documentos fictícios, com 16 páginas, em [`app/evals/documents`](../app/evals/documents). Eles viram PDF de verdade e passam pelo mesmo envio, corte e índice da loja. Os PDFs da loja não são usados.

As 29 perguntas ficam em [`document_cases.json`](../app/evals/document_cases.json), em quatro tipos: com as palavras do documento, do jeito que o cliente fala, código ou linha de tabela, e o que a loja não informa.

## O que é medido

| Parte | Medida | Precisa de |
| --- | --- | --- |
| Busca | Trecho certo em 1º, entre os 3 e entre os 6 primeiros, e MRR, em quatro jeitos de buscar | Chave da empresa que lê os PDFs |
| Resposta | Acertou, recebeu o trecho certo, avisou quando a loja não informa e não inventou número, link nem e-mail | Também a chave do modelo de conversa |

- **Trecho certo** é o que contém a frase com a resposta, no tamanho em que chega à IA.
- **De quem foi o erro:** se o trecho não chegou, a falha é da busca. Se chegou e a resposta errou, a falha é da resposta.
- **Quatro jeitos de buscar:** a busca de hoje, só palavras, só significado e as duas em partes iguais. O último é um teste e não atende clientes.

```bash
# Sem IA e sem custo: só a busca por palavras
python -m app.evals.documents --so-palavras

# Mostra o custo previsto. Não chama ninguém
python -m app.evals.documents -m groq:openai/gpt-oss-120b

# Roda de verdade
python -m app.evals.documents -m groq:openai/gpt-oss-120b --sim
```

## Primeira medição, sem IA (25/12/2026)

| Tipo de pergunta | Trecho certo entre os 3 primeiros, só com palavras |
| --- | ---: |
| Com as palavras do documento | 8 de 8 |
| Código ou linha de tabela | 6 de 6 |
| Do jeito do cliente | 2 de 9 |

Em 11 das 23 perguntas que têm resposta, os trechos com palavras iguais ocuparam as 6 vagas da busca, e a busca por significado não entrou. Falta medir com o modelo real antes de mudar a busca.

## Limites

- São 16 páginas. Uma loja com muitos documentos é mais difícil.
- A conferência de fidelidade olha número, link e e-mail. Uma afirmação errada sem número só aparece se faltar o que a pergunta exige.
- Na parte da busca vai a pergunta do cliente. No atendimento, a IA escreve a própria busca, e isso aparece em "recebeu o trecho certo".
