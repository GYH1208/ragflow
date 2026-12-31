import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { createTurnServer } from "./server.mjs";
import { modelInput } from "./protocol.mjs";

const portOf = (server) => server.address().port;

async function listen(t, server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => new Promise((resolve) => {
    server.close(resolve);
    server.closeAllConnections();
  }));
}

async function fixture(t, replies, model = "qwen-test", decisionSeconds) {
  const calls = [];
  const failures = [];
  t.mock.method(console, "warn", (line) => failures.push(JSON.parse(line)));
  const provider = createServer(async (req, res) => {
    let raw = "";
    for await (const part of req) raw += part;
    const body = JSON.parse(raw);
    calls.push({ path: req.url, token: req.headers.authorization, body });
    const reply = replies.shift();
    if (typeof reply === "function") return reply(res);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const delta = reply?.tool_calls ? reply : { content: JSON.stringify(reply) };
    const chunk = (part, finish) => ({
      id: "completion", object: "chat.completion.chunk", created: 1,
      model, choices: [{ index: 0, delta: part, finish_reason: finish }],
    });
    res.write("data: " + JSON.stringify(chunk({ role: "assistant", ...delta }, null)) + "\n\n");
    res.write("data: " + JSON.stringify(chunk({}, reply?.tool_calls ? "tool_calls" : "stop")) + "\n\n");
    res.end("data: [DONE]\n\n");
  });
  await listen(t, provider);
  const service = createTurnServer({
    HR_PI_SECRET: "inbound-test-token",
    HR_PI_MODEL: model,
    HR_PI_MODEL_BASE_URL: "http://127.0.0.1:" + portOf(provider) + "/v1",
    HR_PI_MODEL_API_KEY: "provider-test-key",
    HR_PI_DECISION_TIMEOUT_SECONDS: decisionSeconds,
  });
  await listen(t, service);
  const post = (body, token = "inbound-test-token") => fetch(
    "http://127.0.0.1:" + portOf(service) + "/v1/turns",
    { method: "POST", headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  return { calls, post, failures, service };
}

const base = { turn_id: "opaque-1", question: "出差住宿标准是什么？", history: [], sources: [], tools: ["ragflow_retrieval"] };

test("keeps the last exchange distinct from earlier topics without dropping explicit references", () => {
  const earlier = [{ role: "user", content: "如何报销？" }, { role: "assistant", content: "请提交报销单。" }];
  const previous = [{ role: "user", content: "怎么分摊？" }, { role: "assistant", content: "选择承担部门。" }];
  const history = [...earlier, ...previous];
  for (const question of ["几十条能一起操作吗？", "再说回报销，需要原件吗？"]) {
    const input = JSON.parse(modelInput({ ...base, history, question }));
    assert.deepEqual(input.earlier, earlier);
    assert.deepEqual(input.last_turn, previous);
    assert.equal(input.history, undefined);
    assert.equal(input.question, question);
  }
  assert.deepEqual(JSON.parse(modelInput({ ...base, history: [previous[0]] })).last_turn, [previous[0]]);
  assert.deepEqual(JSON.parse(modelInput(base)).history, []);
});

test("evidence review is bound to the supplied excerpts and remaining read-only calls", async (t) => {
  const review = { evidence: ["只说明了交通费"], attempted: [base.question], remaining: 2 };
  const turn = { ...base, review };
  const retry = { action: "retry", query: "差旅 住宿 限额" };
  const use = { action: "supported", indices: [0] };
  const doc = { action: "document", filename: "差旅手册" };
  const { calls, post } = await fixture(t, [retry, use, doc, retry, doc, { ...use, indices: [1] },
    { action: "export_document_catalog", question: "导出" }, { ...retry, dataset_id: "k" }, retry]);
  assert.deepEqual(await (await post(turn)).json(), { turn_id: base.turn_id, ...retry });
  assert.deepEqual(await (await post({ ...turn, review: { ...review, remaining: 0 } })).json(), { turn_id: base.turn_id, ...use });
  const named = { ...turn, question: "差旅手册里的标准？", tools: ["search_documents", "get_document_chunks"] };
  assert.equal((await post(named)).status, 200);
  assert.equal((await post({ ...turn, review: { ...review, remaining: 0 } })).status, 502);
  assert.equal((await post({ ...named, review: { ...review, remaining: 1 } })).status, 502);
  for (const request of [turn, turn, turn, base]) assert.equal((await post(request)).status, 502);
  assert.equal((await post({ ...turn, review: { ...review, evidence: ["x".repeat(601)] } })).status, 400);
  assert.equal((await post({ ...turn, review: { ...review, evidence: Array(25).fill("片段") } })).status, 400);
  assert.equal(calls.length, 9);
  assert.match(calls[0].body.messages[0].content, /supported/);
  assert.match(JSON.stringify(calls[0].body.messages.at(-1).content), /只说明了交通费/);
  assert.doesNotMatch(JSON.stringify(calls[8].body.messages), /只说明了交通费/);
});

test("review can select a late result from the additional page", async (t) => {
  const use = { action: "supported", indices: [18] };
  const { post } = await fixture(t, [use]);
  const review = { evidence: Array(24).fill("差旅条款"), attempted: ["差旅", "住宿", "会议住宿"], remaining: 0 };
  assert.deepEqual(await (await post({ ...base, review })).json(), { ...use, turn_id: base.turn_id });
});

test("never retries out-of-scope evidence indices", async (t) => {
  const review = { evidence: ["差旅条款"], attempted: [base.question], remaining: 1 };
  const { calls, post } = await fixture(t, [
    { action: "supported", indices: [-1] }, { action: "supported", indices: [0] },
  ]);
  assert.equal((await post({ ...base, review })).status, 502);
  assert.equal(calls.length, 1);
});

function startThinking(res) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  const delta = { role: "assistant", reasoning_content: "private reasoning" };
  res.write("data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: null }] }) + "\n\n");
}

function exhaustReasoning(res) {
  startThinking(res);
  const usage = { prompt_tokens: 64, completion_tokens: 768, completion_tokens_details: { reasoning_tokens: 768 } };
  const end = { choices: [{ index: 0, delta: {}, finish_reason: "length" }], usage };
  res.end("data: " + JSON.stringify(end) + "\n\ndata: [DONE]\n\n");
}

test("recovers once from truncated thinking with no additional thinking or leaked output", async (t) => {
  const plan = { action: "retrieval", question: base.question };
  const { calls, post, failures } = await fixture(t, [exhaustReasoning, plan], "deepseek-v4.1-flash");
  const response = await post(base);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { ...plan, turn_id: base.turn_id });
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[0].body.thinking, { type: "enabled" });
  assert.equal(calls[0].body.reasoning_effort, "high");
  assert.deepEqual(calls[1].body.thinking, { type: "disabled" });
  assert.equal(calls[1].body.reasoning_effort, undefined);
  assert.deepEqual(calls[1].body.messages.at(-1), calls[0].body.messages.at(-1));
  assert.doesNotMatch(JSON.stringify(calls[1].body.messages), /private reasoning/);
  assert.deepEqual(failures.map((item) => item.event), ["hr_pi_decision_retry"]);
});

