"use client";

import { useMemo, useState } from "react";

import { CATEGORY, clock } from "@/components/rca/shared";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type {
  DependencySource,
  RcaEdge,
  RcaEvent,
  RcaHypothesis,
  RcaTopology,
  RcaTopologyEdge,
  RcaTopologyNode,
} from "@/types/rca";

/*
 * The service map of a diagnosis, drawn the way service-map tools agree on:
 * - layered, left to right in call order: callers (closer to users) on the left, what they
 *   depend on — the likelier root causes — on the right (Datadog Service Map, Grafana's node
 *   graph "Layered" layout for service graphs, Kiali's dagre default);
 * - one card per workload with its pods and the Services in front of it inside — the
 *   vertical "runs on / part of" stack next to the horizontal calls (Dynatrace Smartscape);
 * - the card's mark takes the worst state of anything in it (Datadog's monitor ring);
 * - unconnected cards stand apart from the network (Grafana node graph);
 * - selecting a card brings up its neighbours and its details (Dynatrace, Kiali).
 */

const CARD_W = 208;
const CARD_H = 78;
const COL_GAP = 72;
const ROW_GAP = 18;
const PAD = 16;
const PODS_SHOWN = 6;

type Status = "cause" | "symptom" | "event" | "ok";

const STATUS: Record<Status, { label: string; bar: string; dot: string }> = {
  cause: { label: "Root-cause candidate", bar: "fill-[var(--brand)]", dot: "fill-[var(--brand)]" },
  symptom: { label: "Symptom", bar: "fill-[var(--destructive)]", dot: "fill-[var(--destructive)]" },
  event: { label: "Other event", bar: "fill-[var(--warning)]", dot: "fill-[var(--warning)]" },
  ok: { label: "Nothing detected", bar: "fill-[var(--border)]", dot: "fill-[var(--border)]" },
};

const OBSERVED: DependencySource[] = ["metric", "trace", "log"];

interface Card {
  node: RcaTopologyNode;
  pods: RcaTopologyNode[];
  services: RcaTopologyNode[];
  events: RcaEvent[];
  status: Status;
  rank?: number;
}

interface Link {
  from: string;
  to: string;
  kind: "calls" | "uses" | "runs_on" | "causal";
  observed: boolean;
  title: string;
}

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/**
 * The entity's key as the backend builds it (`Entity.key`), from its parts. Not read
 * from a field: runs stored before the field was renamed to `id` have it redacted.
 */
function entityKey(e: { kind: string; namespace: string | null; name: string }): string {
  return `${e.kind}/${e.namespace || "-"}/${e.name}`;
}

function entityKeyOf(ev: RcaEvent | undefined): string {
  return ev ? entityKey(ev.entity) : "";
}

function worst(a: Status, b: Status): Status {
  const order: Status[] = ["cause", "symptom", "event", "ok"];
  return order.indexOf(a) < order.indexOf(b) ? a : b;
}

/** Cards with what is inside them and their worst state; the card of every entity key. */
function cardsOf(topology: RcaTopology, events: RcaEvent[], hypotheses: RcaHypothesis[], seeds: Set<string>) {
  const cards = new Map<string, Card>();
  for (const n of topology.nodes) {
    if (!n.parent) cards.set(entityKey(n), { node: n, pods: [], services: [], events: [], status: "ok" });
  }
  const cardOf = new Map<string, string>([...cards.keys()].map((k) => [k, k]));
  for (const n of topology.nodes) {
    const card = n.parent ? cards.get(n.parent) : undefined;
    if (!card) continue;
    (n.kind === "Pod" ? card.pods : card.services).push(n);
    cardOf.set(entityKey(n), entityKey(card.node));
  }
  const rankOf = new Map(hypotheses.map((h) => [h.event_id, h.rank]));
  const podStatus = new Map<string, Status>();
  for (const ev of events) {
    const card = cards.get(cardOf.get(entityKey(ev.entity)) ?? "");
    if (!card) continue;
    card.events.push(ev);
    const rank = rankOf.get(ev.id);
    const s: Status = rank !== undefined ? "cause" : seeds.has(ev.id) ? "symptom" : "event";
    card.status = worst(card.status, s);
    if (rank !== undefined) card.rank = Math.min(card.rank ?? rank, rank);
    if (ev.entity.kind === "Pod") podStatus.set(entityKey(ev.entity), worst(podStatus.get(entityKey(ev.entity)) ?? "ok", s));
  }
  for (const card of cards.values()) card.events.sort((a, b) => a.start.localeCompare(b.start));
  return { cards, cardOf, podStatus };
}

