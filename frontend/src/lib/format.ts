/** Labels and dates shared by all pages. */

import type { Language } from "./api";

export const LANGUAGES: { value: Language; label: string }[] = [
  { value: "en", label: "English" },
  { value: "hi", label: "हिन्दी" },
  { value: "hinglish", label: "Hinglish" },
  { value: "ta", label: "தமிழ்" },
];

const LANGUAGE_NAMES: Record<string, string> = {
  en: "English",
  hi: "Hindi",
  hinglish: "Hinglish",
  ta: "Tamil",
  unknown: "Unknown",
};

const SPECIAL_LABELS: Record<string, string> = {
  rto: "Return to seller",
  no_promise: "No promise made",
  awb: "AWB",
  op_attempted: "TMS action attempted",
};

export function languageName(code: string | null | undefined): string {
  return code ? (LANGUAGE_NAMES[code] ?? code) : "—";
}

/** "CUSTOMER_UNAVAILABLE" -> "Customer unavailable" */
export function humanize(value: string | null | undefined): string {
  if (!value) return "—";
  const special = SPECIAL_LABELS[value.toLowerCase()];
  if (special) return special;
  const text = value
    .replace(/[_-]+/g, " ")
    .toLowerCase()
    .replace(/\b(cod|ndr|tms|rto|upi|otp)\b/g, (word) => word.toUpperCase());
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The API sends some UTC times without an offset; read those as UTC, not local time. */
function parseTime(value: string): Date {
  return new Date(/(Z|[+-]\d{2}:?\d{2})$/.test(value) ? value : `${value}Z`);
}

function format(value: string | null | undefined, options: Intl.DateTimeFormatOptions): string {
  if (!value) return "—";
  const date = parseTime(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", ...options }).format(date);
}

export const formatDateTime = (value?: string | null) =>
  format(value, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
export const formatTime = (value?: string | null) =>
  format(value, { hour: "numeric", minute: "2-digit" });
export const formatClock = (value: Date) =>
  format(value.toISOString(), { hour: "numeric", minute: "2-digit", second: "2-digit" });
export const formatDay = (value?: string | null) =>
  format(value, { weekday: "short", day: "numeric", month: "short" });

/** 0.4 -> "<1 min", 45 -> "45 min", 125 -> "2 h 5 min" */
export function formatMinutes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value < 1) return "<1 min";
  const minutes = Math.round(value);
  if (minutes < 60) return `${minutes} min`;
  const rest = minutes % 60;
  return `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`;
}

export const formatInr = (value: number) =>
  new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" }).format(value);
