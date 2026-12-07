"use client";

import { useState } from "react";
import { Check, Copy, ExternalLink } from "lucide-react";
import { Card } from "@/components/primitives";
import type { InvoiceStatus } from "@/lib/invoices";

type LinkCopyCardProps = {
  publicUrl: string | null;
  hostedPayUrl: string | null;
  status: InvoiceStatus;
};

// AO-INV-10: the "link is shown once at issue" hint is only true for an
// invoice that has not been settled or voided. On a paid or void invoice it
// misleads the accountant, so it is gated to the still-actionable statuses.
const SHOWN_ONCE_STATUSES: ReadonlySet<InvoiceStatus> = new Set([
  "draft",
  "sent",
  "partial",
  "overdue",
]);

/**
 * AO-INV-10: whether the "public link is shown once at issue" hint applies.
 * Exported as a pure function so the smoke test can exercise it without a
 * React render: true for draft/sent/partial/overdue, false for paid/void.
 */
export function showsOnceHint(status: InvoiceStatus): boolean {
  return SHOWN_ONCE_STATUSES.has(status);
}

/**
 * AO-INV-1: show the customer-facing links on an issued invoice.
 * The public /pay link (and the hosted Stripe pay link when it exists) with a
 * Copy button so the accountant can hand the customer the link.
 *
 * AO-INV-10 (R2): the database stores only a hash of the token, so a read can
 * never carry the live link. The row renders only when the /issue or the
 * /pay-link route's answer just gave it. For an issued, unpaid invoice the
 * card instead says the link is shown once at issue; an admin (the role floor
 * of the POST /pay-link route) gets the regenerate button in the Actions card.
 */
export function LinkCopyCard({ publicUrl, hostedPayUrl, status }: LinkCopyCardProps) {
  const [copied, setCopied] = useState<string | null>(null);

  async function copy(label: string, value: string) {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      // Clipboard may be blocked (insecure context / permission denied).
      // Fall back to a hidden textarea + execCommand.
      const ta = document.createElement("textarea");
      ta.value = value;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
      } finally {
        document.body.removeChild(ta);
      }
    }
    setCopied(label);
    window.setTimeout(() => setCopied(null), 2000);
  }

  function Row({
    label,
    value,
    external
  }: {
    label: string;
    value: string;
    external: boolean;
  }) {
    const isCopied = copied === value;
    return (
      <div className="space-y-1">
        <p className="text-[10px] font-medium uppercase tracking-wider text-ink-tertiary">
          {label}
        </p>
        <div className="flex items-center gap-1.5">
          {external ? (
            <a
              href={value}
              target="_blank"
              rel="noopener noreferrer"
              className="flex min-w-0 flex-1 items-center gap-1 truncate font-mono text-[11px] text-ink-secondary hover:text-ink-primary"
              title={value}
            >
              <ExternalLink size={11} className="shrink-0" />
              <span className="truncate">{value}</span>
            </a>
          ) : (
            <span
              className="min-w-0 flex-1 truncate font-mono text-[11px] text-ink-secondary"
              title={value}
            >
              {value}
            </span>
          )}
          <button
            onClick={() => copy(value, value)}
            className="inline-flex shrink-0 items-center gap-1 rounded-md border border-default bg-surface px-2 py-1 text-[11px] font-medium text-ink-secondary hover:bg-elevated"
            aria-label={`Copy ${label}`}
          >
            {isCopied ? (
              <>
                <Check size={11} className="text-credit" /> Copied
              </>
            ) : (
              <>
                <Copy size={11} /> Copy
              </>
            )}
          </button>
        </div>
      </div>
    );
  }

  return (
    <Card>
      <p className="mb-3 text-[10px] font-medium uppercase tracking-wider text-ink-tertiary">
        Links
      </p>
      <div className="space-y-3">
        {publicUrl ? (
          <Row label="Public invoice" value={publicUrl} external />
        ) : hostedPayUrl ? null : showsOnceHint(status) ? (
          <p className="text-xs text-ink-tertiary">
            The public link is shown once, when the invoice is issued.
          </p>
        ) : null}
        {hostedPayUrl && (
          <Row label="Stripe pay" value={hostedPayUrl} external />
        )}
      </div>
    </Card>
  );
}
