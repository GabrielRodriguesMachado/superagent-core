# Página do time

O servidor identifica pessoas pela conta do GitHub e mantém sessões locais no SQLite.
`allowed_authors` é a única lista de pessoas autorizadas. A comparação dos logins ignora maiúsculas.
A API permite ler tarefas, conversas e memória, criar pedidos e encerrar tarefas do canal `page`.
Permite escrever no fio e aprovar planos de tarefas dos canais `page` e `github`.
Também permite corrigir partes existentes da memória.
O front em `/app/` oferece entrada, início, tarefas, fios, assuntos, versões, fichas e busca.
Permite escrever no fio, aprovar planos e encerrar tarefas do canal `page`.
A conversa pessoal está disponível pela API; o front ainda não oferece essa conversa.
O painel “Os meus fios” mostra tarefas seguidas, novidades e planos que precisam da pessoa.

## Canal nativo

Conversas `page` pertencem a um repositório configurado e não têm número de issue.
Um `page_request` candidato inicia a tarefa; um `page_message` candidato envia uma mensagem à thread do worker.
Ambos têm o login da pessoa como autor.
O router cria `page_request` a partir de uma mensagem solta; `page_message` também pode nascer da escrita direta no fio.
Planos e respostas destinados ao fio ficam no núcleo, com efeito persistido, recibo local e deduplicação por efeito.
O comando `approve` e a rota de aprovação podem aprovar o plano; `/aprovar` no fio é uma mensagem comum.
O PR permanece no GitHub, sem `Closes #N`, e encerra a tarefa quando sofre merge ou fechamento.
O router decide mensagens soltas da conversa pessoal. Mensagens escritas dentro de um fio seguem diretamente ao worker.
Fichas e busca de memória de tarefas `page` não estão disponíveis.

## Configuração

O servidor HTTP é iniciado com as opções existentes de webhook, descritas em [ingestão e webhook](ingestao-e-webhook.md).
Defina `SUPERAGENT_OAUTH_CLIENT_ID` e `SUPERAGENT_OAUTH_CLIENT_SECRET` no ambiente do núcleo.
O servidor lê ambas na inicialização. Se qualquer uma faltar ou estiver vazia, toda rota `/auth/` e `/api/` responde 404.
As credenciais de `/github` e `/memory` permanecem independentes.

No OAuth App do GitHub, registre `<endereço público>/auth/callback` como endereço de retorno.
O endereço público deve usar HTTPS, pois os cookies têm o atributo `Secure`.
Alterações das variáveis e de `allowed_authors` exigem reiniciar o núcleo para carregar a configuração.

## Rotas

### GET /auth/login

Gera um `state` aleatório e responde 302 para `https://github.com/login/oauth/authorize`, com `client_id` e `state`.
Não envia `scope` nem `redirect_uri`; o GitHub usa o endereço de retorno registrado no OAuth App.
Grava o cookie `superagent_state` com `HttpOnly; Secure; SameSite=Lax; Path=/auth; Max-Age=600`.

### GET /auth/callback?code=...&state=...

Se o `state` faltar ou diferir do cookie, responde 400 sem chamar o GitHub. A comparação ocorre em tempo constante.
Troca o código em `POST https://github.com/login/oauth/access_token`, enviando `client_id`, `client_secret`, `code` e `Accept: application/json`.
Depois, consulta `GET https://api.github.com/user` com `Authorization: Bearer` para obter o login.
Cada chamada tem prazo de 30 segundos, sem repetição automática.
Se uma chamada falhar ou a troca não devolver `access_token`, responde 502 e não cria sessão.
O token GitHub serve somente à consulta da identidade; não entra no banco, nos logs ou nas mensagens de erro.

Se o login não pertencer a `allowed_authors`, responde 403 com o texto “Esta conta não tem acesso.”, sem criar sessão.
Se pertencer, cria a sessão, apaga o cookie de `state` e responde 302 para `/app/`.
O cookie `superagent_session` recebe `HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=2592000`.

### GET /api/me

Com sessão válida, responde 200 e `{"login": "..."}` em JSON.
Sem sessão válida, responde 401 em JSON.

### POST /auth/logout

Apaga a sessão do banco, apaga o cookie e responde 204. Sem sessão, também responde 204.

## Leituras da página

As rotas de leitura abaixo aceitam `GET` e devolvem JSON.
Sem qualquer uma das variáveis OAuth, respondem 404; sem sessão válida, respondem 401.
Usam a mesma validação de sessão de `/api/me`, incluindo vencimento e `allowed_authors`.
Não dependem do token de `/memory`.
Cada requisição abre o banco somente para leitura, inclusive para validar a sessão.
As consultas mostram apenas tarefas, fichas e partes dos repositórios configurados.
Não há paginação, filtros adicionais, ordenação configurável ou cache.

### GET /api/repositories

Devolve uma lista dos nomes completos dos repositórios configurados, na ordem da configuração.

### GET /api/conversation

Devolve `items` e `daily_limit_reached`. A consulta usa somente o login da sessão, sem aceitar outro login como filtro.
`items` contém os últimos 100 itens da pessoa, em ordem de criação, do mais antigo para o mais novo.
Para mensagens com a mesma data, a ordem de gravação define a posição.
Cada mensagem contém `id`, `speaker` (`person` ou `agent`), `text`, `created_at` e `state`.
O estado pode ser `pending`, `running`, `decided` ou `failed`.
Uma decisão concluída acrescenta `action`. Em `ask`, inclui `options` quando a decisão fornece opções válidas.
Em `new`, `join` e `follow`, `tasks` contém `id`, `title`, `repository` e `stage` de cada tarefa ligada.
Antes do despacho, um pedido novo tem `id = null` e `stage = queued`.
Depois do despacho, a leitura resolve o vínculo para a tarefa e seu estágio atual.
`daily_limit_reached` informa se o orçamento diário do repositório principal foi consumido.
A contagem usa o dia UTC, compartilhado com as outras chamadas do router desse repositório.

