import { useState } from "react";
import {
  FEED_LIMIT,
  clock,
  filterFeed,
  type AgentBar,
  type FeedItem,
  type FeedKind,
} from "../../console/consoleModel";

const TABS: { tab: FeedKind | "all"; label: string }[] = [
  { tab: "all", label: "All" },
  { tab: "alert", label: "Alerts" },
  { tab: "agent", label: "Agents" },
  { tab: "tool", label: "Tools" },
  { tab: "gate", label: "Gate" },
  { tab: "log", label: "Logs" },
];

const NODES: Record<FeedKind, string> = { alert: "!", agent: "A", tool: "T", gate: "G", log: "L" };

type Props = {
  items: FeedItem[];
  startedAt: number;
  status: string;
  agents: AgentBar[];
};

export default function ActivityFeed({ items, startedAt, status, agents }: Props) {
  const [tab, setTab] = useState<FeedKind | "all">("all");
  const visible = filterFeed(items, tab);
  const shown = visible.slice(0, FEED_LIMIT);

  return (
    <section className="activity-panel" aria-labelledby="activity-heading">
      <div className="activity-head">
        <div className="activity-title">
          <h2 id="activity-heading">Incident Activity</h2>
          <small role="status">{status}</small>
        </div>
        <div className="feed-tabs" role="group" aria-label="Filter the activity">
          {TABS.map(({ tab: value, label }) => (
            <button
              key={value}
              type="button"
              className={tab === value ? "active" : undefined}
              aria-pressed={tab === value}
              onClick={() => setTab(value)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>
      <ol className="activity-feed" aria-label="Events, newest first">
        {shown.map((item) => (
          <li className="feed-item" key={item.key}>
            <time className="mono" dateTime={new Date(item.at).toISOString()}>
              {Number.isFinite(startedAt) ? clock(item.at, startedAt) : ""}
            </time>
            <span className={`feed-node ${item.kind}`} aria-hidden="true">{NODES[item.kind]}</span>
            <div>
              <span className={`feed-tag ${item.kind}`}>
                {item.kind.toUpperCase()}
                {item.count > 1 && <em className="feed-count"> × {item.count}</em>}
              </span>
              <b>{item.title}</b>
              {item.note && <p className="feed-note">{item.note}</p>}
              {item.body && <p className={item.mono ? "mono" : undefined}>{item.body}</p>}
            </div>
          </li>
        ))}
        {shown.length === 0 && (
          <li className="feed-empty">
            {tab === "all" ? "Nothing yet. Alerts, agent steps and approvals appear here." : "Nothing here yet."}
          </li>
        )}
      </ol>
      {visible.length > FEED_LIMIT && (
        <p className="feed-limit">Showing the latest {FEED_LIMIT} of {visible.length} events.</p>
      )}
      <section className="agents-section" aria-labelledby="agents-heading">
        <h3 className="agents-label" id="agents-heading">AGENTS</h3>
        <div className="agent-statuses">
          {agents.map(({ agent, name, status }) => (
            <span key={agent} className={status === "Working" || status === "Waiting on You" ? "active" : undefined}>
              {name} · <em className={status === "Waiting on You" ? "waiting" : status === "Idle" ? "idle" : status === "Working" ? "working" : undefined}>{status}</em>
            </span>
          ))}
        </div>
      </section>
    </section>
  );
}
