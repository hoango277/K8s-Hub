# Module: Root Cause Analysis (Groot-style event graph)

Plan and rationale: `docs/ke-hoach/rca-groot.md`, `docs/ke-hoach/rca-baro.md`. What runs today: `docs/hien-trang-codebase.md` §3.12.

```
snapshot → topology → event history → detectors → causal graph → ranking → (LLM check + report)
                                       └ Multi-source BARO (which service) ┘
```

**Reading it for the first time:** the method itself is about 360 lines; everything else reads data, stores results or
draws conclusions from them. In this order: `pipeline.analyze` (the seven steps) → `detectors/__init__.py: change_point` →
`baro.py: _ask_baro` → `causality.build` and `edge_weight` → `ranking.pagerank` and `rank` → `combine.py`. `rules.py` is a
table: look a rule up when you need it.

| File | Responsibility |
|---|---|
| `model.py` | Entity, Event, Evidence (≤300 chars), CausalEdge, Hypothesis; 35 event types with root-cause priors |
| `snapshot.py` | One parallel read of the WHOLE cluster: 12 kinds + nodes, Secret metadata, Argo CD apps |
| `topology.py` | Cluster-wide dependency graph: Kubernetes structure + "calls" from config, metrics, traces, logs (each edge keeps its sources); scope expansion |
| `events_store.py` | Kubernetes events: API (≤1 h) + Loki history (`job="kubernetes-events"`, JSON lines written by Alloy) |
| `detectors/` | pods, workloads, nodes, changes (+ControllerRevision, Argo CD, Helm, Secret metadata), metrics (change-point, seasonal, leak), logs (Drain3, 6 h baseline, host mentions), traces, dependencies (Beyla client metrics) |
| `baro.py` | Multi-source BARO (authors' code: `fse-baro`, `RCAEval`) ranks the services from metrics + logs |
| `combine.py` | The final causes: graph causes that explain a service BARO ranked, then the other graph causes, then services nothing explains |
| `rules.py` | 137 causal rules as data; relations may chain (`owner+callee+pods`) for failures that travel along dependencies; when a workload's calls are unknown, a change of a workload next to it is a weak suspect (`unmapped_peers`) |
| `causality.py` | Builds the event graph backwards from symptoms; no rule, no edge |
| `ranking.py` | Personalized PageRank (`networkx`) on the reversed graph × type prior, root bonus, earlier wins ties |
| `pipeline.py` | `analyze()` (deterministic, no LLM) and stored runs (`rca_runs`), step progress |
| `remediation.py` | Fix candidates derived from event facts (rollback image, scale back) or advice (the `_ADVICE` table) |
| `access.py` | Reading stored runs: who may see which, and their causes |
| `report.py` | LLM verification with a fixed read-only tool budget, JSON report, deterministic validator |

Entry points: `api/v1/rca.py` (REST + SSE), `tools/builtin/rca.py` (`diagnose_incident` chat tool).