Pedidos de revisão da memória também entram em `items`, intercalados pela data e restritos ao login da sessão e aos repositórios configurados.
Cada pedido contém `type: memory_request`, `id`, `repository`, `slug`, `title`, `instruction`, `state`, `version`, `result`, `error` e `created_at`.
O título registra a parte no momento do pedido. O estado vale `queued`, `running`, `done` ou `failed`.
Em `done`, `version` identifica a última versão escrita pela execução, ou é nulo quando não houve escrita.
`result` contém o texto final do agente, limitado aos primeiros 2.000 caracteres.
Em `failed`, `error` contém o motivo curto. Pedidos não passam pela triagem de mensagens.

### Cards do Linear

Com `SUPERAGENT_LINEAR_API_KEY`, o núcleo lê até três cards distintos citados em cada mensagem humana da Conversa ou do fio.
Reconhece `https://linear.app/<espaço>/issue/<IDENTIFICADOR>`, também com sufixo após o identificador.
O identificador contém letras maiúsculas e números, um hífen e um número, como `BREN-123`.
Links repetidos contam uma vez por mensagem; links excedentes são ignorados.
O núcleo faz a leitura no ciclo, antes da decisão da Conversa ou do despacho da mensagem do fio.
Mensagens da página em tarefas originadas no GitHub também participam; issues, comentários e revisões do GitHub não geram leituras.

Cada mensagem humana de `GET /api/conversation` traz `cards`.
Em `GET /api/tasks/<id>`, cada evento humano da página traz `cards`.
Cada item contém `identifier`, `url` e `read`; quando lido, também contém `title` e `state`.
Antes da leitura, a lista fica vazia. Falhas aparecem como `read: false`, sem resposta adicional do agente.
Sem a chave, essas respostas não incluem `cards`, mesmo quando há cópias gravadas.
A Conversa mostra um cartão abaixo de cada mensagem de pessoa para cada item de `cards`, na ordem recebida.
No fio, os cartões aparecem abaixo do pedido `page_request` e das mensagens `page_message`, inclusive em tarefas originadas no GitHub.
Cards lidos mostram identificador, título e estado. Cards não lidos mostram o identificador e o aviso:
“Não consegui ler este card. O pedido seguiu sem ele.”
Se `url` começa com `https://linear.app/`, o cartão abre esse endereço em outra aba, com `rel="noopener noreferrer"`.
Outros endereços não geram link. Os textos dos cartões aparecem literalmente, sem interpretar HTML ou Markdown.
Os cartões usam o estilo dos cartões de tarefa da Conversa e preservam o texto original da mensagem, incluindo seus links.
Quando `cards` está ausente ou vazio, nada é acrescentado à tela. Mensagens do agente não mostram cartões.
A página não exibe a descrição do card nem busca atualizações dele após a leitura.

### GET /api/tasks

Lista tarefas da criação mais recente para a mais antiga.
Cada item contém `id`, `repository`, `channel`, `issue`, `title`, `requester`, `created_at`, `closed_at`, `closed_reason`, `pr_number` e `stage`.
Também contém `unseen`, verdadeiro somente quando a pessoa acompanha a tarefa e tem novidade não vista no fio.
`channel` vale `github` ou `page`. No canal `page`, `issue` é nulo.
`requester` é o autor do evento que originou a tarefa.
`title` usa o último título de issue gravado; na ausência dele, usa o título do evento de origem.

O estágio segue esta precedência:

- `merged`: tarefa encerrada com `closed_reason = merged`.
- `closed`: tarefa encerrada por outro motivo.
- `plan_pending`: tarefa aberta com `approval = before_code` cuja revisão mais recente existe e não tem `approval_state = accepted`.
- `pr_open`: outra tarefa aberta com PR.
- `awaiting_reply`: outra tarefa aberta com ocorrência `awaiting_reply` aberta no vigia.
- `working`: outra tarefa aberta.

Uma tarefa sem revisão de plano segue as regras de PR, espera por resposta e trabalho.
Se a ocorrência fechar e a tarefa continuar aberta, sem PR e sem plano pendente, a próxima leitura mostra `working`.
Enquanto o `dispatch` não cria a tarefa, o pedido aparece com `stage = queued` e `id = null`.
O item contém título, repositório, solicitante, data do pedido e `channel = page`; os campos de issue, PR e encerramento são nulos.
Quando a tarefa existe, ela substitui o item `queued`.
Itens `queued` têm `unseen` falso e não aparecem em “Os meus fios”.

### GET /api/tasks/<id>

Devolve os campos da lista e acrescenta `events`, `plans`, `can_act` e `following`.
`following` informa se a pessoa da sessão acompanha a tarefa.
`can_act` é verdadeiro em toda tarefa aberta, dos canais `page` e `github`.
Esse campo não autoriza encerrar tarefas `github` pela página.
Tarefa inexistente ou de repositório não configurado responde 404.

`events` reúne os eventos gravados da conversa da tarefa e do PR dela, do mais antigo para o mais novo.
No canal `page`, o fio reúne `page_request`, `page_message` e os textos do agente com `kind = agent_comment`.
Inclui também os eventos gravados do PR da tarefa.
No canal `github`, o fio reúne os comentários da issue e do PR e as mensagens `page_message` escritas pela página.
A ordenação usa data, origem do registro e ordem de gravação para desempate.
Cada evento contém `kind`, `author`, `title`, `body`, `created_at` e `plan_approval`.
`plan_approval` é booleano: vale verdadeiro somente quando o núcleo gravou `reason = plan_approval` no evento.
`plans` contém `revision`, `plan`, `approval_state` e `approver`, por revisão crescente.

### GET /api/me/threads

Devolve as tarefas abertas que a pessoa acompanha e as encerradas que ela acompanha e ainda têm novidade não vista.
Cada item contém os campos de `/api/tasks`, mais `needs_you` e `last_activity_at`.
`needs_you` é verdadeiro quando `stage` é `plan_pending` ou `awaiting_reply`.
A ordem coloca primeiro os itens com `needs_you`; dentro de cada grupo, usa `last_activity_at` do mais novo para o mais antigo.

### Acompanhamento e novidade

Sem escolha gravada, a pessoa acompanha tarefas cujo evento de origem ela escreveu, ou em cuja conversa ou PR ela participou.
Quem aprovou alguma revisão do plano também acompanha, inclusive quando a entrega da aprovação ao worker está pendente.
A escolha explícita prevalece sobre essas regras. A conta definida por `agent_login` nunca acompanha tarefas.
As comparações de login não diferenciam maiúsculas.

