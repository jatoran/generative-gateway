"use client";
import { useEffect, useMemo, useRef, useState } from "react";

export type ComboItem = { value: string; label: string };

export default function ComboBox({
  items,
  value,
  onChange,
  placeholder = "Select...",
}: {
  items: ComboItem[];
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);

  // Filter items by query (simple substring)
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items;
    return items.filter((it) => it.label.toLowerCase().includes(q) || it.value.toLowerCase().includes(q));
  }, [items, query]);

  const selectedLabel = useMemo(() => items.find((i) => i.value === value)?.label ?? "", [items, value]);

  useEffect(() => {
    function onDocClick(e: MouseEvent) {
      if (!containerRef.current) return;
      if (!containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  useEffect(() => {
    if (open) setActiveIndex(0);
  }, [open, query]);

  function handleKey(e: React.KeyboardEvent<HTMLInputElement>) {
    if (!open && (e.key === "ArrowDown" || e.key === "Enter")) {
      setOpen(true);
      return;
    }
    if (!open) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((i) => Math.min(i + 1, Math.max(filtered.length - 1, 0)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      const it = filtered[activeIndex];
      if (it) {
        onChange(it.value);
        setOpen(false);
        setQuery("");
      }
    } else if (e.key === "Escape") {
      setOpen(false);
    }
  }

  return (
    <div className="relative" ref={containerRef}>
      <div className="flex items-center gap-2">
        <input
          className="w-full border border-slate-700 bg-slate-900 rounded p-2"
          placeholder={placeholder}
          value={open ? query : selectedLabel || value}
          onChange={(e) => {
            setQuery(e.target.value);
            if (!open) setOpen(true);
          }}
          onFocus={() => setOpen(true)}
          onKeyDown={handleKey}
        />
        <button
          type="button"
          className="px-2 py-2 rounded border border-slate-700 bg-slate-800"
          onClick={() => setOpen((o) => !o)}
          aria-label="Toggle"
        >
          ▾
        </button>
      </div>
      {open && (
        <div className="absolute z-50 mt-1 w-full max-h-60 overflow-auto border border-slate-700 bg-slate-900 rounded shadow">
          {filtered.length === 0 ? (
            <div className="p-2 text-sm text-slate-400">No results</div>
          ) : (
            filtered.map((it, idx) => (
              <div
                key={it.value}
                onMouseDown={(e) => {
                  e.preventDefault();
                  onChange(it.value);
                  setOpen(false);
                  setQuery("");
                }}
                className={`px-3 py-2 text-sm cursor-pointer hover:bg-slate-800 ${
                  idx === activeIndex ? "bg-slate-800" : ""
                }`}
                onMouseEnter={() => setActiveIndex(idx)}
              >
                {it.label}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}

