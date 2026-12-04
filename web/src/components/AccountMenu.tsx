import { useContext, useEffect, useRef, useState } from "react";
import { FirebaseControls } from "../auth/firebase";
import Icon from "./Icon";

function initials(label: string): string {
  const words = label.split(/[\s@._-]+/).filter(Boolean);
  return words.slice(0, 2).map((word) => word[0]).join("").toUpperCase() || "?";
}

export default function AccountMenu() {
  const { signedIn, profile, signOut } = useContext(FirebaseControls);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    function closeOutside(event: PointerEvent) {
      if (!container.current?.contains(event.target as Node)) setOpen(false);
    }
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      setOpen(false);
      toggle.current?.focus();
    }
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [open]);

  if (!signedIn) return null;
  const label = profile?.name || profile?.email || "Account";

  async function leave() {
    setBusy(true);
    setError(false);
    try {
      await signOut();
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="account" ref={container}>
      <button
        ref={toggle}
        type="button"
        className="avatar"
        aria-label={`Account: ${label}`}
        aria-expanded={open}
        aria-controls="account-menu"
        onClick={() => setOpen((previous) => !previous)}
      >
        {initials(label)}
      </button>
      {open && (
        <div className="account-menu" id="account-menu">
          <b>{profile?.name || "Signed in"}</b>
          {profile?.email && <small>{profile.email}</small>}
          <button type="button" className="secondary" disabled={busy} onClick={() => void leave()}>
            <Icon name="logout" /> {busy ? "Signing out…" : "Sign out"}
          </button>
          {error && <p role="alert">Couldn’t sign out. Try again.</p>}
        </div>
      )}
    </div>
  );
}
