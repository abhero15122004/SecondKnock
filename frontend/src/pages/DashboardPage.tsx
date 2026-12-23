import { useState, type FormEvent, type ReactNode } from "react";
import {
  CheckCircle2,
  IndianRupee,
  LifeBuoy,
  PackageX,
  PhoneCall,
  RefreshCw,
  UserRound,
} from "lucide-react";
import { CountBarChart, LanguagePieChart } from "../components/MetricCharts";
import { ShipmentTable } from "../components/ShipmentTable";
import { Banner, buttonClass, Card, inputClass, Loading, primaryButtonClass } from "../components/ui";
import { fetchMetrics, getErrorMessage, syncNdrEvents, type SyncResult } from "../lib/api";
import { formatInr } from "../lib/format";
import { useApi } from "../lib/useApi";

export function DashboardPage() {
  const [brandInput, setBrandInput] = useState("");
  const [brandId, setBrandId] = useState("");
  const [version, setVersion] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [syncResult, setSyncResult] = useState<SyncResult | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const metrics = useApi(`metrics:${brandId}:${version}`, () => fetchMetrics(brandId));

  const applyBrand = (event: FormEvent) => {
    event.preventDefault();
    setBrandId(brandInput.trim());
    setSyncResult(null);
  };

  const sync = async (page = 1) => {
    setSyncing(true);
    setSyncError(null);
    try {
      setSyncResult(await syncNdrEvents(page, brandId));
    } catch (error) {
      setSyncError(getErrorMessage(error));
    } finally {
      setSyncing(false);
      setVersion((old) => old + 1); // pages saved before a failure should show too
    }
  };

  const data = metrics.data;
  const share = (count: number) => (data?.total_ndrs ? `${Math.round((100 * count) / data.total_ndrs)}%` : "0%");
  const nextPage = syncResult?.next_page;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <form onSubmit={applyBrand} className="flex items-center gap-2">
          <input
            className={`${inputClass} w-44`}
            aria-label="Brand ID"
            placeholder="All brands (brand ID)"
            value={brandInput}
            onChange={(event) => setBrandInput(event.target.value)}
          />
          <button type="submit" className={buttonClass}>
            Apply
          </button>
        </form>
        <button type="button" className={primaryButtonClass} disabled={syncing} onClick={() => void sync()}>
          <RefreshCw className={`h-4 w-4 ${syncing ? "animate-spin" : ""}`} />
          {syncing ? "Syncing..." : "Sync TMS NDRs"}
        </button>
      </div>

      {syncError && <Banner tone="error">{syncError}</Banner>}
      {syncResult && !syncError && (
        <Banner tone="ok">
          {syncResult.fetched} events read: {syncResult.created} new, {syncResult.updated} already known
          {syncResult.invalid > 0 && `, ${syncResult.invalid} without an AWB`}
          {syncResult.out_of_scope > 0 && `, ${syncResult.out_of_scope} from other brands`}.
          {nextPage && (
            <button
              type="button"
              className="ml-2 font-semibold underline disabled:opacity-50"
              disabled={syncing}
              onClick={() => void sync(nextPage)}
            >
              Load more from page {nextPage}
            </button>
          )}
        </Banner>
      )}

      {metrics.error ? <Banner tone="error">{getErrorMessage(metrics.error)}</Banner> : null}
      {!data && !metrics.error && <Loading label="Loading metrics..." />}
      {data && (
        <>
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-3 2xl:grid-cols-6">
            <Kpi icon={<PackageX />} label="NDR volume" value={data.total_ndrs} detail="Shipments with a failed delivery" />
            <Kpi icon={<PhoneCall />} label="Contact rate" value={share(data.contacted_count)} detail={`${data.contacted_count} contacted`} />
            <Kpi
              icon={<CheckCircle2 />}
              label="Resolution rate"
              value={share(data.resolved_count)}
              detail={
                data.avg_resolution_minutes === null
                  ? `${data.resolved_count} resolved`
                  : `${data.resolved_count} resolved, ${Math.round(data.avg_resolution_minutes)} min average`
              }
            />
            <Kpi icon={<LifeBuoy />} label="Rescued" value={`${data.rescued_pct}%`} detail={`${data.rescued_count} confirmed by the TMS, returns excluded`} />
            <Kpi icon={<UserRound />} label="Escalations" value={data.escalations} detail="Handed to a person" />
            <Kpi icon={<IndianRupee />} label="Estimated cost" value={formatInr(data.estimated_cost_inr)} detail="From assumed unit rates" />
          </div>

          <div className="grid gap-4 lg:grid-cols-2 xl:grid-cols-3">
            <Card title="NDR reasons" subtitle="Shipments per reason">
              <CountBarChart items={data.ndr_reasons} empty="No NDRs yet" />
            </Card>
            <Card title="Outcomes" subtitle="Shipments per latest outcome">
              <CountBarChart items={data.outcomes} empty="No outcomes yet" />
            </Card>
            <Card title="Languages" subtitle="Shipments per customer language">
              <LanguagePieChart items={data.languages} />
            </Card>
          </div>
        </>
      )}

      <ShipmentTable
        brandId={brandId}
        version={version}
        reasons={data?.ndr_reasons.map((reason) => reason.name).filter((name) => name !== "unknown")}
      />
    </div>
  );
}

interface KpiProps {
  icon: ReactNode;
  label: string;
  value: string | number;
  detail: string;
}

function Kpi({ icon, label, value, detail }: KpiProps) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-xs">
      <div className="flex items-center gap-2 text-xs font-medium text-slate-500 [&>svg]:h-4 [&>svg]:w-4 [&>svg]:text-indigo-600">
        {icon}
        {label}
      </div>
      <div className="mt-2 text-2xl font-semibold tracking-tight text-slate-900">{value}</div>
      <div className="mt-1 text-xs text-slate-500">{detail}</div>
    </div>
  );
}
