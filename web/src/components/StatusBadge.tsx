import type { GpuState, JobState } from "../api/types";
import { humanizeToken } from "../lib/format";

export type Tone = "neutral" | "active" | "success" | "warning" | "danger";

const JOB_TONES: Record<JobState, Tone> = {
  QUEUED: "neutral",
  PREPARING: "active",
  LOADING: "active",
  RUNNING: "active",
  POST_PROCESSING: "active",
  CANCELLING: "warning",
  SUCCEEDED: "success",
  FAILED: "danger",
  CANCELLED: "neutral",
  INTERRUPTED: "danger",
};

const JOB_SYMBOLS: Record<JobState, string> = {
  QUEUED: "•",
  PREPARING: "…",
  LOADING: "…",
  RUNNING: "…",
  POST_PROCESSING: "…",
  CANCELLING: "×",
  SUCCEEDED: "✓",
  FAILED: "✕",
  CANCELLED: "■",
  INTERRUPTED: "!",
};

const GPU_TONES: Record<GpuState, Tone> = {
  OFFLINE: "danger",
  IDLE: "success",
  RESERVED: "active",
  RESIDENT_IDLE: "success",
  DRAINING: "warning",
  BLOCKED_EXTERNAL: "warning",
  BLOCKED_THERMAL: "warning",
  QUARANTINED: "danger",
};

const GPU_SYMBOLS: Record<GpuState, string> = {
  OFFLINE: "✕",
  IDLE: "✓",
  RESERVED: "…",
  RESIDENT_IDLE: "✓",
  DRAINING: "…",
  BLOCKED_EXTERNAL: "!",
  BLOCKED_THERMAL: "!",
  QUARANTINED: "!",
};

export function StatusBadge({
  label,
  tone,
  symbol,
}: {
  label: string;
  tone: Tone;
  symbol?: string;
}) {
  return (
    <span className={`badge badge--${tone}`}>
      {symbol ? (
        <span aria-hidden="true" className="badge__symbol">
          {symbol}
        </span>
      ) : null}
      <span>{label}</span>
    </span>
  );
}

export function JobStateBadge({ state }: { state: JobState }) {
  return (
    <StatusBadge
      label={state}
      tone={JOB_TONES[state]}
      symbol={JOB_SYMBOLS[state]}
    />
  );
}

export function GpuStateBadge({ state }: { state: GpuState }) {
  return (
    <StatusBadge
      label={state}
      tone={GPU_TONES[state]}
      symbol={GPU_SYMBOLS[state]}
    />
  );
}

export function AvailabilityBadge({ value }: { value: string }) {
  const tone: Tone =
    value === "ready"
      ? "success"
      : value === "unhealthy"
        ? "danger"
        : value === "disabled"
          ? "warning"
          : "neutral";
  return <StatusBadge label={value} tone={tone} />;
}

export function InstallationBadge({ value }: { value: string }) {
  const tone: Tone =
    value === "installed" ? "success" : value === "missing" ? "warning" : "neutral";
  return <StatusBadge label={value} tone={tone} />;
}

export function HealthBadge({ value }: { value: string }) {
  const tone: Tone =
    value === "ok" ? "success" : value === "degraded" ? "warning" : "danger";
  return <StatusBadge label={value} tone={tone} />;
}

export function MetaBadge({ value }: { value: string }) {
  return <StatusBadge label={humanizeToken(value)} tone="neutral" />;
}
