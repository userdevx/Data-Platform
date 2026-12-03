// Hash router: maps #/path to a view module's render function.
const routes = new Map();

export function route(path, view) { routes.set(path, view); }

export async function start(root) {
  const render = async () => {
    const path = location.hash.replace(/^#/, "") || "/";
    const view = routes.get(path) || routes.get("/");
    root.replaceChildren(await view());
  };
  window.addEventListener("hashchange", render);
  await render();
}
