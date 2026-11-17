import type { Task } from "./api";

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

export const taskLink = (task: Task) =>
  task.id === null ? undefined : `#/t/${encodeURIComponent(task.id)}`;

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
