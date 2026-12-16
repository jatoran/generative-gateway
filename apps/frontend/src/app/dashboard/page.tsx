"use client";
import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { getJson } from "@/lib/api";
import { formatUsdAmount } from "@/lib/format";
import { projectHref } from "@/lib/usage";
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer } from "recharts";
import CreditBalances from "@/components/CreditBalances";
import ExternalUsage, { costGroupLabel, EXTERNAL_LABEL, EXTERNAL_PROJECT, type ExternalSummary } from "@/components/ExternalUsage";
import type { UsageSummaryRow } from "@/lib/usage";

function formatCentral(ts: string): string {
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

type Granularity = "day" | "hour";

const CHART_TIMEZONE = "America/Chicago"; // Central time — matches the recent-usage table

// Convert a UTC hourly bucket ("YYYY-MM-DDTHH") to its Central-time calendar parts.
// A whole UTC hour always falls within a single Central hour/day (Central offset is a
// whole number of hours), so this re-bucketing is exact and DST-aware.
const _centralPartsCache = new Map<string, { day: string; hour: string }>();
function utcHourToCentralParts(hourUtc: string): { day: string; hour: string } {
  const cached = _centralPartsCache.get(hourUtc);
  if (cached) return cached;
  const d = new Date(`${hourUtc}:00:00Z`);
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: CHART_TIMEZONE,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    hour12: false,
  }).formatToParts(d);
  const get = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  let hh = get("hour");
  if (hh === "24") hh = "00"; // en-CA renders midnight as "24"
  const res = { day: `${get("year")}-${get("month")}-${get("day")}`, hour: hh };
  _centralPartsCache.set(hourUtc, res);
  return res;
}

// Format a chart bucket key for display (buckets are already in Central time).
// Day buckets look like "2026-05-28"; hour buckets like "2026-05-28T14".
function formatBucketLabel(bucket: string, granularity: Granularity, full = false): string {
  if (granularity === "hour" && bucket.includes("T")) {
    const [date, hour] = bucket.split("T");
    return full ? `${date.slice(5)} ${hour.slice(0, 2)}:00 CT` : `${date.slice(5)} ${hour.slice(0, 2)}h`;
  }
  return bucket;
}

