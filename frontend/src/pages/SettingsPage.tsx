import { API_BASE_URL } from "../lib/api";

const CONFIG_ITEMS = [
  {
    label: "Frontend API Base URL",
    value: API_BASE_URL,
    note: "Configured via VITE_API_BASE_URL",
  },
  {
    label: "TMS Integration",
    value: "Not implemented",
    note: "Requires official sandbox API contract review before enabling.",
  },
  {
    label: "AI Agent (LangGraph)",
    value: "Skeleton only",
    note: "No LLM calls or tools are active during foundation setup.",
  },
  {
    label: "Supported Languages (Planned)",
    value: "English, Hindi, Hinglish, Tamil",
    note: "Multilingual prompts will be authored in Day 2/3.",
  },
];

export function SettingsPage() {
  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-slate-200 bg-white shadow-xs">
        <div className="border-b border-slate-200 px-5 py-4">
          <h2 className="text-base font-semibold text-slate-900">
            Environment &amp; Integration Overview
          </h2>
          <p className="mt-0.5 text-sm text-slate-500">
            Read-only foundation settings. Secrets are never exposed to the
            browser.
          </p>
        </div>

        <dl className="divide-y divide-slate-200">
          {CONFIG_ITEMS.map((item) => (
            <div
              key={item.label}
              className="grid gap-1 px-5 py-4 sm:grid-cols-3 sm:gap-4"
            >
              <dt className="text-sm font-medium text-slate-700">
                {item.label}
              </dt>
              <dd className="sm:col-span-2">
                <div className="text-sm font-medium text-slate-900 break-all">
                  {item.value}
                </div>
                <div className="mt-0.5 text-xs text-slate-500">{item.note}</div>
              </dd>
            </div>
          ))}
        </dl>
      </div>
    </div>
  );
}
