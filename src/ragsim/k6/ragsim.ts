// Injetor de carga (empacotado com o ragsim): executa o plano compilado pelo `ragsim compile`. Nada é sorteado aqui —
// pausas, rede, paciência, duplo clique e reenvios vêm do plano (reprodutível por seed).
import http from 'k6/http';
import { sleep } from 'k6';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';
import {
  backoffS,
  buildBody,
  expandHeaders,
  headerValue,
  isRetryable,
  looksTimedOut,
  parseAnswer,
  parseUsage,
  type ChatMsg,
  type PlanSession,
  type PlanTurn,
  type RetryCfg,
  type TargetCfg,
  type UsagePaths,
} from './lib.ts';

// O runtime do k6 expõe `console`; @types/k6 não o declara sem a lib DOM.
declare const console: { log(...args: unknown[]): void };

interface K6Config {
  options: Record<string, unknown>;
  target: TargetCfg;
  client: {
    timeout_s: number;
    retry: RetryCfg;
    max_text_chars: number;
    run_id: string;
    synthetic_header: string;
    usage_paths: UsagePaths;
  };
}

interface TurnResult {
  st: number;
  text: string;
  aborted: boolean;
}

const PLAN_DIR = __ENV.RAGSIM_PLAN_DIR;
if (!PLAN_DIR) throw new Error('RAGSIM_PLAN_DIR não definido (execute via `ragsim run`)');

const cfg = JSON.parse(open(`${PLAN_DIR}/k6-config.json`)) as K6Config;
const sessions = new SharedArray('sessions', () =>
  open(`${PLAN_DIR}/sessions.jsonl`)
    .split('\n')
    .filter((l) => l.trim() !== '')
    .map((l) => JSON.parse(l)),
) as unknown as PlanSession[];
const baseHeaders: Record<string, string> = {
  'content-type': 'application/json',
  'user-agent': 'ragsim-k6/0.3',
  [cfg.client.synthetic_header]: cfg.client.run_id, // marca o tráfego sintético nos logs do servidor
  ...expandHeaders(cfg.target.headers, __ENV),
};
// Entrada rejeitada (400/413/422) é comportamento correto do alvo, não falha: não conta p/ http_req_failed
// nem dispara o aborto automático.
http.setResponseCallback(http.expectedStatuses({ min: 200, max: 399 }, 400, 413, 422));
const CLIENT_TIMEOUT_MS = cfg.client.timeout_s * 1000;
const INPUT_REJECTED = new Set([400, 413, 422]);

export const options = cfg.options;

function requestArgs(s: PlanSession, turn: PlanTurn, sessionId: string, history: ChatMsg[], rid: string, timeoutMs: number) {
  const t = cfg.target;
  const params = {
    headers: { ...baseHeaders, 'x-request-id': rid, traceparent: `00-${turn.trace}-${rid.replace(/-/g, '').slice(0, 16)}-01` },
    timeout: timeoutMs,
    tags: { name: 'rag', kind: turn.kind },
  };
  if (t.method === 'GET') {
    return { method: 'GET', url: `${t.url}?q=${encodeURIComponent(turn.q)}`, body: null, params };
  }
  return { method: 'POST', url: t.url, body: JSON.stringify(buildBody(t, s, turn, sessionId, history)), params };
}

function bodyText(body: unknown): string {
  return typeof body === 'string' ? body : '';
}

function emit(rec: Record<string, unknown>): void {
  console.log(JSON.stringify({ _r: 1, ...rec }));
}

