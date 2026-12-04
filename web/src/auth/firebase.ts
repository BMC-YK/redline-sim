import { createContext } from "react";

export type Profile = { name: string | null; email: string | null };

const unavailable = () => Promise.reject(new Error("Sign-in is unavailable"));

export const FirebaseSession = createContext<{ uid: string; token: string } | null>(null);

export const FirebaseControls = createContext<{
  status: "loading" | "ready" | "unavailable";
  signedIn: boolean;
  profile: Profile | null;
  signIn: () => Promise<void>;
  signOut: () => Promise<void>;
}>({ status: "loading", signedIn: false, profile: null, signIn: unavailable, signOut: unavailable });
