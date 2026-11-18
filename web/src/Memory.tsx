import { useState, type ReactNode } from "react";
import {
  useRead,
  type Task,
  type LastRound,
  type SubjectItem,
  type SubjectPart,
  type SubjectVersion,
  type RecordLink,
  type RecordItem,
  type MemoryRecord,
  type SearchResult,
} from "./api";
import { date, partLink, ReadError, Repository, taskLink } from "./presentation";
import { Differences, sentences } from "./Differences";
import { PartAction, type MemoryAction } from "./PartAction";
import { PartRequest } from "./PartRequest";

type SessionProps = { onUnauthorized: () => void };
const repositoryPath = (repository: string) =>
  repository.split("/").map(encodeURIComponent).join("/");
const recordLink = (record: RecordLink) =>
  `#/f/${repositoryPath(record.repository)}/${record.issue}`;

function RecordLinks({ records }: { records: RecordLink[] }) {
  return (
    <ul className="memory-list">
      {records.map((record) => (
        <li key={`${record.repository}#${record.issue}`}>
          <a href={recordLink(record)}>
            {record.title}
            <small>
              <Repository name={record.repository} /> #{record.issue}
            </small>
          </a>
        </li>
      ))}
    </ul>
  );
}

function HomeBlock<T>({
  title,
  url,
  onUnauthorized,
  notFound,
  children,
}: SessionProps & {
  title: string;
  url: string;
  notFound?: ReactNode;
  children: (data: T) => ReactNode;
}) {
  const { reading, retry } = useRead<T>(url, onUnauthorized);
  const content =
    reading.status === "loading" ? (
      <p role="status">Carregando…</p>
    ) : reading.status === "error" ? (
      reading.code === 404 && notFound !== undefined ? (
        notFound
      ) : (
        <ReadError retry={retry} />
      )
    ) : (
      children(reading.data)
    );
  if (content === null) return null;
  return (
    <section className="home-block" aria-label={title}>
      <h2>{title}</h2>
      {content}
    </section>
  );
}

