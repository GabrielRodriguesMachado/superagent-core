# Página do time: entrada e leituras

O servidor identifica pessoas pela conta do GitHub e mantém sessões locais no SQLite.
`allowed_authors` é a única lista de pessoas autorizadas. A comparação dos logins ignora maiúsculas.
A API permite ler tarefas, conversas e memória dos repositórios configurados. As telas ainda não estão disponíveis.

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
Esse redirecionamento não disponibiliza uma tela em `/app/`.
O cookie `superagent_session` recebe `HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=2592000`.

### GET /api/me

Com sessão válida, responde 200 e `{"login": "..."}` em JSON.
Sem sessão válida, responde 401 em JSON.

### POST /auth/logout

Apaga a sessão do banco, apaga o cookie e responde 204. Sem sessão, também responde 204.

## Leituras da página

As rotas abaixo aceitam somente `GET` e devolvem JSON.
Sem qualquer uma das variáveis OAuth, respondem 404; sem sessão válida, respondem 401.
Usam a mesma validação de sessão de `/api/me`, incluindo vencimento e `allowed_authors`.
Não dependem do token de `/memory`.
Cada requisição abre o banco somente para leitura, inclusive para validar a sessão.
As consultas mostram apenas tarefas, fichas e partes dos repositórios configurados.
Não há paginação, filtros adicionais, ordenação configurável, cache ou rotas de escrita da página.

### GET /api/tasks

Lista tarefas da criação mais recente para a mais antiga.
Cada item contém `id`, `repository`, `issue`, `title`, `requester`, `created_at`, `closed_at`, `closed_reason`, `pr_number` e `stage`.
`requester` é o autor do evento que originou a tarefa.
`title` usa o último título de issue gravado; na ausência dele, usa o título do evento de origem.

O estágio segue esta precedência:

- `merged`: tarefa encerrada com `closed_reason = merged`.
- `closed`: tarefa encerrada por outro motivo.
- `plan_pending`: tarefa aberta com `approval = before_code` cuja revisão mais recente existe e não tem `approval_state = accepted`.
- `pr_open`: outra tarefa aberta com PR.
- `working`: outra tarefa aberta.

Uma tarefa sem revisão de plano segue as regras de PR e trabalho.

### GET /api/tasks/<id>

Devolve os campos da lista e acrescenta `events` e `plans`.
Tarefa inexistente ou de repositório não configurado responde 404.

`events` reúne os eventos gravados da conversa da tarefa e do PR dela, do mais antigo para o mais novo.
Cada evento contém `kind`, `author`, `title`, `body` e `created_at`.
`plans` contém `revision`, `plan`, `approval_state` e `approver`, por revisão crescente.

### GET /api/memory/index

Devolve o conteúdo de `/memory/index`: `repository`, `slug`, `title`, `description` e `records` por parte atual.
Acrescenta `written_at` e `versions`.
`written_at` é o horário de disparo da rodada que gravou a versão atual.
`versions` conta todas as versões da parte, incluindo remoções.

### GET /api/memory/subjects/<slug>

Devolve as partes atuais do assunto, como `/memory/subjects/<slug>`.
Cada parte contém `repository`, `slug`, `title`, `description`, `state`, `issues` e `records`.
Acrescenta `evidence`, `written_at` e `versions`.
`issues` preserva as referências gravadas; `records` contém somente fichas dos repositórios configurados.
Sem parte atual no grupo, responde 404.

### GET /api/memory/subjects/<dono>/<repositório>/<slug>/versions

Lista todas as versões da parte, na ordem de gravação, da mais antiga para a mais nova.
Cada versão contém `title`, `description`, `state`, `evidence`, `written_at` e `removed`.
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
`parts` lista as partes gravadas, com `repository`, `slug`, `title` e `new`.
Se a rodada gravou a parte mais de uma vez, a lista usa sua última versão naquela rodada.
`new` é verdadeiro quando a rodada criou a parte: nenhuma rodada anterior gravou uma versão dela.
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

## Sessões

O cookie contém um token aleatório. O banco guarda somente seu SHA-256, o login, a criação e o vencimento após 30 dias.
Ao criar uma sessão, o núcleo apaga as sessões vencidas na mesma transação.
Cada consulta exige hash existente, vencimento futuro e login ainda presente em `allowed_authors`.
Se uma pessoa sair da configuração carregada, sua sessão deixa de valer, mesmo antes do vencimento.
Não há renovação de sessão, papéis por pessoa ou comando para listar sessões.

Cada conexão HTTP usa sua própria thread e cada requisição abre sua própria conexão SQLite.
Uma conexão HTTP parada não impede o atendimento do webhook ou da API da memória.

## Código e testes

- `superagent/auth.py`: OAuth, cookies, consulta de identidade e sessões.
- `superagent/page.py`: leituras autenticadas de tarefas, conversas e memória.
- `superagent/webhook.py` e `superagent/cli.py`: servidor HTTP e configuração de partida.
- `superagent/store.py`: esquema das sessões.
- `tests/test_auth.py` e `tests/test_webhook.py`: cenários de autenticação, migração e conexão parada.
- `tests/test_page.py`: leituras, autorização, isolamento por repositório e ausência de escrita.
