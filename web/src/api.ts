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

export type RecordLink = { repository: string; issue: number; title: string };
export type RecordItem = RecordLink & {
  pr_number: number | null;
  closed_at: string;
};
export type MemoryRecord = RecordLink & {
  pr_number: number | null;
  request: string;
  cause: string;
  change: string;
  review: string;
  files: string[];
};
export type SubjectItem = {
  repository: string;
  slug: string;
  title: string;
  description: string;
  written_at: string;
  versions: number;
  records: number;
};
export type SubjectPart = Omit<SubjectItem, "records"> & {
  state: string;
  evidence: string;
  issues: string[];
  records: RecordLink[];
};
export type SubjectVersion = {
  title: string | null;
  description: string | null;
  state: string | null;
  evidence: string | null;
  written_at: string;
  removed: boolean;
  author: string | null;
  reason: string | null;
};
export type LastRound = {
  at: string;
  records: number;
  parts: {
    repository: string;
    slug: string;
    title: string | null;
    new: boolean;
    overwrote_person: boolean;
  }[];
};
export type SearchResult = {
  tasks: Task[];
  parts: SubjectItem[];
  records: RecordItem[];
};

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
