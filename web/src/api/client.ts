import createClient from "openapi-fetch";
import type { paths } from "./schema";

declare const __LAUNCHER_PREVIEW__: boolean;

export const isLauncherPreview = __LAUNCHER_PREVIEW__;
export const apiBaseUrl = (
  (isLauncherPreview ? undefined : import.meta.env.VITE_API_BASE_URL) || "/api"
).replace(/\/+$/, "");

export const api = createClient<paths>({ baseUrl: apiBaseUrl });

export async function checkControlPlane(signal: AbortSignal): Promise<void> {
  const { data, response } = await api.GET("/health", { signal });
  if (!response.ok || data?.status !== "ok") {
    throw new Error("Invalid control plane health response");
  }
}
