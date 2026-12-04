import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import type { Link, Parent, Root, RootContent, Text } from "mdast";
import { api } from "../api/client";
import type { components } from "../api/schema";
import type { Metric } from "../api/sse";
import { capitalize, clock, formatAny, metricLabel } from "../console/consoleModel";

type Postmortem = components["schemas"]["PostmortemView"];

const citationGroup = /\[((?:(?:event|evidence)[ :#]+|[#^])?[1-9][0-9]{0,18}(?:[ \t]*,[ \t]*#[1-9][0-9]{0,18})*)\]/gi;
const evidencePrefix = "#postmortem-evidence-";

/**
 * Citations read as footnotes, [1], [2], numbered in the order they first appear, instead of
 * the database ids the markdown holds ([#16863]): those mean nothing to a trainee.
 */
function citationNumbers(markdown: string, ids: ReadonlySet<string>): Map<string, number> {
  const numbers = new Map<string, number>();
  for (const group of markdown.matchAll(citationGroup)) {
    for (const [id] of (group[1] ?? "").matchAll(/[1-9][0-9]{0,18}/g)) {
      if (ids.has(id) && !numbers.has(id)) numbers.set(id, numbers.size + 1);
    }
  }
  return numbers;
}

function linkCitations(numbers: ReadonlyMap<string, number>) {
  return () => (tree: Root) => {
    function visit(parent: Parent) {
      parent.children = parent.children.flatMap<RootContent>((node) => {
        if (node.type !== "text") {
          if ("children" in node && node.type !== "link" && node.type !== "linkReference") {
            visit(node);
          }
          return [node];
        }

        const parts: (Link | Text)[] = [];
        let offset = 0;
        for (const group of node.value.matchAll(citationGroup)) {
          const [, citations] = group;
          if (!citations) continue;
          const known = [...citations.matchAll(/[1-9][0-9]{0,18}/g)]
            .map(([id]) => id)
            .filter((id) => numbers.has(id));
          if (!known.length) continue;
          if (group.index > offset) {
            parts.push({ type: "text", value: node.value.slice(offset, group.index) });
          }
          for (const id of known) {
            parts.push({
              type: "link",
              url: `${evidencePrefix}${id}`,
              children: [{ type: "text", value: `[${numbers.get(id)}]` }],
            });
          }
          offset = group.index + group[0].length;
        }
        if (!parts.length) return [node];
        if (offset < node.value.length) {
          parts.push({ type: "text", value: node.value.slice(offset) });
        }
        return parts;
      });
    }
    visit(tree);
  };
}

function requestOptions(runId: number, token: string, signal: AbortSignal) {
  return {
    params: { path: { run_id: runId } },
    headers: { Authorization: `Bearer ${token}` },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
  } as const;
}

/** `scribeOn` is false when this deployment runs without the AI Scribe (no OpenAI key). */
const WAIT_FOR_SCRIBE_MS = 2 * 60_000;
const RECHECK_MS = 5000;

export default function PostmortemView({ runId, token, scribeOn, number, startedAt, endedAt }: {
  runId: number; token: string; scribeOn: boolean | undefined; number: string;
  startedAt: string; // the run's start, so evidence reads as time into the run
  endedAt: string; // the Scribe writes after the run ends, so a fresh Debrief waits for it
}) {
  const [postmortem, setPostmortem] = useState<Postmortem | null>();
  const [draft, setDraft] = useState<string>();
  const [citationId, setCitationId] = useState<string>();
  const [loadError, setLoadError] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const saveRequest = useRef<AbortController | null>(null);
  const citationPanel = useRef<HTMLElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoadError(false);
    async function load() {
      try {
        const { data, response } = await api.GET(
          "/runs/{run_id}/postmortem", requestOptions(runId, token, controller.signal),
        );
        if (controller.signal.aborted) return;
        if (!response.ok || data === undefined) setLoadError(true);
        else setPostmortem(data);
      } catch {
        if (!controller.signal.aborted) setLoadError(true);
      }
    }
    void load();
    return () => controller.abort();
  }, [runId, token, attempt]);

  // The Scribe writes once the run's cleanup and grading are done, so a Debrief opened right
  // away finds no postmortem yet: check again every few seconds for a couple of minutes.
  const writing = postmortem === null && !loadError && scribeOn !== false &&
    Date.now() - Date.parse(endedAt) < WAIT_FOR_SCRIBE_MS;
  useEffect(() => {
    if (!writing) return;
    const timer = window.setTimeout(() => setAttempt((n) => n + 1), RECHECK_MS);
    return () => window.clearTimeout(timer);
  }, [writing, attempt]);

  useEffect(() => () => saveRequest.current?.abort(), []);

  useEffect(() => {
    if (citationId) citationPanel.current?.focus();
  }, [citationId]);

  async function save() {
    if (!draft?.trim() || saveRequest.current) return;
    const controller = new AbortController();
    saveRequest.current = controller;
    setSaving(true);
    setSaveError(undefined);
    try {
      const { data, response } = await api.PUT("/runs/{run_id}/postmortem", {
        ...requestOptions(runId, token, controller.signal),
        body: { markdown: draft },
      });
      if (controller.signal.aborted) return;
      if (!response.ok || !data) {
        setSaveError(response.status === 422
          ? "Check that the text is nonempty and each citation refers to this run."
          : "Couldn’t confirm the save. Your edits are still here.");
        return;
      }
      setPostmortem(data);
      setDraft(undefined);
      setCitationId(undefined);
      setSaved(true);
    } catch {
      if (!controller.signal.aborted) {
        setSaveError("Couldn’t confirm the save. Your edits are still here.");
      }
    } finally {
      saveRequest.current = null;
      if (!controller.signal.aborted) setSaving(false);
    }
  }

  const citation = postmortem?.citations.find(({ id }) => id === citationId);
  const numbers = postmortem
    ? citationNumbers(postmortem.markdown, new Set(postmortem.citations.map(({ id }) => id)))
    : new Map<string, number>();
  return (
    <section className="launcher-panel debrief-section" aria-labelledby="postmortem-heading">
      <div className="postmortem-heading">
        <h2 id="postmortem-heading"><span className="debrief-section-number" aria-hidden="true">{number}</span>Postmortem Draft</h2>
        {postmortem && draft === undefined && (
          <button className="postmortem-edit" type="button" onClick={() => {
            setSaved(false);
            setDraft(postmortem.markdown);
          }}>Edit Draft</button>
        )}
      </div>
      {!!postmortem?.citations.length && <p className="postmortem-subtitle">Citations link to recorded evidence</p>}
      {loadError && <p role="alert">Couldn’t load the postmortem.</p>}
      {postmortem === undefined && !loadError && <p role="status">Loading postmortem…</p>}
      {postmortem === null && !loadError && (
        <p role="status">{scribeOn === false
          ? "Postmortems are written by the AI Scribe, which isn’t turned on for this deployment."
          : writing ? "Writing the postmortem…"
          : "No postmortem was written for this run."}</p>
      )}
      {(loadError || (postmortem === null && scribeOn !== false && !writing)) && (
        <button className="secondary" type="button" onClick={() => setAttempt((n) => n + 1)}>Refresh Postmortem</button>
      )}

      {postmortem && (draft !== undefined ? (
        <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <label className="postmortem-editor">
            Postmortem Markdown
            <textarea rows={12} value={draft} disabled={saving}
              onChange={({ target }) => setDraft(target.value)} />
          </label>
          <button className="primary" type="submit" disabled={saving || !draft.trim()}>
            {saving ? "Saving…" : "Save"}
          </button>{" "}
          <button className="secondary" type="button" disabled={saving} onClick={() => {
            setDraft(undefined);
            setSaveError(undefined);
          }}>Cancel</button>
          {saveError && <p role="alert">{saveError}</p>}
        </form>
      ) : (
        <>
          {saved && <p role="status">Postmortem saved.</p>}
          <div className="postmortem-markdown">
            <ReactMarkdown
              skipHtml
              remarkPlugins={[linkCitations(numbers)]}
              components={{
                a({ href, children }) {
                  const id = href?.startsWith(evidencePrefix) ? href.slice(evidencePrefix.length) : undefined;
                  return id && postmortem.citations.some((item) => item.id === id) ? (
                    <button type="button" className="postmortem-citation"
                      onClick={() => setCitationId(id)} aria-label={`View evidence ${numbers.get(id) ?? ""}`}>
                      {children}
                    </button>
                  ) : <a href={href}>{children}</a>;
                },
              }}
            >{postmortem.markdown}</ReactMarkdown>
          </div>
          {citation && (
            <section className="postmortem-evidence" ref={citationPanel} tabIndex={-1}
              aria-labelledby="postmortem-evidence-heading">
              <h3 id="postmortem-evidence-heading">Evidence {numbers.get(citation.id)}</h3>
              <p>{capitalize(citation.service)} {citation.kind === "log" ? "Log" : "Metric"} ·{" "}
                <time dateTime={citation.recorded_at}>
                  {clock(Date.parse(citation.recorded_at), Date.parse(startedAt))} into the run
                </time>
              </p>
              <p>{evidenceText(citation)}</p>
            </section>
          )}
        </>
      ))}
    </section>
  );
}

/** A metric reads like the console shows it ("Checkout Error Rate: 100%"), not "name: 1.0". */
function evidenceText(citation: Postmortem["citations"][number]): string {
  if (citation.kind === "log") return citation.summary;
  const [name = "", value = ""] = citation.summary.split(": ");
  const number = Number(value);
  return Number.isFinite(number) && value !== ""
    ? `${metricLabel(name)}: ${formatAny(name as Metric, number)}`
    : citation.summary;
}
