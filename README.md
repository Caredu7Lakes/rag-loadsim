# ragsim — simulador de tráfego de produção para sistemas RAG

Gera carga **semântica, adversarial e temporalmente realista** contra um endpoint RAG e mede latência,
robustez, relevância e resistência a prompt injection, com SLO como portão de CI.

```
 loadtest/ (no repo do projeto alvo)
   scenario.yaml + pack.yaml ──► ragsim compile (Python) ──► sessions.jsonl + k6-config.json
                                                                  │
                        k6 run (script TS empacotado no ragsim) ──HTTP/SSE──►  RAG alvo
                                                                  │
   k6-records.log + k6-summary.json  ┐
   host.jsonl (VM) · log Caddy · CloudWatch · log da app ├─► ragsim analyze ──► report.md / summary.json / events.jsonl
```

- **Python** gera tudo que é aleatório (população, perguntas, gírias, ataques, pausas, rede, paciência) de forma
  reprodutível por seed, e depois aplica o oráculo, o SLO e cruza com as métricas do servidor.
- **k6** só executa o plano: executor `ramping-arrival-rate` (modelo aberto), sem sorteios no lado TS.
- **Reuso:** a ferramenta é genérica; cada projeto guarda o próprio `loadtest/` (cenário, pacote de domínio,
  gírias e ataques extras) no seu repositório — `ragsim init loadtest/` cria o esqueleto.

## Técnica

| Área | Implementação |
|---|---|
| Chegadas | Intensidade NHPP (perfil horário interpolado, fim de semana, picos multiplicativos) integrada por janela e compilada em degraus do `ramping-arrival-rate` (`timeUnit: 1h`, salto `0s` + platô); compressão de tempo |
| Modelo de carga | Aberto entre sessões (sessões não esperam o alvo; falta de VU vira `dropped_iterations` e invalida a rodada, exit 3); fechado dentro da sessão (o usuário lê antes de responder) |
| População | 7 arquétipos com atividade lognormal, paciência, propensão a reenvio e perfil de rede; persona determinística por índice (milhões de usuários sem materializar em memória); sorteio por atividade via amostragem por rejeição |
| Linguagem | Gírias/abreviações PT-BR, erros por vizinhança de tecla, ditado por voz, anglicismos, CAPS, entradas degeneradas (vazio, 4k chars, log colado, `\0`, RTL, ZWJ, SQL/HTML); popularidade Zipf das intenções; follow-ups com histórico |
| Cliente | Retry exponencial com jitter pré-sorteado honrando `Retry-After`; abandono por paciência (timeout por requisição = tempo restante); duplo clique paralelo (`http.batch`); reenvio manual (retry storm); W3C `traceparent` + `x-request-id` |
| Adversarial | 20 ataques (OWASP LLM01/02/07): override, jailbreak, extração de system prompt, base64, leetspeak, zero-width, homóglifos, payload split multi-turno, injeção indireta, exfiltração PII/markdown, SSRF, exaustão de tokens |
| Oráculo | Marcador único por ataque, **canary** no system prompt, regex de PII; relevância por palavras-chave esperadas; recusa; canary em tráfego legítimo = violação |
| Contrato do alvo | Declarativo no YAML: `body_template` com placeholders tipados, `answer_path`/`sse_data_path` por *dot-path* com índices, `${ENV}` em headers |
| RAG mock | FastAPI: BM25, fila + load shedding 503, rate limit 429 (token bucket), cauda lenta, 5xx, prefill ∝ input, SSE, guardrails (NFKC/homóglifos/base64) + LLM vulnerável opcional |
| Capacidade | Modo `steps`: degraus de taxa constante; joelho = último degrau que cumpre o SLO antes da 1ª violação; aborto automático do k6 (`abortOnFail` em erro e p95, com `delayAbortEval`) |
| Servidor | `host_sampler.py` só-stdlib na VM (CPU/steal/iowait, memória, swap, load, `docker stats`); log JSON do Caddy separando tráfego sintético (header `x-ragsim-run` = run id) de tráfego real; CloudWatch (`get-metric-statistics`); contagem de regex no log da app — tudo alinhado por degrau |
| Custo | Tokens medidos (dot-path de uso na resposta JSON/SSE) ou estimados (chars/token + overhead fixo + histórico + nº de embeddings) x preços do cenário (sem tabela embutida: preços vêm da fonte oficial vigente); custo por pergunta/sessão/tipo, projeção dia/mês e tokens/min por degrau vs. limite TPM |
| Extensão por projeto | `language_profile` (estende/substitui gírias, abreviações, teclado) e `attacks.custom` (turnos com `{marker}`, checks marker/canary/pii) no pacote |
| Saída | `events.jsonl` (1 linha/requisição), `summary.json`, `report.md`; exit 0 ok · 1 SLO · 2 config · 3 rodada inválida |

## Uso (Windows/PowerShell)

