import { createBrowserRouter, Link } from "react-router";
import App from "./App";
import Benchmark from "./pages/Benchmark";
import Debrief from "./pages/Debrief";
import Launcher from "./pages/Launcher";
import LiveConsole from "./pages/LiveConsole";
import RunHistory from "./pages/RunHistory";
import SignIn from "./pages/SignIn";

export const router = createBrowserRouter([
  {
    Component: App,
    children: [
      { index: true, Component: Launcher },
      { path: "sign-in", Component: SignIn },
      { path: "runs", Component: RunHistory },
      { path: "runs/:runId", Component: LiveConsole },
      { path: "runs/:runId/debrief", Component: Debrief },
      { path: "benchmark", Component: Benchmark },
      {
        path: "*",
        element: (
          <>
            <h1>Page not found</h1>
            <Link to="/">Back to Launcher</Link>
          </>
        ),
      },
    ],
  },
]);