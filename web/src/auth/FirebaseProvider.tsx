import type { FirebaseOptions } from "@firebase/app";
import type { Auth, User } from "@firebase/auth";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { isLauncherPreview } from "../api/client";
import { FirebaseControls, FirebaseSession, type Profile } from "./firebase";

type AuthSdk = typeof import("@firebase/auth");
type Client = { auth: Auth; sdk: AuthSdk };

function firebaseOptions(value: unknown): FirebaseOptions {
  if (!value || typeof value !== "object") throw new Error("Missing Firebase configuration");
  const { apiKey, authDomain, projectId } = value as Record<string, unknown>;
  if (
    typeof apiKey !== "string" || !apiKey.trim() ||
    typeof authDomain !== "string" || !authDomain.trim() ||
    typeof projectId !== "string" || !projectId.trim()
  ) throw new Error("Incomplete Firebase configuration");
  return { apiKey: apiKey.trim(), authDomain: authDomain.trim(), projectId: projectId.trim() };
}

// The Firebase SDK loads as its own chunk, in parallel with the hosting config.
async function browserAuth(signal: AbortSignal): Promise<Client> {
  const modules = Promise.all([import("@firebase/app"), import("@firebase/auth")]);
  modules.catch(() => undefined);
  const local = {
    apiKey: import.meta.env.VITE_FIREBASE_API_KEY,
    authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN,
    projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID,
  };
  let config: unknown = local;
  if (import.meta.env.PROD && !Object.values(local).some(Boolean)) {
    const response = await fetch("/__/firebase/init.json", {
      redirect: "error",
      signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
    });
    if (!response.ok) throw new Error("Firebase configuration unavailable");
    config = await response.json();
  }
  const options = firebaseOptions(config);
  const [{ getApps, initializeApp }, sdk] = await modules;
  signal.throwIfAborted();
  const app = getApps().find(({ name }) => name === "redline") ?? initializeApp(options, "redline");
  return { auth: sdk.getAuth(app), sdk };
}

export default function FirebaseProvider({ children }: { children: ReactNode }) {
  const [client, setClient] = useState<Client | null>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "unavailable">(
    isLauncherPreview ? "unavailable" : "loading",
  );
  const [signedIn, setSignedIn] = useState(false);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [session, setSession] = useState<{ uid: string; token: string } | null>(null);

  useEffect(() => {
    if (isLauncherPreview) return;
    const controller = new AbortController();
    let unsubscribe: (() => void) | undefined;
    let auth: Auth | undefined;
    let generation = 0;

    async function update(user: User | null) {
      if (controller.signal.aborted || auth?.currentUser !== user) return;
      const attempt = ++generation;
      setSignedIn(user !== null);
      setProfile(user ? { name: user.displayName, email: user.email } : null);
      setSession((previous) => previous?.uid === user?.uid ? previous : null);
      try {
        const token = user ? await user.getIdToken() : null;
        if (controller.signal.aborted || attempt !== generation || auth?.currentUser !== user) return;
        setSession(user && token ? { uid: user.uid, token } : null);
        setStatus("ready");
      } catch {
        if (controller.signal.aborted || attempt !== generation || auth?.currentUser !== user) return;
        setSession(null);
        setStatus("ready");
      }
    }

    function refresh() {
      if (auth?.currentUser) void update(auth.currentUser);
    }

    void browserAuth(controller.signal).then((loaded) => {
      if (controller.signal.aborted) return;
      auth = loaded.auth;
      setClient(loaded);
      unsubscribe = loaded.sdk.onIdTokenChanged(loaded.auth, (user) => void update(user));
    }).catch(() => {
      if (!controller.signal.aborted) setStatus("unavailable");
    });
    const timer = window.setInterval(refresh, 60_000);
    window.addEventListener("focus", refresh);
    window.addEventListener("online", refresh);
    return () => {
      controller.abort();
      unsubscribe?.();
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      window.removeEventListener("online", refresh);
    };
  }, []);

  // signInWithPopup runs synchronously in the click handler so browsers don't block the popup.
  const signIn = useCallback(async () => {
    if (!client) throw new Error("Sign-in is unavailable");
    await client.sdk.signInWithPopup(client.auth, new client.sdk.GoogleAuthProvider());
  }, [client]);
  const signOut = useCallback(async () => {
    if (!client) throw new Error("Sign-in is unavailable");
    await client.sdk.signOut(client.auth);
  }, [client]);
  const controls = useMemo(
    () => ({ status, signedIn, profile, signIn, signOut }),
    [status, signedIn, profile, signIn, signOut],
  );

  return (
    <FirebaseControls.Provider value={controls}>
      <FirebaseSession.Provider value={session}>{children}</FirebaseSession.Provider>
    </FirebaseControls.Provider>
  );
}
