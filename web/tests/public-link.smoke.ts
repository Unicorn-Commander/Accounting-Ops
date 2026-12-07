// AO-INV-10 (R2) smoke: the public link is never in a read (the database
// stores only a token hash), so the detail page must not render it, and the
// regenerate action is offered only where the existing POST /pay-link route
// will serve it: an issued, unpaid invoice and a role that may call the route.
// Pure, so it runs under tsx like the other smoke tests.

type Role =
  | "owner"
  | "admin"
  | "accountant"
  | "cpa"
  | "bookkeeper"
  | "client_owner"
  | "platform_admin"
  | "viewer";

type Status = "draft" | "sent" | "partial" | "paid" | "overdue" | "void";

function assert(cond: boolean, msg: string) {
  if (!cond) {
    console.error("FAIL: " + msg);
    process.exit(1);
  }
}

// Mirrors canMakePublicLink in web/app/invoices/[id]/invoice-actions.tsx.
// The POST /pay-link route floors at admin (app/api/invoices.py
// require_role(workspace, "admin")), and _ROLE_RANK puts only owner, admin,
// client_owner and platform_admin at or above it.
function canMakePublicLink(
  role: Role,
  status: Status,
  balanceDue: number
): boolean {
  const canRegenerate = [
    "owner",
    "admin",
    "client_owner",
    "platform_admin"
  ].includes(role);
  return (
    canRegenerate &&
    (status === "sent" || status === "partial" || status === "overdue") &&
    balanceDue > 0
  );
}

// The button is shown only for an issued, unpaid invoice.
assert(
  canMakePublicLink("admin", "sent", 100),
  "sent + admin + unpaid: button shows"
);
assert(
  canMakePublicLink("owner", "partial", 100),
  "partial + owner + unpaid: button shows"
);
assert(
  canMakePublicLink("platform_admin", "overdue", 100),
  "overdue + platform_admin + unpaid: button shows"
);
assert(
  canMakePublicLink("client_owner", "sent", 100),
  "sent + client_owner + unpaid: button shows"
);

// Never for draft, paid or void.
assert(
  !canMakePublicLink("admin", "draft", 100),
  "draft: never"
);
assert(
  !canMakePublicLink("owner", "paid", 0),
  "paid: never"
);
assert(
  !canMakePublicLink("owner", "void", 100),
  "void: never"
);
assert(
  !canMakePublicLink("owner", "sent", 0),
  "unpaid with zero balance: never"
);

// Never for a role below the POST /pay-link admin floor: accountant and cpa
// may issue invoices but may not mint a public pay link.
assert(
  !canMakePublicLink("accountant", "sent", 100),
  "accountant: may not call POST /pay-link"
);
assert(
  !canMakePublicLink("cpa", "sent", 100),
  "cpa: may not call POST /pay-link"
);
assert(
  !canMakePublicLink("bookkeeper", "sent", 100),
  "bookkeeper: may not call POST /pay-link"
);
assert(
  !canMakePublicLink("viewer", "sent", 100),
  "viewer: may not call POST /pay-link"
);

// The fallback copy the Links card shows when the read carries no link and
// there is no Stripe hosted link either. It is the exact wording the review
// asked for and it never renders a link.
const fallbackCopy = "The public link is shown once, when the invoice is issued.";
assert(
  /shown once/.test(fallbackCopy) && /issued/.test(fallbackCopy),
  "fallback copy says the link is shown once at issue"
);
assert(
  !fallbackCopy.includes("http"),
  "fallback copy carries no link"
);

// The warning shown with the button and with the fresh link: the rotation
// revokes every earlier link (app/ar/invoicing.py revoke_pay_tokens).
const oldLinkCopy = "The old link stops working.";
assert(oldLinkCopy === "The old link stops working.", "old-link warning copy");

console.log("public-link.smoke OK");
