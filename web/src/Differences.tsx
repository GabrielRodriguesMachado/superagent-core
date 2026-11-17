import type { ReactNode } from "react";
import type { SubjectVersion } from "./api";

export const sentences = (text: string) =>
  text.split(/(?<=\.) /).filter(Boolean);

type Edit = { kind: "same" | "removed" | "added"; text: string };

function align(before: string[], after: string[]): Edit[] {
  const lengths = Array.from(
    { length: before.length + 1 },
    () => new Uint32Array(after.length + 1),
  );
  for (let i = before.length - 1; i >= 0; i--)
    for (let j = after.length - 1; j >= 0; j--)
      lengths[i][j] =
        before[i] === after[j]
          ? lengths[i + 1][j + 1] + 1
          : Math.max(lengths[i + 1][j], lengths[i][j + 1]);
  const edits: Edit[] = [];
  let i = 0,
    j = 0;
  while (i < before.length || j < after.length) {
    if (i < before.length && j < after.length && before[i] === after[j]) {
      edits.push({ kind: "same", text: before[i++] });
      j++;
    } else if (
      i < before.length &&
      (j === after.length || lengths[i + 1][j] >= lengths[i][j + 1])
    ) {
      edits.push({ kind: "removed", text: before[i++] });
    } else {
      edits.push({ kind: "added", text: after[j++] });
    }
  }
  return edits;
}

function Line({
  kind,
  children,
}: {
  kind: "added" | "removed";
  children: ReactNode;
}) {
  return (
    <div className={`diff-line ${kind}`}>
      <span>{kind === "added" ? "+" : "−"}</span>
      <div>{children}</div>
    </div>
  );
}

function WordPair({ before, after }: { before: string; after: string }) {
  const edits = align(
    before.match(/\S+\s*/g) || [],
    after.match(/\S+\s*/g) || [],
  );
  return (
    <>
      <Line kind="removed">
        {edits
          .filter((edit) => edit.kind !== "added")
          .map((edit, i) =>
            edit.kind === "removed" ? (
              <del key={i}>{edit.text}</del>
            ) : (
              edit.text
            ),
          )}
      </Line>
      <Line kind="added">
        {edits
          .filter((edit) => edit.kind !== "removed")
          .map((edit, i) =>
            edit.kind === "added" ? <ins key={i}>{edit.text}</ins> : edit.text,
          )}
      </Line>
    </>
  );
}

function similarity(before: string, after: string) {
  const words = new Set(before.toLowerCase().split(/\s+/));
  const next = after.toLowerCase().split(/\s+/);
  return (
    next.filter((word) => words.has(word)).length /
    Math.max(words.size, next.length)
  );
}

function StateDiff({ before, after }: { before: string; after: string }) {
  const groups: Edit[][] = [];
  for (const edit of align(sentences(before), sentences(after))) {
    const last = groups.at(-1);
    if (last && (last[0].kind === "same") === (edit.kind === "same"))
      last.push(edit);
    else groups.push([edit]);
  }
  return groups.map((group, index) => {
    if (group[0].kind === "same")
      return (
        <details className="unchanged" key={index}>
          <summary>
            {group.length}{" "}
            {group.length === 1 ? "frase igual" : "frases iguais"}
          </summary>
          {group.map((edit, i) => (
            <p key={i}>{edit.text}</p>
          ))}
        </details>
      );
    const removed = group.filter((edit) => edit.kind === "removed");
    const additions = group
      .filter((edit) => edit.kind === "added")
      .map((edit, i) => {
        let best = -1,
          score = 0.5;
        removed.forEach((old, j) => {
          const value = similarity(old.text, edit.text);
          if (value >= score) {
            best = j;
            score = value;
          }
        });
        if (best < 0)
          return (
            <Line kind="added" key={i}>
              {edit.text}
            </Line>
          );
        return (
          <WordPair
            key={i}
            before={removed.splice(best, 1)[0].text}
            after={edit.text}
          />
        );
      });
    return (
      <div key={index}>
        {additions}
        {removed.map((edit, i) => (
          <Line kind="removed" key={i}>
            {edit.text}
          </Line>
        ))}
      </div>
    );
  });
}

export function Differences({
  before,
  after,
}: {
  before?: Pick<SubjectVersion, "title" | "description" | "state">;
  after: Pick<SubjectVersion, "title" | "description" | "state">;
}) {
  if (!before)
    return (
      <div className="state-text">
        <p className="muted">Primeiro texto</p>
        {sentences(after.state ?? "").map((text, i) => (
          <p key={i}>{text}</p>
        ))}
      </div>
    );
  return (
    <div className="differences">
      {(
        [
          ["title", "Título"],
          ["description", "Descrição"],
        ] as const
      ).map(
        ([field, label]) =>
          before[field] !== after[field] && (
            <section key={field}>
              <h3>{label}</h3>
              <WordPair
                before={before[field] ?? ""}
                after={after[field] ?? ""}
              />
            </section>
          ),
      )}
      <StateDiff before={before.state ?? ""} after={after.state ?? ""} />
    </div>
  );
}
