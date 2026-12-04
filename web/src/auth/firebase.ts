import { createContext } from "react";
import type { Auth } from "@firebase/auth";

export const FirebaseSession = createContext<{ uid: string; token: string } | null>(null);

export const FirebaseControls = createContext<{
  auth: Auth | null;
  status: "loading" | "ready" | "unavailable";
  signedIn: boolean;
}>({ auth: null, status: "loading", signedIn: false });