type Event = {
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

function CustomTooltip({ active, payload, label, granularity }: { active?: boolean; payload?: Array<{ dataKey?: string; value?: number; color?: string }>; label?: string; granularity?: Granularity }) {
  if (!active || !payload) return null;
  const filtered = payload.filter((p) => p.value && p.value > 0);
  if (filtered.length === 0) return null;
  const displayLabel = label != null ? formatBucketLabel(String(label), granularity ?? "day", true) : "";
  return (
    <div style={{ backgroundColor: "#1e293b", border: "1px solid #334155", borderRadius: "6px", padding: "8px 12px" }}>
      <div style={{ color: "#f1f5f9", marginBottom: 4 }}>{displayLabel}</div>
      {filtered.map((entry) => (
        <div key={entry.dataKey} style={{ color: entry.color, fontSize: 12 }}>
          {costGroupLabel(entry.dataKey || "")}: ${entry.value?.toFixed(6)}
        </div>
      ))}
    </div>
  );
}

export default function DashboardPage() {
  const [filterProjectId, setFilterProjectId] = useState<string>("");
  const [range, setRange] = useState<"24h" | "7d" | "30d" | "all">(() => {
    if (typeof window !== "undefined") {
      const saved = localStorage.getItem("dashboard_range");
      if (saved === "24h" || saved === "7d" || saved === "30d" || saved === "all") return saved;
    }
    return "30d";
  });
  const [chartGroupBy, setChartGroupBy] = useState<"model" | "project" | "api_key">(() => {
    if (typeof window !== "undefined") {
      const saved = localStorage.getItem("dashboard_chartGroupBy");
      if (saved === "model" || saved === "project" || saved === "api_key") return saved;
    }
    return "model";
  });
  const [granularity, setGranularity] = useState<Granularity>(() => {
    if (typeof window !== "undefined") {
      const saved = localStorage.getItem("dashboard_granularity");
      if (saved === "day" || saved === "hour") return saved;
    }
    return "day";
  });
  const [cursor, setCursor] = useState<number | null>(null);
  const [pageSize, setPageSize] = useState<number>(20);
  const [currentTime, setCurrentTime] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setCurrentTime(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);
  const externalOnly = filterProjectId === EXTERNAL_PROJECT;
  const includeExternal = !filterProjectId || externalOnly;

  const { from, to } = useMemo(() => {
    const now = new Date(currentTime);
    const endISODate = now.toISOString().slice(0, 10); // YYYY-MM-DD for day grouping
    if (range === "all") {
      return { from: "", to: "" };
    }
    if (range === "24h") {
      const start = new Date(currentTime - 24 * 3600 * 1000);
      return { from: start.toISOString().slice(0, 19), to: now.toISOString().slice(0, 19) };
    }
    if (range === "30d") {
      const start = new Date(currentTime - 30 * 24 * 3600 * 1000);
      return { from: start.toISOString().slice(0, 10), to: endISODate };
    }
    // default 7d
    const start = new Date(currentTime - 7 * 24 * 3600 * 1000);
    return { from: start.toISOString().slice(0, 10), to: endISODate };
  }, [range, currentTime]);

  // Summary query for charts.
  // Always fetch UTC hourly buckets; daily/hourly Central buckets are derived client-side
  // so the day/hour toggle never needs a refetch and day boundaries land in Central time.
  const { data, isLoading, refetch } = useQuery({
    enabled: !externalOnly,
    refetchInterval: 60_000,
    queryKey: ["summary", filterProjectId || "ALL", range, from, to, chartGroupBy],
    queryFn: () => {
      let base = `/v1/usage/summary?group_by=hour,${chartGroupBy}`;
      if (from && to) {
        base += `&from_=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`;
      }
      const path = filterProjectId ? `${base}&project_id=${encodeURIComponent(filterProjectId)}` : base;
      return getJson<{ summary: UsageSummaryRow[] }>(path);
    },
  });

  const external = useQuery({
    queryKey: ["external-usage", from, to],
    enabled: includeExternal,
    refetchInterval: 60_000,
    queryFn: () => getJson<ExternalSummary>(`/v1/usage/external?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`),
  });

  // Recent usage query for table
  const { data: usageData, isLoading: usageLoading, refetch: usageRefetch, isFetching: usageFetching } = useQuery({
    enabled: !externalOnly,
    queryKey: ["usage", filterProjectId || "ALL", cursor, pageSize],
    queryFn: () => {
      const base = `/v1/usage/recent?limit=${pageSize}`;
      const q = filterProjectId ? `${base}&project_id=${encodeURIComponent(filterProjectId)}` : base;
      const path = cursor ? `${q}&cursor=${cursor}` : q;
      return getJson<{ events: Event[]; next: number | null }>(path);
    },
  });

  const gatewayRows = (externalOnly ? [] : data?.summary || []).map((r) => ({
    ...r,
    usd: Number(r.usd || 0),
    tokens_in: Number(r.tokens_in || 0),
    tokens_out: Number(r.tokens_out || 0),
  }));
  const rows: UsageSummaryRow[] = [...gatewayRows, ...(includeExternal ? external.data?.hours || [] : []).map((r) => ({
    ...r, project: EXTERNAL_PROJECT, model: EXTERNAL_PROJECT, api_key: EXTERNAL_PROJECT, tokens_in: 0, tokens_out: 0,
  }))];
  const totalCost = gatewayRows.reduce((sum, r) => sum + r.usd, 0) + (includeExternal ? external.data?.usd || 0 : 0);

  // Helper to generate all day buckets ("YYYY-MM-DD") in a range
  const generateDateRange = (startDate: string, endDate: string): string[] => {
    const dates: string[] = [];
    const start = new Date(startDate);
    const end = new Date(endDate);
    for (let d = new Date(start); d <= end; d.setUTCDate(d.getUTCDate() + 1)) {
      dates.push(d.toISOString().slice(0, 10));
    }
    return dates;
  };

  // Helper to generate hourly buckets ("YYYY-MM-DDTHH", UTC) between two hour buckets
  const MAX_HOUR_BUCKETS = 720; // cap gap-filling at ~30 days of hourly bars
  const generateHourRange = (startHour: string, endHour: string): string[] => {
    const buckets: string[] = [];
    const start = new Date(`${startHour}:00:00Z`);
    const end = new Date(`${endHour}:00:00Z`);
    for (let d = new Date(start); d <= end && buckets.length < MAX_HOUR_BUCKETS; d.setUTCHours(d.getUTCHours() + 1)) {
      buckets.push(d.toISOString().slice(0, 13));
    }
    return buckets;
  };

  // Aggregate per Central-time bucket (day or hour) per grouping key for the stacked bar chart.
  // Server rows are UTC hourly buckets; we convert each to its Central day/hour here.
  const groupKey = chartGroupBy === "project" ? "project" : chartGroupBy === "api_key" ? "api_key" : "model";
  const bucketGroupMap = new Map<string, Map<string, number>>();
  const allGroups = new Set<string>();
  for (const r of rows) {
    const hourUtc = r.hour || "";
    if (!hourUtc) continue;
    const central = utcHourToCentralParts(hourUtc);
    const bucket = granularity === "hour" ? `${central.day}T${central.hour}` : central.day;
    const group = r[groupKey] || (chartGroupBy === "project" ? "(no project)" : chartGroupBy === "api_key" ? "default" : "unknown");
    allGroups.add(group);
    if (!bucketGroupMap.has(bucket)) bucketGroupMap.set(bucket, new Map());
    const gMap = bucketGroupMap.get(bucket)!;
    gMap.set(group, (gMap.get(group) || 0) + (r.usd || 0));
  }

  // Buckets that actually have data, chronologically sorted
  const bucketsWithData = Array.from(bucketGroupMap.keys()).filter(Boolean).sort();

  // Month rollup only applies to the daily all-time view with many days
  const shouldAggregateByMonth = granularity === "day" && range === "all" && bucketsWithData.length > 60;

  // Build chart data with gap filling or month aggregation
  const chartData = (() => {
    if (bucketsWithData.length === 0) return [];

    if (shouldAggregateByMonth) {
      // Aggregate by month for all-time daily view
      const monthGroupMap = new Map<string, Map<string, number>>();
      for (const [bucket, gMap] of bucketGroupMap.entries()) {
        const month = bucket.slice(0, 7); // YYYY-MM
        if (!monthGroupMap.has(month)) monthGroupMap.set(month, new Map());
        const mm = monthGroupMap.get(month)!;
        for (const [g, usd] of gMap.entries()) {
          mm.set(g, (mm.get(g) || 0) + usd);
        }
      }
      return Array.from(monthGroupMap.entries())
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([month, gMap]) => {
          const entry: Record<string, string | number> = { bucket: month };
          for (const g of allGroups) {
            entry[g] = Number((gMap.get(g) || 0).toFixed(6));
          }
          return entry;
        });
    }

    // Determine the full set of buckets to render (gap-filled)
    let allBuckets: string[];
    if (granularity === "hour") {
      const first = new Date(`${bucketsWithData[0]}:00:00Z`).getTime();
      const last = new Date(`${bucketsWithData[bucketsWithData.length - 1]}:00:00Z`).getTime();
      const spanHours = Math.round((last - first) / 3600000) + 1;
      // If the span is too wide to gap-fill, plot only buckets with data
      allBuckets = spanHours > MAX_HOUR_BUCKETS
        ? bucketsWithData
        : generateHourRange(bucketsWithData[0], bucketsWithData[bucketsWithData.length - 1]);
    } else {
      // Daily: gap-fill across the Central days present in the data. (Bounds come from the
      // data rather than the UTC from/to so the bars stay aligned to Central calendar days.)
      allBuckets = generateDateRange(bucketsWithData[0], bucketsWithData[bucketsWithData.length - 1]);
    }

    return allBuckets.map((bucket) => {
      const gMap = bucketGroupMap.get(bucket);
      const entry: Record<string, string | number> = { bucket };
      for (const g of allGroups) {
        entry[g] = gMap ? Number((gMap.get(g) || 0).toFixed(6)) : 0;
      }
      return entry;
    });
  })();
  const groupList = Array.from(allGroups);
  // Color palette for models
  const colors = ["#2563eb", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#ec4899", "#06b6d4", "#84cc16"];
  const rangeText = range === "24h" ? "24h" : range;

  const handleApplyFilter = () => {
    setCursor(null);
    if (!externalOnly) { refetch(); usageRefetch(); }
    if (includeExternal) external.refetch();
  };

  const handleClearFilter = () => {
    setFilterProjectId("");
    setCursor(null);
    refetch();
    usageRefetch();
  };

  return (
    <div className="space-y-8">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold bg-gradient-to-r from-white to-slate-400 bg-clip-text text-transparent">Dashboard</h1>
          <p className="text-sm text-slate-400 mt-1">Usage analytics and cost tracking</p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-2">
            <label className="text-xs text-slate-400 uppercase tracking-wide">Project</label>
            <input
              className="px-3 py-2 text-sm w-44"
              placeholder="All projects"
              value={externalOnly ? EXTERNAL_LABEL : filterProjectId}
              onChange={(e) => setFilterProjectId(e.target.value)}
            />
            <button className="px-2 py-2 text-xs text-amber-300" onClick={() => { setFilterProjectId(EXTERNAL_PROJECT); setCursor(null); }}>External usage</button>
          </div>
          <div className="flex items-center gap-2">
            <label className="text-xs text-slate-400 uppercase tracking-wide">Range</label>
            <select
              className="px-3 py-2 text-sm"
              value={range}
              onChange={(e) => {
                const v = e.target.value as "24h" | "7d" | "30d" | "all";
                setRange(v);
                localStorage.setItem("dashboard_range", v);
              }}
            >
              <option value="24h">Last 24h</option>
              <option value="7d">Last 7d</option>
              <option value="30d">Last 30d</option>
              <option value="all">All time</option>
            </select>
          </div>
          <button className="px-4 py-2 text-sm bg-blue-600 hover:bg-blue-500 border-blue-500" onClick={handleApplyFilter}>
            Apply
          </button>
          <button className="px-4 py-2 text-sm" onClick={handleClearFilter}>
            Reset
          </button>
        </div>
      </div>

      {/* Upstream account balances. Independent of the range/project filters
          below: credits are a gateway-wide upstream concern, not per-project. */}
      <CreditBalances />

      {includeExternal && <ExternalUsage data={external.data} error={external.isError} loading={external.isLoading} />}

      {isLoading && (
        <div className="flex items-center gap-2 text-slate-400">
          <div className="w-4 h-4 border-2 border-slate-400 border-t-transparent rounded-full animate-spin"></div>
          Loading...
        </div>
      )}

      {/* Stats Cards */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
        <div className="card p-6">
          <div className="flex items-center gap-3 mb-3">
            <div className="w-10 h-10 rounded-lg bg-gradient-to-br from-green-500/20 to-emerald-500/20 flex items-center justify-center">
              <span className="text-green-400 text-lg">$</span>
            </div>
            <span className="text-sm text-slate-400">Total Cost ({rangeText})</span>
          </div>
          <div className="text-3xl font-semibold text-white">${totalCost.toFixed(4)}</div>
          {includeExternal && <div className="text-xs text-slate-500 mt-2">Includes estimated external spending for covered periods</div>}
        </div>
        <div className="card p-6">
          <div className="flex items-center gap-3 mb-3">
            <div className="w-10 h-10 rounded-lg bg-gradient-to-br from-blue-500/20 to-cyan-500/20 flex items-center justify-center">
              <span className="text-blue-400 text-lg">⚡</span>
            </div>
            <span className="text-sm text-slate-400">Total Tokens ({rangeText})</span>
          </div>
          <div className="text-3xl font-semibold text-white">{rows.reduce((a, b) => a + ((b.tokens_in || 0) + (b.tokens_out || 0)), 0).toLocaleString()}</div>
        </div>
        <div className="card p-6">
          <div className="flex items-center gap-3 mb-3">
            <div className="w-10 h-10 rounded-lg bg-gradient-to-br from-purple-500/20 to-pink-500/20 flex items-center justify-center">
              <span className="text-purple-400 text-lg">◆</span>
            </div>
            <span className="text-sm text-slate-400">{chartGroupBy === "project" ? "Projects" : chartGroupBy === "api_key" ? "API Keys" : "Models Used"}</span>
          </div>
          <div className="text-3xl font-semibold text-white">{Array.from(allGroups).filter((g) => g !== EXTERNAL_PROJECT).length}</div>
        </div>
      </div>
      {/* Chart */}
      <div className="card p-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-white">
            Cost by {chartGroupBy === "model" ? "Model" : chartGroupBy === "project" ? "Project" : "API Key"}
            <span className="text-slate-400 font-normal"> · {granularity === "hour" ? "hourly" : "daily"} · Central time</span>
          </h2>
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-center rounded-lg overflow-hidden border border-slate-600">
              <button
                className={`px-3 py-1.5 text-xs font-medium transition-colors ${granularity === "day" ? "bg-blue-600 text-white" : "bg-transparent text-slate-400 hover:text-white"}`}
                onClick={() => { setGranularity("day"); localStorage.setItem("dashboard_granularity", "day"); }}
              >
                Daily
              </button>
              <button
                className={`px-3 py-1.5 text-xs font-medium transition-colors ${granularity === "hour" ? "bg-blue-600 text-white" : "bg-transparent text-slate-400 hover:text-white"}`}
                onClick={() => { setGranularity("hour"); localStorage.setItem("dashboard_granularity", "hour"); }}
              >
                Hourly
              </button>
            </div>
            <div className="flex items-center rounded-lg overflow-hidden border border-slate-600">
              <button
                className={`px-3 py-1.5 text-xs font-medium transition-colors ${chartGroupBy === "model" ? "bg-blue-600 text-white" : "bg-transparent text-slate-400 hover:text-white"}`}
                onClick={() => { setChartGroupBy("model"); localStorage.setItem("dashboard_chartGroupBy", "model"); }}
              >
                By Model
              </button>
              <button
                className={`px-3 py-1.5 text-xs font-medium transition-colors ${chartGroupBy === "project" ? "bg-blue-600 text-white" : "bg-transparent text-slate-400 hover:text-white"}`}
                onClick={() => { setChartGroupBy("project"); localStorage.setItem("dashboard_chartGroupBy", "project"); }}
              >
                By Project
              </button>
              <button
                className={`px-3 py-1.5 text-xs font-medium transition-colors ${chartGroupBy === "api_key" ? "bg-blue-600 text-white" : "bg-transparent text-slate-400 hover:text-white"}`}
                onClick={() => { setChartGroupBy("api_key"); localStorage.setItem("dashboard_chartGroupBy", "api_key"); }}
              >
                By API Key
              </button>
            </div>
          </div>
        </div>
        <div className="h-80">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={chartData} margin={{ bottom: 50 }}>
              <XAxis
                dataKey="bucket"
                tick={{ fontSize: 11, fill: '#94a3b8' }}
                axisLine={{ stroke: '#334155' }}
                tickLine={{ stroke: '#334155' }}
                tickFormatter={(v: string) => formatBucketLabel(v, granularity)}
                interval={granularity === "hour" ? "preserveStartEnd" : "preserveEnd"}
                minTickGap={granularity === "hour" ? 24 : 5}
              />
              <YAxis tick={{ fontSize: 11, fill: '#94a3b8' }} axisLine={{ stroke: '#334155' }} tickLine={{ stroke: '#334155' }} />
              <Tooltip
                content={<CustomTooltip granularity={granularity} />}
                wrapperStyle={{ zIndex: 100 }}
              />
              {groupList.map((g, i) => (
                <Bar key={g} dataKey={g} name={costGroupLabel(g)} stackId="a" fill={g === EXTERNAL_PROJECT ? "#fbbf24" : colors[i % colors.length]} radius={[2, 2, 0, 0]} />
              ))}
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>

      {/* Recent Usage Section */}
      {externalOnly ? <div className="card p-6 text-sm text-slate-400">External usage is an account-level estimate and has no gateway request records.</div> : <>
      <div className="card p-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-white">Recent Usage</h2>
          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2">
              <label className="text-xs text-slate-400">Per page</label>
              <select
                className="px-2 py-1 text-sm"
                value={pageSize}
                onChange={(e) => { setPageSize(Number(e.target.value)); setCursor(null); }}
              >
                <option value={10}>10</option>
                <option value={20}>20</option>
                <option value={50}>50</option>
                <option value={100}>100</option>
                <option value={250}>250</option>
              </select>
            </div>
            <button className="px-3 py-1.5 text-sm" onClick={() => usageRefetch()}>
              Refresh
            </button>
            <button
              className="px-3 py-1.5 text-sm"
              disabled={!usageData?.next}
              onClick={() => setCursor(usageData?.next ?? null)}
            >
              Next Page →
            </button>
          </div>
        </div>
        {(usageLoading || usageFetching) && (
          <div className="flex items-center gap-2 text-slate-400 mb-4">
            <div className="w-4 h-4 border-2 border-slate-400 border-t-transparent rounded-full animate-spin"></div>
            Loading...
          </div>
        )}
        <div className="overflow-x-auto -mx-6">
          <table className="min-w-full text-sm">
            <thead>
              <tr className="text-left text-slate-400 text-xs uppercase tracking-wide">
                <th className="px-6 py-3 font-medium">Time</th>
                <th className="px-4 py-3 font-medium">Project</th>
                <th className="px-4 py-3 font-medium">Provider</th>
                <th className="px-4 py-3 font-medium">API Key</th>
                <th className="px-4 py-3 font-medium">Model</th>
                <th className="px-4 py-3 font-medium">Op</th>
                <th className="px-4 py-3 font-medium">Status</th>
                <th className="px-4 py-3 font-medium text-right">In</th>
                <th className="px-4 py-3 font-medium text-right">Out</th>
                <th className="px-4 py-3 font-medium text-right">Cost</th>
                <th className="px-6 py-3 font-medium text-right">Latency</th>
              </tr>
            </thead>
            <tbody className="text-slate-300">
              {(usageData?.events || []).map((e, i) => (
                <tr key={`${e.request_id}-${i}`} className="border-t border-slate-700/50">
                  <td className="px-6 py-3 font-mono text-xs text-slate-400">{formatCentral(e.ts)}</td>
                  <td className="px-4 py-3">
                    {e.project_id ? (
                      <Link
                        href={projectHref(e.project_id)}
                        className="px-2 py-0.5 bg-slate-700/50 rounded text-xs text-blue-300 hover:text-white hover:bg-blue-600/40"
                      >
                        {e.project_id}
                      </Link>
                    ) : (
                      <span className="text-slate-500">—</span>
                    )}
                  </td>
                  <td className="px-4 py-3">{e.provider}</td>
                  <td className="px-4 py-3 font-mono text-xs">
                    {e.api_key_label && e.api_key_label !== "default" ? (
                      <span className="px-2 py-0.5 bg-amber-500/20 text-amber-400 rounded text-xs">{e.api_key_label}</span>
                    ) : (
                      <span className="text-slate-500">default</span>
                    )}
                  </td>
                  <td className="px-4 py-3 font-mono text-xs">{e.model_id}</td>
                  <td className="px-4 py-3">
                    <span className="px-2 py-0.5 bg-blue-500/20 text-blue-400 rounded text-xs">{e.op}</span>
                  </td>
                  <td className="px-4 py-3">
                    <span className={`px-2 py-0.5 rounded text-xs ${e.status === 200 ? 'bg-green-500/20 text-green-400' : 'bg-red-500/20 text-red-400'}`}>
                      {e.status}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-right font-mono">{e.tokens_in.toLocaleString()}</td>
                  <td className="px-4 py-3 text-right font-mono">{e.tokens_out.toLocaleString()}</td>
                  <td className="px-4 py-3 text-right font-mono text-green-400">{formatUsdAmount(e.usd_estimate)}</td>
                  <td className="px-6 py-3 text-right font-mono text-slate-400">{e.latency_ms}ms</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      </>}
    </div>
  );
}