test("repairs malformed routes and reviews once and validates the replacement against the original turn", async (t) => {
  const clarify = { action: "clarify", question: "出差城市是哪里？" };
  const review = { evidence: ["住宿标准"], attempted: [base.question], remaining: 1 };
  const { calls, post, failures } = await fixture(t, [
    { action: "retrieval" }, clarify,
    { action: "supported" }, { action: "supported", indices: [0] },
    "private malformed review", { action: "supported", indices: [1] },
    "private malformed plan", { action: "export_document_catalog", question: "导出" },
  ], "deepseek-v4.1-flash");
  assert.deepEqual(await (await post(base)).json(), { ...clarify, turn_id: base.turn_id });
  assert.deepEqual(await (await post({ ...base, review })).json(), { action: "supported", indices: [0], turn_id: base.turn_id });
  assert.equal((await post({ ...base, review })).status, 502);
  assert.equal((await post(base)).status, 502);
  assert.equal(calls.length, 8);
  assert.doesNotMatch(JSON.stringify({ calls, failures }), /private malformed/);
});

test("distinguishes truncated thinking, rejected decisions and upstream failure without logging content", async (t) => {
  const { post, failures } = await fixture(t, [
    exhaustReasoning, exhaustReasoning,
    { action: "unavailable", question: "private output" },
    (res) => res.writeHead(429).end("private error detail"),
    { action: "retrieval", question: base.question },
  ], "deepseek-v4.1-flash");
  const turn_id = "a".repeat(32);
  for (const [index, error] of ["invalid_model_decision", "invalid_model_decision", "provider_unavailable"].entries()) {
    const response = await post(index ? base : { ...base, turn_id });
    assert.equal(response.status, 502);
    assert.deepEqual(await response.json(), { error });
  }
  assert.equal((await post(base)).status, 200);
  assert.deepEqual(failures.map((f) => f.reason), ["token_limit", "token_limit", "invalid_model_decision", "provider_unavailable"]);
  const [retry, limit, invalid, unavailable] = failures;
  assert.equal(retry.event, "hr_pi_decision_retry");
  assert.equal(limit.event, "hr_pi_decision_failed");
  assert.equal(limit.turn_id, turn_id);
  assert.equal(limit.provider_status, 200);
  assert.equal(limit.output_tokens, 768);
  assert.equal(limit.reasoning_tokens, 768);
  assert.ok(limit.headers_ms <= limit.first_thinking_ms && limit.first_thinking_ms <= limit.elapsed_ms);
  assert.equal(limit.first_text_ms, undefined);
  assert.ok(invalid.first_text_ms >= 0);
  assert.equal(unavailable.provider_status, 429);
  assert.doesNotMatch(JSON.stringify(failures), /private|出差|opaque|inbound-test-token|provider-test-key/);
});

