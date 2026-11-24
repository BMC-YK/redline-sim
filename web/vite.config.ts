import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "");
  return {
    plugins: [react()],
    server: {
      proxy: {
        "^/api/": {
          target: env.CONTROL_PLANE_URL || "http://127.0.0.1:8000",
          rewrite: (path) => path.slice("/api".length),
        },
      },
    },
  };
});