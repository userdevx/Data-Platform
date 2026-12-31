import { useEffect, useRef, useState } from "react";

import {
  clearBrowserData,
  clearSelectedData,
  previewSelectedData,
  type SectionPreview,
  type SectionRequest,
  type SelectionPreview,
} from "../bridge/dataClearingBridge";
import {
  isStoredSection,
  type BrowserSection,
  type DataSection,
  type StoredSection,
} from "../config/dataSections";
import { describeError } from "./useMessagingSession";

type Options = {
  selected: DataSection[];
  range: string;
  accountId: string;
  onBusyChange: (busy: boolean) => void;
};

export type DataClearing = {
  preview: SelectionPreview | null;
  busy: boolean;
  error: string;
  notice: string;
  /** Resolves to true once everything confirmed is gone. */
  clear: (withUnlinked: boolean, browser: BrowserSection[]) => Promise<boolean>;
};

export function countOf(found: SectionPreview | undefined, withUnlinked: boolean): number {
  if (!found) return 0;
  return found.linked + (withUnlinked && found.can_clear_unlinked ? found.unlinked : 0);
}

function requestsFor(preview: SelectionPreview | null, withUnlinked: boolean) {
  const items: Partial<Record<StoredSection, SectionRequest>> = {};
  for (const [section, found] of Object.entries(preview?.categories ?? {})) {
    const expected = countOf(found, withUnlinked);
    if (expected === 0) continue;
    items[section as StoredSection] = {
      since: found.since,
      until: found.until,
      expected,
      include_unlinked: withUnlinked,
      token: withUnlinked ? found.token_with_unlinked : found.token,
    };
  }
  return items;
}

export function useDataClearing({
  selected,
  range,
  accountId,
  onBusyChange,
}: Options): DataClearing {
  const [preview, setPreview] = useState<SelectionPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [version, setVersion] = useState(0);
  const running = useRef(false);
  const choice = selected.join();
  const stored = selected.filter(isStoredSection).join();

  useEffect(() => {
    // Clearing unticks everything, and its result has to stay readable.
    if (!choice) return;
    setError("");
    setNotice("");
  }, [choice, range]);

  useEffect(() => {
    let cancelled = false;
    setPreview(null);
    if (!stored) return;

    previewSelectedData(range, stored.split(",") as StoredSection[]).then(
      (current) => {
        if (cancelled) return;
        if (current.account_id === accountId) setPreview(current);
        else setError("Account verification failed.");
      },
      (reason: unknown) => {
        if (!cancelled) setError(describeError(reason, "Couldn't read your data."));
      },
    );
    return () => {
      cancelled = true;
    };
  }, [stored, range, accountId, version]);

  function setRunning(value: boolean) {
    running.current = value;
    setBusy(value);
    onBusyChange(value);
  }

  async function clear(withUnlinked: boolean, browser: BrowserSection[]): Promise<boolean> {
    if (running.current) return false;
    setRunning(true);
    setError("");
    setNotice("");
    // Each part reports as it finishes, so a later failure never hides it.
    const done: string[] = [];
    const report = (parts: string[]) => {
      done.push(...parts);
      if (done.length > 0) setNotice(`${done.join(". ")}.`);
    };
    try {
      const items = requestsFor(preview, withUnlinked);
      if (Object.keys(items).length > 0) {
        const result = await clearSelectedData(accountId, items);
        report(
          Object.entries(result.removed).map(([section, count]) => {
            const shown = items[section as StoredSection]?.expected ?? count;
            return count < shown
              ? `${section}: ${count.toLocaleString()} of ${shown.toLocaleString()} removed (the rest was already gone or had changed)`
              : `${section}: ${count.toLocaleString()} removed`;
          }),
        );
        const problems = Object.entries(result.failed).map(
          ([section, message]) => `${section}: ${message}`,
        );
        if (result.not_attempted.length > 0) {
          problems.push(`Not cleared: ${result.not_attempted.join(", ")}.`);
        }
        if (problems.length > 0) {
          setError(problems.join(" "));
          return false;
        }
      }
      if (browser.length > 0) {
        await clearBrowserData(browser);
        report(browser.map((section) => `${section}: cleared`));
      }
      return true;
    } catch (reason) {
      setError(describeError(reason, "Couldn't confirm that the data was removed."));
      return false;
    } finally {
      setRunning(false);
      setVersion((current) => current + 1);
    }
  }

  return { preview, busy, error, notice, clear };
}