test("records a stalled thinking stream at the real decision deadline", async (t) => {
  const { post, failures, service } = await fixture(t, [startThinking], "deepseek-v4.1-flash", "0.5");
  assert.equal(service.requestTimeout, 500);
  const response = await post(base);
  assert.equal(response.status, 504);
  assert.deepEqual(await response.json(), { error: "timeout" });
  assert.equal(failures.length, 1);
  assert.equal(failures[0].reason, "timeout");
  assert.ok(failures[0].elapsed_ms >= 450 && failures[0].elapsed_ms < 3000);
  assert.ok(failures[0].first_thinking_ms >= 0);
  assert.equal(failures[0].first_text_ms, undefined);
});

test("a repair shares the first attempt's deadline", async (t) => {
  const { calls, post, failures } = await fixture(t, [
    (res) => setTimeout(() => exhaustReasoning(res), 600),
    (res) => {
      startThinking(res);
      const content = JSON.stringify({ action: "retrieval", question: base.question });
      const finish = { choices: [{ index: 0, delta: { content }, finish_reason: "stop" }] };
      const timer = setTimeout(() => res.end("data: " + JSON.stringify(finish) + "\n\ndata: [DONE]\n\n"), 700);
      res.on("close", () => clearTimeout(timer));
    },
  ], "deepseek-v4.1-flash", "1");
  assert.equal((await post(base)).status, 504);
  assert.equal(calls.length, 2);
  assert.deepEqual(failures.map((f) => [f.attempt, f.reason]), [[1, "token_limit"], [2, "timeout"]]);
});

test("the default one-minute decision window accepts a reply past twelve seconds", async (t) => {
  const plan = { action: "retrieval", question: base.question };
  const { post, failures, service } = await fixture(t, [(res) => {
    startThinking(res);
    setTimeout(() => {
      const chunk = { choices: [{ index: 0, delta: { content: JSON.stringify(plan) }, finish_reason: "stop" }] };
      res.end("data: " + JSON.stringify(chunk) + "\n\ndata: [DONE]\n\n");
    }, 13_000);
  }], "deepseek-v4.1-flash");
  assert.equal(service.requestTimeout, 60_000);
  const response = await post(base);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { turn_id: base.turn_id, ...plan });
  assert.deepEqual(failures, []);
});

test("accepts an explicit one-minute timeout", async (t) => {
  const { service } = await fixture(t, [], "qwen-test", "60");
  assert.equal(service.requestTimeout, 60_000);
});

