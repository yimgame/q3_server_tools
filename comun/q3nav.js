// Barra común de Q3 Server Tools. Uso: <script src="/comun/q3nav.js" data-activa="launcher"></script>
// Embebida en un iframe (solapas del panel) no se muestra: el panel ya tiene su barra.
(function () {
  const yo = document.currentScript, activa = yo && yo.dataset.activa;
  let embebido = false;
  try { embebido = window.self !== window.top; } catch (e) { embebido = true; }
  if (embebido) { document.documentElement.classList.add("embebido"); return; }
  const h = location.hostname, p = location.protocol;
  const apps = [["panel", "🖥️ Panel", 3020], ["launcher", "🚀 Launcher", 3010], ["generador", "🗺️ Generador", 5050]];
  const barra = document.createElement("header");
  barra.className = "q3-top";
  barra.innerHTML = `<h1>🎯 <span>Q3</span> Server Tools</h1><nav>` +
    apps.map(([id, t, port]) => `<a href="${p}//${h}:${port}/" class="${id === activa ? "activa" : ""}">${t}</a>`).join("") + `</nav>`;
  const poner = () => document.body.insertBefore(barra, document.body.firstChild);
  document.body ? poner() : document.addEventListener("DOMContentLoaded", poner);
})();
