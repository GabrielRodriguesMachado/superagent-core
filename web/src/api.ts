import { useEffect, useState } from "react";

export type Stage =
  "plan_pending" | "pr_open" | "working" | "merged" | "closed";
export type Task = {
  id: string;
  title: string;
  repository: string;
  issue: number;
  requester: string;
  created_at: string;
  closed_at: string | null;
  closed_reason: string | null;
  pr_number: number | null;
  stage: Stage;
};
export type TaskEvent = {
  plan_approval: boolean;
  kind: string;
  author: string;
  title: string;
  body: string;
  created_at: string;
};
export type Plan = {
  revision: number;
  plan: string;
  approval_state: string | null;
  approver: string | null;
};
export type TaskDetail = Task & { events: TaskEvent[]; plans: Plan[] };

type Reading<T> =
  | { status: "loading" }
  | { status: "error"; code: number }
  | { status: "ready"; data: T };

export function useRead<T>(url: string, onUnauthorized?: () => void) {
  const [reading, setReading] = useState<Reading<T>>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setReading({ status: "loading" });
    async function read() {
      try {
        const response = await fetch(url, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (!response.ok) {
          setReading({ status: "error", code: response.status });
          if (response.status === 401) onUnauthorized?.();
          return;
        }
        const data: T = await response.json();
        if (!controller.signal.aborted) setReading({ status: "ready", data });
      } catch {
        if (!controller.signal.aborted)
          setReading({ status: "error", code: 0 });
      }
    }
    void read();
    return () => controller.abort();
  }, [url, attempt, onUnauthorized]);
  return { reading, retry: () => setAttempt((value) => value + 1) };
}
