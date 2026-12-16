/**
 * Format a per-token price to a human-readable per-1M or per-1K display.
 * OpenRouter returns prices per single token (e.g., 0.00000175 = $1.75/1M tokens).
 */
export function formatUsdScaledPer(nRaw: any): { text: string; unit: string } {
  const n = Number(nRaw);
  if (!isFinite(n) || n < 0) return { text: "", unit: "1M" };
  if (n === 0) return { text: "$0", unit: "1M" };

  // OpenRouter prices are per-token. Convert to per-1M for display.
  const perMillion = n * 1_000_000;

  // If the per-1M price is very small, show more decimals
  const s = formatNumber(perMillion);
  return { text: `$${s}`, unit: "1M" };
}

export function formatNumber(n: number): string {
  // Up to 6 significant decimals, trim trailing zeros
  const s = n.toLocaleString("en-US", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 6,
  });
  if (s.includes(".")) {
    return s.replace(/0+$/g, "").replace(/\.$/, "");
  }
  return s;
}

export function formatCompactInt(nRaw: any): string {
  const n = Number(nRaw);
  if (!isFinite(n)) return "";
  const abs = Math.abs(n);
  if (abs >= 1_000_000_000) return (n / 1_000_000_000).toFixed(abs >= 10_000_000_000 ? 0 : 1).replace(/\.0$/, "") + "B";
  if (abs >= 1_000_000) return (n / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1).replace(/\.0$/, "") + "M";
  if (abs >= 1_000) return (n / 1_000).toFixed(abs >= 10_000 ? 0 : 1).replace(/\.0$/, "") + "K";
  return String(n);
}

export function formatUsdAmount(nRaw: any): string {
  const n = Number(nRaw);
  if (!isFinite(n) || n <= 0) return "$0";
  // Show ultra-small values precisely instead of "<..."
  const opts = n < 1e-6
    ? { minimumFractionDigits: 0, maximumFractionDigits: 12 }
    : { minimumFractionDigits: 0, maximumFractionDigits: 8 };
  const s = n.toLocaleString("en-US", opts as any);
  return `$${s}`;
}
