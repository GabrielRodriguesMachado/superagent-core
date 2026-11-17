import { useState } from "react";

export function PartRequest({
  url,
  onUnauthorized,
}: {
  url: string;
  onUnauthorized: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [instruction, setInstruction] = useState("");
  const [status, setStatus] = useState<
    "idle" | "sending" | "sent" | "failed" | "conflict"
  >("idle");
  const length = [...instruction].length;
  const disabled = status === "sending" || length === 0 || length > 2_000;

  async function send() {
    if (disabled) return;
    setStatus("sending");
    try {
      const response = await fetch(`${url}/requests`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instruction }),
      });
      if (response.status === 401) onUnauthorized();
      setStatus(
        response.ok ? "sent" : response.status === 409 ? "conflict" : "failed",
      );
      if (response.ok) setOpen(false);
    } catch {
      setStatus("failed");
    }
  }

  return (
    <>
      <button
        className="button"
        onClick={() => {
          setOpen(!open);
          if (status === "sent") {
            setStatus("idle");
            setInstruction("");
          }
        }}
      >
        Pedir ao agente
      </button>
      {status === "sent" && (
        <p role="status" className="part-request">
          Pedido enviado. <a href="#/conversa">Acompanhe na Conversa.</a>
        </p>
      )}
      {open && (
        <form
          className="part-form part-request"
          aria-label="Pedir ao agente"
          onSubmit={(event) => {
            event.preventDefault();
            void send();
          }}
        >
          <p>
            O agente de notas confere esta parte contra o código e grava uma
            versão nova. Leva alguns minutos.
          </p>
          <div className="form-field">
            <label htmlFor="memory-instruction">Instrução</label>
            <textarea
              id="memory-instruction"
              value={instruction}
              rows={4}
              required
              disabled={status === "sending"}
              aria-describedby="memory-instruction-count"
              onChange={(event) => setInstruction(event.target.value)}
            />
            <small id="memory-instruction-count">{length} / 2000</small>
          </div>
          {status === "conflict" && (
            <p role="alert">
              Não dá para pedir agora: a parte foi removida ou o agente de notas
              não está configurado.
            </p>
          )}
          {status === "failed" && <p role="alert">Não foi possível enviar.</p>}
          <button className="button primary" disabled={disabled}>
            {status === "sending"
              ? "Enviando…"
              : status === "failed"
                ? "Tentar de novo"
                : "Enviar"}
          </button>
        </form>
      )}
    </>
  );
}
