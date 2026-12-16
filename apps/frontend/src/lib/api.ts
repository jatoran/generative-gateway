const CONFIG_BASE = process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8190";
export const PROJECT_ID = process.env.NEXT_PUBLIC_PROJECT_ID || "myapp";

function effectiveBase(): string {
  // Use absolute backend origin; rely on backend CORS
  return CONFIG_BASE;
}

type FetchOpts = {
  method?: string;
  headers?: Record<string, string>;
  body?: any;
};

export async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(`${effectiveBase()}${path}`, {
    // Avoid custom headers for simple GET to prevent preflight/CORS
    cache: "no-store",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `GET ${path} failed: ${res.status}`);
  }
  return res.json();
}

// GET with X-Project-Id header for authenticated endpoints
export async function getJsonWithAuth<T>(path: string): Promise<T> {
  const res = await fetch(`${effectiveBase()}${path}`, {
    headers: {
      "X-Project-Id": PROJECT_ID,
    },
    cache: "no-store",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `GET ${path} failed: ${res.status}`);
  }
  return res.json();
}

export async function postJson<T>(path: string, data: any): Promise<T> {
  const res = await fetch(`${effectiveBase()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Project-Id": PROJECT_ID,
    },
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `POST ${path} failed: ${res.status}`);
  }
  return res.json();
}

export async function deleteJsonWithAuth<T>(path: string): Promise<T> {
  const res = await fetch(`${effectiveBase()}${path}`, {
    method: "DELETE",
    headers: {
      "Content-Type": "application/json",
      "X-Project-Id": PROJECT_ID,
    },
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `DELETE ${path} failed: ${res.status}`);
  }
  return res.json();
}

// Stream chat via SSE - yields { type, data } events
export type StreamEvent =
  | { type: "meta"; session_id?: string; model_used?: string }
  | { type: "token"; delta: string }
  | { type: "reasoning"; delta: string }
  | { type: "tool_calls"; delta: any[] }
  | { type: "images"; images: any[] }
  | { type: "done"; session_id?: string }
  | { type: "error"; message: string };

export async function* streamChat(path: string, data: any): AsyncGenerator<StreamEvent, void, unknown> {
  const res = await fetch(`${effectiveBase()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Project-Id": PROJECT_ID,
    },
    body: JSON.stringify(data),
  });
  if (!res.ok || !res.body) {
    const txt = await res.text();
    throw new Error(txt || `Stream failed: ${res.status}`);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    const parts = buf.split("\n\n");
    buf = parts.pop() || "";
    for (const part of parts) {
      const lines = part.trim().split("\n");
      const eventLine = lines.find((l) => l.startsWith("event:"));
      const dataLine = lines.find((l) => l.startsWith("data:"));
      if (dataLine) {
        const eventType = eventLine ? eventLine.slice(6).trim() : "";
        const payload = dataLine.slice(5).trim();
        try {
          const obj = JSON.parse(payload);
          if (eventType === "meta") {
            yield { type: "meta", session_id: obj.session_id, model_used: obj.model_used };
          } else if (eventType === "token" && typeof obj?.delta === "string") {
            yield { type: "token", delta: obj.delta };
          } else if (eventType === "reasoning" && typeof obj?.delta === "string") {
            yield { type: "reasoning", delta: obj.delta };
          } else if (eventType === "tool_calls" && Array.isArray(obj?.delta)) {
            yield { type: "tool_calls", delta: obj.delta };
          } else if (eventType === "images" && Array.isArray(obj?.images)) {
            yield { type: "images", images: obj.images };
          } else if (eventType === "done") {
            yield { type: "done", session_id: obj.session_id };
          } else if (eventType === "error") {
            yield { type: "error", message: obj.message || "Unknown error" };
          } else if (typeof obj?.delta === "string") {
            // backward compat
            yield { type: "token", delta: obj.delta };
          } else if (typeof obj?.text === "string") {
            // backward compat
            yield { type: "token", delta: obj.text };
          }
        } catch { }
      }
    }
  }
}