test("rejects an invalid decision timeout at startup", async (t) => {
  await assert.rejects(fixture(t, [], "qwen-test", "invalid"), /HR_PI_DECISION_TIMEOUT_SECONDS/);
  await assert.rejects(fixture(t, [], "qwen-test", "61"), /HR_PI_DECISION_TIMEOUT_SECONDS/);
});

test("routes a turn through the configured provider and never sends local tools or credentials as model data", async (t) => {
  const plan = { action: "retrieval", question: base.question, keywords: ["住宿"] };
  const { calls, post } = await fixture(t, [plan, { action: "clarify", question: "你要查哪项业务？" }]);
  const previous = { role: "user", content: "unique previous conversation" };
  const response = await post({ ...base, history: [previous] });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { turn_id: base.turn_id, ...plan });
  assert.equal(calls[0].path, "/v1/chat/completions");
  assert.equal(calls[0].token, "Bearer provider-test-key");
  assert.equal(calls[0].body.model, "qwen-test");
  assert.equal(calls[0].body.enable_thinking, false);
  assert.equal(calls[0].body.tools?.length ?? 0, 0);
  const input = JSON.stringify(calls[0].body.messages.at(-1).content);
  assert.match(input, /unique previous conversation/);
  assert.ok(input.indexOf(previous.content) < input.indexOf(base.question), "read the history before the current question");
  assert.doesNotMatch(JSON.stringify(calls[0].body.messages), /inbound-test-token|provider-test-key/);
  const next = await post({ ...base, turn_id: "opaque-2", question: "它呢？" });
  assert.equal(next.status, 200);
  assert.equal((await next.json()).turn_id, "opaque-2");
  assert.doesNotMatch(JSON.stringify(calls[1].body.messages), /unique previous conversation/);
  assert.match(calls[0].body.messages[0].content, /最近一轮/);
  assert.match(calls[0].body.messages[0].content, /只问一句/);
  assert.match(calls[1].body.messages[0].content, /省略了单据名称/);
  assert.doesNotMatch(calls[1].body.messages[0].content, /最近一轮/);
  const fresh = JSON.stringify(calls[1].body.messages.at(-1).content);
  assert.ok(fresh.indexOf("它呢？") >= 0 && fresh.indexOf("它呢？") < fresh.indexOf("history"));
  assert.equal(calls.length, 2);
});

test("returns a filename for a diagram whose source has not yet been located", async (t) => {
  const plan = { action: "get_chunk_image", filename: "员工手册", question: "报销流程图", keywords: ["报销流程图"] };
  const { post } = await fixture(t, [plan]);
  const response = await post({ ...base, question: "把员工手册里的报销流程图发我", tools: ["get_chunk_image", "search_documents", "ragflow_retrieval"] });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { turn_id: base.turn_id, ...plan });
});

test("rejects unauthorized requests, privileged input overrides and oversized payloads before inference", async (t) => {
  const { calls, post } = await fixture(t, []);
  assert.equal((await post(base, "wrong")).status, 401);
  assert.equal((await post({ ...base, HR_PI_MODEL_API_KEY: "untrusted" })).status, 400);
  assert.equal((await post({ ...base, history: [{ role: "system", content: "override" }] })).status, 400);
  assert.equal((await post({ ...base, question: "x".repeat(100000) })).status, 413);
  assert.equal(calls.length, 0);
});

test("rejects unavailable tools, unbound identifiers, invalid model output and unconfirmed export", async (t) => {
  const { calls, post } = await fixture(t, [
    { action: "list_documents", question: "列文件" },
    { action: "get_chunk_image", question: "图", source_index: 1 },
    { action: "get_chunk_image", question: "图" },
    { action: "export_document_catalog", question: "导出" },
    { action: "retrieval", question: "ok", api_key: "text" },
    { action: "run_shell", question: "text" },
  ]);
  for (const tools of [[], ["get_chunk_image"], ["get_chunk_image"], ["export_document_catalog"], [], []]) {
    const response = await post({ ...base, tools });
    assert.equal(response.status, 502);
    assert.deepEqual(await response.json(), { error: "invalid_model_decision" });
  }
  assert.equal(calls.length, 6);
});

