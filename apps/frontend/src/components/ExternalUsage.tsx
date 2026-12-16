"use client";

import { formatCentral } from "@/lib/usage";
import { formatUsdAmount } from "@/lib/format";

export const EXTERNAL_PROJECT = "__external_openrouter__";
export const EXTERNAL_LABEL = "External usage (estimated)";

export type ExternalSummary = {
  usd: number;
  unallocated_usd: number;
  hours: { hour: string; usd: number }[];
  accounts: {
    account_id: string;
    name: string;
    baseline_at: string;
    last_observed_at: string;
    stale: boolean;
    last_error: string | null;
    usd: number;
    estimated_gateway_usd: number;
    pending_discrepancy_usd: number;
  }[];
  gaps: { account_id: string; from: string; to: string; usd: number; included: boolean }[];
  adjustments: { account_id: string; at: string; usd: number }[];
  unresolved_gateway_usd: number;
  unresolved_gateway_count: number;
  activity_checks: {
    account_id: string;
    day: string;
    provider_nanos: number | null;
    snapshot_nanos: number | null;
    error: string | null;
  }[];
};

export function costGroupLabel(group: string): string {
  return group === EXTERNAL_PROJECT ? EXTERNAL_LABEL : group;
}

export default function ExternalUsage({ data, error, loading }: { data?: ExternalSummary; error: boolean; loading: boolean }) {
  if (error && !data) return <div className="card p-4 text-sm text-amber-300" role="status">External spending is unavailable. Total Cost currently includes gateway records only.</div>;
  if (loading) return <div className="card p-4 text-sm text-slate-400">Loading external spending...</div>;
  if (!data?.accounts.length) return <div className="card p-4 text-sm text-slate-400">External usage tracking is waiting for its first account snapshot. Historical external spending is not included.</div>;
  const gapsExcluded = data.gaps.some((g) => !g.included);
  const mismatches = data.activity_checks.filter((c) => c.provider_nanos !== null && c.snapshot_nanos !== null && Math.abs(c.provider_nanos - c.snapshot_nanos) > Math.max(10_000_000, c.provider_nanos * 0.01));
  return (
    <div className="card p-5 space-y-3">
      {error && <p className="text-xs text-amber-300" role="status">External spending could not be refreshed. The last available estimate is shown.</p>}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-white">{EXTERNAL_LABEL}</h2>
          <p className="text-xs text-slate-400 mt-1">OpenRouter spending not accounted for by gateway requests. Recent estimates can change as billing settles.</p>
        </div>
        <div className="text-xl font-mono text-amber-300">{formatUsdAmount(data.usd)}</div>
      </div>
      <div className="flex flex-wrap gap-x-8 gap-y-3 text-sm">
        {data.accounts.map((a) => (
          <div key={a.account_id}>
            <div className="text-slate-200">{a.name}: <span className="font-mono">{formatUsdAmount(a.usd)}</span>
              {(a.stale || a.last_error) && <span className="ml-2 text-amber-300">Stale</span>}
            </div>
            <div className="text-xs text-slate-500">Tracking since {formatCentral(a.baseline_at)}</div>
            <div className="text-xs text-slate-500">Updated {formatCentral(a.last_observed_at)}</div>
          </div>
        ))}
      </div>
      {data.unallocated_usd > 0 && <p className="text-xs text-amber-300">{formatUsdAmount(data.unallocated_usd)} occurred during collection gaps. Included in Total Cost; excluded from the time chart because its timing is unknown.</p>}
      {gapsExcluded && <p className="text-xs text-amber-300">This range overlaps a collection gap. Spending across that gap is excluded from this range because its timing is unknown.</p>}
      {data.unresolved_gateway_count > 0 && <p className="text-xs text-amber-300">{formatUsdAmount(data.unresolved_gateway_usd)} of gateway spending is awaiting account attribution. External estimates may be overstated until it is resolved.</p>}
      {data.accounts.some((a) => a.pending_discrepancy_usd < -0.000001) && <p className="text-xs text-slate-400">Some gateway charges are ahead of provider accounting. Their difference is carried forward before adding more external spending.</p>}
      {data.adjustments.length > 0 && <p className="text-xs text-amber-300">A provider spending counter decreased. The adjustment is recorded separately and its crossing interval is excluded; external spending never becomes negative.</p>}
      {mismatches.length > 0 && <p className="text-xs text-amber-300">Provider daily activity differs from collected snapshots. Estimates remain provisional for those periods.</p>}
      <details className="text-xs text-slate-400">
        <summary className="cursor-pointer">How this estimate works</summary>
        <p className="mt-2">Each account&apos;s increase in consumed credits is compared with gateway costs over the same period. Adding credits does not count as spending. Missing records and estimated gateway costs can also contribute to the difference. Requests, tokens, and model counts cover gateway activity only.</p>
        {data.accounts.some((a) => a.estimated_gateway_usd > 0) && <p className="mt-2">This range includes locally estimated gateway charges, which can affect the external estimate.</p>}
        {data.activity_checks.some((c) => c.error) && <p className="mt-2">The optional daily activity cross-check is unavailable for at least one account. Credit-counter tracking continues.</p>}
        {data.gaps.map((g) => <p key={`${g.account_id}-${g.from}`} className="mt-2">Collection gap: {formatCentral(g.from)} to {formatCentral(g.to)}. Estimated spending across the whole gap: {formatUsdAmount(g.usd)}.</p>)}
      </details>
    </div>
  );
}
