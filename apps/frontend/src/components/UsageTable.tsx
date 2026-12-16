"use client";

import Link from "next/link";
import { formatUsdAmount } from "@/lib/format";
import { formatCentral, projectHref, type UsageEvent } from "@/lib/usage";

type UsageTableProps = {
  events: UsageEvent[];
  loading?: boolean;
  fetching?: boolean;
  pageSize: number;
  nextCursor?: number | null;
  showProjectLinks?: boolean;
  onPageSizeChange: (pageSize: number) => void;
  onRefresh: () => void;
  onNextPage: () => void;
};

export default function UsageTable({
  events,
  loading,
  fetching,
  pageSize,
  nextCursor,
  showProjectLinks = true,
  onPageSizeChange,
  onRefresh,
  onNextPage,
}: UsageTableProps) {
  return (
    <div className="card p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between mb-4">
        <h2 className="text-lg font-semibold text-white">Recent Usage</h2>
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-2">
            <label className="text-xs text-slate-400">Per page</label>
            <select
              className="px-2 py-1 text-sm"
              value={pageSize}
              onChange={(e) => onPageSizeChange(Number(e.target.value))}
            >
              <option value={10}>10</option>
              <option value={20}>20</option>
              <option value={50}>50</option>
              <option value={100}>100</option>
              <option value={250}>250</option>
            </select>
          </div>
          <button className="px-3 py-1.5 text-sm" onClick={onRefresh}>
            Refresh
          </button>
          <button
            className="px-3 py-1.5 text-sm"
            disabled={!nextCursor}
            onClick={onNextPage}
          >
            Next Page
          </button>
        </div>
      </div>
      {(loading || fetching) && (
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
            {events.map((e, i) => (
              <tr key={`${e.request_id}-${i}`} className="border-t border-slate-700/50">
                <td className="px-6 py-3 font-mono text-xs text-slate-400">{formatCentral(e.ts)}</td>
                <td className="px-4 py-3">
                  {e.project_id ? (
                    showProjectLinks ? (
                      <Link
                        href={projectHref(e.project_id)}
                        className="px-2 py-0.5 bg-slate-700/50 rounded text-xs text-blue-300 hover:text-white hover:bg-blue-600/40"
                      >
                        {e.project_id}
                      </Link>
                    ) : (
                      <span className="px-2 py-0.5 bg-slate-700/50 rounded text-xs">{e.project_id}</span>
                    )
                  ) : (
                    <span className="text-slate-500">-</span>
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
                  <span className={`px-2 py-0.5 rounded text-xs ${e.status === 200 ? "bg-green-500/20 text-green-400" : "bg-red-500/20 text-red-400"}`}>
                    {e.status}
                  </span>
                </td>
                <td className="px-4 py-3 text-right font-mono">{e.tokens_in.toLocaleString()}</td>
                <td className="px-4 py-3 text-right font-mono">{e.tokens_out.toLocaleString()}</td>
                <td className="px-4 py-3 text-right font-mono text-green-400">{formatUsdAmount(e.usd_estimate)}</td>
                <td className="px-6 py-3 text-right font-mono text-slate-400">{e.latency_ms}ms</td>
              </tr>
            ))}
            {events.length === 0 && !loading && !fetching && (
              <tr>
                <td className="px-6 py-6 text-slate-500" colSpan={11}>
                  No usage events found.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
