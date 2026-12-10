// Cloudflare Worker for the "Run scan now" button.
// The GitHub token stays in a Worker secret named GITHUB_TOKEN.
const REPO = "amarildohoxha/ps5-watcher";
const WORKFLOW = "main.yml";
const REF = "main";
const ALLOWED_ORIGIN = "https://amarildohoxha.github.io";

function cors() {
  return {
    "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Vary": "Origin",
    "Cache-Control": "no-store",
  };
}

function reply(body, status) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...cors(), "Content-Type": "application/json" },
  });
}

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin") || "";

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: cors() });
    }
    if (request.method !== "POST") {
      return reply({ error: "Use POST" }, 405);
    }
    if (origin !== ALLOWED_ORIGIN) {
      return reply({ error: "Origin not allowed" }, 403);
    }
    if (!env.GITHUB_TOKEN) {
      return reply({ error: "Missing GITHUB_TOKEN secret" }, 500);
    }

    const res = await fetch(
      `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GITHUB_TOKEN}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "ps5-watcher-scan-button",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: REF }),
      },
    );

    if (!res.ok) {
      const detail = (await res.text()).slice(0, 300);
      return reply({ error: `GitHub returned ${res.status}`, detail }, 502);
    }
    return reply({ ok: true }, 202);
  },
};
