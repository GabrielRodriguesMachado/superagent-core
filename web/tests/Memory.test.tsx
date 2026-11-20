import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { expect, test, vi } from "vitest";
import App from "../src/App";
import type { SubjectPart, SubjectVersion, Task } from "../src/api";

const repository = "time/projeto";
const part: SubjectPart = {
  repository,
  slug: "servicos",
  title: "Mapa do serviço",
  description: "Interfaces do serviço.",
  state: "O núcleo coordena tarefas. Expõe uma API.",
  evidence: "superagent/page/_api.py:67",
  lessons: [],
  written_at: "2026-11-16T12:00:00Z",
  versions: 4,
  issues: ["time/projeto#12"],
  records: [{ repository, issue: 12, title: "Ficha do serviço" }],
};
const task: Task = {
  channel: "github",
  id: "t1",
  repository,
  issue: 12,
  title: "Plano do serviço",
  requester: "ana",
  created_at: part.written_at,
  closed_at: null,
  closed_reason: null,
  pr_number: null,
  stage: "plan_pending",
  unseen: false,
};
const record = {
  repository,
  issue: 12,
  title: "Ficha do serviço",
  pr_number: 13,
  closed_at: part.written_at,
};
const indexItem = (value: SubjectPart) => ({
  ...value,
  records: value.records.length,
});
type Reply = { body: unknown; status?: number };

function mockApi(replies: Record<string, Reply>) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/me/threads") return new Response("[]");
    if (url === "/api/me")
      return new Response(JSON.stringify({ login: "ana" }));
    const reply =
      replies[`${init?.method ?? "GET"} ${url}`] ??
      (init?.method ? undefined : replies[url]);
    if (!reply) throw new Error(`Leitura inesperada: ${url}`);
    return new Response(JSON.stringify(reply.body), {
      status: reply.status ?? 200,
    });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function navigate(hash: string) {
  window.history.replaceState(null, "", `/app/${hash}`);
  fireEvent(window, new HashChangeEvent("hashchange"));
}

function openDetails(details: HTMLDetailsElement) {
  fireEvent.click(details.querySelector("summary")!);
}

test("Pedir ao agente: envia a instrução e mostra o link da Conversa", async () => {
  navigate("#/a/servicos/time%2Fprojeto");
  const fetch = mockApi({
    "/api/memory/subjects/servicos": { body: [part] },
    "POST /api/memory/subjects/time/projeto/servicos/requests": {
      body: { ok: true },
      status: 201,
    },
  });
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "Pedir ao agente" }),
  );
  fireEvent.change(screen.getByRole("textbox", { name: "Instrução" }), {
    target: { value: "Confira as interfaces contra o código." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Enviar" }));
  expect(await screen.findByRole("status")).toHaveTextContent(
    "Pedido enviado. Acompanhe na Conversa.",
  );
  expect(
    screen.getByRole("link", { name: "Acompanhe na Conversa." }),
  ).toHaveAttribute("href", "#/conversa");
  const writes = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe(
    "/api/memory/subjects/time/projeto/servicos/requests",
  );
  expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
    instruction: "Confira as interfaces contra o código.",
  });
});

test("Pedir ao agente: 409 explica a indisponibilidade", async () => {
  navigate("#/a/servicos/time%2Fprojeto");
  mockApi({
    "/api/memory/subjects/servicos": { body: [part] },
    "POST /api/memory/subjects/time/projeto/servicos/requests": {
      body: {},
      status: 409,
    },
  });
  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "Pedir ao agente" }),
  );
  fireEvent.change(screen.getByRole("textbox", { name: "Instrução" }), {
    target: { value: "Confira as interfaces." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Enviar" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Não dá para pedir agora: a parte foi removida ou o agente de notas não está configurado.",
  );
  expect(screen.queryByText("Pedido enviado.")).not.toBeInTheDocument();
});

test("Pedir ao agente: parte removida não oferece o botão", async () => {
  navigate("#/a/servicos/time%2Fprojeto");
  mockApi({
    "/api/memory/subjects/servicos": { body: [], status: 404 },
    "/api/memory/subjects/time/projeto/servicos/versions": {
      body: [
        {
          title: null,
          description: null,
          state: null,
          evidence: null,
          written_at: part.written_at,
          removed: true,
          author: "ana",
          reason: "Obsoleta",
        },
      ],
    },
  });
  render(<App />);
  await screen.findByRole("heading", {
    name: "Esta parte foi removida por ana",
  });
  expect(
    screen.queryByRole("button", { name: "Pedir ao agente" }),
  ).not.toBeInTheDocument();
});

