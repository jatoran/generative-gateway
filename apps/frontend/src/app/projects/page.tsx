"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getJson } from "@/lib/api";
import { formatUsdAmount } from "@/lib/format";
import { formatCentral, projectHref, type ProjectUsage } from "@/lib/usage";

type ProjectSort = "recent" | "cost" | "tokens" | "requests";

export default function ProjectsPage() {
  const [sort, setSort] = useState<ProjectSort>("recent");
  const projectsQ = useQuery({
    queryKey: ["projects-usage", sort],
    queryFn: () => getJson<{ projects: ProjectUsage[] }>(`/v1/projects/usage?sort=${sort}&limit=250`),
  });

  const projects = useMemo(() => projectsQ.data?.projects || [], [projectsQ.data]);
  const totals = useMemo(() => {
    return projects.reduce(
      (acc, project) => {
        acc.cost += Number(project.usd || 0);
        acc.requests += Number(project.request_count || 0);
        acc.tokens += Number(project.total_tokens || 0);
        return acc;
      },
      { cost: 0, requests: 0, tokens: 0 },
    );
  }, [projects]);

  return (
    <div className="space-y-8">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold bg-gradient-to-r from-white to-slate-400 bg-clip-text text-transparent">Projects</h1>
          <p className="text-sm text-slate-400 mt-1">Project-level activity and usage rollups</p>
        </div>
        <div className="flex items-center gap-2">
          <label className="text-xs text-slate-400 uppercase tracking-wide">Sort</label>
          <select className="px-3 py-2 text-sm" value={sort} onChange={(e) => setSort(e.target.value as ProjectSort)}>
            <option value="recent">Most recent</option>
            <option value="cost">Highest cost</option>
            <option value="tokens">Most tokens</option>
            <option value="requests">Most requests</option>
          </select>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-4 gap-6">
        <div className="card p-6">
          <div className="text-sm text-slate-400 mb-2">Projects</div>
          <div className="text-3xl font-semibold text-white">{projects.length.toLocaleString()}</div>
        </div>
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
      </div>

      <div className="card p-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-white">Project Activity</h2>
          <button className="px-3 py-1.5 text-sm" onClick={() => projectsQ.refetch()}>
            Refresh
          </button>
        </div>
        {projectsQ.isLoading && (
          <div className="flex items-center gap-2 text-slate-400 mb-4">
            <div className="w-4 h-4 border-2 border-slate-400 border-t-transparent rounded-full animate-spin"></div>
            Loading...
          </div>
        )}
        {projectsQ.error instanceof Error && (
          <div className="text-sm text-red-400 mb-4">{projectsQ.error.message}</div>
        )}
        <div className="overflow-x-auto -mx-6">
          <table className="min-w-full text-sm">
            <thead>
              <tr className="text-left text-slate-400 text-xs uppercase tracking-wide">
                <th className="px-6 py-3 font-medium">Project</th>
                <th className="px-4 py-3 font-medium">Last Activity</th>
                <th className="px-4 py-3 font-medium text-right">Requests</th>
                <th className="px-4 py-3 font-medium text-right">Tokens</th>
                <th className="px-4 py-3 font-medium text-right">Cost</th>
                <th className="px-6 py-3 font-medium text-right">Avg Latency</th>
              </tr>
            </thead>
            <tbody className="text-slate-300">
              {projects.map((project) => (
                <tr key={project.project_id} className="border-t border-slate-700/50">
                  <td className="px-6 py-3">
                    <Link href={projectHref(project.project_id)} className="font-mono text-sm text-blue-300 hover:text-white break-all">
                      {project.project_id}
                    </Link>
                    {project.first_seen && (
                      <div className="text-xs text-slate-500 mt-1">First seen {formatCentral(project.first_seen)}</div>
                    )}
                  </td>
                  <td className="px-4 py-3 font-mono text-xs text-slate-400">
                    {project.last_seen ? formatCentral(project.last_seen) : "-"}
                  </td>
                  <td className="px-4 py-3 text-right font-mono">{Number(project.request_count || 0).toLocaleString()}</td>
                  <td className="px-4 py-3 text-right font-mono">{Number(project.total_tokens || 0).toLocaleString()}</td>
                  <td className="px-4 py-3 text-right font-mono text-green-400">{formatUsdAmount(project.usd)}</td>
                  <td className="px-6 py-3 text-right font-mono text-slate-400">{Math.round(Number(project.avg_latency_ms || 0)).toLocaleString()}ms</td>
                </tr>
              ))}
              {projects.length === 0 && !projectsQ.isLoading && (
                <tr>
                  <td className="px-6 py-6 text-slate-500" colSpan={6}>
                    No project usage found.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
