"use client";
import React, { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { getJson } from "@/lib/api";
import { formatUsdScaledPer, formatCompactInt } from "@/lib/format";

type ModelInfo = {
  model_id: string;
  provider: string;
  display_name?: string;
  pricing_current?: any;
  canonical_slug?: string;
  created?: number;
  description?: string;
  context_window?: number;
  architecture?: any;
  top_provider?: any;
  per_request_limits?: any;
  supported_parameters?: string[];
};

export default function ModelsPage() {
  const modelsQ = useQuery({
    queryKey: ["models"],
    queryFn: () => getJson<{ models: ModelInfo[] }>("/v1/models"),
  });
  const costQ = useQuery({
    queryKey: ["cost"],
    queryFn: () => getJson<{ prices: { model_id: string; pricing: any }[] }>("/v1/cost/model"),
  });
  const models = modelsQ.data?.models || [];
  const priceMap = useMemo(() => new Map((costQ.data?.prices || []).map((p) => [p.model_id, p.pricing])), [costQ.data]);

  function summarizePricing(pricing: any): string {
    if (!pricing || typeof pricing !== "object") return "";
    const inP = pricing.prompt_token?.price_usd ?? pricing.prompt?.price_usd ?? pricing.input?.price_usd ?? pricing.prompt_token ?? pricing.prompt ?? pricing.input;
    const outP = pricing.completion_token?.price_usd ?? pricing.completion?.price_usd ?? pricing.output?.price_usd ?? pricing.completion_token ?? pricing.completion ?? pricing.output;
    const ins = isFinite(Number(inP)) ? formatUsdScaledPer(inP) : undefined;
    const outs = isFinite(Number(outP)) ? formatUsdScaledPer(outP) : undefined;
    if (ins || outs) {
      const inTxt = ins ? `${ins.text}/${ins.unit}` : "?";
      const outTxt = outs ? `${outs.text}/${outs.unit}` : "?";
      return `in: ${inTxt}\nout: ${outTxt}`;
    }
    return "";
  }

  function extractPrices(pricing: any): { prompt?: number; completion?: number } {
    if (!pricing || typeof pricing !== "object") return {};
    const p = pricing.prompt_token?.price_usd ?? pricing.prompt?.price_usd ?? pricing.input?.price_usd ?? pricing.prompt_token ?? pricing.prompt ?? pricing.input;
    const c = pricing.completion_token?.price_usd ?? pricing.completion?.price_usd ?? pricing.output?.price_usd ?? pricing.completion_token ?? pricing.completion ?? pricing.output;
    const pn = Number(p);
    const cn = Number(c);
    const out: any = {};
    if (isFinite(pn)) out.prompt = pn;
    if (isFinite(cn)) out.completion = cn;
    return out;
  }

  function summarizeOtherPricing(pricing: any): string {
    if (!pricing || typeof pricing !== "object") return "";
    // These are per-request/per-operation prices, not per-token
    const map: Record<string, string> = {
      request: "req",
      image: "img",
      web_search: "search",
      internal_reasoning: "reason",
      input_cache_read: "cacheR",
      input_cache_write: "cacheW",
    };
    const parts: string[] = [];
    for (const [k, label] of Object.entries(map)) {
      const v = pricing[k];
      const num = Number(v);
      if (isFinite(num) && num > 0) {
        // These are direct per-operation costs, display as-is
        const formatted = num < 0.01
          ? `$${num.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")}`
          : `$${num.toFixed(2)}`;
        parts.push(`${formatted}/${label}`);
      }
    }
    return parts.join("  ");
  }


  function summarizeModalities(arch: any): string {
    if (!arch || typeof arch !== "object") return "";
    const ins = Array.isArray(arch.input_modalities) ? arch.input_modalities.join(",") : "";
    const outs = Array.isArray(arch.output_modalities) ? arch.output_modalities.join(",") : "";
    if (!ins && !outs) return "";
    return `in: ${ins || "-"} | out: ${outs || "-"}`;
  }

  function summarizeTokInstr(arch: any): string {
    if (!arch || typeof arch !== "object") return "";
    const tok = arch.tokenizer || "";
    const instr = arch.instruct_type || "";
    if (!tok && !instr) return "";
    return `${tok || "-"}${instr ? ` / ${instr}` : ""}`;
  }

  function summarizeProviderLimits(tp: any): string {
    if (!tp || typeof tp !== "object") return "";
    const ctx = tp.context_length != null ? formatCompactInt(tp.context_length) : "";
    const max = tp.max_completion_tokens != null ? formatCompactInt(tp.max_completion_tokens) : "";
    const mod = tp.is_moderated != null ? (tp.is_moderated ? "yes" : "no") : "";
    const parts = [] as string[];
    if (ctx) parts.push(`ctx:${ctx}`);
    if (max) parts.push(`max:${max}`);
    if (mod) parts.push(`mod:${mod}`);
    return parts.join("  ");
  }

  // filters, sorting & pagination
  const [searchQ, setSearchQ] = React.useState("");
  const [promptMin, setPromptMin] = React.useState("");
  const [promptMax, setPromptMax] = React.useState("");
  const [compMin, setCompMin] = React.useState("");
  const [compMax, setCompMax] = React.useState("");
  const [selParams, setSelParams] = React.useState<Record<string, boolean>>({});
  const [selIn, setSelIn] = React.useState<Record<string, boolean>>({});
  const [selOut, setSelOut] = React.useState<Record<string, boolean>>({});
  const [sortKey, setSortKey] = React.useState<string>('created');
  const [sortDir, setSortDir] = React.useState<'asc' | 'desc'>('desc');
  const [page, setPage] = React.useState(1);
  const [pageSize, setPageSize] = React.useState(20);
  const pageSizeOptions = [5, 20, 50, 100];

  // facets
  const facets = React.useMemo(() => {
    const params = new Set<string>();
    const inMods = new Set<string>();
    const outMods = new Set<string>();
    for (const m of models) {
      (m.supported_parameters || []).forEach((p) => params.add(p));
      if (m.architecture && typeof m.architecture === 'object') {
        (Array.isArray(m.architecture.input_modalities) ? m.architecture.input_modalities : []).forEach((x: string) => inMods.add(x));
        (Array.isArray(m.architecture.output_modalities) ? m.architecture.output_modalities : []).forEach((x: string) => outMods.add(x));
      }
    }
    return {
      params: Array.from(params).sort(),
      inMods: Array.from(inMods).sort(),
      outMods: Array.from(outMods).sort(),
    };
  }, [models]);

  const withPricing = React.useMemo(() => models.map(m => {
    const basePricing = priceMap.get(m.model_id) || m.pricing_current || {};
    const { prompt, completion } = extractPrices(basePricing);
    return {
      ...m,
      _priceSummary: summarizePricing(basePricing),
      _promptPrice: prompt,
      _completionPrice: completion,
    } as any;
  }), [models, priceMap]);

  const filtered = React.useMemo(() => {
    let arr: any[] = [...withPricing];
    const q = searchQ.trim().toLowerCase();
    if (q) arr = arr.filter(m => (m.display_name || m.model_id).toLowerCase().includes(q) || m.model_id.toLowerCase().includes(q));
    const pmin = Number(promptMin); const pmax = Number(promptMax);
    const cmin = Number(compMin); const cmax = Number(compMax);
    arr = arr.filter(m => {
      const pp = m._promptPrice; const cp = m._completionPrice;
      if (promptMin && !(pp != null && pp >= pmin)) return false;
      if (promptMax && !(pp != null && pp <= pmax)) return false;
      if (compMin && !(cp != null && cp >= cmin)) return false;
      if (compMax && !(cp != null && cp <= cmax)) return false;
      return true;
    });
    const selParamsList = Object.keys(selParams).filter(k => selParams[k]);
    if (selParamsList.length) arr = arr.filter(m => (m.supported_parameters || []).some((x: string) => selParamsList.includes(x)));
    const inList = Object.keys(selIn).filter(k => selIn[k]);
    if (inList.length) arr = arr.filter(m => (Array.isArray(m.architecture?.input_modalities) ? m.architecture.input_modalities : []).some((x: string) => inList.includes(x)));
    const outList = Object.keys(selOut).filter(k => selOut[k]);
    if (outList.length) arr = arr.filter(m => (Array.isArray(m.architecture?.output_modalities) ? m.architecture.output_modalities : []).some((x: string) => outList.includes(x)));
    return arr;
  }, [withPricing, searchQ, promptMin, promptMax, compMin, compMax, selParams, selIn, selOut]);

  const sorted = React.useMemo(() => {
    const arr = [...filtered];
    const cmp = (a: any, b: any) => {
      let va: any, vb: any;
      if (sortKey === 'price') {
        va = a._priceSummary || '';
        vb = b._priceSummary || '';
      } else {
        va = a[sortKey];
        vb = b[sortKey];
      }
      if (va == null && vb == null) return 0;
      if (va == null) return sortDir === 'asc' ? -1 : 1;
      if (vb == null) return sortDir === 'asc' ? 1 : -1;
      if (typeof va === 'string') va = va.toLowerCase();
      if (typeof vb === 'string') vb = vb.toLowerCase();
      if (va < vb) return sortDir === 'asc' ? -1 : 1;
      if (va > vb) return sortDir === 'asc' ? 1 : -1;
      return 0;
    };
    arr.sort(cmp);
    return arr;
  }, [filtered, sortKey, sortDir]);

  const totalPages = Math.max(1, Math.ceil(sorted.length / pageSize));
  const pageItems = React.useMemo(() => sorted.slice((page - 1) * pageSize, page * pageSize), [sorted, page]);

  function onSort(k: any) {
    setPage(1);
    if (sortKey === k) {
      setSortDir(sortDir === 'asc' ? 'desc' : 'asc');
    } else {
      setSortKey(k);
      setSortDir(k === 'created' ? 'desc' : 'asc');
    }
  }

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Models & Pricing</h1>
      {(modelsQ.isLoading || costQ.isLoading) && <div>Loading...</div>}
      <div className="space-y-3">
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <input className="border border-slate-700 bg-slate-900 rounded p-2" placeholder="Search models..." value={searchQ} onChange={(e) => { setPage(1); setSearchQ(e.target.value); }} />
          <div className="flex gap-2">
            <input className="w-1/2 border border-slate-700 bg-slate-900 rounded p-2" placeholder="Prompt min ($/1k)" value={promptMin} onChange={(e) => { setPage(1); setPromptMin(e.target.value); }} />
            <input className="w-1/2 border border-slate-700 bg-slate-900 rounded p-2" placeholder="Prompt max ($/1k)" value={promptMax} onChange={(e) => { setPage(1); setPromptMax(e.target.value); }} />
          </div>
          <div className="flex gap-2">
            <input className="w-1/2 border border-slate-700 bg-slate-900 rounded p-2" placeholder="Completion min ($/1k)" value={compMin} onChange={(e) => { setPage(1); setCompMin(e.target.value); }} />
            <input className="w-1/2 border border-slate-700 bg-slate-900 rounded p-2" placeholder="Completion max ($/1k)" value={compMax} onChange={(e) => { setPage(1); setCompMax(e.target.value); }} />
          </div>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div>
            <div className="text-sm mb-1">Supported Params</div>
            <div className="max-h-28 overflow-auto border border-slate-700 rounded p-2 bg-slate-900 grid grid-cols-2 gap-2">
              {facets.params.map((p) => (
                <label key={p} className="text-xs flex items-center gap-2">
                  <input type="checkbox" checked={!!selParams[p]} onChange={(e) => { setPage(1); setSelParams(prev => ({ ...prev, [p]: e.target.checked })); }} />
                  {p}
                </label>
              ))}
            </div>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <div className="text-sm mb-1">Modalities In</div>
              <div className="max-h-28 overflow-auto border border-slate-700 rounded p-2 bg-slate-900 grid grid-cols-1 gap-2">
                {facets.inMods.map((p) => (
                  <label key={p} className="text-xs flex items-center gap-2">
                    <input type="checkbox" checked={!!selIn[p]} onChange={(e) => { setPage(1); setSelIn(prev => ({ ...prev, [p]: e.target.checked })); }} />
                    {p}
                  </label>
                ))}
              </div>
            </div>
            <div>
              <div className="text-sm mb-1">Modalities Out</div>
              <div className="max-h-28 overflow-auto border border-slate-700 rounded p-2 bg-slate-900 grid grid-cols-1 gap-2">
                {facets.outMods.map((p) => (
                  <label key={p} className="text-xs flex items-center gap-2">
                    <input type="checkbox" checked={!!selOut[p]} onChange={(e) => { setPage(1); setSelOut(prev => ({ ...prev, [p]: e.target.checked })); }} />
                    {p}
                  </label>
                ))}
              </div>
            </div>
          </div>
        </div>
        <div className="flex items-center justify-between text-sm">
          <div className="flex items-center gap-4">
            <span>Page {page} / {totalPages}</span>
            <div className="flex items-center gap-2">
              <span className="text-slate-400">Show:</span>
              <select
                className="border border-slate-700 bg-slate-900 rounded px-2 py-1"
                value={pageSize}
                onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); }}
              >
                {pageSizeOptions.map((n) => (
                  <option key={n} value={n}>{n}</option>
                ))}
              </select>
            </div>
          </div>
          <div className="flex gap-2">
            <button className="px-3 py-1 border border-slate-700 rounded disabled:opacity-50" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>Prev</button>
            <button className="px-3 py-1 border border-slate-700 rounded disabled:opacity-50" disabled={page >= totalPages} onClick={() => setPage((p) => Math.min(totalPages, p + 1))}>Next</button>
          </div>
        </div>
      </div>
      <table className="min-w-full border border-slate-700 mt-2">
        <thead className="bg-slate-800 text-sm">
          <tr>
            <th onClick={() => onSort('display_name')} className="p-2 border border-slate-700 cursor-pointer">Model</th>
            <th className="p-2 border border-slate-700">ID</th>
            <th onClick={() => onSort('created')} className="p-2 border border-slate-700 cursor-pointer">Created</th>
            <th className="p-2 border border-slate-700">Modalities</th>
            <th className="p-2 border border-slate-700">Tok/Instr</th>
            <th className="p-2 border border-slate-700">Provider Limits</th>
            <th className="p-2 border border-slate-700">Supported Params</th>
            <th onClick={() => onSort('price')} className="p-2 border border-slate-700 cursor-pointer">Pricing</th>
            <th className="p-2 border border-slate-700">Other Pricing</th>
          </tr>
        </thead>
        <tbody>
          {pageItems.map((m) => (
            <tr key={m.model_id} className="text-sm">
              <td className="p-2 border border-slate-700">
                <Link href={`/chat?model=${encodeURIComponent(m.model_id)}`} className="text-blue-400 hover:text-blue-300 hover:underline">
                  {m.display_name || m.model_id}
                </Link>
              </td>
              <td className="p-2 border border-slate-700">{m.model_id}</td>
              <td className="p-2 border border-slate-700">{m.created ? new Date(m.created * 1000).toLocaleString() : ''}</td>
              <td className="p-2 border border-slate-700">{summarizeModalities(m.architecture)}</td>
              <td className="p-2 border border-slate-700">{summarizeTokInstr(m.architecture)}</td>
              <td className="p-2 border border-slate-700">{summarizeProviderLimits(m.top_provider)}</td>
              <td className="p-2 border border-slate-700">{(m.supported_parameters || []).join(', ')}</td>
              <td className="p-2 border border-slate-700">
                <div className="text-xs whitespace-pre-wrap bg-slate-900 p-2 rounded border border-slate-700">
                  {summarizePricing(priceMap.get(m.model_id) || m.pricing_current || {}) || <span className="text-slate-500">No pricing</span>}
                </div>
              </td>
              <td className="p-2 border border-slate-700">
                <div className="text-xs whitespace-pre-wrap bg-slate-900 p-2 rounded border border-slate-700">
                  {summarizeOtherPricing(priceMap.get(m.model_id) || m.pricing_current || {})}
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="flex items-center justify-between mt-2 text-sm">
        <div className="flex items-center gap-4">
          <span>Page {page} / {totalPages}</span>
          <div className="flex items-center gap-2">
            <span className="text-slate-400">Show:</span>
            <select
              className="border border-slate-700 bg-slate-900 rounded px-2 py-1"
              value={pageSize}
              onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); }}
            >
              {pageSizeOptions.map((n) => (
                <option key={n} value={n}>{n}</option>
              ))}
            </select>
          </div>
        </div>
        <div className="flex gap-2">
          <button className="px-3 py-1 border border-slate-700 rounded disabled:opacity-50" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>Prev</button>
          <button className="px-3 py-1 border border-slate-700 rounded disabled:opacity-50" disabled={page >= totalPages} onClick={() => setPage((p) => Math.min(totalPages, p + 1))}>Next</button>
        </div>
      </div>
    </div>
  );
}
