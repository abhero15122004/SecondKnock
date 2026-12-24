import { Fragment, useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { MessageCircle, Send, Truck } from "lucide-react";
import { AwbPicker } from "../components/AwbPicker";
import { Banner, Card, Empty, inputClass } from "../components/ui";
import {
  AWB_PATTERN,
  fetchChatHistory,
  getErrorMessage,
  sendChatMessage,
  startChatOutreach,
  type ChatMessage,
  type Language,
  type TurnStatus,
} from "../lib/api";
import { formatDay, formatTime, LANGUAGES } from "../lib/format";
import { useApi } from "../lib/useApi";

const PROCESSING_POLL_MS = 1500;
const IDLE_POLL_MS = 6000; // still picks up replies written by a person

const SUGGESTIONS: Record<Language, string[]> = {
  en: ["Deliver tomorrow evening", "My address is wrong", "I want to pay online"],
  hi: ["कल शाम को डिलीवर करें", "मेरा पता गलत है", "मुझे ऑनलाइन पेमेंट करना है"],
  hinglish: ["Kal shaam ko bhej dena", "Mera address galat hai", "Online payment karna hai"],
  ta: ["நாளை மாலை டெலிவரி செய்யுங்கள்", "என் முகவரி தவறு", "ஆன்லைனில் பணம் செலுத்த வேண்டும்"],
};

function isLanguage(value: string | null): value is Language {
  return value !== null && value in SUGGESTIONS;
}

const STATUS_TEXT: Record<TurnStatus, string> = {
  processing: "typing...",
  idle: "online",
  human_takeover: "a team member is helping you",
  opted_out: "messages stopped",
};

/** The customer's own view, opened from a link such as /chat/AWB123?token=... */
export function ChatPage() {
  const { awb } = useParams();
  const [params] = useSearchParams();
  const token = params.get("token") ?? undefined;

  useEffect(() => {
    const previous = document.title;
    document.title = "Delivery support";
    return () => {
      document.title = previous;
    };
  }, []);

  return (
    <main className="mx-auto flex h-dvh max-w-2xl flex-col sm:py-4">
      {awb !== undefined && AWB_PATTERN.test(awb) ? (
        // The key resets drafts and pending messages when the AWB changes.
        <ChatWindow key={awb} awb={awb} token={token} />
      ) : (
        <Card className="m-4">
          <Empty title="This link is not valid">Please open the link from your delivery message again.</Empty>
        </Card>
      )}
    </main>
  );
}

/** Staff page for opening any customer chat. */
export function ChatLauncherPage() {
  const navigate = useNavigate();
  return (
    <div className="mx-auto max-w-2xl">
      <Card title="Open a customer chat" subtitle="Any AWB works. Opening an empty chat sends the first message.">
        <AwbPicker onPick={(awb) => navigate(`/chat/${encodeURIComponent(awb)}`)} />
      </Card>
    </div>
  );
}

interface PendingMessage {
  key: number;
  content: string;
  sentAt: string;
  messageId?: string;
}

function ChatWindow({ awb, token }: { awb: string; token?: string }) {
  const [draft, setDraft] = useState("");
  const [language, setLanguage] = useState<Language | "">("");
  const [pending, setPending] = useState<PendingMessage[]>([]);
  const [sendError, setSendError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const autoStarted = useRef(false);
  const nextKey = useRef(0);
  const scroller = useRef<HTMLDivElement>(null);

  const { data, error, refresh } = useApi(
    `chat:${awb}`,
    () => fetchChatHistory(awb, token),
    (history) => (history?.turn_status === "processing" ? PROCESSING_POLL_MS : IDLE_POLL_MS),
  );

  const messages = data?.messages ?? [];
  const stored = new Set(messages.map((message) => message.message_id));
  // A sent message is shown at once and replaced when the history contains it.
  const unsynced = pending.filter((item) => !item.messageId || !stored.has(item.messageId));
  // With "Auto language", follow the chat. Its first message is in the shipment's preferred language.
  const chatLanguage = messages.map((message) => message.language).filter(isLanguage).pop();
  const suggestionLanguage: Language = language || chatLanguage || "en";
  const status = data?.turn_status ?? "idle";
  const blocked = status === "opted_out" || status === "human_takeover";
  const typing = starting || (!blocked && (status === "processing" || unsynced.length > 0));
  const empty = data !== null && messages.length === 0 && unsynced.length === 0;

  const start = useCallback(async () => {
    setStarting(true);
    setStartError(null);
    try {
      await startChatOutreach(awb, token);
      await refresh();
    } catch (caught) {
      setStartError(getErrorMessage(caught));
    } finally {
      setStarting(false);
    }
  }, [awb, token, refresh]);

  // The agent speaks first, once per opened chat. The button below allows another try.
  useEffect(() => {
    if (!empty || blocked || autoStarted.current) return;
    autoStarted.current = true;
    void start();
  }, [empty, blocked, start]);

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight });
  }, [messages.length, unsynced.length, typing]);

  const send = async (text: string) => {
    const content = text.trim();
    if (!content) return;
    const key = nextKey.current++;
    setSendError(null);
    setDraft("");
    setPending((old) => [...old, { key, content, sentAt: new Date().toISOString() }]);
    try {
      const { message_id } = await sendChatMessage(awb, content, language || undefined, token);
      setPending((old) => old.map((item) => (item.key === key ? { ...item, messageId: message_id } : item)));
      await refresh();
    } catch (caught) {
      setPending((old) => old.filter((item) => item.key !== key));
      setDraft((old) => old || content); // give the text back so it can be sent again
      setSendError(getErrorMessage(caught));
    }
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void send(draft);
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden border-slate-200 shadow-sm sm:rounded-xl sm:border">
      <header className="flex items-center gap-3 bg-emerald-800 px-4 py-3 text-white">
        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-emerald-600">
          <Truck className="h-5 w-5" />
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-semibold">{awb} · Delivery support</div>
          <div className="text-xs text-emerald-100">{typing ? "typing..." : STATUS_TEXT[status]}</div>
        </div>
        <select
          aria-label="Chat language"
          className="rounded-md bg-emerald-700 px-2 py-1 text-xs text-white focus:outline-none focus:ring-2 focus:ring-emerald-300"
          value={language}
          onChange={(event) => setLanguage(event.target.value as Language | "")}
        >
          <option value="">Auto language</option>
          {LANGUAGES.map(({ value, label }) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </header>

      <div ref={scroller} className="flex-1 space-y-1.5 overflow-y-auto bg-[#efeae2] px-4 py-4">
        {error ? <Banner tone="error">{getErrorMessage(error)}</Banner> : null}
        {!data && !error && <p className="py-8 text-center text-sm text-slate-500">Loading chat...</p>}
        {empty && !starting && (
          <div className="mx-auto w-fit space-y-2 rounded-lg bg-white/80 px-4 py-3 text-center text-xs text-slate-600">
            <p>No messages yet. Write in English, हिन्दी, Hinglish or தமிழ்.</p>
            {!blocked && (
              <button
                type="button"
                onClick={() => void start()}
                className="inline-flex items-center gap-1.5 rounded-full bg-emerald-600 px-3 py-1.5 font-medium text-white hover:bg-emerald-700"
              >
                <MessageCircle className="h-3.5 w-3.5" /> Start outreach
              </button>
            )}
          </div>
        )}
        {messages.map((message, index) => {
          const day = formatDay(message.timestamp);
          const newDay = index === 0 || formatDay(messages[index - 1].timestamp) !== day;
          return (
            <Fragment key={message.message_id}>
              {newDay && (
                <div className="mx-auto my-2 w-fit rounded-md bg-white/80 px-2.5 py-1 text-[11px] text-slate-600">
                  {day}
                </div>
              )}
              <Bubble role={message.role} content={message.content} time={message.timestamp} />
            </Fragment>
          );
        })}
        {unsynced.map((item) => (
          <Bubble key={item.key} role="customer" content={item.content} time={item.sentAt} sending={!item.messageId} />
        ))}
        {typing && <TypingBubble />}
      </div>

      <div className="space-y-2 border-t border-slate-200 bg-slate-100 px-3 py-3">
        {status === "opted_out" && (
          <Banner tone="error">You asked us to stop. You will not get any more messages about this delivery.</Banner>
        )}
        {status === "human_takeover" && (
          <Banner tone="warn">A team member has joined this chat and will reply here.</Banner>
        )}
        {data?.turn_error && !typing && (
          <Banner tone="error">
            The last message got no reply ({data.turn_error}). It will be answered with your next message.
          </Banner>
        )}
        {startError && empty && <Banner tone="error">The first message was not sent. {startError}</Banner>}
        {sendError && <Banner tone="error">Message not sent. {sendError}</Banner>}
        {!blocked && (
          <div className="flex gap-2 overflow-x-auto pb-1">
            {[...SUGGESTIONS[suggestionLanguage], "STOP"].map((text) => (
              <button
                key={text}
                type="button"
                onClick={() => void send(text)}
                className={`shrink-0 rounded-full border bg-white px-3 py-1 text-xs ${
                  text === "STOP"
                    ? "border-rose-200 text-rose-700 hover:bg-rose-50"
                    : "border-emerald-200 text-emerald-800 hover:bg-emerald-50"
                }`}
              >
                {text}
              </button>
            ))}
          </div>
        )}
        <form onSubmit={submit} className="flex gap-2">
          <input
            className={`${inputClass} rounded-full px-4 py-2`}
            aria-label="Message"
            placeholder="Type a message"
            maxLength={4000}
            autoComplete="off"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
          />
          <button
            type="submit"
            aria-label="Send"
            disabled={!draft.trim()}
            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-emerald-600 text-white hover:bg-emerald-700 disabled:opacity-50"
          >
            <Send className="h-4 w-4" />
          </button>
        </form>
      </div>
    </div>
  );
}

interface BubbleProps {
  role: ChatMessage["role"];
  content: string;
  time: string;
  sending?: boolean;
}

function Bubble({ role, content, time, sending }: BubbleProps) {
  const mine = role === "customer";
  return (
    <div className={`flex ${mine ? "justify-end" : "justify-start"}`}>
      <div
        className={`max-w-[80%] rounded-lg px-3 py-1.5 text-sm text-slate-900 shadow-xs ${
          mine ? "rounded-tr-none bg-emerald-100" : "rounded-tl-none bg-white"
        }`}
      >
        {role === "human_operator" && <div className="text-xs font-semibold text-emerald-700">Support team</div>}
        <p className="whitespace-pre-wrap break-words">{content}</p>
        <div className="mt-0.5 text-right text-[11px] text-slate-500">{sending ? "sending..." : formatTime(time)}</div>
      </div>
    </div>
  );
}

function TypingBubble() {
  return (
    <div className="flex justify-start" role="status" aria-label="The agent is typing">
      <div className="flex gap-1 rounded-lg rounded-tl-none bg-white px-4 py-3 shadow-xs">
        {[0, 150, 300].map((delay) => (
          <span
            key={delay}
            className="h-2 w-2 animate-bounce rounded-full bg-slate-400"
            style={{ animationDelay: `${delay}ms` }}
          />
        ))}
      </div>
    </div>
  );
}
