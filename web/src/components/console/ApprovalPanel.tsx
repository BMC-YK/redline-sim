import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent } from "react";
import { api } from "../../api/client";
import type { RunEvent } from "../../api/sse";
import {
  DIAGNOSIS_FAILURES,
  DIAGNOSIS_SERVICES,
  capitalize,
  clock,
  commandTitle,
  metricLabel,
} from "../../console/consoleModel";
import type { PendingAction } from "../../hooks/usePendingActions";

type Evidence = { title: string; detail: string; at: number | null };

function describe(event: unknown): Evidence | null {
  if (typeof event !== "object" || event === null) return null;
  const value = event as Partial<RunEvent> & Record<string, unknown>;
  const at = typeof value.recorded_at === "string" ? Date.parse(value.recorded_at) : NaN;
  const time = Number.isFinite(at) ? at : null;
  const service = typeof value.service === "string" ? value.service : "unknown service";
  if (value.type === "alert") {
    return { title: `Alert on ${capitalize(service)}`, detail: String(value.message ?? value.metric), at: time };
  }
  const data = value.data as Record<string, unknown> | undefined;
  if (data?.kind === "log") {
    return { title: `${capitalize(service)} · ${capitalize(String(data.level))} Log`, detail: String(data.message), at: time };
  }
  if (data?.kind === "metric") {
    return {
      title: `${capitalize(service)} Metric`,
      detail: `${metricLabel(String(data.name))}: ${String(data.value)}`,
      at: time,
    };
  }
  return null;
}

type Popover = { id: number; x: number; y: number };

