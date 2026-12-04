import { createHmac } from "node:crypto";
import type { BbPluginApi } from "@get-bb/plugin-sdk";

export default async function plugin(bb: BbPluginApi) {
  const settings = bb.settings.define({
    url: { type: "string", label: "Endereço do núcleo", default: "" },
    secret: { type: "string", label: "Segredo de assinatura", secret: true },
    projects: { type: "string", label: "IDs dos projetos do BB", default: "" },
  });

  async function sendNotice(url: string, secret: string, body: string, notice: string) {
    const signature = createHmac("sha256", secret).update(body).digest("hex");
    try {
      const response = await fetch(url, {
        method: "POST",
        body,
        headers: {
          "Content-Type": "application/json",
          "X-Superagent-Signature-256": `sha256=${signature}`,
        },
        redirect: "manual",
        signal: AbortSignal.timeout(5_000),
      });
      if (response.status !== 202) {
        bb.log.warn(`${notice}: HTTP ${response.status}`);
      }
    } catch (error) {
      const name = error instanceof Error ? error.name : "Error";
      bb.log.warn(`${notice}: ${name}`);
    }
  }

  for (const event of ["thread.idle", "thread.failed", "interaction.pending"] as const) {
    bb.events.on(event, async ({ thread }) => {
      const { url, secret, projects } = await settings.get();
      const projectIds = projects?.split(",").map((project) => project.trim());
      if (!url || !secret || !thread.projectId || !projectIds?.includes(thread.projectId)) {
        return;
      }

      const body = JSON.stringify({ thread_id: thread.id, event });
      await sendNotice(url, secret, body, `${event} (${thread.id})`);
    });
  }

  bb.background.schedule("heartbeat", "* * * * *", async () => {
    const { url, secret } = await settings.get();
    if (!url || !secret) {
      return;
    }

    await sendNotice(url, secret, '{"event":"heartbeat"}', "heartbeat");
  });
}
