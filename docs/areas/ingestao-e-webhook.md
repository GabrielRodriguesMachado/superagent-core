# Ingestão e webhook

## Para que serve

A ingestão lê issues, comentários e revisões do GitHub e grava cada evento como um Trigger, com uma decisão.
Sem o receptor de webhook, a fonte é a consulta das listas da API em cada ciclo.
Com o receptor, as entregas de webhook são a fonte principal, e a consulta das listas vira uma conferência periódica.

## Como funciona hoje

Cada repositório mantém sua referência inicial, cursor e prazo de consulta.
Com vários repositórios configurados, o comando individual `ingest` exige `--repository NOME`.

### Políticas

- `ignore`: termina com sucesso antes de abrir o banco ou preparar a consulta. Não exige token nem altera arquivos.
- `explicit`: exige uma menção válida ao login completo quando a conversa ainda não tem tarefa.
  Se a conversa já tem tarefa, dispensa a menção e mantém as regras comuns.
- `candidate`: dispensa a menção e mantém as regras comuns.
- `router`: preserva o caminho de menções e tarefas existentes; encaminha pedidos admitidos sem menção para triagem por conversa.

Com `require_mention = true`, uma issue sem tarefa nem admissão anterior espera uma menção de autor permitido.
Até a menção, a ingestão registra a issue e os comentários como `ignored` com motivo `mention`, sem reação ou triagem.
A menção no título, no corpo ou em um comentário põe o evento e os eventos retidos por `mention` em `router_pending`.
A ingestão reserva as reações desses itens na mesma transação. Os próximos comentários elegíveis dispensam menção, mesmo depois de `ignore` na triagem.

O Fast Path verifica, nesta ordem: repositório, própria conta, autor permitido, PR sem tarefa dona, menção quando exigida e referência inicial.
O evento criado antes da referência inicial, ou no mesmo instante, recebe motivo `baseline`.
Os motivos dos ignorados são `repository`, `self`, `author`, `mention`, `baseline`, `closed`, `plan_approval` e `unowned_pr`.
Eventos de tarefas encerradas recebem `closed` antes das regras de autor e menção.
O candidato tem decisão `candidate` e motivo nulo. Autor e login não diferenciam maiúsculas.

Uma menção no título ou corpo pode admitir a issue.
Menções em código Markdown, código HTML, citações e comentários HTML não contam.
`@robot-extra` não corresponde a `@robot`.

### Reação de recebimento

Ao admitir uma issue ou um comentário do GitHub, a ingestão registra a reação 👀 na mesma transação do evento.
Isso vale para `candidate`, `router_pending` e comentários com motivo `plan_approval`.
O destino é a própria issue, o comentário na conversa da issue ou do PR, ou o comentário em linha.
O texto geral de uma revisão de PR não aceita reações.

O registro em `effects` identifica o repositório e o alvo. Releituras e edições do mesmo item compartilham esse registro.
No laço contínuo, o envio ocorre em paralelo à triagem e ao despacho. A resposta do GitHub fornece o ID da reação.
Após interrupção, o núcleo retoma envios pendentes. O GitHub devolve o mesmo ID se a reação já existir.
Se o envio falhar, o núcleo registra o erro no efeito e o pedido segue seu tratamento normal.
Se o trabalho de envio lançar uma exceção, o próximo passo de ingestão do repositório informa a classe em `reactions_failed`.
Ao encerrar, o laço informa as falhas restantes no passo `reactions`.

### Identidade dos eventos

A identidade combina fonte, tipo, ID numérico e SHA-256 do conteúdo serializado em JSON.
Para issues, o conteúdo inclui título e corpo. Para comentários, inclui somente corpo.
`updated_at` não participa da identidade. Uma edição gera outro Trigger; respostas repetidas não geram duplicatas.
Retornar exatamente a um conteúdo anterior também mantém a identidade anterior.

Comentários usam `issue_url` para identificar a conversa.
Um comentário de outro repositório fica registrado como ignorado, com motivo `repository`.
Issues com `pull_request` marcam a conversa como PR.
Nas políticas `explicit` e `router`, comentários de autores permitidos sem menção precisam do tipo da conversa.
Com `require_mention = true`, comentários de autores permitidos com menção também precisam do tipo se a conversa estiver sem tarefa.
A ingestão usa os metadados do lote ou do banco; se faltarem, consulta a issue no GitHub.
Falhas nessa consulta preservam o cursor e os eventos anteriores; limites da API mantêm o adiamento existente.

Na conversa de um PR, um comentário iniciado por `@agente /revisar` reserva a revisão para um autor permitido.
A ingestão confirma o tipo da conversa quando ele falta no lote e no banco.
Se o PR estiver sem tarefa, o comando dispensa a adoção. Outros eventos continuam sujeitos às regras da triagem.
O webhook de fechamento e a consulta periódica identificam o fim dos PRs com thread de revisor aberta.
Para esses revisores, basta consultar o estado do PR. O arquivamento ocorre no `sync`.

