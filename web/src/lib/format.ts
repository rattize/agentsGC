export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) {
    return "unknown";
  }
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[unit]}`;
}

export function formatMib(mib: number | null | undefined): string {
  if (mib === null || mib === undefined || !Number.isFinite(mib)) {
    return "unknown";
  }
  return `${mib.toLocaleString("en-US")} MiB`;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "unknown";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "unknown";
  return new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(date);
}

export function formatPercent(percent: number | null): string {
  if (percent === null) return "unknown";
  return `${Math.round(percent)}%`;
}

export function humanizeToken(value: string): string {
  const words = value.toLowerCase().replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const WAIT_REASONS: Record<string, string> = {
  gpu_offline: "GPU offline",
  gpu_external: "GPU busy with external compute",
  gpu_thermal: "GPU above the thermal limit",
  gpu_quarantined: "GPU quarantined after an unverified cleanup",
  gpu_memory: "Not enough free GPU memory",
};

export function waitReasonLabel(reason: string | null): string | null {
  if (!reason) return null;
  return WAIT_REASONS[reason] ?? humanizeToken(reason);
}

export function shortHash(hash: string, length = 12): string {
  return hash.length > length ? `${hash.slice(0, length)}…` : hash;
}

export function describeLoadLimit(
  bytes: number,
  limit: number,
  kind: string,
): string | null {
  if (bytes <= limit) return null;
  return `The ${kind} is ${formatBytes(bytes)}, above the ${formatBytes(
    limit,
  )} preview limit, so it is not loaded automatically. Download it to inspect it.`;
}
