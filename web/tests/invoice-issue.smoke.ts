// AO-INV-1 / AO-INV-3 smoke: the email-state copy the detail page shows
// after issuing. Pure — no Next, no network — so it runs under tsx.
import { emailStatusCopy } from "../lib/invoice-email-status";

function assert(cond: boolean, msg: string) {
  if (!cond) {
    console.error("FAIL: " + msg);
    process.exit(1);
  }
}

// AO-INV-3: the copy comes from the route's own email_status, never a silent
// "skipped". Each state maps to exactly the copy the task specifies.
assert(
  emailStatusCopy("draft") ===
    "Draft staged in Email-Ops, waiting for approval.",
  "draft copy"
);
assert(
  emailStatusCopy("skipped") ===
    "No email draft was made. Copy the invoice link and send it yourself.",
  "skipped copy"
);
// R2-2: `skipped` covers several backend causes (Email-Ops not configured,
// no customer email, no workspace id, HTTP/network failure). The copy must be
// true for all of them and must not name a cause.
assert(
  !/not connected/i.test(emailStatusCopy("skipped")),
  "skipped copy must not claim Email-Ops is not connected"
);
assert(
  !/email-ops/i.test(emailStatusCopy("skipped")),
  "skipped copy must not name Email-Ops as the cause"
);
assert(
  emailStatusCopy("error") ===
    "Staging the email in Email-Ops failed. Send the PDF yourself.",
  "error copy"
);
// Unknown / missing state must still say something honest, not invent a
// silent "skipped".
assert(
  emailStatusCopy(null) === "Email state unknown. Send the PDF yourself.",
  "null copy"
);
assert(
  emailStatusCopy(undefined) === "Email state unknown. Send the PDF yourself.",
  "undefined copy"
);
assert(
  emailStatusCopy("weird") === "Email state unknown. Send the PDF yourself.",
  "unknown copy"
);

console.log("invoice-issue.smoke OK");
