import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import App from "../src/App";
import type { FollowedTask, TaskDetail } from "../src/api";

const task: TaskDetail = {
  id: "t1",
  title: "Preparar relatório",
  repository: "time/meu-projeto",
  channel: "page",
  issue: null,
  requester: "ana",
  created_at: "2026-11-17T12:00:00Z",
  closed_at: null,
  closed_reason: null,
  pr_number: null,
  stage: "plan_pending",
  unseen: false,
  following: false,
  can_act: true,
  events: [],
  plans: [
    {
      revision: 1,
      plan: "Plano do relatório",
      approval_state: null,
      approver: null,
    },
  ],
};
const followed: FollowedTask = {
  ...task,
  needs_you: true,
  last_activity_at: task.created_at,
};
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function mockApi(
  state: { detail: TaskDetail; threads: FollowedTask[] },
  write?: (url: string) => Promise<Response> | Response,
) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      if (url === "/api/tasks/t1/seen") {
        state.detail = { ...state.detail, unseen: false };
        state.threads = state.threads.map((item) =>
          item.id === "t1" ? { ...item, unseen: false } : item,
        );
        return response({ ok: true });
      }
      if (write) return write(url);
      throw new Error(`Escrita inesperada: ${url}`);
    }
    if (url === "/api/me") return response({ login: "ana" });
    if (url === "/api/me/threads") return response(state.threads);
    if (url === "/api/tasks/t1") return response(state.detail);
    if (url === "/api/tasks") return response(state.threads);
    if (url === "/api/repositories") return response([task.repository]);
    if (url === "/api/memory/index") return response([]);
    throw new Error(`Leitura inesperada: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function navigate(hash: string) {
  window.history.replaceState(null, "", `/app/${hash}`);
  fireEvent(window, new HashChangeEvent("hashchange"));
}

const tick = (ms = 0) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

test("Painel: preserva a ordem da API, mostra novidade e relê somente com a aba visível", async () => {
  navigate("#/tarefas");
  const state = {
    detail: task,
    threads: [
      { ...followed, unseen: true },
      {
        ...followed,
        id: "t2",
        title: "Outra tarefa",
        needs_you: false,
        unseen: false,
        stage: "working" as const,
      },
    ],
  };
  const fetch = mockApi(state);
  const visibility = vi
    .spyOn(document, "visibilityState", "get")
    .mockReturnValue("visible");
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await tick();
    const panel = within(
      screen.getByRole("complementary", { name: "Os meus fios" }),
    );
    const rows = panel.getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Preparar relatório");
    expect(rows[0]).toHaveTextContent("precisa de você");
    expect(rows[0]).toHaveTextContent("plano à espera de aprovação");
    expect(within(rows[0]).getByTitle("time/meu-projeto")).toHaveTextContent(
      "meu-projeto",
    );
    expect(
      within(rows[0]).getByRole("img", { name: "Novidade não vista" }),
    ).toBeInTheDocument();
    expect(within(rows[0]).getByRole("link")).toHaveAttribute("href", "#/t/t1");
    expect(rows[1]).not.toHaveTextContent("precisa de você");
    expect(within(rows[1]).queryByRole("img")).not.toBeInTheDocument();
    const main = within(screen.getByRole("main"));
    expect(
      main.getAllByRole("img", { name: "Novidade não vista" }),
    ).toHaveLength(2);
    expect(screen.getByRole("link", { name: "Meus fios" })).toHaveAttribute(
      "href",
      "#/meus-fios",
    );
    navigate("#/meus-fios");
    expect(
      within(screen.getByRole("main")).getAllByRole("listitem"),
    ).toHaveLength(2);
    const reads = () =>
      fetch.mock.calls.filter(([url]) => url === "/api/me/threads").length;
    expect(reads()).toBe(1);
    await tick(14_999);
    expect(reads()).toBe(1);
    await tick(1);
    expect(reads()).toBe(2);
    visibility.mockReturnValue("hidden");
    await tick(15_000);
    expect(reads()).toBe(2);
    state.threads = [];
    visibility.mockReturnValue("visible");
    await tick(15_000);
    expect(reads()).toBe(3);
    expect(panel.getByText("Nenhuma tarefa seguida.")).toBeInTheDocument();
    expect(
      within(screen.getByRole("main")).getByText("Nenhuma tarefa seguida."),
    ).toBeInTheDocument();
    view.unmount();
    await tick(15_000);
    expect(reads()).toBe(3);
  } finally {
    vi.useRealTimers();
    visibility.mockRestore();
  }
});

test("Seguir: following escolhe o rótulo e a rota, e atualiza o painel", async () => {
  navigate("#/t/t1");
  const state = { detail: task, threads: [] as FollowedTask[] };
  const fetch = mockApi(state, (url) => {
    if (url === "/api/tasks/t1/follow") {
      state.detail = { ...state.detail, following: true };
      state.threads = [followed];
    } else if (url === "/api/tasks/t1/unfollow") {
      state.detail = { ...state.detail, following: false };
      state.threads = [];
    } else throw new Error(`Escrita inesperada: ${url}`);
    return response({ ok: true });
  });
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Seguir" }));
  const unfollow = await screen.findByRole("button", {
    name: "Deixar de seguir",
  });
  const panel = within(
    screen.getByRole("complementary", { name: "Os meus fios" }),
  );
  await panel.findByText("Preparar relatório");
  expect(fetch).toHaveBeenCalledWith("/api/tasks/t1/follow", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  expect(
    fetch.mock.calls.filter(([url]) => url.endsWith("/unfollow")),
  ).toHaveLength(0);
  fireEvent.click(unfollow);
  await screen.findByRole("button", { name: "Seguir" });
  expect(fetch).toHaveBeenCalledWith("/api/tasks/t1/unfollow", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  await panel.findByText("Nenhuma tarefa seguida.");
});

test("Visto: abrir chama seen, releitura sem novidade não grava e novidade aberta grava novamente", async () => {
  navigate("#/t/t1");
  const state = { detail: task, threads: [followed] };
  const fetch = mockApi(state);
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await tick();
    const reads = () =>
      fetch.mock.calls.filter(([url]) => url === "/api/tasks/t1").length;
    expect(reads()).toBe(1);
    const writes = () =>
      fetch.mock.calls.filter(
        ([url, init]) =>
          url === "/api/tasks/t1/seen" && init?.method === "POST",
      );
    expect(writes()).toHaveLength(1);
    expect(writes()[0]).toEqual([
      "/api/tasks/t1/seen",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      },
    ]);
    await tick(15_000);
    expect(reads()).toBe(2);
    expect(writes()).toHaveLength(1);
    state.detail = { ...state.detail, unseen: true };
    state.threads = [{ ...followed, unseen: true }];
    await tick(15_000);
    expect(reads()).toBe(3);
    expect(writes()).toHaveLength(2);
    const panel = within(
      screen.getByRole("complementary", { name: "Os meus fios" }),
    );
    expect(panel.queryByRole("img")).not.toBeInTheDocument();
    await tick(15_000);
    expect(reads()).toBe(4);
    expect(writes()).toHaveLength(2);
    view.unmount();
  } finally {
    vi.useRealTimers();
  }
});

test("Título da aba: conta unseen e acompanha Tarefas, Assuntos e o fio", async () => {
  navigate("#/tarefas");
  const state = {
    detail: task,
    threads: [
      { ...followed, unseen: true },
      { ...followed, id: "t2", unseen: true },
    ],
  };
  mockApi(state);
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await tick();
    expect(document.title).toBe("(2) Tarefas · Superagent");
    navigate("#/assuntos");
    await tick();
    expect(document.title).toBe("(2) Assuntos · Superagent");
    state.threads = [];
    await tick(15_000);
    expect(document.title).toBe("Assuntos · Superagent");
    navigate("#/t/t1");
    await tick();
    expect(document.title).toBe("Preparar relatório");
    navigate("#/tarefas");
    await tick();
    expect(document.title).toBe("Tarefas · Superagent");
    view.unmount();
  } finally {
    vi.useRealTimers();
  }
});

test("Aprovando: mantém o botão desligado até ler a aprovação e libera após falha", async () => {
  navigate("#/t/t1");
  const state = { detail: task, threads: [] as FollowedTask[] };
  let finish!: (value: Response) => void;
  const fetch = mockApi(
    state,
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await tick();
    const original = fetch.getMockImplementation()!;
    fetch.mockImplementation(async (url, init) =>
      url === "/api/tasks/t1" ? response({}, 500) : original(url, init),
    );
    await tick(15_000);
    expect(
      screen.getByText("Não foi possível ler os dados."),
    ).toBeInTheDocument();
    fetch.mockImplementation(original);
    fireEvent.click(screen.getByRole("button", { name: "Aprovar" }));
    expect(screen.getByRole("button", { name: "Aprovando…" })).toBeDisabled();
    await act(async () => finish(response({}, 502)));
    expect(screen.getByRole("button", { name: "Aprovar" })).toBeEnabled();
    expect(
      screen.getByText("Não foi possível aprovar o plano."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Aprovar" }));
    await act(async () => finish(response({ ok: true })));
    expect(screen.getByRole("button", { name: "Aprovando…" })).toBeDisabled();
    await tick(15_000);
    const button = screen.getByRole("button", { name: "Aprovando…" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(
      fetch.mock.calls.filter(([url]) => url.endsWith("/approve")),
    ).toHaveLength(2);
    state.detail = {
      ...state.detail,
      stage: "working",
      plans: [
        { ...task.plans[0], approval_state: "accepted", approver: "ana" },
      ],
    };
    await tick(15_000);
    expect(screen.getByText("aprovado por ana")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Aprova/ }),
    ).not.toBeInTheDocument();
    view.unmount();
  } finally {
    vi.useRealTimers();
  }
});

test("Tarefa de issue: can_act mostra mensagem, aprovação e aviso, sem encerramento", async () => {
  navigate("#/t/t1");
  const state = {
    detail: { ...task, channel: "github" as const, issue: 12 },
    threads: [] as FollowedTask[],
  };
  mockApi(state);
  const view = render(<App />);
  expect(
    await screen.findByRole("textbox", { name: "Mensagem" }),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Aprovar" })).toBeEnabled();
  expect(
    screen.getByText(
      "Esta tarefa nasceu numa issue. O que você escreve aqui não aparece no GitHub.",
    ),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Encerrar tarefa" }),
  ).not.toBeInTheDocument();
  view.unmount();
  state.detail = { ...state.detail, can_act: false };
  render(<App />);
  await screen.findByText(/Esta tarefa nasceu numa issue. Responda no GitHub./);
  expect(
    screen.queryByRole("textbox", { name: "Mensagem" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Aprovar" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Encerrar tarefa" }),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Abrir issue" })).toHaveAttribute(
    "href",
    "https://github.com/time/meu-projeto/issues/12",
  );
});
