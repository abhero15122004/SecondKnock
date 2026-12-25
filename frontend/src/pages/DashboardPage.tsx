import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import {
  CheckCircle2,
  Clock,
  Download,
  HandCoins,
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
import { fetchMetrics, getErrorMessage, reasonCodes, syncNdrEvents, type SyncResult } from "../lib/api";
import { formatClock, formatInr, formatMinutes } from "../lib/format";
import { useApi } from "../lib/useApi";

const REFRESH_MS = 10_000;

export function DashboardPage() {
  const [brandInput, setBrandInput] = useState("");
  const [brandId, setBrandId] = useState("");
  const [version, setVersion] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [syncResult, setSyncResult] = useState<SyncResult | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const metrics = useApi(`metrics:${brandId}`, () => fetchMetrics(brandId), () => REFRESH_MS);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  useEffect(() => {
    if (metrics.data) setUpdatedAt(new Date());
  }, [metrics.data]);

  /** Reload the numbers and the table now. */
  const refreshAll = () => {
    void metrics.refresh();
    setVersion((old) => old + 1);
  };

  const applyBrand = (event: FormEvent) => {
    event.preventDefault();
    setBrandId(brandInput.trim());
    setSyncResult(null);
  };

  const sync = async () => {
    setSyncing(true);
    setSyncResult(null);
    setSyncError(null);
    try {
      setSyncResult(await syncNdrEvents());
    } catch (error) {
      setSyncError(getErrorMessage(error));
    } finally {
      setSyncing(false);
      refreshAll(); // pages saved before a failure should show too
    }
  };

  const data = metrics.data;
  const share = (count: number) => (data?.total_ndrs ? `${Math.round((100 * count) / data.total_ndrs)}%` : "0%");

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
        <div className="flex flex-wrap items-center gap-3">
          <LiveStatus failed={Boolean(metrics.error)} updatedAt={updatedAt} />
          <button
            type="button"
            className={buttonClass}
            aria-label="Refresh now"
            title="Refresh now"
            onClick={refreshAll}
          >
            <RefreshCw className="h-4 w-4" />
          </button>
          <button type="button" className={primaryButtonClass} disabled={syncing} onClick={() => void sync()}>
            <Download className={`h-4 w-4 ${syncing ? "animate-pulse" : ""}`} />
            {syncing ? "Syncing all NDRs..." : "Sync TMS NDRs"}
          </button>
        </div>
      </div>

      {syncing && (
        <Banner tone="info">
          Syncing all NDRs from the TMS. The first sync takes about a minute, later ones a few seconds. The numbers
          below are complete when this message is gone.
        </Banner>
      )}
      {syncError && <Banner tone="error">{syncError}</Banner>}
      {syncResult && !syncError && (
        <Banner tone={syncResult.missing ? "warn" : "ok"}>
          {syncResult.tms_open == null
            ? `${syncResult.fetched} NDRs read`
            : syncResult.missing
              ? `${syncResult.missing} of ${syncResult.tms_open} open NDRs are still missing, please sync again`
              : `All ${syncResult.tms_open + (syncResult.tms_closed ?? 0)} TMS NDRs are loaded (${syncResult.tms_open} open, ${syncResult.tms_closed} closed)`}
          : {syncResult.created} new
          {syncResult.invalid > 0 && `, ${syncResult.invalid} without an AWB`}
          {syncResult.out_of_scope > 0 && `, ${syncResult.out_of_scope} from other brands`}.
        </Banner>
      )}

      {metrics.error ? <Banner tone="error">{getErrorMessage(metrics.error)}</Banner> : null}
      {!data && !metrics.error && <Loading label="Loading metrics..." />}
      {data && (
        <>
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <Kpi icon={<PackageX />} label="NDR volume" value={data.total_ndrs} detail="Shipments with a failed delivery" />
            <Kpi icon={<PhoneCall />} label="Contact rate" value={share(data.contacted_count)} detail={`${data.contacted_count} contacted`} />
            <Kpi
              icon={<CheckCircle2 />}
              label="Resolution rate"
              value={share(data.resolved_count)}
              detail={`${data.resolved_count} resolved`}
            />
            <Kpi
              icon={<Clock />}
              label="Median time to resolve"
              value={formatMinutes(data.median_resolution_minutes)}
              detail={
                data.avg_resolution_minutes === null
                  ? "Nothing resolved yet"
                  : `Average ${formatMinutes(data.avg_resolution_minutes)}`
              }
            />
            <Kpi icon={<LifeBuoy />} label="Rescued" value={`${data.rescued_pct}%`} detail={`${data.rescued_count} confirmed by the TMS, returns excluded`} />
            <Kpi icon={<UserRound />} label="Escalations" value={data.escalations} detail="Handed to a person" />
            <Kpi icon={<IndianRupee />} label="Estimated cost" value={formatInr(data.estimated_cost_inr)} detail="From assumed unit rates" />
            <Kpi
              icon={<HandCoins />}
              label="Cost / rescue"
              value={formatInr(data.cost_per_rescue_inr)}
              detail={data.rescued_count ? "Estimated cost ÷ rescued" : "No rescues yet"}
            />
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
        pollMs={REFRESH_MS}
        reasons={reasonCodes(data)}
      />
    </div>
  );
}

function LiveStatus({ failed, updatedAt }: { failed: boolean; updatedAt: Date | null }) {
  return (
    <span
      className="inline-flex items-center gap-2 text-xs text-slate-500"
      title={`Refreshes every ${REFRESH_MS / 1000} seconds`}
    >
      <span
        className={`h-2 w-2 rounded-full ${failed ? "bg-amber-500" : "bg-emerald-500 motion-safe:animate-pulse"}`}
      />
      <span className={`font-medium ${failed ? "text-amber-700" : "text-emerald-700"}`}>
        {failed ? "Reconnecting" : "Live"}
      </span>
      {updatedAt && <span className="tabular-nums">Updated {formatClock(updatedAt)}</span>}
    </span>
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