Novidade é um evento, texto do agente ou revisão do plano posterior à última visita, escrito por outro autor ou pelo agente.
O que a própria pessoa escreveu não é novidade. Sem visita gravada, todo conteúdo de outro autor conta como não visto.
`last_activity_at` usa a data mais recente desses registros, incluindo conteúdo da própria pessoa.
As revisões usam a data do efeito de publicação do plano, gravado junto da revisão.
Ler o fio não marca uma visita; somente a rota `seen` faz essa escrita.
Escolhas e visitas afetam somente as leituras da pessoa da sessão. A API não lista seguidores nem visitas de outras pessoas.

### POST /api/tasks/<id>/follow, /unfollow e /seen

As três rotas aceitam JSON `{}` e usam a proteção de escrita da página: OAuth, sessão válida e `Origin` do mesmo host.
Sem sessão, respondem 401. Com `Origin` de outro host, respondem 403.
Tarefa inexistente ou de repositório não configurado responde 404.
Valem para os canais `page` e `github`, tanto em tarefas abertas quanto encerradas.

`follow` grava a escolha de acompanhar; `unfollow` grava a escolha de não acompanhar. Repetir a mesma escolha não altera o estado.
`seen` grava o instante atual como última visita da pessoa ao fio, sem alterar a escolha de acompanhamento.
As respostas de sucesso têm status 200 e corpo `{"ok": true}`.
Essas operações escrevem somente no banco local. Não escrevem no GitHub nem acionam `wake`.

### GET /api/memory/index

Devolve o conteúdo de `/memory/index`: `repository`, `slug`, `title`, `description` e `records` por parte atual.
Acrescenta `written_at` e `versions`.
`written_at` é o horário de disparo da rodada ou a data da gravação pela pessoa.
`versions` conta todas as versões da parte, incluindo remoções.

### GET /api/memory/subjects/<slug>

Devolve as partes atuais do assunto, como `/memory/subjects/<slug>`.
Cada parte contém `repository`, `slug`, `title`, `description`, `state`, `issues` e `records`.
Acrescenta `evidence`, `written_at` e `versions`.
Cada parte também traz `author` e `reason`: login e motivo da pessoa, ou valores nulos para versões de rodada.
`issues` preserva as referências gravadas; `records` contém somente fichas dos repositórios configurados.
Sem parte atual no grupo, responde 404.

### GET /api/memory/subjects/<dono>/<repositório>/<slug>/versions

Lista todas as versões da parte, na ordem de gravação, da mais antiga para a mais nova.
Cada versão contém `title`, `description`, `state`, `evidence`, `written_at`, `removed`, `author` e `reason`.
`author` e `reason` são nulos nas versões de rodada. Nas versões humanas, contêm o login e o motivo.
`written_at` usa a data da gravação humana ou o horário de disparo da rodada.
Na remoção, `removed` é verdadeiro e os quatro campos de conteúdo são nulos.
A remoção permanece no histórico, mas retira a parte das consultas atuais.
Parte sem histórico ou de repositório não configurado responde 404.

### GET /api/memory/records

Lista fichas pelo encerramento da tarefa, da mais recente para a mais antiga.
Cada item contém `repository`, `issue`, `title`, `pr_number` e `closed_at`.

### GET /api/memory/records/<dono>/<repositório>/<issue>

Devolve o mesmo conteúdo de `/memory/records/<dono>/<repositório>/<issue>`.
A ficha contém `request`, `cause`, `change`, `files`, `review`, `repository`, `issue`, `title` e `pr_number`.
Ficha inexistente ou de repositório não configurado responde 404.

### GET /api/memory/rounds/last

Seleciona a rodada de notas concluída com disparo mais recente no grupo.
Sem rodada concluída, responde 404.
`at` contém o horário de disparo; `records` conta as fichas vinculadas à rodada nos repositórios configurados.
`parts` lista as partes gravadas, com `repository`, `slug`, `title`, `new` e `overwrote_person`.
`overwrote_person` é verdadeiro quando a versão anterior, desconsiderando as gravações da própria rodada, era de pessoa.
O aviso permanece verdadeiro se a rodada gravar a mesma parte novamente.
Se a rodada gravou a parte mais de uma vez, a lista usa sua última versão naquela rodada.
`new` é verdadeiro quando a rodada criou a parte: nenhuma versão anterior pertence a uma pessoa ou a outra rodada.
Se a mesma rodada gravar várias versões da parte nova, `new` continua verdadeiro.
Em remoções, o título é nulo.

### GET /api/search?q=...

Devolve `tasks`, `parts` e `records`. Com `q` de menos de dois caracteres, as três listas ficam vazias.

- `tasks`: busca existente do núcleo, limitada a dez resultados, com os campos de `/api/tasks`.
  A busca mantém a classificação por relevância e os termos com pelo menos três caracteres.
- `parts`: partes atuais cujo `slug`, `title`, `description` ou `state` contém o texto, sem diferenciar maiúsculas.
  Usa os campos de `/api/memory/index`.
- `records`: fichas cujo título, `request`, `cause`, `change` ou caminho em `files` contém o texto, sem diferenciar maiúsculas.
  Usa os campos de `/api/memory/records`, na mesma ordem.

## Escrita de pedidos e tarefas

As rotas abaixo usam a proteção de escrita da página: sessão válida, `Origin` do mesmo host e corpo JSON do tipo objeto.
O login da sessão identifica o autor e o aprovador. Campos de autoria enviados no JSON não substituem esse login.
Sem OAuth configurado, a resposta é 404; sem sessão válida, 401; com `Origin` ausente ou de outro host, 403.
Tipo de conteúdo diferente de `application/json` retorna 415; JSON inválido retorna 400.
O limite do corpo HTTP destas rotas é 128.000 bytes, para comportar 10.000 caracteres, inclusive com escapes Unicode do JSON.
Acima desse limite, a resposta é 413. O limite do campo `body` continua sendo 10.000 caracteres.
Cada escrita aceita aciona o `wake` após a persistência, inclusive repetições válidas.
Escritas recusadas não acionam o `wake`.

