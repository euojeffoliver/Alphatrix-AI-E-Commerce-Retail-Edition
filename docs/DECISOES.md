# Decisões do projeto

O que foi decidido, qual problema existia e por quê. Serve para quem for manter o sistema entender o caminho, e não só o resultado.

## IA

### Um conferente lê a resposta antes do cliente

- **Problema:** num teste no chat do site, foi perguntada a cor de um papel sulfite. O estoque não informava a cor, e a IA respondeu "branca". O prompt já proibia completar com conhecimento geral, mas o modelo ignorou a regra.
- **Decisão:** antes do envio, outra chamada compara a resposta com o que as ferramentas trouxeram. Fato de produto sem origem é descartado, e um atendente é chamado ([`answer_check.py`](../app/agents/answer_check.py)).
- **Por quê:** instrução no prompt reduz o erro, mas não o impede. A conferência fica fora do agente que escreveu a resposta.
- **O conferente também erra:** no teste com a IA de verdade, ele acusou de inventado um estoque que estava no catálogo. Por isso a acusação passa por uma regra em código: se tudo o que ele apontou está no mesmo produto ou na mesma linha do PDF, a resposta vale.
- **Olhar nos dois lugares:** o agente também dizia "não tenho" depois de consultar só os PDFs. Agora ele precisa consultar o catálogo e os documentos antes de desistir.
- **O preço disso:** uma chamada a mais nas respostas sobre produtos. Também é um modelo conferindo outro, então reduz muito o risco, mas não o zera.

### O conferente passa por todos os agentes

- **Problema:** só vendas, produto e estoque eram conferidos. Uma política inventada, um "preço alterado" que não aconteceu ou um prazo criado na troca chegavam a quem perguntou.
- **Decisão:** toda resposta passa por uma conferência antes de sair, do jeito que cada agente trabalha.

| Agente | Como é conferido | Se não confere |
| --- | --- | --- |
| Vendas, produto e estoque | IA compara com o catálogo e os documentos | Chama um atendente |
| Informações da operação | IA compara com horário, endereço, prazo, políticas e documentos | Chama um atendente |
| Gestão de catálogo | IA compara com o que as ferramentas fizeram | O gestor recebe o resultado real de cada ação |
| Trocas, agendamento de recebimento e vagas | Regra em código ([`fact_check.py`](../app/agents/fact_check.py)) | O dado é pedido de novo, ou sai o texto pronto do sistema |

- **Por quê regra em código em três deles:** ali a IA só extrai campos e reescreve uma frase pronta. Saber se um telefone está na mensagem ou se surgiu um número novo é comparar textos. Não custa nada e não varia.
- **Esquecer o cliente também conta:** se a resposta pede de novo ou contradiz algo que ele já disse, ela é refeita uma vez. A versão nova só vale se não trouxer número nem link novo.
- **Ação feita não é desfeita:** depois de pôr no carrinho ou reservar, sai só a frase com o dado sem origem. Chamar um atendente ali esconderia que a ação aconteceu.
- **O preço disso:** uma chamada a mais nos dois agentes novos e nas conversas em andamento, e duas quando a resposta é refeita. A regra em código confere número, horário, valor, link e e-mail, mas não percebe uma promessa vaga sem número.

### O cumprimento segue o relógio, e não o cliente

- **Problema:** o cliente escreveu "bom dia" às 22h, e o agente respondeu "bom dia". A hora de Brasília já ia para a IA, mas o texto pronto copiava a mensagem do cliente.
- **Decisão:** a hora de São Paulo define o cumprimento: "bom dia" das 5h às 12h, "boa tarde" até as 18h e "boa noite" depois disso ([`timezone_utils.py`](../app/timezone_utils.py)).
- **Por quê em código:** todos os agentes recebem o cumprimento certo na instrução, mas a IA pode copiar o cliente. Por isso o código confere a abertura da resposta antes do envio, sem outra chamada à IA.

### Tool calling na triagem e na dúvida no meio do formulário

- **Problema na triagem:** a escolha do agente vinha em texto JSON. Uma resposta fora do formato virava erro para o cliente.
- **Decisão:** o modelo chama uma ferramenta com formato fixo e só pode escolher um agente que existe ([`orchestrator.py`](../app/agents/orchestrator.py)). As regras em código continuam na frente. Se a resposta não servir, valem as regras. Se o modelo recusar a ferramenta, a mesma escolha é pedida em texto.
- **Problema no formulário:** no meio de uma troca, de um agendamento ou de um cadastro para vaga, a pergunta do cliente ficava sem resposta. Pior: "que horas vocês fecham no sábado?" era gravado como o dia da visita, e "o dinheiro de volta" como a forma de pagamento.
- **Decisão:** a IA responde a dúvida só com ferramentas de consulta, o conferente lê a resposta, e o formulário continua de onde parou ([`side_question.py`](../app/agents/side_question.py)). O que é pergunta não preenche mais pagamento, dia da visita nem experiência.
- **Por quê a IA não registra:** gravar uma troca ou um agendamento pede todos os dados certos. O código confere isso sempre do mesmo jeito, e o registro de ferramentas recusa qualquer gravação pedida nessa consulta.
- **Por quê os agentes não viraram ferramentas do orquestrador:** o caminho deixaria de ser fixo, com mais chamadas por mensagem e um atendimento mais difícil de testar.
- **O preço disso:** chamadas a mais, de consulta e de conferência, quando o cliente pergunta algo no meio do formulário. Quando ele só informa dados, nenhuma. Sem IA configurada, a dúvida continua sem resposta.

