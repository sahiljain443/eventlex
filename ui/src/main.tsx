import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { AuthProvider, LoginCallback } from "./auth";
import "./styles/tokens.css";
import "./styles/ui.css";
import "./styles/ontology.css";

const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 15_000 } } });

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={qc}>
      <BrowserRouter>
        <Routes>
          {/* OIDC redirect target lives OUTSIDE AuthProvider: the provider
              starts a sign-in redirect for unauthenticated users, which would
              race the code exchange happening on this route. */}
          <Route path="/login/callback" element={<LoginCallback />} />
          <Route
            path="*"
            element={
              <AuthProvider>
                <App />
              </AuthProvider>
            }
          />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
);
