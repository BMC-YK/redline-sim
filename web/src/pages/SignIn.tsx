import { GoogleAuthProvider, signInWithPopup, signOut } from "@firebase/auth";
import { useContext, useState } from "react";
import { Link } from "react-router";
import { FirebaseControls, FirebaseSession } from "../auth/firebase";

export default function SignIn() {
  const { auth, signedIn, status } = useContext(FirebaseControls);
  const session = useContext(FirebaseSession);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function changeSession() {
    if (!auth || busy) return;
    setBusy(true);
    setError("");
    try {
      if (signedIn) await signOut(auth);
      else await signInWithPopup(auth, new GoogleAuthProvider());
    } catch {
      setError(signedIn ? "Could not sign out. Try again." : "Could not sign in. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <h1>{signedIn ? "Account" : "Sign-In"}</h1>
      {status === "loading" && <p role="status">Checking sign-in…</p>}
      {status === "unavailable" && <p>Sign-in is unavailable in this environment.</p>}
      {status === "ready" && (
        <button type="button" disabled={busy} onClick={() => void changeSession()}>
          {signedIn ? "Sign out" : "Sign in with Google"}
        </button>
      )}
      {busy && <p role="status">{signedIn ? "Signing out…" : "Signing in…"}</p>}
      {signedIn && status === "ready" && !session && (
        <p role="status">Your session could not be refreshed. Check your connection or sign in again.</p>
      )}
      {error && <p role="alert">{error}</p>}
      {session && <p><Link to="/">Open Launcher</Link></p>}
    </section>
  );
}
