import { invoke } from "@tauri-apps/api/core";

import type { BrowserSection, StoredSection } from "../config/dataSections";

export type SectionPreview = {
  since: string | null;
  until: string;
  linked: number;
  unlinked: number;
  undated_kept: number;
  can_clear_unlinked: boolean;
  /** These tie clearing to the very items that were counted. */
  token: string;
  token_with_unlinked: string;
};

export type SelectionPreview = {
  account_id: string;
  categories: Partial<Record<StoredSection, SectionPreview>>;
};

export type SectionRequest = {
  since: string | null;
  until: string;
  expected: number;
  include_unlinked: boolean;
  token: string;
};

export type SelectionResult = {
  removed: Partial<Record<StoredSection, number>>;
  failed: Partial<Record<StoredSection, string>>;
  not_attempted: StoredSection[];
};

/** Counts what clearing would remove. Changes nothing. */
export function previewSelectedData(
  range: string,
  categories: StoredSection[],
): Promise<SelectionPreview> {
  return invoke<SelectionPreview>("preview_selected_data", { range, categories });
}

/** Removes exactly what was previewed. */
export function clearSelectedData(
  accountId: string,
  items: Partial<Record<StoredSection, SectionRequest>>,
): Promise<SelectionResult> {
  return invoke<SelectionResult>("clear_selected_data", {
    request: { account_id: accountId, items },
  });
}

/** Clears cookies, the cache or both, for everyone on this computer. */
export function clearBrowserData(sections: BrowserSection[]): Promise<void> {
  return invoke<void>("clear_browser_data", {
    cookies: sections.includes("Cookies"),
    cache: sections.includes("Cache"),
  });
}
