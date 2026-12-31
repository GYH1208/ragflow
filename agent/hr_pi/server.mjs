import { createHash, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { Agent } from "@earendil-works/pi-agent-core";
import { stream } from "@earendil-works/pi-ai/api/openai-completions";
import { canRepairFormat, modelInput, parseDecision, systemPrompt, validTurn } from "./protocol.mjs";

const bodyLimit = 65536;
const maxDecisionSeconds = 60;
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
  // Python's shared deadline also covers the MCP calls after this decision.
  const seconds = Number(env.HR_PI_DECISION_TIMEOUT_SECONDS ?? maxDecisionSeconds);
  if (!Number.isFinite(seconds) || seconds < 0.1 || seconds > maxDecisionSeconds) throw new Error("Invalid HR_PI_DECISION_TIMEOUT_SECONDS");
  const thinkingFormat = /^deepseek-v4\.1-flash(?:-\d{4})?$/i.test(env.HR_PI_MODEL)
    ? "deepseek" : /^qwen/i.test(env.HR_PI_MODEL) ? "qwen" : undefined;
  return {
    timeoutMs: Math.round(seconds * 1000),
    auth: digest("Bearer " + env.HR_PI_SECRET),
    apiKey: env.HR_PI_MODEL_API_KEY,
    model: {
      id: env.HR_PI_MODEL, name: env.HR_PI_MODEL, provider: "hr-pi", api: "openai-completions",
      baseUrl: url.href.replace(/\/$/, ""), input: ["text"], reasoning: !!thinkingFormat, contextWindow: 32768, maxTokens: 768,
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

async function decisionAttempt(turn, config, signal, repair) {
  const start = performance.now();
  const elapsed = () => Math.round(performance.now() - start);
  // Only record timings and counts. Provider errors and deltas may contain HR data.
  const metrics = { stage: turn.review ? "review" : "route", attempt: repair ? 2 : 1 };
  if (/^[a-f0-9]{32}$/.test(turn.turn_id)) metrics.turn_id = turn.turn_id;
  // Reserve the full JSON budget for evidence reviews and format repairs.
  const thinkingLevel = config.model.compat.thinkingFormat === "deepseek" && !turn.review && !repair ? "high" : "off";
  let prompt = systemPrompt(turn);
  if (repair) {
    prompt += turn.review
      ? "\n只返回一条完整 JSON 决策。核对剩余次数和片段下标，无法确认时返回 {\"action\":\"insufficient\"}。"
      : "\n只返回一条完整 JSON 决策。务必提供 action 和非空的 question，省略所有不必要的字段。";
  }
  const agent = new Agent({
    initialState: { model: config.model, systemPrompt: prompt, tools: [], thinkingLevel },
    streamFn: (model, context, options) => stream(model, context, {
      ...options, reasoningEffort: options.reasoning, apiKey: config.apiKey, temperature: 0, maxTokens: model.maxTokens,
      cacheRetention: "none", disableContinuation: true, timeoutMs: config.timeoutMs, maxRetries: 0,
      onResponse: ({ status }) => {
        metrics.headers_ms = elapsed();
        if (Number.isInteger(status)) metrics.provider_status = status;
      },
    }),
    finishTurn: () => ({ action: "end" }),
  });
  agent.subscribe((event) => {
    if (event.type !== "message_update") return;
    const type = event.assistantMessageEvent?.type;
    if (type === "thinking_delta") metrics.first_thinking_ms ??= elapsed();
    if (type === "text_delta") metrics.first_text_ms ??= elapsed();
  });
  const report = (reason, event = "hr_pi_decision_failed") => console.warn(JSON.stringify({ event, reason, elapsed_ms: elapsed(), ...metrics }));
  // A caller may close its process as soon as the request is cancelled.
  // Capture the timing before waiting for the provider stream to unwind.
  const abort = () => {
    agent.abort();
    report(signal.reason?.name === "TimeoutError" ? "timeout" : "client_closed");
  };
  if (signal.aborted) {
    abort();
    signal.throwIfAborted();
  }
  let failure = "provider_unavailable";
  let retry = false;
  signal.addEventListener("abort", abort, { once: true });
  try {
    await agent.prompt(modelInput(turn));
    signal.throwIfAborted();
    const message = agent.state.messages.findLast((item) => item.role === "assistant");
    if (message?.stopReason === "error") throw new Error("Provider unavailable");
    const usage = message?.usage;
    if (Number.isSafeInteger(usage?.output)) metrics.output_tokens = usage.output;
    if (Number.isSafeInteger(usage?.reasoning)) metrics.reasoning_tokens = usage.reasoning;
    failure = message?.stopReason === "length" ? "token_limit" : "invalid_model_decision";
    if (!message || message.content.some((part) => part.type === "toolCall")) return { decision: null };
    const raw = message.content.filter((part) => part.type === "text").map((part) => part.text).join("");
    const decision = message.stopReason === "stop" ? parseDecision(raw, turn) : null;
    if (decision) failure = null;
    else if (!repair) retry = message.stopReason === "length" || (message.stopReason === "stop" && canRepairFormat(raw, turn));
    return { decision, retry };
  } finally {
    signal.removeEventListener("abort", abort);
    if (failure && !signal.aborted) report(failure, retry ? "hr_pi_decision_retry" : "hr_pi_decision_failed");
  }
}

async function decide(turn, config, signal) {
  const first = await decisionAttempt(turn, config, signal, false);
  if (!first.retry) return first.decision;
  // Reuse the original deadline and verified input. Never replay provider text or issue a tool call here.
  signal.throwIfAborted();
  return (await decisionAttempt(turn, config, signal, true)).decision;
}

export function createTurnServer(env) {
  const config = settings(env);
  const { timeoutMs } = config;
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
