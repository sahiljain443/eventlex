import { NavLink, Route, Routes } from "react-router-dom";
import { useAuth } from "./auth";
import OntologyOverview from "./pages/OntologyOverview";
import OntologyAssets from "./pages/OntologyAssets";
import OntologyAssetDetail from "./pages/OntologyAssetDetail";

function UserChip() {
  const { me, meUnavailable, logout } = useAuth();
  const authMode = String(import.meta.env.VITE_AUTH_MODE ?? "none");
  if (me) {
    return (
      <span className="topbar-meta" title={`role: ${me.role ?? "none"}`}>
        {me.email}
        <button className="ghost" style={{ marginLeft: 8 }} onClick={logout}>Sign out</button>
      </span>
    );
  }
  // No /me (or it's unreachable): show which auth mode the UI is running in
  // instead of an identity we don't have.
  return meUnavailable ? <span className="topbar-meta">auth: {authMode}</span> : null;
}

function TopNav() {
  return (
    <header className="topbar">
      <span className="brand-name">eventlex</span>
      <nav className="nav-group">
        <NavLink to="/" end className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}>
          Overview
        </NavLink>
        <NavLink to="/review" className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}>
          Review
        </NavLink>
      </nav>
      <div className="topbar-spacer" />
      <UserChip />
    </header>
  );
}

export default function App() {
  return (
    <div className="app">
      <TopNav />
      <main className="content">
        <div className="content-narrow">
          <Routes>
            <Route path="/" element={<OntologyOverview />} />
            <Route path="/review" element={<OntologyAssets />} />
            <Route path="/assets/:assetId" element={<OntologyAssetDetail />} />
          </Routes>
        </div>
      </main>
    </div>
  );
}
