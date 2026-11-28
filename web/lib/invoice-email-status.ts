// AO-INV-3: customer-facing copy for the /issue route's own email_status.
// Pure + dependency-free so the detail page, the client component and the
// smoke test can all import it by relative path (tsx has no Next "@/*" alias).

/**
 * Map the /issue route's own `email_status` to customer-facing copy. The
 * route reports the truth — "draft" when it staged a draft in Email-Ops,
 * "skipped" when Email-Ops is not connected or the customer has no address,
 * or "error" when staging failed — and we never invent a silent "skipped"
 * here: the wording is taken from the route's answer.
 */
export function emailStatusCopy(
  emailStatus: string | null | undefined
): string {
  switch (emailStatus) {
    case "draft":
      return "Draft staged in Email-Ops, waiting for approval.";
    case "skipped":
      return "Email-Ops not connected, send the PDF yourself.";
    case "error":
      return "Staging the email in Email-Ops failed. Send the PDF yourself.";
    default:
      return "Email state unknown. Send the PDF yourself.";
  }
}