function linksOf(topology: RcaTopology, edges: RcaEdge[], events: Map<string, RcaEvent>, cardOf: Map<string, string>) {
  const links: Link[] = topology.edges.map((e: RcaTopologyEdge) => ({
    from: e.source,
    to: e.target,
    kind: e.kind,
    observed: e.sources.some((s) => OBSERVED.includes(s)),
    title:
      e.kind === "calls"
        ? `Calls (seen in ${e.sources.join(", ") || "?"})`
        : e.kind === "uses"
          ? "Uses"
          : "Runs on",
  }));
  // Causal links between two cards: what the rules connected, even with no call seen.
  const seen = new Set<string>();
  for (const e of edges) {
    const a = cardOf.get(entityKeyOf(events.get(e.cause)));
    const b = cardOf.get(entityKeyOf(events.get(e.effect)));
    if (!a || !b || a === b || seen.has(`${a}→${b}`)) continue;
    seen.add(`${a}→${b}`);
    links.push({ from: a, to: b, kind: "causal", observed: false, title: `Causal link (${e.rule}): ${e.why}` });
  }
  return links;
}

/**
 * Declared calls of a workload that declares more than MAX_DECLARED. Such a config is a shared
 * service registry mounted everywhere (SocialNetwork's service-config.json names every service):
 * it says who may be called, not who calls whom, and drawing it buries the calls that were seen
 * under an all-to-all mesh. Service-map tools draw observed traffic only (Kiali, Grafana's
 * service graph, Datadog); these show for the selected or hovered card alone.
 */
const MAX_DECLARED = 4;

function foldedOf(links: Link[]): Set<Link> {
  const declared = links.filter((l) => l.kind === "calls" && !l.observed);
  const fan = new Map<string, number>();
  for (const l of declared) fan.set(l.from, (fan.get(l.from) ?? 0) + 1);
  return new Set(declared.filter((l) => (fan.get(l.from) ?? 0) > MAX_DECLARED));
}

