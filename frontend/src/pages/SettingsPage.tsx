import { useState, type FormEvent } from "react";
import { SystemStatus } from "../components/SystemStatus";
import { Banner, buttonClass, Card, Empty, inputClass, Loading, primaryButtonClass } from "../components/ui";
import {
  fetchBrandConfig,
  fetchShipments,
  getErrorMessage,
  isNotFound,
  updateBrandConfig,
  type ActionType,
  type BrandConfig,
} from "../lib/api";
import { languageName, LANGUAGES } from "../lib/format";
import { useApi } from "../lib/useApi";

// Only these change a shipment, so only these can be switched off for a brand.
const ACTIONS: { value: ActionType; label: string; note: string }[] = [
  { value: "reattempt", label: "Schedule a reattempt", note: "Pick a new date and time slot" },
  { value: "address_update", label: "Update the address", note: "After checking the pincode" },
  { value: "prepaid", label: "Switch to prepaid", note: "For cash-on-delivery orders" },
  { value: "rto", label: "Return to seller", note: "Only after the customer replies YES" },
];

export function SettingsPage() {
  const [input, setInput] = useState("");
  const [brandId, setBrandId] = useState("");
  // Suggestions are optional, so a failure here is not shown.
  const recent = useApi("recent-brands", () => fetchShipments({ limit: 100 }));
  const brands = [...new Set((recent.data?.items ?? []).map((item) => item.brand_id).filter(Boolean))] as string[];

  const open = (event: FormEvent) => {
    event.preventDefault();
    setBrandId(input.trim());
  };

  return (
    <div className="max-w-4xl space-y-6">
      <Card title="Choose a brand" subtitle="Settings apply to the next customer message">
        <form onSubmit={open} className="flex max-w-md gap-2">
          <input
            className={inputClass}
            list="brand-ids"
            aria-label="Brand ID"
            placeholder="Brand ID"
            value={input}
            onChange={(event) => setInput(event.target.value)}
          />
          <datalist id="brand-ids">
            {brands.map((brand) => (
              <option key={brand} value={brand} />
            ))}
          </datalist>
          <button type="submit" className={primaryButtonClass} disabled={!input.trim()}>
            Open
          </button>
        </form>
      </Card>
      {brandId && <BrandEditor key={brandId} brandId={brandId} />}
      <SystemStatus />
    </div>
  );
}

function BrandEditor({ brandId }: { brandId: string }) {
  const { data, error, refresh } = useApi(`brand:${brandId}`, () => fetchBrandConfig(brandId));

  if (error && isNotFound(error)) {
    return (
      <Card>
        <Empty title={`No brand found with ID ${brandId}`}>
          A brand appears here once one of its shipments has been synced.
        </Empty>
      </Card>
    );
  }
  if (error) {
    return (
      <Banner tone="error">
        {getErrorMessage(error)}{" "}
        <button type="button" className="font-semibold underline" onClick={() => void refresh()}>
          Try again
        </button>
      </Banner>
    );
  }
  return data ? <BrandForm initial={data} /> : <Loading label="Loading brand settings..." />;
}

/** Add or remove a value. */
function toggled<T>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter((item) => item !== value) : [...list, value];
}

function BrandForm({ initial }: { initial: BrandConfig }) {
  const [saved, setSaved] = useState(initial);
  const [form, setForm] = useState(initial);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const dirty = JSON.stringify(form) !== JSON.stringify(saved);

  const change = (update: Partial<BrandConfig>) => {
    setForm((old) => ({ ...old, ...update }));
    setNotice(null);
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setSaving(true);
    setNotice(null);
    try {
      const updated = await updateBrandConfig(saved.brand_id, {
        tone: form.tone.trim(),
        // Actions without a switch below are sent back unchanged.
        allowed_actions: form.allowed_actions,
        languages: form.languages,
      });
      setSaved(updated);
      setForm(updated);
      setNotice({ tone: "ok", text: "Settings saved." });
    } catch (error) {
      setNotice({ tone: "error", text: `Settings were not saved. ${getErrorMessage(error)}` });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card title={saved.name} subtitle={`Brand ID: ${saved.brand_id}`}>
      <form onSubmit={(event) => void save(event)}>
        <fieldset disabled={saving} className="space-y-6">
          <label className="block">
            <span className="text-sm font-medium text-slate-700">Tone</span>
            <input
              className={`${inputClass} mt-1.5`}
              maxLength={200}
              placeholder="e.g. warm and polite"
              value={form.tone}
              onChange={(event) => change({ tone: event.target.value })}
            />
          </label>

          <fieldset>
            <legend className="text-sm font-medium text-slate-700">Actions the agent may take</legend>
            <p className="mt-0.5 text-xs text-slate-500">Opting out with STOP always works.</p>
            <div className="mt-2 grid gap-2 sm:grid-cols-2">
              {ACTIONS.map(({ value, label, note }) => (
                <label key={value} className="flex cursor-pointer gap-3 rounded-lg border border-slate-200 p-3 hover:bg-slate-50">
                  <input
                    type="checkbox"
                    className="mt-0.5 h-4 w-4 accent-indigo-600"
                    checked={form.allowed_actions.includes(value)}
                    onChange={() => change({ allowed_actions: toggled(form.allowed_actions, value) })}
                  />
                  <span>
                    <span className="block text-sm font-medium text-slate-900">{label}</span>
                    <span className="block text-xs text-slate-500">{note}</span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          <fieldset>
            <legend className="text-sm font-medium text-slate-700">Reply languages</legend>
            <p className="mt-0.5 text-xs text-slate-500">
              {form.languages.length > 0
                ? `Customers who write in another language get replies in ${languageName(form.languages[0])}.`
                : "Choose at least one language."}
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              {LANGUAGES.map(({ value }) => (
                <label key={value} className="flex cursor-pointer items-center gap-2 rounded-lg border border-slate-200 px-3 py-2 text-sm text-slate-900 hover:bg-slate-50">
                  <input
                    type="checkbox"
                    className="h-4 w-4 accent-indigo-600"
                    checked={form.languages.includes(value)}
                    onChange={() => change({ languages: toggled(form.languages, value) })}
                  />
                  {languageName(value)}
                </label>
              ))}
            </div>
          </fieldset>

          {notice && <Banner tone={notice.tone}>{notice.text}</Banner>}
          <div className="flex gap-2">
            <button
              type="submit"
              className={primaryButtonClass}
              disabled={!dirty || !form.tone.trim() || form.languages.length === 0}
            >
              {saving ? "Saving..." : "Save changes"}
            </button>
            <button type="button" className={buttonClass} disabled={!dirty} onClick={() => change(saved)}>
              Discard
            </button>
          </div>
        </fieldset>
      </form>
    </Card>
  );
}
