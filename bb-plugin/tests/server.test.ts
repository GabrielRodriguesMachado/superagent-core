import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { afterEach, expect, it, vi } from "vitest";
import plugin from "../server.js";

const url = "https://superagent.example.invalid/bb";
const secret = "test-secret";
const signature = "sha256=8a021ce57775c59fc81aabf98fccad5e569b664df6d6e5ecd12e42b79dc8b669";
const heartbeatSignature = "sha256=bb4bed31741caeb4538290ff27ecc2a19c8f8e6ece0495fc9ca8613875642308";
const project = "project-example";
const otherProject = "project-other";
const threadId = "thread-example";
const events = {
  "thread.idle": { lastAssistantText: "Resultado fictício" },
  "thread.failed": { error: "Falha fictícia" },
  "interaction.pending": { interaction: { id: "card-example" } },
};

type Event = keyof typeof events;
type Handler = (payload: (typeof events)[Event] & {
  thread: { id: string; projectId: string };
}) => Promise<void>;

async function setup(overrides: { url?: string; secret?: string; projects?: string } = {}) {
  const settings = { url, secret, projects: project, ...overrides };
  const on = vi.fn<(event: Event, handler: Handler) => void>();
  const schedule = vi.fn<BbPluginApi["background"]["schedule"]>();
  const warn = vi.fn<(message: string) => void>();
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 202 }));
  vi.stubGlobal("fetch", fetchMock);

  await plugin({
    events: { on },
    background: { schedule },
    settings: { define: () => ({ get: async () => ({ ...settings }) }) },
    log: { warn },
  } as unknown as BbPluginApi);

  async function emit(event: Event, projectId = project, id = threadId) {
    const handlers = on.mock.calls.filter(([registered]) => registered === event);
    expect(handlers).toHaveLength(1);
    await handlers[0][1]({ ...events[event], thread: { id, projectId } });
  }

  async function heartbeat() {
    await schedule.mock.calls[0][2]();
  }

  return { emit, heartbeat, fetchMock, schedule, settings, warn };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each(Object.keys(events) as Event[])("envia um POST para %s", async (event) => {
  const { emit, fetchMock, warn } = await setup();
  const id = `thread-${event}`;
  await emit(event, project, id);

  expect(fetchMock).toHaveBeenCalledExactlyOnceWith(url, {
    method: "POST",
    body: `{"thread_id":"${id}","event":"${event}"}`,
    headers: {
      "Content-Type": "application/json",
      "X-Superagent-Signature-256": expect.stringMatching(/^sha256=[0-9a-f]{64}$/),
    },
    redirect: "manual",
    signal: expect.any(AbortSignal),
  });
  expect(warn).not.toHaveBeenCalled();
});

it("confere a assinatura com o vetor HMAC", async () => {
  const { emit, fetchMock } = await setup();
  await emit("thread.idle");

  expect(fetchMock.mock.calls[0][1]?.headers).toHaveProperty("X-Superagent-Signature-256", signature);
});

it("ignora um projeto fora da lista", async () => {
  const { emit, fetchMock } = await setup();
  await emit("thread.idle", otherProject);

  expect(fetchMock).not.toHaveBeenCalled();
});