/** Layers by call depth (longest path from the cards nobody calls); unconnected cards apart. */
function layout(keys: string[], links: Link[], cards: Map<string, Card>) {
  const shown = new Set(keys);
  const flow = links.filter((l) => l.kind !== "causal" && shown.has(l.from) && shown.has(l.to));
  const linked = new Set(links.filter((l) => shown.has(l.from) && shown.has(l.to)).flatMap((l) => [l.from, l.to]));
  const network = keys.filter((k) => linked.has(k));
  const apart = keys.filter((k) => !linked.has(k));
  const depth = new Map(network.map((k) => [k, 0]));
  for (let i = 0; i < network.length; i++) {
    let changed = false;
    for (const l of flow) {
      const d = depth.get(l.from)! + 1;
      if (d > depth.get(l.to)! && d < network.length) {
        depth.set(l.to, d);
        changed = true;
      }
    }
    if (!changed) break;
  }
  const columns = new Map<number, string[]>();
  for (const k of network) columns.set(depth.get(k)!, [...(columns.get(depth.get(k)!) ?? []), k]);
  const order: Status[] = ["cause", "symptom", "event", "ok"];
  const slot = new Map<string, number>();
  const placed = new Map<string, { x: number; y: number }>();
  let tallest = 0;
  for (const [col, ks] of [...columns.entries()].sort((a, b) => a[0] - b[0])) {
    const parents = (k: string) => flow.filter((l) => l.to === k && slot.has(l.from)).map((l) => slot.get(l.from)!);
    const mean = (k: string) => {
      const p = parents(k);
      return p.length ? p.reduce((s, v) => s + v, 0) / p.length : Number.POSITIVE_INFINITY;
    };
    ks.sort(
      (a, b) =>
        mean(a) - mean(b) ||
        order.indexOf(cards.get(a)!.status) - order.indexOf(cards.get(b)!.status) ||
        a.localeCompare(b),
    );
    ks.forEach((k, row) => {
      slot.set(k, row);
      placed.set(k, { x: PAD + col * (CARD_W + COL_GAP), y: PAD + row * (CARD_H + ROW_GAP) });
    });
    tallest = Math.max(tallest, ks.length);
  }
  const cols = Math.max(1, columns.size, Math.min(apart.length, 4));
  const width = PAD * 2 + cols * CARD_W + (cols - 1) * COL_GAP;
  const apartTop = PAD + tallest * (CARD_H + ROW_GAP) + (tallest ? 28 : 0);
  const perRow = Math.max(1, Math.floor((width - PAD * 2 + COL_GAP) / (CARD_W + COL_GAP)));
  apart.forEach((k, i) => {
    placed.set(k, {
      x: PAD + (i % perRow) * (CARD_W + COL_GAP),
      y: apartTop + Math.floor(i / perRow) * (CARD_H + ROW_GAP),
    });
  });
  const apartRows = Math.ceil(apart.length / perRow);
  const height = apart.length ? apartTop + apartRows * (CARD_H + ROW_GAP) + PAD : PAD * 2 + tallest * (CARD_H + ROW_GAP);
  return { placed, width, height, apartTop: apart.length && network.length ? apartTop - 18 : null };
}