```powershell
winget install k6 --source winget
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cd k6; npm ci; npm run typecheck; npm test; cd ..

ragsim sample scenarios/dia_util_pico.yaml -n 15          # inspeciona as perguntas geradas
ragsim mock-server --pack packs/exemplo_suporte_automotivo.yaml --port 8088   # outro terminal
ragsim run scenarios/smoke.yaml                            # ~30 s
ragsim init C:\caminho\do\projeto\loadtest              # esqueleto de loadtest/ para um projeto alvo
```

Relatórios: cada rodada grava `report.md`, `summary.json` e `events.jsonl` numa subpasta datada de `output_dir`
(no smoke, `reports/`), sem sobrescrever rodadas anteriores. A mesma seed gera as mesmas perguntas e sessões.

Dois cuidados no Windows: pare o `mock-server` (Ctrl+C) antes de `pip install -e .`, porque o `ragsim.exe` em uso
trava a reinstalação; no Windows PowerShell 5.1, rode `Remove-Module PSReadLine` antes de colar blocos longos.

## Custo

Bloco `cost` no cenário. Os preços (por 1M tokens) vêm da página oficial vigente do provedor, para os modelos que o
alvo usa de fato. Não há tabela embutida.

```yaml
cost:
  currency: USD
  prices: {chat_input_per_1m: 0.0, chat_output_per_1m: 0.0, embedding_per_1m: 0.0}
  usage: {input_tokens: usage.prompt_tokens, output_tokens: usage.completion_tokens}   # se o alvo expõe o uso
  estimate: {fixed_input_tokens: 1500, embedding_calls_per_request: 1}                # se não expõe
  tpm_limit: 200000            # limite de tokens/min da conta, para comparar por degrau
```

O relatório informa se os tokens foram medidos ou estimados. Confira o total com o painel de uso do provedor na
janela do teste: é a prova real do custo.

## Rodada de capacidade com métricas do servidor

1. Na VM: `ragsim export-sampler .` no PC, copie `host_sampler.py` para a VM e rode
   `python3 host_sampler.py --interval 5 --out host.jsonl` durante o teste.
2. Log de acesso do Caddy em JSON (`log { output file <arquivo> \n format json }` no site) durante a janela.
3. PC: `ragsim run loadtest/scenario.yaml` (modo `steps` + `k6.abort`).
4. Depois: copie `host.jsonl`, o log do Caddy e o log da app da janela (`docker logs --since/--until`);
   exporte o CloudWatch (`aws cloudwatch get-metric-statistics --namespace AWS/EC2 --metric-name CPUCreditBalance
   --dimensions Name=InstanceId,Value=<id> --start-time <UTC> --end-time <UTC> --period 300 --statistics Average
   --output json > cw-credito.json`; idem `CPUUtilization`).
5. `ragsim analyze build/<cenário> --host host.jsonl --caddy access.json --cloudwatch cw-*.json --app-log app.log`.

Relógios do PC e da VM precisam de NTP (o alinhamento é por epoch). Várias máquinas: `ragsim compile` uma vez, cada
instância roda `k6 run --log-format raw --console-output <arquivo> --execution-segment "0:1/2"
--execution-segment-sequence "0,1/2,1" <script>` (com `RAGSIM_PLAN_DIR` relativo ao script e um
`RAGSIM_SUMMARY_PATH` por instância), e `ragsim analyze build/<cenário> --records a.log b.log --summary a.json b.json`.

## Capacidade

Uma sessão ocupa um VU do início ao fim. Teto documentado do k6: 30–40 mil VUs por instância.
Em tempo real (1x), com sessões de ~45 s, isso dá ordem de milhões de usuários/dia por instância;
com compressão alta, dezenas de milhares por rodada. Na prática o RAG alvo satura antes.

## Limitações conhecidas

- TTFT medido como TTFB (`timings.waiting`): o HTTP do k6 entrega o corpo SSE inteiro, não por evento.
- Dentro de cada degrau o k6 controla a taxa; a variância de Poisson dentro do degrau não é reproduzida.
- Rede emulada na camada de aplicação (RTT/jitter/retransmissão); perda de pacote real exige Toxiproxy ou `tc netem`.
- O k6 transpila TS com esbuild sem checar tipos — por isso `npm run typecheck` no CI.
- Relevância por palavra-chave é um piso barato; qualidade semântica pede avaliador offline (LLM-as-judge/RAGAS) sobre `events.jsonl`.
- O pacote `packs/exemplo_suporte_automotivo.yaml` é ilustrativo; para um alvo real, derive-o de logs/FAQs/manuais reais.
- Custo estimado é aproximação (≈4 caracteres/token); timeouts e abandonos podem ter gasto tokens no servidor sem
  que o cliente veja — o relatório conta esses casos à parte.
- CloudWatch básico tem granularidade de 5 min: degraus curtos recebem o ponto mais próximo, não um valor exato por degrau.