### POST /api/conversation/messages

Recebe `body`, com 1 a 10.000 caracteres, e `repository` opcional ou nulo.
Se informado, o repositório deve constar na configuração; a comparação ignora maiúsculas.
Repositório não configurado, campo inválido, texto vazio ou acima do limite retorna 400.
Sem `policy = "router"`, responde 409. A proteção de escrita é a mesma das outras rotas da página.
Grava a mensagem como `pending`, com o login da sessão em minúsculas, e aciona o `wake` após a persistência.
Responde 201 com `{"ok": true}`. O passo `route` decide o destino; o envio HTTP não chama o modelo.
Somente a decisão `new` cria pedidos candidatos para o `dispatch`.
`POST /api/requests` responde 404.

### POST /api/tasks/<id>/messages

Recebe `body`, com 1 a 10.000 caracteres, e recusa texto composto somente por espaços.
Aceita tarefas abertas dos canais `page` e `github`.
Grava um evento `page_message` candidato na conversa da tarefa, com o login da sessão.
O `dispatch` prepara e envia o `tell` pelo fluxo normal de efeitos, sem triagem pelo router.
Nas tarefas `github`, a mensagem fica ligada à conversa da issue, mas o núcleo não publica seu texto no GitHub.
A resposta do agente segue para a issue, como a resposta a um comentário dela.
Em `before_code`, sem plano aprovado, a mensagem gera uma revisão nova do plano, publicada na issue.
O texto `/aprovar` enviado por esta rota é uma mensagem comum e não aprova o plano.
Tarefa encerrada retorna 409. Texto inválido retorna 400.

### POST /api/tasks/<id>/plans/<revisão>/approve

Recebe um objeto JSON, que pode ser vazio. Usa a mesma aprovação do comando `approve`, com o login da sessão como aprovador.
Somente a revisão mais recente pode ser aprovada. Repetir a chamada responde 200 e não cria outro efeito.
Aceita tarefas dos canais `page` e `github`. A aprovação pela rota não publica comentário na issue.
Revisão antiga, tarefa `at_pr` ou encerrada retorna 409.
Se a aprovação lançar `BBError`, a rota responde 502.

### POST /api/tasks/<id>/close

Recebe um objeto JSON, que pode ser vazio. Encerra a tarefa `page` aberta com motivo `closed`, sem fechar o PR.
Repetir a chamada responde 200 sem alterar o registro. Tarefa do canal `github` retorna 409.

As ações sobre tarefas respondem 200 com `{"ok": true}` quando aceitas.
Tarefa inexistente ou de repositório não configurado retorna 404.

## Escrita de partes da memória

Estas rotas usam a sessão da página e não dependem do token de `/memory`.
Uma função comum aplica a proteção de escrita, compartilhada com as rotas de pedidos e tarefas:

- OAuth não configurado: 404. Sessão ausente, vencida ou inválida: 401.
- `Origin` ausente ou com host diferente de `Host`: 403.
- `Content-Type` diferente de `application/json`: 415.
- Corpo acima de 20.000 bytes: 413.
- Corpo JSON inválido ou diferente de objeto: 400.

O login vem da sessão. Cada operação aceita grava uma versão com login, data e motivo, sem rodada associada.
Uma resposta de sucesso é 200 com `{"ok": true}`.

### PUT /api/memory/subjects/<dono>/<repositório>/<slug>

Recebe `title`, `description`, `state`, `reason` e `base`.
Os textos de conteúdo são obrigatórios, não podem conter somente espaços e aceitam até 80, 200 e 1.000 caracteres, respectivamente.
A versão nova copia `issues` e `evidence` da versão atual.
Para recuperar uma parte removida, use a restauração.

### POST /api/memory/subjects/<dono>/<repositório>/<slug>/restore

Recebe `version`, `reason` e `base`.
`version` é um inteiro que indica a posição na rota de versões, começando em 1.
A operação copia todo o conteúdo indicado e grava o motivo `Restaurada a versão N: ` seguido de `reason`.
Uma posição inexistente ou uma versão de remoção retorna 400.

### DELETE /api/memory/subjects/<dono>/<repositório>/<slug>

Recebe `reason` e `base`. Acrescenta uma versão de remoção, preservando as anteriores.
Se a versão atual já for uma remoção, responde 404 sem gravar outra versão.
Restaurar uma versão anterior traz a parte de volta.

### Campos e concorrência

`reason` é obrigatório, não pode conter somente espaços e aceita de 1 a 200 caracteres antes do prefixo de restauração.
`base` é um inteiro positivo: o campo `versions` da leitura, incluindo remoções.
Se a contagem atual for diferente, a resposta é 409 e nada é gravado.
A conferência e a inserção usam a mesma transação.
Campos ausentes, tipos incorretos ou valores fora dos limites retornam 400.
Parte sem histórico ou repositório não configurado retorna 404. As rotas não permitem criar partes novas.

Índice, assunto e ficha usam as mesmas funções de montagem que `/memory`, com os campos adicionais da página.
A rodada de notas deve preservar correções humanas, salvo quando uma tarefa sua mudar aquele ponto no código.
Nesse caso, deve citar a tarefa em `evidence`. O motivo da correção está em `reason`.

## Pedidos de revisão da memória

### POST /api/memory/subjects/<dono>/<repositório>/<slug>/requests

Recebe um objeto JSON com `instruction`, texto de 1 a 2.000 caracteres.
Reutiliza as proteções de escrita: OAuth, sessão válida, origem com o mesmo host, `application/json` e corpo de até 20.000 bytes.
Sem OAuth, responde 404; sem sessão, 401; origem inválida, 403; tipo de conteúdo inválido, 415.
Corpo acima do limite responde 413; JSON ou instrução inválidos respondem 400.
Repositório não configurado ou parte sem versões responde 404. Parte removida ou ausência de `[notes]` responde 409.
O login vem da sessão. A gravação guarda a parte, seu título, a instrução, a data e o estado `queued`.
Depois de confirmar a gravação, aciona `wake` e responde 201 com `{"ok": true}`.
O agente de notas processa a fila compartilhada do grupo. O resultado aparece em `GET /api/conversation` somente para quem pediu.
Não há tela para esse pedido nem criação de parte nova por essa rota.