Quando uma conversa de PR gera um candidato à adoção, o despacho confere o PR no GitHub antes de criar a tarefa.
A regra vale para eventos admitidos por consulta periódica e por webhook.
O PR deve estar aberto, com a branch no mesmo repositório e a base na branch padrão.
Se uma condição falhar, o núcleo registra a recusa e comenta o motivo no PR. Reler o evento não repete o comentário.
Uma falha na consulta mantém o candidato pendente. O limite de taxa continua respeitando `next_poll_at`.

### Consulta da API

Cada consulta usa prazo de 30 segundos e páginas de até 100 itens.
A paginação segue `Link` somente dentro do endpoint consultado, para impedir envio da credencial a outro destino.
O ciclo coleta todas as páginas antes de gravar eventos, sem manter transação de escrita durante a rede.
Triggers, conversas e cursor são gravados na mesma transação.

### Recebimento por webhook

Para usar entregas do GitHub como fonte principal, defina `SUPERAGENT_WEBHOOK_SECRET` no ambiente e execute:

```sh
.venv/bin/python -m superagent.cli run --config config.toml --database superagent.sqlite3 \
  --interval 60 --webhook-port 8080 --reconcile-interval 600
```

O receptor usa HTTP da biblioteca padrão, escuta na porta configurada e atende cada conexão em uma thread do mesmo processo.
Uma conexão aberta e parada não bloqueia as outras. Cada conexão tem prazo de 30 segundos.
Ele aceita `POST /github`. Um caminho não atendido recebe 404; outro método em `/github` recebe 405.
O corpo tem limite de 5 MB (5.000.000 bytes); acima disso, recebe 413.
O receptor exige `Content-Length`; tamanho inválido, cabeçalhos de identificação ausentes ou transferência chunked recebem 400.
Antes de interpretar o conteúdo, confere `X-Hub-Signature-256` por HMAC SHA-256 e comparação em tempo constante.
Assinatura ausente ou inválida recebe 401.
JSON inválido ou `repository.full_name` ausente dos repositórios configurados recebe 422.
A comparação ignora maiúsculas. Cada entrega aceita é gravada com seu próprio repositório normalizado em minúsculas.
Essas rejeições não gravam entregas. O segredo não entra no banco, nos logs nem nas mensagens de erro.

Uma entrega válida grava `X-GitHub-Delivery`, `X-GitHub-Event`, conteúdo e instante de recebimento em `webhook_deliveries`.
O receptor responde 202 somente depois do commit e sinaliza o laço para antecipar o próximo ciclo.
Se a entrega chegar durante um ciclo, o próximo começa sem esperar `--interval`.
Um identificador já gravado recebe 202 sem nova linha, inclusive após o processamento. Falha de gravação recebe 500.

