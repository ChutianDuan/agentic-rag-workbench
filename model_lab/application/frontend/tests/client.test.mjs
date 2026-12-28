import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createServer } from "vite";

// Reuse Vite's TypeScript and import.meta.env transforms without opening a listener.
const server = await createServer({
  appType: "custom", configFile: false, envFile: false, logLevel: "error",
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
after(() => server.close());
const { parseEnvelope, requestEnvelope } = await server.ssrLoadModule("/src/services/apiClient.ts");
const { streamChat, streamAgentChat } = await server.ssrLoadModule("/src/services/chatService.ts");
const { readTraining, trainingTick } = await server.ssrLoadModule("/src/experiments/training.ts");
const { readReport } = await server.ssrLoadModule("/src/experiments/evaluation.ts");
const gateway = { baseUrl: "http://localhost:8080/", key: "local-test" };
const chat = { session_id: 4, content: "问题", doc_ids: [3, 4], top_k: 2 };
const agent = { session_id: 4, message: "问题", trace_id: "run-test" };
const encoder = new TextEncoder();

function stream(text, messageId, split = false) {
  const bytes = encoder.encode(text);
  const headers = { "Content-Type": "text/event-stream; charset=utf-8" };
  if (messageId) headers["X-User-Message-ID"] = messageId;
  return new Response(new ReadableStream({
    start(controller) {
      if (split) {
        for (let i = 0; i < bytes.length; i++) controller.enqueue(bytes.subarray(i, i + 1));
      } else controller.enqueue(bytes);
      controller.close();
    },
  }), { headers });
}

function replies(t, ...responses) {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, ...init, body: init.body && JSON.parse(init.body) });
    assert.ok(responses.length, "unexpected request");
    return responses.shift();
  });
  return calls;
}

const done = 'id: 3\ndata: {"type":"done","meta":{"assistant_message_id":91}}\n\n';
const delta = 'id: 1\ndata: {"type":"delta","delta":"你好"}\n\n';

test("byte-wise UTF-8 and CRLF, comments, multi-line data, terminal frame", async (t) => {
  const data = ': heartbeat\n\nid: 0\ndata: {"type":"gateway_metrics"}\n\n' + delta
    + 'id: 2\ndata: {"type":"delta",\ndata: "delta":"！"}\n\n' + done + delta;
  const calls = replies(t, stream(data.replaceAll("\n", "\r\n"), 90, true));
  const ids = [], tokens = [], saved = [];
  await streamChat(gateway, chat, {
    onTransportEvent: event => ids.push(event.eventId),
    onDelta: token => tokens.push(token),
    onDone: meta => saved.push(meta.assistant_message_id),
  });
  assert.deepEqual(ids, ["0", "1", "2", "3"]);
  assert.equal(tokens.join(""), "你好！");
  assert.deepEqual(saved, [91]);
  assert.equal(calls[0].url, "http://localhost:8080/v1/chat/stream");
  assert.equal(calls[0].headers.get("X-API-Key"), gateway.key);
  assert.equal(calls[0].redirect, "error");
});

test("disconnect drops the partial frame and sends the original message ID", async (t) => {
  const calls = replies(t, stream(delta + 'id: 2\ndata: {"type":"de', 90), stream(done));
  const resumed = [];
  await streamChat(gateway, chat, { onResume: event => resumed.push(event) });
  assert.deepEqual(resumed, [{ lastEventId: "1", attempt: 1 }]);
  assert.equal(calls[1].headers.get("Last-Event-ID"), "1");
  assert.deepEqual(calls[1].body, { session_id: 4, user_message_id: 90, top_k: 2, doc_ids: [3, 4] });
});

test("agent resume reuses trace_id and reports an expired stream once", async (t) => {
  const calls = replies(t, stream('id: 1\ndata: {"type":"agent_step"}\n\n'),
    stream('id: 2\ndata: {"type":"error","message":"expired"}\n\n'));
  await assert.rejects(streamAgentChat(gateway, agent), /expired/);
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1].body, agent);
  assert.equal(calls[1].headers.get("Last-Event-ID"), "1");
});

test("a truncated first frame or missing message ID cannot create another question", async (t) => {
  const calls = replies(t, stream("id: 9\ndata:", 8), stream(delta));
  await assert.rejects(streamChat(gateway, chat), /中断/);
  await assert.rejects(streamChat(gateway, chat), /中断/);
  assert.equal(calls.length, 2);
});

