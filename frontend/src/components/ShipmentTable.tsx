import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronLeft, ChevronRight, MessageCircle, Search, UserRound } from "lucide-react";
import { fetchShipments, getErrorMessage, type ShipmentFilters } from "../lib/api";
import { formatDateTime, humanize, languageName, LANGUAGES } from "../lib/format";
import { useApi } from "../lib/useApi";
import { Badge, Banner, buttonClass, Card, Empty, inputClass, Loading, StatusBadge } from "./ui";

const PAGE_SIZE = 20;
const STATUSES = ["pending", "in_progress", "resolved", "escalated", "opted_out"];

interface ShipmentTableProps {
  brandId?: string;
  /** Reasons to offer in the filter. Without them it is a text box. */
  reasons?: string[];
  /** Change this value to reload the table. */
  version?: number;
  /** Reload this often, in milliseconds. */
  pollMs?: number;
}

export function ShipmentTable({ brandId, reasons, version = 0, pollMs }: ShipmentTableProps) {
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
  const poll = pollMs ? () => pollMs : undefined;
  const { data, error, refresh } = useApi(JSON.stringify(query), () => fetchShipments(query), poll);
  const waiting = useApi(
    `needs-human:${brandId ?? ""}`,
    () => fetchShipments({ brand_id: brandId, needs_human: true, limit: 1 }),
    poll,
  );

  // Reload in place, so the table does not flash.
  const seenVersion = useRef(version);
  useEffect(() => {
    if (seenVersion.current === version) return;
    seenVersion.current = version;
    void refresh();
    void waiting.refresh();
  }, [version, refresh, waiting.refresh]);

  // The last row of a later page can disappear while the table is live.
  useEffect(() => {
    if (data && page > 0 && data.items.length === 0) setPage(0);
  }, [data, page]);

  const set = (field: keyof ShipmentFilters) => (value: string) =>
    setFilters((old) => ({ ...old, [field]: value }));
  const filtered = Object.values(applied).some(Boolean);
  const total = data?.total ?? 0;
  const onlyWaiting = Boolean(filters.needs_human);
  const waitingCount = waiting.data?.total ?? 0;

  return (
    <Card
      title="Shipments"
      subtitle={data ? `${total} found, newest first` : undefined}
      actions={
        <button
          type="button"
          aria-pressed={onlyWaiting}
          title="Escalated cases and human takeovers"
          className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-medium ${
            onlyWaiting
              ? "border-amber-300 bg-amber-100 text-amber-900"
              : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
          }`}
          onClick={() => setFilters((old) => ({ ...old, needs_human: onlyWaiting ? undefined : true }))}
        >
          <UserRound className="h-3.5 w-3.5" />
          Needs human
          {waiting.data && (
            <span
              className={`rounded-full px-1.5 tabular-nums ${
                waitingCount ? "bg-amber-500 text-white" : "bg-slate-100 text-slate-500"
              }`}
            >
              {waitingCount}
            </span>
          )}
        </button>
      }
    >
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
        <div className="mb-4">
          <Banner tone="error">{getErrorMessage(error)}</Banner>
        </div>
      ) : null}
      {!data ? (
        !error && <Loading label="Loading shipments..." />
      ) : !data.database_connected ? (
        <Banner tone="warn">The backend is running, but MongoDB is not connected.</Banner>
      ) : data.items.length === 0 ? (
        <Empty
          title={
            applied.needs_human
              ? "No matching shipment needs a person"
              : filtered
                ? "No shipments match these filters"
                : "No shipments yet"
          }
        >
          {filtered ? "Change or clear a filter." : "Sync NDRs from the TMS, or start a chat with any AWB."}
        </Empty>
      ) : (
        <div className="-mx-5 overflow-x-auto">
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
                    <div className="flex flex-wrap items-center gap-1.5">
                      <StatusBadge status={item.status} />
                      {item.needs_human && <Badge tone="error">Needs human</Badge>}
                    </div>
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