test("Início: leituras independentes, planos, rodada, mapa e quatro fichas", async () => {
  navigate("#/inicio");
  const replies = {
    "/api/tasks": {
      body: [
        task,
        {
          ...task,
          id: "page1",
          title: "Plano da página",
          channel: "page",
          issue: null,
        },
        { ...task, id: "t2", title: "Em trabalho", stage: "working" },
      ],
    },
    "/api/memory/rounds/last": {
      body: {
        at: part.written_at,
        records: 2,
        parts: [
          { repository, slug: "novo", title: "Parte criada", new: true },
          {
            repository,
            slug: "existente",
            title: "Parte atualizada",
            new: false,
          },
          { repository, slug: "apagada", title: null, new: false },
        ],
      },
    },
    "/api/memory/subjects/servicos": { body: [part] },
    "/api/memory/records": {
      body: Array.from({ length: 5 }, (_, i) => ({
        ...record,
        issue: i + 1,
        title: `Ficha ${i + 1}`,
      })),
    },
  };
  mockApi(replies);
  render(<App />);
  const plans = await screen.findByRole("region", {
    name: "Planos à espera de aprovação",
  });
  const issuePlan = await within(plans).findByRole("link", {
    name: /Plano do serviço/,
  });
  expect(issuePlan).toHaveAttribute("href", "#/t/t1");
  expect(issuePlan.querySelector("small")).toHaveTextContent(/^projeto #12$/);
  const pagePlan = within(plans).getByRole("link", {
    name: /Plano da página/,
  });
  expect(pagePlan).toHaveAttribute("href", "#/t/page1");
  expect(pagePlan.querySelector("small")).toHaveTextContent(/^projeto · página$/);
  expect(within(plans).queryByText("Em trabalho")).not.toBeInTheDocument();
  const navigation = within(screen.getByRole("navigation"));
  expect(
    navigation.getAllByRole("link").map((link) => link.textContent),
  ).toEqual([
    "Conversa",
    "Início",
    "Tarefas",
    "Assuntos",
    "Fichas",
    "Meus fios",
  ]);
  expect(navigation.getByRole("link", { name: "Início" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  const round = within(
    screen.getByRole("region", { name: "Última rodada do agente de notas" }),
  );
  expect(await round.findByText(/2 fichas · 3 partes/)).toBeInTheDocument();
  expect(
    round.getByRole("link", { name: /Parte criada nova/ }),
  ).toHaveAttribute("href", "#/a/novo/time%2Fprojeto");
  expect(
    round.getByRole("link", { name: /Parte atualizada alterada/ }),
  ).toHaveAttribute("href", "#/a/existente/time%2Fprojeto");
  expect(round.getByText("apagada")).toHaveTextContent("removida");
  expect(round.getByText("apagada").closest("a")).toBeNull();
  const map = within(screen.getByRole("region", { name: "Mapa do time" }));
  expect(map.getByText("O núcleo coordena tarefas.")).toBeInTheDocument();
  expect(map.queryByText("Expõe uma API.")).not.toBeInTheDocument();
  expect(map.getByRole("link")).toHaveAttribute(
    "href",
    "#/a/servicos/time%2Fprojeto",
  );
  const records = within(
    screen.getByRole("region", { name: "Últimas fichas" }),
  );
  expect(records.getAllByRole("listitem")).toHaveLength(4);
  expect(records.queryByText("Ficha 5")).not.toBeInTheDocument();
  expect(records.getByRole("link", { name: "Ver todas" })).toHaveAttribute(
    "href",
    "#/fichas",
  );

  cleanup();
  mockApi({ ...replies, "/api/memory/rounds/last": { body: {}, status: 404 } });
  render(<App />);
  expect(
    await screen.findByText("Nenhuma rodada concluída ainda."),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("link", { name: /Plano do serviço/ }),
  ).toBeInTheDocument();
  expect(screen.getByText("O núcleo coordena tarefas.")).toBeInTheDocument();
  expect(screen.getByText("Ficha 1")).toBeInTheDocument();

  cleanup();
  mockApi({
    ...replies,
    "/api/tasks": { body: [] },
    "/api/memory/subjects/servicos": { body: {}, status: 404 },
  });
  render(<App />);
  await screen.findByText("Ficha 1");
  expect(
    screen.queryByRole("region", { name: "Planos à espera de aprovação" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: "Mapa do time" }),
  ).not.toBeInTheDocument();
});

test("Assuntos: agrupa partes, ordena pela gravação mais recente e filtra repositório", async () => {
  navigate("#/assuntos");
  const second = {
    ...part,
    repository: "time/outro",
    title: "Outro serviço",
    written_at: "2026-11-19T12:00:00Z",
  };
  const older = {
    ...part,
    slug: "api",
    title: "API",
    written_at: "2026-11-18T12:00:00Z",
  };
  mockApi({
    "/api/memory/index": { body: [older, part, second].map(indexItem) },
  });
  render(<App />);
  const list = await screen.findByRole("list", { name: "Assuntos" });
  const rows = within(list).getAllByRole("listitem");
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent("servicos");
  expect(within(rows[0]).getAllByRole("link")).toHaveLength(2);
  expect(rows[0]).toHaveTextContent("Mapa do serviço");
  expect(rows[0]).toHaveTextContent("Outro serviço");
  expect(rows[1]).toHaveTextContent("api");
  fireEvent.change(screen.getByRole("combobox", { name: "Repositório" }), {
    target: { value: "time/outro" },
  });
  expect(within(list).getAllByRole("listitem")).toHaveLength(1);
  expect(within(list).queryByText("api")).not.toBeInTheDocument();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "" } });
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);
});

