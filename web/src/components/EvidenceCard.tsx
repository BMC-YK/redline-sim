import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { components } from "../api/schema";
import type { RunEvent } from "../api/sse";
import type { PendingAction } from "../hooks/usePendingActions";

type Props = {
  action: PendingAction;
  token: string;
  events: RunEvent[];
  unavailable: boolean;
  onDismiss: () => void;
  onDecision: (id: number, message: string) => void;
};

export default function EvidenceCard({ action, token, events, unavailable, onDismiss, onDecision }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const request = useRef<AbortController | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<number>();
  const [savedEvents, setSavedEvents] = useState<Record<number, RunEvent | components["schemas"]["TelemetryEvent"]>>({});
  const [evidenceStatus, setEvidenceStatus] = useState("");
  const evidenceRequest = useRef<AbortController | null>(null);
  const [deadline] = useState(() => {
    const supplied = Date.parse(action.deadline);
    const created = Date.parse(action.created_at);
    return Number.isFinite(supplied) ? supplied : (Number.isFinite(created) ? created : Date.now()) + 20000;
  });
  const [now, setNow] = useState(Date.now);
  const seconds = Math.max(0, Math.ceil((deadline - now) / 1000));

  useEffect(() => {
    const previous = document.activeElement;
    const modal = dialog.current;
    modal?.showModal();
    heading.current?.focus();
    const timer = window.setInterval(() => setNow(Date.now()), 250);
    return () => {
      window.clearInterval(timer);
      request.current?.abort();
      evidenceRequest.current?.abort();
      modal?.close();
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
  }, []);

  async function decide(verdict: "approve" | "deny") {
    if (request.current || unavailable || Date.now() >= deadline) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      const { data, response } = await api.POST("/actions/{action_id}/decision", {
        params: { path: { action_id: action.id } },
        body: { verdict, reason: reason.trim() || null },
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        redirect: "error",
      });
      if (controller.signal.aborted) return;
      if (response.status === 409 || response.status === 404) {
        onDecision(action.id, `Action #${action.id} is no longer available for approval.`);
      } else if (response.ok && data && data.id === action.id) {
        onDecision(action.id, `Action #${action.id}: ${data.status.replaceAll("_", " ")}.`);
      } else {
        setError(response.status === 401 || response.status === 403
          ? "Your session cannot submit this decision. Sign in again."
          : "Could not submit your decision. Check the action status before retrying.");
      }
    } catch {
      if (!controller.signal.aborted) setError("Could not confirm your decision. It may have been received; checking for status updates.");
    } finally {
      if (!controller.signal.aborted) { request.current = null; setBusy(false); }
    }
  }

  function liveEvidence(id: number) {
    return events.find((event) => event.type === "telemetry" && event.id === id)
      ?? events.find((event) => event.type === "alert" && event.telemetry_id === id);
  }

  async function selectEvidence(id: number) {
    evidenceRequest.current?.abort();
    setSelected(id);
    setEvidenceStatus("");
    const cached = liveEvidence(id) ?? savedEvents[id];
    if (cached) {
      setSavedEvents((previous) => ({ ...previous, [id]: cached }));
      return;
    }
    const controller = new AbortController();
    evidenceRequest.current = controller;
    setEvidenceStatus("Loading saved event...");
    try {
      const { data, response } = await api.GET("/actions/runs/{run_id}/events/{event_id}", {
        params: { path: { run_id: action.run_id, event_id: id } },
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        redirect: "error",
      });
      if (controller.signal.aborted) return;
      if (response.ok && data) {
        setSavedEvents((previous) => ({ ...previous, [id]: data }));
        setEvidenceStatus("");
      } else {
        setEvidenceStatus(response.status === 404
          ? "This event was not found in the saved run."
          : "Could not load this event. Click the citation to retry.");
      }
    } catch {
      if (!controller.signal.aborted) setEvidenceStatus("Could not load this event. Click the citation to retry.");
    }
  }

  const evidence = selected === undefined ? undefined : liveEvidence(selected) ?? savedEvents[selected];

  return (
    <dialog ref={dialog} className="evidence-card" aria-labelledby="evidence-heading"
      aria-describedby="evidence-description" onCancel={(event) => { event.preventDefault(); if (!busy) onDismiss(); }}>
      <header className="evidence-header">
        <div>
          <p className="evidence-eyebrow">Human approval · Action #{action.id}</p>
          <h2 id="evidence-heading" tabIndex={-1} ref={heading}>Review proposed fix</h2>
        </div>
        <button type="button" onClick={onDismiss} disabled={busy} aria-label="Close approval dialog">Close</button>
      </header>
      <p id="evidence-description">Review the evidence before approving a change to the running service.</p>
      <p className="evidence-countdown" data-urgent={seconds <= 5} role="timer" aria-label={`${seconds} seconds remaining`}>
        {seconds > 0 ? `${seconds}s remaining` : "Approval window expired"}
      </p>
      {seconds === 0 && <p role="status">This action can no longer be submitted. Waiting for the latest gate status.</p>}
      <section aria-labelledby="fix-heading">
        <h3 id="fix-heading">Proposed Fix</h3>
        <code className="evidence-command">{action.command}</code>
        <p><span className="difficulty" data-difficulty={action.risk === "high" ? "hard" : "easy"}>{action.risk} risk</span></p>
        {Object.keys(action.settings).length > 0
          ? <pre>{JSON.stringify(action.settings, null, 2)}</pre>
          : <p>No parameters supplied; this command uses its defined target scope.</p>}
      </section>
      <section aria-labelledby="reasoning-heading">
        <h3 id="reasoning-heading">Agent Reasoning</h3>
        <p className="evidence-reasoning">{action.reasoning || "No reasoning was supplied."}</p>
      </section>
      <section aria-labelledby="citations-heading">
        <h3 id="citations-heading">Cited Events</h3>
        <div className="evidence-citations">
          {[...new Set(action.cited_event_ids)].map((id) => <button type="button" key={id}
            aria-pressed={selected === id} onClick={() => void selectEvidence(id)}>Event #{id}</button>)}
        </div>
        {action.cited_event_ids.length === 0 && <p>No evidence was cited.</p>}
        {selected !== undefined && <div className="evidence-preview" aria-live="polite">
          <h4>Event #{selected}</h4>
          {evidence ? <pre>{JSON.stringify(evidence, null, 2)}</pre>
            : <p role="status">{evidenceStatus}</p>}
        </div>}
      </section>
      <label className="evidence-reason">Optional reason
        <textarea rows={3} value={reason} onChange={(event) => setReason(event.target.value)} disabled={busy || seconds === 0} />
      </label>
      {unavailable && <p role="status">Cannot refresh action status. Submission is disabled until connection returns.</p>}
      {error && <p className="evidence-error" role="alert">{error}</p>}
      <footer className="evidence-actions">
        <button type="button" className="evidence-deny" disabled={busy || unavailable || seconds === 0} onClick={() => void decide("deny")}>DENY</button>
        <button type="button" className="evidence-approve" disabled={busy || unavailable || seconds === 0} onClick={() => void decide("approve")}>APPROVE</button>
        {busy && <span role="status">Submitting decision…</span>}
      </footer>
    </dialog>
  );
}
