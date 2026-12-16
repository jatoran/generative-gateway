"use client";
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getJson } from "@/lib/api";
import { formatUsdAmount } from "@/lib/format";

function formatCentral(ts: string): string {
  const d = new Date(ts);
  // Format to US Central time without ms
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
};

export default function UsagePage() {
  const [cursor, setCursor] = useState<number | null>(null);
  // Default to ALL projects by default (blank filter)
  const [filterProjectId, setFilterProjectId] = useState<string>("");
  const { data, isLoading, refetch, isFetching } = useQuery({
    queryKey: ["usage", filterProjectId || "ALL", cursor],
    queryFn: () => {
      const base = "/v1/usage/recent?limit=50";
      const q = filterProjectId ? `${base}&project_id=${encodeURIComponent(filterProjectId)}` : base;
      const path = cursor ? `${q}&cursor=${cursor}` : q;
      return getJson<{ events: Event[]; next: number | null }>(path);
    },
  });

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Recent Usage</h1>
      <div className="flex items-center gap-2">
        <label className="text-sm opacity-80">Project ID</label>
        <input
          className="px-2 py-1 border rounded bg-transparent"
          placeholder="(blank = all projects)"
          value={filterProjectId}
          onChange={(e) => setFilterProjectId(e.target.value)}
        />
        <button
          className="px-3 py-1 border rounded"
          onClick={() => {
            setCursor(null);
            refetch();
          }}
        >
          Apply
        </button>
        <button
          className="px-3 py-1 border rounded"
          onClick={() => {
            setFilterProjectId("");
            setCursor(null);
            refetch();
          }}
        >
          All Projects
        </button>
      </div>
      {(isLoading || isFetching) && <div>Loading...</div>}
      <table className="min-w-full border text-sm border-slate-700">
        <thead className="bg-slate-800">
          <tr>
            <th className="p-2 border border-slate-700">Time</th>
            <th className="p-2 border border-slate-700">Project</th>
            <th className="p-2 border border-slate-700">Provider</th>
            <th className="p-2 border border-slate-700">Model</th>
            <th className="p-2 border border-slate-700">Op</th>
            <th className="p-2 border border-slate-700">Status</th>
            <th className="p-2 border border-slate-700">In</th>
            <th className="p-2 border border-slate-700">Out</th>
            <th className="p-2 border border-slate-700">USD</th>
            <th className="p-2 border border-slate-700">Latency</th>
          </tr>
        </thead>
        <tbody>
          {(data?.events || []).map((e, i) => (
            <tr key={`${e.request_id}-${i}`}>
              <td className="p-2 border border-slate-700">{formatCentral(e.ts)}</td>
              <td className="p-2 border border-slate-700">{e.project_id || ""}</td>
              <td className="p-2 border border-slate-700">{e.provider}</td>
              <td className="p-2 border border-slate-700">{e.model_id}</td>
              <td className="p-2 border border-slate-700">{e.op}</td>
              <td className="p-2 border border-slate-700">{e.status}</td>
              <td className="p-2 border border-slate-700 text-right">{e.tokens_in.toLocaleString()}</td>
              <td className="p-2 border border-slate-700 text-right">{e.tokens_out.toLocaleString()}</td>
              <td className="p-2 border border-slate-700">{formatUsdAmount(e.usd_estimate)}</td>
              <td className="p-2 border border-slate-700">{e.latency_ms} ms</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="flex gap-2">
        <button
          className="px-3 py-1 border rounded"
          onClick={() => refetch()}
        >
          Refresh
        </button>
        <button
          className="px-3 py-1 border rounded"
          disabled={!data?.next}
          onClick={() => setCursor(data?.next ?? null)}
        >
          Next Page
        </button>
      </div>
    </div>
  );
}
