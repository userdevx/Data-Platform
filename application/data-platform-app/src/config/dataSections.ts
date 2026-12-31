/** The sections of Manage Data, in the order they are shown. */
export const SECTIONS = {
  History: { unit: "entries", about: "Your chats with DataWorc." },
  Cookies: {
    unit: "",
    about: "Website cookies. Shared by everyone who uses DataWorc on this computer.",
  },
  Cache: {
    unit: "",
    about: "Temporary copies of pages and images. Shared by everyone, like cookies.",
  },
  "Connected Files": {
    unit: "files",
    about: "DataWorc's copies of files you connected. Your original files stay.",
  },
  "Stored Data": {
    unit: "items",
    about: "Databases you created, sensor readings and saved web results.",
  },
  Metadata: {
    unit: "records",
    about: "Details about when files and databases were added. The files and databases stay.",
  },
  "Saved Memories": { unit: "memories", about: "What DataWorc remembers about you." },
} as const;

export type DataSection = keyof typeof SECTIONS;
export type BrowserSection = "Cookies" | "Cache";
export type StoredSection = Exclude<DataSection, BrowserSection>;

export const ALL_SECTIONS = Object.keys(SECTIONS) as DataSection[];

export function isBrowserSection(section: DataSection): section is BrowserSection {
  return section === "Cookies" || section === "Cache";
}

export function isStoredSection(section: DataSection): section is StoredSection {
  return !isBrowserSection(section);
}
