import { useEffect, useState } from "react";
import { Unauthorized, api, token } from "./api";
import { Login, Repo, Repos, Run } from "./pages";

// Hash routes: #/ · #/repos/:id · #/runs/:id. GitHub sign-in lands on #token=<jwt>.
function useRoute() {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const on = () => setHash(window.location.hash);
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return hash.replace(/^#/, "") || "/";
}

export default function App() {
  const route = useRoute();
  const [me, setMe] = useState<{ name: string; role: string } | null>(null);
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

  const parts = route.split("/").filter(Boolean);
  let page = <Repos />;
  if (parts[0] === "repos" && parts[1]) page = <Repo id={parts[1]} />;
  if (parts[0] === "runs" && parts[1]) page = <Run id={parts[1]} />;

  return (
    <>
      <header className="top">
        <a className="brand" href="#/">🧪 Test Engineering Platform</a>
        {me && (
          <span className="who">{me.name} · {me.role}{" "}
            <button onClick={() => { token.clear(); setMe(null); setNeedLogin(true); }}>Sign out</button></span>
        )}
      </header>
      {needLogin ? <Login onDone={check} /> : page}
    </>
  );
}
