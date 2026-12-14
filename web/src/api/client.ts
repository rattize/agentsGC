/**
 * The single REST client for the browser GUI.
 *
 * Rules enforced here (see docs/SECURITY.md and docs/API_SPEC.md):
 *  - URLs are always built from the current origin and the `/v1` prefix.
 *  - The cookie session is used via `credentials: "same-origin"`; no token is
 *    ever read from or written to browser storage.
 *  - Failures are converted to a typed `ApiError` parsed from the single Error
 *    envelope.  Raw HTML or stack traces are never surfaced to the UI.
 */
import type {
  Asset,
  AssetPage,
  BackendPage,
  ErrorEnvelope,
  Inspection,
  Job,
  JobPage,
  JobState,
  JobSubmit,
  JsonObject,
  Model,
  ModelPage,
  ProjectPage,
  Session,
  Gpu,
} from "./types";

export interface ApiErrorInit {
  status: number;
  code: string;
  message: string;
  requestId: string;
  details?: JsonObject;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string;
  readonly details?: JsonObject;

  constructor(init: ApiErrorInit) {
    super(init.message);
    this.name = "ApiError";
    this.status = init.status;
    this.code = init.code;
    this.requestId = init.requestId;
    this.details = init.details;
  }
}

const FALLBACK_CODES: Record<number, string> = {
  400: "INVALID_INPUT",
  401: "UNAUTHENTICATED",
  403: "FORBIDDEN",
  404: "NOT_FOUND",
  409: "CONFLICT",
  413: "TOO_LARGE",
  415: "UNSUPPORTED_MEDIA",
  416: "UNSATISFIABLE_RANGE",
  422: "INVALID_INPUT",
  429: "RATE_LIMITED",
  500: "INTERNAL",
  503: "MODEL_UNAVAILABLE",
};

const FALLBACK_MESSAGES: Record<number, string> = {
  400: "The request could not be processed.",
  401: "Sign in to continue.",
  403: "The requested operation is not permitted.",
  404: "The requested resource was not found.",
  409: "The request conflicts with the current state.",
  413: "The request body is too large.",
  415: "The request media type is not supported.",
  416: "The requested range cannot be satisfied.",
  422: "The request is not valid.",
  429: "Too many requests. Try again shortly.",
  500: "The server could not complete the request.",
  503: "The requested model is unavailable.",
};

export function isAbortError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    "name" in error &&
    (error as { name?: unknown }).name === "AbortError"
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function absoluteUrl(path: string): string {
  // Derived exclusively from the current origin; callers cannot supply a host.
  if (typeof window === "undefined") return path;
  return new URL(path, window.location.origin).toString();
}

function queryString(
  params: Record<string, string | number | boolean | undefined | null>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

async function parseErrorResponse(response: Response): Promise<ApiError> {
  const contentType = response.headers.get("content-type") ?? "";
  let envelope: Partial<ErrorEnvelope> | null = null;
  if (contentType.toLowerCase().includes("application/json")) {
    try {
      const parsed: unknown = await response.json();
      if (isRecord(parsed)) envelope = parsed as Partial<ErrorEnvelope>;
    } catch {
      envelope = null;
    }
  }
  const code =
    envelope && typeof envelope.code === "string" && envelope.code
      ? envelope.code
      : (FALLBACK_CODES[response.status] ?? "INTERNAL");
  const message =
    envelope && typeof envelope.message === "string" && envelope.message
      ? envelope.message
      : (FALLBACK_MESSAGES[response.status] ?? "The request failed.");
  const requestId =
    envelope && typeof envelope.request_id === "string"
      ? envelope.request_id
      : (response.headers.get("x-request-id") ?? "");
  const details =
    envelope && isRecord(envelope.details) ? (envelope.details as JsonObject) : undefined;
  return new ApiError({ status: response.status, code, message, requestId, details });
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  rawBody?: BodyInit;
  contentType?: string;
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...options.headers,
  };
  let body: BodyInit | undefined;
  if (options.rawBody !== undefined) {
    body = options.rawBody;
    if (options.contentType) headers["Content-Type"] = options.contentType;
  } else if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }

  let response: Response;
  try {
    response = await fetch(absoluteUrl(path), {
      method: options.method ?? "GET",
      headers,
      body,
      credentials: "same-origin",
      cache: "no-store",
      signal: options.signal,
    });
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw new ApiError({
      status: 0,
      code: "NETWORK",
      message: "The server could not be reached.",
      requestId: "",
    });
  }

  if (response.status === 204) {
    return undefined as T;
  }

  if (!response.ok) {
    const error = await parseErrorResponse(response);
    if (response.status === 401 && typeof window !== "undefined") {
      // A revoked or expired cookie session: let the app return to sign-in.
      window.dispatchEvent(new Event("creation:session-expired"));
    }
    throw error;
  }

  const contentType = response.headers.get("content-type") ?? "";
  if (!contentType.toLowerCase().includes("application/json")) {
    // Never render an unexpected payload (for example an HTML error page).
    throw new ApiError({
      status: response.status,
      code: "INTERNAL",
      message: "The server returned an unexpected response.",
      requestId: response.headers.get("x-request-id") ?? "",
    });
  }
  return (await response.json()) as T;
}

