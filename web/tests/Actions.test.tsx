import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { expect, test, vi } from "vitest";
import App from "../src/App";
import type { Task, TaskDetail } from "../src/api";

const task: TaskDetail = {
  id: "page1",
  title: "Criar relatório",
  repository: "time/projeto",
  channel: "page",
  issue: null,
  requester: "ana",
  created_at: "2026-11-16T12:00:00Z",
  closed_at: null,
  closed_reason: null,
  pr_number: 15,
  stage: "working",
  unseen: false,
  can_act: true,
  following: false,
  events: [],
  plans: [],
};
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function mockApi(
  read: () => unknown,
  write?: (url: string, init: RequestInit) => Promise<Response> | Response,
) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/me/threads") return response([]);
    if (url === "/api/tasks/page1/seen") return response({ ok: true });
    if (init?.method === "POST" && write) return write(url, init);
    if (url === "/api/me") return response({ login: "ana" });
    if (url === "/api/repositories")
      return response(["time/projeto", "time/outro"]);
    if (url === "/api/tasks" || url === "/api/tasks/page1")
      return response(await read());
    throw new Error(`Requisição inesperada: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

test("Pedido: exige repositório, preserva texto na falha e mostra o pedido enviado na fila", async () => {
  window.history.replaceState(null, "", "/app/#/tarefas");
  let tasks: Task[] = [task];
  let finish!: (value: Response) => void;
  const fetch = mockApi(
    () => tasks,
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  render(<App />);
  const body = await screen.findByRole("textbox", { name: "Pedido" });
  const send = screen.getByRole("button", { name: "Enviar" });
  await screen.findByRole("option", { name: "time/projeto" });
  expect(send).toBeDisabled();
  fireEvent.change(body, { target: { value: "Preparar resumo" } });
  expect(send).toBeDisabled();
  fireEvent.change(screen.getByRole("combobox", { name: "Repositório" }), {
    target: { value: "time/projeto" },
  });
  expect(send).toBeEnabled();
  fireEvent.change(body, { target: { value: " " } });
  expect(send).toBeDisabled();
  fireEvent.change(body, {
    target: { value: "Preparar resumo\nCom detalhes" },
  });
  expect(fireEvent.keyDown(body, { key: "Enter", shiftKey: true })).toBe(true);
  expect(
    fetch.mock.calls.filter(([, init]) => init?.method === "POST"),
  ).toHaveLength(0);
  fireEvent.keyDown(body, { key: "Enter" });
  expect(screen.getByRole("button", { name: "Enviando…" })).toBeDisabled();
  expect(fetch).toHaveBeenCalledWith("/api/requests", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      repository: "time/projeto",
      body: "Preparar resumo\nCom detalhes",
    }),
  });
  await act(async () => finish(response({}, 500)));
  expect(screen.getByText("Não foi possível enviar.")).toBeInTheDocument();
  expect(body).toHaveValue("Preparar resumo\nCom detalhes");
  fireEvent.click(screen.getByRole("button", { name: "Tentar de novo" }));
  tasks = [
    ...tasks,
    {
      ...task,
      id: null,
      title: "Preparar resumo",
      stage: "queued",
      pr_number: null,
    },
  ];
  await act(async () => finish(response({ ok: true }, 201)));
  await waitFor(() => expect(body).toHaveValue(""));
  for (const container of [
    screen.getByRole("table"),
    screen.getByRole("list", { name: "Tarefas" }),
  ]) {
    const view = within(container);
    expect(await view.findByText("na fila")).toBeInTheDocument();
    expect(view.getByText("Preparar resumo").closest("a")).toBeNull();
    expect(
      view.queryByRole("link", { name: "Preparar resumo" }),
    ).not.toBeInTheDocument();
    expect(view.getByRole("link", { name: "PR #15" })).toHaveAttribute(
      "href",
      "https://github.com/time/projeto/pull/15",
    );
    expect(container).toHaveTextContent("página");
    expect(container).not.toHaveTextContent(/issue|#null/);
  }
  expect(
    fetch.mock.calls.filter(([, init]) => init?.method === "POST"),
  ).toHaveLength(2);
});

test("Fio: envia mensagem com can_act e mantém tarefa de issue somente para leitura", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  let detail = { ...task };
  let status = 500;
  const fetch = mockApi(
    () => detail,
    (_url, init) => {
      if (status === 200)
        detail = {
          ...detail,
          events: [
            {
              kind: "page_message",
              author: "ana",
              title: "",
              body: JSON.parse(init.body as string).body,
              created_at: task.created_at,
              plan_approval: false,
            },
          ],
        };
      return response({ ok: status === 200 }, status);
    },
  );
  const view = render(<App />);
  const body = await screen.findByRole("textbox", { name: "Mensagem" });
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  expect(screen.getByText("página")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "PR #15" })).toHaveAttribute(
    "href",
    "https://github.com/time/projeto/pull/15",
  );
  expect(screen.queryByRole("link", { name: /Issue/ })).not.toBeInTheDocument();
  fireEvent.change(body, { target: { value: "Inclua os totais" } });
  fireEvent.click(screen.getByRole("button", { name: "Enviar" }));
  expect(
    await screen.findByText("Não foi possível enviar."),
  ).toBeInTheDocument();
  expect(body).toHaveValue("Inclua os totais");
  status = 200;
  fireEvent.click(screen.getByRole("button", { name: "Tentar de novo" }));
  expect(
    await screen.findByText("Inclua os totais", {
      selector: ".message-body p",
    }),
  ).toBeInTheDocument();
  expect(body).toHaveValue("");
  expect(fetch).toHaveBeenCalledWith("/api/tasks/page1/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ body: "Inclua os totais" }),
  });
  view.unmount();
  detail = {
    ...task,
    channel: "github",
    issue: 12,
    can_act: false,
    stage: "plan_pending",
    plans: [
      {
        revision: 1,
        plan: "Plano pendente",
        approval_state: null,
        approver: null,
      },
    ],
  };
  render(<App />);
  expect(
    await screen.findByText(
      /Esta tarefa nasceu numa issue. Responda no GitHub./,
    ),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Abrir issue" })).toHaveAttribute(
    "href",
    "https://github.com/time/projeto/issues/12",
  );
  expect(
    screen.queryByRole("textbox", { name: "Mensagem" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Aprovar" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Encerrar tarefa" }),
  ).not.toBeInTheDocument();
});

test("Aprovar: somente a revisão mais recente à espera pode ser aprovada", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  let detail: TaskDetail = {
    ...task,
    stage: "plan_pending",
    plans: [
      {
        revision: 1,
        plan: "Primeira versão",
        approval_state: null,
        approver: null,
      },
      {
        revision: 2,
        plan: "Segunda versão",
        approval_state: "accepted",
        approver: "bruno",
      },
      {
        revision: 3,
        plan: "Terceira versão",
        approval_state: null,
        approver: null,
      },
    ],
    events: [
      {
        kind: "agent_comment",
        author: "agente",
        title: "",
        body: "Plano — revisão 3",
        created_at: task.created_at,
        plan_approval: false,
      },
    ],
  };
  let status = 502;
  const fetch = mockApi(
    () => detail,
    () => {
      if (status === 200)
        detail = {
          ...detail,
          stage: "working",
          plans: detail.plans.map((plan) =>
            plan.revision === 3
              ? { ...plan, approval_state: "accepted", approver: "ana" }
              : plan,
          ),
        };
      return response({}, status);
    },
  );
  const view = render(<App />);
  const approve = await screen.findByRole("button", { name: "Aprovar" });
  expect(
    within(
      screen.getByRole("region", { name: "Plano — revisão 1" }),
    ).queryByRole("button"),
  ).not.toBeInTheDocument();
  expect(
    within(
      screen.getByRole("region", { name: "Plano — revisão 2" }),
    ).queryByRole("button"),
  ).not.toBeInTheDocument();
  expect(
    within(screen.getByRole("region", { name: "Plano — revisão 3" })).getByRole(
      "button",
    ),
  ).toBe(approve);
  fireEvent.click(approve);
  expect(
    await screen.findByText("Não foi possível aprovar o plano."),
  ).toBeInTheDocument();
  expect(approve).toBeEnabled();
  status = 200;
  fireEvent.click(approve);
  expect(await screen.findByText("aprovado por ana")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Aprovar" }),
  ).not.toBeInTheDocument();
  expect(
    fetch.mock.calls.filter(
      ([url, init]) => init?.method === "POST" && url !== "/api/tasks/page1/seen",
    ),
  ).toEqual([
    [
      "/api/tasks/page1/plans/3/approve",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      },
    ],
    [
      "/api/tasks/page1/plans/3/approve",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      },
    ],
  ]);
  view.unmount();
  detail = {
    ...task,
    plans: [
      {
        revision: 4,
        plan: "Plano sem aprovação prévia",
        approval_state: null,
        approver: null,
      },
    ],
  };
  render(<App />);
  await screen.findByText("Plano sem aprovação prévia");
  expect(
    screen.queryByRole("button", { name: "Aprovar" }),
  ).not.toBeInTheDocument();
});

test("Encerrar: cancelar não envia e confirmar encerra sem remover o link do PR", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  let detail = { ...task };
  const fetch = mockApi(
    () => detail,
    () => {
      detail = {
        ...detail,
        stage: "closed",
        closed_at: "2026-11-17T12:00:00Z",
        closed_reason: "closed",
        can_act: false,
      };
      return response({ ok: true });
    },
  );
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "Encerrar tarefa" }),
  );
  expect(
    screen.getByText(/O PR, se existir, continua aberto no GitHub\./),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Cancelar" }));
  expect(
    fetch.mock.calls.filter(
      ([url, init]) => init?.method === "POST" && url !== "/api/tasks/page1/seen",
    ),
  ).toHaveLength(0);
  expect(
    screen.queryByRole("region", { name: "Confirmar encerramento" }),
  ).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Encerrar tarefa" }));
  fireEvent.click(
    screen.getByRole("button", { name: "Confirmar encerramento" }),
  );
  expect(await screen.findByText("encerrada sem merge")).toBeInTheDocument();
  expect(
    fetch.mock.calls.filter(
      ([url, init]) => init?.method === "POST" && url !== "/api/tasks/page1/seen",
    ),
  ).toEqual([
    [
      "/api/tasks/page1/close",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      },
    ],
  ]);
  expect(
    screen.queryByRole("textbox", { name: "Mensagem" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Encerrar tarefa" }),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "PR #15" })).toBeInTheDocument();
});

test("Releitura: consulta após 15 segundos visíveis e preserva o rascunho", async () => {
  window.history.replaceState(null, "", "/app/#/tarefas");
  const visibility = vi
    .spyOn(document, "visibilityState", "get")
    .mockReturnValue("visible");
  let delayRead = false;
  let finishRead!: (value: Task[]) => void;
  const fetch = mockApi(() =>
    delayRead
      ? new Promise<Task[]>((resolve) => {
          finishRead = resolve;
        })
      : [task],
  );
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const body = screen.getByRole("textbox", { name: "Pedido" });
    fireEvent.change(body, { target: { value: "Ainda escrevendo" } });
    const reads = () =>
      fetch.mock.calls.filter(([url]) => url === "/api/tasks").length;
    expect(reads()).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(14_999);
    });
    expect(reads()).toBe(1);
    delayRead = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(reads()).toBe(2);
    expect(screen.getByRole("textbox", { name: "Pedido" })).toBe(body);
    expect(body).toHaveValue("Ainda escrevendo");
    await act(async () =>
      finishRead([{ ...task, title: "Relatório atualizado" }]),
    );
    expect(screen.getAllByText("Relatório atualizado")).toHaveLength(2);
    expect(screen.getByRole("textbox", { name: "Pedido" })).toBe(body);
    expect(body).toHaveValue("Ainda escrevendo");
    delayRead = false;
    visibility.mockReturnValue("hidden");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(2);
    visibility.mockReturnValue("visible");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(3);
    expect(body).toHaveValue("Ainda escrevendo");
    view.unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(3);
  } finally {
    vi.useRealTimers();
    visibility.mockRestore();
  }
});
