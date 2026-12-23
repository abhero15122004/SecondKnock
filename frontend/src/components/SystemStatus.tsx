import type { ReactNode } from "react";
import { Activity, Database, Plug, RefreshCw } from "lucide-react";
import { API_BASE_URL, fetchHealth } from "../lib/api";
import { useApi } from "../lib/useApi";
import { Badge, buttonClass, Card, type Tone } from "./ui";

/** Live backend, database and TMS status. */
export function SystemStatus() {
  const { data: health, error, loading, refresh } = useApi("health", fetchHealth);
  const online = health?.application.status === "ok" && !error;
  const checking = loading && !health;
  const connected = Boolean(health?.database.connected);
  const configured = Boolean(health?.integrations.tms_configured);

  return (
    <Card
      title="System status"
      subtitle={error ? `Cannot reach ${API_BASE_URL}/health` : API_BASE_URL}
      actions={
        <button type="button" className={buttonClass} disabled={loading} onClick={() => void refresh()}>
          <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
          Check again
        </button>
      }
    >
      <div className="grid gap-3 sm:grid-cols-3">
        <Item
          icon={<Activity className="h-4 w-4 text-indigo-600" />}
          name="Backend API"
          status={checking ? "Checking..." : online ? "Online" : "Offline"}
          tone={checking ? "neutral" : online ? "ok" : "error"}
        />
        <Item
          icon={<Database className="h-4 w-4 text-indigo-600" />}
          name="MongoDB"
          status={!health || error ? "Unknown" : connected ? "Connected" : "Disconnected"}
          tone={!health || error ? "neutral" : connected ? "ok" : "error"}
        />
        <Item
          icon={<Plug className="h-4 w-4 text-indigo-600" />}
          name="Dellivery TMS"
          status={!health || error ? "Unknown" : configured ? "Configured" : "Not configured"}
          tone={!health || error ? "neutral" : configured ? "ok" : "warn"}
        />
      </div>
    </Card>
  );
}

function Item({ icon, name, status, tone }: { icon: ReactNode; name: string; status: string; tone: Tone }) {
  return (
    <div className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 px-3 py-2.5">
      <span className="flex items-center gap-2 text-sm font-medium text-slate-700">
        {icon}
        {name}
      </span>
      <Badge tone={tone}>{status}</Badge>
    </div>
  );
}
