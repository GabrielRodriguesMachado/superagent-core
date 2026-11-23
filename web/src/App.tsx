import { useCallback, useEffect, useRef, useState } from "react";
import {
  useRead,
  post,
  type Plan,
  type Task,
  type TaskDetail,
  type FollowedTask,
} from "./api";

import {
  date,
  Repository,
  taskLink,
  ReadError,
  labels,
  Status,
  Body,
} from "./presentation";
import { Home, Subjects, Part, Records, RecordPage, Search } from "./Memory";
import { MessageBox } from "./MessageBox";
import { MessageOptions } from "./MessageOptions";
import { Conversation } from "./Conversation";
import { LinearCards } from "./LinearCards";

function Unseen() {
  return <span className="unseen" role="img" aria-label="Novidade não vista" />;
}

function MyThreads({
  reading,
  retry,
  refreshError,
}: ReturnType<typeof useRead<FollowedTask[]>>) {
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const tasks = reading.data;
  return (
    <>
      <ul className="followed-list" aria-label="Tarefas seguidas">
        {tasks.map((task) => (
          <li key={task.id}>
            <a href={taskLink(task)}>
              <strong>
                {task.title} {task.unseen && <Unseen />}
              </strong>
              <Status stage={task.stage} />
              <Repository name={task.repository} />
              {task.needs_you && (
                <span className="needs-you">precisa de você</span>
              )}
            </a>
          </li>
        ))}
      </ul>
      {!tasks.length && <p className="muted">Nenhuma tarefa seguida.</p>}
      {refreshError && <ReadError retry={retry} />}
    </>
  );
}

