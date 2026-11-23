import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Task, Stage } from "./api";

export const date = (value: string) => {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("pt-BR", {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    })
      .formatToParts(new Date(value))
      .map(({ type, value }) => [type, value]),
  );
  return `${parts.day} ${parts.month.replace(/\.$/, "")}, ${parts.hour}:${parts.minute}`;
};

export function Repository({ name }: { name: string }) {
  return (
    <span className="repository" title={name}>
      {name.split("/")[1]}
    </span>
  );
}

export const taskLink = (task: Pick<Task, "id">) =>
  task.id === null ? undefined : `#/t/${encodeURIComponent(task.id)}`;

export const partLink = (part: { slug: string; repository: string }) =>
  `#/a/${encodeURIComponent(part.slug)}/${encodeURIComponent(part.repository)}`;

export function ReadError({ retry }: { retry: () => void }) {
  return (
    <div role="alert">
      <p>Não foi possível ler os dados.</p>
      <button className="button" onClick={retry}>
        Tentar de novo
      </button>
    </div>
  );
}

export const labels: Record<Stage, string> = {
  queued: "na fila",
  plan_pending: "plano à espera de aprovação",
  pr_open: "PR aberto",
  awaiting_reply: "aguardando resposta",
  working: "em andamento",
  merged: "entrou no código",
  closed: "encerrada sem merge",
};

export function Status({ stage }: { stage: Stage }) {
  return <span className={`status ${stage}`}>{labels[stage]}</span>;
}

export function Body({ text }: { text: string }) {
  return (
    <div className="markdown">
      <Markdown remarkPlugins={[remarkGfm]}>
        {text.replace(/<!--[\s\S]*?-->/g, "")}
      </Markdown>
    </div>
  );
}