function EvidencePopover({
  popover, evidence, status, startedAt, onClose,
}: {
  popover: Popover;
  evidence: Evidence | null;
  status: string;
  startedAt: number;
  onClose: () => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState({ left: popover.x, top: popover.y });

  // Sits just above the pointer, kept inside the window.
  useLayoutEffect(() => {
    const element = box.current;
    if (!element) return;
    const { width, height } = element.getBoundingClientRect();
    const left = Math.min(Math.max(8, popover.x - width / 2), window.innerWidth - width - 8);
    const above = popover.y - height - 12;
    setPosition({ left, top: above >= 8 ? above : popover.y + 16 });
  }, [popover, evidence, status]);

  useEffect(() => {
    function outside(event: PointerEvent) {
      if (!box.current?.contains(event.target as Node)) onClose();
    }
    function escape(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    window.addEventListener("scroll", onClose, true);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("scroll", onClose, true);
    };
  }, [onClose]);

  return (
    <div ref={box} className="evidence-popover" role="dialog" aria-label={`Event #${popover.id}`}
      style={{ left: position.left, top: position.top }}>
      <span className="mono">
        EVENT #{popover.id}{evidence?.at != null && Number.isFinite(startedAt) ? ` · ${clock(evidence.at, startedAt)}` : ""}
      </span>
      {evidence ? (
        <>
          <b>{evidence.title}</b>
          <p className="mono">{evidence.detail}</p>
        </>
      ) : (
        <p role="status">{status}</p>
      )}
    </div>
  );
}

type Props = {
  action: PendingAction | undefined;
  waiting: number;
  token: string;
  events: RunEvent[];
  startedAt: number;
  unavailable: boolean;
  autoApprove: boolean;
  ended: boolean;
  onDecision: (id: number, message: string) => void;
  notice: string;
};

export default function ApprovalPanel(props: Props) {
  const { action, waiting, autoApprove, ended, notice } = props;
  return (
    <aside className="approval-panel" aria-labelledby="approval-heading">
      {action ? (
        <PendingCard key={action.id} {...props} action={action} />
      ) : (
        <div className="approval-idle">
          <span className="eyebrow" id="approval-heading">APPROVALS</span>
          <h2>No Action Waiting</h2>
          <p>
            {ended
              ? "This run has ended."
              : autoApprove
                ? "The runbook bot's fixes are approved automatically, so nothing needs your decision."
                : "When an agent proposes a high-risk fix, it appears here for you to approve or deny."}
          </p>
          {notice && <p className="approval-notice" role="status">{notice}</p>}
        </div>
      )}
      {action && notice && <p className="approval-notice" role="status">{notice}</p>}
      {waiting > 1 && <p className="approval-queue">{waiting - 1} more waiting after this one.</p>}
      <DiagnosisPick />
    </aside>
  );
}

function PendingCard({
  action, token, events, startedAt, unavailable, onDecision,
}: Props & { action: PendingAction }) {
  const request = useRef<AbortController | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [deadline] = useState(() => {
    const supplied = Date.parse(action.deadline);
    const created = Date.parse(action.created_at);
    return Number.isFinite(supplied) ? supplied : (Number.isFinite(created) ? created : Date.now()) + 20000;
  });
  const [window_] = useState(() => {
    const created = Date.parse(action.created_at);
    return Number.isFinite(created) ? Math.max(1, (deadline - created) / 1000) : 20;
  });
  const [now, setNow] = useState(() => Date.now());
  const [popover, setPopover] = useState<Popover | null>(null);
  const [saved, setSaved] = useState<Record<number, Evidence>>({});
  const [lookup, setLookup] = useState("");
  const evidenceRequest = useRef<AbortController | null>(null);
  const seconds = Math.max(0, Math.ceil((deadline - now) / 1000));
  const expired = seconds === 0;

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 250);
    return () => {
      window.clearInterval(timer);
      request.current?.abort();
      evidenceRequest.current?.abort();
    };
  }, []);

  function known(id: number): Evidence | null {
    const event = events.find((item) =>
      (item.type === "telemetry" && item.id === id) || (item.type === "alert" && item.telemetry_id === id));
    return describe(event) ?? saved[id] ?? null;
  }

  async function open(id: number, event: MouseEvent<HTMLButtonElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    // Keyboard activation has no pointer position: anchor to the row instead.
    const x = event.clientX || rect.left + rect.width / 2;
    const y = event.clientY || rect.top;
    setPopover({ id, x, y });
    setLookup("");
    if (known(id)) return;
    evidenceRequest.current?.abort();
    const controller = new AbortController();
    evidenceRequest.current = controller;
    setLookup("Loading the event…");
    try {
      const { data, response } = await api.GET("/actions/runs/{run_id}/events/{event_id}", {
        params: { path: { run_id: action.run_id, event_id: id } },
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        redirect: "error",
      });
      if (controller.signal.aborted) return;
      const found = response.ok ? describe({ type: "telemetry", ...data }) : null;
      if (found) {
        setSaved((previous) => ({ ...previous, [id]: found }));
        setLookup("");
      } else {
        setLookup(response.status === 404 ? "This event wasn’t found." : "Couldn’t load this event. Try again.");
      }
    } catch {
      if (!controller.signal.aborted) setLookup("Couldn’t load this event. Try again.");
    }
  }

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
        onDecision(action.id, `${commandTitle(action.command)} is no longer waiting for approval.`);
      } else if (response.ok && data && data.id === action.id) {
        onDecision(action.id, `${commandTitle(action.command)}: ${data.status.replaceAll("_", " ")}.`);
      } else {
        setError(response.status === 401 || response.status === 403
          ? "Your session can’t submit this decision. Sign in again."
          : "Couldn’t submit your decision. Check the action’s status before retrying.");
      }
    } catch {
      if (!controller.signal.aborted) setError("Couldn’t confirm your decision. It may have arrived; checking for updates.");
    } finally {
      if (!controller.signal.aborted) { request.current = null; setBusy(false); }
    }
  }

  const cited = [...new Set(action.cited_event_ids)];
  const settings = Object.entries(action.settings);
  const dash = 94 - (Math.min(seconds, window_) / window_) * 94;

  return (
    <div className="approval-card">
      <div className="approval-head">
        <span className="eyebrow" id="approval-heading">ACTION REQUIRES APPROVAL</span>
        <div className="timer" role="timer" aria-label={`${seconds} seconds left to decide`}>
          <svg viewBox="0 0 36 36" aria-hidden="true">
            <circle cx="18" cy="18" r="15" />
            <circle className="progress" cx="18" cy="18" r="15" style={{ strokeDashoffset: dash }} />
          </svg>
          <b className="mono">0:{String(seconds).padStart(2, "0")}</b>
        </div>
      </div>
      <h2>{commandTitle(action.command)}</h2>
      <div className="risk-row">
        <span>RISK ASSESSMENT</span>
        <b className={action.risk}>{action.risk.toUpperCase()}</b>
      </div>
      <code className="command-block">
        {action.command}
        {settings.map(([key, value]) => <span key={key}>{` ${key}=${JSON.stringify(value)}`}</span>)}
      </code>
      <div className="reasoning">
        <h3>Responder Reasoning</h3>
        <p>{action.reasoning || "No reasoning was given."}</p>
      </div>
      <div className="evidence">
        <h3>Supporting Evidence <span>{cited.length}</span></h3>
        {cited.length === 0 && <p className="evidence-none">No evidence was cited.</p>}
        {cited.map((id) => {
          const item = known(id);
          return (
            <button type="button" key={id} aria-haspopup="dialog" onClick={(event) => void open(id, event)}>
              <span className="mono">
                {item?.at != null && Number.isFinite(startedAt) ? clock(item.at, startedAt) : `#${id}`}
              </span>
              <p>
                <b>{item?.title ?? `Event #${id}`}</b>
                <small>{item?.detail ?? "Click to load the event"}</small>
              </p>
            </button>
          );
        })}
      </div>
      <label className="deny-reason">
        REASON IF YOU DENY <span>(SENT TO THE AGENTS)</span>
        <textarea
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          placeholder="Explain why this action should not proceed…"
          disabled={busy || expired}
        />
      </label>
      {unavailable && <p className="approval-error" role="status">Can’t refresh approvals. Decisions are paused until the connection returns.</p>}
      {expired && <p className="approval-error" role="status">Time’s up: no decision counts as deny.</p>}
      {error && <p className="approval-error" role="alert">{error}</p>}
      <div className="decision-buttons">
        <button type="button" className="deny" disabled={busy || unavailable || expired} onClick={() => void decide("deny")}>
          Deny
        </button>
        <button type="button" className="approve" disabled={busy || unavailable || expired} onClick={() => void decide("approve")}>
          Approve
        </button>
      </div>
      <p className="decision-note">{busy ? "Sending your decision…" : "No decision in 20 s counts as deny."}</p>
      {popover && (
        <EvidencePopover
          popover={popover}
          evidence={known(popover.id)}
          status={lookup}
          startedAt={startedAt}
          onClose={() => setPopover(null)}
        />
      )}
    </div>
  );
}

// US-21 as a structured pick so it can be graded without an LLM. Not saved yet: see
// handoff/NEXT-LIVE-CONSOLE.md (come back to storing and grading it in the Debrief).
function DiagnosisPick() {
  const [service, setService] = useState("");
  const [failure, setFailure] = useState("");
  return (
    <fieldset className="diagnosis-pick">
      <legend>YOUR DIAGNOSIS <span>OPTIONAL · NOT SAVED YET</span></legend>
      <div className="diagnosis-fields">
      <label>
        <span className="visually-hidden">Which service</span>
        <select value={service} onChange={(event) => setService(event.target.value)}>
          <option value="">Which service?</option>
          {DIAGNOSIS_SERVICES.map((name) => <option key={name}>{name}</option>)}
        </select>
      </label>
      <label>
        <span className="visually-hidden">What failed</span>
        <select value={failure} onChange={(event) => setFailure(event.target.value)}>
          <option value="">What failed?</option>
          {DIAGNOSIS_FAILURES.map((name) => <option key={name}>{name}</option>)}
        </select>
      </label>
      </div>
    </fieldset>
  );
}
