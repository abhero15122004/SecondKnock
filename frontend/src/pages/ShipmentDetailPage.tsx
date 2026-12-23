import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { ArrowLeft, MessageCircle, Pause, Play, Send } from "lucide-react";
import {
  Badge,
  Banner,
  buttonClass,
  Card,
  Empty,
  inputClass,
  Loading,
  primaryButtonClass,
  StatusBadge,
} from "../components/ui";
import {
  fetchShipmentDetail,
  getErrorMessage,
  isMissingEndpoint,
  isNotFound,
  sendOperatorReply,
  toggleTakeover,
  type ChatMessage,
  type Extracted,
  type ShipmentDetail,
  type TimelineEntry,
  type TmsOperation,
} from "../lib/api";
import { formatDateTime, formatInr, humanize, languageName } from "../lib/format";
import { useApi } from "../lib/useApi";

const PROCESSING_POLL_MS = 2000;
const IDLE_POLL_MS = 5000;

export function ShipmentDetailPage() {
  const { awb = "" } = useParams();
  const { data, error, refresh } = useApi(
    `shipment:${awb}`,
    () => fetchShipmentDetail(awb),
    (detail) => (detail?.turn_status === "processing" ? PROCESSING_POLL_MS : IDLE_POLL_MS),
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Link to="/ops" className="inline-flex items-center gap-1.5 text-sm font-medium text-slate-600 hover:text-slate-900">
          <ArrowLeft className="h-4 w-4" /> All shipments
        </Link>
        <Link to={`/chat/${encodeURIComponent(awb)}`} className={buttonClass}>
          <MessageCircle className="h-4 w-4 text-emerald-600" /> Open customer chat
        </Link>
      </div>

      {error && !(isNotFound(error) && !data) ? <Banner tone="error">{getErrorMessage(error)}</Banner> : null}
      {error && isNotFound(error) && !data ? (
        <Card>
          <Empty title={`No shipment found for ${awb}`}>
            It is added after an NDR sync, or when the customer sends a first message.
          </Empty>
        </Card>
      ) : null}
      {!data && !error && <Loading label="Loading shipment..." />}
      {data && (
        <>
          <Summary detail={data} />
          <div className="grid items-start gap-4 xl:grid-cols-5">
            <div className="xl:col-span-3">
              <Conversation key={awb} awb={awb} detail={data} onChange={refresh} />
            </div>
            <div className="space-y-4 xl:col-span-2">
              <ExtractedCard extracted={data.extracted} />
              <OperationsCard operations={data.tms_operations} />
              <TimelineCard entries={data.timeline} />
            </div>
          </div>
        </>
      )}
    </div>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-xs text-slate-500">{label}</dt>
      <dd className="mt-0.5 break-words text-sm font-medium text-slate-900">{children}</dd>
    </div>
  );
}

function Summary({ detail }: { detail: ShipmentDetail }) {
  const shipment = detail.data;
  const place = [shipment.city, shipment.pincode].filter(Boolean).join(" ");
  const payment = [
    shipment.payment_mode,
    shipment.cod_amount != null ? formatInr(shipment.cod_amount) : null,
  ].filter(Boolean);
  return (
    <Card>
      <div className="mb-4 flex flex-wrap items-center gap-3">
        <h2 className="font-mono text-base font-semibold">{shipment.awb}</h2>
        <StatusBadge status={shipment.status} />
        {shipment.metadata?.provisional && <Badge>Created from chat</Badge>}
      </div>
      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-6">
        <Fact label="Brand">{shipment.brand_name || shipment.brand_id || "—"}</Fact>
        <Fact label="NDR reason">{humanize(shipment.reason_code || shipment.metadata?.reason_code)}</Fact>
        <Fact label="Attempt">{shipment.attempt_no ?? "—"}</Fact>
        <Fact label="Payment">{payment.join(" · ") || "—"}</Fact>
        <Fact label="Location">{place || "—"}</Fact>
        <Fact label="Language">{languageName(shipment.preferred_language)}</Fact>
      </dl>
    </Card>
  );
}

interface ConversationProps {
  awb: string;
  detail: ShipmentDetail;
  onChange: () => Promise<void>;
}

function Conversation({ awb, detail, onChange }: ConversationProps) {
  const [reply, setReply] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const { messages, turn_status: status, turn_error: turnError } = detail;
  const paused = status === "human_takeover";
  const optedOut = status === "opted_out";

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight });
  }, [messages.length]);

  const run = async (action: () => Promise<unknown>): Promise<boolean> => {
    setBusy(true);
    setError(null);
    try {
      await action();
      await onChange();
      return true;
    } catch (caught) {
      setError(
        isMissingEndpoint(caught)
          ? "The backend has no endpoint for this action yet."
          : getErrorMessage(caught),
      );
      return false;
    } finally {
      setBusy(false);
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const content = reply.trim();
    if (content && (await run(() => sendOperatorReply(awb, content)))) setReply("");
  };

  return (
    <Card
      title="Conversation"
      actions={
        <div className="flex items-center gap-2">
          <StatusBadge status={status} />
          {!optedOut && (
            <button
              type="button"
              className={paused ? primaryButtonClass : buttonClass}
              disabled={busy}
              onClick={() => void run(() => toggleTakeover(awb, !paused))}
            >
              {paused ? <Play className="h-4 w-4" /> : <Pause className="h-4 w-4" />}
              {paused ? "Release to agent" : "Take over"}
            </button>
          )}
        </div>
      }
    >
      <div ref={scroller} className="max-h-[32rem] min-h-48 space-y-3 overflow-y-auto rounded-lg bg-slate-50 p-4">
        {messages.length === 0 ? (
          <Empty title="No messages yet" />
        ) : (
          messages.map((message) => <TranscriptMessage key={message.message_id} message={message} />)
        )}
        {status === "processing" && <p className="text-xs text-slate-500">The agent is replying...</p>}
      </div>

      <div className="mt-4 space-y-3">
        {error && <Banner tone="error">{error}</Banner>}
        {turnError && <Banner tone="error">The agent could not answer the last message ({turnError}).</Banner>}
        {optedOut ? (
          <Banner tone="error">The customer sent STOP. No more messages can be sent.</Banner>
        ) : (
          <form onSubmit={(event) => void submit(event)} className="flex items-end gap-2">
            <textarea
              rows={2}
              className={`${inputClass} resize-none`}
              aria-label="Reply to customer"
              placeholder={paused ? "Reply to the customer" : "Take over to write a reply"}
              maxLength={4000}
              disabled={!paused}
              value={reply}
              onChange={(event) => setReply(event.target.value)}
            />
            <button type="submit" className={primaryButtonClass} disabled={!paused || busy || !reply.trim()}>
              <Send className="h-4 w-4" /> Send
            </button>
          </form>
        )}
      </div>
    </Card>
  );
}