### O nome do agente diz o que ele faz

- **Problema:** "Institucional" não explicava nada, "Entregas" parecia a entrega ao cliente e "Catálogo" se confundia com produto e estoque.
- **Decisão:** viraram **Informações da operação** (`operation_info`), **Agendamento de recebimento** (`receiving_schedule`) e **Gestão de catálogo** (`catalog_manager`, que já se chamava assim no código).
- **Por quê:** o nome precisa servir para qualquer operação, e não só para uma loja.
- **O que estava salvo:** uso da IA, conversas, instruções e modelo por agente mudam junto na migration `0019`. Ela troca também os nomes dentro do texto de triagem que a loja editou: com o nome antigo, esses clientes iriam para Vendas. A auditoria fica como foi escrita.

### Ver o caminho de cada mensagem, sem ler a conversa

- **Problema:** o painel mostrava quanto a IA gastava, mas não onde uma mensagem demorou ou falhou, nem quantas vezes o conferente precisou agir.
- **Decisão:** cada mensagem vira um registro com as etapas: triagem, agente, modelo, ferramenta e conferente, com tempo e tipo do erro ([`turn_trace.py`](../app/core/turn_trace.py)). O painel mostra o passo a passo, as respostas corrigidas ou barradas, as conversas que foram para uma pessoa e o tempo das mais lentas.
- **Por quê sem o texto:** nome de etapa e tempo bastam para achar o problema. Guardar a conversa em mais um lugar só aumentaria o risco.
- **Tempo típico e mais lentas, em vez de média:** uma resposta de 30 segundos some na média de cem respostas rápidas.
- **Aviso só quando há repetição:** uma falha isolada não avisa ninguém. Empresa de IA fora do ar, muitos erros ou lentidão em 15 minutos avisam o dono, no máximo uma vez a cada 6 horas por problema.
- **Por quê não uma ferramenta pronta:** o Langfuse é aberto, mas pede 16 GB de memória, e o servidor de uma loja pequena costuma ter 4 GB. A versão paga em nuvem levaria a conversa do cliente para fora do servidor dele.
- **O preço disso:** é menos completo que uma ferramenta dedicada. Não guarda o texto enviado ao modelo nem compara versões de prompt.

### O log é explicado por regra, e não por IA

- **Problema:** o log saía só na tela do servidor e se perdia ao reiniciar. E o gestor não entende uma linha técnica.
- **Decisão:** duas abas. **Registro original** mostra as linhas como foram gravadas. **O que aconteceu** traduz os avisos e erros em frases, com a quantidade, o horário e o que fazer ([`log_explainer.py`](../app/services/log_explainer.py)).
- **Por quê sem IA:** a exigência era fidelidade total. Um modelo pode errar um número, e outro modelo conferindo também. A regra é sempre igual, não custa nada e copia o texto do registro letra por letra.
- **Conferência:** outra função refaz a conta a partir do arquivo. Todo aviso e todo erro precisa estar em uma explicação, e só em uma. Se não bater, a tela diz para confiar no original.
- **O que a regra não conhece aparece assim mesmo**, como registro sem explicação pronta. Um teste reprova o código que criar um aviso novo sem explicação.
- **Selo:** cada linha leva um código que depende da anterior e do `SECRET_KEY` ([`event_log.py`](../app/core/event_log.py)). Mudar, tirar ou trocar linhas no meio do arquivo aparece no painel.
- **O preço disso:** apagar o fim de um arquivo ou o arquivo inteiro não aparece, e quem tem o `SECRET_KEY` consegue refazer o selo. O texto de um erro inesperado fica de fora, porque pode trazer dado de cliente: vão só o tipo e o lugar no código.

### Sem a informação, chama uma pessoa

- **Problema:** responder "não sei" encerra a venda, e inventar gera reclamação.
- **Decisão:** a IA diz que não tem a informação e passa a conversa para a equipe. A pesquisa na internet só entra se a loja ligar.
- **Por quê:** a loja responde pelo que o atendimento afirma.

### A pesquisa na internet só liga depois de funcionar

- **Problema:** o painel mostrava "Ligada" sem conferir se a chave tinha direito a pesquisar. No plano gratuito do Google, não tem.
- **Decisão:** ligar exige uma pesquisa de verdade com a chave atual. Trocar a chave desliga a pesquisa até um novo teste.
- **Por quê:** o painel não pode afirmar o que o sistema não verificou.

### Cada função tem o seu modelo

