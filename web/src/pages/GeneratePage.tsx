import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, isAbortError } from "../api/client";
import type { Job, JsonObject, Model } from "../api/types";
import { useResource } from "../api/polling";
import { useApp } from "../app/AppState";
import { EmptyState, ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import { JsonEditor, SchemaForm } from "../components/SchemaForm";
import {
  AvailabilityBadge,
  InstallationBadge,
  JobStateBadge,
  MetaBadge,
} from "../components/StatusBadge";
import {
  fieldControlId,
  initialFormState,
  isJsonObject,
  validateForm,
  type FormState,
} from "../lib/schemaForm";
import { formatMib } from "../lib/format";
import { newIdempotencyKey } from "../lib/idempotency";

interface Selection {
  modelId: string;
  version: string;
  modality: string;
}

function emptyForm(): FormState {
  return { values: {}, drafts: {}, parseErrors: {} };
}

export function GeneratePage() {
  const { activeProject } = useApp();
  const [searchParams] = useSearchParams();
  const models = useResource(
    (signal) => api.listModels({ limit: 100, signal }),
    [],
  );
  const assets = useResource(
    (signal) =>
      activeProject === null
        ? Promise.resolve(null)
        : api.listAssets(activeProject.id, { limit: 100, signal }),
    [activeProject?.id],
  );

  const allModels = useMemo(() => models.data?.items ?? [], [models.data]);

  const [selection, setSelection] = useState<Selection | null>(null);
  const [form, setForm] = useState<FormState>(emptyForm);
  const [jsonMode, setJsonMode] = useState(false);
  const [priority, setPriority] = useState<"normal" | "interactive">("normal");
  const [inputIds, setInputIds] = useState<string[]>([]);
  const [showErrors, setShowErrors] = useState(false);
  const [reused, setReused] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [cancelled, setCancelled] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [result, setResult] = useState<Job | null>(null);

  const keyRef = useRef<{ key: string; body: string } | null>(null);
  const pendingRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const initialized = useRef(false);

  useEffect(() => {
    if (initialized.current || allModels.length === 0) return;
    initialized.current = true;
    const requestedId = searchParams.get("model");
    const requestedVersion = searchParams.get("version");
    const requested =
      allModels.find(
        (item) => item.id === requestedId && item.version === requestedVersion,
      ) ??
      allModels.find((item) => item.id === requestedId) ??
      null;
    const target = requested ?? allModels[0];
    if (target === undefined) return;
    let initial: JsonObject | undefined;
    if (requested !== null) {
      const raw = searchParams.get("parameters");
      if (raw !== null) {
        try {
          const parsed: unknown = JSON.parse(raw);
          if (isJsonObject(parsed)) initial = parsed;
        } catch {
          // A malformed link is ignored; the form opens with schema defaults.
        }
      }
    }
    setSelection({
      modelId: target.id,
      version: target.version,
      modality: target.modality,
    });
    setForm(initialFormState(target.input_schema, initial));
    setReused(initial !== undefined);
  }, [allModels, searchParams]);

  const model: Model | null =
    selection === null
      ? null
      : (allModels.find(
          (item) =>
            item.id === selection.modelId && item.version === selection.version,
        ) ?? null);

  const validationErrors = useMemo(
    () =>
      model === null
        ? {}
        : validateForm(model.input_schema, form),
    [model, form],
  );
  const visibleErrors = showErrors ? validationErrors : form.parseErrors;
  const hasErrors = Object.keys(validationErrors).length > 0;

  const applySelection = (target: Model, initial?: JsonObject) => {
    setSelection({
      modelId: target.id,
      version: target.version,
      modality: target.modality,
    });
    setForm(initialFormState(target.input_schema, initial));
    setJsonMode(false);
    setShowErrors(false);
    setReused(initial !== undefined);
    setResult(null);
    setError(null);
    setCancelled(false);
    keyRef.current = null;
  };

  const onModalityChange = (next: string) => {
    const first = allModels.find((item) => item.modality === next);
    if (first) applySelection(first);
  };

  const onModelChange = (nextId: string) => {
    const first = allModels.find((item) => item.id === nextId);
    if (first) applySelection(first);
  };

  const onVersionChange = (nextVersion: string) => {
    if (selection === null) return;
    const target = allModels.find(
      (item) => item.id === selection.modelId && item.version === nextVersion,
    );
    if (target) applySelection(target);
  };

  const toggleJsonMode = (next: boolean) => {
    if (model === null) return;
    if (next) {
      setForm({
        ...form,
        drafts: {
          ...form.drafts,
          "": JSON.stringify(form.values, null, 2),
        },
        parseErrors: { ...form.parseErrors },
      });
      setJsonMode(true);
      return;
    }
    try {
      const parsed: unknown = JSON.parse(form.drafts[""] ?? "");
      if (!isJsonObject(parsed)) {
        throw new Error("not an object");
      }
      setForm(initialFormState(model.input_schema, parsed));
      setJsonMode(false);
    } catch {
      setForm({
        ...form,
        parseErrors: {
          ...form.parseErrors,
          "": "Enter a valid JSON object before leaving the JSON editor.",
        },
      });
    }
  };

  const updateJsonDraft = (text: string) => {
    const next: FormState = {
      ...form,
      drafts: { ...form.drafts, "": text },
      parseErrors: { ...form.parseErrors },
    };
    if (text.trim() === "") {
      delete next.parseErrors[""];
      next.values = {};
    } else {
      try {
        const parsed: unknown = JSON.parse(text);
        if (!isJsonObject(parsed)) {
          next.parseErrors[""] = "Parameters must be a JSON object.";
        } else {
          delete next.parseErrors[""];
          next.values = parsed;
        }
      } catch {
        next.parseErrors[""] = "Enter valid JSON.";
      }
    }
    setForm(next);
  };

  const focusFirstError = (errors: Record<string, string>) => {
    const first = Object.keys(errors)[0];
    if (first === undefined) return;
    const id = first === "" ? "parameters-json" : fieldControlId("parameters", first);
    document.getElementById(id)?.focus();
  };

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (model === null || activeProject === null || pendingRef.current) return;
    const errors = validateForm(model.input_schema, form);
    if (Object.keys(errors).length > 0) {
      setShowErrors(true);
      focusFirstError(errors);
      return;
    }
    setShowErrors(false);
    const payload = {
      project_id: activeProject.id,
      model: { id: model.id, version: model.version },
      parameters: form.values,
      priority,
      ...(inputIds.length > 0 ? { input_asset_ids: inputIds } : {}),
    };
    const body = JSON.stringify(payload);
    // A retry of the exact same request keeps the key; editing the parameters
    // produces a new key so a corrected submission is not a conflict.
    const key =
      keyRef.current !== null && keyRef.current.body === body
        ? keyRef.current.key
        : newIdempotencyKey();
    keyRef.current = { key, body };
    const controller = new AbortController();
    abortRef.current = controller;
    pendingRef.current = true;
    setSubmitting(true);
    setError(null);
    setCancelled(false);
    setResult(null);
    try {
      const job = await api.submitJob(payload, key, controller.signal);
      setResult(job);
      keyRef.current = null;
    } catch (caught) {
      if (isAbortError(caught)) {
        setCancelled(true);
      } else {
        setError(caught);
      }
    } finally {
      pendingRef.current = false;
      setSubmitting(false);
      abortRef.current = null;
    }
  };

  const onCancelRequest = () => {
    abortRef.current?.abort();
  };

  const toggleInput = (assetId: string) => {
    setInputIds((current) => {
      if (current.includes(assetId)) {
        return current.filter((item) => item !== assetId);
      }
      if (current.length >= 8) return current;
      return [...current, assetId];
    });
  };

  const modalityOptions = useMemo(
    () => [...new Set(allModels.map((item) => item.modality))],
    [allModels],
  );
  const modelOptions = useMemo(() => {
    const filtered =
      selection === null
        ? allModels
        : allModels.filter((item) => item.modality === selection.modality);
    const seen = new Map<string, string>();
    for (const item of filtered) {
      if (!seen.has(item.id)) seen.set(item.id, item.name);
    }
    return [...seen.entries()];
  }, [allModels, selection]);
  const versionOptions = useMemo(
    () =>
      selection === null
        ? []
        : allModels
            .filter((item) => item.id === selection.modelId)
            .map((item) => item.version),
    [allModels, selection],
  );

  if (models.error) {
    return (
      <section aria-labelledby="generate-heading">
        <h1 id="generate-heading">Generate</h1>
        <ErrorBanner error={models.error} title="Models could not be loaded" />
      </section>
    );
  }

  if (models.loading) {
    return (
      <section aria-labelledby="generate-heading">
        <h1 id="generate-heading">Generate</h1>
        <LoadingBlock label="Loading models…" />
      </section>
    );
  }

  if (allModels.length === 0) {
    return (
      <section aria-labelledby="generate-heading">
        <h1 id="generate-heading">Generate</h1>
        <EmptyState>
          No models are registered. An operator registers models in the server
          configuration file; the GUI does not install or register models.
        </EmptyState>
      </section>
    );
  }

  if (activeProject === null) {
    return (
      <section aria-labelledby="generate-heading">
        <h1 id="generate-heading">Generate</h1>
        <p>
          Choose an active project in <Link to="/settings">Settings</Link>{" "}
          before submitting a job.
        </p>
      </section>
    );
  }

  return (
    <section aria-labelledby="generate-heading">
      <h1 id="generate-heading">Generate</h1>
      <p className="lead">
        Submitting to <strong>{activeProject.name}</strong>{" "}
        <code>{activeProject.id}</code>.
      </p>

      {reused ? (
        <div className="notice" role="status">
          Parameters were reused from an asset. A new Idempotency-Key will be
          sent for this submission.
        </div>
      ) : null}

      <form onSubmit={onSubmit} noValidate>
        <fieldset className="field field--group">
          <legend>Model</legend>
          <div className="form-row">
            <div className="field">
              <label htmlFor="generate-modality">Modality</label>
              <select
                id="generate-modality"
                value={selection?.modality ?? ""}
                onChange={(event) => onModalityChange(event.target.value)}
                disabled={submitting}
              >
                {modalityOptions.map((modality) => (
                  <option key={modality} value={modality}>
                    {modality}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="generate-model">Model</label>
              <select
                id="generate-model"
                value={selection?.modelId ?? ""}
                onChange={(event) => onModelChange(event.target.value)}
                disabled={submitting}
              >
                {modelOptions.map(([id, name]) => (
                  <option key={id} value={id}>
                    {name} ({id})
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="generate-version">Version</label>
              <select
                id="generate-version"
                value={selection?.version ?? ""}
                onChange={(event) => onVersionChange(event.target.value)}
                disabled={submitting}
              >
                {versionOptions.map((version) => (
                  <option key={version} value={version}>
                    {version}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {model ? (
            <div className="model-summary">
              <p>
                <strong>{model.name}</strong>{" "}
                <span className="meta">
                  {model.id}@{model.version} · backend {model.backend_id}
                </span>
              </p>
              <p className="badge-row">
                <InstallationBadge value={model.installation} />
                <AvailabilityBadge value={model.availability} />
                {model.mock ? <MetaBadge value="mock" /> : null}
                <MetaBadge value={model.modality} />
              </p>
              <dl className="meta-grid">
                <div>
                  <dt>Lane</dt>
                  <dd>{model.resources.lane}</dd>
                </div>
                <div>
                  <dt>Peak VRAM</dt>
                  <dd>
                    {model.resources.lane === "gpu"
                      ? formatMib(model.resources.peak_vram_mib)
                      : "not applicable"}
                  </dd>
                </div>
                <div>
                  <dt>Timeout</dt>
                  <dd>{model.resources.timeout_seconds} s</dd>
                </div>
                <div>
                  <dt>Output formats</dt>
                  <dd>{model.output_formats.join(", ") || "unknown"}</dd>
                </div>
              </dl>
              {model.license_url ? (
                <p>
                  <a
                    href={model.license_url}
                    target="_blank"
                    rel="noreferrer noopener"
                  >
                    Model license
                  </a>
                </p>
              ) : null}
              {model.availability !== "ready" ? (
                <p className="notice notice--warning" role="status">
                  This model is {model.availability}; submission is disabled
                  until an operator makes it ready.
                </p>
              ) : null}
            </div>
          ) : null}
        </fieldset>

        <fieldset className="field field--group">
          <legend>Parameters</legend>
          {model ? (
            <>
              <div className="field field--inline">
                <label className="checkbox" htmlFor="generate-json-mode">
                  <input
                    id="generate-json-mode"
                    type="checkbox"
                    checked={jsonMode}
                    onChange={(event) => toggleJsonMode(event.target.checked)}
                    disabled={submitting}
                  />
                  <span>Edit parameters as JSON</span>
                </label>
              </div>
              {jsonMode ? (
                <JsonEditor
                  id="parameters-json"
                  label="Parameters (JSON)"
                  value={form.drafts[""] ?? ""}
                  onChange={updateJsonDraft}
                  error={form.parseErrors[""]}
                  help="The JSON object is validated against the model input schema on submit."
                  disabled={submitting}
                />
              ) : (
                <SchemaForm
                  schema={model.input_schema}
                  state={form}
                  onChange={setForm}
                  errors={visibleErrors}
                  disabled={submitting}
                />
              )}
            </>
          ) : (
            <EmptyState>The selected model is no longer available.</EmptyState>
          )}
        </fieldset>

        <fieldset className="field field--group">
          <legend>Options</legend>
          <div className="field">
            <label htmlFor="generate-priority">Priority</label>
            <select
              id="generate-priority"
              value={priority}
              onChange={(event) =>
                setPriority(event.target.value === "interactive" ? "interactive" : "normal")
              }
              disabled={submitting}
            >
              <option value="normal">normal</option>
              <option value="interactive">interactive</option>
            </select>
          </div>

          <div className="field">
            <p className="field__label">Input assets (optional, up to 8)</p>
            {assets.error ? <ErrorBanner error={assets.error} /> : null}
            {assets.loading ? <LoadingBlock label="Loading assets…" /> : null}
            {assets.data && assets.data.items.length === 0 ? (
              <p className="meta">No assets are available as inputs.</p>
            ) : null}
            {assets.data && assets.data.items.length > 0 ? (
              <ul className="checkbox-list checkbox-list--scroll">
                {assets.data.items.map((asset) => (
                  <li key={asset.id}>
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={inputIds.includes(asset.id)}
                        onChange={() => toggleInput(asset.id)}
                        disabled={
                          submitting ||
                          (!inputIds.includes(asset.id) && inputIds.length >= 8)
                        }
                      />
                      <span>
                        {asset.filename}{" "}
                        <span className="meta">
                          {asset.modality} · {asset.format}
                        </span>
                      </span>
                    </label>
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        </fieldset>

        {showErrors && hasErrors ? (
          <div className="notice notice--warning" role="alert">
            {Object.keys(validationErrors).length} field
            {Object.keys(validationErrors).length === 1 ? "" : "s"} need
            attention before the job can be submitted.
          </div>
        ) : null}
        {cancelled ? (
          <p className="notice" role="status">
            The request was cancelled in this browser. If the server already
            accepted it, the job still appears in Jobs.
          </p>
        ) : null}
        <ErrorBanner error={error} title="Submission failed" />
        {result ? (
          <div className="notice notice--success" role="status">
            Job accepted.{" "}
            <Link to={`/jobs?job=${result.id}`}>
              {result.model.id}@{result.model.version}
            </Link>{" "}
            is <JobStateBadge state={result.state} />.
          </div>
        ) : null}

        <div className="button-row">
          <button
            type="submit"
            className="button"
            disabled={submitting || model === null || model.availability !== "ready"}
          >
            {submitting ? "Submitting…" : "Submit job"}
          </button>
          {submitting ? (
            <button type="button" className="button button--secondary" onClick={onCancelRequest}>
              Cancel request
            </button>
          ) : null}
        </div>
      </form>
    </section>
  );
}
