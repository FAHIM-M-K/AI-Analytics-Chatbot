import type { AuthConfig, UserProfile } from "../types/api";

const AUTH_FLOW_KEY = "finlytics-auth";
const SESSION_KEY = "finlytics-session";

function base64url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
}

function randomToken(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return base64url(bytes);
}

function endpoint(config: AuthConfig, name: string): string {
  return `${config.issuer}/protocol/openid-connect/${name}`;
}

export function decodeJwtProfile(token?: string | null): UserProfile {
  const fallback: UserProfile = {
    name: "Finlytics User",
    username: "employee",
    initials: "FU",
  };
  if (!token) return fallback;
  try {
    const [, payload] = token.split(".");
    if (!payload) return fallback;
    const normalized = payload.replaceAll("-", "+").replaceAll("_", "/");
    const claims = JSON.parse(atob(normalized)) as Record<string, unknown>;
    const rawName =
      (typeof claims.name === "string" && claims.name.trim()) ||
      (typeof claims.preferred_username === "string" && claims.preferred_username.trim()) ||
      (typeof claims.email === "string" && claims.email.split("@")[0]) ||
      "Finlytics User";
    const displayName = rawName.charAt(0).toUpperCase() + rawName.slice(1);
    const username =
      (typeof claims.preferred_username === "string" && claims.preferred_username) ||
      rawName.toLowerCase();
    const email = typeof claims.email === "string" ? claims.email : undefined;
    const parts = displayName.split(/\s+/).filter(Boolean);
    const initials =
      parts.length >= 2
        ? `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase()
        : displayName.slice(0, 2).toUpperCase();
    return { name: displayName, username, email, initials };
  } catch {
    return fallback;
  }
}

export async function startSignIn(config: AuthConfig, silent = false): Promise<never> {
  const verifier = randomToken();
  const state = randomToken();
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  sessionStorage.setItem(AUTH_FLOW_KEY, JSON.stringify({ verifier, state }));
  const params = new URLSearchParams({
    client_id: config.client_id,
    redirect_uri: `${location.origin}/`,
    response_type: "code",
    scope: "openid",
    state,
    code_challenge: base64url(new Uint8Array(digest)),
    code_challenge_method: "S256",
  });
  if (silent) params.set("prompt", "none");
  location.assign(`${endpoint(config, "auth")}?${params}`);
  return new Promise<never>(() => {});
}

export async function completeSignIn(
  config: AuthConfig,
  params: URLSearchParams,
  selectedInvestigation: string | null,
): Promise<{ accessToken: string; idToken: string | null } | null> {
  const rawFlow = sessionStorage.getItem(AUTH_FLOW_KEY);
  const flow = rawFlow ? (JSON.parse(rawFlow) as { verifier: string; state: string }) : null;
  sessionStorage.removeItem(AUTH_FLOW_KEY);

  const resume = new URLSearchParams();
  if (selectedInvestigation) resume.set("investigation", selectedInvestigation);
  history.replaceState(null, "", `/${resume.size ? `?${resume}` : ""}`);

  if (!flow || flow.state !== params.get("state")) {
    throw new Error("Sign-in session expired. Sign in again.");
  }
  if (params.get("error") === "login_required") {
    return null;
  }
  if (params.has("error")) {
    throw new Error("The identity service could not complete sign-in.");
  }

  const code = params.get("code");
  if (!code) {
    throw new Error("Missing authorization code.");
  }

  const response = await fetch(endpoint(config, "token"), {
    method: "POST",
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: config.client_id,
      code,
      redirect_uri: `${location.origin}/`,
      code_verifier: flow.verifier,
    }),
  });
  if (!response.ok) {
    throw new Error("Sign-in failed. Please try again.");
  }
  const tokens = (await response.json()) as { access_token: string; id_token?: string };
  sessionStorage.setItem(SESSION_KEY, "true");
  return {
    accessToken: tokens.access_token,
    idToken: tokens.id_token ?? null,
  };
}

export function hasActiveSessionFlag(): boolean {
  return sessionStorage.getItem(SESSION_KEY) === "true";
}

export function clearSessionFlags(): void {
  sessionStorage.removeItem(SESSION_KEY);
  sessionStorage.removeItem("finlytics-investigation");
}

export function performSignOut(config: AuthConfig, idToken: string | null): void {
  clearSessionFlags();
  const params = new URLSearchParams({
    client_id: config.client_id,
    post_logout_redirect_uri: `${location.origin}/`,
  });
  if (idToken) params.set("id_token_hint", idToken);
  location.assign(`${endpoint(config, "logout")}?${params}`);
}
