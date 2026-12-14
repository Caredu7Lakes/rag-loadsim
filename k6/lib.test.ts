import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  backoffS,
  buildBody,
  expandHeaders,
  extractPath,
  headerValue,
  isRetryable,
  looksTimedOut,
  parseAnswer,
  parseSse,
  parseUsage,
  render,
  type PlanSession,
  type PlanTurn,
  type TargetCfg,
} from '../src/ragsim/k6/lib.ts';

const target: TargetCfg = {
  url: 'http://x/chat', method: 'POST', headers: {}, body_template: null, answer_path: 'answer',
  stream: 'none', sse_data_path: 'delta', sse_done_marker: '[DONE]', send_history: true,
};
const turn: PlanTurn = {
  q: 'qual a garantia?', kind: 'normal', think_s: 0, net_s: 0.02, deadline_s: 10, dup: false,
  retry_roll: 0.5, manual_delay_s: 1, leave_roll: 0.5, jitter: [1, 1, 1], rid: 'r-1', trace: 'a'.repeat(32),
};
const session: PlanSession = { i: 0, user_id: 'u1', archetype: 'casual', retry_eager: 0.1, turns: [turn] };

test('render preserva tipos e interpola strings', () => {
  const out = render({ m: [{ c: 'P: {{query}}' }], h: '{{history}}', n: 3, x: '{{desconhecido}}' }, {
    query: 'oi', history: [{ role: 'user', content: 'a' }],
  });
  assert.deepEqual(out, { m: [{ c: 'P: oi' }], h: [{ role: 'user', content: 'a' }], n: 3, x: '{{desconhecido}}' });
});

test('extractPath com índices e caminhos ausentes', () => {
  const d = { choices: [{ message: { content: 'olá' } }] };
  assert.equal(extractPath(d, 'choices.0.message.content'), 'olá');
  assert.equal(extractPath(d, 'choices.-1.message.content'), 'olá');
  assert.equal(extractPath(d, 'choices.5.message'), undefined);
  assert.equal(extractPath(d, 'nada.aqui'), undefined);
});

test('expandHeaders lê do ambiente e falha cedo se ausente', () => {
  assert.deepEqual(expandHeaders({ a: 'Bearer ${TOK}' }, { TOK: 'x' }), { a: 'Bearer x' });
  assert.throws(() => expandHeaders({ a: '${FALTA}' }, {}), /FALTA/);
});

test('parseSse concatena deltas e para no marcador', () => {
  const body = 'data: {"delta":"A "}\n\ndata: {"delta":"garantia"}\n\ndata: [DONE]\n\ndata: {"delta":"X"}\n';
  assert.equal(parseSse(body, 'delta', '[DONE]'), 'A garantia');
  const openai = 'data: {"choices":[{"delta":{"content":"oi"}}]}\r\ndata: [DONE]\r\n';
  assert.equal(parseSse(openai, 'choices.0.delta.content', '[DONE]'), 'oi');
  assert.equal(parseSse('data: texto cru\n', 'delta', '[DONE]'), 'texto cru');
});

test('parseAnswer JSON e corpo inválido', () => {
  assert.deepEqual(parseAnswer('{"answer":"ok"}', target), { text: 'ok', parseError: false });
  assert.deepEqual(parseAnswer('<html>', target), { text: '<html>', parseError: true });
  assert.deepEqual(parseAnswer('{"outro":1}', target), { text: '', parseError: false });
});

test('buildBody usa template padrão e respeita send_history', () => {
  const hist = [{ role: 'user' as const, content: 'antes' }];
  assert.deepEqual(buildBody(target, session, turn, 'it1', hist), {
    query: 'qual a garantia?', user_id: 'u1', session_id: 'it1', history: hist,
  });
  const noHist = buildBody({ ...target, send_history: false }, session, turn, 'it1', hist) as Record<string, unknown>;
  assert.deepEqual(noHist.history, []);
});

test('isRetryable: 429/5xx de gateway e erro de transporte, nunca timeout', () => {
  for (const s of [429, 502, 503, 504]) assert.equal(isRetryable(s, false), true);
  for (const s of [200, 400, 422, 500]) assert.equal(isRetryable(s, false), false);
  assert.equal(isRetryable(0, false), true);
  assert.equal(isRetryable(0, true), false);
});

test('backoff exponencial com teto e Retry-After', () => {
  const cfg = { max_attempts: 5, base_backoff_s: 0.5, max_backoff_s: 4, honor_retry_after: true };
  assert.equal(backoffS(1, cfg, 1, undefined), 0.5);
  assert.equal(backoffS(3, cfg, 1, undefined), 2);
  assert.equal(backoffS(10, cfg, 1, undefined), 4);
  assert.equal(backoffS(1, cfg, 1, '3'), 3);
  assert.equal(backoffS(1, cfg, 1, '60'), 4);
  assert.equal(backoffS(1, cfg, 1, 'Wed, 21 Oct 2015 07:28:00 GMT'), 0.5);
  assert.equal(backoffS(1, { ...cfg, honor_retry_after: false }, 1, '3'), 0.5);
});

test('headerValue é case-insensitive', () => {
  assert.equal(headerValue({ 'Retry-After': '2' }, 'retry-after'), '2');
  assert.equal(headerValue({}, 'Retry-After'), undefined);
});

test('looksTimedOut só com status 0 e tempo esgotado', () => {
  assert.equal(looksTimedOut(0, 1000, 1000), true);
  assert.equal(looksTimedOut(0, 100, 1000), false);
  assert.equal(looksTimedOut(200, 5000, 1000), false);
});

test('parseUsage lê JSON e o último evento SSE com uso; ausente = null', () => {
  const paths = { input_tokens: 'usage.input_tokens', output_tokens: 'usage.output_tokens' };
  assert.deepEqual(parseUsage('{"answer":"x","usage":{"input_tokens":120,"output_tokens":30}}', 'none', paths),
    { uin: 120, uout: 30, uemb: null });
  const sse = 'data: {"delta":"a"}\n\ndata: {"usage":{"input_tokens":50,"output_tokens":9}}\n\ndata: [DONE]\n';
  assert.deepEqual(parseUsage(sse, 'sse', paths), { uin: 50, uout: 9, uemb: null });
  assert.deepEqual(parseUsage('{"answer":"x"}', 'none', {}), { uin: null, uout: null, uemb: null });
  assert.deepEqual(parseUsage('<html>', 'none', paths), { uin: null, uout: null, uemb: null });
});