- **Problema:** conversa, imagem, pesquisa, áudio e leitura de PDFs têm custos e exigências diferentes, e nem toda empresa oferece tudo.
- **Decisão:** cinco funções, cada uma com empresa, modelo, teste e 2FA próprios. O Google é o padrão.
- **Por quê:** dá para gastar menos onde a tarefa é simples e trocar uma função sem mexer nas outras.

### Trocar por um modelo que não lê foto não deixa a loja sem ler fotos

- **Problema:** quase todo modelo do Groq é só de texto. Como modelo geral, ele deixaria sem resposta o cliente que manda foto.
- **Decisão:** ele pode ser usado em cada agente e também no geral. Se virar o geral, as fotos continuam com o modelo que já as lia, e a tela avisa qual é.
- **Por quê:** a falha só apareceria com um cliente de verdade.

### Modelo gratuito não usa a conversa do cliente

- **Problema:** muitos modelos gratuitos do OpenRouter são oferecidos por empresas que guardam o que recebem.
- **Decisão:** no atendimento, o pedido vai marcado para usar só empresas que não coletam dados (`data_collection: deny`). Nas avaliações, que usam conversas inventadas, a marca é retirada para haver mais modelos disponíveis.
- **Por quê:** economizar no modelo não pode custar a privacidade do cliente. Se nenhuma empresa aceitar a condição, o pedido falha com um aviso claro.

### Testar um modelo conversando, sem mexer na loja

- **Problema:** o teste do painel faz perguntas prontas. Para sentir como um modelo atende, o administrador precisava colocá-lo em uso com clientes de verdade.
- **Decisão:** a conversa de teste ([`live.py`](../app/evals/live.py)) roda o chat completo em outro processo, com uma cópia dos produtos e dos textos da loja. Dá para trocar o modelo de um agente ou de todos a cada mensagem. A cópia não leva clientes, pedidos, equipe nem WhatsApp, e é apagada no fim ou depois de 10 minutos parada.
- **Por quê:** reserva, troca e chamado de atendente funcionam de verdade no teste, e nenhum chega à loja.

### Os evals avaliam o atendimento inteiro

- **Problema:** trocar de modelo era decidido por impressão. O teste do painel só mostra que o modelo funciona, e não que ele atende bem.
- **Decisão:** as mesmas conversas passam pelo chat completo em cada modelo ([`app/evals/`](../app/evals)). Fato, preço e encaminhamento são conferidos por regra. Um modelo juiz só opina no que a regra não mede, e a nota dele não aprova ninguém.
- **Por quê:** a resposta que o cliente lê depende também das ferramentas e do conferente. E um juiz de IA erra como qualquer modelo.

### A busca nos PDFs é medida separada da resposta

- **Problema:** quando a IA erra sobre um documento, não dava para saber se a busca trouxe o trecho errado ou se a resposta errou com o trecho certo na mão.
- **Decisão:** uma avaliação própria, com documentos fictícios e a frase exata que responde cada pergunta ([`documents.py`](../app/evals/documents.py)). Ela compara quatro jeitos de buscar e diz de quem foi cada erro.
- **O que já apareceu:** só com palavras iguais, a busca acha 2 de 9 perguntas feitas do jeito do cliente. E os trechos com palavras iguais entram primeiro: em 11 de 23 perguntas ocuparam todas as vagas.
- **Alternativa avaliada, o RRF:** a busca já é híbrida e atende, então ele ficou de fora por enquanto. Juntar as duas em partes iguais, por posição, parece melhor, mas isso só foi visto com uma leitura simulada. A troca espera a medição com o modelo real.
- **O preço disso:** mais um conjunto de perguntas para manter. Se um documento fictício mudar, um teste avisa quando a resposta some dele.

### A lista de estoque em PDF é lida pela posição das colunas

- **Problema:** o estoque completo da loja entra por um PDF, porque cadastrar milhares de produtos um a um não é viável. No texto corrido, o saldo saía colado no nome: "12UN16 43" é saldo 16 e preço 43. Em uma lista de 117 páginas isso acontecia em 1.142 das 5.349 linhas. A reserva de 1 unidade também não chegava ao agente, e no teste do painel ela mudava o nome ("3 PCS" virava "2 PCS").
- **Decisão:** a posição de cada pedaço na página separa as colunas ([`stock_table.py`](../app/rag/stock_table.py)), e cada linha vira "nome | Estoque | Preço". A reserva só mexe no saldo. Saldo negativo vira zero, preço zero fica de fora e coluna de custo nunca entra na base.
- **Lista nova e antiga:** as duas valiam juntas. Agora o painel pergunta, e a antiga só sai depois que a nova já responde.
- **Por quê:** a IA não consegue adivinhar onde termina o nome e começa o saldo. Isso é trabalho do código.
- **O preço disso:** a lista precisa ter um cabeçalho com nome e quantidade. Sem ele, o PDF é lido como texto comum. E o saldo continua sendo o do dia da lista: uma venda no balcão só aparece na próxima.

### As instruções têm uma parte travada

