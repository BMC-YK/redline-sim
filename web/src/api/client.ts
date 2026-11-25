import createClient from "openapi-fetch";
import type { paths } from "./schema";

const api = createClient<paths>({
  baseUrl: import.meta.env.VITE_API_BASE_URL || "/api",
});

export async function checkControlPlane(signal: AbortSignal): Promise<void> {
  const { data, response } = await api.GET("/health", { signal });
  if (!response.ok || data?.status !== "ok") {
    throw new Error("Invalid control plane health response");
  }
}