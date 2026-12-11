"use client";

// React hook that opens an SSE stream against /api/chat/.../messages and
// reduces the events into a single in-flight assistant message. The hook
// returns:
//   - `streaming`: boolean — true between session-open and stop/error
//   - `start(text)`: POSTs the user message and begins streaming
//   - `cancel()`: tells the backend to stop and aborts the fetch
//   - `inflight`: the assistant message being built (or null when idle)
//   - `lastEvent`: the most recent SSE event (used for artifact-detection
//     in the parent component so we don't re-render the whole pane on
//     every text_delta)
//   - `error`: error string (or null)

import { useCallback, useRef, useState } from "react";
import type { RenderedMessage, StreamEvent, ToolEvent } from "./types";
import {
  openCreditGate,
  parsePaymentRequired,
  type CreditGate
} from "@/lib/credit-gate";

export type StartArgs = {
  workspaceId: string;
  sessionId: string;
  text: string;
  onSessionOpen?: (e: Extract<StreamEvent, { type: "session" }>) => void;
  onStreamEnd?: (final: RenderedMessage | null, stop?: Extract<StreamEvent, { type: "stop" }>) => void;
  onEvent?: (e: StreamEvent) => void;
};

export function useChatStream() {
  const [inflight, setInflight] = useState<RenderedMessage | null>(null);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Set when a paid call returns HTTP 402 so the thread can render an inline
  // credit CTA rather than a plain error row.
  const [creditGate, setCreditGate] = useState<CreditGate | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const cancelTargetRef = useRef<{ workspaceId: string; sessionId: string } | null>(null);

  const start = useCallback(async (args: StartArgs) => {
    const { workspaceId, sessionId, text, onSessionOpen, onStreamEnd, onEvent } = args;
    if (abortRef.current) {
      abortRef.current.abort();
    }
    const ctl = new AbortController();
    abortRef.current = ctl;
    cancelTargetRef.current = { workspaceId, sessionId };
    setError(null);
    setCreditGate(null);
    setStreaming(true);

    // Seed an empty assistant placeholder so the UI immediately shows the
    // streaming bubble + typing indicator.
    const placeholder: RenderedMessage = {
      kind: "assistant",
      id: "pending",
      text: "",
      toolEvents: [],
      streaming: true
    };
    setInflight(placeholder);

    let final: RenderedMessage | null = placeholder;
    let stopEvent: Extract<StreamEvent, { type: "stop" }> | undefined;

    try {
      const res = await fetch(
        `/api/chat/workspaces/${workspaceId}/sessions/${sessionId}/messages`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
          body: JSON.stringify({ text }),
          signal: ctl.signal
        }
      );
      if (!res.ok || !res.body) {
        // Paid "smart" AI call with no credits/entitlement/BYOK → HTTP 402 with a
        // frozen JSON gate body. Surface it as a structured credit gate (pop the
        // global modal + an inline CTA) instead of a bare error string, and
        // settle the turn without committing an empty assistant bubble.
        if (res.status === 402) {
          const gate = await parsePaymentRequired(res);
          if (gate) {
            openCreditGate(gate);
            setCreditGate(gate);
            setError(gate.detail);
            setInflight(null);
            final = null;
            return;
          }
        }
        const detail = await res.text().catch(() => "");
        throw new Error(detail || `HTTP ${res.status}`);
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        // SSE frames are separated by a blank line. Parse all complete frames.
        let split: number;
        while ((split = buf.indexOf("\n\n")) >= 0) {
          const frame = buf.slice(0, split);
          buf = buf.slice(split + 2);

          // Each frame is { event: <name>, data: <json> }.
          let eventName = "message";
          const dataLines: string[] = [];
          for (const line of frame.split("\n")) {
            if (line.startsWith(":")) continue; // comment / heartbeat
            if (line.startsWith("event:")) {
              eventName = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trimStart());
            }
          }
          if (dataLines.length === 0) continue;
          let data: unknown;
          try {
            data = JSON.parse(dataLines.join("\n"));
          } catch {
            continue;
          }
          const evt = { type: eventName, ...(data as object) } as StreamEvent;
          onEvent?.(evt);

          if (evt.type === "session") {
            // Re-key the placeholder to the assistant_message_id so the UI
            // can persist it cleanly after stream end.
            setInflight((prev) =>
              prev && prev.kind === "assistant"
                ? { ...prev, id: evt.assistant_message_id, model: evt.model }
                : prev
            );
            final = {
              kind: "assistant",
              id: evt.assistant_message_id,
              text: "",
              toolEvents: [],
              streaming: true,
              model: evt.model
            };
            onSessionOpen?.(evt);
          } else if (evt.type === "text_delta") {
            const delta = evt.text;
            setInflight((prev) => {
              if (!prev || prev.kind !== "assistant") return prev;
              return { ...prev, text: prev.text + delta };
            });
            if (final && final.kind === "assistant") {
              final = { ...final, text: final.text + delta };
            }
          } else if (evt.type === "tool_call") {
            const tc: ToolEvent = {
              id: evt.id,
              name: evt.name,
              args: evt.args
            };
            setInflight((prev) => {
              if (!prev || prev.kind !== "assistant") return prev;
              return { ...prev, toolEvents: [...prev.toolEvents, tc] };
            });
            if (final && final.kind === "assistant") {
              final = { ...final, toolEvents: [...final.toolEvents, tc] };
            }
          } else if (evt.type === "tool_result") {
            setInflight((prev) => {
              if (!prev || prev.kind !== "assistant") return prev;
              return {
                ...prev,
                toolEvents: prev.toolEvents.map((te) =>
                  te.id === evt.id
                    ? {
                        ...te,
                        result: evt.result,
                        artifactKind: evt.artifact_kind,
                        artifactSize: evt.artifact_size
                      }
                    : te
                )
              };
            });
            if (final && final.kind === "assistant") {
              final = {
                ...final,
                toolEvents: final.toolEvents.map((te) =>
                  te.id === evt.id
                    ? {
                        ...te,
                        result: evt.result,
                        artifactKind: evt.artifact_kind,
                        artifactSize: evt.artifact_size
                      }
                    : te
                )
              };
            }
          } else if (evt.type === "stop") {
            stopEvent = evt;
            // AO-CHAT-MODEL-LABEL-1: the label is the model group the gateway
            // REPORTS, carried on the stop frame. Set it here (the session
            // frame deliberately sends model:null) so the committed bubble —
            // and anything derived from `final` — names the answerer, or null
            // when the response reported none.
            const reportedModel: string | null = evt.model ?? null;
            setInflight((prev) => {
              if (!prev || prev.kind !== "assistant") return prev;
              return {
                ...prev,
                streaming: false,
                stopReason: evt.stop_reason,
                cancelled: evt.stop_reason === "cancelled",
                model: reportedModel
              };
            });
            if (final && final.kind === "assistant") {
              final = {
                ...final,
                streaming: false,
                stopReason: evt.stop_reason,
                cancelled: evt.stop_reason === "cancelled",
                model: reportedModel
              };
            }
          } else if (evt.type === "error") {
            // Terminal: the backend sends NO `stop` frame after an error, so we
            // settle the turn here. Otherwise the still-"streaming" placeholder
            // gets committed by onStreamEnd as an eternal typing bubble.
            setError(evt.message);
            setInflight(null);
            final =
              final && final.kind === "assistant" && (final.text || final.toolEvents.length)
                ? { ...final, streaming: false } // keep partial output, settled
                : null; // nothing useful streamed → don't commit an empty bubble
          }
        }
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (msg !== "BodyStreamBuffer was aborted" && msg !== "The user aborted a request.") {
        setError(msg);
      }
    } finally {
      setStreaming(false);
      abortRef.current = null;
      onStreamEnd?.(final, stopEvent);
    }
  }, []);

  const cancel = useCallback(async () => {
    // Always wire-fire a cancel to the server; aborting the fetch on the
    // client alone doesn't stop the LLM call upstream.
    const target = cancelTargetRef.current;
    if (target) {
      try {
        await fetch(
          `/api/chat/workspaces/${target.workspaceId}/sessions/${target.sessionId}/cancel`,
          { method: "POST" }
        );
      } catch {
        // Best-effort: even if cancel fails, abort the client fetch.
      }
    }
    abortRef.current?.abort();
    setStreaming(false);
  }, []);

  const clear = useCallback(() => {
    // NB: deliberately does NOT reset `error`. onStreamEnd calls clear() right
    // after a turn settles; clearing the error here would wipe a just-set
    // failure before the user sees it. The next start() resets error instead.
    setInflight(null);
  }, []);

  // Explicitly clear a surfaced error — call when abandoning the current turn
  // (new chat, switching/resuming a session) so a prior failure's ErrorRow
  // doesn't linger under the fresh thread until the next send.
  const clearError = useCallback(() => {
    setError(null);
    setCreditGate(null);
  }, []);

  return { inflight, streaming, error, creditGate, start, cancel, clear, clearError };
}
