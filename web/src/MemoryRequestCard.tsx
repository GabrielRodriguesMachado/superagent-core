import { useLayoutEffect, useRef, useState } from "react";
import type { MemoryRequest } from "./api";
import { date, Repository } from "./presentation";

export function MemoryRequestCard({ item }: { item: MemoryRequest }) {
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const result = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    const element = result.current;
    if (!element) return;
    const measure = () => {
      const lineHeight = parseFloat(getComputedStyle(element).lineHeight);
      setOverflowing(element.scrollHeight > lineHeight * 4);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [item.result]);

  const state = {
    queued: "na fila",
    running: "em andamento",
    done:
      item.version === null
        ? "concluído: o agente não alterou a parte"
        : "concluído",
    failed: "falhou",
  }[item.state];

  return (
    <article className="message memory-request">
      <header>
        <b>Pedido ao agente de notas</b>
        <time dateTime={item.created_at}>{date(item.created_at)}</time>
      </header>
      <h2>{item.title}</h2>
      <Repository name={item.repository} />
      <p className="memory-instruction">{item.instruction}</p>
      <p role="status">{state}</p>
      {item.state === "failed" && <p>{item.error}</p>}
      {item.state === "done" && item.version !== null && (
        <a
          href={`#/a/${encodeURIComponent(item.slug)}/${encodeURIComponent(item.repository)}`}
        >
          Ver a versão nova
        </a>
      )}
      {item.result && (
        <>
          <p
            ref={result}
            className={`memory-request-result${expanded ? " expanded" : ""}`}
          >
            {item.result}
          </p>
          {overflowing && (
            <button
              className="button"
              aria-expanded={expanded}
              onClick={() => setExpanded(!expanded)}
            >
              {expanded ? "Mostrar menos" : "Mostrar tudo"}
            </button>
          )}
        </>
      )}
    </article>
  );
}