test("Parte e versões: frases, leitura sob demanda, diferenças e remoção", async () => {
  navigate("#/a/servicos/time%2Fprojeto");
  const lesson = {
    text: "Isole as fixtures por worker.",
    date: "2026-11-18T12:00:00Z",
    issue_url: "https://github.com/time/projeto/issues/19",
  };
  const before: SubjectVersion = {
    ...part,
    title: "Título antigo",
    description: "Descrição antiga.",
    state:
      "Frase mantida. Outra frase igual. O serviço usa tokens antigos. Exclusão definitiva.",
    removed: false,
    author: null,
    reason: null,
  };
  const after: SubjectVersion = {
    ...before,
    title: "Título novo",
    description: "Descrição nova.",
    state:
      "Frase mantida. Outra frase igual. O serviço usa tokens novos. Inclusão inédita.",
    written_at: "2026-11-17T12:00:00Z",
  };
  const removed: SubjectVersion = {
    title: null,
    description: null,
    state: null,
    evidence: null,
    written_at: "2026-11-18T12:00:00Z",
    removed: true,
    author: "ana",
    reason: "Parte sem uso.",
  };
  const versionsUrl = "/api/memory/subjects/time/projeto/servicos/versions";
  const fetch = mockApi({
    "/api/memory/subjects/servicos": {
      body: [
        { ...part, lessons: [lesson] },
        { ...part, repository: "time/outro", title: "Outro serviço" },
      ],
    },
    [versionsUrl]: {
      body: [
        before,
        after,
        removed,
        { ...after, written_at: "2026-11-19T12:00:00Z" },
      ],
    },
  });
  render(<App />);
  await screen.findByRole("heading", { name: "Mapa do serviço" });
  expect(screen.getByText("O núcleo coordena tarefas.").tagName).toBe("P");
  expect(screen.getByText("Expõe uma API.").tagName).toBe("P");
  expect(screen.getByText(part.evidence)).toBeInTheDocument();
  expect(screen.getByText(lesson.text)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /Issue da proposta/ })).toHaveAttribute(
    "href",
    lesson.issue_url,
  );
  expect(
    screen.getByRole("link", { name: /Ficha do serviço/ }),
  ).toHaveAttribute("href", "#/f/time/projeto/12");
  expect(screen.getByRole("tab", { name: "projeto" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  expect(screen.getByRole("tab", { name: "outro" })).toHaveAttribute(
    "href",
    "#/a/servicos/time%2Foutro",
  );
  expect(fetch.mock.calls.some(([url]) => url === versionsUrl)).toBe(false);
  const history = screen.getByText("Versões (4)").closest("details")!;
  openDetails(history);
  await screen.findByText("Versão 2");
  expect(fetch.mock.calls.filter(([url]) => url === versionsUrl)).toHaveLength(
    1,
  );
  expect(
    [...history.querySelectorAll("summary b")].map((node) => node.textContent),
  ).toEqual(["Versão 4", "Versão 3", "Versão 2", "Versão 1"]);
  expect(screen.getByText("Versão 3").closest("summary")).toHaveTextContent(
    "removida",
  );
  const version = screen.getByText("Versão 2").closest("details")!;
  openDetails(version);
  expect(version).toHaveAttribute("open");
  const content = within(version);
  expect(
    content.getByText("Inclusão inédita.").closest(".diff-line"),
  ).toHaveTextContent(/^\+Inclusão inédita\.$/);
  expect(
    content.getByText("Exclusão definitiva.").closest(".diff-line"),
  ).toHaveTextContent(/^−Exclusão definitiva\.$/);
  expect(content.getByText("antigos.").tagName).toBe("DEL");
  expect(content.getByText("novos.").tagName).toBe("INS");
  expect(content.getByText("antigos.").closest(".diff-line")).toHaveTextContent(
    /^−O serviço usa tokens antigos\.$/,
  );
  expect(content.getByText("novos.").closest(".diff-line")).toHaveTextContent(
    /^\+O serviço usa tokens novos\.$/,
  );
  const equal = content.getByText("2 frases iguais").closest("details")!;
  expect(equal).not.toHaveAttribute("open");
  openDetails(equal);
  expect(equal).toHaveAttribute("open");
  expect(within(equal).getByText("Frase mantida.")).toBeInTheDocument();
  expect(within(equal).getByText("Outra frase igual.")).toBeInTheDocument();
  expect(content.getByText("antigo").closest(".diff-line")).toHaveTextContent(
    "−Título antigo",
  );
  expect(content.getByText("novo").closest(".diff-line")).toHaveTextContent(
    "+Título novo",
  );
  expect(content.getByText("antiga.").closest(".diff-line")).toHaveTextContent(
    "−Descrição antiga.",
  );
  expect(content.getByText("nova.").closest(".diff-line")).toHaveTextContent(
    "+Descrição nova.",
  );
  fireEvent.click(screen.getByRole("tab", { name: "outro" }));
  await screen.findByRole("heading", { name: "Outro serviço" });
  expect(screen.getByRole("tab", { name: "outro" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
});

test("Fichas: filtro, lista e ficha com pedido, mudança, arquivos e links", async () => {
  navigate("#/fichas");
  mockApi({
    "/api/memory/records": {
      body: [
        record,
        { ...record, repository: "time/outro", title: "Outra ficha" },
      ],
    },
    "/api/memory/records/time/projeto/12": {
      body: {
        ...record,
        request: "Exibir a memória.",
        cause: "Faltava uma interface.",
        change: "Adiciona telas de leitura.",
        review: "Revisão concluída.",
        files: ["web/src/Memory.tsx"],
      },
    },
  });
  render(<App />);
  const table = await screen.findByRole("table");
  expect(
    within(table)
      .getAllByRole("columnheader")
      .map((node) => node.textContent),
  ).toEqual(["Tarefa", "Repositório", "Issue", "PR", "Entrou em"]);
  expect(within(table).getAllByRole("row")).toHaveLength(3);
  const list = within(within(screen.getByRole("main")).getByRole("list"));
  expect(list.getByText("Outra ficha")).toBeInTheDocument();
  fireEvent.change(screen.getByRole("combobox"), {
    target: { value: repository },
  });
  expect(within(table).getAllByRole("row")).toHaveLength(2);
  expect(screen.queryByText("Outra ficha")).not.toBeInTheDocument();
  const link = list.getByRole("link", {
    name: /Ficha do serviço/,
  });
  expect(link).toHaveAttribute("href", "#/f/time/projeto/12");
  fireEvent.click(link);
  await screen.findByRole("heading", { name: "Ficha do serviço" });
  expect(screen.getByText("Exibir a memória.")).toBeInTheDocument();
  expect(screen.getByText("Faltava uma interface.")).toBeInTheDocument();
  expect(screen.getByText("Adiciona telas de leitura.")).toBeInTheDocument();
  expect(screen.getByText("Revisão concluída.")).toBeInTheDocument();
  expect(screen.getByText("web/src/Memory.tsx")).toBeInTheDocument();
  expect(
    screen.getByText("Esta ficha é histórico e fica só para leitura."),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Issue #12" })).toHaveAttribute(
    "href",
    "https://github.com/time/projeto/issues/12",
  );
  expect(screen.getByRole("link", { name: "PR #13" })).toHaveAttribute(
    "href",
    "https://github.com/time/projeto/pull/13",
  );
});

test("Busca: texto curto não consulta; resultados têm três seções e links corretos", async () => {
  navigate("#/busca/a");
  const fetch = mockApi({
    "/api/search?q=mem%C3%B3ria": {
      body: { tasks: [task], parts: [indexItem(part)], records: [record] },
    },
    "/api/search?q=ausente": { body: { tasks: [], parts: [], records: [] } },
  });
  render(<App />);
  await screen.findByText("Digite pelo menos 2 caracteres para buscar.");
  expect(screen.getByRole("heading", { name: "Busca" })).toBeInTheDocument();
  await waitFor(() =>
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "/api/me",
      "/api/me/threads",
    ]),
  );
  fireEvent.change(screen.getByRole("searchbox"), {
    target: { value: "memória" },
  });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    "/api/me",
    "/api/me/threads",
  ]);
  fireEvent.submit(screen.getByRole("search"));
  const tasks = await screen.findByRole("region", { name: "Tarefas" });
  expect(
    screen.getByRole("heading", { name: "Busca: memória" }),
  ).toBeInTheDocument();
  expect(window.location.hash).toBe("#/busca/mem%C3%B3ria");
  expect(within(tasks).getByRole("link")).toHaveAttribute("href", "#/t/t1");
  expect(
    within(screen.getByRole("region", { name: "Partes" })).getByRole("link"),
  ).toHaveAttribute("href", "#/a/servicos/time%2Fprojeto");
  expect(
    within(screen.getByRole("region", { name: "Fichas" })).getByRole("link"),
  ).toHaveAttribute("href", "#/f/time/projeto/12");
  navigate("#/busca/ausente");
  await screen.findByText("Nada encontrado");
  navigate("#/busca/x");
  await screen.findByText("Digite pelo menos 2 caracteres para buscar.");
  await waitFor(() =>
    expect(
      fetch.mock.calls.filter(([url]) => url.startsWith("/api/search")),
    ).toHaveLength(2),
  );
});

