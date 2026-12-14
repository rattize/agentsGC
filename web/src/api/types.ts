/**
 * Small typed wrappers around the generated OpenAPI types.
 *
 * `src/api/generated.ts` is produced by `npm run codegen` from
 * `../contracts/openapi.yaml` and must never be edited by hand.  The OpenAPI
 * document describes `parameters`/`input_schema`/`details` as bare objects, so
 * this module widens those three fields to JSON objects while keeping every
 * other field exactly as generated.
 */
import type { components } from "./generated";

export type Schemas = components["schemas"];

export type JobState = Schemas["JobState"];
export type GpuState = Schemas["GpuState"];
export type ErrorCode = Schemas["ErrorCode"];
export type Modality = Schemas["Modality"];
export type Origin = Schemas["Origin"];
export type Project = Schemas["Project"];
export type Session = Schemas["Session"];
export type ModelRef = Schemas["ModelRef"];
export type Backend = Schemas["Backend"];
export type Preview = Schemas["Preview"];
export type Voxel = Schemas["Voxel"];
export type Gpu = Schemas["Gpu"];
export type Progress = Schemas["Progress"];

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue };

export type JsonObject = { [key: string]: JsonValue };

/** A JSON Schema document (Draft 2020-12) as advertised by a model. */
export type JsonSchema = { [key: string]: unknown };

export type Model = Omit<Schemas["Model"], "input_schema"> & {
  input_schema: JsonSchema;
};

export type Job = Omit<Schemas["Job"], "parameters"> & {
  parameters: JsonObject;
};

export type Asset = Omit<Schemas["Asset"], "parameters"> & {
  parameters: JsonObject;
};

export type JobSubmit = Omit<Schemas["JobSubmit"], "parameters"> & {
  parameters: JsonObject;
};

export type Inspection = Omit<Schemas["Inspection"], "metadata"> & {
  metadata: JsonObject;
};

export type ErrorEnvelope = Omit<Schemas["Error"], "details"> & {
  details?: JsonObject;
};

export type JobPage = Omit<Schemas["JobPage"], "items"> & { items: Job[] };
export type AssetPage = Omit<Schemas["AssetPage"], "items"> & { items: Asset[] };
export type ModelPage = Omit<Schemas["ModelPage"], "items"> & { items: Model[] };
export type BackendPage = Schemas["BackendPage"];
export type ProjectPage = Schemas["ProjectPage"];

export const MODALITIES: readonly Modality[] = [
  "audio",
  "image",
  "mesh",
  "voxel",
  "video",
  "motion",
  "voice",
  "conversion",
];

export const TERMINAL_JOB_STATES: readonly JobState[] = [
  "SUCCEEDED",
  "FAILED",
  "CANCELLED",
  "INTERRUPTED",
];

export function isTerminalJob(state: JobState): boolean {
  return TERMINAL_JOB_STATES.includes(state);
}

export function isActiveJob(state: JobState): boolean {
  return !isTerminalJob(state);
}