export function Home({ onUnauthorized }: SessionProps) {
  return (
    <>
      <h1>Início</h1>
      <HomeBlock<Task[]>
        title="Planos à espera de aprovação"
        url="/api/tasks"
        onUnauthorized={onUnauthorized}
      >
        {(tasks) => {
          const pending = tasks.filter((task) => task.stage === "plan_pending");
          return pending.length ? (
            <ul className="memory-list">
              {pending.map((task) => (
                <li key={task.id}>
                  <a href={taskLink(task)}>
                    {task.title}
                    <small>
                      <Repository name={task.repository} />{" "}
                      {task.channel === "page" ? "· página" : `#${task.issue}`}
                    </small>
                  </a>
                </li>
              ))}
            </ul>
          ) : null;
        }}
      </HomeBlock>
      <HomeBlock<LastRound>
        title="Última rodada do agente de notas"
        url="/api/memory/rounds/last"
        onUnauthorized={onUnauthorized}
        notFound={<p>Nenhuma rodada concluída ainda.</p>}
      >
        {(round) => (
          <>
            <p className="muted">
              <time dateTime={round.at}>{date(round.at)}</time> ·{" "}
              {round.records} fichas · {round.parts.length} partes
            </p>
            <ul className="memory-list">
              {round.parts.map((part) => (
                <li key={`${part.repository}/${part.slug}`}>
                  {part.title === null ? (
                    <div>
                      {part.slug}{" "}
                      <span className="version-status">removida</span>
                      <small>
                        <Repository name={part.repository} />
                      </small>
                    </div>
                  ) : (
                    <a href={partLink(part)}>
                      {part.title}{" "}
                      <span className="version-status">
                        {part.new ? "nova" : "alterada"}
                      </span>
                      <small>
                        <Repository name={part.repository} />
                      </small>
                    </a>
                  )}
                  {part.overwrote_person && (
                    <span className="version-status">
                      reescreveu uma correção de pessoa
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </>
        )}
      </HomeBlock>
      <HomeBlock<SubjectPart[]>
        title="Mapa do time"
        url="/api/memory/subjects/servicos"
        onUnauthorized={onUnauthorized}
        notFound={null}
      >
        {(parts) => (
          <ul className="memory-list">
            {parts.map((part) => (
              <li key={part.repository}>
                <a href={partLink(part)}>
                  <Repository name={part.repository} />
                  <p>{sentences(part.state)[0]}</p>
                </a>
              </li>
            ))}
          </ul>
        )}
      </HomeBlock>
      <HomeBlock<RecordItem[]>
        title="Últimas fichas"
        url="/api/memory/records"
        onUnauthorized={onUnauthorized}
      >
        {(records) => (
          <>
            {records.length ? (
              <RecordLinks records={records.slice(0, 4)} />
            ) : (
              <p className="muted">Nenhuma ficha.</p>
            )}
            <a className="text-link" href="#/fichas">
              Ver todas
            </a>
          </>
        )}
      </HomeBlock>
    </>
  );
}

function RepositoryFilter({
  repositories,
  value,
  onChange,
}: {
  repositories: string[];
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="repository-filter">
      Repositório{" "}
      <select value={value} onChange={(event) => onChange(event.target.value)}>
        <option value="">Todos os repositórios</option>
        {[...new Set(repositories)].sort().map((repository) => (
          <option key={repository} value={repository}>
            {repository}
          </option>
        ))}
      </select>
    </label>
  );
}

export function Subjects({ onUnauthorized }: SessionProps) {
  const { reading, retry } = useRead<SubjectItem[]>(
    "/api/memory/index",
    onUnauthorized,
  );
  const [repository, setRepository] = useState("");
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const groups = new Map<string, SubjectItem[]>();
  for (const part of reading.data) {
    const group = groups.get(part.slug) ?? [];
    group.push(part);
    groups.set(part.slug, group);
  }
  const newest = (parts: SubjectItem[]) =>
    Math.max(...parts.map((part) => Date.parse(part.written_at)));
  const subjects = [...groups.entries()]
    .filter(
      ([, parts]) =>
        !repository || parts.some((part) => part.repository === repository),
    )
    .sort((a, b) => newest(b[1]) - newest(a[1]));
  return (
    <>
      <h1>Assuntos</h1>
      <RepositoryFilter
        repositories={reading.data.map((part) => part.repository)}
        value={repository}
        onChange={setRepository}
      />
      <ul className="memory-list subjects" aria-label="Assuntos">
        {subjects.map(([slug, parts]) => (
          <li key={slug}>
            <h2 className="repository">{slug}</h2>
            {parts.map((part) => (
              <a key={part.repository} href={partLink(part)}>
                {part.title}
                <small>
                  <Repository name={part.repository} />
                </small>
              </a>
            ))}
          </li>
        ))}
      </ul>
      {!subjects.length && <p className="muted">Nenhum assunto.</p>}
    </>
  );
}

function Versions({
  url,
  onUnauthorized,
  onAction,
  actionsDisabled,
  removedOnly = false,
}: SessionProps & {
  url: string;
  onAction: (action: MemoryAction) => void;
  actionsDisabled: boolean;
  removedOnly?: boolean;
}) {
  const { reading, retry } = useRead<SubjectVersion[]>(
    `${url}/versions`,
    onUnauthorized,
  );
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error")
    return removedOnly && reading.code === 404 ? (
      <p>Parte não encontrada.</p>
    ) : (
      <ReadError retry={retry} />
    );
  const latest = reading.data[reading.data.length - 1];
  if (removedOnly && !latest.removed) return <p>Parte não encontrada.</p>;
  return (
    <>
      {removedOnly && (
        <section>
          <h1>
            Esta parte foi removida por {latest.author ?? "agente de notas"}
          </h1>
          <time dateTime={latest.written_at}>{date(latest.written_at)}</time>
          {latest.reason && <p>{latest.reason}</p>}
          <h2>Histórico</h2>
        </section>
      )}
      {reading.data
        .map((version, index) => ({ version, index }))
        .reverse()
        .map(({ version, index }) => (
          <details className="version" key={index}>
            <summary>
              <b>Versão {index + 1}</b>
              {version.removed && <span>removida</span>}
              <time dateTime={version.written_at}>
                {date(version.written_at)}
              </time>
              <span>{version.author ?? "agente de notas"}</span>
            </summary>
            {version.reason && <p>{version.reason}</p>}
            <Differences before={reading.data[index - 1]} after={version} />
            {index < reading.data.length - 1 && !version.removed && (
              <button
                className="button"
                disabled={actionsDisabled}
                onClick={() =>
                  onAction({
                    kind: "restore",
                    version: index + 1,
                    base: reading.data.length,
                  })
                }
              >
                {removedOnly ? "Restaurar" : "Restaurar esta versão"}
              </button>
            )}
          </details>
        ))}
    </>
  );
}

export function Part(
  props: SessionProps & { slug: string; repository: string },
) {
  const [action, setAction] = useState<MemoryAction | null>(null);
  const [revision, setRevision] = useState(0);
  const url = `/api/memory/subjects/${repositoryPath(props.repository)}/${encodeURIComponent(props.slug)}`;
  return (
    <>
      <a className="back" href="#/assuntos">
        ‹ Assuntos
      </a>
      {action && (
        <PartAction
          action={action}
          url={url}
          onUnauthorized={props.onUnauthorized}
          onClose={() => setAction(null)}
          onRefresh={() => setRevision((value) => value + 1)}
        />
      )}
      <PartView
        key={revision}
        {...props}
        url={url}
        onAction={setAction}
        actionsDisabled={action !== null}
      />
    </>
  );
}

function PartView({
  slug,
  repository,
  onUnauthorized,
  url,
  onAction,
  actionsDisabled,
}: SessionProps & {
  slug: string;
  repository: string;
  url: string;
  onAction: (action: MemoryAction) => void;
  actionsDisabled: boolean;
}) {
  const { reading, retry } = useRead<SubjectPart[]>(
    `/api/memory/subjects/${encodeURIComponent(slug)}`,
    onUnauthorized,
  );
  const [versionsOpen, setVersionsOpen] = useState(false);
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error" && reading.code !== 404)
    return <ReadError retry={retry} />;
  const parts = reading.status === "ready" ? reading.data : [];
  const part = parts.find((part) => part.repository === repository);
  if (!part)
    return (
      <Versions
        url={url}
        onUnauthorized={onUnauthorized}
        onAction={onAction}
        actionsDisabled={actionsDisabled}
        removedOnly
      />
    );
  return (
    <>
      <h1>{part.title}</h1>
      <p className="muted">{part.description}</p>
      <div className="part-actions">
        <button
          className="button"
          disabled={actionsDisabled}
          onClick={() => onAction({ kind: "edit", part, base: part.versions })}
        >
          Editar
        </button>
        <PartRequest url={url} onUnauthorized={onUnauthorized} />
        <button
          className="button"
          disabled={actionsDisabled}
          onClick={() => onAction({ kind: "remove", base: part.versions })}
        >
          Remover parte
        </button>
      </div>
      {parts.length > 1 && (
        <div
          className="filters part-tabs"
          role="tablist"
          aria-label="Repositório"
        >
          {parts.map((item) => (
            <a
              role="tab"
              aria-selected={item.repository === repository}
              key={item.repository}
              href={partLink(item)}
            >
              <Repository name={item.repository} />
            </a>
          ))}
        </div>
      )}
      <div className="state-text">
        {sentences(part.state).map((text, index) => (
          <p key={index}>{text}</p>
        ))}
      </div>
      {part.lessons.length > 0 && (
        <section className="memory-section">
          <h2>Lições</h2>
          <ul>
            {part.lessons.map((lesson) => (
              <li key={lesson.issue_url}>
                <p>{lesson.text}</p>
                <a href={lesson.issue_url}>
                  Issue da proposta · <time dateTime={lesson.date}>{date(lesson.date)}</time>
                </a>
              </li>
            ))}
          </ul>
        </section>
      )}
      <section className="memory-section">
        <h2>Sobre esta versão</h2>
        <dl className="metadata">
          <dt>Versão</dt>
          <dd>{part.versions}</dd>
          <dt>Gravada em</dt>
          <dd>
            <time dateTime={part.written_at}>{date(part.written_at)}</time>
          </dd>
          <dt>Evidências</dt>
          <dd className="evidence">{part.evidence}</dd>
        </dl>
      </section>
      <details
        className="versions"
        onToggle={(event) => setVersionsOpen(event.currentTarget.open)}
      >
        <summary>Versões ({part.versions})</summary>
        {versionsOpen && (
          <Versions
            url={url}
            onAction={onAction}
            actionsDisabled={actionsDisabled}
            onUnauthorized={onUnauthorized}
          />
        )}
      </details>
      <section className="memory-section">
        <h2>Fichas ligadas</h2>
        {part.records.length ? (
          <RecordLinks records={part.records} />
        ) : (
          <p className="muted">Nenhuma ficha ligada.</p>
        )}
      </section>
    </>
  );
}

export function Records({ onUnauthorized }: SessionProps) {
  const { reading, retry } = useRead<RecordItem[]>(
    "/api/memory/records",
    onUnauthorized,
  );
  const [repository, setRepository] = useState("");
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const records = reading.data.filter(
    (record) => !repository || record.repository === repository,
  );
  return (
    <>
      <h1>Fichas</h1>
      <RepositoryFilter
        repositories={reading.data.map((record) => record.repository)}
        value={repository}
        onChange={setRepository}
      />
      <table className="records-table">
        <thead>
          <tr>
            {["Tarefa", "Repositório", "Issue", "PR", "Entrou em"].map(
              (label) => (
                <th key={label}>{label}</th>
              ),
            )}
          </tr>
        </thead>
        <tbody>
          {records.map((record) => (
            <tr key={`${record.repository}#${record.issue}`}>
              <td>
                <a className="text-link" href={recordLink(record)}>
                  {record.title}
                </a>
              </td>
              <td>
                <Repository name={record.repository} />
              </td>
              <td>
                <a
                  href={`https://github.com/${record.repository}/issues/${record.issue}`}
                >
                  #{record.issue}
                </a>
              </td>
              <td>
                {record.pr_number === null ? (
                  "—"
                ) : (
                  <a
                    href={`https://github.com/${record.repository}/pull/${record.pr_number}`}
                  >
                    #{record.pr_number}
                  </a>
                )}
              </td>
              <td>
                <time dateTime={record.closed_at}>
                  {date(record.closed_at)}
                </time>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="records-mobile">
        <RecordLinks records={records} />
      </div>
      {!records.length && <p className="muted">Nenhuma ficha.</p>}
    </>
  );
}

export function RecordPage({
  repository,
  issue,
  onUnauthorized,
}: SessionProps & { repository: string; issue: number }) {
  const { reading, retry } = useRead<MemoryRecord>(
    `/api/memory/records/${repositoryPath(repository)}/${issue}`,
    onUnauthorized,
  );
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const record = reading.data;
  const github = `https://github.com/${record.repository}`;
  return (
    <>
      <a className="back" href="#/fichas">
        ‹ Fichas
      </a>
      <h1>{record.title}</h1>
      <p className="muted">Esta ficha é histórico e fica só para leitura.</p>
      <p className="record-links">
        <Repository name={record.repository} /> ·{" "}
        <a href={`${github}/issues/${record.issue}`}>Issue #{record.issue}</a>
        {record.pr_number !== null && (
          <>
            {" "}
            ·{" "}
            <a href={`${github}/pull/${record.pr_number}`}>
              PR #{record.pr_number}
            </a>
          </>
        )}
      </p>
      {[
        ["Pedido", record.request],
        ["Causa", record.cause],
        ["Mudança", record.change],
        ["Revisão", record.review],
      ].map(
        ([title, text]) =>
          text && (
            <section className="memory-section" key={title}>
              <h2>{title}</h2>
              <p className="record-text">{text}</p>
            </section>
          ),
      )}
      <section className="memory-section">
        <h2>Arquivos</h2>
        <ul>
          {record.files.map((file) => (
            <li key={file}>
              <code>{file}</code>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}

export function Search({
  query,
  onUnauthorized,
}: SessionProps & { query: string }) {
  const text = query.trim();
  return (
    <>
      <h1>{text.length < 2 ? "Busca" : `Busca: ${text}`}</h1>
      {text.length < 2 ? (
        <p>Digite pelo menos 2 caracteres para buscar.</p>
      ) : (
        <SearchResults query={text} onUnauthorized={onUnauthorized} />
      )}
    </>
  );
}

function SearchResults({
  query,
  onUnauthorized,
}: SessionProps & { query: string }) {
  const { reading, retry } = useRead<SearchResult>(
    `/api/search?q=${encodeURIComponent(query)}`,
    onUnauthorized,
  );
  if (reading.status === "loading") return <p role="status">Carregando…</p>;
  if (reading.status === "error") return <ReadError retry={retry} />;
  const { tasks, parts, records } = reading.data;
  if (!tasks.length && !parts.length && !records.length)
    return <p>Nada encontrado</p>;
  return (
    <>
      <section className="memory-section" aria-label="Tarefas">
        <h2>Tarefas</h2>
        <ul className="memory-list">
          {tasks.map((task) => (
            <li key={task.id}>
              <a href={taskLink(task)}>
                {task.title}
                <small>
                  <Repository name={task.repository} />
                </small>
              </a>
            </li>
          ))}
        </ul>
      </section>
      <section className="memory-section" aria-label="Partes">
        <h2>Partes</h2>
        <ul className="memory-list">
          {parts.map((part) => (
            <li key={`${part.repository}/${part.slug}`}>
              <a href={partLink(part)}>
                {part.title}
                <small>
                  <Repository name={part.repository} /> · {part.slug}
                </small>
              </a>
            </li>
          ))}
        </ul>
      </section>
      <section className="memory-section" aria-label="Fichas">
        <h2>Fichas</h2>
        <RecordLinks records={records} />
      </section>
    </>
  );
}
