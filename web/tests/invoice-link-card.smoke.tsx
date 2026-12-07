// AO-INV-10 (R3) smoke: the "public link is shown once at issue" hint on the
// invoice detail Links card is only true for an invoice that has not been
// settled or voided. It used to render on paid and void invoices too, which
// misleads the accountant. Render the card for each status and assert the
// hint appears for draft/sent/partial/overdue and is absent for paid/void.
// Pure (server-render to static markup), so it runs under tsx like the other
// smoke tests.

import React from "react";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { LinkCopyCard } from "../app/invoices/[id]/link-copy-card";
import type { InvoiceStatus } from "../lib/invoices";

const HINT = "The public link is shown once, when the invoice is issued.";

function renderHintPresent(status: InvoiceStatus): boolean {
  const html = renderToStaticMarkup(
    <LinkCopyCard publicUrl={null} hostedPayUrl={null} status={status} />
  );
  return html.includes(HINT);
}

// The hint is actionable only while the invoice is still open.
assert(renderHintPresent("draft"), "draft: hint shows");
assert(renderHintPresent("sent"), "sent: hint shows");
assert(renderHintPresent("partial"), "partial: hint shows");
assert(renderHintPresent("overdue"), "overdue: hint shows");

// A settled or void invoice: the hint is misleading, so it must not render.
assert(!renderHintPresent("paid"), "paid: hint hidden");
assert(!renderHintPresent("void"), "void: hint hidden");

// A live link (or a Stripe hosted link) always wins over the hint, for any
// status — the accountant sees the link, not the "shown once" copy.
const withLiveLink = renderToStaticMarkup(
  <LinkCopyCard
    publicUrl="https://example.com/pay/inv-1"
    hostedPayUrl={null}
    status="paid"
  />
);
assert(
  withLiveLink.includes("example.com/pay/inv-1"),
  "live link renders"
);
assert(
  !withLiveLink.includes(HINT),
  "live link suppresses the hint"
);

const withStripe = renderToStaticMarkup(
  <LinkCopyCard
    publicUrl={null}
    hostedPayUrl="https://example.com/stripe/pay"
    status="paid"
  />
);
assert(
  withStripe.includes("example.com/stripe/pay"),
  "stripe hosted link renders"
);
assert(
  !withStripe.includes(HINT),
  "stripe hosted link suppresses the hint"
);

console.log("invoice-link-card.smoke OK");