test("Busca: endereço com porcentagem inválida preserva o texto e consulta a API", async () => {
  navigate("#/busca/100%");
  const fetch = mockApi({
    "/api/search?q=100%25": { body: { tasks: [], parts: [], records: [] } },
  });
  render(<App />);
  expect(
    await screen.findByRole("heading", { name: "Busca: 100%" }),
  ).toBeInTheDocument();
  await screen.findByText("Nada encontrado");
  expect(
    fetch.mock.calls
      .map(([url]) => url)
      .filter((url) => url.startsWith("/api/search")),
  ).toEqual(["/api/search?q=100%25"]);
});

const partUrl = "/api/memory/subjects/time/projeto/servicos";
const currentUrl = "/api/memory/subjects/servicos";
const versionsUrl = `${partUrl}/versions`;
const version: SubjectVersion = {
  title: part.title,
  description: part.description,
  state: part.state,
  evidence: part.evidence,
  written_at: part.written_at,
  removed: false,
  author: null,
  reason: null,
};
const changeField = (name: string, value: string) =>
  fireEvent.change(screen.getByRole("textbox", { name }), {
    target: { value },
  });

async function openEditor() {
  navigate("#/a/servicos/time%2Fprojeto");
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Editar" }));
}

test("Salvar: motivo, limites, prévia e campos enviados com a base lida", async () => {
  const replies: Record<string, Reply> = {
    [currentUrl]: { body: [part] },
    [`PUT ${partUrl}`]: { body: { ok: true } },
  };
  const fetch = mockApi(replies);
  await openEditor();
  const save = screen.getByRole("button", { name: "Salvar" });
  expect(screen.getByRole("textbox", { name: "Estado" })).toHaveValue(
    part.state,
  );
  expect(save).toBeDisabled();
  changeField("Motivo", "Corrigir a descrição.");
  expect(save).toBeDisabled();
  changeField("Título", "Título corrigido");
  changeField("Motivo", " ");
  expect(save).toBeDisabled();
  changeField("Motivo", "Corrigir a descrição.");
  expect(save).toBeEnabled();
  for (const [field, limit, valid] of [
    ["Título", 80, "Título corrigido"],
    ["Descrição", 200, "Descrição corrigida."],
    ["Estado", 1000, "Estado corrigido inteiro."],
    ["Motivo", 200, "Corrigir a descrição."],
  ] as const) {
    changeField(field, "a".repeat(limit + 1));
    expect(screen.getByText(`${limit + 1} / ${limit}`)).toBeInTheDocument();
    expect(save).toBeDisabled();
    changeField(field, valid);
  }
  const preview = within(screen.getByRole("region", { name: "Prévia" }));
  expect(
    preview.getByText("Estado corrigido inteiro.").closest(".diff-line"),
  ).toHaveTextContent("+Estado corrigido inteiro.");
  replies[currentUrl] = {
    body: [
      {
        ...part,
        title: "Título corrigido",
        state: "Estado corrigido inteiro.",
        versions: 5,
      },
    ],
  };
  fireEvent.click(save);
  await screen.findByRole("heading", { name: "Título corrigido" });
  const writes = fetch.mock.calls.filter(([, init]) => init?.method === "PUT");
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe(partUrl);
  expect(writes[0][1]?.headers).toEqual({ "Content-Type": "application/json" });
  expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
    title: "Título corrigido",
    description: "Descrição corrigida.",
    state: "Estado corrigido inteiro.",
    reason: "Corrigir a descrição.",
    base: 4,
  });
  expect(
    screen.queryByRole("form", { name: "Editar parte" }),
  ).not.toBeInTheDocument();
  expect(screen.getByText("Versões (5)")).toBeInTheDocument();
});

