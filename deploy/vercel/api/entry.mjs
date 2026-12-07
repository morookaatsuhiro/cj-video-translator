import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { getVercelOidcToken } from "@vercel/oidc";

const title = "中日视频翻译工作室";
const layout = (content) => `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;min-height:100svh;display:grid;place-items:center;background:#15191d;color:#f7f5f0;font:16px/1.65 system-ui,sans-serif}main{width:min(92vw,28rem);padding:2rem}h1{font-size:1.75rem;margin:0 0 1.6rem}label,input,button{display:block;width:100%}input,button{border-radius:.5rem;font:inherit;padding:.7rem .9rem}input{background:#20272c;border:1px solid #697880;color:inherit;margin:.4rem 0 1rem}button{background:#a1e8cd;color:#10251d;border:0;font-weight:650;cursor:pointer}p{color:#c6d3d3}button:disabled{opacity:.7}</style><main><h1>${title}</h1>${content}</main></html>`;
const login = (error = "") => layout(`${error}<form method="post" action="/"><label for="password">私人访问密码</label><input id="password" name="password" type="password" autocomplete="current-password" required><button>进入工作室</button></form>`);
const digest = (value) => createHash("sha256").update(value).digest();
const hmac = (key, value) => createHmac("sha256", key).update(value).digest("hex");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function ready(url) {
  try {
    const reply = await fetch(new URL("/__health", url), { cache: "no-store", redirect: "error", signal: AbortSignal.timeout(2200) });
    return reply.status === 204 && reply.headers.get("x-cjvmt-worker") === "ready";
  } catch { return false; }
}

async function openWorker(key) {
  const token = await getVercelOidcToken();
  const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
  async function sandboxApi(path, options = {}) {
    const endpoint = new URL(path, "https://api.vercel.com");
    endpoint.searchParams.set("teamId", claims.owner_id);
    const response = await fetch(endpoint, { ...options, headers: {
      Authorization: `Bearer ${token}`, "Content-Type": "application/json",
    }, cache: "no-store", signal: AbortSignal.timeout(35000) });
    if (!response.ok) throw Object.assign(new Error("Sandbox API"), { status: response.status });
    return response.json();
  }
  const worker = await sandboxApi(`/v2/sandboxes/cjvmt-worker?resume=true&projectId=${encodeURIComponent(claims.project_id)}`);
  const route = worker.routes.find((item) => item.port === 6006);
  const url = new URL(route.url);
  if (url.protocol !== "https:" || !url.hostname.endsWith(".vercel.run")) throw Error("unexpected worker host");
  if (!await ready(url)) {
    const env = {
      CJVMT_WORKER_HOST: url.hostname, CJVMT_SIGNING_KEY: key,
      CJVMT_PORTAL_HOST: process.env.VERCEL_PROJECT_PRODUCTION_URL,
      OPENAI_COMPAT_API_KEY: process.env.OPENAI_COMPAT_API_KEY,
      OPENAI_COMPAT_BASE_URL: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      OPENAI_COMPAT_MODEL: "qwen3.5-omni-plus", OPENAI_COMPAT_FAST_MODEL: "qwen-mt-plus",
      OPENAI_COMPAT_TEXT_MODEL: "qwen3.7-plus", OPENAI_COMPAT_VISION_MODEL: "qwen3.7-plus",
      CJVMT_ASR_BACKEND: "qwen_asr_api", CJVMT_ASR_API_MODEL: "qwen3-asr-flash",
      CJVMT_TTS_PYTHON: "/vercel/venv/bin/python", PYTHONPATH: "/vercel/studio/src",
      OPENBLAS_NUM_THREADS: "1", OMP_NUM_THREADS: "2",
    };
    await sandboxApi(`/v2/sandboxes/sessions/${encodeURIComponent(worker.session.id)}/cmd`, { method: "POST",
      body: JSON.stringify({ command: "flock", cwd: "/vercel/studio", env,
      args: ["-n", "/tmp/cjvmt-worker.lock", "/vercel/venv/bin/python", "-m", "uvicorn", "worker:app",
             "--host", "0.0.0.0", "--port", "6006", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "*"] }) });
    for (let i = 0; i < 25; i++) {
      await wait(700);
      if (await ready(url)) return url;
    }
    throw Error("worker startup timed out");
  }
  return url;
}

export default async function entry(req, res) {
  res.setHeader("Cache-Control", "private, no-store");
  res.setHeader("Referrer-Policy", "no-referrer");
  res.setHeader("X-Frame-Options", "DENY");
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  if (req.method === "GET" || req.method === "HEAD") return res.status(200).send(login());
  if (req.method !== "POST") return res.status(405).end();
  const { CJVMT_OWNER_PASSWORD, CJVMT_SESSION_SECRET, OPENAI_COMPAT_API_KEY } = process.env;
  if (!CJVMT_OWNER_PASSWORD || !CJVMT_SESSION_SECRET || !OPENAI_COMPAT_API_KEY) return res.status(503).send(layout("<p>私人工作室尚未配置。</p>"));
  const form = typeof req.body === "string" ? Object.fromEntries(new URLSearchParams(req.body)) : req.body;
  if (typeof form?.password !== "string" || form.password.length > 256 || !timingSafeEqual(digest(form.password), digest(CJVMT_OWNER_PASSWORD))) {
    return res.status(401).send(login("<p role='alert'>访问密码有误。</p>"));
  }
  try {
    const key = hmac(CJVMT_SESSION_SECRET, `cjvmt worker signing key v2\n${CJVMT_OWNER_PASSWORD}`);
    const url = await openWorker(key);
    const value = `${Math.floor(Date.now() / 1000) + 60}.${randomBytes(16).toString("hex")}`;
    const grant = value + "." + hmac(key, `grant\n${url.hostname}\n${value}`);
    const nonce = randomBytes(18).toString("base64");
    res.setHeader("Content-Security-Policy", `default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${nonce}'; form-action ${url.origin}; frame-ancestors 'none'; base-uri 'none'`);
    return res.status(200).send(layout(`<form method="post" action="${url.origin}/__access"><input type="hidden" name="grant" value="${grant}"><button>打开工作室</button></form><script nonce="${nonce}">document.forms[0].submit()</script>`));
  } catch (error) {
    console.error("Private worker unavailable", error.name, error.status ?? error.response?.status ?? "");
    return res.status(503).send(layout("<p>云端处理实例暂时无法启动，请稍后从私人入口重试。</p>"));
  }
}
