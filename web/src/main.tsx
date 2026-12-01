import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./app/App";
import { BUILD_SETTINGS, WorkosProvider, type WorkosSettings } from "./app/authkit";
import { ToastProvider } from "./components/Toast";
import "./styles.css";
import "./app/theme";

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false } } });

/** The server decides the sign-in mode; read it once before mounting so AuthKit starts only when it is in use. */
async function workosSettings(): Promise<WorkosSettings> {
  try {
    const response = await fetch("/api/auth/config");
    if (response.ok) {
      const config = await response.json();
      queryClient.setQueryData(["auth-config"], config);
      if (config.workos?.client_id) {
        return { clientId: config.workos.client_id, redirectUri: config.workos.redirect_uri ?? undefined,
                 devMode: config.workos.dev_mode ?? undefined };
      }
      return config.mode === "oidc" ? BUILD_SETTINGS : { clientId: "" };
    }
  } catch { /* the app shows the API error itself */ }
  return BUILD_SETTINGS;
}

void workosSettings().then((settings) => ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <WorkosProvider settings={settings}>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <ToastProvider>
            <App />
          </ToastProvider>
        </BrowserRouter>
      </QueryClientProvider>
    </WorkosProvider>
  </React.StrictMode>,
));