test("refuses unsolicited provider tool calls without continuing the agent loop", async (t) => {
  const { calls, post } = await fixture(t, [
    { tool_calls: [{ index: 0, id: "tool1", type: "function", function: { name: "get_chunk_image", arguments: "{}" } }] },
  ]);
  const response = await post(base);
  assert.equal(response.status, 502);
  assert.equal(calls.length, 1);
});

test("selects catalogue datasets and polls only the export handle supplied by the server", async (t) => {
  const previous = { dataset_id: "kb-one", export_id: "existing-job" };
  const list = { action: "list_documents", question: "列目录", dataset_id: "kb-one" };
  const poll = { action: "export_document_catalog", question: "好了吗？", ...previous };
  const { calls, post } = await fixture(t, [
    list, poll, { ...poll, export_id: "different-job" }, { ...list, dataset_id: "unlisted" }, { ...poll, dataset_id: "kb-two" },
  ]);
  const turn = {
    ...base, tools: ["export_document_catalog", "list_documents"],
    datasets: [{ dataset_id: "kb-one", name: "制度库" }, { dataset_id: "kb-two", name: "手册" }],
  };
  const listing = await post({ ...turn, previous_export: null });
  assert.equal(listing.status, 200);
  assert.deepEqual(await listing.json(), { turn_id: base.turn_id, ...list });
  assert.match(JSON.stringify(calls[0].body.messages), /制度库/);
  const current = await post({ ...turn, previous_export: previous });
  assert.equal(current.status, 200);
  assert.deepEqual(await current.json(), { turn_id: base.turn_id, ...poll });
  assert.match(JSON.stringify(calls[1].body.messages), /existing-job/);
  for (let i = 0; i < 3; i++) {
    const mismatch = await post({ ...turn, export_requested: true, previous_export: previous });
    assert.equal(mismatch.status, 502);
    assert.equal((await mismatch.json()).error, "invalid_model_decision");
  }
});

test("aborts provider inference when the Python caller disconnects", async (t) => {
  const warnings = t.mock.method(console, "warn", () => {});
  const provider = createServer();
  await listen(t, provider);
  const service = createTurnServer({
    HR_PI_SECRET: "inbound", HR_PI_MODEL: "qwen-test", HR_PI_MODEL_API_KEY: "provider-test-key",
    HR_PI_MODEL_BASE_URL: "http://127.0.0.1:" + portOf(provider) + "/v1",
  });
  await listen(t, service);
  const signal = new AbortController();
  const observed = once(provider, "request");
  const posted = fetch("http://127.0.0.1:" + portOf(service) + "/v1/turns", {
    method: "POST", signal: signal.signal,
    headers: { "Content-Type": "application/json", Authorization: "Bearer inbound" },
    body: JSON.stringify(base),
  });
  const [, response] = await observed;
  const close = once(response, "close", { signal: AbortSignal.timeout(2000) });
  signal.abort();
  await assert.rejects(posted, { name: "AbortError" });
  await close;
  assert.equal(JSON.parse(warnings.mock.calls[0].arguments[0]).reason, "client_closed");
});

test("DeepSeek Flash 1214 uses high for routing and disables thinking on reviews and both repairs", async (t) => {
  const model = "deepseek-v4.1-flash-1214";
  const plan = { action: "retrieval", question: base.question };
  const { calls, post } = await fixture(t, [
    { action: "retrieval" }, plan,
    { action: "supported" }, { action: "supported", indices: [0] }, plan,
  ], model);
  const response = await post(base);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { turn_id: base.turn_id, ...plan });
  const review = { evidence: ["住宿标准"], attempted: [base.question], remaining: 2 };
  assert.equal((await post({ ...base, review })).status, 200);
  assert.equal((await post(base)).status, 200);
  assert.equal(calls.length, 5);
  for (const [i, { body }] of calls.entries()) {
    const route = i === 0 || i === 4;
    assert.equal(body.model, model);
    assert.equal(body.max_tokens, 768);
    assert.deepEqual(body.thinking, { type: route ? "enabled" : "disabled" });
    assert.equal(body.reasoning_effort, route ? "high" : undefined);
  }
});
