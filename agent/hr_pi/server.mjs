import { createHash, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { Agent } from "@earendil-works/pi-agent-core";
import { stream } from "@earendil-works/pi-ai/api/openai-completions";
import { modelInput, parseDecision, systemPrompt, validTurn } from "./protocol.mjs";

const bodyLimit = 65536;
const timeoutMs = 6000;
const digest = (value) => createHash("sha256").update(value).digest();

function reply(res, status, body) {
  if (res.destroyed) return;
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
  res.end(JSON.stringify(body));
}

function settings(env) {
  for (const key of ["HR_PI_SECRET", "HR_PI_MODEL", "HR_PI_MODEL_BASE_URL", "HR_PI_MODEL_API_KEY"]) {
    if (!env[key]?.trim()) throw new Error("Missing " + key);
  }
  const url = new URL(env.HR_PI_MODEL_BASE_URL);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("Invalid HR_PI_MODEL_BASE_URL");
  }
  const thinkingFormat = /^qwen/i.test(env.HR_PI_MODEL) ? "qwen"
    : env.HR_PI_MODEL === "deepseek-v4.1-flash" ? "deepseek" : undefined;
  return {
    auth: digest("Bearer " + env.HR_PI_SECRET),
    apiKey: env.HR_PI_MODEL_API_KEY,
    model: {
      id: env.HR_PI_MODEL, name: env.HR_PI_MODEL, provider: "hr-pi", api: "openai-completions",
      baseUrl: url.href.replace(/\/$/, ""), input: ["text"], reasoning: Boolean(thinkingFormat), contextWindow: 32768, maxTokens: 768,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      compat: { thinkingFormat, supportsDeveloperRole: false, supportsStore: false, maxTokensField: "max_tokens" },
    },
  };
}

async function readTurn(req) {
  let size = 0;
  const parts = [];
  for await (const part of req.iterator({ destroyOnReturn: false })) {
    size += part.length;
    if (size > bodyLimit) {
      req.resume();
      return { error: "body_too_large", status: 413 };
    }
    parts.push(part);
  }
  try {
    const turn = JSON.parse(Buffer.concat(parts).toString("utf8"));
    if (validTurn(turn)) return { turn };
  } catch { /* Invalid JSON or an invalid turn has the same response. */ }
  return { error: "invalid_turn", status: 400 };
}

async function decide(turn, config, signal) {
  const agent = new Agent({
    initialState: { model: config.model, systemPrompt: systemPrompt(turn), tools: [], thinkingLevel: "off" },
    streamFn: (model, context, options) => stream(model, context, {
      ...options, apiKey: config.apiKey, temperature: 0, maxTokens: model.maxTokens,
      cacheRetention: "none", disableContinuation: true, timeoutMs, maxRetries: 0,
    }),
    finishTurn: () => ({ action: "end" }),
  });
  signal.throwIfAborted();
  const abort = () => agent.abort();
  signal.addEventListener("abort", abort, { once: true });
  try {
    await agent.prompt(modelInput(turn));
    signal.throwIfAborted();
    const message = agent.state.messages.findLast((item) => item.role === "assistant");
    if (message?.stopReason === "error") throw new Error("Provider unavailable");
    if (message?.stopReason !== "stop" || message.content.some((part) => part.type === "toolCall")) return null;
    const raw = message.content.filter((part) => part.type === "text").map((part) => part.text).join("");
    return parseDecision(raw, turn);
  } finally {
    signal.removeEventListener("abort", abort);
  }
}

export function createTurnServer(env) {
  const config = settings(env);
  let active = 0;
  return createServer({ requestTimeout: timeoutMs, headersTimeout: timeoutMs }, async (req, res) => {
    if (req.method !== "POST" || req.url !== "/v1/turns") return reply(res, 404, { error: "not_found" });
    if (!timingSafeEqual(digest(req.headers.authorization || ""), config.auth)) return reply(res, 401, { error: "unauthorized" });
    if (req.headers["content-type"]?.split(";")[0].trim() !== "application/json") return reply(res, 415, { error: "expected_json" });
    if (active >= 16) return reply(res, 503, { error: "overloaded" });
    active++;
    const canceled = new AbortController();
    res.once("close", () => canceled.abort());
    const signal = AbortSignal.any([canceled.signal, AbortSignal.timeout(timeoutMs)]);
    try {
      const { turn, error, status } = await readTurn(req);
      if (error) return reply(res, status, { error });
      const decision = await decide(turn, config, signal);
      return decision ? reply(res, 200, decision) : reply(res, 502, { error: "invalid_model_decision" });
    } catch {
      return signal.aborted ? reply(res, 504, { error: "timeout" }) : reply(res, 502, { error: "provider_unavailable" });
    } finally {
      active--;
    }
  });
}

if (import.meta.main) {
  const port = Number(process.env.HR_PI_PORT ?? 17943);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid HR_PI_PORT");
  createTurnServer(process.env).listen(port, "127.0.0.1");
}
