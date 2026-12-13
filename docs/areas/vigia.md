# Vigia de tarefas paradas

## Para que serve

O vigia avisa na issue de origem quando uma tarefa aberta precisa de intervenção humana.
O vigia avalia bloqueios e lembretes em todas as políticas, inclusive `ignore`.
O vigia funciona sem usar modelo.
O aviso de turno longo vale somente na política `router`. Para decidir esse aviso, o vigia usa apenas dados do SQLite.
O `sync` consulta o BB para registrar `thread_error` e `pending_command`.

## Como funciona hoje

Durante o despacho, o vigia avalia e enfileira avisos somente para tarefas do repositório selecionado.
Com `[portrait]`, o despacho usa os avisos publicados nas últimas 24 horas para o [sinal de investigação](retrato.md#investigação-por-sinal) `watchdog:<motivo>`.
Um aviso entra nessa contagem quando o efeito tem recibo.
Se a data da publicação estiver indisponível, o despacho usa a data da confirmação.

### Motivo das falhas do ciclo

Se um passo falhar, o `run` grava o motivo em `loop_heartbeats.error`.
Para cada contador numérico `*_failed` positivo, o motivo inclui o nome e o valor do contador.
Por exemplo, `reviews_failed=2` indica duas falhas de revisão. A mesma regra vale para `notes_failed` e `portraits_failed`.
O núcleo preserva os erros das listas e das exceções. Se faltar o texto, usa o nome do campo ou do passo.
O núcleo aplica `redact` antes de limitar o motivo a 300 caracteres.
A investigação recebe esse motivo no sinal `loop:<passo>`.

### Servidor do BB sem resposta

Com `watchdog.bb_offline_minutes` configurado, o despacho do repositório principal consulta o BB uma vez por ciclo para avaliar sua resposta.
Os avisos do servidor, das máquinas e do plugin usam a mesma consulta. Uma lista válida conta como sucesso, mesmo sem a máquina configurada.
Se todas as consultas falharem por mais que o prazo, o núcleo abre uma issue no repositório principal do GitHub.
O aviso informa a primeira falha da queda e o último erro sem credenciais, com até 300 caracteres.
O núcleo guarda o estado da consulta no SQLite e mantém uma issue por queda para toda a instalação.

Após o primeiro sucesso, o núcleo espera uma consulta bem-sucedida no fim de uma janela de pelo menos o mesmo prazo.
Uma falha nessa janela mantém a queda e reinicia a espera pelo primeiro sucesso.
Se o laço estiver parado, a confirmação aguarda a próxima consulta.
Quando o BB voltar de forma estável, o núcleo comenta o horário do primeiro sucesso em UTC e fecha a issue.
Se uma pessoa já tiver fechado a issue, o núcleo registra o fechamento sem comentar.

Ao remover a chave, o núcleo suspende novas aberturas e fechamentos do aviso. Os efeitos já enfileirados seguem o fluxo comum de publicação.

### Plugin de avisos do BB sem sinal

Com receptor ativo, segredo do BB e `watchdog.bb_offline_minutes`, o vigia verifica o último sinal do plugin no SQLite.
Se o BB responder e a ausência de sinal exceder o prazo, o núcleo abre uma issue no repositório principal.
O vigia só conta a ausência após receber o primeiro sinal.
A contagem começa no mais recente entre o último sinal, a primeira resposta do BB após uma queda e a partida do `run` atual.
Se o sinal voltar, o núcleo comenta o horário do primeiro retorno e fecha a issue. O despacho avulso suspende a publicação desse aviso.

### Máquina dos workers desconectada

Com `watchdog.machine_offline_minutes` configurado, o despacho do repositório principal consulta o BB uma vez por ciclo para verificar a máquina de `[bb] machine`.
Se a máquina estiver desconectada há mais que o prazo contado de `lastSeenAt`, o núcleo abre uma issue no repositório principal.
Se a consulta ao BB tiver falhado, um novo aviso exige também `machine_offline_minutes` desde o primeiro sucesso da sequência atual.
Sem falha registrada, essa condição já está atendida. A condição vale mesmo sem `watchdog.bb_offline_minutes`.
Cada queda gera uma issue. Quando o BB informar `connected`, o núcleo comenta o horário da observação e fecha a issue.
Se uma pessoa já tiver fechado a issue, o núcleo registra o fechamento sem publicar o comentário.

Se a consulta falhar, a máquina estiver ausente ou o estado for desconhecido, a verificação termina sem enfileirar efeitos.
Se a máquina estiver desconectada e `lastSeenAt` for inutilizável, o despacho também registra a falha na batida do ciclo.
O comando `status` mostra a contagem de falhas do despacho.

Os efeitos já enfileirados seguem o fluxo comum de publicação em todos esses casos.
Ao remover a chave, o núcleo suspende a verificação.
Uma issue aberta sem fechamento enfileirado aguarda a reativação da chave ou o fechamento manual.

### Máquina do núcleo desconectada

Com `watchdog.core_machine`, o despacho do repositório principal procura esse nome na lista de máquinas do BB.
Se o estado for `disconnected` por mais de `watchdog.core_machine_offline_minutes` desde `lastSeenAt`, o núcleo abre uma issue no repositório principal.
Após uma falha na consulta ao BB, o vigia também exige o mesmo prazo desde a primeira resposta válida sem novas falhas.
Essa condição vale mesmo sem `watchdog.bb_offline_minutes`.
O prazo padrão é de 30 minutos. O vigia usa o nome da máquina e o horário do último contato para evitar avisos repetidos após reinícios.

Ao preparar o aviso, o núcleo consulta a versão local com `bb --version` e a do servidor em `current.version` de `bb updates app status --json`.
Se uma consulta de versão falhar, o aviso informa que a versão está indisponível.
O campo `lastRejectedProtocolVersion` de `bb machine list --json` indica qual protocolo o servidor recusou.
Sem esse número, o aviso informa que não há registro de recusa.
Para corrigir uma incompatibilidade, defina `BB_APP_VERSION` com a versão do servidor e reimplante o núcleo.

O vigia compara o nome exato, inclusive os espaços nas pontas.
Se a lista válida do BB não contiver esse nome, o despacho registra uma falha com o nome configurado. Isso inclui a lista vazia.
Cada ciclo com essa falha soma um a `consecutive_failures`.
Com `[portrait]`, a repetição da falha pode gerar o sinal `loop:dispatch`.
Se o BB não responder, o vigia não registra a falha de nome ausente.
Se a consulta falhar, a máquina faltar ou o estado for desconhecido, o vigia não abre nem fecha o aviso de desconexão.
Com `disconnected` e `lastSeenAt` inválido, o despacho registra a falha.
Ao observar `connected`, o núcleo comenta o horário da observação em UTC e fecha a issue.
Se uma pessoa já fechou a issue, o núcleo registra o fechamento sem comentar.
Sem `watchdog.core_machine`, o vigia suspende a verificação. Os efeitos já enfileirados seguem o fluxo comum.

### Avisos de bloqueio

O núcleo mantém os três avisos de bloqueio, separadamente por tarefa:

- `thread_error`: a thread do worker está em `error`.
- `pending_command`: existe pedido de aprovação de comando pendente na thread. Em máquina `full`, o `sync` aprova o pedido, e a ocorrência só abre se a aprovação falhar. Em `auto` e `accept-edits`, a decisão é humana.
- `uncertain_effect`: existe efeito da tarefa em `uncertain`, exceto efeitos de aviso do próprio vigia.

Para esses três motivos, o prazo começa na primeira observação pelo núcleo, em UTC, e persiste entre execuções.
Quando o motivo dura `stale_minutes` ou mais, o núcleo reserva um único efeito `comment` por ocorrência.
Dois motivos simultâneos geram avisos separados. Vários comandos pendentes compartilham uma ocorrência; mudanças nessa lista não geram outro aviso enquanto ela permanecer aberta.
Efeitos incertos novos, observados juntos, compartilham uma ocorrência e seu prazo.
Efeitos observados depois recebem outra ocorrência, sem herdar o prazo nem depender da resolução dos efeitos anteriores.
Cada aviso cita os efeitos do grupo ainda incertos na preparação e seus comandos `retry`.
Um efeito já avisado não recebe outro aviso enquanto continuar incerto.

Quando uma consulta confirma que o motivo desapareceu, a ocorrência fecha.
Uma falha de consulta não confirma o desaparecimento e mantém a ocorrência anterior.
Se o motivo voltar após o encerramento, uma ocorrência nova começa com outro prazo, inclusive quando a anterior já gerou aviso.
Para efeitos incertos, cada ocorrência fecha quando nenhum efeito do seu grupo permanece em `uncertain`.
O encerramento da tarefa impede novas ocorrências e avisos, inclusive avisos pendentes; o próximo despacho fecha as ocorrências abertas.

### Cabeça do PR diferente do commit entregue

O motivo `pr_head_diverged` acompanha a cabeça do PR quando ela difere do último commit entregue pela tarefa.
Se a cabeça corresponder ao commit do efeito `push` aceito mais recente da própria tarefa, o vigia não abre nem mantém essa ocorrência e não publica o aviso.
Isso inclui o intervalo em que o push foi aceito, mas o comentário da entrega ainda não tem recibo; o aviso de efeito incerto permanece independente.
A ingestão reutiliza a leitura e a classificação existentes do PR, sem alterar os critérios de adoção.
O aviso distingue atualização do GitHub à espera de adoção de commit de outra origem e cita os dois commits.
O prazo começa na primeira observação persistida daquela cabeça divergente.
Quando a divergência dura `stale_minutes` ou mais, o vigia reserva um efeito `comment` para a issue de origem pelo fluxo existente.
Cada tarefa recebe no máximo um aviso por commit da cabeça, inclusive após reinícios ou quando um commit já avisado reaparece.
Se a cabeça mudar, a ocorrência anterior fecha e começa outro prazo.
Se a cabeça corresponder ao commit entregue, inclusive após adoção, ou a tarefa encerrar, a ocorrência fecha.
Uma falha de consulta mantém a observação anterior; uma adoção concluída fecha a ocorrência mesmo se uma consulta posterior falhar.
O motivo não altera o acompanhamento de CI, o tratamento de conflitos nem as tentativas de adoção.

### Lembretes de espera por uma pessoa

O vigia também acompanha três motivos de espera por uma pessoa:

- `pending_plan`: a revisão mais recente de uma tarefa `before_code` tem comentário publicado, sem aprovação pedida.
  O prazo de `stale_minutes` começa quando o efeito desse comentário recebe confirmação de publicação.
  O lembrete sai uma vez por revisão e cita seu número.
  No canal `github`, ele orienta aprovar com um comentário contendo somente `/aprovar`, ou comentar para pedir revisão.
  No canal `page`, termina com: "Aprove pelo botão Aprovar, na página do time, ou escreva no fio para pedir revisão."
  Quando o despacho reserva uma mensagem que pede ao worker a revisão do plano, o vigia fecha a ocorrência.
  Nos dois canais, a espera termina mesmo que o BB ainda não tenha confirmado o recebimento da mensagem.
  Uma revisão nova encerra a ocorrência anterior e reinicia o prazo quando seu comentário é publicado.
  Uma aprovação pedida encerra a ocorrência, mesmo enquanto sua entrega ao worker estiver pendente ou incerta.
  A regra vale para planos por interação e por mensagem.
- `awaiting_reply`: o worker terminou um turno sem alteração, a tarefa está aberta e não tem PR.
  O prazo de `stale_minutes` começa no recibo do comentário do turno.
  Efeitos pendentes, em envio ou incertos impedem a ocorrência, exceto os avisos do próprio vigia.
  A reserva de uma mensagem ao worker, uma nova revisão de plano, a obtenção de um PR ou o encerramento da tarefa fecha a ocorrência.
  Se o router ignorar um comentário da pessoa, a ocorrência mantém o prazo.
  Em `before_code`, a espera pela aprovação da revisão atual usa `pending_plan`.
  Fora da política `router`, a ocorrência acompanha o comentário existente e só reabre quando outro turno sem alteração gera um novo comentário com recibo.
  O vigia avisa uma vez por ocorrência e orienta continuar pelo comentário na issue ou pelo fio da página, conforme o canal.
- `stale_pr`: a tarefa tem PR aberto e não registra atividade por `pr_stale_minutes`.
  A chave opcional aceita somente inteiro maior que zero. Sem ela, o lembrete de PR fica desligado.
  O prazo considera os eventos da issue e do PR, além da criação ou atualização dos efeitos da tarefa.
  Avisos do vigia e sua reingestão como comentários do agente não contam como atividade.
  Eventos editados com data antiga reiniciam o prazo na observação quando essa data não avança o início da ocorrência.
  O lembrete cita o número do PR e orienta revisar, comentar nele ou fazer o merge.
  Cada período de inatividade gera um lembrete. Atividade nova encerra a ocorrência e inicia outro prazo.
  O estado do PR usa o encerramento registrado pela ingestão, sem consulta adicional do vigia ao GitHub.

Os lembretes usam ocorrências persistidas e efeitos `comment` com recibo.
Se a pessoa pedir revisão, o vigia rejeita o lembrete pendente daquela revisão.
Nos demais casos, enquanto a tarefa estiver aberta, um lembrete enfileirado segue o envio dos demais avisos, mesmo se a ocorrência fechar.
Se a tarefa encerrar antes do envio, o despacho marca o lembrete pendente como `rejected`.
Nenhum lembrete cria novas tentativas automáticas ou altera os prazos dos três avisos anteriores.

### Encerramento por falta de resposta

O despacho pode encerrar tarefas abertas sem PR quando uma ocorrência de `awaiting_reply` ou `pending_plan` permanece aberta até o prazo.
Os prazos começam em `first_seen_at` e usam, respectivamente, `close_awaiting_reply_minutes` e `close_pending_plan_minutes`.
Cada chave ativa o encerramento pelo motivo correspondente.

O despacho publica um aviso por ocorrência com o início da espera, a data de encerramento em UTC e a ação para continuar.
`close_notice_minutes` define a antecedência do aviso.
Na preparação do envio, o despacho usa o relógio do núcleo para somar a antecedência ao horário atual.
O aviso anuncia a data mais tardia entre esse resultado e o prazo contado de `first_seen_at`.
Antes do comentário final, o despacho respeita a data anunciada e qualquer prazo vigente mais tardio.
Uma nova ocorrência tem prazo e aviso próprios.

Se a tarefa receber uma resposta, tiver uma aprovação pedida, ganhar PR ou deixar de atender à condição de espera, o despacho cancela o encerramento.
Enquanto o worker refaz o plano, `close_pending_plan_minutes` não encerra a tarefa.
Na política `router`, se `watchdog.turn_minutes` estiver configurado, o vigia pode avisar sobre o [turno longo](#turno-longo) após o aceite do envio.
Os efeitos cancelados que estiverem na fila ficam em `rejected` com o motivo, mesmo durante um bloqueio de publicação.
Se o prazo for removido enquanto o aviso ou o comentário final estiver na fila, o despacho rejeita os efeitos pendentes.
O despacho grava o motivo “Encerramento cancelado: o prazo foi removido.”
A ocorrência recebe no máximo um aviso, mesmo se o prazo voltar.
O aviso e o comentário final ficam fora da atividade e dos efeitos pendentes que determinam a espera.

No prazo, o despacho exige o recibo do aviso para publicar o comentário final.
Se o envio do comentário final ficar incerto, o despacho aguarda a reconciliação.
No canal `github`, o despacho fecha a issue após o recibo do comentário final. A ingestão registra o encerramento da tarefa.
Se o fechamento ficar incerto, o despacho consulta o estado da issue pelo fluxo normal de reconciliação.
No canal `page`, o despacho encerra a tarefa após o recibo do comentário no fio, com o mesmo resultado do botão Encerrar tarefa.
Após o recibo do comentário final, o despacho conclui o fechamento mesmo se o prazo aumentar ou for removido.
Os demais motivos de cancelamento continuam valendo até o fechamento.
Nos dois canais, o `sync` cuida da parada, limpeza e arquivamento da thread encerrada.

### Encerramento por inatividade no PR

Se `close_stale_pr_minutes` estiver definido, o despacho pode encerrar tarefas abertas com PR criado pelo núcleo e ocorrência `stale_pr` aberta.
O prazo começa em `first_seen_at`, na última atividade registrada. A chave exige `pr_stale_minutes`, que também define o prazo do lembrete.

O despacho publica um aviso por ocorrência no PR e na issue de origem ou no fio da página.
Cada aviso anuncia a data mais tardia entre o prazo e o envio acrescido de `close_notice_minutes`.
Após os dois recibos e o último prazo anunciado ou vigente, o despacho publica o comentário final nos dois destinos.
Se houver comentário, revisão ou commit entregue, o vigia cancela o encerramento pendente e a próxima ocorrência tem prazo próprio.
Se a ingestão registrar merge ou fechamento antes de o núcleo enviar o fechamento do PR, o despacho rejeita o que estiver pendente.

Se o prazo for removido enquanto houver aviso ou comentário final na fila, o despacho rejeita os envios pendentes.
Se os comentários finais já puderem ter sido publicados, o despacho aguarda a reconciliação dos recibos.
Com os dois recibos, o despacho fecha o PR mesmo se o prazo mudar ou for removido.
A ingestão registra o encerramento da tarefa pelo PR. No canal `github`, o despacho também fecha a issue de origem após o recibo do PR.
No canal `page`, o fechamento do PR completa a sequência.
Se o fechamento do PR ficar incerto, o despacho usa a reconciliação de efeitos.

### Turno longo

Com `watchdog.turn_minutes` configurado na política `router`, o vigia acompanha o envio aceito mais antigo que ainda aguarda resposta.
O prazo começa na confirmação do envio `spawn` ou `tell`. Vários envios podem receber a mesma resposta.
Se o BB aceitar um `recover` antes do primeiro turno, o envio da recuperação substitui o `spawn` na contagem do prazo.
Os comentários `turn:` e `plan:` registram os IDs dos envios respondidos. Um comentário `plan:` sem essa lista responde a todos os envios aceitos antes dele.

Após registrar as entregas, o despacho avalia o prazo. Quando a idade do envio supera `turn_minutes`, o vigia abre `long_turn` e enfileira um aviso na mesma transação.
O aviso informa a data do envio em UTC, o prazo vigente e o ID da thread. O texto é o mesmo na issue e no fio da página.
O comando `tasks --format text` mostra `turno longo` em “Paradas ou aguardando”.

Se `thread_error` ou `pending_command` estiver aberto, o vigia impede a abertura ou fecha a ocorrência de turno longo.
O vigia também fecha a ocorrência no despacho que encontra uma resposta registrada ou a tarefa encerrada.
Se o prazo mudar, a ocorrência aberta conserva o prazo original e as novas aberturas usam o valor vigente.
Se a chave for removida, o próximo despacho fecha a ocorrência. Um aviso já enfileirado segue o fluxo comum de publicação.

Se uma parada manual ou mensagem direta na thread do BB deixar o envio original sem resposta registrada, `long_turn` permanece aberta até a tarefa encerrar.
Enquanto essa ocorrência estiver aberta, o vigia deixa de avisar sobre outro turno longo da mesma tarefa.

### Onde o vigia roda

O `sync` aproveita o estado, o log de erro e os comandos que já consulta no BB.
Somente para threads em erro, ele acrescenta uma consulta de interações para detectar comandos pendentes simultâneos.
O `dispatch` observa efeitos incertos no banco, confere o prazo das ocorrências e envia os comentários pelo fluxo existente.
Ele observa novamente após o envio para registrar efeitos que acabaram de ficar incertos.
Essas avaliações não consultam BB, GitHub ou modelo. Somente a publicação e a reconciliação do aviso usam GitHub.
Assim, cada ciclo de `run` executa o vigia; os comandos avulsos `sync` e `dispatch` mantêm o mesmo fluxo, sem comando novo.
O `sync` registra observações, mas não publica. Execute o `dispatch` para preparar e enviar avisos, como os outros comentários.
O comando `tasks` mostra `stalled_reasons`, com `reason` e `first_seen_at`, usando somente leitura do banco.

### Textos dos avisos

Os textos dos avisos informam a situação, o início observado e a ação humana.
Todos os motivos mostram o início em `DD/MM/AAAA às HH:MM UTC`, convertido para UTC, sem alterar o valor gravado no banco:

- Thread em erro: “A thread está em erro desde 13/11/2026 às 02:31 UTC”, com a causa registrada em bloco de código.
  Se nenhum turno começou, o texto orienta corrigir a causa e executar `recover TASK_ID --requester LOGIN --config CONFIG --database BANCO`.
  Nos demais casos, orienta enviar uma mensagem à thread no BB.
  Se a leitura do log falhar, o aviso informa que a causa está indisponível e não sugere `recover`.
- Comando pendente: “A tarefa aguarda aprovação de comando desde 13/11/2026 às 02:31 UTC”, seguido do comando em bloco de código.
  O texto orienta aprovar ou negar no BB. Acima de 2000 caracteres, o comando termina com `[comando cortado pelo limite do vigia]`.
  O bloco usa delimitadores maiores que os delimitadores presentes no comando; seu conteúdo permanece dado externo.
- Efeito incerto: “A tarefa tem efeito incerto desde 13/11/2026 às 02:31 UTC”, com tipo e `retry EFFECT_ID --requester LOGIN --config CONFIG --database BANCO`.
  O texto pede conferir o resultado antes de solicitar a nova tentativa.

Substitua `LOGIN`, `CONFIG` e `BANCO` pelos valores da instalação ao executar os comandos sugeridos.
O vigia omite valores exatos das credenciais conhecidas do ambiente e credenciais embutidas em URLs antes de preparar o aviso.
Ele não altera argumentos apenas pelo nome da opção.
Cada comentário termina com `<!-- superagent-effect: ID -->` e usa recibo, reconciliação e limite da API comuns.
Se a resposta da publicação se perder, o próximo despacho adota o comentário pelo marcador, sem republicar.

## Configuração

A tabela `[watchdog]` é obrigatória, sem valor padrão:

```toml
[watchdog]
stale_minutes = 30
# Opcional; sem esta chave, o lembrete de PR fica desligado.
# pr_stale_minutes = 1440
# Opcional; sem esta chave, o aviso de turno longo fica desligado.
# turn_minutes = 60
# Opcional. Sem esta chave, a verificação da máquina dos workers fica desligada.
# machine_offline_minutes = 30
# O nome liga o aviso da máquina do núcleo. O prazo padrão é de 30 minutos.
# core_machine = "vps-superagent"
# core_machine_offline_minutes = 30
# Opcional. Prazo de abertura e recuperação do aviso de servidor do BB.
# bb_offline_minutes = 5
# Opcionais. Cada prazo ativa o encerramento pelo motivo correspondente.
# close_awaiting_reply_minutes = 10080
# close_pending_plan_minutes = 10080
# close_stale_pr_minutes = 10080
# Antecedência opcional. O padrão é 1440 minutos.
# close_notice_minutes = 1440
```

`stale_minutes` exige um inteiro maior que zero. Configurações sem essa tabela são recusadas com uma mensagem que cita `watchdog`.

## Falhas e limites

Se não houver recibo, o efeito continua incerto e exige `retry` humano; não há repetição automática.
Um aviso incerto não gera outro aviso e não bloqueia a entrega do worker.

O vigia nunca aprova comandos, executa `recover` ou `retry`, nem faz merge. A aprovação de comandos em máquina `full` é do `sync`.
Ele não cobre pedidos de alteração de arquivos, ausência genérica de progresso ou tarefas encerradas.
Não há e-mail, Slack, resumo diário ou recuperação automática.

## Onde está no código

- `superagent/watchdog/_rules.py`: observações, ocorrências, prazos e textos dos avisos.
- `superagent/watchdog/_machine.py`: verificação da máquina dos workers e reserva dos efeitos de abertura e fechamento.
- `superagent/plans/_sync.py` e `superagent/dispatch/_cycle.py`: chamadas do vigia em `sync` e `dispatch`.
- `tests/test_watchdog.py`, `tests/test_watchdog_pr_head.py`, `tests/test_watchdog_reminders.py` e `tests/test_summary_watchdog.py`: testes da área.
- `tests/test_watchdog_machine.py`: testes do aviso de máquina dos workers desconectada.
