import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterAll, expect, test, vi } from "vitest";
import App from "../src/App";
import type {
  ConversationData,
  ConversationItem,
  MemoryRequest,
} from "../src/api";

const scroll = vi.fn();
Element.prototype.scrollIntoView = scroll;
afterAll(() => Reflect.deleteProperty(Element.prototype, "scrollIntoView"));
const message = (
  changes: Partial<ConversationItem> = {},
): ConversationItem => ({
  id: "m1",
  speaker: "person",
  text: "Prepare um relatório",
  created_at: "2026-11-17T12:00:00Z",
  state: "pending",
  ...changes,
});
const response = (data: unknown) => new Response(JSON.stringify(data));
const memoryRequest = (
  changes: Partial<MemoryRequest> = {},
): MemoryRequest => ({
  id: "request-1",
  type: "memory_request",
  repository: "time/projeto",
  slug: "servicos",
  title: "Mapa do serviço",
  instruction: "Confira as interfaces.",
  state: "queued",
  version: null,
  result: null,
  error: null,
  created_at: "2026-11-17T12:01:00Z",
  ...changes,
});
function mockApi(data: ConversationData) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/me") return response({ login: "ana" });
    if (url === "/api/me/threads")
      return response([
        {
          id: "t1",
          title: "Tarefa",
          repository: "time/projeto",
          stage: "working",
          unseen: true,
        },
      ]);
    if (url === "/api/repositories")
      return response(["time/projeto", "time/outro"]);
    if (url === "/api/conversation") return response(data);
    if (url === "/api/conversation/messages" && init?.method === "POST") {
      data.items.push(
        message({
          id: `m${data.items.length + 1}`,
          text: JSON.parse(init.body as string).body,
        }),
      );
      return response({ ok: true });
    }
    throw new Error(`Requisição inesperada: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

test("Card lido na Conversa: mostra os campos literais e o link, sem cartões nas demais mensagens", async () => {
  const card = {
    identifier: "BREN-22",
    url: "https://linear.app/time/issue/BREN-22",
    read: true as const,
    title: "<b>**Corrigir entrada**</b>",
    state: "<i>Em andamento</i>",
  };
  mockApi({
    daily_limit_reached: false,
    items: [
      message({
        text: `Confira ${card.url}`,
        cards: [
          card,
          {
            ...card,
            identifier: "BREN-11",
            url: "https://linear.app/time/issue/BREN-11",
            title: "Outro card",
          },
        ],
      }),
      message({ id: "without", text: "Sem cards" }),
      message({ id: "empty", text: "Lista vazia", cards: [] }),
      message({
        id: "agent",
        speaker: "agent",
        text: "Resposta do agente",
        cards: [card],
      }),
    ],
  });
  render(<App />);
  const identifier = await screen.findByText("BREN-22");
  const article = identifier.closest("article")!;
  const cards = article.querySelectorAll(".conversation-task");
  expect(
    Array.from(cards, (item) => item.querySelector("strong")?.textContent),
  ).toEqual(["BREN-22", "BREN-11"]);
  const link = within(article).getByRole("link", { name: /^BREN-22/ });
  expect(link).toHaveAttribute("href", "https://linear.app/time/issue/BREN-22");
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(
    within(link).getByText("<b>**Corrigir entrada**</b>"),
  ).toBeInTheDocument();
  expect(within(link).getByText("<i>Em andamento</i>")).toBeInTheDocument();
  expect(link.querySelector("b, i, em, .markdown")).toBeNull();
  expect(
    within(article).queryByText(
      "Não consegui ler este card. O pedido seguiu sem ele.",
    ),
  ).not.toBeInTheDocument();
  expect(
    within(article.querySelector(".message-body")!).getByRole("link"),
  ).toHaveAttribute("href", "https://linear.app/time/issue/BREN-22");
  for (const text of ["Sem cards", "Lista vazia", "Resposta do agente"]) {
    expect(
      screen.getByText(text).closest("article")!
        .querySelector(".conversation-task"),
    ).toBeNull();
  }
});

test("Card não lido: mostra identificador, link e aviso", async () => {
  mockApi({
    daily_limit_reached: false,
    items: [
      message({
        cards: [{
          identifier: "BREN-23",
          url: "https://linear.app/time/issue/BREN-23",
          read: false,
        }],
      }),
    ],
  });
  render(<App />);
  const link = await screen.findByRole("link", { name: /BREN-23/ });
  expect(link).toHaveAttribute("href", "https://linear.app/time/issue/BREN-23");
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(within(link).getByText("BREN-23")).toBeInTheDocument();
  expect(
    within(link).getByText(
      "Não consegui ler este card. O pedido seguiu sem ele.",
    ),
  ).toBeInTheDocument();
});

test("Link fora do Linear: mostra o card sem link para javascript:", async () => {
  mockApi({
    daily_limit_reached: false,
    items: [
      message({
        cards: [{
          identifier: "BREN-24",
          url: "javascript:alert(1)",
          read: true,
          title: "Corrigir formulário",
          state: "Concluído",
        }],
      }),
    ],
  });
  render(<App />);
  const identifier = await screen.findByText("BREN-24");
  const article = identifier.closest("article")!;
  expect(within(article).getByText("Corrigir formulário")).toBeInTheDocument();
  expect(within(article).getByText("Concluído")).toBeInTheDocument();
  expect(within(article).queryByRole("link")).not.toBeInTheDocument();
});

test.each([
  ["queued", null, "na fila"],
  ["running", null, "em andamento"],
  ["done", 5, "concluído"],
  ["done", null, "concluído: o agente não alterou a parte"],
  ["failed", null, "falhou"],
] as const)(
  "Pedido ao agente de notas: %s, versão %s",
  async (state, version, text) => {
    mockApi({
      items: [
        memoryRequest({
          state,
          version,
          error: state === "failed" ? "Prazo excedido." : null,
        }),
      ],
      daily_limit_reached: false,
    });
    render(<App />);
    const card = (await screen.findByText("Pedido ao agente de notas")).closest(
      "article",
    )!;
    expect(within(card).getByRole("status").textContent).toBe(text);
    expect(within(card).getByText("Mapa do serviço")).toBeInTheDocument();
    expect(within(card).getByTitle("time/projeto")).toBeInTheDocument();
    expect(
      within(card).getByText("Confira as interfaces."),
    ).toBeInTheDocument();
    if (state === "failed")
      expect(within(card).getByText("Prazo excedido.")).toBeInTheDocument();
    if (version !== null) {
      expect(
        within(card).getByRole("link", { name: "Ver a versão nova" }),
      ).toHaveAttribute("href", "#/a/servicos/time%2Fprojeto");
    } else {
      expect(
        within(card).queryByRole("link", { name: "Ver a versão nova" }),
      ).not.toBeInTheDocument();
    }
  },
);

test("Ordem: pedido de memória aparece entre duas mensagens pela data", async () => {
  mockApi({
    items: [
      message({ id: "before", text: "Mensagem anterior", state: "decided" }),
      memoryRequest(),
      message({
        id: "after",
        text: "Mensagem posterior",
        state: "decided",
        created_at: "2026-11-17T12:02:00Z",
      }),
    ],
    daily_limit_reached: false,
  });
  render(<App />);
  await screen.findByText("Pedido ao agente de notas");
  const cards = within(
    screen.getByLabelText("Mensagens da conversa"),
  ).getAllByRole("article");
  expect(cards).toHaveLength(3);
  expect(cards[0]).toHaveTextContent("Mensagem anterior");
  expect(cards[1]).toHaveTextContent("Pedido ao agente de notas");
  expect(cards[2]).toHaveTextContent("Mensagem posterior");
});

test("Enviar: Automático omite repository; a escolha inclui repository e a mensagem fica decidindo", async () => {
  const fetch = mockApi({ items: [], daily_limit_reached: false });
  render(<App />);
  const field = await screen.findByRole("textbox", { name: "Mensagem" });
  expect(window.location.hash).toBe("#/conversa");
  expect(document.title).toBe("(1) Conversa · Superagent");
  expect(
    within(screen.getByRole("navigation")).getAllByRole("link")[0],
  ).toHaveTextContent("Conversa");
  expect(screen.getByRole("link", { name: "Início" })).toHaveAttribute(
    "href",
    "#/inicio",
  );
  expect(scroll).toHaveBeenCalled();
  const selector = screen.getByRole("combobox", { name: "Repositório" });
  expect(within(selector).getAllByRole("option")[0]).toHaveTextContent(
    "Automático",
  );
  const writes = () =>
    fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(screen.getByRole("button", { name: "Enviar" })).toBeDisabled();
  fireEvent.change(field, { target: { value: "Primeiro pedido" } });
  expect(fireEvent.keyDown(field, { key: "Enter", shiftKey: true })).toBe(true);
  expect(writes()).toHaveLength(0);
  fireEvent.keyDown(field, { key: "Enter" });
  expect(
    await screen.findByText("Primeiro pedido", { selector: ".message-body p" }),
  ).toBeInTheDocument();
  expect(screen.getByText("Decidindo…")).toBeInTheDocument();
  expect(JSON.parse(writes()[0][1]!.body as string)).toEqual({
    body: "Primeiro pedido",
  });
  expect(field).toHaveValue("");
  fireEvent.change(selector, { target: { value: "time/outro" } });
  fireEvent.change(field, { target: { value: "Segundo pedido" } });
  fireEvent.click(screen.getByRole("button", { name: "Enviar" }));
  expect(
    await screen.findByText("Segundo pedido", { selector: ".message-body p" }),
  ).toBeInTheDocument();
  expect(screen.getAllByText("Decidindo…")).toHaveLength(2);
  expect(JSON.parse(writes()[1][1]!.body as string)).toEqual({
    body: "Segundo pedido",
    repository: "time/outro",
  });
  expect(writes()).toHaveLength(2);
});

test("Resultados: new mostra dois cartões, fila sem link; join, follow e none mostram os textos", async () => {
  const task = {
    id: "t2",
    title: "Relatório",
    repository: "time/projeto",
    stage: "working" as const,
  };
  mockApi({
    daily_limit_reached: false,
    items: [
      message({
        state: "decided",
        action: "new",
        tasks: [task, { ...task, id: null, title: "Resumo", stage: "queued" }],
      }),
      message({ id: "m2", state: "decided", action: "join", tasks: [task] }),
      message({ id: "m3", state: "decided", action: "follow", tasks: [task] }),
      message({ id: "m4", state: "decided", action: "none" }),
      message({
        id: "m5",
        state: "decided",
        speaker: "agent",
        action: "answer",
        text: "As tarefas estão em andamento.",
      }),
    ],
  });
  render(<App />);
  await screen.findByText("Juntei à tarefa");
  const messages = screen
    .getByLabelText("Mensagens da conversa")
    .querySelectorAll("article");
  const first = within(messages[0] as HTMLElement);
  expect(messages[0].querySelectorAll(".conversation-task")).toHaveLength(2);
  expect(first.getByRole("link", { name: /Relatório/ })).toHaveAttribute(
    "href",
    "#/t/t2",
  );
  expect(first.getByText("Resumo").closest("a")).toBeNull();
  expect(first.getByText("na fila")).toBeInTheDocument();
  expect(first.getByText("em andamento")).toBeInTheDocument();
  expect(first.getAllByTitle("time/projeto")).toHaveLength(2);
  expect(messages[0]).toHaveClass("own");
  expect(
    within(messages[1] as HTMLElement).getByRole("link", { name: /Relatório/ }),
  ).toBeInTheDocument();
  expect(
    within(messages[2] as HTMLElement).getByText(
      "Já existe esta tarefa. Você passou a seguir.",
    ),
  ).toBeInTheDocument();
  expect(
    within(messages[2] as HTMLElement).getByRole("link", { name: /Relatório/ }),
  ).toBeInTheDocument();
  expect(
    screen.getByText("Sem pedido de trabalho nesta mensagem."),
  ).toHaveClass("muted");
  expect(
    screen.getByText("As tarefas estão em andamento.").closest("article"),
  ).not.toHaveClass("own");
  expect(screen.queryByText("Decidindo…")).not.toBeInTheDocument();
});

test("Opções: três botões literais enviam o texto e desligam após mensagem da pessoa", async () => {
  const options = ["Sim", "Não", "<b>**Outro**</b>"];
  const fetch = mockApi({
    daily_limit_reached: false,
    items: [
      message({ state: "decided", action: "ask", options }),
      message({
        id: "m2",
        state: "decided",
        speaker: "agent",
        action: "ask",
        text: "Qual opção?",
        options,
      }),
    ],
  });
  render(<App />);
  const question = (await screen.findByText("Qual opção?")).closest("article")!;
  expect(question).not.toHaveClass("own");
  const buttons = within(question).getAllByRole("button");
  expect(buttons).toHaveLength(3);
  expect(screen.getAllByRole("button", { name: /Sim|Não|<b>/ })).toHaveLength(
    3,
  );
  buttons.forEach((button) => expect(button).toBeEnabled());
  expect(buttons[2]).toHaveTextContent("<b>**Outro**</b>");
  expect(buttons[2].querySelector("b, strong")).toBeNull();
  const field = screen.getByRole("textbox", { name: "Mensagem" });
  fireEvent.change(field, { target: { value: "Rascunho" } });
  fireEvent.click(buttons[2]);
  await screen.findByText("Decidindo…");
  expect(fetch).toHaveBeenCalledWith("/api/conversation/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ body: "<b>**Outro**</b>" }),
  });
  expect(
    screen
      .getByLabelText("Mensagens da conversa")
      .querySelectorAll("article.own"),
  ).toHaveLength(2);
  buttons.forEach((button) => expect(button).toBeDisabled());
  expect(field).toHaveValue("Rascunho");
  const count = fetch.mock.calls.length;
  fireEvent.click(buttons[0]);
  expect(fetch.mock.calls).toHaveLength(count);
});

test("Falha: mantém aviso do agente e Enviar de novo só recoloca o texto na caixa", async () => {
  const fetch = mockApi({
    daily_limit_reached: false,
    items: [
      message({ id: "m0", state: "decided", text: "Mensagem decidida" }),
      message({ state: "failed" }),
      message({
        id: "m2",
        state: "failed",
        speaker: "agent",
        text: "Não consegui decidir o que fazer com esta mensagem. Envie de novo, com mais detalhes.",
      }),
    ],
  });
  render(<App />);
  const field = await screen.findByRole("textbox", { name: "Mensagem" });
  expect(
    screen.getByText(/Não consegui decidir/).closest("article"),
  ).not.toHaveClass("own");
  expect(
    within(screen.getByText("Mensagem decidida").closest("article")!).queryByRole(
      "button", { name: "Enviar de novo" },
    ),
  ).not.toBeInTheDocument();
  expect(field).toHaveValue("");
  fireEvent.click(screen.getByRole("button", { name: "Enviar de novo" }));
  expect(field).toHaveValue("Prepare um relatório");
  expect(
    fetch.mock.calls.filter(([, init]) => init?.method === "POST"),
  ).toHaveLength(0);
});

test("Releitura: pendência usa cinco segundos, conclusão usa quinze e preserva o rascunho com a aba visível", async () => {
  const data: ConversationData = {
    items: [message(), memoryRequest()],
    daily_limit_reached: false,
  };
  const fetch = mockApi(data);
  const visibility = vi
    .spyOn(document, "visibilityState", "get")
    .mockReturnValue("visible");
  vi.useFakeTimers();
  try {
    const view = render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const field = screen.getByRole("textbox", { name: "Mensagem" });
    fireEvent.change(field, { target: { value: "Ainda escrevendo" } });
    const reads = () =>
      fetch.mock.calls.filter(([url]) => url === "/api/conversation").length;
    expect(reads()).toBe(1);
    expect(screen.getByText("Decidindo…")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_999);
    });
    expect(reads()).toBe(1);
    data.daily_limit_reached = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(reads()).toBe(2);
    expect(
      screen.getByText(
        "O limite de hoje do agente foi atingido. A mensagem fica na fila.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Decidindo…")).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Mensagem" })).toBe(field);
    expect(field).toHaveValue("Ainda escrevendo");
    data.items[0].state = "running";
    data.items[1].state = "running";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(reads()).toBe(3);
    expect(screen.getByText("Decidindo…")).toBeInTheDocument();
    expect(
      screen.queryByText(
        "O limite de hoje do agente foi atingido. A mensagem fica na fila.",
      ),
    ).not.toBeInTheDocument();
    data.items[0] = message({ state: "decided", action: "none" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(reads()).toBe(4);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(14_999);
    });
    expect(reads()).toBe(4);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(reads()).toBe(5);
    visibility.mockReturnValue("hidden");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(5);
    visibility.mockReturnValue("visible");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(6);
    expect(field).toHaveValue("Ainda escrevendo");
    view.unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(reads()).toBe(6);
  } finally {
    vi.useRealTimers();
    visibility.mockRestore();
  }
});
