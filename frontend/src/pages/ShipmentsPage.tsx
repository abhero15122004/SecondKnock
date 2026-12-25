import { ShipmentTable } from "../components/ShipmentTable";
import { fetchMetrics, reasonCodes } from "../lib/api";
import { useApi } from "../lib/useApi";

export function ShipmentsPage() {
  const metrics = useApi("metrics:", () => fetchMetrics());
  return <ShipmentTable reasons={reasonCodes(metrics.data)} />;
}
