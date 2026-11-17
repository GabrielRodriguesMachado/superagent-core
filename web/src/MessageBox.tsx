import { useLayoutEffect, useRef, useState } from "react";
import { post } from "./api";

export function MessageBox({
  url,
  repositories,
  onSent,
  onUnauthorized,
}: {
  url: string;
  repositories?: string[];
  onSent: () => void;
  onUnauthorized: () => void;
}) {
  const [body, setBody] = useState("");
  const [repository, setRepository] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const length = [...body].length;
  const disabled =
    pending ||
    !body.trim() ||
    length > 10_000 ||
    (repositories !== undefined && !repository);

  useLayoutEffect(() => {
    const field = textarea.current!;
    field.style.height = "auto";
    field.style.height = `${field.scrollHeight}px`;
  }, [body]);

  async function send() {
    if (disabled) return;
    setPending(true);
    setError(false);
    try {
      await post(
        url,
        repositories ? { repository, body } : { body },
        onUnauthorized,
      );
      setBody("");
      onSent();
    } catch {
      setError(true);
    } finally {
      setPending(false);
    }
  }

  return (
    <form
      className="message-form"
      aria-label={repositories ? "Novo pedido" : "Escrever no fio"}
      onSubmit={(event) => {
        event.preventDefault();
        void send();
      }}
    >
      <div className="message-box">
        <textarea
          ref={textarea}
          aria-label={repositories ? "Pedido" : "Mensagem"}
          placeholder={
            repositories ? "Peça um trabalho ao time…" : "Escreva no fio…"
          }
          rows={2}
          value={body}
          disabled={pending}
          onChange={(event) => setBody(event.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              !event.shiftKey &&
              !event.nativeEvent.isComposing
            ) {
              event.preventDefault();
              void send();
            }
          }}
        />
        <div className="message-controls">
          {repositories && (
            <select
              aria-label="Repositório"
              value={repository}
              disabled={pending}
              onChange={(event) => setRepository(event.target.value)}
            >
              <option value="">Selecione o repositório</option>
              {repositories.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          )}
          <button className="button primary" disabled={disabled}>
            {pending ? "Enviando…" : "Enviar"}
          </button>
        </div>
      </div>
      {length > 10_000 && (
        <p role="alert">O texto deve ter até 10.000 caracteres.</p>
      )}
      {error && (
        <div role="alert">
          <p>Não foi possível enviar.</p>
          <button className="button" disabled={disabled}>
            Tentar de novo
          </button>
        </div>
      )}
    </form>
  );
}
