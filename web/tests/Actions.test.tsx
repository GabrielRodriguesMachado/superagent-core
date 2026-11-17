import {
  act,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { expect, test, vi } from "vitest";
import App from "../src/App";
import type { TaskDetail } from "../src/api";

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

const optionTask: TaskDetail = {
  ...task,
  stage: "plan_pending",
  plans: [
    {
      revision: 1,
      plan: "Qual caminho?\n\n```opcoes\nSim\nNão\n/aprovar\n```",
      approval_state: null,
      approver: null,
    },
  ],
  events: [
    {
      kind: "page_message",
      author: "bia",
      title: "",
      body: "Escolha um caminho",
      created_at: task.created_at,
      plan_approval: false,
    },
    {
      kind: "agent_comment",
      author: "robot",
      title: "",
      body: "Plano — revisão 1",
      created_at: task.created_at,
      plan_approval: false,
    },
  ],
};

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

test("Fio: mostra cards lidos no pedido e nas mensagens de pessoa da página", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  const card = {
    identifier: "BREN-31",
    url: "https://linear.app/time/issue/BREN-31",
    read: true as const,
    title: "Criar relatório do time",
    state: "Em andamento",
  };
  const event = {
    kind: "page_message",
    author: "ana",
    title: "",
    body: "Confira o card",
    created_at: task.created_at,
    plan_approval: false,
    cards: [card],
  };
  mockApi(() => ({
    ...task,
    events: [
      { ...event, kind: "page_request", body: "Pedido inicial" },
      event,
      { ...event, author: "bia", body: "Mensagem de outra pessoa" },
      { ...event, kind: "agent_comment", author: "robot", body: "Resposta do agente" },
    ],
  }));
  render(<App />);
  const request = await screen.findByRole("region", { name: "Pedido" });
  for (const container of [
    request,
    screen.getByText("Confira o card").closest("article")!,
    screen.getByText("Mensagem de outra pessoa").closest("article")!,
  ]) {
    const link = within(container).getByRole("link", { name: /BREN-31/ });
    expect(link).toHaveAttribute("href", "https://linear.app/time/issue/BREN-31");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(link).getByText("Criar relatório do time")).toBeInTheDocument();
    expect(within(link).getByText("Em andamento")).toBeInTheDocument();
  }
  expect(request.querySelector(".request-body .conversation-task")).toBeNull();
  expect(screen.getByText("Resposta do agente").closest("article")!
    .querySelector(".conversation-task")).toBeNull();
});

test("Fio: mostra três opções e retira o bloco apenas do texto exibido", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  mockApi(() => optionTask);
  render(<App />);
  const plan = await screen.findByRole("region", { name: "Plano — revisão 1" });
  expect(within(plan).getByText("Qual caminho?")).toBeInTheDocument();
  expect(plan.querySelector(".markdown")).toHaveTextContent("Qual caminho?");
  expect(plan.querySelector(".markdown")).not.toHaveTextContent(
    /opcoes|Sim|Não/,
  );
  expect(plan.querySelector("code")).toBeNull();
  const options = within(plan)
    .getAllByRole("button")
    .filter((button) => button.textContent !== "Aprovar");
  expect(options.map((button) => button.textContent)).toEqual([
    "Sim",
    "Não",
    "/aprovar",
  ]);
  for (const option of options) expect(option).toBeEnabled();
});

test("Fio: clicar em /aprovar envia somente uma mensagem com o texto da opção", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  let detail = optionTask;
  const fetch = mockApi(
    () => detail,
    (_url, init) => {
      detail = {
        ...detail,
        events: [
          ...detail.events,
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
      return response({ ok: true });
    },
  );
  render(<App />);
  const option = await screen.findByRole("button", {
    name: "/aprovar",
  });
  const draft = screen.getByRole("textbox", { name: "Mensagem" });
  fireEvent.change(draft, { target: { value: "Meu rascunho" } });
  fireEvent.click(option);
  expect(
    await screen.findByText("/aprovar", { selector: ".message-body p" }),
  ).toBeInTheDocument();
  expect(
    fetch.mock.calls.filter(
      ([url, init]) => init?.method === "POST" && !url.endsWith("/seen"),
    ),
  ).toEqual([
    [
      "/api/tasks/page1/messages",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body: "/aprovar" }),
      },
    ],
  ]);
  expect(option).toBeDisabled();
  expect(draft).toHaveValue("Meu rascunho");
  expect(screen.queryByText(/aprovado por/)).not.toBeInTheDocument();
});

