"use client";
import { useQuery } from "@tanstack/react-query";
import { getJson } from "@/lib/api";

type Account = {
  name: string;
  env_var: string;
  source: string;
  label: string | null;
  balance_usd: number | null;
  total_credits_usd: number | null;
  total_usage_usd: number | null;
  key_limit_usd: number | null;
  key_limit_remaining_usd: number | null;
  effective_remaining_usd: number | null;
  key_usage_usd: number | null;
  usage_daily_usd: number | null;
  usage_weekly_usd: number | null;
  usage_monthly_usd: number | null;
  is_free_tier: boolean | null;
  account_group: string | null;
  status: "ok" | "unknown";
  error: string | null;
};

type AccountsResponse = {
  accounts: Account[];
  totals: {
    balance_usd: number | null;
    usage_daily_usd: number | null;
    accounts: number;
    distinct_accounts?: number | null;
  };
  warnings: string[];
  cached?: boolean;
  age_s?: number;
};

function usd(n: number | null | undefined, digits = 2): string {
  if (n === null || n === undefined || !isFinite(Number(n))) return "—";
  return `$${Number(n).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

// No "low balance" tier on purpose: the remaining figure is right there on the
// tile, and a coloured warning restating it on every render is noise. The only
// state worth flagging is a key whose balance could not be read at all.
const STATUS_STYLES: Record<string, { ring: string; text: string }> = {
  ok: { ring: "border-slate-700/60", text: "text-white" },
  unknown: { ring: "border-slate-700/60", text: "text-slate-300" },
};

/** Percentage of the account's purchased credit still unspent, for the meter. */
function remainingPct(a: Account): number | null {
  if (a.total_credits_usd && a.total_credits_usd > 0 && a.balance_usd !== null) {
    return Math.max(0, Math.min(100, (a.balance_usd / a.total_credits_usd) * 100));
  }
  return null;
}

export default function CreditBalances() {
  const { data, isLoading, error, refetch, isFetching } = useQuery<AccountsResponse>({
    queryKey: ["provider-accounts"],
    queryFn: () => getJson<AccountsResponse>("/v1/admin/provider/accounts"),
    // The backend caches for 60s; polling a little slower than that keeps the
    // tile current without ever forcing an upstream fetch on render.
    refetchInterval: 90_000,
  });

  const accounts = data?.accounts ?? [];
  const hasProblem = accounts.some((a) => a.error);

  return (
    <div className="card p-6">
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-lg bg-gradient-to-br from-emerald-500/20 to-teal-500/20 flex items-center justify-center">
            <span className="text-emerald-400 text-lg">◈</span>
          </div>
          <div>
            <h2 className="text-lg font-semibold text-white">OpenRouter Credits</h2>
            <p className="text-xs text-slate-400 mt-0.5">
              {accounts.length > 0
                ? `${accounts.length} account${accounts.length > 1 ? "s" : ""}`
                : "upstream account balance"}
              {data?.totals?.balance_usd !== null && data?.totals?.balance_usd !== undefined && accounts.length > 1
                ? ` · ${usd(data.totals.balance_usd)} total remaining`
                : ""}
              {data?.cached ? ` · cached ${Math.round(data.age_s ?? 0)}s` : ""}
            </p>
          </div>
        </div>
        <button
          className="px-3 py-1.5 text-xs"
          onClick={() => refetch()}
          disabled={isFetching}
          title="Bypass the cache and refetch from OpenRouter"
        >
          {isFetching ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      {isLoading && (
        <div className="flex items-center gap-2 text-slate-400 text-sm">
          <div className="w-4 h-4 border-2 border-slate-400 border-t-transparent rounded-full animate-spin" />
          Loading balances…
        </div>
      )}

      {error && (
        <div className="text-sm text-red-300 bg-red-500/10 border border-red-500/30 rounded-lg p-3">
          Could not reach the gateway: {String((error as Error).message).slice(0, 200)}
        </div>
      )}

      {!isLoading && !error && accounts.length === 0 && (
        <div className="text-sm text-slate-400">
          No upstream account configured.
          {(data?.warnings ?? []).map((w) => (
            <div key={w} className="mt-1 text-slate-500">
              {w}
            </div>
          ))}
        </div>
      )}

      {accounts.length > 0 && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {accounts.map((a) => {
            const s = STATUS_STYLES[a.status] ?? STATUS_STYLES.unknown;
            const pct = remainingPct(a);
            const limited = a.key_limit_usd !== null;
            return (
              <div key={a.name} className={`rounded-xl border ${s.ring} bg-slate-900/40 p-4`}>
                <div className="flex items-start justify-between gap-3 mb-3">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold text-white truncate">{a.name}</span>
                      {a.is_free_tier && (
                        <span className="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded border bg-slate-500/15 text-slate-300 border-slate-500/30">
                          free tier
                        </span>
                      )}
                    </div>
                    <div className="text-xs text-slate-500 mt-1 font-mono truncate">
                      {a.label ?? a.env_var}
                    </div>
                  </div>
                  <div className="text-right shrink-0">
                    <div className={`text-2xl font-semibold ${s.text}`}>{usd(a.effective_remaining_usd)}</div>
                    <div className="text-[11px] text-slate-500">
                      {limited ? "limit or balance, whichever binds" : "remaining"}
                    </div>
                  </div>
                </div>

                {a.error ? (
                  <div className="text-xs text-red-300 bg-red-500/10 border border-red-500/30 rounded p-2">
                    {a.error}
                  </div>
                ) : (
                  <>
                    {pct !== null && (
                      <div className="mb-3">
                        <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                          <div
                            className="h-full rounded-full bg-emerald-500"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                        <div className="flex justify-between text-[11px] text-slate-500 mt-1">
                          <span>{usd(a.total_usage_usd)} spent</span>
                          <span>{usd(a.total_credits_usd)} purchased</span>
                        </div>
                      </div>
                    )}

                    <div className="grid grid-cols-3 gap-2 text-xs">
                      <div>
                        <div className="text-slate-500">Today</div>
                        <div className="text-slate-200 font-medium">{usd(a.usage_daily_usd, 4)}</div>
                      </div>
                      <div>
                        <div className="text-slate-500">7 days</div>
                        <div className="text-slate-200 font-medium">{usd(a.usage_weekly_usd, 4)}</div>
                      </div>
                      <div>
                        <div className="text-slate-500">30 days</div>
                        <div className="text-slate-200 font-medium">{usd(a.usage_monthly_usd, 4)}</div>
                      </div>
                    </div>

                    {limited && (
                      // A key limit and an account balance are different
                      // constraints; showing only one overstates headroom.
                      <div className="mt-3 pt-3 border-t border-slate-800 grid grid-cols-2 gap-2 text-xs">
                        <div>
                          <div className="text-slate-500">Key limit left</div>
                          <div className="text-slate-200 font-medium">{usd(a.key_limit_remaining_usd)}</div>
                        </div>
                        <div>
                          <div className="text-slate-500">Account balance</div>
                          <div className="text-slate-200 font-medium">{usd(a.balance_usd)}</div>
                        </div>
                      </div>
                    )}
                  </>
                )}
              </div>
            );
          })}
        </div>
      )}

      {hasProblem && (data?.warnings ?? []).length > 0 && (
        <div className="mt-4 space-y-1">
          {data!.warnings
            .filter((w) => !w.startsWith("Only one OpenRouter account"))
            .map((w) => (
              <div
                key={w}
                className="text-xs text-slate-300 bg-slate-500/10 border border-slate-600/40 rounded px-3 py-2"
              >
                {w}
              </div>
            ))}
        </div>
      )}

      {accounts.length === 1 && !hasProblem && (
        <div className="mt-4 text-[11px] text-slate-500">
          Add a second account by putting its key in the server <span className="font-mono">.env</span> as{" "}
          <span className="font-mono">OPENROUTER_API_KEY_&lt;NAME&gt;</span> and restarting the gateway.
        </div>
      )}
    </div>
  );
}