test("invalid order, missing type and SSE errors never trigger retries", async (t) => {
  const calls = replies(t, stream(delta + delta, 4), stream("id: 1\ndata: {}\n\n", 4),
    stream('data: {"type":"done"}\n\n', 4), stream('id: 1\ndata: {"type":"error","message":"stop"}\n\n', 4));
  for (const error of [/编号/, /type/, /编号/, /stop/]) await assert.rejects(streamChat(gateway, chat), error);
  assert.equal(calls.length, 4);
});

test("malformed envelopes and HTTP errors cannot be interpreted as success", async (t) => {
  await assert.rejects(parseEnvelope(Response.json(null)), /缺少/);
  await assert.rejects(parseEnvelope(Response.json({ message: "ok", code: 0 })), /缺少/);
  replies(t, Response.json({ code: "UNAUTHORIZED", message: "no key", data: null }, { status: 401 }),
    Response.json({ code: 4000, message: "invalid body", data: null }, { status: 400 }));
  await assert.rejects(requestEnvelope(gateway, "/v1/tasks"), /no key/);
  await assert.rejects(streamChat(gateway, chat), /invalid body/);
});

test("uncertain submissions keep valid recovery IDs without echoing unrelated data", async (t) => {
  const error = data => Response.json({ code: 502, message: "submission unconfirmed", data }, { status: 502 });
  const calls = replies(t, error({ doc_id: 97, task_id: "job-2_ab", path: "private" }),
    error({ message_id: 53, task_id: "invalid/path" }));
  await assert.rejects(requestEnvelope(gateway, "/v1/documents"), e =>
    e.status === 502 && e.message.includes("文档 #97 · 任务 job-2_ab") && !e.message.includes("private"));
  await assert.rejects(streamChat(gateway, chat), e =>
    e.status === 502 && e.message.includes("消息 #53") && !e.message.includes("invalid/path"));
  assert.equal(calls.length, 2);
});

test("nearby training ticks remain distinct when viewing one curve", () => {
  for (const [metric, interval] of [["loss", 0.0025], ["rate", 0.000002], ["loss", 0.00025]]) {
    const ticks = Array.from({ length: 10 }, (_, i) => trainingTick(i * interval, metric));
    assert.equal(new Set(ticks).size, ticks.length);
    ticks.forEach((tick, i) => assert.ok(Math.abs(Number(tick) - interval * i) < 1e-12));
  }
  assert.equal(trainingTick(0.9125, "accuracy"), "91.25%");
});

test("training log keeps the best validation step and orders unsorted points", () => {
  const result = readTraining({ global_step: 5, log_history: [
    { step: 4, loss: 0.1 }, { step: 2, loss: 0.5, eval_accuracy: 0.9 },
    { step: 5, eval_triplet_dev_cosine_accuracy: 0.8 },
  ] });
  assert.equal(result.best.step, 2);
  assert.equal(result.last.step, 4);
  assert.throws(() => readTraining({ global_step: 1, log_history: [{ step: 2, loss: 1 }] }), /global_step/);
});

test("partial suites retain null latencies without treating missing values as zero", () => {
  const row = { concurrency: 1, request_count: 1, success_count: 0, calibrated_prompt_tokens: 128,
    output_tokens_per_second: 0, latency_seconds: {}, ttft_seconds: {} };
  const result = readReport({ suites: { concurrency: [], ttft: [row] } });
  assert.equal(result.key, "performance");
  assert.deepEqual(result.value.skipped, ["并发扩展"]);
  assert.equal(result.value.groups[0].rows[0].first, null);
  assert.throws(() => readReport({ cases: [{ ...row, success_count: 2 }] }), /成功数/);
  assert.throws(() => readReport({ suites: { generation: [] } }), /测试用例/);
});

test("logic reports distinguish missing, truncated and valid responses", () => {
  const ok = { num_people: 3, condition: "default", request_ok: true, puzzle_correct: true, valid_output: true };
  const { value } = readReport({ requests: [ok, { ...ok, finish_reason: "length", puzzle_correct: false },
    { ...ok, request_ok: false }] });
  assert.deepEqual(value.overall, { name: "全部", count: 3, correct: 1, truncated: 1, failed: 1,
    completeCorrect: 1, valid: 2 });
});
