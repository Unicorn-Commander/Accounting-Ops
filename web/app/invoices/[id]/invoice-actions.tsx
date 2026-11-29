"use client";

import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";
import { Ban, CheckCircle2, KeyRound, Loader2, Send } from "lucide-react";
import { Card } from "@/components/primitives";
import { cn } from "@/lib/cn";
import { MoneyParseError, formatCents, parseDollars } from "@/lib/money";
import type { InvoiceStatus } from "@/lib/invoices";
import { emailStatusCopy } from "@/lib/invoice-email-status";

type IssueResult = {
  public_url: string | null;
  hosted_pay_url: string | null;
  email_status: string | null | undefined;
};

export function InvoiceActions({
  workspaceId,
  invoiceId,
  status,
  balanceDue,
  currency,
  hasPayments,
  role
}: {
  workspaceId: string;
  invoiceId: string;
  status: InvoiceStatus;
  balanceDue: string;
  currency: string;
  hasPayments: boolean;
  role: string;
}) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);
  const [payAmount, setPayAmount] = useState(balanceDue);
  const [payMethod, setPayMethod] = useState("manual");
  const [voiding, setVoiding] = useState(false);
  const [voidReason, setVoidReason] = useState("");
  const [issuing, setIssuing] = useState(false);
  const [issueResult, setIssueResult] = useState<IssueResult | null>(null);
  const [regenerating, setRegenerating] = useState(false);
  const [regenResult, setRegenResult] = useState<IssueResult | null>(null);
  const [copied, setCopied] = useState(false);

  const isClosed = status === "void" || status === "paid";
  const balanceNum = parseFloat(balanceDue);

  // AO-INV-1: the backend issue route floors at accountant (app.tenancy
  // _ROLE_RANK). Bookkeepers (rank 2) are hidden the whole actions card by the
  // detail page, so this is a second, defensive gate.
  const canIssue = ["owner", "admin", "accountant", "cpa", "client_owner", "platform_admin"].includes(
    role
  );

  // AO-INV-10 (R2): the existing POST /pay-link route floors at admin
  // (app/api/invoices.py require_role(workspace, "admin")). The button is shown
  // only to the roles that may call it, and only for an issued, unpaid
  // invoice. Regenerating mints a fresh link and revokes the one sent before.
  const canRegenerate = ["owner", "admin", "client_owner", "platform_admin"].includes(role);
  const canMakePublicLink =
    canRegenerate &&
    (status === "sent" || status === "partial" || status === "overdue") &&
    parseFloat(balanceDue) > 0;

  async function post(path: string, body: unknown) {
    const res = await fetch(
      `/api/workspaces/${workspaceId}/invoices/${invoiceId}/${path}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      }
    );
    if (!res.ok) {
      const b = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
      throw new Error(b.detail ?? "Request failed");
    }
    return res.json();
  }

  function markPaid() {
    setError(null);
    let cents: number;
    try {
      cents = parseDollars(payAmount);
    } catch (e) {
      setError(e instanceof MoneyParseError ? e.message : "Invalid amount");
      return;
    }
    if (cents <= 0) return setError("Amount must be positive.");
    setIssueResult(null);
    startTransition(async () => {
      try {
        await post("payments", {
          amount: formatCents(cents),
          method: payMethod
        });
        router.refresh();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Payment failed");
      }
    });
  }

  function voidInvoice() {
    setError(null);
    if (!voidReason.trim()) return setError("A void reason is required.");
    setIssueResult(null);
    startTransition(async () => {
      try {
        await post("void", { reason: voidReason.trim() });
        setVoiding(false);
        router.refresh();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Void failed");
      }
    });
  }

  // AO-INV-1: issue the draft. POSTs the existing /issue route (no backend
  // change) and then shows what it answers: the public/pay link with a Copy
  // button, whether a Stripe link exists, and the email state. The email
  // copy comes from the route's own email_status (AO-INV-3), never a
  // silent "skipped".
  function issueInvoice() {
    setError(null);
    setIssueResult(null);
    setIssuing(true);
    startTransition(async () => {
      try {
        const res = (await post("issue", { send_email: false })) as IssueResult;
        setIssueResult(res);
        router.refresh();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Issue failed");
      } finally {
        setIssuing(false);
      }
    });
  }

  // AO-INV-10 (R2): the public link exists only in the answer of the /issue
  // and of the existing /pay-link routes (the database stores only a token
  // hash, so a read never carries it). This calls the existing route and
  // shows the link it answers, with a warning that the old one stops working.
  function regeneratePayLink() {
    setError(null);
    setRegenResult(null);
    setRegenerating(true);
    startTransition(async () => {
      try {
        const res = (await post("pay-link", {})) as IssueResult;
        setRegenResult(res);
        router.refresh();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Regenerating the link failed");
      } finally {
        setRegenerating(false);
      }
    });
  }

  async function copyLink(value: string) {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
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
    setCopied(true);
    window.setTimeout(() => setCopied(false), 2000);
  }

  return (
    <Card>
      <p className="mb-3 text-[10px] font-medium uppercase tracking-wider text-ink-tertiary">
        Actions
      </p>

      {/* AO-INV-1: issue the draft (accountant and up). */}
      {canIssue && status === "draft" && (
        <div className="space-y-2">
          <button
            onClick={issueInvoice}
            disabled={pending}
            className={cn(
              "inline-flex w-full items-center justify-center gap-1.5 rounded-md bg-brand-500 px-3 py-2 text-sm font-medium text-white hover:bg-brand-600",
              pending && "cursor-wait opacity-60"
            )}
          >
            {issuing ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <Send size={13} />
            )}
            Issue invoice
          </button>
        </div>
      )}

      {/* AO-INV-1: what the /issue route answered. */}
      {issueResult && (
        <div className="mt-4 space-y-2 border-t border-subtle pt-4">
          <p className="text-[10px] font-medium uppercase tracking-wider text-ink-tertiary">
            Issue result
          </p>

          {issueResult.public_url ? (
            <div className="flex items-center gap-1.5">
              <a
                href={issueResult.public_url}
                target="_blank"
                rel="noopener noreferrer"
                className="min-w-0 flex-1 truncate font-mono text-[11px] text-ink-secondary hover:text-ink-primary"
                title={issueResult.public_url}
              >
                {issueResult.public_url}
              </a>
              <button
                onClick={() => copyLink(issueResult.public_url as string)}
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-default bg-surface px-2 py-1 text-[11px] font-medium text-ink-secondary hover:bg-elevated"
              >
                {copied ? (
                  <>
                    <CheckCircle2 size={11} className="text-credit" /> Copied
                  </>
                ) : (
                  "Copy"
                )}
              </button>
            </div>
          ) : (
            <p className="text-xs text-ink-tertiary">
              No public link was returned.
            </p>
          )}

          {issueResult.hosted_pay_url ? (
            <p className="text-xs text-ink-secondary">
              Stripe pay link: available
            </p>
          ) : (
            <p className="text-xs text-ink-tertiary">
              Stripe pay link: not connected
            </p>
          )}

          {/* AO-INV-3: the email state, from the route's own email_status. */}
          <p className="text-xs text-ink-secondary">{emailStatusCopy(issueResult.email_status)}</p>
        </div>
      )}

      {/* AO-INV-10 (R2): the public link is never in a read. An admin (the
          role floor of POST /pay-link) can mint a fresh one for an issued,
          unpaid invoice; the answer shows it and the old link stops working. */}
      {canMakePublicLink && !regenResult && (
        <div className="mt-4 border-t border-subtle pt-4">
          <button
            onClick={regeneratePayLink}
            disabled={pending}
            className={cn(
              "inline-flex w-full items-center justify-center gap-1.5 rounded-md border border-default bg-surface px-3 py-2 text-sm font-medium text-ink-secondary hover:bg-elevated",
              pending && "cursor-wait opacity-60"
            )}
          >
            {regenerating ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <KeyRound size={13} />
            )}
            Make a new public link
          </button>
          <p className="mt-2 text-xs text-ink-tertiary">
            The old link stops working.
          </p>
        </div>
      )}

      {regenResult && (
        <div className="mt-4 space-y-2 border-t border-subtle pt-4">
          <p className="text-[10px] font-medium uppercase tracking-wider text-ink-tertiary">
            New public link
          </p>
          {regenResult.public_url ? (
            <div className="flex items-center gap-1.5">
              <a
                href={regenResult.public_url}
                target="_blank"
                rel="noopener noreferrer"
                className="min-w-0 flex-1 truncate font-mono text-[11px] text-ink-secondary hover:text-ink-primary"
                title={regenResult.public_url}
              >
                {regenResult.public_url}
              </a>
              <button
                onClick={() => copyLink(regenResult.public_url as string)}
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-default bg-surface px-2 py-1 text-[11px] font-medium text-ink-secondary hover:bg-elevated"
              >
                {copied ? (
                  <>
                    <CheckCircle2 size={11} className="text-credit" /> Copied
                  </>
                ) : (
                  "Copy"
                )}
              </button>
            </div>
          ) : (
            <p className="text-xs text-ink-tertiary">
              No public link was returned.
            </p>
          )}
          <p className="text-xs text-ink-tertiary">
            The old link stops working.
          </p>
        </div>
      )}

      {!isClosed && balanceNum > 0 && (
        <div className="space-y-2">
          <label className="block text-[10px] uppercase tracking-wider text-ink-tertiary">
            Record payment
          </label>
          <div className="flex items-center gap-2">
            <input
              type="text"
              value={payAmount}
              onChange={(e) => setPayAmount(e.target.value)}
              aria-label="Payment amount"
              className="w-28 rounded-md border border-default bg-canvas py-1.5 px-2 text-sm font-mono"
            />
            <select
              value={payMethod}
              onChange={(e) => setPayMethod(e.target.value)}
              aria-label="Payment method"
              className="flex-1 rounded-md border border-default bg-canvas py-1.5 px-2 text-sm"
            >
              {["manual", "ach", "card", "check", "wire", "cash", "other"].map(
                (m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                )
              )}
            </select>
          </div>
          <button
            onClick={markPaid}
            disabled={pending}
            className={cn(
              "inline-flex w-full items-center justify-center gap-1.5 rounded-md bg-credit/90 px-3 py-2 text-sm font-medium text-white hover:bg-credit",
              pending && "cursor-wait opacity-60"
            )}
          >
            {pending ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <CheckCircle2 size={13} />
            )}
            Mark paid ({formatMoney(payAmount, currency)})
          </button>
        </div>
      )}

      {status === "paid" && (
        <p className="rounded-md border border-credit/30 bg-credit/[0.06] px-3 py-2 text-xs text-credit">
          Fully paid: balance is zero.
        </p>
      )}
      {status === "void" && (
        <p className="rounded-md border border-blocked/30 bg-blocked/[0.06] px-3 py-2 text-xs text-blocked">
          This invoice is void (reversed in the ledger).
        </p>
      )}

      {/* Void (only when not already void/paid and no payments) */}
      {status !== "void" && !hasPayments && (
        <div className="mt-4 border-t border-subtle pt-4">
          {!voiding ? (
            <button
              onClick={() => setVoiding(true)}
              className="inline-flex w-full items-center justify-center gap-1.5 rounded-md border border-debit/40 bg-transparent px-3 py-2 text-sm font-medium text-debit hover:bg-debit/[0.06]"
            >
              <Ban size={13} /> Void invoice
            </button>
          ) : (
            <div className="space-y-2">
              <input
                type="text"
                value={voidReason}
                onChange={(e) => setVoidReason(e.target.value)}
                placeholder="Reason (required)"
                aria-label="Void reason"
                className="w-full rounded-md border border-default bg-canvas py-1.5 px-2 text-sm"
              />
              <div className="flex gap-2">
                <button
                  onClick={voidInvoice}
                  disabled={pending}
                  className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-md bg-debit/90 px-3 py-2 text-sm font-medium text-white hover:bg-debit"
                >
                  {pending ? <Loader2 size={13} className="animate-spin" /> : null}
                  Confirm void
                </button>
                <button
                  onClick={() => {
                    setVoiding(false);
                    setVoidReason("");
                  }}
                  className="rounded-md border border-default bg-surface px-3 py-2 text-sm text-ink-secondary hover:bg-elevated"
                >
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {error && (
        <div className="mt-3 rounded-md border border-debit/40 bg-debit/[0.06] px-3 py-2 text-xs text-debit">
          {error}
        </div>
      )}
    </Card>
  );
}

function formatMoney(value: string, currency = "USD"): string {
  const n = parseFloat(value);
  if (Number.isNaN(n)) return "—";
  const sym = currency === "USD" ? "$" : `${currency} `;
  return `${sym}${Math.abs(n).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  })}`;
}