export function TopologyMap({
  topology,
  events,
  edges,
  hypotheses,
  seeds,
  focus,
  onSelectEvent,
}: {
  topology: RcaTopology;
  events: RcaEvent[];
  edges: RcaEdge[];
  hypotheses: RcaHypothesis[];
  seeds: string[];
  /** The diagnosed namespace: other namespaces are named on their cards. */
  focus: string;
  onSelectEvent: (id: string) => void;
}) {
  const byId = useMemo(() => new Map(events.map((e) => [e.id, e])), [events]);
  const { cards, cardOf, podStatus } = useMemo(
    () => cardsOf(topology, events, hypotheses, new Set(seeds)),
    [topology, events, hypotheses, seeds],
  );
  const links = useMemo(() => linksOf(topology, edges, byId, cardOf), [topology, edges, byId, cardOf]);
  const folded = useMemo(() => foldedOf(links), [links]);
  // What the layout and the incident view are built from: everything but the folded calls, so
  // selecting a card adds lines without moving the cards.
  const base = useMemo(() => links.filter((l) => !folded.has(l)), [links, folded]);
  const [whole, setWhole] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [hovered, setHovered] = useState<string | null>(null);

  // Around the incident: cards with an event, what the rules linked, and their direct neighbours.
  const incident = useMemo(() => {
    const hot = new Set([...cards.values()].filter((c) => c.status !== "ok").map((c) => entityKey(c.node)));
    const keep = new Set(hot);
    for (const l of base) {
      if (hot.has(l.from)) keep.add(l.to);
      if (hot.has(l.to)) keep.add(l.from);
    }
    return keep;
  }, [cards, base]);
  const keys = useMemo(
    () => [...cards.keys()].filter((k) => whole || incident.size === 0 || incident.has(k)),
    [cards, whole, incident],
  );
  const { placed, width, height, apartTop } = useMemo(() => layout(keys, base, cards), [keys, base, cards]);
  const focusKey = hovered ?? selected;
  const shownLinks = [...base, ...[...folded].filter((l) => l.from === focusKey || l.to === focusKey)].filter(
    (l) => placed.has(l.from) && placed.has(l.to),
  );
  const near = useMemo(() => {
    if (!focusKey) return null;
    const s = new Set([focusKey]);
    for (const l of shownLinks) {
      if (l.from === focusKey) s.add(l.to);
      if (l.to === focusKey) s.add(l.from);
    }
    return s;
  }, [focusKey, shownLinks]);
  const picked = selected ? cards.get(selected) : undefined;

  if (cards.size === 0) {
    return <p className="text-sm text-[var(--muted-foreground)]">No workload was found in the analysed namespaces.</p>;
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-[var(--muted-foreground)]">
          {keys.length} of {cards.size} cards{topology.truncated ? " (the map stops at 60)" : ""}. Select one for its
          neighbours and events.
          {folded.size > 0 &&
            ` ${folded.size} calls declared in shared config (a workload naming more than ${MAX_DECLARED}) are drawn for the selected card only.`}
        </p>
        {incident.size > 0 && incident.size < cards.size && (
          <div role="group" aria-label="Map view" className="flex rounded-md border p-0.5">
            <Button size="sm" variant={whole ? "ghost" : "primary"} aria-pressed={!whole} onClick={() => setWhole(false)}>
              Around the incident
            </Button>
            <Button size="sm" variant={whole ? "primary" : "ghost"} aria-pressed={whole} onClick={() => setWhole(true)}>
              Everything ({cards.size})
            </Button>
          </div>
        )}
      </div>

      <div className="overflow-x-auto rounded-lg border bg-[var(--card)]">
        <svg
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="group"
          aria-label={`Service map: ${keys.length} workloads and resources, callers on the left, what they call on the right.`}
          className="block"
        >
          <defs>
            <marker id="topo-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0,0 L10,5 L0,10 z" className="fill-[var(--muted-foreground)]" />
            </marker>
            <marker id="topo-arrow-brand" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M0,0 L10,5 L0,10 z" className="fill-[var(--brand)]" />
            </marker>
          </defs>

          {apartTop !== null && (
            <text x={PAD} y={apartTop} className="fill-[var(--muted-foreground)] text-[11px]">
              No call seen to or from these
            </text>
          )}

          {shownLinks.map((l) => {
            const a = placed.get(l.from)!;
            const b = placed.get(l.to)!;
            const forward = b.x > a.x;
            const x1 = forward ? a.x + CARD_W : a.x;
            const x2 = forward ? b.x : b.x + CARD_W;
            const y1 = a.y + CARD_H / 2;
            const y2 = b.y + CARD_H / 2;
            const bend = forward ? COL_GAP / 2 : -COL_GAP / 2;
            const d =
              a.x === b.x
                ? `M${a.x + CARD_W},${y1} C${a.x + CARD_W + 44},${y1} ${b.x + CARD_W + 44},${y2} ${b.x + CARD_W + 2},${y2}`
                : `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2 + (forward ? -2 : 2)},${y2}`;
            const causal = l.kind === "causal";
            const dim = near && !(near.has(l.from) && near.has(l.to));
            return (
              <path
                key={`${l.kind}:${l.from}→${l.to}`}
                d={d}
                fill="none"
                markerEnd={causal ? "url(#topo-arrow-brand)" : "url(#topo-arrow)"}
                strokeWidth={causal ? 2 : l.kind === "calls" ? 1.5 : 1}
                strokeDasharray={causal ? "6 4" : l.kind !== "calls" ? "2 3" : l.observed ? undefined : "5 3"}
                className={cn(
                  "transition-opacity motion-reduce:transition-none",
                  causal ? "stroke-[var(--brand)]" : "stroke-[var(--muted-foreground)]",
                  dim ? "opacity-15" : causal ? "opacity-100" : "opacity-60",
                )}
              >
                <title>{l.title}</title>
              </path>
            );
          })}

          {keys.map((k) => {
            const card = cards.get(k)!;
            const { x, y } = placed.get(k)!;
            const n = card.node;
            const isSelected = selected === k;
            const dim = near && !near.has(k);
            const kind = n.sub || n.kind;
            const where = n.namespace && n.namespace !== focus ? `${kind} · ${n.namespace}` : kind;
            const label = `${kind} ${n.name}: ${STATUS[card.status].label.toLowerCase()}, ${card.events.length} event${
              card.events.length === 1 ? "" : "s"
            }${card.rank ? `, root-cause candidate #${card.rank}` : ""}`;
            return (
              <g
                key={k}
                role="button"
                tabIndex={0}
                aria-label={label}
                aria-pressed={isSelected}
                onClick={() => setSelected(isSelected ? null : k)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    setSelected(isSelected ? null : k);
                  }
                }}
                onMouseEnter={() => setHovered(k)}
                onMouseLeave={() => setHovered(null)}
                onFocus={() => setHovered(k)}
                onBlur={() => setHovered(null)}
                className={cn(
                  "group cursor-pointer outline-none transition-opacity motion-reduce:transition-none",
                  dim && "opacity-35",
                )}
              >
                <rect
                  x={x}
                  y={y}
                  width={CARD_W}
                  height={CARD_H}
                  rx={8}
                  className={cn(
                    "fill-[var(--background)] stroke-[var(--border)]",
                    "group-hover:stroke-[var(--muted-foreground)] group-focus-visible:stroke-[var(--ring)]",
                    isSelected && "stroke-[var(--foreground)]",
                  )}
                  strokeWidth={isSelected ? 2.5 : 1}
                />
                <rect x={x} y={y} width={5} height={CARD_H} rx={2} className={STATUS[card.status].bar} />
                <text x={x + 14} y={y + 18} className="fill-[var(--muted-foreground)] text-[10px]">
                  {clip(where, 30)}
                </text>
                <text x={x + 14} y={y + 35} className="fill-[var(--foreground)] font-mono text-[12px] font-semibold">
                  {clip(n.name, 24)}
                </text>
                {card.services.length > 0 && (
                  <text x={x + 14} y={y + 51} className="fill-[var(--muted-foreground)] text-[10px]">
                    {clip(`svc ${card.services.map((s) => s.name).join(", ")}`, 34)}
                  </text>
                )}
                {card.pods.slice(0, PODS_SHOWN).map((p, i) => (
                  <circle
                    key={entityKey(p)}
                    cx={x + 18 + i * 13}
                    cy={y + CARD_H - 12}
                    r={4.5}
                    className={cn(STATUS[podStatus.get(entityKey(p)) ?? "ok"].dot, "stroke-[var(--muted-foreground)]")}
                    strokeWidth={0.75}
                  >
                    <title>{`Pod ${p.name}`}</title>
                  </circle>
                ))}
                {card.pods.length > 0 && (
                  <text
                    x={x + 18 + Math.min(card.pods.length, PODS_SHOWN) * 13}
                    y={y + CARD_H - 8}
                    className="fill-[var(--muted-foreground)] text-[10px]"
                  >
                    {card.pods.length} pod{card.pods.length === 1 ? "" : "s"}
                  </text>
                )}
                {card.rank !== undefined && (
                  <g>
                    <rect x={x + CARD_W - 34} y={y + 8} width={26} height={18} rx={9} className="fill-[var(--primary)]" />
                    <text
                      x={x + CARD_W - 21}
                      y={y + 21}
                      textAnchor="middle"
                      className="fill-[var(--primary-foreground)] text-[11px] font-semibold"
                    >
                      #{card.rank}
                    </text>
                  </g>
                )}
              </g>
            );
          })}
        </svg>
      </div>

      <TopologyLegend />

      {picked && (
        <div className="rounded-lg border bg-[var(--card)] p-4">
          <div className="flex items-start justify-between gap-2">
            <div>
              <p className="text-xs text-[var(--muted-foreground)]">{picked.node.sub || picked.node.kind}</p>
              <p className="font-mono text-sm font-semibold">
                {picked.node.namespace ? `${picked.node.namespace}/` : ""}
                {picked.node.name}
              </p>
            </div>
            <Button size="sm" variant="ghost" onClick={() => setSelected(null)}>
              Close
            </Button>
          </div>
          <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            {picked.services.length > 0 && (
              <>
                <dt className="text-[var(--muted-foreground)]">Services</dt>
                <dd className="font-mono">{picked.services.map((s) => s.name).join(", ")}</dd>
              </>
            )}
            {picked.pods.length > 0 && (
              <>
                <dt className="text-[var(--muted-foreground)]">Pods</dt>
                <dd className="font-mono break-all">{picked.pods.map((p) => p.name).join(", ")}</dd>
              </>
            )}
            <dt className="text-[var(--muted-foreground)]">Calls</dt>
            <dd>{neighbours(links, entityKey(picked.node), "out", cards)}</dd>
            <dt className="text-[var(--muted-foreground)]">Called by</dt>
            <dd>{neighbours(links, entityKey(picked.node), "in", cards)}</dd>
          </dl>
          {picked.events.length === 0 ? (
            <p className="mt-3 text-sm text-[var(--muted-foreground)]">No event was detected here in the window.</p>
          ) : (
            <ul className="mt-3 space-y-1">
              {picked.events.map((ev) => (
                <li key={ev.id}>
                  <button
                    type="button"
                    onClick={() => onSelectEvent(ev.id)}
                    className="flex w-full items-start gap-2 rounded-md px-2 py-1 text-left text-sm hover:bg-[var(--muted)] focus-visible:outline-2 focus-visible:outline-[var(--ring)]"
                  >
                    <Badge tone={CATEGORY[ev.category].tone}>{ev.title}</Badge>
                    <span className="min-w-0 flex-1 break-words text-[var(--muted-foreground)]">{ev.summary}</span>
                    <span className="shrink-0 font-mono text-xs text-[var(--muted-foreground)]">{clock(ev.start)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function neighbours(links: Link[], key: string, way: "in" | "out", cards: Map<string, Card>): string {
  const names = links
    .filter((l) => l.kind === "calls" && (way === "out" ? l.from === key : l.to === key))
    .map((l) => cards.get(way === "out" ? l.to : l.from)?.node.name)
    .filter(Boolean);
  return names.length ? names.join(", ") : "none seen";
}

export function TopologyLegend() {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-[var(--muted-foreground)]" aria-label="Map legend">
      {(Object.keys(STATUS) as Status[]).map((s) => (
        <li key={s} className="flex items-center gap-1.5">
          <svg aria-hidden width="10" height="10">
            <rect width="10" height="10" rx="2" className={STATUS[s].bar} />
          </svg>
          {STATUS[s].label}
        </li>
      ))}
      <li className="flex items-center gap-1.5">
        <svg aria-hidden width="22" height="6">
          <line x1="0" y1="3" x2="22" y2="3" strokeWidth="1.5" className="stroke-[var(--muted-foreground)]" />
        </svg>
        Call seen (metrics, traces, logs)
      </li>
      <li className="flex items-center gap-1.5">
        <svg aria-hidden width="22" height="6">
          <line x1="0" y1="3" x2="22" y2="3" strokeWidth="1.5" strokeDasharray="5 3" className="stroke-[var(--muted-foreground)]" />
        </svg>
        Call declared (config)
      </li>
      <li className="flex items-center gap-1.5">
        <svg aria-hidden width="22" height="6">
          <line x1="0" y1="3" x2="22" y2="3" strokeWidth="2" strokeDasharray="6 4" className="stroke-[var(--brand)]" />
        </svg>
        Causal link
      </li>
    </ul>
  );
}
