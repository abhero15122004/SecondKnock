import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  LabelList,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { CountItem } from "../lib/api";
import { humanize, languageName } from "../lib/format";
import { Empty } from "./ui";

const BAR_COLOR = "#257de0";
const MAX_BARS = 8;

// Fixed per language, so a filter never changes what a color means.
const LANGUAGE_COLORS: Record<string, string> = {
  en: "#257de0",
  hi: "#f47230",
  hinglish: "#00b894",
  ta: "#f2a600",
};
const OTHER_COLOR = "#94a3b8";

const tooltipStyle = {
  borderRadius: 8,
  border: "1px solid #e2e8f0",
  fontSize: 12,
  color: "#0f172a",
};

/** Keep the largest groups and add the rest up as "Other". */
function topGroups(items: CountItem[]): CountItem[] {
  if (items.length <= MAX_BARS) return items;
  const rest = items.slice(MAX_BARS - 1).reduce((sum, item) => sum + item.value, 0);
  return [...items.slice(0, MAX_BARS - 1), { name: "Other", value: rest }];
}

const shorten = (text: string) => (text.length > 20 ? `${text.slice(0, 19)}…` : text);

export function CountBarChart({ items, empty }: { items: CountItem[]; empty: string }) {
  if (items.length === 0) return <Empty title={empty} />;
  const rows = topGroups(items).map((item) => ({ ...item, label: humanize(item.name) }));
  return (
    <div style={{ height: Math.max(140, rows.length * 34 + 30) }}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={rows} layout="vertical" margin={{ top: 0, right: 36, bottom: 0, left: 0 }}>
          <CartesianGrid horizontal={false} stroke="#f1f5f9" />
          <XAxis
            type="number"
            allowDecimals={false}
            axisLine={false}
            tickLine={false}
            tick={{ fontSize: 11, fill: "#64748b" }}
          />
          <YAxis
            type="category"
            dataKey="label"
            width={138}
            axisLine={false}
            tickLine={false}
            tickFormatter={shorten}
            tick={{ fontSize: 12, fill: "#334155" }}
          />
          <Tooltip cursor={{ fill: "#f8fafc" }} contentStyle={tooltipStyle} />
          <Bar
            dataKey="value"
            name="Shipments"
            fill={BAR_COLOR}
            barSize={16}
            radius={[0, 4, 4, 0]}
            isAnimationActive={false}
          >
            <LabelList dataKey="value" position="right" fontSize={12} fill="#334155" />
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

export function LanguagePieChart({ items }: { items: CountItem[] }) {
  const total = items.reduce((sum, item) => sum + item.value, 0);
  if (total === 0) return <Empty title="No languages yet" />;
  const color = (name: string) => LANGUAGE_COLORS[name] ?? OTHER_COLOR;
  const rows = items.map((item) => ({ ...item, label: languageName(item.name) }));
  return (
    <div className="flex flex-wrap items-center justify-center gap-6">
      <div className="h-44 w-44">
        <ResponsiveContainer width="100%" height="100%">
          <PieChart>
            <Pie
              data={rows}
              dataKey="value"
              nameKey="label"
              innerRadius="58%"
              outerRadius="100%"
              stroke="#ffffff"
              strokeWidth={2}
              isAnimationActive={false}
            >
              {rows.map((row) => (
                <Cell key={row.name} fill={color(row.name)} />
              ))}
            </Pie>
            <Tooltip contentStyle={tooltipStyle} />
          </PieChart>
        </ResponsiveContainer>
      </div>
      <ul className="space-y-2 text-sm">
        {rows.map((row) => (
          <li key={row.name} className="flex items-center gap-2">
            <span className="h-2.5 w-2.5 rounded-sm" style={{ backgroundColor: color(row.name) }} />
            <span className="w-20 text-slate-700">{row.label}</span>
            <span className="font-medium text-slate-900">{row.value}</span>
            <span className="text-xs text-slate-500">{Math.round((100 * row.value) / total)}%</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
