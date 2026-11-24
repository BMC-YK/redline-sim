import { Link, NavLink, Outlet } from "react-router";

export default function App() {
  return (
    <>
      <a className="skip-link" href="#main">Skip to content</a>
      <header className="site-header">
        <div className="frame">
          <Link className="brand" to="/">Redline Sim</Link>
          <nav aria-label="Main navigation">
            <NavLink to="/" end>Launcher</NavLink>
            <NavLink to="/runs" end>Run History</NavLink>
            <NavLink to="/benchmark">Benchmark</NavLink>
            <NavLink to="/sign-in">Sign-In</NavLink>
          </nav>
        </div>
      </header>
      <main id="main" className="frame" tabIndex={-1}>
        <Outlet />
      </main>
    </>
  );
}