import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronLeft, ChevronRight, MessageCircle, Search } from "lucide-react";
import { fetchShipments, getErrorMessage, type ShipmentFilters } from "../lib/api";
import { formatDateTime, humanize, languageName, LANGUAGES } from "../lib/format";
import { useApi } from "../lib/useApi";
import { Banner, buttonClass, Card, Empty, inputClass, Loading, StatusBadge } from "./ui";

const PAGE_SIZE = 20;
const STATUSES = ["pending", "in_progress", "resolved", "escalated", "opted_out"];

interface ShipmentTableProps {
  brandId?: string;
  /** Reasons to offer in the filter. Without them it is a text box. */
  reasons?: string[];
  /** Change this value to reload the table. */
  version?: number;
}

export function ShipmentTable({ brandId, reasons, version = 0 }: ShipmentTableProps) {
  const [filters, setFilters] = useState<ShipmentFilters>({});
  const [applied, setApplied] = useState<ShipmentFilters>({});
  const [page, setPage] = useState(0);

  // Wait for a pause in typing before searching.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setApplied(filters);
      setPage(0);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [filters]);
  useEffect(() => setPage(0), [brandId]);

  const query = { ...applied, brand_id: brandId, limit: PAGE_SIZE, skip: page * PAGE_SIZE };
  const { data, error, loading } = useApi(JSON.stringify([query, version]), () => fetchShipments(query));

  const set = (field: keyof ShipmentFilters) => (value: string) =>
    setFilters((old) => ({ ...old, [field]: value }));
  const filtered = Object.values(applied).some(Boolean);
  const total = data?.total ?? 0;

  return (
    <Card title="Shipments" subtitle={data ? `${total} found, newest first` : undefined}>
      <div className="mb-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-6">
        <label className="relative sm:col-span-2 lg:col-span-1">
          <span className="sr-only">Search AWB</span>
          <Search className="pointer-events-none absolute left-2.5 top-2 h-4 w-4 text-slate-400" />
          <input
            className={`${inputClass} pl-8`}
            placeholder="Search AWB"
            value={filters.awb ?? ""}
            onChange={(event) => set("awb")(event.target.value)}
          />
        </label>
        {reasons?.length ? (
          <Select
            label="All reasons"
            value={filters.ndr_reason}
            onChange={set("ndr_reason")}
            options={reasons.map((reason) => [reason, humanize(reason)])}
          />
        ) : (
          <input
            className={inputClass}
            aria-label="NDR reason code"
            placeholder="Reason code"
            value={filters.ndr_reason ?? ""}
            onChange={(event) => set("ndr_reason")(event.target.value)}
          />
        )}
        <Select
          label="All languages"
          value={filters.language}
          onChange={set("language")}
          options={LANGUAGES.map(({ value }) => [value, languageName(value)])}
        />
        <Select
          label="All statuses"
          value={filters.status}
          onChange={set("status")}
          options={STATUSES.map((status) => [status, humanize(status)])}
        />
        <input
          type="date"
          aria-label="From date"
          title="From date"
          className={inputClass}
          max={filters.date_to || undefined}
          value={filters.date_from ?? ""}
          onChange={(event) => set("date_from")(event.target.value)}
        />
        <input
          type="date"
          aria-label="To date"
          title="To date"
          className={inputClass}
          min={filters.date_from || undefined}
          value={filters.date_to ?? ""}
          onChange={(event) => set("date_to")(event.target.value)}
        />
      </div>

      {error ? (
        <Banner tone="error">{getErrorMessage(error)}</Banner>
      ) : !data ? (
        <Loading label="Loading shipments..." />
      ) : !data.database_connected ? (
        <Banner tone="warn">The backend is running, but MongoDB is not connected.</Banner>
      ) : data.items.length === 0 ? (
        <Empty title={filtered ? "No shipments match these filters" : "No shipments yet"}>
          {filtered ? "Change or clear a filter." : "Sync NDRs from the TMS, or start a chat with any AWB."}
        </Empty>
      ) : (
        <div className={`-mx-5 overflow-x-auto ${loading ? "opacity-60" : ""}`}>
          <table className="w-full min-w-[820px] text-left text-sm">
            <thead className="border-y border-slate-200 bg-slate-50 text-xs text-slate-500">
              <tr>
                {["AWB", "Brand", "NDR reason", "Language", "Status", "Chat", "Added", ""].map((heading) => (
                  <th key={heading} scope="col" className="px-5 py-2.5 font-medium">
                    {heading}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {data.items.map((item) => (
                <tr key={item.awb} className="hover:bg-slate-50">
                  <td className="px-5 py-3">
                    <Link
                      to={`/ops/${encodeURIComponent(item.awb)}`}
                      className="font-mono text-xs font-medium text-indigo-600 hover:underline"
                    >
                      {item.awb}
                    </Link>
                  </td>
                  <td className="px-5 py-3 text-slate-700">{item.brand_name || item.brand_id || "—"}</td>
                  <td className="px-5 py-3 text-slate-700">
                    {humanize(item.reason_code || item.metadata?.reason_code)}
                  </td>
                  <td className="px-5 py-3 text-slate-700">{languageName(item.preferred_language)}</td>
                  <td className="px-5 py-3">
                    <StatusBadge status={item.status} />
                  </td>
                  <td className="px-5 py-3">
                    {item.conversation ? (
                      <StatusBadge status={item.conversation.turn_status} />
                    ) : (
                      <span className="text-xs text-slate-400">Not started</span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-5 py-3 text-slate-500">
                    {formatDateTime(item.created_at)}
                  </td>
                  <td className="px-5 py-3">
                    <Link
                      to={`/chat/${encodeURIComponent(item.awb)}`}
                      className="inline-flex items-center gap-1 text-xs font-medium text-emerald-700 hover:underline"
                    >
                      <MessageCircle className="h-3.5 w-3.5" />
                      Open chat
                    </Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {total > PAGE_SIZE && (
        <div className="mt-4 flex items-center justify-between text-sm text-slate-500">
          <span>
            {page * PAGE_SIZE + 1}–{Math.min(total, (page + 1) * PAGE_SIZE)} of {total}
          </span>
          <div className="flex gap-2">
            <button type="button" className={buttonClass} disabled={page === 0} onClick={() => setPage(page - 1)}>
              <ChevronLeft className="h-4 w-4" /> Previous
            </button>
            <button
              type="button"
              className={buttonClass}
              disabled={(page + 1) * PAGE_SIZE >= total}
              onClick={() => setPage(page + 1)}
            >
              Next <ChevronRight className="h-4 w-4" />
            </button>
          </div>
        </div>
      )}
    </Card>
  );
}

interface SelectProps {
  label: string;
  value: string | undefined;
  onChange: (value: string) => void;
  options: [string, string][];
}

function Select({ label, value, onChange, options }: SelectProps) {
  return (
    <select
      aria-label={label}
      className={inputClass}
      value={value ?? ""}
      onChange={(event) => onChange(event.target.value)}
    >
      <option value="">{label}</option>
      {options.map(([option, text]) => (
        <option key={option} value={option}>
          {text}
        </option>
      ))}
    </select>
  );
}
