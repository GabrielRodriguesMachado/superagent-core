import { useCallback, useEffect, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  useRead,
  type Plan,
  type Stage,
  type Task,
  type TaskDetail,
} from "./api";

const labels: Record<Stage, string> = {
  plan_pending: "plano à espera de aprovação",
  pr_open: "PR aberto",
  working: "em andamento",
  merged: "entrou no código",
  closed: "encerrada sem merge",
};
const date = (value: string) =>
  new Date(value).toLocaleString("pt-BR", {
    dateStyle: "short",
    timeStyle: "short",
  });
const taskLink = (task: Task) => `#/t/${encodeURIComponent(task.id)}`;

function ReadError({ retry }: { retry: () => void }) {
  return (
    <div role="alert">
      <p>Não foi possível ler os dados.</p>
      <button className="button" onClick={retry}>
        Tentar de novo
      </button>
    </div>
  );
}

function Status({ stage }: { stage: Stage }) {
  return <span className={`status ${stage}`}>{labels[stage]}</span>;
}

function Body({ text }: { text: string }) {
  return (
    <div className="markdown">
      <Markdown remarkPlugins={[remarkGfm]}>{text}</Markdown>
    </div>
  );
}

function PlanBox({ plan }: { plan: Plan }) {
  return (
    <section className="plan" aria-label={`Plano — revisão ${plan.revision}`}>
      <header>
        <b>Plano</b>
        <span>revisão {plan.revision}</span>
      </header>
      <Body text={plan.plan} />
      {plan.approver && <footer>aprovado por {plan.approver}</footer>}
    </section>
  );
}

function Thread({
  id,
  login,
  onUnauthorized,
}: {
  id: string;
  login: string;
  onUnauthorized: () => void;
}) {
  const { reading, retry } = useRead<TaskDetail>(
    `/api/tasks/${id}`,
    onUnauthorized,
  );
  if (reading.status === "loading") return <p role="status">A carregar…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const task = reading.data;
  const github = `https://github.com/${task.repository}`;
  const shownPlans = new Set<number>();
  return (
    <>
      <a className="back" href="#/tarefas">
        ‹ Tarefas
      </a>
      <h1>{task.title}</h1>
      <Status stage={task.stage} />
      <dl className="metadata">
        <dt>Repositório</dt>
        <dd>{task.repository}</dd>
        <dt>Pedida por</dt>
        <dd>{task.requester}</dd>
        <dt>GitHub</dt>
        <dd>
          <a href={`${github}/issues/${task.issue}`}>Issue #{task.issue}</a>
          {task.pr_number !== null && (
            <>
              {" "}
              ·{" "}
              <a href={`${github}/pull/${task.pr_number}`}>
                PR #{task.pr_number}
              </a>
            </>
          )}
        </dd>
      </dl>
      <div className="thread">
        {task.events.map((event, index) => {
          const match = /^Plano — revisão (\d+)\b/.exec(event.body);
          if (match) {
            const revision = Number(match[1]);
            const plan = task.plans.find((item) => item.revision === revision);
            if (!plan || shownPlans.has(revision)) return null;
            shownPlans.add(revision);
            return <PlanBox key={`plan-${revision}`} plan={plan} />;
          }
          const approval =
            ["comment", "pr_comment"].includes(event.kind) &&
            event.body.trim() === "/aprovar";
          if (
            approval ||
            event.kind === "ci_failure" ||
            event.kind === "pr_conflict"
          ) {
            return (
              <p className="event" key={index}>
                <time dateTime={event.created_at}>
                  {date(event.created_at)}
                </time>
                <span>
                  {approval
                    ? `plano aprovado por ${event.author}`
                    : event.kind === "ci_failure"
                      ? "Falha no CI"
                      : "Conflito no PR"}
                </span>
              </p>
            );
          }
          const own = event.author.toLowerCase() === login.toLowerCase();
          return (
            <article className={`message${own ? " own" : ""}`} key={index}>
              <header>
                <b>{event.author}</b>
                <time dateTime={event.created_at}>
                  {date(event.created_at)}
                </time>
              </header>
              <div className="message-body">
                <Body text={event.body} />
              </div>
            </article>
          );
        })}
        {task.plans
          .filter((plan) => !shownPlans.has(plan.revision))
          .map((plan) => (
            <PlanBox key={`plan-${plan.revision}`} plan={plan} />
          ))}
      </div>
    </>
  );
}

type SortKey = "title" | "stage" | "repository" | "requester" | "created_at";
const columns: [SortKey, string][] = [
  ["title", "Tarefa"],
  ["stage", "Estado"],
  ["repository", "Repositório"],
  ["requester", "Pedida por"],
  ["created_at", "Criada"],
];

