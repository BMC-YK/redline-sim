import { Link, Outlet, useMatch } from "react-router";
import AccountMenu from "./components/AccountMenu";
import Logo from "./components/Logo";
import { useRunLock } from "./hooks/useRunLock";

export default function App() {
  const activeRun = useRunLock();
  const onConsole = useMatch("/runs/:runId") !== null;

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main">Skip to Content</a>
      <header className="topbar ds">
        {activeRun === null ? (
          <Link className="brand-button" to="/" aria-label="Redline home">
            <Logo />
          </Link>
        ) : (
          <span className="brand-button" aria-label="Redline">
            <Logo />
          </span>
        )}
        <div className="top-actions">
          {activeRun !== null && (
            <span className="run-lock" role="status">
              <span aria-hidden="true" /> Run in Progress · Navigation Locked
            </span>
          )}
          <AccountMenu />
        </div>
      </header>
      <main id="main" className={onConsole ? "page page-console" : "page"} tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
