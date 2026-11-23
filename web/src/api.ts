import { useCallback, useEffect, useState } from "react";

export type Stage =
  | "queued"
  | "plan_pending"
  | "pr_open"
  | "awaiting_reply"
  | "working"
  | "merged"
  | "closed";
export type Task = {
  id: string | null;
  title: string;
  repository: string;
  channel: "github" | "page";
  issue: number | null;
  requester: string;
  created_at: string;
  closed_at: string | null;
  closed_reason: string | null;
  pr_number: number | null;
  stage: Stage;
  unseen: boolean;
};
export type LinearCard = {
  identifier: string;
  url: string;
} & (
  | { read: true; title: string; state: string }
  | { read: false }
);
export type TaskEvent = {
  plan_approval: boolean;
  kind: string;
  author: string;
  title: string;
  body: string;
  created_at: string;
  cards?: LinearCard[];
};
export type Plan = {
  revision: number;
  plan: string;
  approval_state: string | null;
  approver: string | null;
};
export type TaskDetail = Task & {
  id: string;
  can_act: boolean;
  following: boolean;
  events: TaskEvent[];
  plans: Plan[];
};
export type FollowedTask = Task & {
  id: string;
  needs_you: boolean;
  last_activity_at: string;
};

export type ConversationItem = {
  type?: undefined;
  id: string;
  speaker: "person" | "agent";
  text: string;
  created_at: string;
  state: "pending" | "running" | "decided" | "failed";
  action?: "new" | "join" | "follow" | "none" | "answer" | "ask";
  options?: string[];
  cards?: LinearCard[];
  tasks?: Pick<Task, "id" | "title" | "repository" | "stage">[];
};
export type MemoryRequest = {
  id: string;
  type: "memory_request";
  repository: string;
  slug: string;
  title: string;
  instruction: string;
  state: "queued" | "running" | "done" | "failed";
  version: number | null;
  result: string | null;
  error: string | null;
  created_at: string;
};
export type ConversationData = {
  items: (ConversationItem | MemoryRequest)[];
  daily_limit_reached: boolean;
};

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
  lessons: { text: string; date: string; issue_url: string }[];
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

export function useRead<T>(
  url: string,
  onUnauthorized?: () => void,
  interval: number | ((data: T) => number) = 0,
) {
  const [reading, setReading] = useState<Reading<T>>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [refreshError, setRefreshError] = useState(false);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    let failed = false;
    let timer: number | undefined;
    function schedule(delay: number) {
      window.clearInterval(timer);
      timer = window.setInterval(() => {
        if (document.visibilityState === "visible" && !failed) void read();
      }, delay);
    }
    setRefreshError(false);
    setReading((current) =>
      interval && current.status === "ready" ? current : { status: "loading" },
    );
    function fail(code: number) {
      failed = true;
      setRefreshError(true);
      setReading((current) =>
        interval && current.status === "ready"
          ? current
          : { status: "error", code },
      );
    }
    async function read() {
      if (pending) return;
      pending = true;
      try {
        const response = await fetch(url, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (!response.ok) {
          fail(response.status);
          if (response.status === 401) onUnauthorized?.();
          return;
        }
        const data: T = await response.json();
        if (!controller.signal.aborted) {
          setReading({ status: "ready", data });
          if (typeof interval === "function") schedule(interval(data));
        }
      } catch {
        if (!controller.signal.aborted) fail(0);
      } finally {
        pending = false;
      }
    }
    void read();
    if (typeof interval === "number" && interval) schedule(interval);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [url, attempt, onUnauthorized, interval]);
  return {
    reading,
    refreshError,
    retry,
  };
}

export async function post(
  url: string,
  body: object,
  onUnauthorized: () => void,
) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (response.status === 401) onUnauthorized();
  if (!response.ok) throw new Error();
}
