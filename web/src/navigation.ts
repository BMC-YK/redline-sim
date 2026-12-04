// How a page was opened, carried in the router's navigation state (not the URL), so a page can
// offer a way back to where the user came from. Opened any other way (the Live Console, a
// pasted link), there's no state and no back button.

export type ReturnTo = { path: string; label: string };

/**
 * What the page that opens a Debrief asks it to show. Run History passes `returnTo`; the
 * Benchmark screen will pass its own `returnTo` with `showNewDrill: false`.
 */
export type DebriefEntry = { returnTo?: ReturnTo; showNewDrill?: boolean };

export const FROM_RUN_HISTORY: DebriefEntry = { returnTo: { path: "/runs", label: "Run History" } };

/** Reads navigation state defensively: it survives reloads in the browser's history. */
export function debriefEntry(state: unknown): DebriefEntry {
  if (typeof state !== "object" || state === null) return {};
  const { returnTo, showNewDrill } = state as Record<string, unknown>;
  const entry: DebriefEntry = {};
  if (typeof returnTo === "object" && returnTo !== null) {
    const { path, label } = returnTo as Record<string, unknown>;
    // Only paths inside this app: "/runs", never "//elsewhere" or "https://…".
    if (typeof path === "string" && path.startsWith("/") && !path.startsWith("//") &&
      typeof label === "string" && label.trim()) {
      entry.returnTo = { path, label };
    }
  }
  if (showNewDrill === false) entry.showNewDrill = false;
  return entry;
}
