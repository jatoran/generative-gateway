export type RangeKey = "24h" | "7d" | "30d" | "all";

export type UsageEvent = {
  id?: number;
  ts: string;
  request_id: string;
  project_id?: string;
  provider: string;
  model_id: string;
  op: string;
  status: number;
  tokens_in: number;
  tokens_out: number;
  usd_estimate: number;
  latency_ms: number;
  api_key_label?: string;
};

export type UsageSummaryRow = {
  hour?: string;
  day?: string;
  provider?: string;
  model?: string;
  project?: string;
  api_key?: string;
  count?: number;
  usd: number;
  tokens_in: number;
  tokens_out: number;
  avg_latency_ms?: number;
};

export type ProjectUsage = {
  project_id: string;
  first_seen?: string;
  last_seen?: string;
  request_count: number;
  tokens_in: number;
  tokens_out: number;
  total_tokens: number;
  usd: number;
  avg_latency_ms: number;
};

export function formatCentral(ts: string): string {
  const d = new Date(ts);
  return d.toLocaleString("en-US", {
    timeZone: "America/Chicago",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function rangeBounds(range: RangeKey): { from: string; to: string } {
  const now = new Date();
  const endISODate = now.toISOString().slice(0, 10);
  if (range === "all") {
    return { from: "", to: "" };
  }
  if (range === "24h") {
    const start = new Date(Date.now() - 24 * 3600 * 1000);
    return { from: start.toISOString().slice(0, 19), to: now.toISOString().slice(0, 19) };
  }
  const days = range === "30d" ? 30 : 7;
  const start = new Date(Date.now() - days * 24 * 3600 * 1000);
  return { from: start.toISOString().slice(0, 10), to: endISODate };
}

export function projectHref(projectId: string): string {
  return `/projects/${encodeURIComponent(projectId)}`;
}

export function decodeProjectParam(projectParam: string | string[] | undefined): string {
  const raw = Array.isArray(projectParam) ? projectParam.join("/") : projectParam || "";
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}
