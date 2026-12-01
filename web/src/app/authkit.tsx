import { AuthKitProvider, useAuth } from "@workos-inc/authkit-react";
import { createContext, useContext } from "react";

/** WorkOS AuthKit, the identity provider when the API runs with AUTH_MODE=oidc and WORKOS_CLIENT_ID set.
 *  The server's /api/auth/config supplies the client ID at runtime; VITE_WORKOS_* is a fallback for `vite` dev. */
export interface WorkosSettings { clientId: string; redirectUri?: string; devMode?: boolean }

export const BUILD_SETTINGS: WorkosSettings = {
  clientId: import.meta.env.VITE_WORKOS_CLIENT_ID ?? "",
  redirectUri: import.meta.env.VITE_WORKOS_REDIRECT_URI || undefined,
};

/** Path AuthKit returns to after sign-in; the provider consumes the code there, then the app sends the user home. */
export const CALLBACK_PATH = "/callback";

/** `enabled` is false when this deployment does not sign in through WorkOS. */
type Workos = Pick<ReturnType<typeof useAuth>, "user" | "isLoading" | "getAccessToken" | "signIn" | "signOut">
  & { enabled: boolean };

const SIGNED_OUT: Workos = {
  enabled: false, user: null, isLoading: false,
  getAccessToken: () => Promise.reject(new Error("WorkOS sign-in is not configured")),
  signIn: () => Promise.reject(new Error("WorkOS sign-in is not configured")),
  signOut: () => undefined,
} as unknown as Workos;

const WorkosContext = createContext<Workos>(SIGNED_OUT);

/** AuthKit state, or a signed-out stand-in when this deployment does not use WorkOS. */
export const useWorkos = () => useContext(WorkosContext);

function Bridge({ children }: { children: React.ReactNode }) {
  return <WorkosContext.Provider value={{ ...useAuth(), enabled: true }}>{children}</WorkosContext.Provider>;
}

/** Mounts AuthKit only when a client ID is configured, so other sign-in modes make no WorkOS requests. */
export function WorkosProvider({ settings, children }: { settings: WorkosSettings; children: React.ReactNode }) {
  if (!settings.clientId) return <>{children}</>;
  return (
    <AuthKitProvider clientId={settings.clientId} redirectUri={settings.redirectUri} devMode={settings.devMode}>
      <Bridge>{children}</Bridge>
    </AuthKitProvider>
  );
}
