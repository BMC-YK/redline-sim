import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import type { Link, Parent, Root, RootContent, Text } from "mdast";
import { api } from "../api/client";
import type { components } from "../api/schema";

type Postmortem = components["schemas"]["PostmortemView"];

const citationGroup = /\[((?:(?:event|evidence)[ :#]+|[#^])?[1-9][0-9]{0,18}(?:[ \t]*,[ \t]*#[1-9][0-9]{0,18})*)\]/gi;
const evidencePrefix = "#postmortem-evidence-";

function linkCitations(ids: ReadonlySet<string>) {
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
          const entries = [...citations.matchAll(/[1-9][0-9]{0,18}/g)];
          for (const entry of entries) {
            const [id] = entry;
            if (!ids.has(id)) continue;
            const single = entries.length === 1;
            const start = single ? group.index : group.index + 1 + entry.index;
            const label = single ? group[0] : id;
            if (start > offset) {
              parts.push({ type: "text", value: node.value.slice(offset, start) });
            }
            parts.push({
              type: "link",
              url: `${evidencePrefix}${id}`,
              children: [{ type: "text", value: label }],
            });
            offset = start + label.length;
          }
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
export default function PostmortemView({ runId, token, scribeOn, number }: {
  runId: number; token: string; scribeOn: boolean | undefined; number: string;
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
        <p>{scribeOn === false
          ? "Postmortems are written by the AI Scribe, which isn’t turned on for this deployment."
          : "No postmortem has been generated yet."}</p>
      )}
      {(loadError || (postmortem === null && scribeOn !== false)) && (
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
              remarkPlugins={[linkCitations(new Set(postmortem.citations.map(({ id }) => id)))]}
              components={{
                a({ href, children }) {
                  const id = href?.startsWith(evidencePrefix) ? href.slice(evidencePrefix.length) : undefined;
                  return id && postmortem.citations.some((item) => item.id === id) ? (
                    <button type="button" className="postmortem-citation"
                      onClick={() => setCitationId(id)} aria-label={`View evidence ${id}`}>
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
              <h3 id="postmortem-evidence-heading">Evidence #{citation.id}</h3>
              <p>{citation.service} · {citation.kind} ·{" "}
                <time dateTime={citation.recorded_at}>
                  {new Date(citation.recorded_at).toLocaleString()}
                </time>
              </p>
              <p>{citation.summary}</p>
            </section>
          )}
        </>
      ))}
    </section>
  );
}
