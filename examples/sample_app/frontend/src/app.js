export function renderApp(rootElement, pathname) {
  rootElement.innerHTML = `<main><h1>DeployKit Sample SPA</h1><p>Route: ${pathname}</p><pre id="api-version">fetching...</pre></main>`;
  fetch("/api/version/")
    .then((res) => res.json())
    .then((data) => {
      const target = rootElement.querySelector("#api-version");
      if (target) target.textContent = JSON.stringify(data);
    })
    .catch((err) => {
      const target = rootElement.querySelector("#api-version");
      if (target) target.textContent = `error: ${err}`;
    });
}

const root = document.getElementById("root");
if (root) {
  renderApp(root, window.location.pathname);
}
