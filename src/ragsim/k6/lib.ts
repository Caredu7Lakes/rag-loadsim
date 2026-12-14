// Funções puras (sem imports do k6): testáveis no Node e reutilizadas pelo script k6.

export interface ChatMsg {
  role: 'user' | 'assistant';
  content: string;
}

export interface RetryCfg {
  max_attempts: number;
  base_backoff_s: number;
  max_backoff_s: number;
  honor_retry_after: boolean;
}

export interface TargetCfg {
  url: string;
  method: 'POST' | 'GET';
  headers: Record<string, string>;
  body_template: unknown | null;
  answer_path: string;
  stream: 'none' | 'sse';
  sse_data_path: string;
  sse_done_marker: string;
  send_history: boolean;
}

export interface PlanTurn {
  q: string;
  kind: string;
  think_s: number;
  net_s: number;
  deadline_s: number;
  dup: boolean;
  retry_roll: number;
  manual_delay_s: number;
  leave_roll: number;
  jitter: number[];
  rid: string;
  trace: string;
}

export interface PlanSession {
  i: number;
  user_id: string;
  archetype: string;
  retry_eager: number;
  turns: PlanTurn[];
}

export const DEFAULT_BODY = {
  query: '{{query}}',
  user_id: '{{user_id}}',
  session_id: '{{session_id}}',
  history: '{{history}}',
};

const PH = /\{\{(\w+)\}\}/g;
const PH_WHOLE = /^\{\{(\w+)\}\}$/;
const ENV = /\$\{([A-Z0-9_]+)\}/g;
export const RETRYABLE = new Set([429, 502, 503, 504]);

/** Substitui placeholders; um valor que é exatamente "{{x}}" recebe o valor com o tipo original. */
export function render(tpl: unknown, values: Record<string, unknown>): unknown {
  if (Array.isArray(tpl)) return tpl.map((v) => render(v, values));
  if (tpl !== null && typeof tpl === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(tpl as Record<string, unknown>)) out[k] = render(v, values);
    return out;
  }
  if (typeof tpl === 'string') {
    const whole = PH_WHOLE.exec(tpl);
    if (whole && whole[1] in values) return values[whole[1]];
    return tpl.replace(PH, (m, name: string) => (name in values ? String(values[name]) : m));
  }
  return tpl;
}

/** Caminho por pontos com índices: "choices.0.message.content". */
export function extractPath(data: unknown, path: string): unknown {
  let cur: unknown = data;
  if (!path) return cur;
  for (const part of path.split('.')) {
    if (Array.isArray(cur) && /^-?\d+$/.test(part)) {
      const idx = Number(part);
      const real = idx < 0 ? cur.length + idx : idx;
      cur = real >= 0 && real < cur.length ? cur[real] : undefined;
    } else if (cur !== null && typeof cur === 'object') {
      cur = (cur as Record<string, unknown>)[part];
    } else {
      return undefined;
    }
    if (cur === undefined || cur === null) return undefined;
  }
  return cur;
}

/** Expande ${VAR} a partir do ambiente; variável ausente é erro (falha cedo, no init). */
export function expandHeaders(headers: Record<string, string>, env: Record<string, string | undefined>) {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(headers)) {
    out[k] = v.replace(ENV, (_m, name: string) => {
      const val = env[name];
      if (val === undefined) throw new Error(`variável de ambiente ausente: ${name}`);
      return val;
    });
  }
  return out;
}

/** Concatena os deltas de um corpo SSE já recebido. */
export function parseSse(body: string, dataPath: string, doneMarker: string): string {
  const parts: string[] = [];
  for (const raw of body.split(/\r?\n/)) {
    if (!raw.startsWith('data:')) continue;
    const data = raw.slice(5).trim();
    if (data === doneMarker) break;
    let piece: unknown;
    try {
      piece = extractPath(JSON.parse(data), dataPath);
    } catch {
      piece = data;
    }
    if (piece !== undefined && piece !== null && piece !== '') parts.push(String(piece));
  }
  return parts.join('');
}

export function parseAnswer(body: string, target: TargetCfg): { text: string; parseError: boolean } {
  if (target.stream === 'sse') return { text: parseSse(body, target.sse_data_path, target.sse_done_marker), parseError: false };
  try {
    const v = extractPath(JSON.parse(body), target.answer_path);
    return { text: v === undefined || v === null ? '' : String(v), parseError: false };
  } catch {
    return { text: body, parseError: true };
  }
}

export function buildBody(target: TargetCfg, s: PlanSession, turn: PlanTurn, sessionId: string, history: ChatMsg[]) {
  return render(target.body_template ?? DEFAULT_BODY, {
    query: turn.q,
    user_id: s.user_id,
    session_id: sessionId,
    request_id: turn.rid,
    history: target.send_history ? history : [],
  });
}

export function isRetryable(status: number, timedOut: boolean): boolean {
  return RETRYABLE.has(status) || (status === 0 && !timedOut);
}

/** Backoff exponencial com jitter pré-sorteado; Retry-After (segundos) tem precedência se maior. */
export function backoffS(attempt: number, cfg: RetryCfg, jitter: number, retryAfter: string | undefined): number {
  let b = Math.min(cfg.max_backoff_s, cfg.base_backoff_s * 2 ** (attempt - 1)) * jitter;
  if (cfg.honor_retry_after && retryAfter !== undefined) {
    const ra = Number(retryAfter);
    if (Number.isFinite(ra) && ra >= 0) b = Math.max(b, Math.min(ra, cfg.max_backoff_s));
  }
  return b;
}

export function headerValue(headers: Record<string, string>, name: string): string | undefined {
  const lower = name.toLowerCase();
  for (const [k, v] of Object.entries(headers)) if (k.toLowerCase() === lower) return v;
  return undefined;
}

/** Timeout detectado por tempo (não dependemos de códigos de erro específicos do k6). */
export function looksTimedOut(status: number, elapsedMs: number, timeoutMs: number): boolean {
  return status === 0 && elapsedMs >= timeoutMs * 0.97;
}

export interface UsagePaths {
  input_tokens?: string | null;
  output_tokens?: string | null;
  embedding_tokens?: string | null;
}

export interface Usage {
  uin: number | null;
  uout: number | null;
  uemb: number | null;
}

/** Uso de tokens exposto pelo alvo (JSON ou qualquer evento SSE; vale o último encontrado). */
export function parseUsage(body: string, stream: 'none' | 'sse', paths: UsagePaths): Usage {
  const out: Usage = { uin: null, uout: null, uemb: null };
  if (!paths || !(paths.input_tokens || paths.output_tokens || paths.embedding_tokens)) return out;
  const docs: unknown[] = [];
  if (stream === 'sse') {
    for (const raw of body.split(/\r?\n/)) {
      if (!raw.startsWith('data:')) continue;
      try {
        docs.push(JSON.parse(raw.slice(5).trim()));
      } catch {
        /* evento não-JSON */
      }
    }
  } else {
    try {
      docs.push(JSON.parse(body));
    } catch {
      return out;
    }
  }
  const pick = (path: string | null | undefined): number | null => {
    if (!path) return null;
    let found: number | null = null;
    for (const d of docs) {
      const v = Number(extractPath(d, path));
      if (extractPath(d, path) !== undefined && Number.isFinite(v)) found = v;
    }
    return found;
  };
  return { uin: pick(paths.input_tokens), uout: pick(paths.output_tokens), uemb: pick(paths.embedding_tokens) };
}
