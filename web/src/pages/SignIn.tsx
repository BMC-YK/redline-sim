import { useContext, useState } from "react";
import { Navigate, useLocation } from "react-router";
import { FirebaseControls, FirebaseSession } from "../auth/firebase";
import Icon from "../components/Icon";
import Logo from "../components/Logo";

const waveform = [14, 22, 9, 18, 42, 28, 58, 21, 73, 45, 91, 54, 35, 64, 29, 48, 18, 23, 13];

// Only same-app paths are followed after sign-in.
function returnPath(state: unknown): string {
  const from = typeof state === "object" && state !== null && "from" in state ? state.from : null;
  if (typeof from !== "string" || !from.startsWith("/") || from.startsWith("//")) return "/";
  return from.startsWith("/sign-in") ? "/" : from;
}

function cancelled(error: unknown): boolean {
  const code = typeof error === "object" && error !== null && "code" in error ? error.code : null;
  return code === "auth/popup-closed-by-user" || code === "auth/cancelled-popup-request";
}

export default function SignIn() {
  const { status, signedIn, signIn, signOut } = useContext(FirebaseControls);
  const session = useContext(FirebaseSession);
  const location = useLocation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  if (status === "ready" && signedIn && session) {
    return <Navigate to={returnPath(location.state)} replace />;
  }
  const stale = status === "ready" && signedIn && !session;

  async function changeSession() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await (stale ? signOut() : signIn());
    } catch (failure) {
      if (!cancelled(failure)) {
        setError(stale ? "Couldn’t sign out. Try again." : "Couldn’t sign in. Try again.");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="signin ds" id="main">
      <section className="signin-copy">
        <Logo />
        <div className="signin-content">
          <span className="eyebrow">AI INCIDENT RESPONSE TRAINING</span>
          <h1>
            Train for the
            <br />
            <em>unexpected.</em>
          </h1>
          <p>
            Supervise AI responders through production failures. Make high-stakes calls, sharpen
            your instincts, and measure what improves.
          </p>
          {status === "unavailable" ? (
            <p className="signin-message" role="alert">Sign-in is unavailable in this environment.</p>
          ) : (
            <button
              type="button"
              className="google-button"
              disabled={status === "loading" || busy}
              onClick={() => void changeSession()}
            >
              {!stale && (
                <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
                  <path fill="#4285F4" d="M21.6 12.2c0-.7-.1-1.4-.2-2H12v3.9h5.4a4.6 4.6 0 0 1-2 3v2.6h3.3c1.9-1.8 2.9-4.4 2.9-7.5Z" />
                  <path fill="#34A853" d="M12 22c2.7 0 5-.9 6.7-2.3l-3.3-2.6c-.9.6-2.1 1-3.4 1a5.9 5.9 0 0 1-5.5-4.1H3.1v2.7A10 10 0 0 0 12 22Z" />
                  <path fill="#FBBC05" d="M6.5 14a6 6 0 0 1 0-3.8V7.4H3.1a10 10 0 0 0 0 9.2L6.5 14Z" />
                  <path fill="#EA4335" d="M12 6.1c1.5 0 2.8.5 3.9 1.5l2.9-2.8A9.7 9.7 0 0 0 3.1 7.4l3.4 2.7A5.9 5.9 0 0 1 12 6Z" />
                </svg>
              )}
              {status === "loading" && "Checking sign-in…"}
              {status === "ready" && busy && (stale ? "Signing out…" : "Signing in…")}
              {status === "ready" && !busy && (stale ? "Sign out" : "Continue with Google")}
            </button>
          )}
          {stale && (
            <p className="signin-message" role="status">
              Your session couldn’t be refreshed. Check your connection, or sign out and sign in again.
            </p>
          )}
          {error && <p className="signin-message signin-error" role="alert">{error}</p>}
          <p className="sandbox-note">Sandbox only: the store you break is a simulation.</p>
        </div>
        <div className="signin-foot">Built for engineers who carry the pager.</div>
      </section>
      <section className="signin-visual" aria-hidden="true">
        <div className="visual-top">
          <span className="live-mark"><i /> LIVE SIMULATION</span>
          <span className="mono">00:03:12</span>
        </div>
        <div className="incident-signal">
          <span className="signal-label">SIMULATED STORE / CHECKOUT</span>
          <div className="waveform">
            {waveform.map((height, index) => <i key={index} style={{ height: `${height}%` }} />)}
          </div>
          <div className="signal-axis">
            <span>14:02</span>
            <span>14:04</span>
            <span>14:06</span>
            <span>14:08</span>
          </div>
        </div>
        <div className="floating-command">
          <div className="command-head">
            <span><Icon name="terminal" /> REMEDIATION REQUEST</span>
            <b>HIGH RISK</b>
          </div>
          <code>rollback_deployment storefront</code>
          <p>Checkout errors jumped right after the 14:03 deploy. Rolling back should restore it.</p>
          <div>
            <span>DENY</span>
            <span className="approve">APPROVE</span>
          </div>
        </div>
        <div className="visual-caption">
          <span>SUPERVISE</span>
          <i />
          <span>DECIDE</span>
          <i />
          <span>IMPROVE</span>
        </div>
      </section>
    </main>
  );
}
