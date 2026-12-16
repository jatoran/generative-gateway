"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { useParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import UsageTable from "@/components/UsageTable";
import { getJson } from "@/lib/api";
import { formatUsdAmount } from "@/lib/format";
import {
  decodeProjectParam,
  rangeBounds,
  type RangeKey,
  type UsageEvent,
  type UsageSummaryRow,
} from "@/lib/usage";

const colors = ["#2563eb", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#ec4899", "#06b6d4", "#84cc16"];

function normalizeSummary(row: UsageSummaryRow): UsageSummaryRow {
  return {
    ...row,
    count: Number(row.count || 0),
    usd: Number(row.usd || 0),
    tokens_in: Number(row.tokens_in || 0),
    tokens_out: Number(row.tokens_out || 0),
    avg_latency_ms: Number(row.avg_latency_ms || 0),
  };
}

function generateDateRange(startDate: string, endDate: string): string[] {
  const dates: string[] = [];
  const start = new Date(startDate);
  const end = new Date(endDate);
  for (let d = new Date(start); d <= end; d.setUTCDate(d.getUTCDate() + 1)) {
    dates.push(d.toISOString().slice(0, 10));
  }
  return dates;
}

function weightedAverageLatency(rows: UsageSummaryRow[]): number {
  const totals = rows.reduce(
    (acc, row) => {
      const count = Number(row.count || 0);
      acc.weighted += Number(row.avg_latency_ms || 0) * count;
      acc.count += count;
      return acc;
    },
    { weighted: 0, count: 0 },
  );
  return totals.count > 0 ? totals.weighted / totals.count : 0;
}

function CustomTooltip({ active, payload, label }: { active?: boolean; payload?: Array<{ dataKey?: string; value?: number; color?: string }>; label?: string }) {
  if (!active || !payload) return null;
  const filtered = payload.filter((p) => p.value && p.value > 0);
  if (filtered.length === 0) return null;
  return (
    <div style={{ backgroundColor: "#1e293b", border: "1px solid #334155", borderRadius: "6px", padding: "8px 12px" }}>
      <div style={{ color: "#f1f5f9", marginBottom: 4 }}>{label}</div>
      {filtered.map((entry) => (
        <div key={entry.dataKey} style={{ color: entry.color, fontSize: 12 }}>
          {entry.dataKey}: {formatUsdAmount(entry.value || 0)}
        </div>
      ))}
    </div>
  );
}

export default function ProjectDetailPage() {
  const params = useParams<{ projectId?: string | string[] }>();
  const projectId = decodeProjectParam(params.projectId);
  const encodedProjectId = encodeURIComponent(projectId);
  const [range, setRange] = useState<RangeKey>("30d");
  const [cursor, setCursor] = useState<number | null>(null);
  const [pageSize, setPageSize] = useState<number>(20);
  const { from, to } = useMemo(() => rangeBounds(range), [range]);

  const summaryPath = (groupBy: string) => {
    let path = `/v1/usage/summary?project_id=${encodedProjectId}&group_by=${groupBy}`;
    if (from && to) {
      path += `&from_=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`;
    }
    return path;
  };

  const dayModelQ = useQuery({
    queryKey: ["project-summary-day-model", projectId, range, from, to],
    queryFn: () => getJson<{ summary: UsageSummaryRow[] }>(summaryPath("day,model")),
    enabled: !!projectId,
  });
  const modelQ = useQuery({
    queryKey: ["project-summary-provider-model", projectId, range, from, to],
    queryFn: () => getJson<{ summary: UsageSummaryRow[] }>(summaryPath("provider,model")),
    enabled: !!projectId,
  });
  const apiKeyQ = useQuery({
    queryKey: ["project-summary-api-key", projectId, range, from, to],
    queryFn: () => getJson<{ summary: UsageSummaryRow[] }>(summaryPath("api_key")),
    enabled: !!projectId,
  });
  const usageQ = useQuery({
    queryKey: ["project-usage-recent", projectId, cursor, pageSize],
    queryFn: () => {
      const base = `/v1/usage/recent?project_id=${encodedProjectId}&limit=${pageSize}`;
      const path = cursor ? `${base}&cursor=${cursor}` : base;
      return getJson<{ events: UsageEvent[]; next: number | null }>(path);
    },
    enabled: !!projectId,
  });

  const dayRows = useMemo(() => (dayModelQ.data?.summary || []).map(normalizeSummary), [dayModelQ.data]);
  const modelRows = useMemo(() => (modelQ.data?.summary || []).map(normalizeSummary), [modelQ.data]);
  const apiKeyRows = useMemo(() => (apiKeyQ.data?.summary || []).map(normalizeSummary), [apiKeyQ.data]);

  const totals = useMemo(() => {
    return modelRows.reduce(
      (acc, row) => {
        acc.cost += row.usd || 0;
        acc.requests += row.count || 0;
        acc.tokens += (row.tokens_in || 0) + (row.tokens_out || 0);
        acc.models.add(row.model || "unknown");
        return acc;
      },
      { cost: 0, requests: 0, tokens: 0, models: new Set<string>() },
    );
  }, [modelRows]);
  const avgLatency = useMemo(() => weightedAverageLatency(modelRows), [modelRows]);

  const { chartData, groupList, chartRangeLabel } = useMemo(() => {
    const dayGroupMap = new Map<string, Map<string, number>>();
    const groupTotals = new Map<string, number>();
    for (const row of dayRows) {
      const day = row.day || "";
      const model = row.model || "unknown";
      const usd = row.usd || 0;
      if (!day) continue;
      if (!dayGroupMap.has(day)) dayGroupMap.set(day, new Map());
      const modelMap = dayGroupMap.get(day)!;
      modelMap.set(model, (modelMap.get(model) || 0) + usd);
      groupTotals.set(model, (groupTotals.get(model) || 0) + usd);
    }

    const groups = Array.from(groupTotals.entries())
      .sort((a, b) => b[1] - a[1])
      .map(([model]) => model);
    const daysWithData = Array.from(dayGroupMap.keys()).sort();
    if (daysWithData.length === 0) return { chartData: [], groupList: groups, chartRangeLabel: "day" };

    const shouldAggregateByMonth = range === "all" && daysWithData.length > 60;
    if (shouldAggregateByMonth) {
      const monthGroupMap = new Map<string, Map<string, number>>();
      for (const [day, modelMap] of dayGroupMap.entries()) {
        const month = day.slice(0, 7);
        if (!monthGroupMap.has(month)) monthGroupMap.set(month, new Map());
        const target = monthGroupMap.get(month)!;
        for (const [model, usd] of modelMap.entries()) {
          target.set(model, (target.get(model) || 0) + usd);
        }
      }
      return {
        chartRangeLabel: "month",
        groupList: groups,
        chartData: Array.from(monthGroupMap.entries())
          .sort(([a], [b]) => a.localeCompare(b))
          .map(([day, modelMap]) => {
            const entry: Record<string, string | number> = { day };
            for (const model of groups) entry[model] = Number((modelMap.get(model) || 0).toFixed(6));
            return entry;
          }),
      };
    }

    const allDays = from && to && range !== "all"
      ? generateDateRange(from.slice(0, 10), to.slice(0, 10))
      : generateDateRange(daysWithData[0], daysWithData[daysWithData.length - 1]);
    return {
      chartRangeLabel: "day",
      groupList: groups,
      chartData: allDays.map((day) => {
        const modelMap = dayGroupMap.get(day);
        const entry: Record<string, string | number> = { day };
        for (const model of groups) entry[model] = Number((modelMap?.get(model) || 0).toFixed(6));
        return entry;
      }),
    };
  }, [dayRows, from, to, range]);

  const isLoading = dayModelQ.isLoading || modelQ.isLoading || apiKeyQ.isLoading;
  const noUsage = !isLoading && modelRows.length === 0 && (usageQ.data?.events || []).length === 0;

  return (
    <div className="space-y-8">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <Link href="/projects" className="text-sm text-blue-300 hover:text-white">
            Back to projects
          </Link>
          <h1 className="text-2xl font-bold bg-gradient-to-r from-white to-slate-400 bg-clip-text text-transparent mt-2 break-all">{projectId}</h1>
          <p className="text-sm text-slate-400 mt-1">Project activity, cost, and request history</p>
        </div>
        <div className="flex items-center gap-2">
          <label className="text-xs text-slate-400 uppercase tracking-wide">Range</label>
          <select
            className="px-3 py-2 text-sm"
            value={range}
            onChange={(e) => {
              setRange(e.target.value as RangeKey);
              setCursor(null);
            }}
          >
            <option value="24h">Last 24h</option>
            <option value="7d">Last 7d</option>
            <option value="30d">Last 30d</option>
            <option value="all">All time</option>
          </select>
        </div>
      </div>

      {noUsage && (
        <div className="card p-6 text-slate-400">
          No usage found for this project.
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-4 gap-6">
        <div className="card p-6">
          <div className="text-sm text-slate-400 mb-2">Total Cost</div>
          <div className="text-3xl font-semibold text-white">{formatUsdAmount(totals.cost)}</div>
        </div>
        <div className="card p-6">
          <div className="text-sm text-slate-400 mb-2">Requests</div>
          <div className="text-3xl font-semibold text-white">{totals.requests.toLocaleString()}</div>
        </div>
        <div className="card p-6">
          <div className="text-sm text-slate-400 mb-2">Tokens</div>
          <div className="text-3xl font-semibold text-white">{totals.tokens.toLocaleString()}</div>
        </div>
        <div className="card p-6">
          <div className="text-sm text-slate-400 mb-2">Avg Latency</div>
          <div className="text-3xl font-semibold text-white">{Math.round(avgLatency).toLocaleString()}ms</div>
        </div>
      </div>

      <div className="card p-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-white">Cost by Model</h2>
          <span className="text-xs text-slate-500">Grouped by {chartRangeLabel}</span>
        </div>
        {isLoading && (
          <div className="flex items-center gap-2 text-slate-400 mb-4">
            <div className="w-4 h-4 border-2 border-slate-400 border-t-transparent rounded-full animate-spin"></div>
            Loading...
          </div>
        )}
        <div className="h-80">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={chartData} margin={{ bottom: 50 }}>
              <XAxis dataKey="day" tick={{ fontSize: 11, fill: "#94a3b8" }} axisLine={{ stroke: "#334155" }} tickLine={{ stroke: "#334155" }} />
              <YAxis tick={{ fontSize: 11, fill: "#94a3b8" }} axisLine={{ stroke: "#334155" }} tickLine={{ stroke: "#334155" }} />
              <Tooltip content={<CustomTooltip />} wrapperStyle={{ zIndex: 100 }} />
              {groupList.map((model, i) => (
                <Bar key={model} dataKey={model} stackId="a" fill={colors[i % colors.length]} radius={[2, 2, 0, 0]} />
              ))}
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-6">
        <div className="card p-6">
          <h2 className="text-lg font-semibold text-white mb-4">Provider and Model Breakdown</h2>
          <div className="overflow-x-auto -mx-6">
            <table className="min-w-full text-sm">
              <thead>
                <tr className="text-left text-slate-400 text-xs uppercase tracking-wide">
                  <th className="px-6 py-3 font-medium">Provider</th>
                  <th className="px-4 py-3 font-medium">Model</th>
                  <th className="px-4 py-3 font-medium text-right">Requests</th>
                  <th className="px-6 py-3 font-medium text-right">Cost</th>
                </tr>
              </thead>
              <tbody className="text-slate-300">
                {modelRows.map((row) => (
                  <tr key={`${row.provider}-${row.model}`} className="border-t border-slate-700/50">
                    <td className="px-6 py-3">{row.provider || "-"}</td>
                    <td className="px-4 py-3 font-mono text-xs">{row.model || "unknown"}</td>
                    <td className="px-4 py-3 text-right font-mono">{Number(row.count || 0).toLocaleString()}</td>
                    <td className="px-6 py-3 text-right font-mono text-green-400">{formatUsdAmount(row.usd)}</td>
                  </tr>
                ))}
                {modelRows.length === 0 && !isLoading && (
                  <tr>
                    <td className="px-6 py-6 text-slate-500" colSpan={4}>No model usage found.</td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        <div className="card p-6">
          <h2 className="text-lg font-semibold text-white mb-4">API Key Breakdown</h2>
          <div className="overflow-x-auto -mx-6">
            <table className="min-w-full text-sm">
              <thead>
                <tr className="text-left text-slate-400 text-xs uppercase tracking-wide">
                  <th className="px-6 py-3 font-medium">API Key</th>
                  <th className="px-4 py-3 font-medium text-right">Requests</th>
                  <th className="px-4 py-3 font-medium text-right">Tokens</th>
                  <th className="px-6 py-3 font-medium text-right">Cost</th>
                </tr>
              </thead>
              <tbody className="text-slate-300">
                {apiKeyRows.map((row) => (
                  <tr key={row.api_key || "default"} className="border-t border-slate-700/50">
                    <td className="px-6 py-3 font-mono text-xs">{row.api_key || "default"}</td>
                    <td className="px-4 py-3 text-right font-mono">{Number(row.count || 0).toLocaleString()}</td>
                    <td className="px-4 py-3 text-right font-mono">{Number((row.tokens_in || 0) + (row.tokens_out || 0)).toLocaleString()}</td>
                    <td className="px-6 py-3 text-right font-mono text-green-400">{formatUsdAmount(row.usd)}</td>
                  </tr>
                ))}
                {apiKeyRows.length === 0 && !isLoading && (
                  <tr>
                    <td className="px-6 py-6 text-slate-500" colSpan={4}>No API key usage found.</td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <UsageTable
        events={usageQ.data?.events || []}
        loading={usageQ.isLoading}
        fetching={usageQ.isFetching}
        pageSize={pageSize}
        nextCursor={usageQ.data?.next}
        showProjectLinks={false}
        onPageSizeChange={(nextPageSize) => {
          setPageSize(nextPageSize);
          setCursor(null);
        }}
        onRefresh={() => usageQ.refetch()}
        onNextPage={() => setCursor(usageQ.data?.next ?? null)}
      />
    </div>
  );
}
