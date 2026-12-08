// Airflow provides React when it loads a navigation plugin.
const viewerRoot = new URL("../", import.meta.url);
const route = new URL("../plugin/airflow-balancer", viewerRoot).pathname;

function BalancerViewer() {
  const path = window.location.pathname.slice(route.length);
  const endpoint = { "/airflow-balancer/live": "live", "/airflow-balancer/hosts": "hosts" }[path] ?? "";
  const src = new URL(endpoint, viewerRoot);
  src.search = window.location.search;
  src.searchParams.set("embedded", "true");
  return window.React.createElement("iframe", {
    title: "Airflow Balancer Viewer",
    src: src.href,
    sandbox: [
      "allow-same-origin allow-forms allow-downloads",
      endpoint === "live" ? "" : "allow-scripts",
      endpoint === "hosts" ? "" : "allow-top-navigation-by-user-activation",
    ].join(" "),
    style: { width: "100%", height: "100%", border: 0 },
  });
}

globalThis.AirflowPlugin = BalancerViewer;
