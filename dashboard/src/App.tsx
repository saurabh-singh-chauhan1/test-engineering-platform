import { useEffect, useState } from "react";
import { SOURCE_URL, STATIC, Unauthorized, api, token } from "./api";
import { Button, CanAct, ToastProvider } from "./components";
import * as I from "./icons";
import { Login, Repo, Repos, Run } from "./pages";

// Hash routes: #/ · #/repos/:id · #/runs/:id. GitHub sign-in lands on #token=<jwt>.
function useRoute() {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const on = () => { setHash(window.location.hash); window.scrollTo(0, 0); };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return hash.replace(/^#/, "") || "/";
}

export default function App() {
  const route = useRoute();
  const [me, setMe] = useState<{ id?: number; name: string; role: string } | null>(null);
  const [needLogin, setNeedLogin] = useState(false);

  useEffect(() => {
    if (route.startsWith("token=")) {
      token.set(route.slice(6));
      window.location.hash = "#/";
    }
  }, [route]);

  const check = () => {
    api("/me").then((u) => { setMe(u); setNeedLogin(false); }).catch((e) => {
      if (e instanceof Unauthorized) setNeedLogin(true);
    });
  };
  useEffect(check, []);

  const guest = me?.id === -1;  // public demo, not signed in
  const parts = route.split("/").filter(Boolean);
  let page = <Repos />;
  let title = "Repositories";
  if (parts[0] === "repos" && parts[1]) { page = <Repo id={parts[1]} />; title = "Repository"; }
  if (parts[0] === "runs" && parts[1]) { page = <Run id={parts[1]} />; title = `Run ${parts[1]}`; }
  useEffect(() => { document.title = `${needLogin ? "Sign in" : title} · Test Engineering Platform`; }, [title, needLogin]);

  return (
    <ToastProvider>
      <header className="appbar">
        <a className="brand" href="#/">
          <span className="mark"><I.Flask size={18} /></span>
          <span>Test Engineering<small>Autonomous testing platform</small></span>
        </a>
        {!needLogin && (
          <nav aria-label="Main">
            <a href="#/" className="active">Repositories</a>
          </nav>
        )}
        {guest && !needLogin && (
          <div className="user">
            <span className="pill info" title={STATIC ? "Real runs, saved as a static page: nothing can be started here" : "Browse everything; starting runs needs an API key"}>Read-only demo</span>
            {STATIC
              ? SOURCE_URL && <a className="btn sm" href={SOURCE_URL} target="_blank" rel="noreferrer"><I.Github size={14} /> View source</a>
              : <Button size="sm" onClick={() => setNeedLogin(true)}>Sign in</Button>}
          </div>
        )}
        {me && !guest && !needLogin && (
          <div className="user">
            <span className="avatar" aria-hidden>{me.name.slice(0, 1).toUpperCase()}</span>
            <span className="who"><div className="name">{me.name}</div><div className="role">{me.role}</div></span>
            {me.id !== 0 && (
              <Button variant="ghost" size="sm" icon={<I.LogOut size={14} />}
                onClick={() => { token.clear(); setMe(null); setNeedLogin(true); check(); }}>Sign out</Button>
            )}
          </div>
        )}
      </header>
      <CanAct.Provider value={me?.role !== "viewer"}>
        {needLogin ? <Login onDone={check} onCancel={guest ? () => setNeedLogin(false) : undefined} /> : page}
      </CanAct.Provider>
    </ToastProvider>
  );
}
