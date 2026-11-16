# Página do time: entrada pelo GitHub

O servidor identifica pessoas pela conta do GitHub e mantém sessões locais no SQLite.
`allowed_authors` é a única lista de pessoas autorizadas. A comparação dos logins ignora maiúsculas.
As telas e as leituras de tarefas e memória pela página não estão disponíveis.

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
- `superagent/webhook.py` e `superagent/cli.py`: servidor HTTP e configuração de partida.
- `superagent/store.py`: esquema das sessões.
- `tests/test_auth.py` e `tests/test_webhook.py`: cenários de autenticação, migração e conexão parada.
