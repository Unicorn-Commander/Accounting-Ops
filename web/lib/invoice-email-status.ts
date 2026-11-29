// AO-INV-3: customer-facing copy for the /issue route's own email_status.
// Pure + dependency-free so the detail page, the client component and the
// smoke test can all import it by relative path (tsx has no Next "@/*" alias).

/**
 * Map the /issue route's own `email_status` to customer-facing copy. The
 * route reports the truth — "draft" when it staged a draft in Email-Ops,
 * "skipped" when no draft was made, or "error" when staging failed — and we
 * never invent a silent "skipped" here: the wording is taken from the route's
 * answer.
 *
 * R2-2: `skipped` is returned by stage_invoice_email for several causes (
 * Email-Ops not configured, the customer has no email, or no workspace id
 * (app/ar/invoice_brand/email_draft.py); the route does not tell us which, so
 * the copy must be true for all of them and must not name a cause: it says no
 * draft was made and what to do instead. AO-INV-10b: a staging attempt that
 * FAILED (HTTP >= 400 or transport error) is reported as `error`, so the
 * error case below is reachable and the skip case is no longer used to cover
 * a failure.
 */
export function emailStatusCopy(
  emailStatus: string | null | undefined
): string {
  switch (emailStatus) {
    case "draft":
      return "Draft staged in Email-Ops, waiting for approval.";
    case "skipped":
      return "No email draft was made. Copy the invoice link and send it yourself.";
    case "error":
      // AO-INV-10b: the route's answer really says failed (stage_invoice_email
      // returns "error" on an HTTP >= 400 or transport failure), so naming
      // the failure here is true.
      return "Staging the email in Email-Ops failed. Send the PDF yourself.";
    default:
      return "Email state unknown. Send the PDF yourself.";
  }
}