- **Problema:** a loja precisa ajustar o atendimento, mas um texto livre poderia apagar uma regra de segurança ou o uso de uma ferramenta.
- **Decisão:** cada agente tem um `.md` com uma parte editável e outra fixa ([como funciona](AGENTES.md)). A fixa vem por último e vale mais.
- **Por quê:** dá para melhorar o texto muitas vezes sem o risco de quebrar o que protege a loja.

### O tom é um só para a loja

- **Problema:** mudar o jeito de falar em cada agente faria a loja soar formal em uma resposta e casual na seguinte.
- **Decisão:** um tom e um prompt valem para todos os agentes ([como funciona](AGENTES.md#tom-das-respostas)). O texto de cada agente continua dizendo o que fazer, e o tom diz como falar.
- **Por quê:** o gerente muda em um lugar, e o texto do tom não serve de fonte para preço, horário ou política.

### Uma parte da prova fica escondida

- **Problema:** quem melhora a instrução olhando as perguntas acaba escrevendo para acertar aquelas perguntas.
- **Decisão:** um terço das perguntas fica em outro arquivo, com nota separada.
- **Por quê:** só melhora de verdade o que também sobe nas perguntas que ninguém viu.

### A IA sugere, a prova confirma e o gestor aplica

- **Problema:** um texto que parece melhor pode piorar outra resposta, e o gestor não tem como testar tudo.
- **Decisão:** toda sugestão refaz a prova antes de aparecer na tela, com o mesmo modelo. Se piorar uma resposta, ela é descartada.
- **Por quê:** o gestor decide vendo o antes e depois, e não confiando na IA que escreveu.

### A correção do gestor vira orientação, não resposta decorada

- **Problema:** o gestor sabe dizer como responderia, mas não como escrever uma instrução para a IA.
- **Decisão:** ele corrige uma conversa real, a IA escreve a orientação geral e a prova confirma que nada piorou.
- **Por quê:** a próxima pergunta parecida também melhora, e um caso isolado não estraga os outros.

### A skill entra na conversa só quando serve

- **Problema:** cada loja atende de um jeito. Pôr todas as orientações no prompt encarece cada mensagem e confunde o modelo.
- **Decisão:** o agente vê só o nome e o "quando usar". O texto completo entra quando ele abre a ficha ([como funciona](SKILLS.md)).
- **Por quê:** o custo acompanha o uso, e o gerente muda o atendimento sem programar. Preço, estoque e permissões continuam no backend.

### A avaliação do painel roda em outro processo

- **Problema:** o eval bloqueia a rede e troca as configurações para não tocar na loja real. No mesmo processo, isso pararia o atendimento.
- **Decisão:** o painel abre um processo separado. As chaves vão pela entrada padrão, e o andamento volta por arquivo.
- **Por quê:** a loja segue atendendo, e a chave não aparece na lista de processos do servidor.

### Trocar o modelo dos PDFs refaz o índice antes

- **Problema:** cada modelo transforma texto em números do seu jeito. Buscar com um modelo em um índice feito por outro não funciona.
- **Decisão:** o índice novo é montado em segundo plano e só entra no lugar do antigo quando fica pronto. Se falhar, nada muda.
- **Por quê:** a busca não pode parar durante a troca.

### Um PDF novo vale para todos os processos

- **Problema:** o servidor roda em dois processos, e cada um guardava a sua cópia do índice. O segundo não via o PDF novo e, ao gravar o dele, apagava o do primeiro. No teste com dois processos gravando juntos, sobraram 8 de 16 documentos.
- **Decisão:** cada alteração muda um selo no disco. Se o selo é outro, o processo lê o índice de novo antes de buscar. Só um processo altera por vez, e o índice guarda qual modelo o criou.
- **Por quê:** resolve sem trocar de banco de vetores. O limite é todos os processos usarem a mesma pasta; com mais de um servidor, o caminho é o `pgvector`.

### Imagem por IA não troca de modelo sozinha

- **Problema:** quando o modelo escolhido falhava, o sistema tentava outros, inclusive mais caros.
- **Decisão:** usar apenas o modelo escolhido. Com a função desligada, os botões somem e o servidor também recusa.
- **Por quê:** quem decide o gasto é o dono da loja. Esconder o botão não impede uma chamada direta ao servidor.

### A IA propõe, a pessoa confirma

- **Problema:** um erro da IA no cadastro muda preço ou estoque de verdade.
- **Decisão:** o assistente do painel monta um cartão, e nada é salvo sem o clique do administrador.

## Pagamentos e segurança

### Credencial de pagamento exige um código novo

- **Problema:** com a tela já desbloqueada, quem usasse o computador poderia trocar a conta que recebe as vendas.
- **Decisão:** gravar credencial, real ou de teste, pede outro código de 2FA. Em produção, trocar para outra conta espera 24 horas, avisa o dono e pode ser cancelado.
- **Por quê:** desviar pagamento é o ataque mais caro para uma loja.

### Uma tela só para o Mercado Pago

- **Problema:** existiam duas telas para conectar a mesma conta, com regras repetidas.
- **Decisão:** ficou só a do painel, dividida em Mercado Pago (conta real ou sandbox) e Conta simulada. As transações ficam em Pedidos, com um resumo no Dashboard. Cada uma mostra se foi real, de teste ou simulada.
- **Por quê:** duas portas para a mesma configuração são duas portas para proteger.

### A conta simulada não se parece com o Mercado Pago

- **Problema:** a simulação da loja usava o nome e o endereço do Mercado Pago, e parecia uma cobrança dele.
- **Decisão:** ela tem tela, endereço e textos próprios, sempre com o aviso de que ninguém é cobrado.
- **Por quê:** quem testa precisa saber, sem pensar, se há dinheiro de verdade envolvido.

### Retirada não é endereço

- **Problema:** depois de uma reserva, o texto "Retirada na loja" ficava salvo como endereço do cliente. A compra seguinte, com entrega e frete pago, era tratada como retirada, e o entregador não era avisado.
- **Decisão:** retirada não altera o endereço do cliente, o checkout recusa esse texto como entrega e pedido com frete é sempre entrega.

### Teste automático não alcança serviço de verdade

- **Problema:** parte dos testes lia o `.env` da máquina e enviou avisos pelo WhatsApp conectado à loja.
- **Decisão:** os testes não leem o `.env` e qualquer conexão de rede é recusada.

### Cupom vale por pessoa, não por conta

- **Problema:** clique duplo e compras simultâneas já estavam protegidos, mas a mesma pessoa usava o cupom quantas vezes quisesse, na mesma conta ou em outra.
- **Decisão:** cada cupom tem "Usos por cliente", que começa em 1. Contas com o mesmo WhatsApp no cadastro contam como uma pessoa só, com o número confirmado ou não.
- **Por quê:** a confirmação do WhatsApp pode ser adiada. Se só o número confirmado contasse, bastaria não confirmar para usar o cupom de novo.
- **O que isso não resolve:** quem cadastra outro número ainda consegue. E pessoas que dividem o mesmo WhatsApp dividem o limite.

### O pedido em aberto não disputa cupom com o próprio cliente

- **Problema:** quem pegava o último uso, não pagava e tentava de novo lia que o cupom tinha esgotado. O pedido que ocupava a vaga era o dele.
- **Decisão:** na prévia, os pedidos em aberto do mesmo carrinho não entram na conta. A contagem que vale é refeita ao gravar o pedido, com o cupom travado.
- **Por quê:** o checkout sempre reaproveita ou cancela esse pedido, então a vaga continua sendo da mesma pessoa.

### Uma mensagem com link em vez de uma por etapa

- **Problema:** avisar cada etapa pelo WhatsApp incomoda o cliente.
- **Decisão:** a confirmação da compra leva um link para acompanhar o pedido. "Pronto para retirada" continua saindo sempre, porque pede uma ação do cliente. "Saiu para entrega" e "entregue" a loja liga se quiser.
- **O preço disso:** o cliente precisa entrar na conta para ver o andamento.

### Um código abre todas as Configurações

- **Problema:** só o site pedia 2FA. Regras de venda, WhatsApp e IA abriam para quem encontrasse o painel aberto, e cada tela confirmava as mudanças de um jeito.
- **Decisão:** o código é pedido na entrada de Configurações e conferido em cada rota. Toda mudança passa pelo mesmo aviso, em um lugar só do código.
- **Fora da porta:** pedidos, estoque e calendário, que são trabalho do dia, e cancelar uma troca de conta suspeita, que precisa ser rápido.

### A prévia do tema é a loja de verdade

- **Problema:** a prévia era um desenho com as cores. Não mostrava como a loja ficaria.
- **Decisão:** o servidor monta a página inicial com o tema pedido só naquela resposta, sem gravar. Ela abre em uma janela do painel, e os cliques nela são ignorados.
- **Proteção:** só quem cuida da loja recebe a prévia, e só o próprio painel pode abri-la em uma janela.

### O cliente entra com o código do WhatsApp, e não com QR Code

- **Problema:** no celular, a pessoa não consegue ler um QR Code que está na própria tela. O cadastro parava ali, no meio da compra.
- **Decisão:** a conta do cliente usa senha e código do WhatsApp. O painel continua no aplicativo autenticador.
- **Por quê:** o painel controla dinheiro e dados de todos. A conta do cliente mostra só os pedidos dele.
- **O preço disso:** a loja depende do WhatsApp ligado para o cliente entrar. O e-mail cobre a falta quando está configurado.

### O domínio da loja só muda com 2FA

- **Problema:** o endereço dos links ficava em um arquivo do servidor, fora do alcance do gestor.
- **Decisão:** ele fica em Configurações, Personalização, protegido pelo 2FA da entrada, e cada troca vai para a auditoria.
- **Por quê:** quem troca o domínio troca os links que clientes e entregadores recebem.
- **Em produção:** vale o domínio da instalação, e o campo aparece travado. O servidor só responde nele, e outro endereço daria link quebrado.

### Dois toques em "pagar" valem um só

- **Problema:** o teste de carga mostrou mensagens repetidas quando o cliente tocava duas vezes. A trava usada (`FOR UPDATE`) funciona no PostgreSQL, mas o SQLite a ignora.
- **Decisão:** no SQLite, o sistema reserva a gravação antes de ler. O segundo toque espera o primeiro terminar e encontra o pedido já pago.
- **Por quê na raiz:** a mesma trava protege pagamento, estorno, carrinho, cupom e código do 2FA. Corrigir em um lugar só cobre todos.
- **O preço disso:** no SQLite as gravações ficam em fila. Para muitas compras ao mesmo tempo, o PostgreSQL continua sendo a escolha certa.

### Reserva para pagar na retirada tem prazo

- **Problema:** quem escolhia pagar na loja e não aparecia segurava o estoque para sempre.
- **Decisão:** o cliente tem 3 dias para buscar (de 1 a 60, em Regras de venda, Reservas). O prazo aparece no checkout, em Meus Pedidos e na mensagem de pedido pronto. Quando a loja avisa que está pronto, ele recomeça.
- **Depois do prazo:** o pedido é cancelado, o produto volta ao estoque e o cliente é avisado, sempre entre 9h e 20h.
- **O prazo fica gravado no pedido:** mudar a regra depois não encurta o que já foi prometido. Pedidos de antes desta mudança não têm prazo e continuam dependendo da loja.

### Cupom com limite por cliente exige WhatsApp confirmado

- **Problema:** outro e-mail com um telefone inventado liberava o cupom de novo.
- **Decisão:** cupom com limite por cliente só vale para conta com WhatsApp confirmado por código. O número usado fica gravado no pedido, cifrado: trocar o número da conta não libera outro uso.
- **O preço disso:** um passo a mais para o cliente, e o WhatsApp da loja precisa estar conectado para enviar o código. Cupom sem limite por cliente continua direto.

### O cupom da campanha é de cada conta, e quem manda é a campanha

- **Problema:** um código único de campanha vaza em grupos de promoção, e um cupom com prazo gravado continua valendo se o gestor encerrar a campanha antes.
- **Decisão:** cada conta recebe um código próprio ao usar o carrinho. O percentual, o prazo e o limite são lidos da campanha que está no ar a cada compra, não do cupom.
- **Por quê:** tirar do ar, trocar ou corrigir a campanha vale na hora para todos os cupons já criados. Duas contas com o mesmo WhatsApp somam no mesmo limite, mesmo comprando ao mesmo tempo.
- **O preço disso:** o banco guarda um cupom por conta. A manutenção apaga os de campanha encerrada que ninguém usou; os usados ficam como histórico do pedido.
- **O que ainda passa:** quem tem dois números de verdade usa duas vezes.

### Um servidor e um banco por cliente

- **Decisão:** cada loja tem a sua instalação, em vez de dividir um banco com outras.
- **Por quê:** o erro de uma loja não expõe os dados de outra.
- **O preço disso:** cada atualização precisa ser aplicada em cada instalação.

### Aviso do WhatsApp só entra assinado
- **Problema:** a loja esperava uma senha em cada aviso do Wuzapi, mas ele não manda senha. Ele assina o aviso com uma chave (HMAC), e a loja nunca cadastrava essa chave. Tudo era recusado, e os testes não viam porque enviavam a senha por conta própria.
- **Decisão:** a loja cadastra a chave ao conectar, repete o cadastro de hora em hora e confere a assinatura do corpo inteiro. Se alguém mudar uma letra do aviso, ele é recusado.
- **O preço disso:** o Wuzapi precisa de uma chave fixa de 32 caracteres (`WUZAPI_GLOBAL_ENCRYPTION_KEY`). No Mac ela é criada sozinha; em produção, quem instala preenche.

### A loja usa só o PostgreSQL

- **Problema:** o SQLite deixa um gravar por vez, e no teste de fogo a loja ficou lenta nos picos. Ele também é um arquivo sem usuário nem senha: quem copia o arquivo leva os dados.
- **Decisão:** em 26/12/2026, o PostgreSQL 16 passou a ser o único banco escolhido para a loja. O SQLite fica só nos testes rápidos.
- **Por quê não os dois:** seriam dois comportamentos para conferir e dois lugares com dados de cliente.
- **O preço disso:** é mais um programa para instalar, atualizar e guardar em backup.

### Fila antes do banco, e não só mais conexões

- **Problema:** no teste de fogo a loja travava inteira. As 40 threads esperavam uma das 15 conexões, e quem tinha conexão esperava uma thread.
- **Decisão:** cada requisição espera a vez sem segurar nada. São 30 vagas para a loja e 10 para a IA, somando as 40 threads, com 60 conexões no total. Quem espera demais recebe um aviso para tentar de novo.
- **Por quê:** só aumentar as conexões empurraria o travamento para um pico maior. Com vagas separadas, muita conversa com a IA não tira o lugar de quem está comprando.
- **O preço disso:** no pico a pessoa espera alguns segundos, e a loja usa até 60 das 100 conexões que o PostgreSQL aceita de fábrica.

### Aviso automático espera a vez

- **Problema:** vários avisos saindo juntos parecem disparo em massa, e o WhatsApp pode bloquear o número da loja.
- **Decisão:** os avisos saem um por vez, com intervalo sorteado de 20 a 40 segundos ([`notice_pace.py`](../app/services/notice_pace.py)). Pedido de atendente e reserva vencendo passam na frente, e lembrete de venda fica por último. A conversa com o cliente e o código de acesso saem na hora.
- **O preço disso:** são cerca de 120 mensagens por hora. Acima disso o aviso atrasa, mas não se perde.

### Equipe só é avisada com a loja aberta

- **Problema:** uma venda de madrugada acordava quem separa e quem entrega, e o aviso se perdia entre outras mensagens.
- **Decisão:** o cliente recebe a confirmação na hora, a qualquer hora. O aviso da equipe espera a loja abrir, pelo horário e pelos dias fechados do painel, e cada pessoa recebe um resumo só ([`opening_summary.py`](../app/services/opening_summary.py)).
- **Por quê montar o resumo só na abertura:** quem recebe e o que ainda vale são conferidos naquele momento. Pedido cancelado de madrugada não entra, e mudar o horário no painel vale para o que já está esperando.
- **O preço disso:** fora do horário ninguém da equipe fica sabendo pelo WhatsApp. O pedido aparece no painel na hora.

### O entregador é escolhido quando o pedido entra em preparação

- **Problema:** com dois ou três entregadores, todos recebiam o mesmo aviso, com o mesmo link, na hora da venda. Dois podiam ir buscar o mesmo pedido, e o sistema não sabia quem entregou.
- **Decisão:** ao marcar "Em preparação", a loja vê o endereço e escolhe quem leva. Só essa pessoa é avisada, com um link próprio, e recebe outro aviso quando o pedido fica pronto ([`courier_delivery.py`](../app/services/courier_delivery.py)).
- **Por quê nesse momento:** o entregador vem a caminho enquanto o pedido é separado. Chamar só no fim deixaria o produto parado, e chamar na venda seria cedo demais.
- **Quando ele não pode ir:** ele toca em "Não posso ir", a loja é avisada e escolhe outro. Ele sai da lista só naquele pedido. A loja também pode trocar até a saída, e o anterior é avisado.
- **Idempotência:** repetir a mesma ação não envia de novo. Se duas pessoas da loja escolherem ao mesmo tempo, uma escolha só vale e um entregador só é chamado.
- **O preço disso:** se ninguém marcar "Em preparação", o entregador não fica sabendo. Por isso o aviso de venda lembra disso.

### Mensagens seguidas no WhatsApp viram uma resposta só

- **Problema:** no WhatsApp a pessoa escreve em pedaços ("oi", "tem cafeteira?", "preta"). Responder cada pedaço confunde o cliente e paga a IA três vezes.
- **Decisão:** a loja espera o cliente parar de escrever, junta texto, áudio e foto na ordem e responde uma vez ([`inbound_message_queue.py`](../app/services/inbound_message_queue.py)). Pedido para sair da lista e aprovação de gestor não esperam nem se misturam.
- **Por quê no banco, e não no Redis:** as mensagens já ficavam guardadas no banco até serem respondidas. A espera usa a mesma fila, então uma queda no meio não perde nada e não é preciso mais um serviço.
- **Nas duas conexões:** QR Code e API oficial usam a mesma fila, cada uma com os próprios tempos ([`whatsapp_conversation.py`](../app/services/whatsapp_conversation.py)).
- **O preço disso:** a primeira resposta demora o tempo escolhido, 15 segundos por padrão.

### A IA não atende a própria equipe

- **Problema:** quem recebe os avisos da loja às vezes responde a eles. Com a IA ligada, a resposta era lida como pergunta de cliente e podia abrir um atendimento humano.
- **Decisão:** número cadastrado para receber avisos é reconhecido antes de a mensagem entrar na fila. Ela não é respondida nem guardada. Gestor verificado continua aprovando produto pelo WhatsApp.
- **O preço disso:** alguém da equipe que queira comprar usa o site, ou outro número.

### Foto e áudio do WhatsApp só são baixados se a IA for ler

- **Problema:** o Wuzapi baixava todo arquivo que chegava, mesmo com a IA desligada.
- **Decisão:** o canal entrega só o endereço (na API oficial, o número do arquivo), e a loja baixa a foto ou o áudio na hora de responder. O arquivo não é guardado na loja; fica o que a IA entendeu dele. Só vale endereço do próprio WhatsApp, com limite de tamanho e de duração.
- **O preço disso:** se o canal estiver fora do ar nessa hora, o cliente é convidado a escrever.

### Estorno em dúvida não sai duas vezes

- **Problema:** se o banco falha logo depois da devolução no Mercado Pago, a loja não sabe se o dinheiro voltou. Tentar de novo podia devolver em dobro.
- **Decisão:** cada pedido de estorno leva uma identificação própria, e a loja consulta o Mercado Pago antes de concluir ou repetir ([`refund_service.py`](../app/services/refund_service.py)).
- **O preço disso:** com a conta do Mercado Pago desconectada não há como consultar, e vale a confirmação do gestor, com 2FA.

### A pessoa assume, e a IA espera

- **Problema:** a pausa era fixa em 12 horas e contava do pedido. A IA podia voltar no meio de um atendimento, ou deixar o cliente sem resposta o dia todo.
- **Decisão:** a pausa vale só para aquela conversa, vai de 2 a 12 horas (padrão 5) e recomeça quando a equipe responde pelo celular da loja ([`human_pause.py`](../app/services/human_pause.py)). Só a hora é guardada, nunca o texto.
- **Limite:** a resposta pelo celular só é percebida na conexão por QR Code. Na API oficial, vale a resposta dada pelo sistema.

### A equipe responde sem o celular da loja na mão

- **Problema:** o aviso dizia que um cliente esperava, mas a resposta dependia de alguém pegar o celular da loja. E ele levava o número do cliente para o celular pessoal do colaborador.
- **Decisão:** o aviso leva um resumo e um link pessoal, liberado por código. A pessoa assume, conversa por uma página da loja e a mensagem sai pelo número oficial ([`handoff_desk.py`](../app/services/handoff_desk.py)). Não há login novo: a identificação é o número já cadastrado no painel.
- **O preço disso:** precisa de endereço https público. Sem ele, o aviso orienta a responder pelo celular da loja.

### O CI não confia em nome de versão

- **Problema:** em março de 2026, versões da ação do Trivy, um verificador de segurança, foram trocadas no GitHub para roubar chaves de quem as usava.
- **Decisão:** cada ação, pacote e imagem fica preso ao conteúdo exato, não ao nome. Os fluxos começam sem acesso nenhum, e só a publicação, aprovada pelo dono, pode escrever ([`release.yml`](../.github/workflows/release.yml)).
- **O preço disso:** atualizar vira uma revisão por semana, com o Dependabot.

### As fotos ficam no disco do servidor

- **Problema:** o MinIO guardava as fotos em produção, mas foi encerrado, e as imagens saíram do Docker Hub em setembro de 2026.
- **Decisão:** guardar no disco, no modo que o desenvolvimento já usava. Cada cliente tem um servidor só, e o MinIO existe para dividir arquivos entre vários.
- **O preço disso:** as fotos passam pela aplicação, e o navegador as guarda por um dia. Para mais de um servidor, é preciso ligar um S3 de fora ([`factory.py`](../app/core/storage/factory.py)).

### Senha esquecida é resolvida por uma pessoa

- **Problema:** nem toda loja tem e-mail configurado, e um link de redefinição pode ser interceptado.
- **Decisão:** o administrador confirma por telefone quem é a pessoa e gera um código temporário, enviado pelo WhatsApp.
- **O preço disso:** depende de alguém disponível para atender.

### Quem reserva é o código, e não a IA

- **Problema:** em um teste, a IA respondeu que a reserva estava feita e inventou o código. A tabela de reservas estava vazia.
- **Decisão:** a IA deixou de receber a ferramenta de reservar. O código pergunta quantidade, entrega e contato, grava a reserva e só então manda o link.
- **Por quê:** o cliente acreditaria em uma reserva que a loja não tem.

## Produto

### Feito para quem não é técnico

- **Decisão:** valores em reais com duas casas, situações em português e um botão "Configurar" por função. O que custa menos de um centavo aparece como "menos de R$ 0,01".
- **Por quê:** "R$ 0,1095" parecia mais de um real para quem estava usando.

### Fotos com fundo transparente

- **Problema:** foto com fundo branco vira um quadrado sobre o tema colorido da loja.
- **Decisão:** a vitrine deixou de pintar fundo e borda atrás das fotos e do logotipo, e o cadastro orienta a enviar PNG ou WebP transparente.
- **Por quê:** recortar por IA é cobrado por imagem e pode deformar o produto.

### Encomenda só depois de paga

- **Problema:** produto sem estoque perdia a venda, e ir atrás do fornecedor por um cliente que desiste custa tempo.
- **Decisão:** o cliente paga pelo site e só então a equipe recebe o aviso para comprar ([`cart_service.py`](../app/services/cart_service.py)). Prazo e detalhe são colhidos por um cartão no chat, feito por código, sem gastar IA.
- **Por quê:** o dinheiro garantido vem antes do trabalho. E quem clicou em comprar um produto que acabou não vira encomenda sem aceitar o prazo.
- **O preço disso:** se o fornecedor não tiver, a loja precisa estornar. O detalhe do cliente fica cifrado no banco e nunca vai para o entregador.

### O que ficou de fora

- **Nota fiscal:** exige certificado, regras por estado e manutenção constante. Um sistema fiscal próprio resolve melhor.
- **Servidor MCP próprio:** nenhum usuário da loja precisava dele.
- **Imagens por um terceiro provedor:** a configuração era técnica demais para um gestor.