function executeTurn(
  s: PlanSession,
  turn: PlanTurn,
  it: number,
  t: number,
  history: ChatMsg[],
  manual: boolean,
): TurnResult {
  const sessionId = `it${it}`;
  const rid = manual ? `${turn.rid}-m` : turn.rid;
  const intended = Date.now();
  sleep(turn.net_s / 2); // uplink
  const sendStart = Date.now();
  const deadlineMs = turn.deadline_s * 1000;
  const maxText = cfg.client.max_text_chars;

  let att = 0;
  let st = 0;
  let body = '';
  let err: string | null = null;
  let timedOut = false;
  let aborted = false;
  let lastSend = sendStart;
  let waiting: number | null = null;

  for (;;) {
    att++;
    const remaining = deadlineMs - (Date.now() - sendStart);
    if (remaining <= 0) {
      aborted = true;
      break;
    }
    const timeoutMs = Math.min(CLIENT_TIMEOUT_MS, remaining);
    const req = requestArgs(s, turn, sessionId, history, rid, timeoutMs);
    lastSend = Date.now();
    let res;
    if (att === 1 && turn.dup && !manual) {
      // Duplo clique: duas requisições idênticas em paralelo.
      const [primary, dup] = http.batch([req, { ...req, params: { ...req.params, headers: { ...req.params.headers, 'x-request-id': `${rid}-d` } } }]);
      res = primary;
      const dupDone = Date.now();
      emit({
        i: s.i, it, t, rid: `${rid}-d`, dup: true, man: false, st: dup.status, att: 1, to: false, ab: false,
        err: dup.error || null, ttft: null, ts: intended, e2e: dupDone - intended, svc: dupDone - sendStart,
        txt: (dup.status === 200 ? parseAnswer(bodyText(dup.body), cfg.target).text : '').slice(0, maxText),
        ...(dup.status === 200
          ? parseUsage(bodyText(dup.body), cfg.target.stream, cfg.client.usage_paths)
          : { uin: null, uout: null, uemb: null }),
      });
    } else {
      res = http.request(req.method, req.url, req.body, req.params);
    }
    const elapsed = Date.now() - lastSend;
    st = res.status;
    body = bodyText(res.body);
    err = res.error || (st !== 200 ? body.slice(0, 300) : null);
    waiting = res.timings ? res.timings.waiting : null;
    timedOut = looksTimedOut(st, elapsed, timeoutMs);
    if (timedOut && timeoutMs < CLIENT_TIMEOUT_MS) {
      aborted = true; // a paciência do usuário acabou antes do timeout técnico
      break;
    }
    if (!isRetryable(st, timedOut) || att >= cfg.client.retry.max_attempts) break;
    const wait = backoffS(att, cfg.client.retry, turn.jitter[att - 1] ?? 1, headerValue(res.headers, 'Retry-After'));
    if (Date.now() - sendStart + wait * 1000 >= deadlineMs) {
      aborted = true; // desistiu enquanto esperava o retry
      break;
    }
    sleep(wait);
  }

  if (!aborted) sleep(turn.net_s / 2); // downlink
  const done = Date.now();
  const parsed = st === 200 ? parseAnswer(body, cfg.target) : { text: '', parseError: false };
  const sse = cfg.target.stream === 'sse';
  const usage = st === 200 ? parseUsage(body, cfg.target.stream, cfg.client.usage_paths) : { uin: null, uout: null, uemb: null };
  emit({
    i: s.i, it, t, rid, dup: false, man: manual, st: aborted ? 0 : st, att, to: timedOut, ab: aborted,
    err: aborted ? 'client_abort' : parsed.parseError ? 'resposta não-JSON' : err,
    ttft: sse && st === 200 && waiting !== null ? lastSend - intended + waiting + (turn.net_s / 2) * 1000 : null,
    ts: intended, e2e: done - intended, svc: done - sendStart,
    txt: parsed.text.slice(0, maxText),
    ...usage,
  });
  return { st: aborted ? 0 : st, text: parsed.text, aborted };
}

export default function (): void {
  const it = exec.scenario.iterationInTest;
  const s = sessions[it % sessions.length];
  const history: ChatMsg[] = [];
  for (let t = 0; t < s.turns.length; t++) {
    const turn = s.turns[t];
    if (t > 0 && turn.think_s > 0) sleep(turn.think_s);
    let r = executeTurn(s, turn, it, t, history, false);
    const failed = r.aborted || (r.st !== 200 && !INPUT_REJECTED.has(r.st));
    if (failed && turn.retry_roll < s.retry_eager) {
      sleep(turn.manual_delay_s); // usuário reenvia na mão (fonte clássica de retry storm)
      r = executeTurn(s, turn, it, t, history, true);
    }
    if (r.st === 200) {
      history.push({ role: 'user', content: turn.q });
      history.push({ role: 'assistant', content: r.text.slice(0, 500) });
    } else if (r.aborted && turn.leave_roll < 0.5) {
      break; // desistiu da conversa
    }
  }
}

export function handleSummary(data: unknown): Record<string, string> {
  const out: Record<string, string> = {
    stdout: 'ragsim: execução do k6 concluída — o relatório é gerado pelo `ragsim analyze`.\n',
  };
  const path = __ENV.RAGSIM_SUMMARY_PATH;
  if (path) out[path] = JSON.stringify(data);
  return out;
}