test("Conflito: preserva o formulário e permite consultar a versão nova", async () => {
  const replies: Record<string, Reply> = {
    [currentUrl]: { body: [part] },
    [`PUT ${partUrl}`]: { status: 409, body: {} },
    [versionsUrl]: {
      body: Array.from({ length: 5 }, () => ({
        ...version,
        state: "Texto de outra pessoa.",
      })),
    },
  };
  const fetch = mockApi(replies);
  await openEditor();
  changeField("Estado", "Meu rascunho inteiro.");
  changeField("Motivo", "Corrigir informação.");
  fireEvent.click(screen.getByRole("button", { name: "Salvar" }));
  await screen.findByText("A parte mudou enquanto você editava.");
  expect(screen.getByRole("textbox", { name: "Estado" })).toHaveValue(
    "Meu rascunho inteiro.",
  );
  expect(screen.getByRole("textbox", { name: "Motivo" })).toHaveValue(
    "Corrigir informação.",
  );
  replies[currentUrl] = {
    body: [{ ...part, state: "Texto de outra pessoa.", versions: 5 }],
  };
  fireEvent.click(screen.getByRole("button", { name: "Ver a versão nova" }));
  await screen.findByText("Versões (5)");
  expect(screen.getByRole("textbox", { name: "Estado" })).toHaveValue(
    "Meu rascunho inteiro.",
  );
  const preview = within(screen.getByRole("region", { name: "Prévia" }));
  expect(preview.getByText("Texto de outra pessoa.")).toBeInTheDocument();
  expect(preview.getByText("Meu rascunho inteiro.")).toBeInTheDocument();
  expect(
    fetch.mock.calls.filter(([, init]) => init?.method === "PUT"),
  ).toHaveLength(1);
  replies[`PUT ${partUrl}`] = { body: { ok: true } };
  replies[currentUrl] = {
    body: [{ ...part, state: "Meu rascunho inteiro.", versions: 6 }],
  };
  fireEvent.click(screen.getByRole("button", { name: "Salvar" }));
  await screen.findByText("Versões (6)");
  const writes = fetch.mock.calls.filter(([, init]) => init?.method === "PUT");
  expect(JSON.parse(writes[1][1]!.body as string)).toMatchObject({
    base: 5,
    state: "Meu rascunho inteiro.",
    reason: "Corrigir informação.",
  });
});

