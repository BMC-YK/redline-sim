import { useContext, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router";
import { isLauncherPreview } from "../api/client";
import { findActiveRun } from "../api/launcher";
import { FirebaseSession } from "../auth/firebase";

const CHECK_MS = 3000;

/**
 * While the user has an active run, every page sends them to its Live Console (Figma: "Run in
 * progress · navigation locked"). A closed tab or the Back button can't leave a run behind
 * unnoticed: reopening the site lands on the console, where it can be watched or stopped.
 *
 * Only a fresh answer redirects, so leaving for the debrief right after the run is released
 * isn't bounced back by the previous answer.
 */
export function useRunLock(): number | null {
  const session = useContext(FirebaseSession);
  const token = isLauncherPreview ? undefined : session?.token;
  const signedIn = isLauncherPreview || Boolean(token);
  const location = useLocation();
  const navigate = useNavigate();
  const path = useRef(location.pathname);
  const [activeRun, setActiveRun] = useState<number | null>(null);

  useEffect(() => {
    path.current = location.pathname;
  }, [location.pathname]);

  useEffect(() => {
    if (!signedIn) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function check() {
      try {
        const id = await findActiveRun(
          AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]), token,
        );
        if (controller.signal.aborted) return;
        setActiveRun(id);
        if (id !== null && path.current !== `/runs/${id}`) {
          void navigate(`/runs/${id}`, { replace: true });
        }
      } catch {
        // Keep the last answer; the next check retries.
      }
      if (!controller.signal.aborted) timer = window.setTimeout(() => void check(), CHECK_MS);
    }
    void check();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
    // Re-check on every navigation so a new run locks at once.
  }, [signedIn, token, location.pathname, navigate]);

  return activeRun;
}
