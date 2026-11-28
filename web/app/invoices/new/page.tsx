import { getActiveContext } from "@/lib/active-context";
import { AppShell } from "@/components/app-shell";
import { PageShell, SectionHeader } from "@/components/primitives";
import { InvoiceCreateForm } from "./invoice-create-form";

export default async function NewInvoicePage() {
  const ctx = await getActiveContext();
  if (!ctx.activeWorkspace) {
    return (
      <AppShell>
        <PageShell>
          <p className="text-sm text-ink-tertiary">Sign in to create invoices.</p>
        </PageShell>
      </AppShell>
    );
  }

  // Accountant floor — mirrors app.tenancy._ROLE_RANK (accountant and above).
  // Matches the require_role(workspace, "accountant") floor the backend
  // enforces on POST /api/workspaces/{wid}/invoices (create).
  const canCreate = ["owner", "admin", "accountant", "cpa", "client_owner", "platform_admin"].includes(
    ctx.activeWorkspace.role
  );

  const initialEntity =
    (ctx.activeEntity && !ctx.isConsolidated ? ctx.activeEntity.id : null) ??
    ctx.entities[0]?.id ??
    "";

  return (
    <AppShell>
      <PageShell>
        <SectionHeader
          title="New invoice"
          subtitle="Creates an AR invoice and posts DR Accounts Receivable / CR Revenue (+ Sales Tax Payable when taxed) to the hash-chained ledger."
        />
        {!canCreate ? (
          <p className="text-sm text-ink-tertiary">
            Creating invoices needs an accountant or above.
          </p>
        ) : (
        <InvoiceCreateForm
          workspaceId={ctx.activeWorkspace.id}
          entities={ctx.entities.map((e) => ({
            id: e.id,
            display_name: e.display_name
          }))}
          initialEntityId={initialEntity}
        />
        )}
      </PageShell>
    </AppShell>
  );
}
