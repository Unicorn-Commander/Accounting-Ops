// AO-CHAT-MODEL-LABEL-1 smoke: the CFO chat bubble shows the model group the
// GATEWAY REPORTS for the answer — not the alias the app asked for. The stop
// frame carries it (agents/chat/runner.py); null when the response reports
// none. The bubble must therefore (1) render the reported group, (2) render
// NO model name when the label is null, and (3) never render the requested
// alias. Pure (server-render to static markup), so it runs under tsx like
// the other smoke tests.

import React from "react";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { MessageBubble } from "../components/chat/message-bubble";
import type { RenderedMessage } from "../components/chat/types";

const REPORTED = "uc/chat-local-p40-131k";
const ALIAS = "accounting-ops-opus";
const AGENT_LABEL = "CFO";

function assistantMessage(model: string | null | undefined): RenderedMessage {
  return {
    kind: "assistant",
    id: "msg-test",
    text: "Our runway is 14 months.",
    toolEvents: [],
    streaming: false,
    model
  };
}

function renderLabel(model: string | null | undefined): string {
  return renderToStaticMarkup(
    <MessageBubble message={assistantMessage(model)} agentLabel={AGENT_LABEL} />
  );
}

// (1) A response that reported uc/chat-local-p40-131k (the fallback rung) is
// labelled with that group — live in the bubble, and again after a reload
// from history (the server row stores the same value).
const withReported = renderLabel(REPORTED);
assert(withReported.includes(REPORTED), "bubble shows the reported model group");
assert(!withReported.includes(ALIAS), "bubble never shows the requested alias");

// (2) A response that reports nothing is labelled null: the bubble must show
// no model name at all (the agent label alone remains).
const withNull = renderLabel(null);
assert(!withNull.includes(REPORTED), "null model: no reported group rendered");
assert(!withNull.includes(ALIAS), "null model: requested alias never rendered");
assert(
  withNull.toUpperCase().includes(AGENT_LABEL.toUpperCase()),
  "null model: agent label still renders"
);

// An empty-string label is treated like null (the backend normalizes it to
// None before streaming; the bubble must not render a stray empty span).
const withEmpty = renderLabel("");
assert(!withEmpty.includes(REPORTED), "empty model: no reported group rendered");
assert(!withEmpty.includes(ALIAS), "empty model: requested alias never rendered");

// (3) A provider id echoed in the model field (OpenRouter-style) renders as
// given, minus the anthropic/ prefix the bubble strips for display.
const withProviderId = renderLabel("anthropic/claude-opus-4-8");
assert(withProviderId.includes("claude-opus-4-8"), "provider id renders stripped");
assert(!withProviderId.includes(ALIAS), "provider id is not the alias");

console.log("chat-model-label.smoke OK");
