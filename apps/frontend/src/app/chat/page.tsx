"use client";
import { Suspense, useMemo, useState, useEffect, useRef, useCallback } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "next/navigation";
import { getJson, getJsonWithAuth, postJson, deleteJsonWithAuth, streamChat, PROJECT_ID } from "@/lib/api";
import { formatUsdScaledPer } from "@/lib/format";
import ComboBox from "@/components/ComboBox";

type ModelInfo = {
  model_id: string;
  provider: string;
  display_name?: string;
  top_provider?: {
    max_completion_tokens?: number;
  };
  context_window?: number;
};

type Annotation = {
  type: string;
  url_citation?: {
    url: string;
    title?: string;
    content?: string;
  };
};

type ToolCall = {
  id: string;
  type: string;
  function: {
    name: string;
    arguments: string;
  };
};

type ImageOutput = {
  url: string;  // base64 data URL: data:image/png;base64,...
};

type ChatMessage = {
  role: "user" | "assistant" | "system";
  content: string;
  reasoning?: string;
  annotations?: Annotation[];
  tool_calls?: ToolCall[]; // Tool calls from assistant
  images?: ImageOutput[]; // Generated images from assistant
  attachmentCount?: number; // Number of file attachments
  isThinking?: boolean; // True while model is generating
};

type SessionSummary = {
  session_id: string;
  model_id?: string;
  message_count: number;
  updated_at: string;
};

