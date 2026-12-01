import type { SupabaseClient } from "@supabase/supabase-js";

export const PRODUCTION_BACKEND_URL = "https://api.chatty.personaliai.com";

// This module is also bundled into the standalone Shadow-DOM widget through
// the shared voice preview surface. `process` is not a browser global, so the
// environment lookup must be guarded for that bundle while remaining usable
// by the Next.js dashboard build.
const configuredBackendUrl =
  typeof process !== "undefined" ? process.env?.NEXT_PUBLIC_BACKEND_URL?.trim() : undefined;

export const BACKEND_URL = (configuredBackendUrl || PRODUCTION_BACKEND_URL).replace(/\/+$/, "");

export function backendUrl(path: string): string {
  return `${BACKEND_URL}${path}`;
}

/**
 * Authenticated dashboard-to-API transport.
 *
 * Keeping token attachment and refresh behavior here prevents individual
 * dashboard features from subtly diverging in their authorization behavior.
 * Never silently falls back to PRODUCTION_BACKEND_URL when a custom
 * NEXT_PUBLIC_BACKEND_URL is explicitly configured and fails at the network layer.
 */
export async function fetchBackend(path: string, options?: RequestInit): Promise<Response>;
export async function fetchBackend(supabase: SupabaseClient, path: string, options?: RequestInit): Promise<Response>;
export async function fetchBackend(
  supabaseOrPath: SupabaseClient | string,
  pathOrOptions?: string | RequestInit,
  maybeOptions: RequestInit = {},
): Promise<Response> {
  const supabase = typeof supabaseOrPath === "string" ? null : supabaseOrPath;
  const path = typeof supabaseOrPath === "string" ? supabaseOrPath : (pathOrOptions as string);
  const options =
    typeof supabaseOrPath === "string"
      ? ((pathOrOptions as RequestInit | undefined) ?? {})
      : maybeOptions;

  if (!supabase) throw new Error("Supabase client is required for authenticated backend calls");

  const { data } = await supabase.auth.getSession();
  let accessToken = data.session?.access_token;

  // A browser can retain an expired access token while Supabase's refresh
  // listener is still catching up (especially after a key rotation or a tab
  // restored from sleep). Do not send a request without first using the
  // session that is already available to the client.
  const sendRequest = (token?: string) => {
    const headers = new Headers(options.headers);
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const isFormData = typeof FormData !== "undefined" && options.body instanceof FormData;
    if (options.body && !isFormData && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    return fetch(`${BACKEND_URL}${path}`, { ...options, headers });
  };

  let response = await sendRequest(accessToken);

  // Refresh exactly once after an authorization failure. A 401 means the
  // request was rejected before application work, so retrying the same
  // request with a newly issued token is safe for dashboard reads and writes.
  // ReadableStream bodies cannot be replayed; leave those responses alone.
  const body = options.body;
  const canReplayBody = !(body && typeof body === "object" && "getReader" in body);
  if (response.status === 401 && canReplayBody) {
    try {
      const refreshed = await supabase.auth.refreshSession();
      const refreshedToken = refreshed.data.session?.access_token;
      if (refreshedToken && refreshedToken !== accessToken) {
        accessToken = refreshedToken;
        response = await sendRequest(accessToken);
      }
    } catch {
      // Return the original 401. The caller can surface the normal
      // authentication error instead of masking it with a refresh failure.
    }
  }

  return response;
}
