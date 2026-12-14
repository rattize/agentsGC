import {
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, isAbortError } from "../api/client";
import type { Asset } from "../api/types";
import { MODALITIES } from "../api/types";
import { useResource } from "../api/polling";
import { useApp } from "../app/AppState";
import { EmptyState, ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import { AssetViewer } from "../components/viewers/AssetViewer";
import { MetaBadge, StatusBadge } from "../components/StatusBadge";
import {
  formatBytes,
  formatDateTime,
  shortHash,
} from "../lib/format";
import { newIdempotencyKey } from "../lib/idempotency";

const TAG_PATTERN = /^[a-z0-9][a-z0-9._-]{0,63}$/;

function parseTags(text: string): string[] {
  return text
    .split(/[,\s]+/)
    .map((tag) => tag.trim())
    .filter((tag) => tag !== "");
}

function reuseHref(asset: Asset): string | null {
  if (asset.model === null) return null;
  const params = new URLSearchParams({
    model: asset.model.id,
    version: asset.model.version,
    parameters: JSON.stringify(asset.parameters),
  });
  return `/generate?${params.toString()}`;
}

function AssetCard({
  asset,
  selected,
  onSelect,
}: {
  asset: Asset;
  selected: boolean;
  onSelect: (assetId: string) => void;
}) {
  return (
    <li>
      <button
        type="button"
        className={selected ? "asset-card asset-card--selected" : "asset-card"}
        onClick={() => onSelect(asset.id)}
        aria-pressed={selected}
      >
        <span className="asset-card__name">{asset.filename}</span>
        <span className="meta">
          {asset.modality} · {asset.format} · {formatBytes(asset.bytes)}
        </span>
        <span className="badge-row">
          <MetaBadge value={asset.origin} />
          <MetaBadge value={asset.role} />
          {asset.mock ? <MetaBadge value="mock" /> : null}
        </span>
        {asset.tags.length > 0 ? (
          <span className="meta">Tags: {asset.tags.join(", ")}</span>
        ) : null}
      </button>
    </li>
  );
}

export function AssetsPage() {
  const { activeProject, projects, setActiveProjectId, isOperator, hasScope } =
    useApp();
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedId = searchParams.get("asset");
  const projectId = activeProject?.id ?? null;

  const [modality, setModality] = useState("");
  const [tagDraft, setTagDraft] = useState("");
  const [tagFilter, setTagFilter] = useState("");

  const assets = useResource(
    (signal) =>
      projectId === null
        ? Promise.resolve(null)
        : api.listAssets(projectId, {
            limit: 100,
            modality: modality === "" ? undefined : modality,
            tag: tagFilter === "" ? undefined : tagFilter,
            signal,
          }),
    [projectId, modality, tagFilter],
  );

  const detail = useResource(
    (signal) =>
      selectedId === null
        ? Promise.resolve(null)
        : api.getAsset(selectedId, signal),
    [selectedId],
  );

  const inspection = useResource(
    (signal) =>
      selectedId === null
        ? Promise.resolve(null)
        : api.inspectAsset(selectedId, signal),
    [selectedId],
  );

  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<unknown>(null);
  const [uploadCancelled, setUploadCancelled] = useState(false);
  const uploadKeyRef = useRef<string | null>(null);
  const uploadAbortRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [tagEditing, setTagEditing] = useState(false);
  const [tagInput, setTagInput] = useState("");
  const [tagClientError, setTagClientError] = useState<string | null>(null);
  const [tagActionError, setTagActionError] = useState<unknown>(null);
  const [savingTags, setSavingTags] = useState(false);

  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<unknown>(null);

  const selectAsset = (assetId: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (assetId === null) next.delete("asset");
    else next.set("asset", assetId);
    setSearchParams(next, { replace: true });
    setTagEditing(false);
    setConfirmDelete(false);
    setDeleteError(null);
    setTagActionError(null);
  };

  const onUpload = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (file === null || projectId === null || uploading) return;
    const key = uploadKeyRef.current ?? newIdempotencyKey();
    uploadKeyRef.current = key;
    const controller = new AbortController();
    uploadAbortRef.current = controller;
    setUploading(true);
    setUploadError(null);
    setUploadCancelled(false);
    try {
      const asset = await api.importAsset(
        projectId,
        file.name,
        file,
        key,
        controller.signal,
      );
      uploadKeyRef.current = null;
      setFile(null);
      if (fileInputRef.current !== null) fileInputRef.current.value = "";
      assets.refresh();
      selectAsset(asset.id);
    } catch (caught) {
      if (isAbortError(caught)) setUploadCancelled(true);
      else setUploadError(caught);
    } finally {
      setUploading(false);
      uploadAbortRef.current = null;
    }
  };

  const onFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    const next = event.target.files?.[0] ?? null;
    setFile(next);
    uploadKeyRef.current = null;
    setUploadCancelled(false);
    setUploadError(null);
  };

  const startTagEdit = () => {
    setTagInput(detail.data?.tags.join(", ") ?? "");
    setTagClientError(null);
    setTagActionError(null);
    setTagEditing(true);
  };

  const saveTags = async () => {
    if (detail.data === null) return;
    const tags = parseTags(tagInput);
    if (tags.length > 32) {
      setTagClientError("At most 32 tags are allowed.");
      return;
    }
    const invalid = tags.find((tag) => !TAG_PATTERN.test(tag));
    if (invalid !== undefined) {
      setTagClientError(
        `"${invalid}" is not a valid tag. Use lowercase letters, digits, ".", "_" or "-".`,
      );
      return;
    }
    setTagClientError(null);
    setSavingTags(true);
    try {
      await api.updateAssetTags(detail.data.id, tags);
      setTagEditing(false);
      detail.refresh();
      assets.refresh();
    } catch (caught) {
      setTagActionError(caught);
    } finally {
      setSavingTags(false);
    }
  };

  const onDelete = async () => {
    if (detail.data === null) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await api.deleteAsset(detail.data.id);
      setConfirmDelete(false);
      selectAsset(null);
      assets.refresh();
    } catch (caught) {
      setDeleteError(caught);
    } finally {
      setDeleting(false);
    }
  };

  if (projectId === null) {
    return (
      <section aria-labelledby="assets-heading">
        <h1 id="assets-heading">Assets</h1>
        <p>
          Choose an active project in <Link to="/settings">Settings</Link>.
        </p>
      </section>
    );
  }

  const canDelete = isOperator && hasScope("asset:delete");
  const items = assets.data?.items ?? [];
  const selected = detail.data;
  const href = selected ? reuseHref(selected) : null;

  return (
    <section aria-labelledby="assets-heading">
      <h1 id="assets-heading">Assets</h1>
      <p className="lead">
        Shared assets in <strong>{activeProject?.name}</strong>. Operator and
        agent jobs write into the same list; provenance and mock flags are
        shown on every asset.
      </p>

      <form
        className="filters"
        onSubmit={(event) => {
          event.preventDefault();
          setTagFilter(tagDraft.trim());
        }}
        aria-label="Asset filters"
      >
        <div className="field">
          <label htmlFor="asset-project">Project</label>
          <select
            id="asset-project"
            value={activeProject?.id ?? ""}
            onChange={(event) => {
              setActiveProjectId(event.target.value);
              selectAsset(null);
            }}
          >
            {projects.map((project) => (
              <option key={project.id} value={project.id}>
                {project.name}
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <label htmlFor="asset-modality">Modality</label>
          <select
            id="asset-modality"
            value={modality}
            onChange={(event) => setModality(event.target.value)}
          >
            <option value="">All modalities</option>
            {MODALITIES.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <label htmlFor="asset-tag-filter">Tag</label>
          <input
            id="asset-tag-filter"
            type="text"
            value={tagDraft}
            onChange={(event) => setTagDraft(event.target.value)}
            placeholder="e.g. hero"
          />
        </div>
        <div className="button-row">
          <button type="submit" className="button button--secondary">
            Apply filters
          </button>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => {
              setTagDraft("");
              setTagFilter("");
              setModality("");
            }}
          >
            Clear
          </button>
        </div>
      </form>

      <ErrorBanner error={assets.error} title="Assets could not be loaded" />
      {assets.loading ? <LoadingBlock label="Loading assets…" /> : null}
      {assets.data !== null && items.length === 0 ? (
        <EmptyState>No assets match these filters.</EmptyState>
      ) : null}
      {items.length > 0 ? (
        <ul className="asset-grid">
          {items.map((asset) => (
            <AssetCard
              key={asset.id}
              asset={asset}
              selected={asset.id === selectedId}
              onSelect={selectAsset}
            />
          ))}
        </ul>
      ) : null}
      {assets.data?.next_cursor ? (
        <p className="meta">
          More assets exist than are shown; narrow the filters to reach older
          items.
        </p>
      ) : null}

      <section aria-labelledby="upload-heading" className="panel">
        <h2 id="upload-heading">Upload an asset</h2>
        <form onSubmit={onUpload}>
          <div className="field">
            <label htmlFor="asset-upload">File</label>
            <input
              id="asset-upload"
              ref={fileInputRef}
              type="file"
              onChange={onFileChange}
              disabled={uploading}
            />
            <p className="field__help">
              Sent as application/octet-stream with the filename and an
              Idempotency-Key. PNG, WAV, GLB and voxel JSON are the required
              formats.
            </p>
          </div>
          <ErrorBanner error={uploadError} title="Upload failed" />
          {uploadCancelled ? (
            <p className="notice" role="status">
              The upload request was cancelled in this browser.
            </p>
          ) : null}
          <div className="button-row">
            <button
              type="submit"
              className="button"
              disabled={file === null || uploading}
            >
              {uploading ? "Uploading…" : "Upload"}
            </button>
            {uploading ? (
              <button
                type="button"
                className="button button--secondary"
                onClick={() => uploadAbortRef.current?.abort()}
              >
                Cancel upload
              </button>
            ) : null}
          </div>
        </form>
      </section>

      {selectedId !== null ? (
        <section aria-labelledby="asset-detail-heading" className="panel">
          <h2 id="asset-detail-heading">Asset detail</h2>
          <ErrorBanner error={detail.error} title="Asset could not be loaded" />
          {detail.loading ? <LoadingBlock label="Loading asset…" /> : null}
          {selected ? (
            <>
              <h3>{selected.filename}</h3>
              <p className="badge-row">
                <StatusBadge label={selected.modality} tone="neutral" />
                <MetaBadge value={selected.origin} />
                <MetaBadge value={selected.role} />
                <MetaBadge value={selected.format} />
                {selected.mock ? <MetaBadge value="mock" /> : null}
              </p>

              <AssetViewer asset={selected} />

              <dl className="meta-grid">
                <div>
                  <dt>Asset ID</dt>
                  <dd>
                    <code>{selected.id}</code>
                  </dd>
                </div>
                <div>
                  <dt>Project</dt>
                  <dd>{selected.project_id}</dd>
                </div>
                <div>
                  <dt>Created</dt>
                  <dd>{formatDateTime(selected.created_at)}</dd>
                </div>
                <div>
                  <dt>Bytes</dt>
                  <dd>{formatBytes(selected.bytes)}</dd>
                </div>
                <div>
                  <dt>Media type</dt>
                  <dd>{selected.media_type}</dd>
                </div>
                <div>
                  <dt>SHA-256</dt>
                  <dd title={selected.sha256}>
                    <code>{shortHash(selected.sha256)}</code>
                  </dd>
                </div>
                <div>
                  <dt>Model</dt>
                  <dd>
                    {selected.model
                      ? `${selected.model.id}@${selected.model.version}`
                      : "none"}
                    {selected.model_revision ? ` · revision ${selected.model_revision}` : ""}
                  </dd>
                </div>
                <div>
                  <dt>Seed</dt>
                  <dd>{selected.seed === null ? "unknown" : selected.seed}</dd>
                </div>
              </dl>

              {selected.prompt !== null ? (
                <p>
                  <strong>Prompt:</strong> {selected.prompt}
                </p>
              ) : null}

              <section aria-labelledby="tags-heading">
                <h3 id="tags-heading">Tags</h3>
                <p className="badge-row">
                  {selected.tags.length === 0 ? (
                    <span className="meta">No tags.</span>
                  ) : (
                    selected.tags.map((tag) => (
                      <StatusBadge key={tag} label={tag} tone="neutral" />
                    ))
                  )}
                </p>
                {tagEditing ? (
                  <div className="field">
                    <label htmlFor="asset-tags">Tags (comma or space separated)</label>
                    <input
                      id="asset-tags"
                      type="text"
                      value={tagInput}
                      onChange={(event) => setTagInput(event.target.value)}
                      disabled={savingTags}
                      aria-describedby="asset-tags-help"
                    />
                    <p className="field__help" id="asset-tags-help">
                      Lowercase letters, digits, ".", "_" and "-"; up to 32 tags.
                    </p>
                    {tagClientError ? (
                      <p className="field__error" role="alert">
                        {tagClientError}
                      </p>
                    ) : null}
                    <div className="button-row">
                      <button
                        type="button"
                        className="button"
                        onClick={saveTags}
                        disabled={savingTags}
                      >
                        {savingTags ? "Saving…" : "Save tags"}
                      </button>
                      <button
                        type="button"
                        className="button button--secondary"
                        onClick={() => setTagEditing(false)}
                        disabled={savingTags}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <button
                    type="button"
                    className="button button--secondary"
                    onClick={startTagEdit}
                  >
                    Edit tags
                  </button>
                )}
                <ErrorBanner error={tagActionError} title="Tags could not be saved" />
              </section>

              <section aria-labelledby="provenance-heading">
                <h3 id="provenance-heading">Provenance</h3>
                <ul className="inline-list">
                  <li>
                    Job:{" "}
                    {selected.job_id ? (
                      <Link to={`/jobs?job=${selected.job_id}`}>
                        {selected.job_id}
                      </Link>
                    ) : (
                      "none (imported)"
                    )}
                  </li>
                  <li>
                    Parents:{" "}
                    {selected.parent_asset_ids.length === 0 ? (
                      "none"
                    ) : (
                      selected.parent_asset_ids.map((parentId) => (
                        <button
                          key={parentId}
                          type="button"
                          className="link-button"
                          onClick={() => selectAsset(parentId)}
                        >
                          {parentId.slice(0, 8)}…
                        </button>
                      ))
                    )}
                  </li>
                </ul>
                {inspection.data ? (
                  <div>
                    <h4>Inspection metadata</h4>
                    <dl className="meta-grid">
                      {Object.entries(inspection.data.metadata).map(([key, value]) => (
                        <div key={key}>
                          <dt>{key}</dt>
                          <dd>
                            {typeof value === "string"
                              ? value
                              : JSON.stringify(value)}
                          </dd>
                        </div>
                      ))}
                    </dl>
                    {inspection.data.previews.length > 0 ? (
                      <div className="preview-strip">
                        {inspection.data.previews.slice(0, 4).map((preview) => (
                          <figure key={`${preview.kind}-${preview.asset_id}`}>
                            {["image", "waveform", "spectrogram", "contact_sheet"].includes(
                              preview.kind,
                            ) ? (
                              <img
                                src={preview.content_url}
                                alt={`${preview.kind} preview`}
                                loading="lazy"
                              />
                            ) : null}
                            <figcaption>{preview.kind}</figcaption>
                          </figure>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
                {inspection.error ? (
                  <ErrorBanner error={inspection.error} title="Inspection unavailable" />
                ) : null}
              </section>

              <div className="button-row">
                {href !== null ? (
                  <Link className="button" to={href}>
                    Reuse parameters
                  </Link>
                ) : (
                  <span className="meta">
                    This asset has no model parameters to reuse.
                  </span>
                )}
                <a
                  className="button button--secondary"
                  href={`/v1/assets/${selected.id}/content?download=true`}
                  download={selected.filename}
                >
                  Download
                </a>
                {canDelete ? (
                  confirmDelete ? (
                    <>
                      <button
                        type="button"
                        className="button button--danger"
                        onClick={onDelete}
                        disabled={deleting}
                      >
                        {deleting ? "Deleting…" : "Confirm delete"}
                      </button>
                      <button
                        type="button"
                        className="button button--secondary"
                        onClick={() => setConfirmDelete(false)}
                        disabled={deleting}
                      >
                        Keep asset
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      className="button button--danger"
                      onClick={() => setConfirmDelete(true)}
                    >
                      Delete asset
                    </button>
                  )
                ) : (
                  <span className="meta">
                    Deleting assets requires the operator role and the
                    asset:delete scope.
                  </span>
                )}
              </div>
              <ErrorBanner error={deleteError} title="Delete failed" />
            </>
          ) : null}
        </section>
      ) : null}
    </section>
  );
}