test("Histórico: mostra login e motivo humanos ou agente de notas", async () => {
  mockApi({
    [currentUrl]: { body: [{ ...part, versions: 2 }] },
    [versionsUrl]: {
      body: [
        version,
        { ...version, author: "bia", reason: "Corrigir o contrato." },
      ],
    },
  });
  navigate("#/a/servicos/time%2Fprojeto");
  render(<App />);
  openDetails((await screen.findByText("Versões (2)")).closest("details")!);
  const human = (await screen.findByText("Versão 2")).closest("details")!;
  openDetails(human);
  expect(within(human).getByText("bia")).toBeInTheDocument();
  expect(within(human).getByText("Corrigir o contrato.")).toBeInTheDocument();
  expect(within(human).queryByText("agente de notas")).not.toBeInTheDocument();
  const agent = screen.getByText("Versão 1").closest("details")!;
  openDetails(agent);
  expect(within(agent).getByText("agente de notas")).toBeInTheDocument();
  expect(
    within(agent).queryByText("Corrigir o contrato."),
  ).not.toBeInTheDocument();
});

test("Restaurar: envia versão, motivo e base; oculta ação na atual e na remoção", async () => {
  const replies = {
    [currentUrl]: { body: [{ ...part, versions: 3 }] },
    [versionsUrl]: {
      body: [
        version,
        {
          ...version,
          removed: true,
          title: null,
          description: null,
          state: null,
        },
        version,
      ],
    },
    [`POST ${partUrl}/restore`]: { body: { ok: true } },
  };
  const fetch = mockApi(replies);
  navigate("#/a/servicos/time%2Fprojeto");
  render(<App />);
  openDetails((await screen.findByText("Versões (3)")).closest("details")!);
  await screen.findByText("Versão 3");
  for (const number of [1, 2, 3])
    openDetails(screen.getByText(`Versão ${number}`).closest("details")!);
  expect(
    within(screen.getByText("Versão 3").closest("details")!).queryByRole(
      "button",
    ),
  ).not.toBeInTheDocument();
  expect(
    within(screen.getByText("Versão 2").closest("details")!).queryByRole(
      "button",
    ),
  ).not.toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("button", { name: "Restaurar esta versão" }),
  );
  const restore = screen.getByRole("button", {
    name: "Restaurar",
  });
  expect(restore).toBeDisabled();
  changeField("Motivo", "Retomar o conteúdo correto.");
  replies[currentUrl] = { body: [{ ...part, versions: 4 }] };
  fireEvent.click(restore);
  await screen.findByText("Versões (4)");
  const writes = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe(`${partUrl}/restore`);
  expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
    version: 1,
    reason: "Retomar o conteúdo correto.",
    base: 3,
  });
});

