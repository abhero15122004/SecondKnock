import { Link, useNavigate } from "react-router-dom";
import { AwbPicker } from "../components/AwbPicker";
import { Banner, Card, Empty, Loading, StatusBadge } from "../components/ui";
import { fetchShipments, getErrorMessage } from "../lib/api";
import { formatDateTime, languageName } from "../lib/format";
import { useApi } from "../lib/useApi";

const RECENT_LIMIT = 100;

export function ConversationsPage() {
  const navigate = useNavigate();
  const { data, error } = useApi(
    "conversations",
    () => fetchShipments({ limit: RECENT_LIMIT }),
    () => 10000,
  );
  const chats = (data?.items ?? [])
    .filter((item) => item.conversation)
    .sort((a, b) => (b.conversation?.updated_at ?? "").localeCompare(a.conversation?.updated_at ?? ""));

  return (
    <div className="space-y-6">
      <Card title="Open a customer chat" subtitle="Any AWB works, including one that is not in the system yet">
        <div className="max-w-md">
          <AwbPicker onPick={(awb) => navigate(`/chat/${encodeURIComponent(awb)}`)} />
        </div>
      </Card>

      <Card title="Conversations" subtitle={`From the ${RECENT_LIMIT} newest shipments`}>
        {error ? <Banner tone="error">{getErrorMessage(error)}</Banner> : null}
        {!data && !error && <Loading label="Loading conversations..." />}
        {data && chats.length === 0 && (
          <Empty title="No conversations yet">Open a chat above and send the first message.</Empty>
        )}
        <ul className="divide-y divide-slate-100">
          {chats.map((item) => (
            <li key={item.awb}>
              <Link
                to={`/ops/${encodeURIComponent(item.awb)}`}
                className="-mx-2 flex flex-wrap items-center justify-between gap-2 rounded-lg px-2 py-3 hover:bg-slate-50"
              >
                <div>
                  <div className="font-mono text-xs font-medium text-indigo-600">{item.awb}</div>
                  <div className="mt-0.5 text-xs text-slate-500">
                    {languageName(item.conversation?.language)} · {formatDateTime(item.conversation?.updated_at)}
                  </div>
                </div>
                <div className="flex gap-2">
                  <StatusBadge status={item.conversation?.status} />
                  {item.conversation?.turn_status === "human_takeover" && <StatusBadge status="human_takeover" />}
                </div>
              </Link>
            </li>
          ))}
        </ul>
      </Card>
    </div>
  );
}
