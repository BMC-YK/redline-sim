import { getApps, initializeApp, type FirebaseOptions } from "@firebase/app";
import { getAuth, onIdTokenChanged, type Auth, type User } from "@firebase/auth";
import { useEffect, useState, type ReactNode } from "react";
import { isLauncherPreview } from "../api/client";
import { FirebaseControls, FirebaseSession } from "./firebase";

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

async function browserAuth(signal: AbortSignal): Promise<Auth> {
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
  signal.throwIfAborted();
  const options = firebaseOptions(config);
  const app = getApps().find(({ name }) => name === "redline") ?? initializeApp(options, "redline");
  return getAuth(app);
}

export default function FirebaseProvider({ children }: { children: ReactNode }) {
  const [auth, setAuth] = useState<Auth | null>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "unavailable">(
    isLauncherPreview ? "unavailable" : "loading",
  );
  const [signedIn, setSignedIn] = useState(false);
  const [session, setSession] = useState<{ uid: string; token: string } | null>(null);

  useEffect(() => {
    if (isLauncherPreview) return;
    const controller = new AbortController();
    let unsubscribe: (() => void) | undefined;
    let client: Auth | undefined;
    let generation = 0;

    async function update(user: User | null) {
      if (controller.signal.aborted || client?.currentUser !== user) return;
      const attempt = ++generation;
      setSignedIn(user !== null);
      setSession((previous) => previous?.uid === user?.uid ? previous : null);
      try {
        const token = user ? await user.getIdToken() : null;
        if (controller.signal.aborted || attempt !== generation || client?.currentUser !== user) return;
        setSession(user && token ? { uid: user.uid, token } : null);
        setStatus("ready");
      } catch {
        if (controller.signal.aborted || attempt !== generation || client?.currentUser !== user) return;
        setSession(null);
        setStatus("ready");
      }
    }

    function refresh() {
      if (client?.currentUser) void update(client.currentUser);
    }

    void browserAuth(controller.signal).then((instance) => {
      if (controller.signal.aborted) return;
      client = instance;
      setAuth(instance);
      unsubscribe = onIdTokenChanged(instance, (user) => void update(user));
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

  return (
    <FirebaseControls.Provider value={{ auth, status, signedIn }}>
      <FirebaseSession.Provider value={session}>{children}</FirebaseSession.Provider>
    </FirebaseControls.Provider>
  );
}
