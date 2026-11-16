import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { expect, test, vi } from "vitest";
import App from "../src/App";
import type { Task, TaskDetail } from "../src/api";

const task: Task = {
  id: "t1",
  title: "Corrigir entrada",
  repository: "time/projeto",
  issue: 12,
  requester: "ana",
  created_at: "2026-11-01T12:00:00Z",
  closed_at: null,
  closed_reason: null,
  pr_number: 15,
  stage: "working",
};
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function mockApi(data: unknown) {
  const fetch = vi.fn(async (url: string) => {
    if (url === "/api/me") return response({ login: "ana" });
    if (url === "/api/tasks" || url === "/api/tasks/t1") return response(data);
    throw new Error(`Leitura inesperada: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

test("Entrada: 401 mostra apenas o acesso pelo GitHub", async () => {
  const fetch = vi.fn(async (_url: string) => response({}, 401));
  vi.stubGlobal("fetch", fetch);
  render(<App />);
  expect(
    await screen.findByRole("link", { name: "Entrar com o GitHub" }),
  ).toHaveAttribute("href", "/auth/login");
  expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe("/api/me");
});

test("Lista: conta as abas, traduz os cinco estados e prioriza o plano pendente", async () => {
  mockApi([
    {
      ...task,
      id: "pr",
      title: "PR recente",
      stage: "pr_open",
      created_at: "2026-11-10T12:00:00Z",
    },
    task,
    { ...task, id: "closed", title: "Encerrada", stage: "closed" },
    { ...task, id: "merged", title: "Integrada", stage: "merged" },
    {
      ...task,
      id: "plan",
      title: "Plano antigo",
      stage: "plan_pending",
      created_at: "2026-10-01T12:00:00Z",
    },
  ]);
  render(<App />);
  expect(await screen.findByRole("tab", { name: "Abertas 3" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  const completed = screen.getByRole("tab", { name: "Concluídas 2" });
  const table = within(screen.getByRole("table"));
  expect(table.getByText("plano à espera de aprovação")).toBeInTheDocument();
  expect(table.getByText("PR aberto")).toBeInTheDocument();
  expect(table.getByText("em andamento")).toBeInTheDocument();
  expect(table.getAllByRole("row")[1]).toHaveTextContent("Plano antigo");
  expect(table.getAllByRole("row")[2]).toHaveTextContent("PR recente");
  expect(
    within(screen.getByRole("list", { name: "Tarefas" })).getAllByRole(
      "listitem",
    )[0],
  ).toHaveTextContent("Plano antigo");
  fireEvent.click(table.getByRole("button", { name: "Tarefa" }));
  expect(table.getAllByRole("row")[1]).toHaveTextContent("Plano antigo");
  expect(table.getAllByRole("row")[2]).toHaveTextContent("Corrigir entrada");
  fireEvent.click(completed);
  expect(table.getByText("entrou no código")).toBeInTheDocument();
  expect(table.getByText("encerrada sem merge")).toBeInTheDocument();
  expect(table.queryByText("Plano antigo")).not.toBeInTheDocument();
  expect(table.getAllByRole("row")).toHaveLength(3);
});

test("Fio: alinha autores, substitui planos, resume aprovação e mantém HTML como texto", async () => {
  window.history.replaceState(null, "", "/app/#/t/t1");
  const event = {
    kind: "comment",
    author: "robot",
    title: "",
    body: "",
    created_at: task.created_at,
  };
  const detail: TaskDetail = {
    ...task,
    events: [
      { ...event, author: "ANA", body: "Pedido da pessoa" },
      { ...event, body: "Plano — revisão 1\n\nTexto duplicado do comentário" },
      { ...event, body: "Resposta do agente" },
      { ...event, author: "ana", body: "/aprovar" },
      { ...event, kind: "pr_comment", author: "bruno", body: "/aprovar" },
      { ...event, body: "Plano — revisão 1\n\nPublicação repetida" },
      { ...event, body: "/aprovar depois da revisão" },
      { ...event, body: "Uma citação: Plano — revisão 1" },
      { ...event, body: '<script>alert("evento")</script>' },
    ],
    plans: [
      {
        revision: 1,
        plan: '**Texto do plano**\n\n<script>alert("plano")</script>',
        approval_state: "accepted",
        approver: "ana",
      },
      {
        revision: 2,
        plan: "Revisão sem comentário",
        approval_state: null,
        approver: null,
      },
    ],
  };
  mockApi(detail);
  const { container } = render(<App />);
  const own = (await screen.findByText("Pedido da pessoa")).closest("article");
  const other = screen.getByText("Resposta do agente").closest("article");
  expect(own).toHaveClass("own");
  expect(other).not.toHaveClass("own");
  expect(other).toHaveTextContent("robot");
  const plan = screen.getByRole("region", { name: "Plano — revisão 1" });
  expect(within(plan).getByText("aprovado por ana")).toBeInTheDocument();
  expect(within(plan).getByText("Texto do plano").tagName).toBe("STRONG");
  expect(screen.getAllByText("Texto do plano")).toHaveLength(1);
  expect(
    screen.queryByText(/Texto duplicado do comentário|Publicação repetida/),
  ).not.toBeInTheDocument();
  expect(
    own!.compareDocumentPosition(plan) & Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
  expect(
    plan.compareDocumentPosition(other!) & Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
  expect(screen.getByText("plano aprovado por ana").closest("p")).toHaveClass(
    "event",
  );
  expect(
    screen.getByText("plano aprovado por bruno").closest("article"),
  ).toBeNull();
  expect(
    screen.queryByText("/aprovar", { exact: true }),
  ).not.toBeInTheDocument();
  expect(
    screen.getByText("/aprovar depois da revisão").closest("article"),
  ).not.toBeNull();
  expect(
    screen.getByText("Uma citação: Plano — revisão 1").closest("article"),
  ).not.toBeNull();
  expect(
    screen.getByText('<script>alert("evento")</script>'),
  ).toBeInTheDocument();
  expect(
    screen.getByText('<script>alert("plano")</script>'),
  ).toBeInTheDocument();
  expect(container.querySelector("script")).toBeNull();
  expect(screen.getAllByRole("region")).toHaveLength(2);
  expect(
    screen.getByRole("region", { name: "Plano — revisão 2" }),
  ).not.toHaveTextContent("aprovado por");
});

test("Falha de leitura: o botão repete a consulta de tarefas", async () => {
  const fetch = mockApi([task]);
  fetch.mockImplementationOnce(async () => response({ login: "ana" }));
  fetch.mockImplementationOnce(async () => response({}, 500));
  render(<App />);
  expect(
    await screen.findByText("Não foi possível ler os dados."),
  ).toBeInTheDocument();
  expect(fetch.mock.calls.filter(([url]) => url === "/api/tasks")).toHaveLength(
    1,
  );
  fireEvent.click(screen.getByRole("button", { name: "Tentar de novo" }));
  await screen.findByRole("tab", { name: "Abertas 1" });
  await waitFor(() =>
    expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
  );
  expect(fetch.mock.calls.filter(([url]) => url === "/api/tasks")).toHaveLength(
    2,
  );
});
