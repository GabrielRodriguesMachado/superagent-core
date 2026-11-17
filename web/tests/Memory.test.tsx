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
  evidence: "superagent/page.py:67",
  written_at: "2026-11-16T12:00:00Z",
  versions: 4,
  issues: ["time/projeto#12"],
  records: [{ repository, issue: 12, title: "Ficha do serviço" }],
};
const task: Task = {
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
  const fetch = vi.fn(async (url: string) => {
    if (url === "/api/me")
      return new Response(JSON.stringify({ login: "ana" }));
    const reply = replies[url];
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

test("Início: leituras independentes, planos, rodada, mapa e quatro fichas", async () => {
  const replies = {
    "/api/tasks": {
      body: [
        task,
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
  expect(
    await within(plans).findByRole("link", { name: /Plano do serviço/ }),
  ).toHaveAttribute("href", "#/t/t1");
  expect(within(plans).queryByText("Em trabalho")).not.toBeInTheDocument();
  const navigation = within(screen.getByRole("navigation"));
  expect(
    navigation.getAllByRole("link").map((link) => link.textContent),
  ).toEqual(["Início", "Tarefas", "Assuntos", "Fichas"]);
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
  const before: SubjectVersion = {
    ...part,
    title: "Título antigo",
    description: "Descrição antiga.",
    state:
      "Frase mantida. Outra frase igual. O serviço usa tokens antigos. Exclusão definitiva.",
    removed: false,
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
  };
  const versionsUrl = "/api/memory/subjects/time/projeto/servicos/versions";
  const fetch = mockApi({
    "/api/memory/subjects/servicos": {
      body: [
        part,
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
  expect(screen.getByRole("list")).toHaveTextContent("Outra ficha");
  fireEvent.change(screen.getByRole("combobox"), {
    target: { value: repository },
  });
  expect(within(table).getAllByRole("row")).toHaveLength(2);
  expect(screen.queryByText("Outra ficha")).not.toBeInTheDocument();
  const link = within(screen.getByRole("list")).getByRole("link", {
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
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/me"]);
  fireEvent.change(screen.getByRole("searchbox"), {
    target: { value: "memória" },
  });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/me"]);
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
