import type { ComponentType } from "react";
import { createBrowserRouter, Link } from "react-router";
import App from "./App";
import RequireSession from "./auth/RequireSession";
import Launcher from "./pages/Launcher";
import SignIn from "./pages/SignIn";

// Screens after the Launcher load on demand, which keeps the first download small.
const page = (load: () => Promise<{ default: ComponentType }>) => async () => ({
  Component: (await load()).default,
});

export const router = createBrowserRouter([
  { path: "sign-in", Component: SignIn },
  {
    Component: RequireSession,
    children: [
      {
        Component: App,
        children: [
          { index: true, Component: Launcher },
          { path: "runs", lazy: page(() => import("./pages/RunHistory")) },
          { path: "runs/:runId", lazy: page(() => import("./pages/LiveConsole")) },
          { path: "runs/:runId/debrief", lazy: page(() => import("./pages/Debrief")) },
          { path: "benchmark", lazy: page(() => import("./pages/Benchmark")) },
          {
            path: "*",
            element: (
              <div className="ds page-title">
                <div>
                  <h1>Page Not Found</h1>
                  <p><Link to="/">Back to the Launcher</Link></p>
                </div>
              </div>
            ),
          },
        ],
      },
    ],
  },
]);
