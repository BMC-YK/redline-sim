import type { Plugin } from "vite";

const scenarios = [
  { id: 1, title: "Checkout Errors Spike", difficulty: "medium" },
  { id: 2, title: "Everything Is Slow", difficulty: "hard" },
  { id: 3, title: "After the Afternoon Deploy", difficulty: "easy" },
];

export function launcherPreview(): Plugin {
  // One simulated run at a time, like the real environment lock.
  let activeRun: number | null = null;
  let nextRun = 1;
  return {
    name: "launcher-preview",
    apply: "serve",
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const path = request.url?.split("?")[0];
        const route = `${request.method} ${path}`;

        switch (route) {
          case "GET /api/scenarios":
            response.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            response.end(JSON.stringify(scenarios));
            break;
          case "POST /api/runs":
            request.resume();
            if (activeRun !== null) {
              response.writeHead(409, { "Cache-Control": "no-store" });
              response.end();
              break;
            }
            activeRun = nextRun++;
            response.writeHead(201, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            response.end(JSON.stringify({ id: activeRun }));
            break;
          case "GET /api/runs/active":
            response.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            response.end(JSON.stringify(activeRun === null ? null : { id: activeRun }));
            break;
          case `POST /api/runs/${activeRun}/stop`: {
            request.resume();
            const stopped = activeRun;
            setTimeout(() => {
              if (activeRun === stopped) activeRun = null;
            }, 2000);
            response.writeHead(202, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            response.end(JSON.stringify({ id: stopped, phase: "stopping" }));
            break;
          }
          case "POST /api/environment/reset":
            request.resume();
            response.writeHead(204, { "Cache-Control": "no-store" });
            response.end();
            break;
          default:
            if (path === "/api" || path?.startsWith("/api/")) {
              response.writeHead(404, { "Cache-Control": "no-store" });
              response.end();
            } else {
              next();
            }
        }
      });
    },
  };
}