export interface ValidationIssue {
  path: string;
  reason: string;
}

export function validationIssues(error: unknown): ValidationIssue[] {
  if (!(error instanceof ApiError)) return [];
  const raw = error.details?.errors;
  if (!Array.isArray(raw)) return [];
  return (raw as unknown[])
    .filter(isRecord)
    .map((issue) => ({
      path: typeof issue.path === "string" ? issue.path : "",
      reason: typeof issue.reason === "string" ? issue.reason : "invalid",
    }))
    .slice(0, 8);
}

export function contentUrl(assetId: string, download = false): string {
  return `/v1/assets/${encodeURIComponent(assetId)}/content${
    download ? "?download=true" : ""
  }`;
}

export interface PageParams {
  limit?: number;
  cursor?: string;
  signal?: AbortSignal;
}

export const api = {
  createSession(token: string, signal?: AbortSignal): Promise<Session> {
    return apiRequest<Session>("/v1/session", {
      method: "POST",
      body: { token },
      signal,
    });
  },

  getSession(signal?: AbortSignal): Promise<Session> {
    return apiRequest<Session>("/v1/session", { signal });
  },

  deleteSession(): Promise<void> {
    return apiRequest<void>("/v1/session", { method: "DELETE" });
  },

  listProjects(params: PageParams = {}): Promise<ProjectPage> {
    return apiRequest<ProjectPage>(
      `/v1/projects${queryString({ limit: params.limit, cursor: params.cursor })}`,
      { signal: params.signal },
    );
  },

  listModels(
    params: PageParams & { modality?: string } = {},
  ): Promise<ModelPage> {
    return apiRequest<ModelPage>(
      `/v1/models${queryString({
        limit: params.limit,
        cursor: params.cursor,
        modality: params.modality,
      })}`,
      { signal: params.signal },
    );
  },

  getModel(
    modelId: string,
    version: string,
    signal?: AbortSignal,
  ): Promise<Model> {
    return apiRequest<Model>(
      `/v1/models/${encodeURIComponent(modelId)}/${encodeURIComponent(version)}`,
      { signal },
    );
  },

  listBackends(params: PageParams = {}): Promise<BackendPage> {
    return apiRequest<BackendPage>(
      `/v1/backends${queryString({ limit: params.limit, cursor: params.cursor })}`,
      { signal: params.signal },
    );
  },

  getGpu(signal?: AbortSignal): Promise<Gpu> {
    return apiRequest<Gpu>("/v1/gpu", { signal });
  },

  submitJob(
    payload: JobSubmit,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<Job> {
    return apiRequest<Job>("/v1/jobs", {
      method: "POST",
      body: payload,
      headers: { "Idempotency-Key": idempotencyKey },
      signal,
    });
  },

  listJobs(
    projectId: string,
    params: PageParams & { state?: JobState } = {},
  ): Promise<JobPage> {
    return apiRequest<JobPage>(
      `/v1/jobs${queryString({
        project_id: projectId,
        state: params.state,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal: params.signal },
    );
  },

  getJob(jobId: string, signal?: AbortSignal): Promise<Job> {
    return apiRequest<Job>(`/v1/jobs/${encodeURIComponent(jobId)}`, { signal });
  },

  cancelJob(jobId: string, signal?: AbortSignal): Promise<Job> {
    return apiRequest<Job>(
      `/v1/jobs/${encodeURIComponent(jobId)}/cancel`,
      { method: "POST", signal },
    );
  },

  listAssets(
    projectId: string,
    params: PageParams & { modality?: string; tag?: string } = {},
  ): Promise<AssetPage> {
    return apiRequest<AssetPage>(
      `/v1/assets${queryString({
        project_id: projectId,
        modality: params.modality,
        tag: params.tag,
        limit: params.limit,
        cursor: params.cursor,
      })}`,
      { signal: params.signal },
    );
  },

  getAsset(assetId: string, signal?: AbortSignal): Promise<Asset> {
    return apiRequest<Asset>(`/v1/assets/${encodeURIComponent(assetId)}`, {
      signal,
    });
  },

  importAsset(
    projectId: string,
    filename: string,
    file: Blob,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<Asset> {
    return apiRequest<Asset>(
      `/v1/assets${queryString({ project_id: projectId, filename })}`,
      {
        method: "POST",
        rawBody: file,
        contentType: "application/octet-stream",
        headers: { "Idempotency-Key": idempotencyKey },
        signal,
      },
    );
  },

  updateAssetTags(
    assetId: string,
    tags: string[],
    signal?: AbortSignal,
  ): Promise<Asset> {
    return apiRequest<Asset>(`/v1/assets/${encodeURIComponent(assetId)}`, {
      method: "PATCH",
      body: { tags },
      signal,
    });
  },

  deleteAsset(assetId: string): Promise<void> {
    return apiRequest<void>(`/v1/assets/${encodeURIComponent(assetId)}`, {
      method: "DELETE",
    });
  },

  inspectAsset(assetId: string, signal?: AbortSignal): Promise<Inspection> {
    return apiRequest<Inspection>(
      `/v1/assets/${encodeURIComponent(assetId)}/inspection`,
      { signal },
    );
  },
};
