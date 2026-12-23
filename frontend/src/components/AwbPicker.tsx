import { useState, type FormEvent } from "react";
import { AWB_PATTERN, fetchShipments } from "../lib/api";
import { useApi } from "../lib/useApi";
import { inputClass, primaryButtonClass } from "./ui";

/** Choose a recent AWB or type any other one, including one the system has never seen. */
export function AwbPicker({ onPick }: { onPick: (awb: string) => void }) {
  const [value, setValue] = useState("");
  const [invalid, setInvalid] = useState(false);
  // Suggestions are optional, so a failure here is not shown.
  const recent = useApi("recent-awbs", () => fetchShipments({ limit: 50 }));

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const awb = value.trim();
    setInvalid(!AWB_PATTERN.test(awb));
    if (!AWB_PATTERN.test(awb)) return;
    setValue("");
    onPick(awb);
  };

  return (
    <form onSubmit={submit}>
      <div className="flex gap-2">
        <input
          className={inputClass}
          list="recent-awbs"
          aria-label="AWB number"
          aria-invalid={invalid}
          placeholder="Pick or type any AWB"
          value={value}
          onChange={(event) => setValue(event.target.value)}
        />
        <datalist id="recent-awbs">
          {recent.data?.items.map((item) => <option key={item.awb} value={item.awb} />)}
        </datalist>
        <button type="submit" className={primaryButtonClass}>
          Open
        </button>
      </div>
      {invalid && (
        <p role="alert" className="mt-1 text-xs text-rose-700">
          Use letters, digits, hyphens or underscores, up to 64 characters.
        </p>
      )}
    </form>
  );
}
