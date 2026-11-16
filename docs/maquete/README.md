# Maquete da página do time

`pagina.html` é a referência visual e de fluxo da página do time. Abra o arquivo em um navegador: ele funciona sozinho, sem servidor.

A maquete não é código do produto. Ela foi escrita à mão, guarda o estado só na memória da página e simula o router por comparação de palavras. O front do produto fica em `web/`.

## O que copiar dela

- **O visual.** As cores, a fonte e as formas estão nas variáveis de CSS do início do arquivo. Os valores vêm do tema do BB: cores neutras em `oklch`, fonte Inter, raio de 8 px, barra lateral com fundo próprio e botão principal escuro.
- **A estrutura das telas.** Início, Conversa, Tarefas, fio de uma tarefa, Assuntos, Parte, Fichas, Revisão da rodada e Busca.
- **O comportamento por largura.** Até 899 px, abas no topo. De 900 px em diante, barra lateral. De 1180 px em diante, três colunas, com o painel "Os meus fios" à direita.

## O que entra em cada etapa

| Etapa | Telas da maquete |
| --- | --- |
| 1. Entrar e ver | Início, Tarefas, fio de uma tarefa, Assuntos, Parte com versões, Fichas e Busca, só para leitura |
| 2. Agir no que já existe | Aprovar por botão, escrever em um fio, seguir tarefas e o painel "Os meus fios" |
| 3 e 4. Pedir pela página | Conversa, com a caixa de texto e as respostas do agente |
| 5. Corrigir a memória | Revisão da rodada, corrigir, restaurar, remover e pedir ao agente de notas |

## Dados

A memória mostrada é uma amostra real deste repositório: 8 partes e 30 fichas. As tarefas abertas, as pessoas `ana` e `bruno`, o card `ENS-14` e o PR #186 da maquete são inventados.
