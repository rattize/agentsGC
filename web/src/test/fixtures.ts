import type {
  Asset,
  AssetPage,
  Backend,
  BackendPage,
  Gpu,
  Inspection,
  Job,
  JobPage,
  JsonObject,
  Model,
  ModelPage,
  Project,
  ProjectPage,
  Session,
} from "../api/types";
import type { PollingSettings } from "../api/polling";

export const JOB_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const ASSET_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
export const SECOND_ASSET_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

export const operatorSession: Session = {
  principal_id: "operator",
  role: "operator",
  scopes: ["asset:delete", "asset:write", "generate", "read", "session"],
};

export const agentSession: Session = {
  principal_id: "bot",
  role: "agent",
  scopes: ["asset:write", "generate", "read"],
};

export const demoProject: Project = { id: "demo", name: "Demo Project" };
export const labProject: Project = { id: "lab", name: "Agent Lab" };

export const FAST_POLLING: PollingSettings = {
  jobsMs: 20,
  gpuMs: 20,
  minBackoffMs: 10,
  maxBackoffMs: 40,
};

export const MOCK_INPUT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["prompt"],
  properties: {
    prompt: {
      type: "string",
      minLength: 1,
      maxLength: 2000,
      title: "Prompt",
      description: "What should the model make?",
    },
    seed: {
      type: "integer",
      minimum: 0,
      maximum: 4294967295,
      default: 0,
      title: "Seed",
    },
    simulate: {
      type: "string",
      enum: ["ok", "failure", "crash", "oom", "stall"],
      default: "ok",
      title: "Simulation",
    },
  },
} as const;

export const mockImageModel: Model = {
  id: "mock-image",
  version: "1",
  name: "Mock Image",
  backend_id: "mock",
  modality: "image",
  installation: "installed",
  availability: "ready",
  mock: true,
  input_schema: MOCK_INPUT_SCHEMA,
  resources: { lane: "gpu", peak_vram_mib: 1024, timeout_seconds: 120 },
  output_formats: ["png"],
  license_url: null,
};

export const mockAudioModel: Model = {
  id: "mock-audio",
  version: "1",
  name: "Mock Audio",
  backend_id: "mock",
  modality: "audio",
  installation: "installed",
  availability: "ready",
  mock: true,
  input_schema: MOCK_INPUT_SCHEMA,
  resources: { lane: "gpu", peak_vram_mib: 1024, timeout_seconds: 120 },
  output_formats: ["wav"],
  license_url: null,
};

export function modelPage(items: Model[] = [mockImageModel, mockAudioModel]): ModelPage {
  return { items, next_cursor: null };
}

export function job(overrides: Partial<Job> = {}): Job {
  return {
    id: JOB_ID,
    project_id: "demo",
    principal_id: "operator",
    model: { id: "mock-image", version: "1" },
    modality: "image",
    revision: 1,
    state: "RUNNING",
    mock: true,
    priority: "normal",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:05Z",
    parameters: { prompt: "a cat", seed: 0, simulate: "ok" },
    input_asset_ids: [],
    artifact_ids: [],
    wait_reason: null,
    progress: { stage: "RUNNING", percent: null },
    error: null,
    ...overrides,
  };
}

export function jobPage(items: Job[] = [job()]): JobPage {
  return { items, next_cursor: null };
}

export function asset(overrides: Partial<Asset> = {}): Asset {
  return {
    id: ASSET_ID,
    project_id: "demo",
    job_id: JOB_ID,
    created_at: "2026-01-01T00:00:10Z",
    model: { id: "mock-image", version: "1" },
    model_revision: "1",
    origin: "generated",
    mock: true,
    role: "source",
    modality: "image",
    prompt: "a cat",
    seed: 0,
    parameters: { prompt: "a cat", seed: 0, simulate: "ok" },
    format: "png",
    media_type: "image/png",
    bytes: 1234,
    sha256: "a".repeat(64),
    parent_asset_ids: [],
    tags: ["hero"],
    filename: "image.png",
    ...overrides,
  };
}

export function assetPage(items: Asset[] = [asset()]): AssetPage {
  return { items, next_cursor: null };
}

export function backend(overrides: Partial<Backend> = {}): Backend {
  return { id: "mock", type: "mock", health: "ok", enabled: true, ...overrides };
}

export function backendPage(items: Backend[] = [backend()]): BackendPage {
  return { items, next_cursor: null };
}

export function projectPage(items: Project[] = [demoProject]): ProjectPage {
  return { items, next_cursor: null };
}

export function gpu(overrides: Partial<Gpu> = {}): Gpu {
  return {
    state: "IDLE",
    simulated: true,
    device_uuid: "fake-gpu-0000",
    total_mib: 24576,
    free_mib: 24000,
    temperature_c: 50,
    external_compute_count: 0,
    observed_at: "2026-01-01T00:00:00Z",
    active_job_id: null,
    reason: null,
    ...overrides,
  };
}

export function inspection(overrides: Partial<Inspection> = {}): Inspection {
  return {
    asset_id: ASSET_ID,
    metadata: { width: 512, height: 512 },
    previews: [],
    ...overrides,
  };
}

export function errorEnvelope(
  code: string,
  message = "The request could not be processed",
  requestId = "req-fixture-1",
  details?: JsonObject,
): JsonObject {
  return {
    code,
    message,
    request_id: requestId,
    ...(details ? { details } : {}),
  };
}

export function voxelDocument(cellCount: number) {
  const cells: number[][] = [];
  for (let index = 0; index < cellCount; index += 1) {
    cells.push([index % 8, Math.floor(index / 8) % 8, Math.floor(index / 64) % 8, 0]);
  }
  return {
    version: 1 as const,
    unit: "m" as const,
    representation: "surface" as const,
    voxel_size: 0.1,
    origin: [0, 0, 0],
    dimensions: [8, 8, 8],
    palette: [{ rgba: [200, 80, 40, 255] }],
    cells,
  };
}