function ChatContent() {
  const searchParams = useSearchParams();
  const [input, setInput] = useState("");
  const [stream, setStream] = useState(true);
  const [model, setModel] = useState<string>("");
  const [webSearch, setWebSearch] = useState(false);
  const [systemPrompt, setSystemPrompt] = useState("");
  // null means "no explicit budget": the request omits max_output_tokens and the
  // gateway falls back to the model's own maximum.
  const [maxTokens, setMaxTokens] = useState<number | null>(null);
  // JSON Mode (Structured Outputs)
  const [jsonMode, setJsonMode] = useState(false);
  const [jsonSchema, setJsonSchema] = useState("");
  const [jsonSchemaName, setJsonSchemaName] = useState("response");

  // Extended Thinking Mode
  const [thinkingMode, setThinkingMode] = useState(false);
  const [thinkingBudget, setThinkingBudget] = useState(10000);

  // Tool Calling (Phase 2.3)
  const [toolsEnabled, setToolsEnabled] = useState(false);
  const [toolsJson, setToolsJson] = useState<string>("[]");

  // Image Generation (Phase 2.4)
  const [imageGenMode, setImageGenMode] = useState(false);

  // File Attachments (Phase 2.2)
  const [attachments, setAttachments] = useState<Array<{
    file: File;
    preview: string;
    base64: string;
    mimeType: string;
  }>>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Session state
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);

  // Smart scroll - only auto-scroll if user is at bottom
  const messagesContainerRef = useRef<HTMLDivElement>(null);
  const [isAtBottom, setIsAtBottom] = useState(true);

  // Check if scrolled to bottom (within 50px threshold)
  const handleScroll = useCallback(() => {
    const container = messagesContainerRef.current;
    if (!container) return;
    const threshold = 50;
    const atBottom = container.scrollHeight - container.scrollTop - container.clientHeight < threshold;
    setIsAtBottom(atBottom);
  }, []);

  // Auto-scroll to bottom when messages change, if user was at bottom
  useEffect(() => {
    if (isAtBottom && messagesContainerRef.current) {
      messagesContainerRef.current.scrollTop = messagesContainerRef.current.scrollHeight;
    }
  }, [messages, isAtBottom]);

  // Set model from URL params on mount
  useEffect(() => {
    const urlModel = searchParams.get("model");
    if (urlModel) {
      setModel(urlModel);
    }
  }, [searchParams]);

  const modelsQ = useQuery({
    queryKey: ["models"],
    queryFn: () => getJson<{ models: ModelInfo[] }>("/v1/models"),
  });
  const costsQ = useQuery({
    queryKey: ["cost-model"],
    queryFn: () => getJson<{ prices: { model_id: string; pricing: any }[] }>("/v1/cost/model"),
  });
  const sessionsQ = useQuery({
    queryKey: ["sessions"],
    queryFn: () => getJsonWithAuth<{ sessions: SessionSummary[] }>(`/v1/sessions?limit=30`),
    refetchOnWindowFocus: true,
  });
  const models = modelsQ.data?.models || [];
  const priceMap = useMemo(() => new Map((costsQ.data?.prices || []).map((p) => [p.model_id, p.pricing])), [costsQ.data]);

  // Create a map of model_id -> model info for quick lookup
  const modelMap = useMemo(() => new Map(models.map((m) => [m.model_id, m])), [models]);

  // Get the max completion tokens for the selected model
  const selectedModelInfo = model ? modelMap.get(model) : undefined;
  const modelMaxTokens = selectedModelInfo?.top_provider?.max_completion_tokens || 16384;

  // Fetch model capabilities from backend (Phase 2.2)
  const capabilitiesQ = useQuery({
    queryKey: ["capabilities", model],
    queryFn: () => getJson<{
      vision: boolean;
      native_pdf: boolean;
      native_files: boolean;
      audio_input: boolean;
      supported_mime_types: string[];
    }>(`/v1/models/${encodeURIComponent(model)}/capabilities`),
    enabled: !!model,
    staleTime: 60000, // Cache for 1 minute
  });
  const capabilities = capabilitiesQ.data;

  // Clamp an explicit budget to the model limit when the model changes. An
  // unset budget needs no clamping - the gateway resolves it per model.
  useEffect(() => {
    if (maxTokens !== null && maxTokens > modelMaxTokens) {
      setMaxTokens(modelMaxTokens);
    }
  }, [model, modelMaxTokens]);

  // Thinking budget is drawn from the same output budget, so it can never
  // exceed what the model can emit.
  useEffect(() => {
    if (thinkingBudget > modelMaxTokens) {
      setThinkingBudget(modelMaxTokens);
    }
  }, [model, modelMaxTokens]);

  const sortedModels = useMemo(() =>
    [...models].sort((a, b) => (a.display_name || a.model_id).localeCompare(b.display_name || b.model_id)),
    [models]
  );
  const priceSummary = (modelId: string) => {
    const p = priceMap.get(modelId);
    if (!p || typeof p !== "object") return "";
    const inP = p.prompt_token?.price_usd ?? p.prompt?.price_usd ?? p.input?.price_usd ?? p.prompt_token ?? p.prompt ?? p.input;
    const outP = p.completion_token?.price_usd ?? p.completion?.price_usd ?? p.output?.price_usd ?? p.completion_token ?? p.completion ?? p.output;
    const audioP = p.audio?.price_usd ?? p.audio;
    const ins = isFinite(Number(inP)) ? formatUsdScaledPer(inP) : undefined;
    const outs = isFinite(Number(outP)) ? formatUsdScaledPer(outP) : undefined;
    const audios = isFinite(Number(audioP)) && Number(audioP) > 0 ? formatUsdScaledPer(audioP) : undefined;
    if (ins || outs) {
      const inTxt = ins ? `${ins.text}/${ins.unit}` : "?";
      const outTxt = outs ? `${outs.text}/${outs.unit}` : "?";
      let result = `in: ${inTxt}  out: ${outTxt}`;
      if (audios) {
        result += `  🎵audio: ${audios.text}/${audios.unit}`;
      }
      return result;
    }
    return "";
  };
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // ─────────────────────────────────────────────────────────────────────────
  // File Attachment Helpers (Phase 2.2)
  // ─────────────────────────────────────────────────────────────────────────

  // Memoized supported file types - use backend capabilities if available, fallback to client-side detection
  const supportedTypes = useMemo(() => {
    // Use backend capabilities if available
    if (capabilities?.supported_mime_types?.length) {
      return capabilities.supported_mime_types;
    }
    // Fallback to client-side detection
    const m = (model || "").toLowerCase();
    const types: string[] = [];
    if (m.includes("gpt-4o") || m.includes("gpt-4-vision") || m.includes("claude-3") ||
      m.includes("gemini") || m.includes("llama-3.2") || m.includes("pixtral")) {
      types.push("image/jpeg", "image/png", "image/gif", "image/webp");
    }
    if (m.includes("gemini") || m.includes("claude-3")) {
      types.push("application/pdf");
    }
    return types;
  }, [model, capabilities]);

  // Convert file to base64 data URI
  const fileToBase64 = (file: File): Promise<string> => {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as string);
      reader.onerror = reject;
      reader.readAsDataURL(file);
    });
  };

  // Handle file selection
  const handleFileSelect = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files || []);
    const newAttachments = await Promise.all(
      files.map(async (file) => ({
        file,
        preview: file.type.startsWith("image/") ? URL.createObjectURL(file) : "",
        base64: await fileToBase64(file),
        mimeType: file.type,
      }))
    );
    setAttachments((prev) => [...prev, ...newAttachments]);
    // Reset file input
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  // Build content array for message with attachments
  const buildMessageContent = (text: string, atts: typeof attachments): string | any[] => {
    if (atts.length === 0) return text;

    const parts: any[] = [{ type: "text", text }];

    for (const att of atts) {
      if (att.mimeType.startsWith("image/")) {
        parts.push({
          type: "image_url",
          image_url: { url: att.base64 },
        });
      } else if (att.mimeType.startsWith("audio/")) {
        // Audio files use input_audio format with base64 data (without prefix) and format
        const base64Data = att.base64.split(",")[1]; // Remove data URI prefix
        let format = att.mimeType.split("/")[1]; // wav, mpeg, ogg, etc.
        // Map MIME subtypes to OpenRouter format names
        if (format === "mpeg") format = "mp3";
        if (format === "x-wav") format = "wav";
        if (format === "x-m4a" || format === "mp4") format = "m4a";
        parts.push({
          type: "input_audio",
          input_audio: { data: base64Data, format },
        });
      } else {
        parts.push({
          type: "file",
          file: { filename: att.file.name, file_data: att.base64 },
        });
      }
    }

    return parts;
  };

  // Start a new conversation
  function handleNewConversation() {
    setSessionId(null);
    setMessages([]);
    setInput("");
    setError(null);
    setAttachments([]); // Clear attachments
  }

  // Load a session
  async function handleLoadSession(sid: string) {
    try {
      const res = await getJsonWithAuth<{
        session_id: string;
        model_id?: string;
        system_prompt?: string;
        messages: { role: string; content: string; reasoning?: string; annotations?: any[]; images?: { url: string }[] }[];
      }>(`/v1/sessions/${sid}`);
      setSessionId(res.session_id);
      if (res.model_id) setModel(res.model_id);
      if (res.system_prompt) setSystemPrompt(res.system_prompt);
      setMessages(res.messages.map((m) => ({
        role: m.role as "user" | "assistant" | "system",
        content: m.content,
        reasoning: m.reasoning,
        annotations: m.annotations,
        images: m.images,
      })));
    } catch (err: any) {
      setError(err?.message || "Failed to load session");
    }
  }

  // Delete session with 2-click confirmation
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const deleteTimeoutRef = useRef<NodeJS.Timeout | null>(null);

  async function handleDeleteSession(sid: string, e: React.MouseEvent) {
    e.stopPropagation(); // Prevent triggering load session

    if (deleteConfirm === sid) {
      // Second click - actually delete
      if (deleteTimeoutRef.current) {
        clearTimeout(deleteTimeoutRef.current);
        deleteTimeoutRef.current = null;
      }
      setDeleteConfirm(null);

      try {
        await deleteJsonWithAuth(`/v1/sessions/${sid}`);
        sessionsQ.refetch();
        // If we deleted the current session, clear the chat
        if (sessionId === sid) {
          handleNewConversation();
        }
      } catch (err: any) {
        setError(err?.message || "Failed to delete session");
      }
    } else {
      // First click - show confirmation
      setDeleteConfirm(sid);
      // Auto-reset after 2 seconds
      if (deleteTimeoutRef.current) {
        clearTimeout(deleteTimeoutRef.current);
      }
      deleteTimeoutRef.current = setTimeout(() => {
        setDeleteConfirm(null);
      }, 2000);
    }
  }

  async function handleSend(e: React.FormEvent) {
    e.preventDefault();
    if (!model) {
      setError("Please select a model first");
      return;
    }
    if (!input.trim()) return;

    setError(null);
    setLoading(true);

    // Add user message optimistically (show text only in UI)
    const userMessage: ChatMessage = { role: "user", content: input, attachmentCount: attachments.length };
    setMessages((prev) => [...prev, userMessage]);
    const currentInput = input;
    const currentAttachments = [...attachments];
    setInput("");
    setAttachments([]); // Clear attachments immediately

    try {
      const body: any = {
        provider: "openrouter",
        model,
        messages: [{ role: "user", content: buildMessageContent(currentInput, currentAttachments) }],
        stream,
        web_search: webSearch,
      };
      if (maxTokens !== null) {
        body.max_output_tokens = maxTokens;
      }
      if (sessionId) {
        body.session_id = sessionId;
      }
      if (systemPrompt.trim()) {
        body.system_prompt = systemPrompt.trim();
      }
      // Add response_format for structured outputs
      if (jsonMode && jsonSchema.trim()) {
        try {
          const parsedSchema = JSON.parse(jsonSchema);
          body.response_format = {
            type: "json_schema",
            json_schema: {
              name: jsonSchemaName || "response",
              strict: true,
              schema: parsedSchema,
            },
          };
        } catch (err) {
          setError("Invalid JSON schema. Please check your schema syntax.");
          setLoading(false);
          // Restore user message since we're aborting
          setMessages((prev) => prev.slice(0, -1));
          setInput(currentInput);
          return;
        }
      }

      // Add thinking config for extended reasoning
      if (thinkingMode) {
        body.thinking = { enabled: true, budget_tokens: thinkingBudget };
      }

      // Add tools for tool calling (Phase 2.3)
      if (toolsEnabled && toolsJson.trim() && toolsJson.trim() !== "[]") {
        try {
          const parsedTools = JSON.parse(toolsJson);
          if (Array.isArray(parsedTools) && parsedTools.length > 0) {
            body.tools = parsedTools;
            body.tool_choice = "auto";
          }
        } catch (err) {
          setError("Invalid tools JSON. Please check your syntax.");
          setLoading(false);
          setMessages((prev) => prev.slice(0, -1));
          setInput(currentInput);
          return;
        }
      }

      // Add modalities for image generation
      if (imageGenMode) {
        body.modalities = ["text", "image"];
      }

      if (stream) {
        let assistantContent = "";
        let assistantReasoning = "";
        let assistantToolCalls: ToolCall[] = [];
        let assistantImages: ImageOutput[] = [];

        // Add thinking placeholder immediately
        setMessages((prev) => [...prev, { role: "assistant", content: "", isThinking: true }]);

        for await (const event of streamChat("/v1/chat?stream=true", body)) {
          if (event.type === "meta" && event.session_id) {
            // Capture session_id from streaming meta event
            if (!sessionId) {
              // New session created - refetch sidebar
              sessionsQ.refetch();
            }
            setSessionId(event.session_id);
          } else if (event.type === "token") {
            assistantContent += event.delta;
            // Update the assistant message with content
            setMessages((prev) => {
              const copy = [...prev];
              const lastIdx = copy.length - 1;
              if (copy[lastIdx]?.role === "assistant") {
                copy[lastIdx] = { ...copy[lastIdx], content: assistantContent, isThinking: false, reasoning: assistantReasoning || undefined, tool_calls: assistantToolCalls.length > 0 ? assistantToolCalls : undefined, images: assistantImages.length > 0 ? assistantImages : undefined };
              }
              return copy;
            });
          } else if (event.type === "reasoning") {
            // Track reasoning/thinking tokens
            assistantReasoning += event.delta || (event as any).content || "";
            setMessages((prev) => {
              const copy = [...prev];
              const lastIdx = copy.length - 1;
              if (copy[lastIdx]?.role === "assistant") {
                copy[lastIdx] = { ...copy[lastIdx], reasoning: assistantReasoning, isThinking: !assistantContent };
              }
              return copy;
            });
          } else if (event.type === "tool_calls") {
            // Handle streaming tool_calls delta
            const deltas = event.delta || [];
            for (const tc of deltas) {
              const idx = tc.index ?? assistantToolCalls.length;
              if (!assistantToolCalls[idx]) {
                assistantToolCalls[idx] = { id: tc.id || "", type: tc.type || "function", function: { name: "", arguments: "" } };
              }
              if (tc.id) assistantToolCalls[idx].id = tc.id;
              if (tc.type) assistantToolCalls[idx].type = tc.type;
              if (tc.function?.name) assistantToolCalls[idx].function.name += tc.function.name;
              if (tc.function?.arguments) assistantToolCalls[idx].function.arguments += tc.function.arguments;
            }
            setMessages((prev) => {
              const copy = [...prev];
              const lastIdx = copy.length - 1;
              if (copy[lastIdx]?.role === "assistant") {
                copy[lastIdx] = { ...copy[lastIdx], tool_calls: [...assistantToolCalls], isThinking: false };
              }
              return copy;
            });
          } else if (event.type === "images") {
            // Handle streaming images
            assistantImages = event.images || [];
            setMessages((prev) => {
              const copy = [...prev];
              const lastIdx = copy.length - 1;
              if (copy[lastIdx]?.role === "assistant") {
                copy[lastIdx] = { ...copy[lastIdx], images: assistantImages, isThinking: false };
              }
              return copy;
            });
          } else if (event.type === "error") {
            throw new Error(event.message);
          }
        }
      } else {
        const res = await postJson<{
          output: { content: string; reasoning?: string; tool_calls?: ToolCall[]; images?: ImageOutput[] };
          annotations?: Annotation[];
          session_id?: string;
        }>("/v1/chat", body);

        // Debug: log if images are present
        if (res.output?.images) {
          console.log("Received images from API:", res.output.images);
        }

        const assistantMessage: ChatMessage = {
          role: "assistant",
          content: res.output?.content ?? "",
          reasoning: res.output?.reasoning,
          tool_calls: res.output?.tool_calls,
          images: res.output?.images,
          annotations: res.annotations,
        };
        setMessages((prev) => [...prev, assistantMessage]);

        // Store session_id for next request
        if (res.session_id) {
          if (!sessionId) {
            // New session created - refetch sidebar
            sessionsQ.refetch();
          }
          setSessionId(res.session_id);
        }
      }
    } catch (err: any) {
      setError(err?.message || "Request failed");
      // Remove the optimistic user message on error
      setMessages((prev) => prev.slice(0, -1));
      setInput(currentInput); // Restore input
    } finally {
      setLoading(false);
    }
  }

  // Format token count for display
  const formatTokens = (n: number) => {
    if (n >= 1000) return `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}K`;
    return String(n);
  };

  return (
    <div className="flex gap-4 h-[calc(100vh-120px)]">
      {/* Sidebar - Session History */}
      <div className="w-64 flex-shrink-0 border border-slate-700 rounded bg-slate-900/50 flex flex-col">
        <div className="p-3 border-b border-slate-700 flex items-center justify-between">
          <span className="text-sm font-medium text-slate-400">History</span>
          <button
            type="button"
            onClick={handleNewConversation}
            className="px-2 py-1 text-xs bg-slate-700 text-white rounded hover:bg-slate-600"
          >
            + New
          </button>
        </div>
        <div className="flex-1 overflow-auto p-2">
          {sessionsQ.isLoading && <div className="text-xs text-slate-500 p-2">Loading...</div>}
          {sessionsQ.data?.sessions?.length === 0 && (
            <div className="text-xs text-slate-500 p-2">No previous sessions</div>
          )}
          <ul className="space-y-1">
            {(sessionsQ.data?.sessions || []).map((s) => (
              <li key={s.session_id} className="group relative">
                <button
                  type="button"
                  onClick={() => handleLoadSession(s.session_id)}
                  className={`w-full text-left px-2 py-1.5 rounded text-xs hover:bg-slate-800 pr-8 ${s.session_id === sessionId ? "bg-slate-800 border border-slate-600" : ""
                    }`}
                >
                  <div className="truncate text-slate-300">
                    {s.model_id?.split('/').pop() || "Unknown"}
                  </div>
                  <div className="flex justify-between text-slate-500 mt-0.5">
                    <span>{s.message_count} msgs</span>
                    <span>{new Date(s.updated_at).toLocaleDateString()}</span>
                  </div>
                </button>
                {/* Delete button - appears on hover */}
                <button
                  type="button"
                  onClick={(e) => handleDeleteSession(s.session_id, e)}
                  className={`absolute right-1 top-1/2 -translate-y-1/2 p-1 rounded text-xs transition-all
                    ${deleteConfirm === s.session_id
                      ? "opacity-100 bg-red-800 text-white"
                      : "opacity-0 group-hover:opacity-100 text-slate-400 hover:text-red-400 hover:bg-slate-700"
                    }`}
                  title={deleteConfirm === s.session_id ? "Click again to confirm" : "Delete session"}
                >
                  {deleteConfirm === s.session_id ? "✓" : "🗑"}
                </button>
              </li>
            ))}
          </ul>
        </div>
      </div>

      {/* Main Chat Area */}
      <div className="flex-1 flex flex-col min-w-0">
        <div className="flex items-center justify-between mb-3">
          <h1 className="text-xl font-semibold">Chat</h1>
          {sessionId && (
            <span className="text-xs text-slate-500 font-mono">
              {sessionId}
            </span>
          )}
        </div>

        <div className="flex-1 flex flex-col space-y-3 overflow-hidden">
          {/* Model Selection */}
          <div className="max-w-xl">
            <label className="block text-sm mb-1">Model</label>
            <ComboBox
              items={useMemo(() => {
                return sortedModels.map((m) => ({
                  value: m.model_id,
                  label: `${m.display_name || m.model_id}${priceSummary(m.model_id) ? ` — ${priceSummary(m.model_id)}` : ""}`,
                }));
              }, [sortedModels, costsQ.data])}
              value={model}
              onChange={setModel}
              placeholder="Select a model..."
            />
            {model && (
              <div className="text-xs text-slate-400 mt-2 space-y-1">
                <div>
                  {priceSummary(model)}
                  {modelMaxTokens && <span className="ml-2">• Max output: {formatTokens(modelMaxTokens)}</span>}
                </div>
                {/* Model Capabilities */}
                <div className="flex flex-wrap gap-2 mt-1">
                  {capabilities?.vision && (
                    <span className="px-2 py-0.5 bg-blue-900/50 text-blue-300 rounded text-xs">🖼️ Vision</span>
                  )}
                  {capabilities?.native_pdf && (
                    <span className="px-2 py-0.5 bg-purple-900/50 text-purple-300 rounded text-xs">📄 PDF</span>
                  )}
                  {capabilities?.native_files && (
                    <span className="px-2 py-0.5 bg-green-900/50 text-green-300 rounded text-xs">📁 Files</span>
                  )}
                  {capabilities?.audio_input && (
                    <span className="px-2 py-0.5 bg-orange-900/50 text-orange-300 rounded text-xs">🎵 Audio</span>
                  )}
                  {!capabilities?.vision && !capabilities?.native_pdf && !capabilities?.native_files && !capabilities?.audio_input && (
                    <span className="text-slate-500">Text only</span>
                  )}
                </div>
                {supportedTypes.length > 0 && (
                  <div className="text-slate-500">
                    Attachments: {supportedTypes.map((t: string) => t.split('/')[1]).join(', ')}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* System Prompt (inline) */}
          <details className="max-w-xl">
            <summary className="text-sm text-slate-400 hover:text-slate-300 cursor-pointer">System Prompt</summary>
            <textarea
              className="w-full border border-slate-700 rounded p-2 mt-2 min-h-[60px] bg-slate-900 text-sm"
              placeholder="Optional system prompt..."
              value={systemPrompt}
              onChange={(e) => setSystemPrompt(e.target.value)}
            />
          </details>

          {/* Conversation History */}
          <div
            ref={messagesContainerRef}
            onScroll={handleScroll}
            className="border border-slate-700 rounded bg-slate-900 min-h-[200px] max-h-[400px] overflow-auto"
          >
            {messages.length === 0 ? (
              <div className="p-4 text-slate-500 text-center">
                Start a conversation by typing a message below
              </div>
            ) : (
              <div className="divide-y divide-slate-800">
                {messages.map((msg, i) => (
                  <div
                    key={i}
                    className={`p-3 ${msg.role === "user" ? "bg-slate-800/30" : ""}`}
                  >
                    <div className="text-xs text-slate-500 mb-1 capitalize">
                      {msg.role}
                      {msg.attachmentCount && msg.attachmentCount > 0 && (
                        <span className="ml-2 text-blue-400">📎 {msg.attachmentCount} file{msg.attachmentCount > 1 ? 's' : ''}</span>
                      )}
                      {msg.isThinking && !msg.content && (
                        <span className="ml-2 text-yellow-400 animate-pulse">🤔 Thinking...</span>
                      )}
                    </div>
                    {/* Reasoning (collapsible) - shows during streaming too */}
                    {msg.reasoning && (
                      <details className="mb-2 border border-slate-700 rounded bg-slate-900/50" open={msg.isThinking}>
                        <summary className="p-2 cursor-pointer text-sm text-slate-400">
                          💭 Reasoning {msg.isThinking && <span className="animate-pulse">...</span>}
                        </summary>
                        <div className="p-3 text-sm text-slate-300 whitespace-pre-wrap font-mono">
                          {msg.reasoning}
                        </div>
                      </details>
                    )}
                    {/* Content or generating indicator */}
                    {msg.content ? (
                      <div className="whitespace-pre-wrap">{msg.content}</div>
                    ) : msg.isThinking && !msg.reasoning ? (
                      <div className="text-slate-500 italic animate-pulse">Generating response...</div>
                    ) : null}
                    {/* Annotations */}
                    {msg.annotations && msg.annotations.length > 0 && (
                      <div className="mt-2 pt-2 border-t border-slate-800">
                        <div className="text-xs text-slate-500 mb-1">🔗 Sources</div>
                        <ul className="text-xs space-y-1">
                          {msg.annotations.map((ann, j) => (
                            ann.url_citation && (
                              <li key={j}>
                                <a
                                  href={ann.url_citation.url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="text-blue-400 hover:underline"
                                >
                                  {ann.url_citation.title || ann.url_citation.url}
                                </a>
                              </li>
                            )
                          ))}
                        </ul>
                      </div>
                    )}
                    {/* Tool Calls */}
                    {msg.tool_calls && msg.tool_calls.length > 0 && (
                      <div className="mt-2 pt-2 border-t border-slate-800">
                        <div className="text-xs text-slate-500 mb-1">🔧 Tool Calls</div>
                        <div className="space-y-2">
                          {msg.tool_calls.map((tc, j) => (
                            <div key={j} className="bg-slate-800 rounded p-2 text-sm font-mono">
                              <div className="flex items-center gap-2 mb-1">
                                <span className="text-blue-400 font-semibold">{tc.function.name}</span>
                                <span className="text-xs text-slate-500">({tc.type})</span>
                              </div>
                              <pre className="text-xs text-slate-300 overflow-x-auto whitespace-pre-wrap">
                                {(() => {
                                  try {
                                    return JSON.stringify(JSON.parse(tc.function.arguments), null, 2);
                                  } catch {
                                    return tc.function.arguments;
                                  }
                                })()}
                              </pre>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                    {/* Generated Images */}
                    {msg.images && msg.images.length > 0 && (
                      <div className="mt-2 pt-2 border-t border-slate-800">
                        <div className="text-xs text-slate-500 mb-2">🖼️ Generated Images</div>
                        <div className="flex gap-4 flex-wrap">
                          {msg.images.map((img, j) => {
                            // Handle multiple possible image URL formats
                            const imgUrl = typeof img === 'string'
                              ? img
                              : (img.url || (img as any).imageUrl?.url || (img as any).image_url?.url || (img as any).b64_json && `data:image/png;base64,${(img as any).b64_json}`);

                            if (!imgUrl) return null;

                            // Download handler
                            const handleDownload = (e: React.MouseEvent) => {
                              e.preventDefault();
                              const link = document.createElement('a');
                              link.href = imgUrl;
                              link.download = `generated-image-${j + 1}.png`;
                              document.body.appendChild(link);
                              link.click();
                              document.body.removeChild(link);
                            };

                            return (
                              <div key={j} className="relative group">
                                <a
                                  href={imgUrl}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="block"
                                >
                                  <img
                                    src={imgUrl}
                                    alt={`Generated image ${j + 1}`}
                                    className="max-w-[400px] max-h-[400px] rounded border border-slate-700 hover:border-blue-500 transition-colors"
                                    onError={(e) => {
                                      console.error("Image failed to load:", img);
                                      (e.target as HTMLImageElement).style.display = 'none';
                                    }}
                                  />
                                </a>
                                {/* Download button */}
                                <button
                                  onClick={handleDownload}
                                  className="absolute bottom-2 right-2 px-2 py-1 bg-slate-900/80 hover:bg-slate-800 text-white text-xs rounded opacity-0 group-hover:opacity-100 transition-opacity"
                                  title="Download image"
                                >
                                  ⬇️ Download
                                </button>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          {error && <div className="text-red-600 text-sm">{error}</div>}

          {/* Chat Form */}
          <form onSubmit={handleSend} className="space-y-3">
            <textarea
              className="w-full border border-slate-700 rounded p-2 min-h-[80px] bg-slate-900"
              placeholder="Type your message..."
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  handleSend(e);
                }
              }}
            />

            {/* Attachment Preview */}
            {attachments.length > 0 && (
              <div className="flex gap-2 flex-wrap p-2 border border-slate-700 rounded bg-slate-900/50">
                {attachments.map((att, i) => (
                  <div key={i} className="relative border border-slate-600 rounded p-1 bg-slate-800">
                    {att.preview ? (
                      <img src={att.preview} alt="" className="h-16 w-16 object-cover rounded" />
                    ) : (
                      <div className="h-16 w-16 flex items-center justify-center text-xs text-slate-400 text-center">
                        📄<br />{att.file.name.slice(-12)}
                      </div>
                    )}
                    <button
                      type="button"
                      onClick={() => setAttachments((prev) => prev.filter((_, j) => j !== i))}
                      className="absolute -top-2 -right-2 bg-red-600 hover:bg-red-500 text-white rounded-full w-5 h-5 text-xs flex items-center justify-center"
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}

            <div className="flex items-center gap-4 flex-wrap">
              {/* Attachment Button */}
              <label
                className={`flex items-center gap-1 text-sm cursor-pointer px-2 py-1 rounded border ${supportedTypes.length > 0
                  ? "border-slate-600 hover:bg-slate-700 text-slate-300"
                  : "border-slate-800 text-slate-600 cursor-not-allowed"
                  }`}
                title={
                  supportedTypes.length > 0
                    ? `Supported: ${supportedTypes.map((t: string) => t.split('/')[1]).join(', ')}`
                    : "This model does not support file attachments"
                }
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  accept={supportedTypes.join(",")}
                  onChange={handleFileSelect}
                  className="hidden"
                  disabled={supportedTypes.length === 0}
                />
                📎 Attach
                {attachments.length > 0 && (
                  <span className="bg-blue-600 text-white text-xs rounded-full px-1.5">{attachments.length}</span>
                )}
              </label>

              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={stream}
                  onChange={(e) => setStream(e.target.checked)}
                />
                Stream
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={webSearch}
                  onChange={(e) => setWebSearch(e.target.checked)}
                />
                <span className="flex items-center gap-1">
                  🔍 Web Search
                  <span className="text-xs text-slate-500">(+$0.01)</span>
                </span>
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={jsonMode}
                  onChange={(e) => setJsonMode(e.target.checked)}
                />
                📋 Structured
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={thinkingMode}
                  onChange={(e) => setThinkingMode(e.target.checked)}
                />
                🧠 Thinking
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={toolsEnabled}
                  onChange={(e) => setToolsEnabled(e.target.checked)}
                />
                🔧 Tools
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={imageGenMode}
                  onChange={(e) => setImageGenMode(e.target.checked)}
                />
                🖼️ Image
              </label>
              <button
                disabled={loading || !input.trim() || !model}
                className="px-4 py-2 bg-slate-700 text-white rounded disabled:opacity-50"
              >
                {loading ? "Sending..." : "Send"}
              </button>
            </div>

            {/* Extended Options Row */}
            <div className="flex items-center gap-4 flex-wrap text-xs">
              <div className="flex items-center gap-2">
                <span className="text-slate-500">Max tokens:</span>
                <input
                  type="range"
                  min={256}
                  max={modelMaxTokens}
                  step={256}
                  value={maxTokens ?? modelMaxTokens}
                  onChange={(e) => setMaxTokens(Number(e.target.value))}
                  className="w-24 accent-blue-500"
                />
                <span className="text-slate-400">
                  {maxTokens === null ? `Auto (${formatTokens(modelMaxTokens)})` : formatTokens(maxTokens)}
                </span>
                {maxTokens !== null && (
                  <button
                    type="button"
                    onClick={() => setMaxTokens(null)}
                    className="text-slate-500 hover:text-slate-300 underline"
                  >
                    auto
                  </button>
                )}
              </div>
              {thinkingMode && (
                <div className="flex items-center gap-2">
                  <span className="text-slate-500">Thinking budget:</span>
                  <input
                    type="range"
                    min={1024}
                    max={modelMaxTokens}
                    step={1000}
                    value={Math.min(thinkingBudget, modelMaxTokens)}
                    onChange={(e) => setThinkingBudget(Number(e.target.value))}
                    className="w-24 accent-purple-500"
                  />
                  <span className="text-slate-400">{(thinkingBudget / 1000).toFixed(0)}K</span>
                </div>
              )}
            </div>

            {/* Structured Outputs Schema (only visible if Structured mode is on) */}
            {jsonMode && (
              <div className="border border-slate-700 rounded p-2 bg-slate-900/50 space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-slate-400">Structured Output Schema</span>
                  <button
                    type="button"
                    onClick={() => {
                      setJsonSchemaName("person");
                      setJsonSchema(JSON.stringify({
                        type: "object",
                        properties: {
                          name: { type: "string", description: "Person's full name" },
                          age: { type: "integer", description: "Person's age in years" },
                          email: { type: "string", format: "email", description: "Email address" }
                        },
                        required: ["name", "age"]
                      }, null, 2));
                    }}
                    className="text-xs text-blue-400 hover:text-blue-300 hover:underline"
                  >
                    Use Template
                  </button>
                </div>
                <input
                  type="text"
                  className="w-full border border-slate-700 rounded p-1.5 bg-slate-900 text-sm"
                  placeholder="Schema name (e.g., 'response')"
                  value={jsonSchemaName}
                  onChange={(e) => setJsonSchemaName(e.target.value)}
                />
                <textarea
                  className="w-full border border-slate-700 rounded p-1.5 bg-slate-900 text-sm font-mono min-h-[160px]"
                  placeholder='{"type": "object", "properties": {...}}'
                  value={jsonSchema}
                  onChange={(e) => setJsonSchema(e.target.value)}
                />
              </div>
            )}

            {/* Tools Definition (only visible if Tools mode is on) */}
            {toolsEnabled && (
              <div className="border border-slate-700 rounded p-2 bg-slate-900/50 space-y-2">
                <div className="flex items-center justify-between">
                  <div className="text-xs text-slate-400">
                    Define tools as a JSON array. See{" "}
                    <a
                      href="https://openrouter.ai/models?supported_parameters=tools"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-blue-400 hover:underline"
                    >
                      supported models
                    </a>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      setToolsJson(JSON.stringify([{
                        type: "function",
                        function: {
                          name: "get_weather",
                          description: "Get current weather for a location",
                          parameters: {
                            type: "object",
                            properties: {
                              location: { type: "string", description: "City name (e.g., 'Tokyo')" },
                              units: { type: "string", enum: ["celsius", "fahrenheit"], description: "Temperature units" }
                            },
                            required: ["location"]
                          }
                        }
                      }], null, 2));
                    }}
                    className="text-xs text-blue-400 hover:text-blue-300 hover:underline"
                  >
                    Use Template
                  </button>
                </div>
                <textarea
                  className="w-full border border-slate-700 rounded p-1.5 bg-slate-900 text-sm font-mono min-h-[240px]"
                  placeholder={`[{
  "type": "function",
  "function": {
    "name": "get_weather",
    "description": "Get current weather for a location",
    "parameters": {
      "type": "object",
      "properties": {
        "location": {"type": "string", "description": "City name"}
      },
      "required": ["location"]
    }
  }
}]`}
                  value={toolsJson}
                  onChange={(e) => setToolsJson(e.target.value)}
                />
              </div>
            )}
          </form>
        </div>
      </div>
    </div >
  );
}

export default function ChatPage() {
  return (
    <Suspense fallback={<div>Loading...</div>}>
      <ChatContent />
    </Suspense>
  );
}