## Front

Consulte o [mapa das funcionalidades](../funcionalidades.md) para ver os nomes e as rotas das telas.

O projeto `web/` usa React, TypeScript e Vite. A navegação oferece Conversa, Início, Tarefas, Assuntos e Fichas, nessa ordem, e busca.
A tela inicial é `#/conversa`; `#/` também abre a conversa. Início fica em `#/inicio`. As tarefas usam `#/tarefas` e `#/t/<id>`; recarregar a página mantém a tela.
O tema segue a preferência do sistema, com cores da maquete e fonte Inter Variable local.
Até 899 px, a navegação fica no topo. Desde 900 px, fica na barra lateral com fundo próprio.
A barra mostra o login e “Sair”, que chama `POST /auth/logout`. A interface também permite editar, restaurar e remover partes da memória.

Antes de mostrar dados, o front consulta `/api/me`. Com 401, mostra somente “Entrar com o GitHub”, ligado a `/auth/login`.
Com 404 nessa consulta, mostra “A entrada de pessoas não está configurada neste núcleo.”
Qualquer leitura ou escrita com 401 volta à entrada. Durante leituras iniciais, aparece “Carregando…”.
Nas falhas, aparece “Não foi possível ler os dados.” e “Tentar de novo”. O botão repete a leitura.
Uma falha interrompe a releitura periódica até a repetição manual.

### Os meus fios e novidades

O painel consulta `GET /api/me/threads` em todas as telas autenticadas.
Desde 1200 px, ocupa uma coluna fixa à direita, com rolagem própria.
Abaixo disso, o item “Meus fios” na navegação abre a tela `#/meus-fios`.
Cada linha abre o fio e mostra título, estado e repositório.
Itens com `needs_you` aparecem primeiro, com a marca “precisa de você”; a ordem recebida é preservada dentro de cada grupo.
Um ponto com o rótulo “Novidade não vista” identifica os itens com `unseen` verdadeiro.
Sem itens, aparece “Nenhuma tarefa seguida.”
Com a aba visível, a leitura se repete a cada 15 segundos. Uma falha interrompe a releitura até a repetição manual.

O título da aba acompanha a tela e termina com “· Superagent” nas áreas principais.
Exemplos: “Tarefas · Superagent” e “Assuntos · Superagent”.
No fio, usa o título da tarefa. Partes e fichas usam o nome da área correspondente.
Quando o painel tem itens com `unseen` verdadeiro, o título recebe a contagem: “(2) Tarefas · Superagent”, por exemplo.
Sem novidades, o prefixo não aparece.

### Conversa

`#/conversa` consulta `GET /api/conversation` e mostra as mensagens na ordem recebida.
Ao abrir, a tela rola até o fim. Mensagens da pessoa ficam à direita, com fundo; respostas e avisos do agente ficam à esquerda.
A rolagem de abertura se ajusta novamente após o carregamento das fontes, para manter a última mensagem inteira acima da caixa.
O título da aba é “Conversa · Superagent”, com o contador de novidades dos fios quando houver.

A caixa fica presa ao fim da janela, com 16 px abaixo, inclusive com poucas mensagens ou nenhuma.
A página inteira rola; o fundo da área da caixa impede que as mensagens apareçam atrás ou abaixo dela.
Ao abrir, a última mensagem fica acima da caixa. Os avisos de erro continuam acessíveis junto dela.
Esse posicionamento vale nas duas larguras da página e com o painel “Os meus fios” visível.
As outras telas, inclusive o fio de uma tarefa, mantêm 60 px de espaço inferior.
A caixa usa os repositórios de `GET /api/repositories`.
A primeira opção, “Automático”, envia somente `body` para `POST /api/conversation/messages`.
Quando a pessoa escolhe um repositório, o envio inclui `repository`.
Texto vazio, somente espaços ou acima de 10.000 caracteres desabilita o envio.
Enter envia; Shift+Enter quebra a linha. A caixa cresce com o texto até 240 px.
Durante o envio, os campos ficam desabilitados e o botão mostra “Enviando…”.
Após sucesso, a caixa limpa o texto e a conversa relê os dados.
Em falhas, preserva o texto e mostra “Não foi possível enviar.” e “Tentar de novo”. Nenhuma escrita é repetida automaticamente.

Mensagens `pending` e `running` mostram “Decidindo…” embaixo.
Com `daily_limit_reached` verdadeiro, somente mensagens `pending` mostram “O limite de hoje do agente foi atingido. A mensagem fica na fila.”
Mensagens `running` continuam mostrando “Decidindo…”, mesmo com o limite atingido.
Uma decisão `new` mostra um cartão por tarefa, com título, repositório e estado, ligado ao fio.
Pedidos com `id` nulo mostram “na fila”, sem link.
`join` mostra “Juntei à tarefa”; `follow` mostra “Já existe esta tarefa. Você passou a seguir.”, com o cartão correspondente.
`none` mostra a linha discreta “Sem pedido de trabalho nesta mensagem.”
As respostas `answer` e perguntas `ask` aparecem nos itens do agente.

Perguntas com `options` mostram um botão por opção. O texto aparece literalmente, sem interpretar HTML ou Markdown.
O clique envia a opção como nova mensagem, com o repositório selecionado quando houver, sem apagar o rascunho da caixa.
Se existe uma mensagem da pessoa depois da pergunta, os botões ficam desabilitados.
O componente dos botões é compartilhado com as opções dos planos no fio.
Uma mensagem com falha mantém o aviso do agente e oferece “Enviar de novo”, que recoloca o texto na caixa sem enviar.

Pedidos de memória aparecem entre as mensagens, na ordem cronológica fornecida pela API.
Cada cartão mostra “Pedido ao agente de notas”, título da parte, repositório, instrução e estado.
`queued` aparece como “na fila”; `running`, como “em andamento”; `failed`, como “falhou”, com o motivo.
`done` com versão mostra “concluído” e “Ver a versão nova”, que abre a parte.
Sem versão, `done` mostra “concluído: o agente não alterou a parte”.
A frase final aparece abaixo. Acima de quatro linhas, fica recolhida, com “Mostrar tudo” e “Mostrar menos”.
Pedidos de memória não desabilitam as opções das mensagens anteriores.

