import { Package } from "lucide-react";

export function ShipmentsPage() {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-8 shadow-xs">
      <div className="mx-auto max-w-lg text-center">
        <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-xl bg-slate-100 text-slate-500">
          <Package className="h-6 w-6" />
        </div>
        <h2 className="mt-4 text-base font-semibold text-slate-900">
          Shipments Module Not Implemented Yet
        </h2>
        <p className="mt-2 text-sm text-slate-600">
          Live NDR shipment listings and AWB lookup are intentionally deferred
          until the Dellivery TMS sandbox API contract is verified and the
          backend repository layer is built.
        </p>
        <div className="mt-5 inline-flex items-center gap-2 rounded-lg bg-slate-50 px-3 py-1.5 font-mono text-xs text-slate-600 border border-slate-200">
          GET /api/shipments &middot; placeholder
        </div>
      </div>
    </div>
  );
}
