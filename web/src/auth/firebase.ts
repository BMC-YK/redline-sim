import { createContext } from "react";

// The Firebase sign-in integration supplies the verified session and refreshes its token.
export const FirebaseSession = createContext<{ uid: string; token: string } | null>(null);