Com a aba visível, a conversa relê os dados a cada cinco segundos enquanto houver mensagens `pending` ou `running`.
Nos demais casos, relê a cada quinze segundos, inclusive quando há pedidos de memória `queued` ou `running`.
A releitura preserva o rascunho e não força a rolagem.
Falhas de leitura mantêm os dados e interrompem a releitura até a repetição manual.

### Tarefas e fio

A lista consulta `/api/tasks` e separa “Abertas” e “Concluídas”, com contagens.
Os estados são “na fila”, “plano à espera de aprovação”, “PR aberto”, “aguardando resposta”, “em andamento”,
“entrou no código” e “encerrada sem merge”.
Pedidos “na fila” ainda não têm tarefa e não oferecem link para um fio.
Planos pendentes e tarefas que aguardam resposta têm a mesma prioridade e aparecem primeiro nas abertas, com ponto âmbar.
A ordem inicial dentro de cada grupo segue a criação mais recente.
No desktop, os cabeçalhos ordenam Tarefa, Estado, Repositório, Pedida por e Criada, preservando essa prioridade.
Abaixo de 900 px, as tarefas aparecem em lista.
Na tabela e na lista, tarefas com `unseen` verdadeiro mostram o mesmo ponto de novidade do painel.
Na lista, tabela e fio, o repositório mostra somente o nome, em fonte mono; o atributo `title` contém o nome completo.
As datas usam o horário local no formato `16 nov, 20:17`.

No topo de Tarefas, o link “Pedir pela Conversa” abre `#/conversa`.
O front não envia pedidos para `/api/requests`.
Quando o núcleo cria a tarefa, ela substitui o pedido na fila.

A lista e o fio mostram a origem “página” ou “issue”.
Tarefas `page` não mostram número nem link de issue; quando têm PR, mostram o link dele.
Com a aba visível, a lista e o fio aberto releem os dados a cada 15 segundos.
A releitura mantém o conteúdo montado, o texto digitado e a rolagem, sem mostrar carregamento sobre os dados existentes.
Em falhas de releitura, os dados e o rascunho continuam visíveis junto ao aviso de leitura.

O fio consulta `/api/tasks/<id>` e mostra os metadados e links da issue e do PR, quando existir.
Os eventos seguem a ordem da API. Mensagens da pessoa conectada ficam à direita, com fundo; as demais ficam à esquerda, com autor.
Eventos `ci_failure` e `pr_conflict` aparecem como linhas curtas.
Somente eventos com `plan_approval` verdadeiro aparecem como “plano aprovado por LOGIN”, tanto na issue quanto no PR.
Um `/aprovar` não aceito pelo núcleo permanece como mensagem comum. O front não interpreta o comando.
Se o primeiro evento tiver tipo `issue` ou `page_request`, aparece como seção “Pedido”, na largura toda e sem fundo.
O pedido começa recolhido em cerca de 12 linhas; “Mostrar tudo” expande o documento e “Mostrar menos” o recolhe.

Um corpo iniciado por `Plano — revisão N` cede sua posição à caixa da revisão N, com o texto de `plans`.
Cada revisão aparece uma vez, com seu número. O aprovador aparece somente quando `approval_state` é `accepted` e existe `approver`.
Revisões sem comentário correspondente aparecem após os eventos, na ordem fornecida pela API, sem data inventada.
Nos planos do canal `page`, um bloco final `opcoes` vira botões quando contém duas a quatro linhas não vazias,
cada uma com até 60 caracteres. A página retira o bloco somente do texto exibido.
O plano gravado e a descrição do PR conservam o bloco. Blocos inválidos permanecem como código.
O texto de cada opção aparece literalmente, sem interpretar HTML ou Markdown.
Somente a revisão mais recente, com `can_act` verdadeiro e sem mensagem de pessoa posterior à revisão, oferece botões habilitados.
Revisões antigas mostram as opções desabilitadas. Durante o envio, os botões também ficam desabilitados.
O clique envia o texto como `body` para `POST /api/tasks/<id>/messages`, preserva o rascunho e relê o fio após sucesso.
Uma opção `/aprovar` é uma mensagem comum e não aprova o plano.
Falhas mostram um aviso, sem repetição automática do envio. Os textos da interface usam português do Brasil.
As opções não se aplicam às respostas após a aprovação nem às tarefas do canal `github`.
Os corpos dos eventos e planos usam Markdown com GFM, com títulos de até 16 px.
Comentários HTML, incluindo marcas internas de efeitos, são removidos antes da renderização. O restante do HTML permanece como texto, sem execução.

O fio mostra “Seguir” quando `following` é falso e “Deixar de seguir” quando é verdadeiro.
Os botões enviam `{}` para `POST /api/tasks/<id>/follow` ou `/unfollow` e atualizam o fio e o painel após sucesso.
Abrir o fio envia `{}` para `POST /api/tasks/<id>/seen`, mesmo quando não há novidade.
Se uma releitura trouxer `unseen` verdadeiro enquanto o fio permanece aberto, a tela marca como visto novamente.
Após marcar como visto, somente o painel é relido para atualizar os indicadores e a contagem da aba.
Falhas mostram um aviso; a pessoa pode repetir a ação, sem repetição automática da escrita.

Com `can_act` verdadeiro, a caixa de mensagem aparece embaixo, sem seletor de repositório, nos canais `page` e `github`.
Ela envia `body` para `POST /api/tasks/<id>/messages` e relê o fio após sucesso.
Os estados de envio, a limpeza da caixa, os atalhos e a preservação do texto em falhas seguem a caixa da Conversa.

Quando o estágio é `plan_pending` e `can_act` é verdadeiro, a revisão mais recente não aprovada oferece “Aprovar”.
O botão chama `POST /api/tasks/<id>/plans/<revisão>/approve` e relê o fio para mostrar “aprovado por LOGIN”.
Após o clique, mostra “Aprovando…” e fica desabilitado até a leitura confirmar a aprovação ou ocorrer uma falha.
Revisões antigas ou já aprovadas não oferecem o botão. Em falhas, a tela avisa e mantém a ação disponível.

