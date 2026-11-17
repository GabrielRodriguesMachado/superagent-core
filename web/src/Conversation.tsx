import { useLayoutEffect, useRef, useState } from "react";
import { post, useRead, type ConversationData } from "./api";
import {
  Body,
  date,
  ReadError,
  Repository,
  Status,
  taskLink,
} from "./presentation";
import { MessageBox } from "./MessageBox";
import { MessageOptions } from "./MessageOptions";
import { MemoryRequestCard } from "./MemoryRequestCard";
import { LinearCards } from "./LinearCards";

const interval = (data: ConversationData) =>
  data.items.some(
    (item) =>
      item.type !== "memory_request" &&
      (item.state === "pending" || item.state === "running"),
  )
    ? 5_000
    : 15_000;

export function Conversation({
  onUnauthorized,
}: {
  onUnauthorized: () => void;
}) {
  const { reading, retry, refreshError } = useRead<ConversationData>(
    "/api/conversation",
    onUnauthorized,
    interval,
  );
  const repositories = useRead<string[]>("/api/repositories", onUnauthorized);
  const [body, setBody] = useState("");
  const [repository, setRepository] = useState("");
  const [sendingOption, setSendingOption] = useState(false);
  const [optionError, setOptionError] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  const opened = useRef(false);
  useLayoutEffect(() => {
    if (reading.status === "ready" && !opened.current) {
      end.current?.scrollIntoView();
      void document.fonts?.ready.then(() => end.current?.scrollIntoView());
      opened.current = true;
    }
  }, [reading.status]);

  async function selectOption(text: string) {
    if (sendingOption) return;
    setSendingOption(true);
    setOptionError(false);
    try {
      await post(
        "/api/conversation/messages",
        repository ? { body: text, repository } : { body: text },
        onUnauthorized,
      );
      retry();
    } catch {
      setOptionError(true);
    } finally {
      setSendingOption(false);
    }
  }

  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const { items, daily_limit_reached } = reading.data;
  return (
    <>
      <h1>Conversa</h1>
      <div className="conversation" aria-label="Mensagens da conversa">
        {items.map((item, index) =>
          item.type === "memory_request" ? (
            <MemoryRequestCard key={item.id} item={item} />
          ) : (
            <article
              className={`message${item.speaker === "person" ? " own" : ""}`}
              key={item.id}
            >
              <header>
                <b>{item.speaker === "person" ? "Você" : "Agente"}</b>
                <time dateTime={item.created_at}>{date(item.created_at)}</time>
              </header>
              <div className="message-body">
                <Body text={item.text} />
              </div>
              {item.speaker === "person" && <LinearCards cards={item.cards} />}
              {item.speaker === "person" && (
                <div className="conversation-result">
                  {(item.state === "pending" || item.state === "running") && (
                    <p className="muted" role="status">
                      {item.state === "pending" && daily_limit_reached
                        ? "O limite de hoje do agente foi atingido. A mensagem fica na fila."
                        : "Decidindo…"}
                    </p>
                  )}
                  {item.action === "join" && <p>Juntei à tarefa</p>}
                  {item.action === "follow" && (
                    <p>Já existe esta tarefa. Você passou a seguir.</p>
                  )}
                  {item.action === "none" && (
                    <p className="muted">
                      Sem pedido de trabalho nesta mensagem.
                    </p>
                  )}
                  {item.tasks?.map((task, taskIndex) => {
                    const content = (
                      <>
                        <strong>{task.title}</strong>
                        <Repository name={task.repository} />
                        <Status stage={task.stage} />
                      </>
                    );
                    return task.id === null ? (
                      <div className="conversation-task" key={taskIndex}>
                        {content}
                      </div>
                    ) : (
                      <a
                        className="conversation-task"
                        key={task.id}
                        href={taskLink(task)}
                      >
                        {content}
                      </a>
                    );
                  })}
                  {item.state === "failed" && (
                    <button
                      className="button"
                      onClick={() => setBody(item.text)}
                    >
                      Enviar de novo
                    </button>
                  )}
                </div>
              )}
              {item.speaker === "agent" &&
                item.action === "ask" &&
                item.options && (
                  <MessageOptions
                    options={item.options}
                    disabled={
                      sendingOption ||
                      items
                        .slice(index + 1)
                        .some(
                          (next) =>
                            next.type !== "memory_request" &&
                            next.speaker === "person",
                        )
                    }
                    onSelect={(text) => void selectOption(text)}
                  />
                )}
            </article>
          ),
        )}
      </div>
      {optionError && (
        <p role="alert">
          Não foi possível enviar a opção. Escolha novamente para tentar de
          novo.
        </p>
      )}
      {refreshError && <ReadError retry={retry} />}
      <MessageBox
        url="/api/conversation/messages"
        body={body}
        setBody={setBody}
        repositories={
          repositories.reading.status === "ready"
            ? repositories.reading.data
            : []
        }
        repository={repository}
        setRepository={setRepository}
        onSent={retry}
        onUnauthorized={onUnauthorized}
      />
      {repositories.reading.status === "error" && (
        <ReadError retry={repositories.retry} />
      )}
      <div ref={end} />
    </>
  );
}
