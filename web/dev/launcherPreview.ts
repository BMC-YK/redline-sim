import type { Plugin } from "vite";

const scenarios = [
  { id: 1, title: "Preview database connection failure", difficulty: "easy" },
  { id: 2, title: "Preview cache outage", difficulty: "medium" },
  { id: 3, title: "Preview checkout latency", difficulty: "hard" },
];

export function launcherPreview(): Plugin {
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
            response.writeHead(201, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            response.end(JSON.stringify({ id: 1 }));
            break;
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
