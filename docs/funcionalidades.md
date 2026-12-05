# Mapa das funcionalidades

Os nomes deste mapa valem para issues, cenários, capturas de tela e legendas.

## Conversa

- **Como chegar** — Abra Conversa na navegação (`#/conversa`).
- **O que a pessoa faz** — Envia mensagens ao Superagent, faz pedidos e acompanha as respostas.
- **Evidência** — sem evidência ainda

## Início

- **Como chegar** — Abra Início na navegação (`#/inicio`).
- **O que a pessoa faz** — Consulta os planos pendentes e as atividades recentes do time.
- **Evidência** — sem evidência ainda

## Tarefas

- **Como chegar** — Abra Tarefas na navegação (`#/tarefas`).
- **O que a pessoa faz** — Alterna entre tarefas abertas e concluídas, ordena a lista e abre o fio de uma tarefa.
- **Evidência** — sem evidência ainda

## Assuntos

- **Como chegar** — Abra Assuntos na navegação (`#/assuntos`).
- **O que a pessoa faz** — Consulta os assuntos da memória, filtra por repositório e abre a parte de um assunto.
- **Evidência** — sem evidência ainda

## Fichas

- **Como chegar** — Abra Fichas na navegação (`#/fichas`).
- **O que a pessoa faz** — Consulta o histórico de tarefas, filtra por repositório e abre uma ficha.
- **Evidência** — sem evidência ainda

## Meus fios

- **Como chegar** — Abra Meus fios na navegação (`#/meus-fios`).
- **O que a pessoa faz** — Consulta os fios que segue e identifica novidades e tarefas que precisam de uma ação.
- **Evidência** — sem evidência ainda

## Fio da tarefa

- **Como chegar** — Abra uma tarefa na lista ou em Meus fios (`#/t/<id>`).
- **O que a pessoa faz** — Lê o pedido e as mensagens, segue a tarefa e, quando tem permissão, envia mensagens ou aprova o plano.
- **Evidência** — sem evidência ainda

## Parte do assunto

- **Como chegar** — Abra uma parte na lista de assuntos (`#/a/<slug>/<repositório>`).
- **O que a pessoa faz** — Lê o estado e as lições da parte, consulta as versões e corrige a memória.
- **Evidência** — sem evidência ainda

## Ficha

- **Como chegar** — Abra uma ficha na lista de fichas ou a partir de um resultado de busca (`#/f/<dono>/<repositório>/<issue>`).
- **O que a pessoa faz** — Lê o pedido, a mudança e os arquivos envolvidos e consulta os links da issue e do PR.
- **Evidência** — sem evidência ainda

## Busca

- **Como chegar** — Envie um texto pelo campo de busca na navegação (`#/busca/<texto>`).
- **O que a pessoa faz** — Procura tarefas, partes de assuntos e fichas e abre os resultados.
- **Evidência** — sem evidência ainda

## 1. Pedir

- **Como chegar** — Abra uma issue ou comente em uma conversa do GitHub no repositório configurado.
- **O que a pessoa faz** — Descreve o trabalho e segue a política de menções do repositório. Com `require_mention`, menciona o agente para enviar a issue à triagem.
- **Evidência** — cenário `issue-ate-o-merge`, cenário `issue-parada-ate-a-mencao`

## 2. Aprovar o plano

- **Como chegar** — Abra o comentário com o plano na conversa do GitHub quando o repositório exigir aprovação antes do código.
- **O que a pessoa faz** — Comenta `/aprovar` para aprovar a revisão atual ou descreve as mudanças que quer no plano.
- **Evidência** — cenário `issue-ate-o-merge`, cenário `resposta-ao-worker-depois-do-plano`

## 3. Receber a entrega

- **Como chegar** — Abra o comentário de entrega na conversa do GitHub.
- **O que a pessoa faz** — Lê o resumo e abre o PR para conferir a entrega.
- **Evidência** — cenário `issue-ate-o-merge`, cenário `revisao-automatica-com-achado`, cenário `merge-com-arquivo-protegido`

## 4. Revisão automática

- **Como chegar** — Abra o PR no GitHub quando o repositório tiver a revisão automática configurada.
- **O que a pessoa faz** — Lê o parecer publicado no PR e pode pedir uma revisão com `/revisar`.
- **Evidência** — cenário `issue-ate-o-merge`, cenário `revisao-automatica-com-achado`, cenário `merge-com-arquivo-protegido`

## 5. Merge e encerramento

- **Como chegar** — Abra o PR da tarefa no GitHub.
- **O que a pessoa faz** — Decide se mescla ou fecha o PR e pode conferir o encerramento da tarefa.
- **Evidência** — cenário `issue-ate-o-merge`, cenário `revisao-automatica-com-achado`, cenário `merge-com-arquivo-protegido`

## Avisos

- **Como chegar** — Abra o comentário do vigia na issue quando a tarefa ficar parada à espera de uma pessoa. Se o vigia detectar a ausência do sinal, consulte a issue **Plugin de avisos do BB sem sinal** no repositório principal.
- **O que a pessoa faz** — Lê a situação e executa a ação indicada no aviso.
- **Evidência** — sem evidência ainda