test("Remover: confirmação, motivo, histórico e acesso direto à parte removida", async () => {
  const removed = {
    ...version,
    removed: true,
    title: null,
    description: null,
    state: null,
    evidence: null,
    author: "ana",
    reason: "Parte duplicada.",
  };
  const replies: Record<string, Reply> = {
    [currentUrl]: { body: [part] },
    [versionsUrl]: { body: [version, version, version, version, removed] },
    [`DELETE ${partUrl}`]: { body: { ok: true } },
  };
  const fetch = mockApi(replies);
  navigate("#/a/servicos/time%2Fprojeto");
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Remover parte" }));
  expect(
    screen.getByText(
      "Confirma a remoção desta parte? O histórico será preservado.",
    ),
  ).toBeInTheDocument();
  const confirm = screen.getByRole("button", { name: "Confirmar remoção" });
  expect(confirm).toBeDisabled();
  expect(fetch.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(
    false,
  );
  changeField("Motivo", "Parte duplicada.");
  replies[currentUrl] = { status: 404, body: {} };
  fireEvent.click(confirm);
  await screen.findByRole("heading", {
    name: "Esta parte foi removida por ana",
  });
  const writes = fetch.mock.calls.filter(
    ([, init]) => init?.method === "DELETE",
  );
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe(partUrl);
  expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
    reason: "Parte duplicada.",
    base: 4,
  });
  const heading = screen.getByRole("heading", {
    name: "Esta parte foi removida por ana",
  });
  expect(
    within(heading.parentElement!).getByText("Parte duplicada."),
  ).toBeInTheDocument();
  expect(heading.parentElement!.querySelector("time")).toHaveAttribute(
    "datetime",
    part.written_at,
  );
  expect(
    screen.queryByRole("button", { name: "Editar" }),
  ).not.toBeInTheDocument();
  const previous = screen.getByText("Versão 4").closest("details")!;
  openDetails(previous);
  expect(
    within(previous).getByRole("button", { name: "Restaurar" }),
  ).toBeInTheDocument();
  for (const response of [
    { status: 404, body: {} },
    { body: [{ ...part, repository: "time/outro" }] },
  ]) {
    cleanup();
    navigate("#/a/servicos/time%2Fprojeto");
    mockApi({ ...replies, [currentUrl]: response });
    render(<App />);
    const removedHeading = await screen.findByRole("heading", {
      name: "Esta parte foi removida por ana",
    });
    expect(
      within(removedHeading.parentElement!).getByText("Parte duplicada."),
    ).toBeInTheDocument();
  }
  cleanup();
  navigate("#/a/servicos/time%2Fprojeto");
  replies[currentUrl] = { body: [part] };
  replies[`DELETE ${partUrl}`] = { status: 409, body: {} };
  const conflictFetch = mockApi(replies);
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Remover parte" }));
  changeField("Motivo", "Parte duplicada.");
  expect(
    screen.getByRole("button", { name: "Confirmar remoção" }),
  ).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Confirmar remoção" }));
  await screen.findByText("A parte mudou enquanto você editava.");
  replies[currentUrl] = { status: 404, body: {} };
  fireEvent.click(screen.getByRole("button", { name: "Ver a versão nova" }));
  await screen.findByRole("heading", {
    name: "Esta parte foi removida por ana",
  });
  expect(screen.getByRole("textbox", { name: "Motivo" })).toHaveValue(
    "Parte duplicada.",
  );
  expect(
    screen.getByRole("button", { name: "Confirmar remoção" }),
  ).toBeDisabled();
  expect(
    screen.queryByRole("button", { name: "Remover parte" }),
  ).not.toBeInTheDocument();
  fireEvent.submit(screen.getByRole("form", { name: "Remover parte" }));
  expect(
    conflictFetch.mock.calls.filter(([, init]) => init?.method === "DELETE"),
  ).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Cancelar" }));
  const restorable = screen.getByText("Versão 4").closest("details")!;
  openDetails(restorable);
  fireEvent.click(
    within(restorable).getByRole("button", { name: "Restaurar" }),
  );
  changeField("Motivo", "Recuperar a parte.");
  expect(
    within(screen.getByRole("form", { name: "Restaurar versão" })).getByRole(
      "button",
      { name: "Restaurar" },
    ),
  ).toBeEnabled();
});

