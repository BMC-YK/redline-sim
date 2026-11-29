import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";
import { launcherPreview } from "./dev/launcherPreview";

export default defineConfig(({ command, mode, isPreview }) => {
  const env = loadEnv(mode, ".", "");
  const useLauncherPreview = command === "serve" && !isPreview && mode === "launcher-preview";
  return {
    plugins: [react(), ...(useLauncherPreview ? [launcherPreview()] : [])],
    define: {
      __LAUNCHER_PREVIEW__: JSON.stringify(useLauncherPreview),
    },
    server: {
      proxy: useLauncherPreview ? undefined : {
        "^/api/": {
          target: env.CONTROL_PLANE_URL || "http://127.0.0.1:8000",
          rewrite: (path) => path.slice("/api".length),
        },
      },
    },
  };
});