test.each(["revisão antiga", "sem can_act", "mensagem posterior"])(
  "Fio: desabilita as opções com %s",
  async (condition) => {
    window.history.replaceState(null, "", "/app/#/t/page1");
    let detail = optionTask;
    mockApi(() => detail);
    const view = render(<App />);
    expect(
      await screen.findByRole("button", { name: "Sim" }),
    ).toBeEnabled();
    view.unmount();
    detail = {
      ...optionTask,
      can_act: condition !== "sem can_act",
      plans:
        condition === "revisão antiga"
          ? [
              ...optionTask.plans,
              { ...optionTask.plans[0], revision: 2, plan: "Plano novo" },
            ]
          : optionTask.plans,
      events:
        condition === "mensagem posterior"
          ? [
              ...optionTask.events,
              { ...optionTask.events[0], body: "Já escolhi" },
            ]
          : optionTask.events,
    };
    render(<App />);
    for (const name of ["Sim", "Não", "/aprovar"]) {
      expect(
        await screen.findByRole("button", { name }),
      ).toBeDisabled();
    }
  },
);

test("Fio: mantém bloco de uma linha como código e mostra HTML como texto na opção", async () => {
  window.history.replaceState(null, "", "/app/#/t/page1");
  mockApi(() => ({
    ...optionTask,
    plans: [
      { ...optionTask.plans[0], plan: "```opcoes\nSozinha\n```" },
      {
        ...optionTask.plans[0],
        revision: 2,
        plan: "```opcoes\n<b>**Outro**</b>\nSim\n```",
      },
    ],
  }));
  render(<App />);
  const invalid = await screen.findByRole("region", {
    name: "Plano — revisão 1",
  });
  expect(
    within(invalid).getByText("Sozinha", { selector: "code" }),
  ).toBeInTheDocument();
  expect(within(invalid).queryByRole("button")).not.toBeInTheDocument();
  const literal = screen.getByRole("button", {
    name: "<b>**Outro**</b>",
  });
  expect(literal.textContent).toBe("<b>**Outro**</b>");
  expect(literal.querySelector("b, strong")).toBeNull();
});

test("Tarefas: oferece a Conversa sem caixa de pedido e mantém pedidos na fila sem link", async () => {
  window.history.replaceState(null, "", "/app/#/tarefas");
  const fetch = mockApi(() => [
    task,
    {
      ...task,
      id: null,
      title: "Preparar resumo",
      stage: "queued",
      pr_number: null,
    },
  ]);
  render(<App />);
  expect(
    await screen.findByRole("link", { name: "Pedir pela Conversa" }),
  ).toHaveAttribute("href", "#/conversa");
  expect(
    screen.queryByRole("textbox", { name: /Pedido|Mensagem/ }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Enviar" }),
  ).not.toBeInTheDocument();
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
  ).toHaveLength(0);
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
  window.history.replaceState(null, "", "/app/#/t/page1");
  const visibility = vi
    .spyOn(document, "visibilityState", "get")
    .mockReturnValue("visible");
  let delayRead = false;
  let finishRead!: (value: TaskDetail) => void;
  const fetch = mockApi(() =>
    delayRead
      ? new Promise<TaskDetail>((resolve) => {
          finishRead = resolve;
        })
      : task,
  );
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const body = screen.getByRole("textbox", { name: "Mensagem" });
    fireEvent.change(body, { target: { value: "Ainda escrevendo" } });
    const reads = () =>
      fetch.mock.calls.filter(([url]) => url === "/api/tasks/page1").length;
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
    expect(screen.getByRole("textbox", { name: "Mensagem" })).toBe(body);
    expect(body).toHaveValue("Ainda escrevendo");
    await act(async () =>
      finishRead({ ...task, title: "Relatório atualizado" }),
    );
    expect(screen.getAllByText("Relatório atualizado")).toHaveLength(1);
    expect(screen.getByRole("textbox", { name: "Mensagem" })).toBe(body);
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