const SENDERS: Record<ChatMessage["role"], { name: string; style: string }> = {
  customer: { name: "Customer", style: "bg-white border-slate-200" },
  agent: { name: "Agent", style: "bg-indigo-50 border-indigo-100" },
  human_operator: { name: "Operator", style: "bg-amber-50 border-amber-200" },
};

function TranscriptMessage({ message }: { message: ChatMessage }) {
  const sender = SENDERS[message.role];
  return (
    <div className={`flex ${message.role === "customer" ? "justify-start" : "justify-end"}`}>
      <div className={`max-w-[85%] rounded-lg border px-3 py-2 ${sender.style}`}>
        <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-slate-500">
          <span className="font-semibold text-slate-700">{sender.name}</span>
          <span>{formatDateTime(message.timestamp)}</span>
          {message.language && <span>{languageName(message.language)}</span>}
        </div>
        <p className="mt-1 whitespace-pre-wrap break-words text-sm text-slate-900">{message.content}</p>
      </div>
    </div>
  );
}

function ExtractedCard({ extracted }: { extracted: Extracted }) {
  const entities = Object.entries(extracted.entities ?? {}).filter(([, value]) => value !== null && value !== "");
  const { intent, outcome } = extracted;
  return (
    <Card title="Extracted details">
      {!intent && !outcome && entities.length === 0 ? (
        <p className="text-sm text-slate-500">Nothing extracted yet.</p>
      ) : (
        <dl className="grid grid-cols-2 gap-4">
          <Fact label="Intent">{humanize(intent)}</Fact>
          <Fact label="Outcome">
            {outcome ? (
              <span className="flex flex-wrap items-center gap-2">
                {humanize(outcome.action)}
                <Badge tone={outcome.success ? "ok" : "warn"}>{outcome.success ? "Done" : "Not confirmed"}</Badge>
              </span>
            ) : (
              "—"
            )}
          </Fact>
          {entities.map(([name, value]) => (
            <Fact key={name} label={humanize(name)}>
              {name === "slot" ? humanize(String(value)) : String(value)}
            </Fact>
          ))}
        </dl>
      )}
    </Card>
  );
}

function OperationsCard({ operations }: { operations: TmsOperation[] }) {
  return (
    <Card title="TMS operations">
      {operations.length === 0 ? (
        <p className="text-sm text-slate-500">No changes sent to the TMS.</p>
      ) : (
        <ul className="divide-y divide-slate-100">
          {operations.map((operation, index) => (
            <li key={operation.idempotency_key ?? index} className="py-2.5 first:pt-0 last:pb-0">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-medium text-slate-900">{humanize(operation.operation_type)}</span>
                <span className="flex gap-1.5">
                  {operation.reconciled && <Badge tone="info">Reconciled</Badge>}
                  <StatusBadge status={operation.status} />
                </span>
              </div>
              <div className="mt-1 text-xs text-slate-500">
                {formatDateTime(operation.updated_at ?? operation.created_at)}
                {(operation.attempt_count ?? 0) > 1 && ` · ${operation.attempt_count} attempts`}
                {operation.last_error && ` · ${humanize(operation.last_error)}`}
              </div>
              {operation.status === "UNKNOWN" && (
                <p className="mt-1 text-xs text-amber-800">
                  The TMS did not confirm this. Check the shipment there before promising it to the customer.
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function TimelineCard({ entries }: { entries: TimelineEntry[] }) {
  return (
    <Card title="Timeline">
      {entries.length === 0 ? (
        <p className="text-sm text-slate-500">No events yet.</p>
      ) : (
        <ol className="space-y-4 border-l border-slate-200 pl-4">
          {entries.map((entry, index) => {
            const details = Object.entries(entry.metadata ?? {})
              .filter(([, value]) => value !== null && value !== "" && typeof value !== "object")
              .map(([name, value]) => `${humanize(name)}: ${typeof value === "string" ? humanize(value) : String(value)}`);
            return (
              <li key={entry.id ?? index} className="relative">
                <span className="absolute -left-[21px] top-1.5 h-2.5 w-2.5 rounded-full border-2 border-white bg-indigo-500" />
                <div className="flex flex-wrap items-baseline justify-between gap-x-2">
                  <span className="text-sm font-medium text-slate-900">{humanize(entry.stage)}</span>
                  <span className="text-xs text-slate-500">{formatDateTime(entry.created_at)}</span>
                </div>
                {details.length > 0 && <p className="mt-0.5 text-xs text-slate-500">{details.join(" · ")}</p>}
              </li>
            );
          })}
        </ol>
      )}
    </Card>
  );
}