test("Início: marca somente partes que reescreveram uma correção de pessoa", async () => {
  navigate("#/inicio");
  mockApi({
    "/api/tasks": { body: [] },
    "/api/memory/rounds/last": {
      body: {
        at: part.written_at,
        records: 0,
        parts: [
          {
            repository,
            slug: "corrigida",
            title: "Parte corrigida",
            new: false,
            overwrote_person: true,
          },
          {
            repository,
            slug: "nova",
            title: "Parte nova",
            new: true,
            overwrote_person: false,
          },
          {
            repository,
            slug: "removida",
            title: null,
            new: false,
            overwrote_person: true,
          },
        ],
      },
    },
    [currentUrl]: { status: 404, body: {} },
    "/api/memory/records": { body: [] },
  });
  render(<App />);
  const block = within(
    await screen.findByRole("region", {
      name: "Última rodada do agente de notas",
    }),
  );
  const changed = (
    await block.findByRole("link", { name: /Parte corrigida/ })
  ).closest("li")!;
  expect(
    within(changed).getByText("reescreveu uma correção de pessoa"),
  ).toBeInTheDocument();
  const added = block.getByRole("link", { name: /Parte nova/ }).closest("li")!;
  expect(
    within(added).queryByText("reescreveu uma correção de pessoa"),
  ).not.toBeInTheDocument();
  expect(
    within(
      block.getByText("removida", { selector: "div" }).closest("li")!,
    ).getByText("reescreveu uma correção de pessoa"),
  ).toBeInTheDocument();
});

test("Textos: telas carregam em português do Brasil", async () => {
  for (const [hash, endpoint] of [
    ["#/inicio", "/api/memory/rounds/last"],
    ["#/tarefas", "/api/tasks"],
    ["#/t/t1", "/api/tasks/t1"],
    ["#/assuntos", "/api/memory/index"],
    ["#/a/servicos/time%2Fprojeto", currentUrl],
    ["#/a/servicos/time%2Fprojeto", versionsUrl],
    ["#/fichas", "/api/memory/records"],
    ["#/f/time/projeto/12", "/api/memory/records/time/projeto/12"],
    ["#/busca/contrato", "/api/search?q=contrato"],
    ["#/", "/api/me"],
  ]) {
    cleanup();
    navigate(hash);
    const fetch = vi.fn((url: string) =>
      url === "/api/me" && endpoint !== "/api/me"
        ? Promise.resolve(new Response(JSON.stringify({ login: "ana" })))
        : url === currentUrl && endpoint === versionsUrl
          ? Promise.resolve(new Response("{}", { status: 404 }))
          : new Promise<Response>(() => {}),
    );
    vi.stubGlobal("fetch", fetch);
    render(<App />);
    await waitFor(() =>
      expect(fetch.mock.calls.some(([url]) => url === endpoint)).toBe(true),
    );
    expect(screen.getAllByRole("status").length).toBeGreaterThan(0);
    for (const status of screen.getAllByRole("status"))
      expect(status).toHaveTextContent("Carregando…");
    expect(screen.queryByText("A carregar…")).not.toBeInTheDocument();
  }
});
