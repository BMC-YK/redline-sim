import { useContext } from "react";
import { Navigate, Outlet, useLocation } from "react-router";
import { isLauncherPreview } from "../api/client";
import { FirebaseControls } from "./firebase";

// Every page except Sign-In needs a signed-in user (NFR-10).
export default function RequireSession() {
  const { status, signedIn } = useContext(FirebaseControls);
  const location = useLocation();

  if (isLauncherPreview || (status === "ready" && signedIn)) return <Outlet />;
  if (status === "loading") return <p className="auth-wait" role="status">Checking sign-in…</p>;
  return <Navigate to="/sign-in" replace state={{ from: `${location.pathname}${location.search}` }} />;
}