Somente tarefas do canal `page` com `can_act` verdadeiro oferecem “Encerrar tarefa”.
O botão pede confirmação e avisa: “O PR, se existir, continua aberto no GitHub.”
Confirmar chama `POST /api/tasks/<id>/close` e relê o fio para mostrar a tarefa encerrada, sem os controles de ação.
Cancelar não envia requisição. Em falhas, a tela avisa e mantém a confirmação disponível.

Se `can_act` for verdadeiro no canal `github`, o fio oferece mensagem e aprovação do plano elegível, sem encerramento.
Mostra “Esta tarefa nasceu numa issue. O que você escreve aqui não aparece no GitHub.”
Com `can_act` falso, mantém “Esta tarefa nasceu numa issue. Responda no GitHub.”, com o link da issue.
O núcleo atual retorna `can_act` falso para `github`; os controles seguem o valor recebido, sem alterar as permissões da API.

### Início

`#/inicio` reúne quatro leituras independentes. A falha de um bloco não esconde os demais.

- “Planos à espera de aprovação” consulta `/api/tasks` e mostra tarefas com `stage = plan_pending`, ligadas ao fio.
  Sem tarefas nesse estágio, o bloco não aparece.
- “Última rodada do agente de notas” consulta `/api/memory/rounds/last` e mostra data, quantidade de fichas e quantidade de partes.
  Cada parte tem link e marca “nova” ou “alterada”. Título nulo aparece pelo slug, como “removida”, sem link.
  Se `overwrote_person` for verdadeiro, a parte mostra “reescreveu uma correção de pessoa”, inclusive nas remoções.
  Com 404, mostra “Nenhuma rodada concluída ainda.”
- “Mapa do time” consulta `/api/memory/subjects/servicos` e mostra repositório e primeira frase do estado, com link para a parte.
  Com 404, o bloco não aparece.
- “Últimas fichas” consulta `/api/memory/records` e mostra as quatro primeiras fichas, com o link “Ver todas”.

### Assuntos e versões

`#/assuntos` consulta `/api/memory/index` e agrupa as partes pelo slug, mostrando títulos e repositórios em uma linha por assunto.
A ordem usa o `written_at` mais recente entre as partes de cada assunto, do mais novo para o mais antigo.
O seletor de repositório mostra somente assuntos com uma parte naquele repositório, preservando o agrupamento.

`#/a/<slug>/<repositório>` consulta `/api/memory/subjects/<slug>` e mostra a parte selecionada.
O segmento `<repositório>` contém `dono/repositório` codificado na URL, incluindo a barra como `%2F`.
Quando o assunto possui várias partes, abas permitem trocar o repositório.
A tela mostra título, descrição e estado com uma frase por linha, além das fichas ligadas.
“Sobre esta versão” informa o número da versão, `written_at` e `evidence`.

Ao abrir “Versões”, a tela consulta `/api/memory/subjects/<dono>/<repositório>/<slug>/versions`.
A numeração segue a ordem de gravação, incluindo remoções; a exibição começa pela mais nova.
Cada versão abre a comparação com a anterior. A primeira apresenta seu texto inicial.
Cada versão mostra o login do autor, ou “agente de notas” quando `author` é nulo.
Quando existe, o motivo aparece abaixo. Versões com `removed` aparecem como “removida”.

“Pedir ao agente”, ao lado de “Editar”, abre uma instrução com contador e limite de 2.000 caracteres.
A caixa informa: “O agente de notas confere esta parte contra o código e grava uma versão nova. Leva alguns minutos.”
O envio chama `POST /api/memory/subjects/<dono>/<repositório>/<slug>/requests`, com `instruction`.
O botão de envio fica desabilitado com instrução vazia, acima do limite ou durante o envio.
Após sucesso, mostra “Pedido enviado. Acompanhe na Conversa.”, com link para `#/conversa`.
Nas falhas, preserva a instrução e mostra “Não foi possível enviar.” com “Tentar de novo”, sem repetição automática.
Com 409, mostra “Não dá para pedir agora: a parte foi removida ou o agente de notas não está configurado.”
Com 401, volta à entrada. Partes removidas não oferecem “Pedir ao agente”.

“Editar” abre Título, Descrição, Estado e Motivo, com contadores e limites de 80, 200, 1.000 e 200 caracteres.
Estado contém o texto atual inteiro. A prévia usa a mesma comparação do histórico, antes do envio.
“Salvar” fica desabilitado sem mudança, sem motivo, com conteúdo obrigatório vazio ou acima dos limites.
O envio usa `PUT /api/memory/subjects/<dono>/<repositório>/<slug>`, com os textos, `reason` e `base` igual ao `versions` lido.
Após sucesso, a tela consulta novamente a parte; abrir o histórico consulta suas versões atualizadas.

Com 409, aparece “A parte mudou enquanto você editava.” e “Ver a versão nova”.
Essa ação consulta o histórico, atualiza a base e a prévia, e recarrega a parte, preservando os campos do formulário.
Nenhuma escrita é repetida automaticamente. Se outra pessoa removeu a parte, a edição e a confirmação de remoção ficam bloqueadas.
A tela da parte removida não oferece “Remover parte”; somente “Restaurar” permite gravar novamente, pelo histórico.
Nas outras falhas de escrita, aparece “Não foi possível salvar.” e “Tentar de novo”, sem perder o formulário.
Com 401, a interface volta à entrada.

Cada versão anterior sem remoção oferece “Restaurar esta versão”. A versão atual não oferece essa ação.
A restauração pede motivo e envia `POST .../restore` com `version`, `reason` e `base`.
“Remover parte” abre uma confirmação com motivo e envia `DELETE` com `reason` e `base`.
Os motivos são obrigatórios, com até 200 caracteres. Durante o envio, os controles do formulário ficam desabilitados.

Se a parte não constar na leitura atual, inclusive quando o assunto responder 404, a tela consulta a rota de versões.
Se a última versão for uma remoção, mostra “Esta parte foi removida por LOGIN”, data, motivo e histórico.
Nas remoções feitas pela rodada, o autor aparece como “agente de notas”.
As versões anteriores sem remoção oferecem “Restaurar”. A quantidade de versões, incluindo remoções, fornece o `base`.
O endereço direto da parte removida abre essa mesma tela. O índice não lista partes removidas.
Após restaurar, a tela volta a mostrar o conteúdo atual.

