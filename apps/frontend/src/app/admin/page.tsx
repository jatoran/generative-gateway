"use client";
import React, { useEffect, useState } from "react";
import { postJson, getJson } from "@/lib/api";

export default function AdminPage() {
  const [msg, setMsg] = useState<string | null>(null);
  const [projectId, setProjectId] = useState(process.env.NEXT_PUBLIC_PROJECT_ID || "myapp");
  const [dailyUsd, setDailyUsd] = useState("5.0");
  const [dailyUnits, setDailyUnits] = useState("0");
  const [apiKey, setApiKey] = useState("");
  const [hmac, setHmac] = useState("");
  const [status, setStatus] = useState<{ pricing_last?: string } | null>(null);

  async function loadStatus() {
    try {
      const json = await getJson<{ pricing_last?: string }>(`/v1/admin/refresh/status`);
      setStatus(json as any);
    } catch { }
  }
  useEffect(() => { loadStatus(); }, []);

  async function action(path: string, payload: any) {
    setMsg(null);
    try {
      const res = await postJson<any>(path, payload);
      setMsg(JSON.stringify(res));
    } catch (e: any) {
      setMsg(e?.message || "Request failed");
    }
  }

  return (
    <div className="space-y-6">
      <h1 className="text-xl font-semibold">Admin</h1>
      <div className="flex flex-wrap gap-2 items-center">
        <button onClick={async () => { await action("/v1/admin/catalog/reload", {}); await loadStatus(); }} className="px-3 py-1 border rounded border-slate-700 bg-slate-800">Reload Catalog</button>
        <button onClick={async () => { await action("/v1/admin/pricing/refresh?provider=openrouter", {}); await loadStatus(); }} className="px-3 py-1 border rounded border-slate-700 bg-slate-800">Pricing Refresh</button>
        <button onClick={async () => { await action("/v1/admin/pricing/refresh?provider=openrouter&full=true", {}); await loadStatus(); }} className="px-3 py-1 border rounded border-slate-700 bg-slate-800">Full Refresh</button>
        <span className="text-xs text-slate-400">Last pricing: {status?.pricing_last || '—'}</span>
      </div>

      <div className="border border-slate-700 rounded p-3 space-y-3 bg-slate-900">
        <div className="font-medium">Budgets</div>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="Project ID" value={projectId} onChange={(e) => setProjectId(e.target.value)} />
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="Daily USD limit" value={dailyUsd} onChange={(e) => setDailyUsd(e.target.value)} />
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="Daily units (tokens)" value={dailyUnits} onChange={(e) => setDailyUnits(e.target.value)} />
        </div>
        <button
          className="px-3 py-1 border rounded border-slate-700 bg-slate-800"
          onClick={() => action("/v1/admin/budgets/set", { project_id: projectId, provider: "openrouter", daily_usd_limit: parseFloat(dailyUsd), daily_units_limit: parseFloat(dailyUnits) })}
        >
          Set Budget
        </button>
      </div>

      <div className="border border-slate-700 rounded p-3 space-y-3 bg-slate-900">
        <div className="font-medium">Project Credentials</div>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="Project ID" value={projectId} onChange={(e) => setProjectId(e.target.value)} />
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="API Key" value={apiKey} onChange={(e) => setApiKey(e.target.value)} />
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="HMAC Secret" value={hmac} onChange={(e) => setHmac(e.target.value)} />
        </div>
        <button
          className="px-3 py-1 border rounded border-slate-700 bg-slate-800"
          onClick={() => action("/v1/admin/projects/credentials", { project_id: projectId, api_key: apiKey, hmac_secret: hmac })}
        >
          Save Credentials
        </button>
      </div>

      {msg && <pre className="text-xs bg-slate-900 p-2 border border-slate-700 rounded whitespace-pre-wrap">{msg}</pre>}
    </div>
  );
}
