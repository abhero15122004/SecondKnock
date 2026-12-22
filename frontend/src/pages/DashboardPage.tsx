import { useEffect, useState } from "react";
import { Activity, Database, Plug, RefreshCw, ShieldAlert } from "lucide-react";
import { API_BASE_URL, fetchHealth, type HealthResponse } from "../lib/api";

export function DashboardPage() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const loadHealth = async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchHealth();
      setHealth(data);
    } catch {
      setHealth(null);
      setError(`Unable to reach backend health endpoint at ${API_BASE_URL}/health.`);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadHealth();
  }, []);

  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-xs">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h2 className="text-base font-semibold text-slate-900">
              Platform Foundation Ready
            </h2>
            <p className="mt-1 max-w-2xl text-sm text-slate-600">
              This console is currently running in initial setup mode. No mock
              shipments, business metrics, or simulated conversations are shown.
              Live backend health status is displayed below.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadHealth()}
            disabled={loading}
            className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
            Check Health
          </button>
        </div>

        {error && (
          <div className="mt-4 flex items-start gap-2.5 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-sm text-rose-800">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <StatusCard
          icon={<Activity className="h-5 w-5 text-indigo-600" />}
          title="Backend API"
          status={
            loading
              ? "Checking..."
              : health?.application.status === "ok"
                ? "Online"
                : "Offline"
          }
          tone={
            loading
              ? "neutral"
              : health?.application.status === "ok"
                ? "ok"
                : "error"
          }
          detail={
            health
              ? `${health.application.name} (${health.application.environment})`
              : API_BASE_URL
          }
        />

        <StatusCard
          icon={<Database className="h-5 w-5 text-indigo-600" />}
          title="MongoDB"
          status={
            loading
              ? "Checking..."
              : health?.database.connected
                ? "Connected"
                : health
                  ? "Disconnected"
                  : "Unknown"
          }
          tone={
            loading
              ? "neutral"
              : health?.database.connected
                ? "ok"
                : health
                  ? "warn"
                  : "neutral"
          }
          detail={
            health?.database.database
              ? `Database: ${health.database.database}`
              : "Awaiting backend response"
          }
        />

        <StatusCard
          icon={<Plug className="h-5 w-5 text-indigo-600" />}
          title="Dellivery TMS"
          status="Not Implemented"
          tone="neutral"
          detail={
            health?.integrations.tms_configured
              ? "Base URL configured; endpoints pending contract review."
              : "Pending sandbox API docs inspection and TMS_BASE_URL."
          }
        />
      </div>

      <div className="rounded-xl border border-dashed border-slate-300 bg-white p-8 text-center">
        <h3 className="text-sm font-semibold text-slate-900">
          Analytics &amp; KPI Charts Pending
        </h3>
        <p className="mx-auto mt-1 max-w-md text-sm text-slate-500">
          Recharts is installed and ready. Resolution rates, RTO trends, and
          cost-per-rescue charts will be wired once real data pipelines are
          built.
        </p>
      </div>
    </div>
  );
}

interface StatusCardProps {
  icon: React.ReactNode;
  title: string;
  status: string;
  tone: "ok" | "warn" | "error" | "neutral";
  detail: string;
}

const TONE_CLASSES: Record<StatusCardProps["tone"], string> = {
  ok: "bg-emerald-50 text-emerald-700 border-emerald-200",
  warn: "bg-amber-50 text-amber-800 border-amber-200",
  error: "bg-rose-50 text-rose-700 border-rose-200",
  neutral: "bg-slate-100 text-slate-700 border-slate-200",
};

function StatusCard({ icon, title, status, tone, detail }: StatusCardProps) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-xs">
      <div className="flex items-center justify-between">
        <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-indigo-50">
          {icon}
        </div>
        <span
          className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${TONE_CLASSES[tone]}`}
        >
          {status}
        </span>
      </div>
      <h3 className="mt-4 text-sm font-semibold text-slate-900">{title}</h3>
      <p className="mt-1 text-xs text-slate-500 break-words">{detail}</p>
    </div>
  );
}