A divisão de frases segue a maquete: ponto seguido de espaço separa as frases.
A comparação alinha frases iguais, mostra novas com `+`, retiradas com `−` e recolhe sequências iguais em “N frases iguais”.
Dentro de cada trecho alterado, frases com similaridade de palavras de pelo menos 50% formam um par de reescrita.
O par mostra `−` e `+`, com as palavras alteradas destacadas. Título e descrição alterados também aparecem como pares.

### Fichas e busca

`#/fichas` consulta `/api/memory/records`, mantém a ordem da API e oferece filtro por repositório.
Desde 900 px, mostra tabela com Tarefa, Repositório, Issue, PR e “Entrou em”. Abaixo disso, mostra lista.
As colunas Repositório, Issue, PR e “Entrou em” não quebram linha, inclusive nos hífens do nome do repositório.
Cada ficha abre `#/f/<dono>/<repositório>/<issue>`, que consulta `/api/memory/records/<dono>/<repositório>/<issue>`.
A tela mostra título, pedido, mudança, arquivos e links da issue e do PR, quando existir.
Causa e revisão aparecem quando preenchidas. A tela informa que a ficha é histórico e fica só para leitura.

Enviar o campo de busca abre `#/busca/<texto>`, com o texto codificado na URL.
O título mostra “Busca: <texto>”; com menos de dois caracteres, mostra somente “Busca”.
Nas rotas de parte, ficha e busca, se a decodificação de um segmento falhar, a tela usa o texto recebido.
Com menos de dois caracteres após retirar espaços nas extremidades, a tela pede mais texto e não consulta `/api/search`.
Nos demais casos, consulta `/api/search?q=<texto>` e mostra Tarefas, Partes e Fichas, com links para suas telas.
Sem resultados nas três listas, mostra “Nada encontrado”.
As novas telas mantêm os estados comuns de carregamento, falha com repetição manual e retorno à entrada com 401.

### Arquivos construídos

`SUPERAGENT_WEB_DIR` define o diretório dos arquivos construídos, lido na inicialização do servidor.
`GET /app/` serve `index.html`; `/app/assets/...` serve os assets com seus tipos de conteúdo.
Esses arquivos são públicos e não dependem de sessão nem da configuração OAuth. Os dados continuam protegidos pela API.
Sem a variável, `/app/` responde 404. Arquivos inexistentes, caminhos com `..` e escapes do diretório também respondem 404.
As imagens `app` e `app-core` incluem o front construído com Node 24 e definem `SUPERAGENT_WEB_DIR=/app/web`.

### Desenvolvimento

Use Node 24. Na pasta `web/`, execute `npm ci` e `npm run dev`.
Abra `/app/` no servidor do Vite. O proxy de desenvolvimento encaminha `/api` e `/auth` ao núcleo em `http://127.0.0.1:8080`.
Inicie o núcleo com `--webhook-port 8080` e as variáveis OAuth descritas acima para usar dados reais.
Como os cookies exigem HTTPS, use uma origem HTTPS que encaminhe `/app/`, `/api/` e `/auth/` ao Vite.
Registre `/auth/callback` nessa origem no OAuth App. Não altere os atributos dos cookies para desenvolvimento.

Execute `npm run typecheck`, `npm test` e `npm run build` para verificar tipos, cenários simulados e construção.
A construção fica em `web/dist/`. Para servir esse resultado pelo núcleo, configure `SUPERAGENT_WEB_DIR` com seu caminho absoluto.
O job `web` do CI executa os mesmos checks com Node 24. Os testes Vitest usam respostas simuladas, sem rede.

## Sessões

O cookie contém um token aleatório. O banco guarda somente seu SHA-256, o login, a criação e o vencimento após 30 dias.
Ao criar uma sessão, o núcleo apaga as sessões vencidas na mesma transação.
Cada consulta exige hash existente, vencimento futuro e login ainda presente em `allowed_authors`.
Se uma pessoa sair da configuração carregada, sua sessão deixa de valer, mesmo antes do vencimento.
Não há renovação de sessão, papéis por pessoa ou comando para listar sessões.

Cada conexão HTTP usa sua própria thread e cada requisição abre sua própria conexão SQLite.
Uma conexão HTTP parada não impede o atendimento do webhook ou da API da memória.

## Código e testes

- `superagent/page/_auth.py`: rotas de autenticação, cookies e sessões.
- `superagent/adapters/_github_oauth.py`: troca do código OAuth e consulta do login no GitHub.
- `superagent/page/_api.py`: leituras autenticadas e escritas de mensagens, tarefas e memória.
- `superagent/triage/_conversation.py`: histórico pessoal, execução das decisões e vínculos com tarefas.
- `superagent/intake/_webhook.py` e `superagent/cli.py`: servidor HTTP e configuração de partida.
- `superagent/common/_schema.py`: esquema das sessões, escolhas de acompanhamento e visitas.
- `tests/test_auth.py` e `tests/test_webhook.py`: cenários de autenticação, migração e conexão parada.
- `tests/test_page.py`: leituras, autorização, isolamento, escritas da página e despertar do laço.
- `web/src/`: telas, leituras da API, navegação e estilos.
- `web/tests/App.test.tsx`: entrada, lista, fio e falha de leitura.
- `web/tests/Threads.test.tsx`: painel, acompanhamento, visto, título da aba, espera da aprovação e controles condicionais de tarefas GitHub, com respostas simuladas.
- `web/tests/Actions.test.tsx`: entrada pela Conversa em Tarefas, mensagem no fio, aprovação, encerramento e releitura, com respostas simuladas.
- `web/tests/Conversation.test.tsx`: envio, decisões, opções, falha e releitura da conversa, com respostas simuladas.
- `web/tests/Memory.test.tsx`: início, assuntos, parte e versões, fichas e busca, com respostas simuladas.
- `tests/test_web.py`: arquivos públicos, tipos de conteúdo e limites do diretório.