function PlanBox({
  plan,
  onApprove,
  pending,
  approving,
  onSelectOption,
  optionsDisabled,
}: {
  plan: Plan;
  onApprove?: () => void;
  pending: boolean;
  approving: boolean;
  onSelectOption?: (text: string) => void;
  optionsDisabled: boolean;
}) {
  const block = onSelectOption
    ? /(?:^|\n)```opcoes[ \t]*\r?\n((?:(?!```)[^\n]*\n)*)```[ \t]*\s*$/.exec(
        plan.plan,
      )
    : null;
  const options = block?.[1]
    .split(/\r?\n/)
    .filter((line) => line.trim());
  const validOptions =
    options &&
    options.length >= 2 &&
    options.length <= 4 &&
    options.every((option) => [...option].length <= 60);
  return (
    <section className="plan" aria-label={`Plano — revisão ${plan.revision}`}>
      <header>
        <b>Plano</b>
        <span>revisão {plan.revision}</span>
      </header>
      <Body
        text={validOptions ? plan.plan.slice(0, block!.index) : plan.plan}
      />
      {validOptions && onSelectOption && (
        <MessageOptions
          options={options}
          disabled={pending || optionsDisabled}
          onSelect={onSelectOption}
        />
      )}
      {plan.approval_state === "accepted" && plan.approver && (
        <footer>aprovado por {plan.approver}</footer>
      )}
      {onApprove && (
        <footer>
          <button
            className="button primary"
            disabled={pending}
            onClick={onApprove}
          >
            {approving ? "Aprovando…" : "Aprovar"}
          </button>
        </footer>
      )}
    </section>
  );
}

function Thread({
  id,
  login,
  onUnauthorized,
  onThreadsChanged,
  onTitle,
}: {
  id: string;
  login: string;
  onUnauthorized: () => void;
  onThreadsChanged: () => void;
  onTitle: (task: { id: string; title: string }) => void;
}) {
  const [body, setBody] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [confirmClose, setConfirmClose] = useState(false);
  const [pending, setPending] = useState(false);
  const [approving, setApproving] = useState<number | null>(null);
  const [followPending, setFollowPending] = useState(false);
  const [followError, setFollowError] = useState(false);
  const [seenError, setSeenError] = useState(false);
  const opened = useRef(false);
  const markingSeen = useRef(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const { reading, retry, refreshError } = useRead<TaskDetail>(
    `/api/tasks/${id}`,
    onUnauthorized,
    15_000,
  );
  const title = reading.status === "ready" ? reading.data.title : null;
  useEffect(() => {
    if (title !== null) onTitle({ id, title });
  }, [id, title, onTitle]);
  useEffect(() => {
    if (reading.status !== "ready" || seenError || markingSeen.current) return;
    if (opened.current && !reading.data.unseen) return;
    opened.current = true;
    markingSeen.current = true;
    void post(`/api/tasks/${id}/seen`, {}, onUnauthorized)
      .then(onThreadsChanged)
      .catch(() => setSeenError(true))
      .finally(() => {
        markingSeen.current = false;
      });
  }, [reading, seenError, id, onUnauthorized, onThreadsChanged]);
  useEffect(() => {
    setApproving((revision) =>
      refreshError ||
      (reading.status === "ready" &&
        reading.data.plans.some(
          (plan) =>
            plan.revision === revision && plan.approval_state === "accepted",
        ))
        ? null
        : revision,
    );
  }, [reading, refreshError]);
  async function follow(following: boolean) {
    if (followPending) return;
    setFollowPending(true);
    setFollowError(false);
    try {
      await post(
        `/api/tasks/${id}/${following ? "unfollow" : "follow"}`,
        {},
        onUnauthorized,
      );
      retry();
      onThreadsChanged();
    } catch {
      setFollowError(true);
    } finally {
      setFollowPending(false);
    }
  }
  async function act(action: string, revision?: number) {
    if (pending || approving !== null) return;
    setApproving(revision ?? null);
    setPending(true);
    setActionError(null);
    try {
      await post(`/api/tasks/${id}/${action}`, {}, onUnauthorized);
      retry();
    } catch {
      setApproving(null);
      setActionError(
        action === "close"
          ? "Não foi possível encerrar a tarefa."
          : "Não foi possível aprovar o plano.",
      );
    } finally {
      setPending(false);
    }
  }
  async function selectOption(text: string) {
    if (pending || approving !== null) return;
    setPending(true);
    setActionError(null);
    try {
      await post(`/api/tasks/${id}/messages`, { body: text }, onUnauthorized);
      retry();
    } catch {
      setActionError(
        "Não foi possível enviar a opção. Escolha novamente para tentar de novo.",
      );
    } finally {
      setPending(false);
    }
  }
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const task = reading.data;
  const github = `https://github.com/${task.repository}`;
  const shownPlans = new Set<number>();
  const latestRevision = Math.max(...task.plans.map((plan) => plan.revision));
  function planBox(plan: Plan, eventIndex = task.events.length) {
    return (
      <PlanBox
        key={`plan-${plan.revision}`}
        plan={plan}
        pending={pending || approving !== null}
        approving={approving === plan.revision}
        onSelectOption={
          task.channel === "page"
            ? (text) => void selectOption(text)
            : undefined
        }
        optionsDisabled={
          !task.can_act ||
          plan.revision !== latestRevision ||
          task.events
            .slice(eventIndex + 1)
            .some((event) => event.kind === "page_message")
        }
        onApprove={
          task.can_act &&
          task.stage === "plan_pending" &&
          plan.revision === latestRevision
            ? () => void act(`plans/${plan.revision}/approve`, plan.revision)
            : undefined
        }
      />
    );
  }
  return (
    <>
      <a className="back" href="#/tarefas">
        ‹ Tarefas
      </a>
      <h1>{task.title}</h1>
      <Status stage={task.stage} />
      <div className="task-actions">
        <button
          className="button"
          disabled={followPending}
          onClick={() => void follow(task.following)}
        >
          {task.following ? "Deixar de seguir" : "Seguir"}
        </button>
      </div>
      {followError && (
        <p role="alert">Não foi possível alterar o acompanhamento.</p>
      )}
      {seenError && (
        <div role="alert">
          <p>Não foi possível marcar o fio como visto.</p>
          <button
            className="button"
            onClick={() => {
              opened.current = false;
              setSeenError(false);
            }}
          >
            Tentar de novo
          </button>
        </div>
      )}
      <dl className="metadata">
        <dt>Repositório</dt>
        <dd>
          <Repository name={task.repository} />
        </dd>
        <dt>Pedida por</dt>
        <dd>{task.requester}</dd>
        <dt>Origem</dt>
        <dd>{task.channel === "page" ? "página" : "issue"}</dd>
        {(task.channel === "github" || task.pr_number !== null) && (
          <>
            <dt>GitHub</dt>
            <dd>
              {task.channel === "github" && (
                <a href={`${github}/issues/${task.issue}`}>
                  Issue #{task.issue}
                </a>
              )}
              {task.channel === "github" && task.pr_number !== null && " · "}
              {task.pr_number !== null && (
                <a href={`${github}/pull/${task.pr_number}`}>
                  PR #{task.pr_number}
                </a>
              )}
            </dd>
          </>
        )}
      </dl>
      {task.channel === "github" && (
        <p>
          {task.can_act ? (
            "Esta tarefa nasceu numa issue. O que você escreve aqui não aparece no GitHub."
          ) : (
            <>
              Esta tarefa nasceu numa issue. Responda no GitHub.{" "}
              <a href={`${github}/issues/${task.issue}`}>Abrir issue</a>
            </>
          )}
        </p>
      )}
      <div className="thread">
        {task.events.map((event, index) => {
          if (
            index === 0 &&
            (event.kind === "issue" || event.kind === "page_request")
          ) {
            return (
              <section className="request" aria-label="Pedido" key={index}>
                <h2>Pedido</h2>
                <p className="muted">
                  {event.author} ·{" "}
                  <time dateTime={event.created_at}>
                    {date(event.created_at)}
                  </time>
                </p>
                <div
                  id="request-body"
                  className={`request-body${expanded ? " expanded" : ""}`}
                >
                  <Body text={event.body} />
                </div>
                <button
                  className="button"
                  aria-expanded={expanded}
                  aria-controls="request-body"
                  onClick={() => setExpanded(!expanded)}
                >
                  {expanded ? "Mostrar menos" : "Mostrar tudo"}
                </button>
                {event.kind === "page_request" && (
                  <LinearCards cards={event.cards} />
                )}
              </section>
            );
          }
          const match = /^Plano — revisão (\d+)\b/.exec(event.body);
          if (match) {
            const revision = Number(match[1]);
            const plan = task.plans.find((item) => item.revision === revision);
            if (!plan || shownPlans.has(revision)) return null;
            shownPlans.add(revision);
            return planBox(plan, index);
          }
          const approval = event.plan_approval;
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
              {event.kind === "page_message" && (
                <LinearCards cards={event.cards} />
              )}
            </article>
          );
        })}
        {task.plans
          .filter((plan) => !shownPlans.has(plan.revision))
          .map((plan) => planBox(plan))}
      </div>
      {actionError && <p role="alert">{actionError}</p>}
      {task.can_act && (
        <>
          <MessageBox
            body={body}
            setBody={setBody}
            url={`/api/tasks/${id}/messages`}
            onSent={retry}
            onUnauthorized={onUnauthorized}
          />
          {task.channel === "page" &&
            (confirmClose ? (
              <section aria-label="Confirmar encerramento">
                <p>
                  Encerrar esta tarefa? O PR, se existir, continua aberto no
                  GitHub.
                </p>
                <div className="task-actions">
                  <button
                    className="button"
                    disabled={pending}
                    onClick={() => void act("close")}
                  >
                    Confirmar encerramento
                  </button>
                  <button
                    className="button"
                    disabled={pending}
                    onClick={() => setConfirmClose(false)}
                  >
                    Cancelar
                  </button>
                </div>
              </section>
            ) : (
              <button
                className="button"
                disabled={pending}
                onClick={() => setConfirmClose(true)}
              >
                Encerrar tarefa
              </button>
            ))}
        </>
      )}
      {refreshError && <ReadError retry={retry} />}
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
  const { reading, retry, refreshError } = useRead<Task[]>(
    "/api/tasks",
    onUnauthorized,
    15_000,
  );
  const [closed, setClosed] = useState(false);
  const [sort, setSort] = useState<{ key: SortKey; direction: number }>({
    key: "created_at",
    direction: -1,
  });
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const isClosed = (task: Task) =>
    task.stage === "merged" || task.stage === "closed";
  const hasPriority = (task: Task) =>
    task.stage === "plan_pending" || task.stage === "awaiting_reply";
  const completed = reading.data.filter(isClosed).length;
  const tasks = reading.data
    .filter((task) => isClosed(task) === closed)
    .sort((a, b) => {
      const priority = Number(hasPriority(b)) - Number(hasPriority(a));
      const value = (task: Task) =>
        sort.key === "stage"
          ? labels[task.stage]
          : sort.key === "repository"
            ? task.repository.split("/")[1]
            : task[sort.key];
      const order =
        sort.key === "created_at"
          ? Date.parse(a.created_at) - Date.parse(b.created_at)
          : value(a).localeCompare(value(b), "pt-BR");
      return priority || order * sort.direction;
    });
  return (
    <>
      <h1>Tarefas</h1>
      <a className="back" href="#/conversa">
        Pedir pela Conversa
      </a>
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
          {tasks.map((task, index) => (
            <tr key={task.id ?? `queued-${index}`}>
              <td>
                {task.stage === "queued" ? (
                  <span className="task-title">{task.title}</span>
                ) : (
                  <a className="task-title" href={taskLink(task)}>
                    {task.title} {task.unseen && <Unseen />}
                  </a>
                )}
                <small>
                  <TaskOrigin task={task} />
                </small>
              </td>
              <td>
                <Status stage={task.stage} />
              </td>
              <td>
                <Repository name={task.repository} />
              </td>
              <td>{task.requester}</td>
              <td>
                <time dateTime={task.created_at}>{date(task.created_at)}</time>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <ul className="tasks-list" aria-label="Tarefas">
        {tasks.map((task, index) => (
          <li key={task.id ?? `queued-${index}`}>
            <div className="task-summary">
              {task.stage === "queued" ? (
                <strong>{task.title}</strong>
              ) : (
                <a href={taskLink(task)}>
                  <strong>
                    {task.title} {task.unseen && <Unseen />}
                  </strong>
                </a>
              )}
              <Status stage={task.stage} />
              <small>
                <TaskOrigin task={task} />
              </small>
              <small>
                Pedida por {task.requester} · {date(task.created_at)}
              </small>
            </div>
          </li>
        ))}
      </ul>
      {!tasks.length && (
        <p className="muted">
          Nenhuma tarefa {closed ? "concluída" : "aberta"}.
        </p>
      )}
      {refreshError && <ReadError retry={retry} />}
    </>
  );
}

function TaskOrigin({ task }: { task: Task }) {
  return (
    <>
      <Repository name={task.repository} /> ·{" "}
      {task.channel === "page" ? "página" : `issue #${task.issue}`}
      {task.channel === "page" && task.pr_number !== null && (
        <>
          {" "}
          ·{" "}
          <a
            href={`https://github.com/${task.repository}/pull/${task.pr_number}`}
          >
            PR #{task.pr_number}
          </a>
        </>
      )}
    </>
  );
}

function decodeSegment(value: string) {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function Workspace({
  login,
  onUnauthorized,
}: {
  login: string;
  onUnauthorized: () => void;
}) {
  const [hash, setHash] = useState(window.location.hash);
  const threads = useRead<FollowedTask[]>(
    "/api/me/threads",
    onUnauthorized,
    15_000,
  );
  const [taskTitle, setTaskTitle] = useState<{
    id: string;
    title: string;
  } | null>(null);
  const [logout, setLogout] = useState<"idle" | "pending" | "error">("idle");
  useEffect(() => {
    const changed = () => setHash(window.location.hash);
    window.addEventListener("hashchange", changed);
    if (!window.location.hash) window.location.replace("#/conversa");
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
  const part = /^#\/a\/([^/]+)\/([^/]+)$/.exec(hash);
  const record = /^#\/f\/([^/]+)\/([^/]+)\/([1-9][0-9]*)$/.exec(hash);
  const search = /^#\/busca\/(.*)$/.exec(hash);
  const page =
    task || hash === "#/tarefas"
      ? "tarefas"
      : part || hash === "#/assuntos"
        ? "assuntos"
        : record || hash === "#/fichas"
          ? "fichas"
          : search
            ? "busca"
            : hash === "#/meus-fios"
              ? "meus-fios"
              : hash === "#/inicio"
                ? "inicio"
                : "conversa";
  const pageTitle = {
    conversa: "Conversa",
    inicio: "Início",
    tarefas: "Tarefas",
    assuntos: "Assuntos",
    fichas: "Fichas",
    busca: "Busca",
    "meus-fios": "Meus fios",
  }[page];
  const title =
    task && taskTitle?.id === task[1]
      ? taskTitle.title
      : `${pageTitle} · Superagent`;
  const unseen =
    threads.reading.status === "ready"
      ? threads.reading.data.filter((item) => item.unseen).length
      : 0;
  useEffect(() => {
    document.title = `${unseen ? `(${unseen}) ` : ""}${title}`;
    return () => {
      document.title = "Superagent";
    };
  }, [title, unseen]);
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          superagent <span>· time</span>
        </div>
        <nav aria-label="Navegação">
          {[
            ["conversa", "Conversa"],
            ["inicio", "Início"],
            ["tarefas", "Tarefas"],
            ["assuntos", "Assuntos"],
            ["fichas", "Fichas"],
            ["meus-fios", "Meus fios"],
          ].map(([route, label]) => (
            <a
              key={route}
              className={route === "meus-fios" ? "threads-nav" : undefined}
              href={`#/${route}`}
              aria-current={page === route ? "page" : undefined}
            >
              {label}
            </a>
          ))}
        </nav>
        <form
          className="search-form"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            const query = new FormData(event.currentTarget).get("q") as string;
            window.location.hash = `/busca/${encodeURIComponent(query.trim())}`;
          }}
        >
          <input
            type="search"
            name="q"
            aria-label="Buscar no time"
            placeholder="Buscar no time"
          />
          <button className="button" type="submit">
            Buscar
          </button>
        </form>
        <div className="account">
          <span>{login}</span>
          <button onClick={signOut} disabled={logout === "pending"}>
            Sair
          </button>
          {logout === "error" && <p role="alert">Não foi possível sair.</p>}
        </div>
      </aside>
      <main
        className={
          page === "conversa"
            ? "conversation-page"
            : task || part || record
              ? ""
              : "wide"
        }
      >
        {task ? (
          <Thread
            key={task[1]}
            id={task[1]}
            login={login}
            onUnauthorized={onUnauthorized}
            onThreadsChanged={threads.retry}
            onTitle={setTaskTitle}
          />
        ) : part ? (
          <Part
            key={hash}
            slug={decodeSegment(part[1])}
            repository={decodeSegment(part[2])}
            onUnauthorized={onUnauthorized}
          />
        ) : record ? (
          <RecordPage
            key={hash}
            repository={`${decodeSegment(record[1])}/${decodeSegment(record[2])}`}
            issue={Number(record[3])}
            onUnauthorized={onUnauthorized}
          />
        ) : search ? (
          <Search
            key={hash}
            query={decodeSegment(search[1])}
            onUnauthorized={onUnauthorized}
          />
        ) : page === "meus-fios" ? (
          <>
            <h1>Os meus fios</h1>
            <MyThreads {...threads} />
          </>
        ) : page === "tarefas" ? (
          <Tasks onUnauthorized={onUnauthorized} />
        ) : page === "assuntos" ? (
          <Subjects onUnauthorized={onUnauthorized} />
        ) : page === "fichas" ? (
          <Records onUnauthorized={onUnauthorized} />
        ) : page === "conversa" ? (
          <Conversation onUnauthorized={onUnauthorized} />
        ) : (
          <Home onUnauthorized={onUnauthorized} />
        )}
      </main>
      <aside className="my-threads" aria-label="Os meus fios">
        <h2>Os meus fios</h2>
        <MyThreads {...threads} />
      </aside>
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
        <p role="status">Carregando…</p>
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