function Tasks({ onUnauthorized }: { onUnauthorized: () => void }) {
  const { reading, retry } = useRead<Task[]>("/api/tasks", onUnauthorized);
  const [closed, setClosed] = useState(false);
  const [sort, setSort] = useState<{ key: SortKey; direction: number }>({
    key: "created_at",
    direction: -1,
  });
  if (reading.status === "loading") return <p role="status">A carregar…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const isClosed = (task: Task) =>
    task.stage === "merged" || task.stage === "closed";
  const completed = reading.data.filter(isClosed).length;
  const tasks = reading.data
    .filter((task) => isClosed(task) === closed)
    .sort((a, b) => {
      const priority =
        Number(b.stage === "plan_pending") - Number(a.stage === "plan_pending");
      const value = (task: Task) =>
        sort.key === "stage" ? labels[task.stage] : task[sort.key];
      const order =
        sort.key === "created_at"
          ? Date.parse(a.created_at) - Date.parse(b.created_at)
          : value(a).localeCompare(value(b), "pt-BR");
      return priority || order * sort.direction;
    });
  return (
    <>
      <h1>Tarefas</h1>
      <div className="filters" role="tablist" aria-label="Estado das tarefas">
        <button
          role="tab"
          aria-selected={!closed}
          onClick={() => setClosed(false)}
        >
          Abertas <span>{reading.data.length - completed}</span>
        </button>
        <button
          role="tab"
          aria-selected={closed}
          onClick={() => setClosed(true)}
        >
          Concluídas <span>{completed}</span>
        </button>
      </div>
      <table className="tasks-table">
        <thead>
          <tr>
            {columns.map(([key, label]) => (
              <th
                key={key}
                aria-sort={
                  sort.key === key
                    ? sort.direction === 1
                      ? "ascending"
                      : "descending"
                    : "none"
                }
              >
                <button
                  onClick={() =>
                    setSort({
                      key,
                      direction: sort.key === key ? -sort.direction : 1,
                    })
                  }
                >
                  {label}
                  {sort.key === key ? (sort.direction === 1 ? " ↑" : " ↓") : ""}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {tasks.map((task) => (
            <tr key={task.id}>
              <td>
                <a className="task-title" href={taskLink(task)}>
                  {task.title}
                </a>
                <small>
                  {task.repository} #{task.issue}
                </small>
              </td>
              <td>
                <Status stage={task.stage} />
              </td>
              <td>{task.repository}</td>
              <td>{task.requester}</td>
              <td>
                <time dateTime={task.created_at}>{date(task.created_at)}</time>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <ul className="tasks-list" aria-label="Tarefas">
        {tasks.map((task) => (
          <li key={task.id}>
            <a href={taskLink(task)}>
              <strong>{task.title}</strong>
              <Status stage={task.stage} />
              <small>
                {task.repository} #{task.issue}
              </small>
              <small>
                Pedida por {task.requester} · {date(task.created_at)}
              </small>
            </a>
          </li>
        ))}
      </ul>
      {!tasks.length && (
        <p className="muted">
          Nenhuma tarefa {closed ? "concluída" : "aberta"}.
        </p>
      )}
    </>
  );
}

function Workspace({
  login,
  onUnauthorized,
}: {
  login: string;
  onUnauthorized: () => void;
}) {
  const [hash, setHash] = useState(window.location.hash);
  const [logout, setLogout] = useState<"idle" | "pending" | "error">("idle");
  useEffect(() => {
    const changed = () => setHash(window.location.hash);
    window.addEventListener("hashchange", changed);
    if (!window.location.hash) window.location.replace("#/tarefas");
    return () => window.removeEventListener("hashchange", changed);
  }, []);
  async function signOut() {
    setLogout("pending");
    try {
      const response = await fetch("/auth/logout", { method: "POST" });
      if (!response.ok) throw new Error();
      onUnauthorized();
    } catch {
      setLogout("error");
    }
  }
  const task = /^#\/t\/([^/]+)$/.exec(hash);
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          superagent <span>· time</span>
        </div>
        <nav aria-label="Navegação">
          <a href="#/tarefas" aria-current="page">
            Tarefas
          </a>
        </nav>
        <div className="account">
          <span>{login}</span>
          <button onClick={signOut} disabled={logout === "pending"}>
            Sair
          </button>
          {logout === "error" && <p role="alert">Não foi possível sair.</p>}
        </div>
      </aside>
      <main className={task ? "" : "wide"}>
        {task ? (
          <Thread
            key={task[1]}
            id={task[1]}
            login={login}
            onUnauthorized={onUnauthorized}
          />
        ) : (
          <Tasks onUnauthorized={onUnauthorized} />
        )}
      </main>
    </div>
  );
}

export default function App() {
  const { reading, retry } = useRead<{ login: string }>("/api/me");
  const [expired, setExpired] = useState(false);
  const onUnauthorized = useCallback(() => setExpired(true), []);
  if (expired || (reading.status === "error" && reading.code === 401)) {
    return (
      <main className="entry">
        <h1>Superagent</h1>
        <a className="button primary" href="/auth/login">
          Entrar com o GitHub
        </a>
      </main>
    );
  }
  if (reading.status === "loading")
    return (
      <main className="entry">
        <p role="status">A carregar…</p>
      </main>
    );
  if (reading.status === "error")
    return (
      <main className="entry">
        {reading.code === 404 ? (
          <p>A entrada de pessoas não está configurada neste núcleo.</p>
        ) : (
          <ReadError retry={retry} />
        )}
      </main>
    );
  return (
    <Workspace login={reading.data.login} onUnauthorized={onUnauthorized} />
  );
}
