import { useState } from "react";
import type { FormEvent } from "react";

import {
  isBrowserSection,
  isStoredSection,
  SECTIONS,
  type DataSection,
} from "../config/dataSections";
import { countOf, useDataClearing } from "../hooks/useDataClearing";

import "./DataClearingForm.css";

type Props = {
  selected: DataSection[];
  range: string;
  accountId: string;
  onCleared: () => void;
  onCancel: () => void;
  onBusyChange: (busy: boolean) => void;
};

export default function DataClearingForm({
  selected,
  range,
  accountId,
  onCleared,
  onCancel,
  onBusyChange,
}: Props) {
  const { preview, busy, error, notice, clear } = useDataClearing({
    selected,
    range,
    accountId,
    onBusyChange,
  });
  const [includeUnlinked, setIncludeUnlinked] = useState(false);
  const [asked, setAsked] = useState("");

  const stored = selected.filter(isStoredSection);
  const chosenBrowser = selected.filter(isBrowserSection);
  // The web view can't clear by date, so these need All time.
  const browser = range === "all" ? chosenBrowser : [];

  const found = Object.values(preview?.categories ?? {});
  const unlinked = found.reduce((sum, item) => sum + countOf(item, true) - item.linked, 0);
  const undated = found.reduce((sum, item) => sum + item.undated_kept, 0);
  const withUnlinked = includeUnlinked && unlinked > 0;

  const counts = stored.map((section) => ({
    section,
    count: countOf(preview?.categories[section], withUnlinked),
  }));
  const total = counts.reduce((sum, { count }) => sum + count, 0);
  const counting = stored.length > 0 && !preview;
  const ready = !counting && (total > 0 || browser.length > 0);
  // Changing what will be cleared withdraws the question.
  const choice = JSON.stringify([range, counts, browser]);
  const asking = ready && asked === choice;

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!busy && ready) setAsked(choice);
  }

  async function handleConfirm() {
    const cleared = await clear(withUnlinked, browser);
    setAsked("");
    setIncludeUnlinked(false);
    if (cleared) onCleared();
  }

  return (
    <form className="dw-clearing" onSubmit={handleSubmit} aria-label="Clear data">
      {notice && <p role="status">{notice}</p>}
      {selected.length === 0 && !notice && (
        <p className="dw-manage-status">Choose what to clear.</p>
      )}
      {counting && !error && (
        <p className="dw-manage-status" role="status">
          Counting selected data...
        </p>
      )}

      {selected.length > 0 && !counting && (
        <ul className="dw-clearing-counts" aria-label="Will be cleared">
          {counts.map(({ section, count }) => (
            <li key={section}>
              {section}: {count.toLocaleString()} {SECTIONS[section].unit}
            </li>
          ))}
          {browser.map((section) => (
            <li key={section}>{section}: everything</li>
          ))}
        </ul>
      )}

      {unlinked > 0 && (
        <label className="dw-clearing-unlinked">
          <input
            type="checkbox"
            checked={includeUnlinked}
            disabled={busy}
            onChange={(event) => setIncludeUnlinked(event.target.checked)}
          />
          <span>
            Also clear {unlinked.toLocaleString()} {unlinked === 1 ? "item" : "items"} not linked
            to any account. This can include other people's data on this computer.
          </span>
        </label>
      )}

      {chosenBrowser.length > browser.length && (
        <p className="dw-manage-status">
          Cookies and Cache can't be cleared by date. Choose All time to include them.
        </p>
      )}
      {undated > 0 && (
        <p className="dw-manage-status">
          {undated.toLocaleString()} {undated === 1 ? "item has" : "items have"} no date. Choose
          All time to include them.
        </p>
      )}

      {asking && (
        <div className="dw-clearing-confirm" role="group" aria-label="Confirm">
          <strong>
            Are you sure you want to delete the selected data? This action cannot be undone.
          </strong>
          <button
            type="button"
            className="dw-manage-secondary"
            disabled={busy}
            onClick={() => setAsked("")}
          >
            Cancel
          </button>
          <button
            type="button"
            className="dw-manage-primary"
            disabled={busy}
            onClick={() => void handleConfirm()}
          >
            {busy ? "Deleting..." : "Delete Data"}
          </button>
        </div>
      )}

      {error && <p role="alert">{error}</p>}

      <footer className="dw-manage-footer">
        <span>{selected.length} selected</span>
        <button
          type="button"
          className="dw-manage-secondary"
          disabled={busy}
          onClick={onCancel}
        >
          Cancel
        </button>
        <button
          type="submit"
          className="dw-manage-primary"
          disabled={busy || !ready || asking}
        >
          Clear Data
        </button>
      </footer>
    </form>
  );
}
