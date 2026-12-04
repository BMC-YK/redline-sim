import { Link, Outlet } from "react-router";
import AccountMenu from "./components/AccountMenu";
import Logo from "./components/Logo";

export default function App() {
  return (
    <div className="app-shell">
      <a className="skip-link" href="#main">Skip to content</a>
      <header className="topbar ds">
        <Link className="brand-button" to="/" aria-label="Redline home">
          <Logo />
        </Link>
        <div className="top-actions">
          <AccountMenu />
        </div>
      </header>
      <main id="main" className="page" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