it("aceita os dois projetos da lista com espaços", async () => {
  const { emit, fetchMock } = await setup({ projects: ` ${project} , ${otherProject} ` });
  await emit("thread.idle", project);
  expect(fetchMock).toHaveBeenCalledTimes(1);

  await emit("thread.idle", otherProject);
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it.each([
  ["URL vazia", { url: "" }],
  ["segredo ausente", { secret: undefined }],
  ["segredo vazio", { secret: "" }],
  ["lista vazia", { projects: "" }],
] as const)("ignora o evento com %s", async (_description, overrides) => {
  const { emit, fetchMock } = await setup(overrides);
  await emit("thread.idle");

  expect(fetchMock).not.toHaveBeenCalled();
});

it.each([500, 302, 200])("registra HTTP %i sem repetir o POST", async (status) => {
  const { emit, fetchMock, warn } = await setup();
  fetchMock.mockResolvedValueOnce(new Response(`${secret} ${signature}`, { status }));

  await expect(emit("thread.failed")).resolves.toBeUndefined();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(warn.mock.calls).toEqual([[`thread.failed (${threadId}): HTTP ${status}`]]);
});

it("registra erro de rede sem repetir o POST", async () => {
  const { emit, fetchMock, warn } = await setup();
  fetchMock.mockRejectedValueOnce(new TypeError(`${secret} ${signature}`));

  await expect(emit("thread.failed")).resolves.toBeUndefined();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(warn.mock.calls).toEqual([[`thread.failed (${threadId}): TypeError`]]);
});

it("interrompe o POST aos cinco segundos sem repetir", async () => {
  vi.useFakeTimers();
  vi.spyOn(AbortSignal, "timeout").mockImplementation((milliseconds) => {
    const controller = new AbortController();
    setTimeout(() => controller.abort(new DOMException(`${secret} ${signature}`, "TimeoutError")), milliseconds);
    return controller.signal;
  });

  const { emit, fetchMock, warn } = await setup();
  fetchMock.mockImplementationOnce(async (_input, init) => new Promise((_resolve, reject) => {
    const signal = init?.signal;
    signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));

  const completion = emit("interaction.pending");
  await vi.advanceTimersByTimeAsync(4_999);
  expect(warn).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  expect(warn.mock.calls).toEqual([[`interaction.pending (${threadId}): TimeoutError`]]);
  await expect(completion).resolves.toBeUndefined();
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("lê a configuração nova no segundo evento", async () => {
  const { emit, fetchMock, settings } = await setup();
  await emit("thread.idle", project);

  const nextUrl = "https://other.example.invalid/bb";
  Object.assign(settings, { url: nextUrl, secret: "next-test-secret", projects: otherProject });
  await emit("thread.idle", otherProject);

  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(fetchMock.mock.calls.map(([address]) => address)).toEqual([url, nextUrl]);
  expect(fetchMock.mock.calls[1][1]?.headers).toHaveProperty(
    "X-Superagent-Signature-256",
    "sha256=911b4123f8b48539b92c7e1175f62402d901afd287a994bbebf7db9e27ae12e6",
  );
});

it("registra uma agenda de sinal de vida por minuto", async () => {
  const { schedule, fetchMock } = await setup({ url: "", secret: undefined });

  expect(schedule).toHaveBeenCalledExactlyOnceWith("heartbeat", "* * * * *", expect.any(Function));
  expect(fetchMock).not.toHaveBeenCalled();
});

it("envia um sinal de vida assinado com a lista de projetos vazia", async () => {
  const timeout = vi.spyOn(AbortSignal, "timeout");
  const { heartbeat, fetchMock, warn } = await setup({ projects: "" });

  await heartbeat();

  expect(timeout).toHaveBeenCalledExactlyOnceWith(5_000);
  expect(fetchMock).toHaveBeenCalledExactlyOnceWith(url, {
    method: "POST",
    body: '{"event":"heartbeat"}',
    headers: {
      "Content-Type": "application/json",
      "X-Superagent-Signature-256": heartbeatSignature,
    },
    redirect: "manual",
    signal: timeout.mock.results[0].value,
  });
  expect(warn).not.toHaveBeenCalled();
});

it.each([
  ["URL ausente", { url: undefined }],
  ["URL vazia", { url: "" }],
  ["segredo ausente", { secret: undefined }],
  ["segredo vazio", { secret: "" }],
] as const)("ignora o sinal de vida com %s", async (_description, overrides) => {
  const { heartbeat, fetchMock, warn } = await setup(overrides);

  await heartbeat();

  expect(fetchMock).not.toHaveBeenCalled();
  expect(warn).not.toHaveBeenCalled();
});

it("lê a URL e o segredo novos no segundo sinal de vida", async () => {
  const { heartbeat, fetchMock, settings } = await setup();
  await heartbeat();

  const nextUrl = "https://other.example.invalid/bb";
  Object.assign(settings, { url: nextUrl, secret: "next-test-secret" });
  await heartbeat();

  expect(fetchMock.mock.calls.map(([address]) => address)).toEqual([url, nextUrl]);
  expect(fetchMock.mock.calls[1][1]?.headers).toHaveProperty(
    "X-Superagent-Signature-256",
    "sha256=6404e2ceb47236ab05e9690bd6e737ddcc6d0bb977f8a2db6199b817f2485838",
  );
});

it.each([
  ["HTTP 200", () => Promise.resolve(new Response(`${secret} ${heartbeatSignature}`, { status: 200 }))],
  ["TypeError", () => Promise.reject(new TypeError(`${secret} ${heartbeatSignature}`))],
  ["TimeoutError", () => Promise.reject(new DOMException(`${secret} ${heartbeatSignature}`, "TimeoutError"))],
] as const)("registra %s e volta a enviar no próximo disparo", async (reason, send) => {
  const { heartbeat, fetchMock, warn } = await setup();
  fetchMock.mockImplementationOnce(send);

  await heartbeat();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(warn.mock.calls).toEqual([[`heartbeat: ${reason}`]]);

  await heartbeat();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(warn).toHaveBeenCalledTimes(1);
});
