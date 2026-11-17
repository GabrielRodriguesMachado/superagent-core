import { useState } from "react";
import type { SubjectPart, SubjectVersion } from "./api";
import { Differences } from "./Differences";

export type MemoryAction =
  | { kind: "edit"; base: number; part: SubjectPart }
  | { kind: "restore"; base: number; version: number }
  | { kind: "remove"; base: number };

const fields = [
  ["title", "Título", 80],
  ["description", "Descrição", 200],
  ["state", "Estado", 1000],
  ["reason", "Motivo", 200],
] as const;
const length = (text: string) => [...text].length;

export function PartAction({
  action,
  url,
  onClose,
  onRefresh,
  onUnauthorized,
}: {
  action: MemoryAction;
  url: string;
  onClose: () => void;
  onRefresh: () => void;
  onUnauthorized: () => void;
}) {
  const [values, setValues] = useState({
    title: action.kind === "edit" ? action.part.title : "",
    description: action.kind === "edit" ? action.part.description : "",
    state: action.kind === "edit" ? action.part.state : "",
    reason: "",
  });
  const [base, setBase] = useState(action.base);
  const [before, setBefore] = useState<
    Pick<SubjectVersion, "title" | "description" | "state" | "removed">
  >(
    action.kind === "edit"
      ? { ...action.part, removed: false }
      : { title: null, description: null, state: null, removed: false },
  );
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<"conflict" | "save" | "read" | null>(null);
  const visibleFields = fields.filter(
    ([key]) => action.kind === "edit" || key === "reason",
  );
  const invalid = visibleFields.some(
    ([key, , limit]) => !values[key].trim() || length(values[key]) > limit,
  );
  const unchanged =
    action.kind === "edit" &&
    (["title", "description", "state"] as const).every(
      (key) => values[key] === before[key],
    );
  const disabled =
    pending ||
    invalid ||
    unchanged ||
    (action.kind !== "restore" && before.removed);

  async function save() {
    if (disabled) return;
    setPending(true);
    setError(null);
    try {
      const response = await fetch(
        url + (action.kind === "restore" ? "/restore" : ""),
        {
          method:
            action.kind === "edit"
              ? "PUT"
              : action.kind === "restore"
                ? "POST"
                : "DELETE",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ...(action.kind === "edit" ? values : { reason: values.reason }),
            ...(action.kind === "restore" ? { version: action.version } : {}),
            base,
          }),
        },
      );
      if (response.status === 401) onUnauthorized();
      if (!response.ok) {
        setError(response.status === 409 ? "conflict" : "save");
        return;
      }
      onClose();
      onRefresh();
    } catch {
      setError("save");
    } finally {
      setPending(false);
    }
  }

  async function viewNew() {
    setPending(true);
    try {
      const response = await fetch(`${url}/versions`);
      if (response.status === 401) onUnauthorized();
      if (!response.ok) throw new Error();
      const versions: SubjectVersion[] = await response.json();
      setBefore(versions[versions.length - 1]);
      setBase(versions.length);
      setError(null);
      onRefresh();
    } catch {
      setError("read");
    } finally {
      setPending(false);
    }
  }

  return (
    <form
      className="part-form"
      aria-label={
        action.kind === "edit"
          ? "Editar parte"
          : action.kind === "restore"
            ? "Restaurar versão"
            : "Remover parte"
      }
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <h2>
        {action.kind === "edit"
          ? "Editar parte"
          : action.kind === "restore"
            ? `Restaurar versão ${action.version}`
            : "Remover parte"}
      </h2>
      {action.kind === "remove" && (
        <p>Confirma a remoção desta parte? O histórico será preservado.</p>
      )}
      {visibleFields.map(([key, label, limit]) => (
        <div className="form-field" key={key}>
          <label htmlFor={`part-${key}`}>{label}</label>
          <textarea
            id={`part-${key}`}
            value={values[key]}
            rows={key === "state" ? 8 : 2}
            required
            disabled={pending}
            aria-describedby={`count-${key}`}
            onChange={(event) =>
              setValues({ ...values, [key]: event.target.value })
            }
          />
          <small id={`count-${key}`}>
            {length(values[key])} / {limit}
          </small>
        </div>
      ))}
      {action.kind === "edit" && (
        <section aria-label="Prévia">
          <h3>Prévia</h3>
          <Differences before={before} after={values} />
        </section>
      )}
      {action.kind !== "restore" && before.removed && (
        <p>Esta parte foi removida. Restaure uma versão pelo histórico.</p>
      )}
      {error === "conflict" && (
        <div role="alert">
          <p>A parte mudou enquanto você editava.</p>
          <button
            type="button"
            disabled={pending}
            onClick={() => void viewNew()}
          >
            Ver a versão nova
          </button>
        </div>
      )}
      {error === "save" && (
        <div role="alert">
          <p>Não foi possível salvar.</p>
          <button type="button" disabled={disabled} onClick={() => void save()}>
            Tentar de novo
          </button>
        </div>
      )}
      {error === "read" && (
        <div role="alert">
          <p>Não foi possível ler os dados.</p>
          <button
            type="button"
            disabled={pending}
            onClick={() => void viewNew()}
          >
            Tentar de novo
          </button>
        </div>
      )}
      <div className="part-actions">
        <button className="button primary" disabled={disabled}>
          {action.kind === "edit"
            ? "Salvar"
            : action.kind === "restore"
              ? "Restaurar"
              : "Confirmar remoção"}
        </button>
        <button
          className="button"
          type="button"
          disabled={pending}
          onClick={onClose}
        >
          Cancelar
        </button>
      </div>
    </form>
  );
}
