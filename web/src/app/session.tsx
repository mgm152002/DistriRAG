import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useWorkos } from "./authkit";
import { createContext, useContext, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, postJson, session, setAccessTokenSource } from "../api/client";
import type { Hospital, Me, Persona } from "../api/types";

interface AuthConfig {
  mode: "local" | "header" | "oidc"; registration_enabled: boolean; demo_accounts: Persona[]; hospital?: Hospital;
  workos?: { client_id: string; redirect_uri: string | null; dev_mode?: boolean } | null;
  oauth?: { id: string; label: string; start: string }[];
}
interface SessionValue {
  me: Me | null; loading: boolean; config?: AuthConfig;
  /** Why the API refused the signed-in identity, e.g. an AuthKit user the server doesn't accept. */
  error?: unknown;
  signIn: (userId: string) => Promise<void>; signOut: () => Promise<void>;
  login: (email: string, password: string) => Promise<void>;
  register: (name: string, email: string, password: string) => Promise<void>;
}
const noop = async () => {};
const SessionContext = createContext<SessionValue>({ me: null, loading: false, signIn: noop, signOut: noop,
                                                  login: noop, register: noop });

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [userId, setUserId] = useState(session.get());
  const [authGeneration, setAuthGeneration] = useState(0);
  const client = useQueryClient();
  const navigate = useNavigate();
  // A new identity starts at its own home page: the previous person's URL (a private conversation, an admin page)
  // must not be reopened under the next account.
  const home = () => navigate("/", { replace: true });
  const workos = useWorkos();
  const config = useQuery({ queryKey: ["auth-config"], queryFn: () => api<AuthConfig>("/api/auth/config"), staleTime: Infinity });
  const mode = config.data?.mode;
  const oidcUser = mode === "oidc" && workos.enabled ? workos.user : null;
  // Set during render, not in an effect, so the first /api/me request already carries the AuthKit token.
  setAccessTokenSource(oidcUser ? workos.getAccessToken : null);
  // With WorkOS, ask only once AuthKit has a user; other OIDC set-ups send their token without the browser's help.
  const asking = mode === "local" || (mode === "oidc" && (!workos.enabled || !!oidcUser)) || (mode === "header" && !!userId);
  const query = useQuery({ queryKey: ["me", userId, oidcUser?.id, authGeneration], queryFn: () => api<Me>("/api/me"),
                           enabled: asking, retry: false });
  const clearPrivate = () => client.removeQueries({ predicate: (q) => q.queryKey[0] !== "auth-config" });
  const authenticated = (id: string) => { session.clear(); clearPrivate(); home(); setUserId(id); setAuthGeneration((n) => n+1); };
  const value: SessionValue = {
    me: asking ? query.data ?? null : null,
    loading: config.isLoading || (mode === "oidc" && workos.enabled && workos.isLoading) || (asking && query.isLoading), config: config.data,
    error: asking ? query.error : null,
    signIn: async (id) => {
      if (mode === "local") { await postJson(`/api/auth/demo/${id}`, {}); authenticated(id); }
      else { session.set(id); clearPrivate(); home(); setUserId(id); }
    },
    signOut: async () => {
      if (mode === "oidc" && workos.user) {
        clearPrivate();
        // Ends the AuthKit session, then WorkOS returns the browser to the dashboard's Sign-out URI.
        try { workos.signOut(); return; } catch { /* no AuthKit session left: fall through to a local sign-out */ }
      }
      if (mode === "local") await postJson("/api/auth/logout", {});
      session.clear(); clearPrivate(); home(); setUserId(null); setAuthGeneration((n) => n+1);
    },
    login: async (email, password) => {
      const result = await postJson<{ user_id: string }>("/api/auth/login", { email, password });
      authenticated(result.user_id);
    },
    register: async (name, email, password) => {
      const result = await postJson<{ user_id: string }>("/api/auth/register", { name, email, password });
      authenticated(result.user_id);
    },
  };
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export const useSession = () => useContext(SessionContext);

export const AREAS = {
  admin: { label: "Admin panel", path: "/admin", groups: ["doc-admins", "compliance"] },
  search: { label: "Search", path: "/search", groups: ["all-staff"] },
  assistant: { label: "Assistant", path: "/assistant", groups: ["all-staff"] },
  library: { label: "Library", path: "/library", groups: ["doc-admins"] },
  compliance: { label: "Compliance", path: "/compliance", groups: ["compliance"] },
  operations: { label: "Operations", path: "/ops", groups: ["operators", "doc-admins"] },
  settings: { label: "Settings", path: "/settings", groups: ["all-staff", "operators", "doc-admins", "compliance"] },
} as const;
export type Area = keyof typeof AREAS;

/** The hospital name to show: from the signed-in profile, else the public sign-in config. */
export function useHospital(): Hospital | undefined {
  const { me, config } = useSession();
  return me?.hospital ?? config?.hospital;
}

export function canUse(me: Me | null, area: Area) {
  return !!me && AREAS[area].groups.some((g) => me.groups.includes(g));
}

export function homeFor(me: Me): string {
  if (canUse(me, "admin")) return "/admin";
  if (canUse(me, "search")) return "/search";
  return "/ops";
}