Com `SUPERAGENT_MEMORY_READ_TOKEN` preenchida, o mesmo servidor atende a API da memória, nas rotas `/memory/` (ver [consulta pelos workers](memoria.md#consulta-pelos-workers)).
Com as duas variáveis OAuth preenchidas, ele também atende a [entrada de pessoas pelo GitHub](pagina.md).

### Aviso do BB

O receptor aceita avisos do BB de término de turno, falha de turno ou abertura de cartão para antecipar o próximo ciclo.
O receptor lê `SUPERAGENT_BB_SECRET` na partida. Se o segredo estiver ausente ou vazio, `POST /bb` responde 404.
Outros métodos em `/bb` respondem 404 com ou sem o segredo.

Com a entrada ligada, o receptor aplica as seguintes verificações em ordem.

1. Se `X-Superagent-Signature-256` estiver ausente ou sem o prefixo `sha256=`, responde 401.
2. Se `Content-Length` estiver ausente, inválido ou negativo, ou se `Transfer-Encoding` tiver valor, responde 400.
3. Se o tamanho declarado exceder 1.000 bytes, responde 413.
4. Se a assinatura divergir do HMAC SHA-256 hexadecimal do corpo com `SUPERAGENT_BB_SECRET`, responde 401.

Os avisos do BB e as entregas do GitHub usam segredos independentes.
Todo pedido assinado aceito registra o sinal no SQLite, em UTC, mesmo com corpo vazio, binário ou JSON inválido.
Se `event` for `heartbeat`, o receptor grava apenas o sinal e responde 202, sem acordar o laço.
Nos demais eventos, um objeto com `thread_id` textual de 1 a 200 caracteres também registra o aviso da thread.

A tabela `thread_notices` usa `thread_id` como chave primária.
O campo `received_at` guarda o instante de recebimento do aviso mais recente em formato ISO, em UTC.
Na mesma transação, o receptor remove avisos com mais de uma hora.

O receptor responde 202 após gravar e 500 se a gravação falhar. Em ambos os casos, os pedidos que não são `heartbeat` acordam o laço.
As respostas de `/bb` têm corpo vazio. O receptor opera sem registro em log.

Se um aviso chegar durante um ciclo, o próximo começa sem esperar `--interval`.
O ciclo periódico continua lendo o BB na ausência de avisos.

### Processamento das entregas

`ingest` processa entregas pendentes na sequência de recebimento, usando a normalização, identidade e decisão do Fast Path existentes:

- `issues`, qualquer ação: o objeto `issue` gera evento `issue` e aplica a regra existente de encerramento sem PR próprio.
- `issue_comment`, `created` ou `edited`: o objeto `comment` gera evento `comment`; `issue.pull_request` determina o tipo da conversa.
  A associação existente transforma o evento em `pr_comment` quando existe tarefa dona do PR.
- `pull_request_review`, `submitted` ou `edited`: o objeto `review` gera evento `review`, com estado convertido para maiúsculas antes da identidade.
  Revisões sem corpo ou em `PENDING` não geram evento.
- `pull_request_review_comment`, `created` ou `edited`: o objeto `comment` gera evento `review_comment`, sujeito às regras existentes.
- `pull_request`, `closed`: encerra a tarefa dona com `merged` ou `closed`.
  Encerra também a tarefa sem PR próprio originada naquela conversa, se o fechamento for posterior à criação da tarefa.
  Essa segunda tarefa mantém o motivo `issue_closed`. O fechamento não gera Trigger pelo webhook.
- No modo webhook, `check_run` e `check_suite`, com ação `completed`, marcam tarefas abertas com PR pelo `head_sha` igual a `last_delivered_commit`.
  A associação não depende de `pull_requests`, que pode estar vazio. Sem tarefa correspondente, a entrega termina sem efeito.
- No modo webhook, `push` para `refs/heads/<repository.default_branch>` marca todas as tarefas abertas com PR daquele repositório.
  Push para outra branch ou tag não marca tarefas.
- No modo webhook, `pull_request`, com ação `opened`, `synchronize` ou `reopened`, marca somente a tarefa aberta dona desse PR.
- Outros tipos e ações: concluem a entrega sem evento. A abertura de PR continua vindo da conferência pela lista de issues.

O mesmo objeto recebido por webhook e pela API mantém uma única identidade de Trigger.
Cada entrega confirma seus eventos, fechamentos, marcas e estado final na mesma transação.
Formato inesperado gera estado `failed`, sem nova tentativa, e não bloqueia as entregas seguintes.
O campo `error` da entrega guarda somente a etapa e a classe do erro, como `normalize_delivery: ValueError`.
O motivo nunca inclui a mensagem da exceção, trechos do conteúdo, credenciais ou segredos.
Entregas concluídas recebem `processed`. Em ambos os estados finais, o conteúdo é apagado; identificador, tipo, recebimento, estado e motivo permanecem.
Falhas de banco continuam interrompendo a ingestão; a entrega não confirmada permanece pendente.
O comando avulso `ingest` também consome entregas pendentes, mantendo sua consulta normal das listas.
A política `ignore` continua sem processar eventos ou consultar a API.

### Comando deliveries

O comando `deliveries` lista as entregas em JSON, na sequência de recebimento, sem exigir configuração ou credenciais:

```sh
.venv/bin/python -m superagent.cli deliveries --database superagent.sqlite3
.venv/bin/python -m superagent.cli deliveries --database superagent.sqlite3 --state failed
```

Cada item contém `delivery_id`, `event_type`, `received_at`, `state` e `error`, sem o conteúdo da entrega.
O filtro opcional `--state` aceita `pending`, `processed` ou `failed`; outros valores retornam erro de uso, com código 2.
Sem filtro, o comando lista todos os estados. Sem entregas correspondentes, retorna `[]`.
O comando abre o banco somente para leitura: não cria arquivos, não migra o esquema e não altera registros.
O banco deve ter sido atualizado pelo fluxo normal de inicialização do núcleo antes da consulta.
Entregas pendentes ou processadas têm motivo nulo.

### Conferência das listas no modo webhook

No modo webhook, a conferência das listas `issues`, `issues/comments` e `pulls/comments` ocorre no primeiro ciclo do processo.
Depois, ocorre quando o relógio de parede indicar o intervalo desde o início da última conferência.
O instante fica em memória; reiniciar o processo exige nova conferência.
O bloqueio por `next_poll_at` continua impedindo consultas à API, mas não impede processar entregas.
Cursor, sobreposição de 60 segundos, paginação e política de falhas da API permanecem.
Ciclos sem conferência não avançam o cursor das listas. Uma falha da API não desfaz entregas já confirmadas.
Na conferência, o núcleo também consulta todas as tarefas abertas com PR, marcadas ou não.
Nos outros ciclos, consulta somente as tarefas com `pr_read_pending` gravado no banco.
Sem tarefa marcada e sem conferência, não faz leituras por tarefa no GitHub.
Cada leitura reutiliza estado do PR, revisões, checks, trecho do log e detecção de conflito existentes.
A identidade do aviso de CI continua por tarefa e commit. Um aviso já persistido impede nova leitura do log.
O GitHub não envia evento quando surge conflito; as marcações por push e PR e a conferência permitem detectá-lo.
Se a leitura concluir com `mergeable` booleano e sem adoção de atualização pendente, a marca sai junto da gravação dos resultados.
Se o estado de merge continuar desconhecido, a tarefa fica marcada para o próximo ciclo, inclusive após uma conferência.
O encerramento da tarefa também retira a marca. Falha de leitura mantém a marca e entra em `tasks_failed`, sem bloquear outras tarefas.
Limite de taxa não apaga marcas nem impede processar entregas; mantém o tratamento e a atomicidade atuais da API.
Sem as opções de webhook, a leitura por tarefa continua em todo ciclo.

### Resultado do passo no modo webhook

No modo webhook, o resultado de `ingest` inclui `deliveries_processed`, `deliveries_failed`, `reconciled` e `tasks_read`.
O primeiro campo conta entregas concluídas sem falha, inclusive descartes.
O segundo lista identificadores com falha definitiva; `deliveries_failed[].error` contém o mesmo motivo gravado na entrega.
`reconciled` indica se a consulta das listas começou naquele ciclo, mesmo quando terminou com erro ou limite de taxa.
`inserted` conta Triggers novos das duas fontes. Erros da API preservam o relatório das entregas na saída do passo.
`tasks_read` conta leituras por tarefa concluídas no ciclo, inclusive com merge desconhecido ou PR encerrado.
Leituras interrompidas por falha ou limite de taxa não entram nessa contagem. Sem leitura concluída, o valor é zero.
A contagem informa trabalho de leitura, mesmo quando um limite posterior impede persistir o lote da API.
No comando avulso, falhas definitivas retornam código 1 após processar as demais entregas.

## Configuração

A política vem de `[github].policy`. A credencial da API vem da variável `SUPERAGENT_GITHUB_TOKEN`.

`--webhook-port` e `--reconcile-interval` exigem uso conjunto e valores inteiros positivos.
A porta deve estar entre 1 e 65535. O intervalo de conferência é medido em segundos.
Sem essas opções, o laço roda sem receptor e sem exigir o segredo.
Com as opções, segredo ausente ou vazio impede a partida.

## Falhas e limites

### Falhas da API

Se uma página das listas ou sua gravação falhar, o lote da API não persiste eventos e mantém o cursor.
No modo webhook, entregas já confirmadas permanecem gravadas.
Se uma leitura específica de tarefa falhar, `ingest` registra tarefa e erro em `tasks_failed` e processa as demais.
Nesse caso, grava o ciclo, imprime o resumo e termina com código 1.

Em limite da API, seu lote altera somente `next_poll_at`; seus Triggers, conversas e cursor permanecem iguais.
No modo webhook, o processamento independente das entregas pode gravar Triggers e conversas durante esse bloqueio.
O prazo usa `retry-after` ou `x-ratelimit-reset`; se ambos existirem, prevalece o maior.
Sem prazo nos cabeçalhos, o bloqueio dura 60 segundos, conforme a orientação do GitHub para limites secundários.
Uma execução antes desse prazo não consulta a API.
Ciclos concorrentes preservam o maior prazo de limite observado. Um ciclo iniciado antes desse prazo não o limpa.
A aplicação não repete requisições automaticamente.
Se uma tarefa falhou antes do limite, o resumo mantém `tasks_failed` e o comando termina com código 1.

HTTP 401, 403 sem limite e 404 geram erro de autenticação ou acesso.
Outras falhas HTTP e redirecionamentos encerram o ciclo. Não há fallback.
O comando retorna código 1 nas falhas e código 0 na inicialização, ingestão, política `ignore` ou espera por limite.
As saídas de sucesso são JSON.

## Onde está no código

- `superagent/intake/_ingest.py`: ciclo de ingestão, processamento das entregas e leitura por tarefa.
- `superagent/intake/_fast_path.py`: decisão por política, menção e referência inicial.
- `superagent/adapters/_github.py`: consultas à API, paginação e limite de taxa.
- `superagent/intake/_webhook.py`: receptor HTTP e gravação das entregas.
- `tests/test_ingest.py` e `tests/test_webhook.py`: testes da área.
