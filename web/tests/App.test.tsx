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
  channel: "github",
  requester: "ana",
  created_at: new Date(2026, 10, 16, 20, 17).toISOString(),
  closed_at: null,
  closed_reason: null,
  pr_number: 15,
  stage: "working",
  unseen: false,
};
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function mockApi(data: unknown) {
  const fetch = vi.fn(async (url: string) => {
    if (url === "/api/me/threads") return response([]);
    if (url === "/api/tasks/t1/seen") return response({ ok: true });
    if (url === "/api/me") return response({ login: "ana" });
    if (url === "/api/repositories") return response(["time/projeto"]);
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
  window.history.replaceState(null, "", "/app/#/tarefas");
  mockApi([
    {
      ...task,
      id: "pr",
      title: "PR recente",
      stage: "pr_open",
      created_at: "2026-11-20T12:00:00Z",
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
  const mobile = within(screen.getByRole("list", { name: "Tarefas" }));
  expect(table.getAllByTitle("time/projeto")).toHaveLength(6);
  expect(mobile.getAllByTitle("time/projeto")).toHaveLength(3);
  for (const repository of [
    ...table.getAllByTitle("time/projeto"),
    ...mobile.getAllByTitle("time/projeto"),
  ]) {
    expect(repository).toHaveTextContent(/^projeto$/);
  }
  expect(table.getByText("16 nov, 20:17")).toBeInTheDocument();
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

test("Lista: mostra a espera por resposta com a prioridade do plano pendente", async () => {
  window.history.replaceState(null, "", "/app/#/tarefas");
  const openTask = { ...task, pr_number: null };
  mockApi([
    {
      ...openTask,
      id: "working",
      title: "Em andamento",
      created_at: "2026-11-23T12:00:00Z",
    },
    {
      ...openTask,
      id: "older",
      title: "Pergunta antiga",
      stage: "awaiting_reply",
      created_at: "2026-11-20T12:00:00Z",
    },
    {
      ...openTask,
      id: "plan",
      title: "Plano pendente",
      stage: "plan_pending",
      created_at: "2026-11-21T12:00:00Z",
    },
    {
      ...openTask,
      id: "newer",
      title: "Pergunta recente",
      stage: "awaiting_reply",
      created_at: "2026-11-22T12:00:00Z",
    },
  ]);
  render(<App />);

  const table = within(await screen.findByRole("table"));
  const rows = table.getAllByRole("row").slice(1);
  const titles = rows.map((row) =>
    within(row).getByRole("link").textContent?.trim(),
  );
  expect(titles).toEqual([
    "Pergunta recente",
    "Plano pendente",
    "Pergunta antiga",
    "Em andamento",
  ]);
  expect(table.getAllByText("aguardando resposta")).toHaveLength(2);
});

test("Fio: alinha autores, substitui planos, resume aprovação e mantém HTML como texto", async () => {
  window.history.replaceState(null, "", "/app/#/t/t1");
  const event = {
    plan_approval: false,
    kind: "comment",
    author: "robot",
    title: "",
    body: "",
    created_at: task.created_at,
  };
  const detail: TaskDetail = {
    ...task,
    id: "t1",
    can_act: false,
    following: false,
    events: [
      {
        ...event,
        kind: "issue",
        author: "ana",
        body:
          "# Documento de origem\n\n" + "Uma linha do pedido.\n\n".repeat(20),
      },
      { ...event, author: "ANA", body: "Pedido da pessoa" },
      { ...event, body: "Plano — revisão 1\n\nTexto duplicado do comentário" },
      { ...event, body: "Resposta do agente\n\n<!-- superagent-effect: x -->" },
      { ...event, author: "ana", body: "/APROVAR", plan_approval: true },
      { ...event, author: "visitante", body: "/aprovar" },
      {
        ...event,
        kind: "pr_comment",
        author: "bruno",
        body: "/aprovar",
        plan_approval: true,
      },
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
        approval_state: "inflight",
        approver: "bruno",
      },
    ],
  };
  mockApi(detail);
  const { container } = render(<App />);
  const own = (await screen.findByText("Pedido da pessoa")).closest("article");
  const other = screen.getByText("Resposta do agente").closest("article");
  const request = screen.getByRole("region", { name: "Pedido" });
  expect(within(request).getByText("Documento de origem")).toBeInTheDocument();
  expect(request.closest(".own")).toBeNull();
  const expand = within(request).getByRole("button", { name: "Mostrar tudo" });
  expect(expand).toHaveAttribute("aria-expanded", "false");
  expect(request.querySelector(".request-body")).not.toHaveClass("expanded");
  fireEvent.click(expand);
  expect(
    within(request).getByRole("button", { name: "Mostrar menos" }),
  ).toHaveAttribute("aria-expanded", "true");
  expect(request.querySelector(".request-body")).toHaveClass("expanded");
  expect(screen.getByTitle("time/projeto")).toHaveTextContent(/^projeto$/);
  expect(screen.queryByText(/superagent-effect/)).not.toBeInTheDocument();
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
    screen.getByText("/aprovar", { exact: true }).closest("article"),
  ).toHaveTextContent("visitante");
  expect(
    screen.queryByText("plano aprovado por visitante"),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByText("/APROVAR", { exact: true }),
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
  expect(
    screen.getAllByRole("region", { name: /^Plano — revisão/ }),
  ).toHaveLength(2);
  expect(
    screen.getByRole("region", { name: "Plano — revisão 2" }),
  ).not.toHaveTextContent("aprovado por");
});

test("Falha de leitura: o botão repete a consulta de tarefas", async () => {
  window.history.replaceState(null, "", "/app/#/tarefas");
  const fetch = mockApi([task]);
  const original = fetch.getMockImplementation()!;
  let failed = false;
  fetch.mockImplementation(async (url) => {
    if (url === "/api/tasks" && !failed) {
      failed = true;
      return response({}, 500);
    }
    return original(url);
  });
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
