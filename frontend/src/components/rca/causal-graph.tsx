"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Graph, layout as place } from "@dagrejs/dagre";
import { Check } from "lucide-react";

import { CATEGORY, clock, entityLabel } from "@/components/rca/shared";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";
import type { EventCategory, RcaEdge, RcaEntity, RcaEvent, RcaGraph } from "@/types/rca";

/*
 * The causal graph, read like a sentence: causes in the first column, the symptoms they end in in
 * the last, and on each arrow why the one leads to the other. A symptom no rule explains gets a
 * question mark where its cause would be. The same drawing serves both directions:
 *
 *   cause to effect   arrows run from cause to symptom
 *   tracing back      (`scores` given) arrows run back from the symptoms, the way PageRank walks,
 *                     and every event shows its score
 *
 * dagre places the cards and routes the arrows, so that nothing covers anything else.
 */

/** Widths of a card and of the words on an arrow, and the space around those. The first that fits is used. */
const LAYOUTS = [
  { across: true, card: 272, why: 176, gap: 72 },
  { across: true, card: 236, why: 136, gap: 36 },
  { across: false, card: 272, why: 176, gap: 40 }, // top to bottom: a long chain, or a phone
];
type Layout = (typeof LAYOUTS)[number];
const WHY_UP_TO = 8; // links; with more the words would push the cards apart

/** A kind's outline in a 44 × 44 box, so it can be told apart without its colour. */
const SHAPE: Record<EventCategory, string> = {
  change: "M22,1 L43,22 L22,43 L1,22 z",
  resource: "M12,3 L32,3 L43,22 L32,41 L12,41 L1,22 z",
  state: "M9,4 H35 Q40,4 40,9 V35 Q40,40 35,40 H9 Q4,40 4,35 V9 Q4,4 9,4 z",
  symptom: "M22,2 A20,20 0 1 1 21.9,2 z",
  dependency: "M22,2 L42,17 L34,41 L10,41 L2,17 z",
};

export function EventMark({
  category,
  linked = true,
  size = 44,
}: {
  category: EventCategory;
  /** false: found, but it explains no symptom. */
  linked?: boolean;
  size?: number;
}) {
  const { icon: Icon, text } = CATEGORY[category];
  return (
    <span aria-hidden className={cn("relative flex shrink-0 items-center justify-center", text)} style={{ width: size, height: size }}>
      <svg viewBox="0 0 44 44" className="absolute inset-0 size-full overflow-visible">
        <path
          d={SHAPE[category]}
          className={linked ? "fill-current" : "fill-[var(--card)] stroke-current"}
          strokeWidth={linked ? 0 : 1.5 * (44 / size)}
          strokeDasharray={linked ? undefined : "4 3"}
        />
      </svg>
      <Icon style={{ width: size * 0.45, height: size * 0.45 }} className={cn("relative", linked && "text-[var(--card)]")} />
    </span>
  );
}

export function CausalGraph({
  graph,
  events,
  focus,
  end,
  rootCause,
  path,
  scores,
  play = 0,
  selected,
  onSelect,
}: {
  graph: RcaGraph;
  /** The events to draw. */
  events: RcaEvent[];
  /** The diagnosed namespace: services elsewhere show theirs. */
  focus: string;
  /** When the diagnosis ran. */
  end: string;
  /** The event the AI named as the root cause. */
  rootCause?: string;
  /** The selected cause, then every event it leads to. */
  path: string[];
  scores?: Record<string, number>;
  /** Raise it to draw the walk again, arrow by arrow from the symptoms. */
  play?: number;
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    if (!box.current) return;
    const seen = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    seen.observe(box.current);
    return () => seen.disconnect();
  }, []);

  const back = scores !== undefined;
  const view = useMemo(() => {
    const views = LAYOUTS.map((l) => arrange(events, graph.edges, l, back, rootCause));
    return views.find((v) => v.width <= width) ?? views.reduce((a, b) => (b.width < a.width ? b : a));
  }, [events, graph, rootCause, back, width]);
  const { across, card: cardWidth, why } = view.layout;

  // A large graph scrolls inside its box: bring the selected cause into it.
  const start = path[0];
  useEffect(() => {
    if (view.width <= width) return;
    const card = view.cards.find((c) => c.event.id === start);
    if (!box.current || !card) return;
    box.current.scrollLeft = card.x - box.current.clientWidth / 2;
    box.current.scrollTop = card.y - box.current.clientHeight / 2;
  }, [start, view, width]);

  const order = useMemo(() => stepsFrom(graph), [graph]);
  const best = Math.max(...Object.values(scores ?? {}));

  return (
    <div ref={box} className="max-h-[80vh] overflow-auto rounded-lg border bg-[var(--card)]">
      <div className="sticky top-0 z-10 mx-auto h-10 bg-[var(--card)] text-sm font-semibold" style={{ width: view.width }}>
        <span className="absolute bottom-1 -translate-x-1/2" style={{ left: across ? view.first : "50%" }}>
          Cause
        </span>
        {across && (
          <span className="absolute bottom-1 -translate-x-1/2" style={{ left: view.last }}>
            Symptom
          </span>
        )}
      </div>
      <div
        role="group"
        aria-label={`Causal graph of ${events.length} events, from causes to symptoms`}
        className="relative mx-auto"
        style={{ width: view.width, height: view.height }}
      >
        <svg key={play} aria-hidden width={view.width} height={view.height} className="absolute inset-0">
          <defs>
            {(["muted-foreground", "brand"] as const).map((colour) => (
              <marker
                key={colour}
                id={`rca-${colour}`}
                viewBox="0 0 10 10"
                refX="9"
                refY="5"
                markerWidth="12"
                markerHeight="12"
                markerUnits="userSpaceOnUse"
                orient="auto"
              >
                <path d="M0,0 L10,5 L0,10 z" style={{ fill: `var(--${colour})` }} />
              </marker>
            ))}
          </defs>
          {view.links.map(({ edge, points, unknown }) => {
            const on = !unknown && path.includes(edge.cause);
            const colour = on ? "brand" : "muted-foreground";
            return (
              <path
                key={`${edge.cause}→${edge.effect}`}
                d={rounded(back ? [...points].reverse() : points)}
                fill="none"
                pathLength={unknown ? undefined : 1}
                strokeWidth={on ? 2.5 : 1.5}
                strokeDasharray={unknown ? "5 5" : undefined}
                markerEnd={`url(#rca-${colour})`}
                style={{ stroke: `var(--${colour})`, animationDelay: `${(order.get(edge.effect) ?? 0) * 0.7}s` }}
                className={cn(back && play > 0 && !unknown && "rca-walk")}
              />
            );
          })}
        </svg>

        {view.links.map(
          ({ edge, label, words }) =>
            words && (
              <p
                key={`${edge.cause}→${edge.effect}`}
                className={cn("absolute flex -translate-x-1/2 justify-center text-center text-xs leading-4", across ? "items-end" : "items-center")}
                style={{ left: label.x, top: label.y - label.height / 2, width: why, height: across ? label.height / 2 - 6 : label.height }}
              >
                <span className="bg-[var(--card)] tabular-nums">{words}</span>
              </p>
            ),
        )}

        {view.links.map(
          ({ edge, unknown }) =>
            unknown && (
              <p
                key={edge.cause}
                className="absolute flex -translate-x-1/2 -translate-y-1/2 items-center gap-3 px-4 text-xs text-[var(--muted-foreground)]"
                style={{ left: unknown.x, top: unknown.y, width: cardWidth }}
              >
                <span aria-hidden className="flex size-11 shrink-0 items-center justify-center rounded-full border border-dashed border-current text-xl font-semibold">
                  ?
                </span>
                <span>
                  <span className="block text-sm font-semibold">Cause not found</span>
                  No rule links it to another event
                </span>
              </p>
            ),
        )}

        {view.cards.map(({ event: ev, x, y, height }) => {
          const score = scores?.[ev.id];
          const service = serviceOf(ev.entity).split("/");
          const elsewhere = ev.entity.namespace && ev.entity.namespace !== focus;
          const more = detail(ev);
          return (
            <button
              key={ev.id}
              type="button"
              aria-pressed={selected === ev.id}
              aria-label={`${ev.title} on ${entityLabel(ev.entity)} at ${clock(ev.start)}: ${ev.summary}${score === undefined ? "" : `. Score ${percent(score)}`}`}
              onClick={() => onSelect(ev.id)}
              style={{ left: x - cardWidth / 2, top: y - height / 2, width: cardWidth, height }}
              className={cn(
                "absolute flex items-center gap-3 rounded-lg border bg-[var(--background)] px-4 text-left outline-none",
                "hover:bg-[var(--accent)] focus-visible:ring-2 focus-visible:ring-[var(--ring)]",
                path.includes(ev.id) && "border-[var(--brand)]",
                selected === ev.id && "ring-2 ring-[var(--foreground)]",
              )}
            >
              <EventMark category={ev.category} />
              <span className="min-w-0 flex-1">
                <span className="line-clamp-2 break-words font-semibold leading-5">
                  {service.length > 2 && `${service[0]} `}
                  {service[service.length - 1]}
                  {elsewhere && <span className="text-xs font-normal text-[var(--muted-foreground)]"> in {ev.entity.namespace}</span>}
                </span>
                <span className="line-clamp-2 text-sm leading-5">{ev.title}</span>
                {more && <span className="line-clamp-2 break-words text-xs leading-4 text-[var(--muted-foreground)]">{more}</span>}
                <span className="block text-xs leading-5 text-[var(--muted-foreground)]">
                  {when(ev, end)}
                </span>
                {ev.id === rootCause && (
                  <span className="mt-1 block h-6">
                    <Badge tone="success">
                      <Check aria-hidden className="size-3" /> Root cause
                    </Badge>
                  </span>
                )}
                {score !== undefined && (
                  <span className="flex h-6 items-center gap-2">
                    <span className="h-1.5 flex-1 rounded-full bg-[var(--muted)]">
                      <span
                        className={cn("block h-full rounded-full", score === best ? "bg-[var(--brand)]" : "bg-[var(--muted-foreground)]")}
                        style={{ width: percent(score) }}
                      />
                    </span>
                    <span className={cn("text-sm tabular-nums", score === best && "font-semibold")}>{percent(score)}</span>
                  </span>
                )}
              </span>
            </button>
          );
        })}
      </div>
      {!across && <p className="pb-3 text-center text-sm font-semibold">Symptom</p>}
    </div>
  );
}

type Point = { x: number; y: number };

const percent = (v: number) => `${Math.round(v * 100)}%`;

/** Kubernetes doesn't always say since when: such a state carries the time of the diagnosis (`end`). */
export const when = (e: RcaEvent, end: string) =>
  new Date(e.start).getTime() === new Date(end).getTime() ? "Seen at diagnosis" : `At ${clock(e.start)}`;

/** Where the cards, the arrows and their words go. */
function arrange(events: RcaEvent[], edges: RcaEdge[], layout: Layout, back: boolean, first?: string) {
  const { across, card, why, gap } = layout;
  // How many arrows from an event to the last symptom it leads to.
  const known = new Map<string, number>();
  const left = (id: string): number => {
    if (!known.has(id)) {
      known.set(id, 0);
      known.set(id, Math.max(0, ...edges.filter((e) => e.cause === id).map((e) => 1 + left(e.effect))));
    }
    return known.get(id)!;
  };
  const longest = Math.max(1, ...events.map((e) => left(e.id)));

  const alone = events.filter((e) => !edges.some((l) => l.cause === e.id || l.effect === e.id));
  const unknown = alone.map((e) => ({ cause: `?${e.id}`, effect: e.id, rule: "", weight: 0, why: "" }));
  const into = (id: string) => edges.filter((e) => e.effect === id).reduce((sum, e) => sum + e.weight, 0);
  const words = (e: RcaEdge) =>
    !e.why ? "" : back ? percent(e.weight / into(e.effect)) : edges.length <= WHY_UP_TO ? e.why : "";

  const g = new Graph();
  g.setGraph({ rankdir: across ? "LR" : "TB", ranker: "longest-path", nodesep: 28, ranksep: gap, marginx: 16, marginy: 16 });
  for (const e of [...events].sort((a, b) => a.start.localeCompare(b.start))) {
    if (alone.includes(e)) g.setNode(`?${e.id}`, { width: card, height: 60 });
    g.setNode(e.id, { width: card, height: cardHeight(e, card, e.id === first, back) });
  }
  for (const e of [...edges, ...unknown]) {
    const lines = Math.ceil(words(e).length / (why / 6.3));
    // Whatever nothing caused starts in the first column, however short its chain.
    const root = !edges.some((o) => o.effect === e.cause);
    g.setEdge(e.cause, e.effect, {
      minlen: root ? longest - left(e.effect) : 1,
      width: lines ? why : 0,
      // Across, the words stand on the line: as much room again below it keeps them clear.
      height: lines ? (lines * 16 + 8) * (across ? 2 : 1) : 0,
      labelpos: "c",
    });
  }
  // The root cause on top of its column.
  place(g, { constraints: first ? g.nodes().filter((id) => id !== first).map((id) => ({ left: first, right: id })) : [] });

  const size = g.graph() as { width?: number; height?: number };
  type Box = Point & { width: number; height: number };
  const node = (id: string) => g.node(id) as Box;
  const cards = events.map((event) => ({ event, ...node(event.id) }));
  const columns = new Set(across ? g.nodes().map((id) => Math.round(node(id).x)) : []);
  const links = [...edges, ...unknown].map((edge) => {
    const label = g.edge(edge.cause, edge.effect) as Point & { height: number; points: Point[] };
    const way = Math.sign(across ? node(edge.effect).x - node(edge.cause).x : node(edge.effect).y - node(edge.cause).y);
    // Straight on where it passes cards or carries words, so that it touches neither.
    const between = label.points.slice(1, -1).flatMap((p) => {
      const worded = words(edge) !== "" && p.x === label.x && p.y === label.y;
      const half = (way * (columns.has(Math.round(p.x)) ? card : !worded ? 0 : across ? why : label.height)) / 2;
      const on = (by: number) => (across ? { x: p.x + by, y: p.y } : { x: p.x, y: p.y + by });
      return half ? [on(-half), on(half)] : [p];
    });
    return {
      edge,
      label,
      words: words(edge),
      points: [...side(node(edge.cause), way, across), ...between, ...side(node(edge.effect), -way, across).reverse()],
      unknown: edge.why ? undefined : node(edge.cause),
    };
  });
  const xs = [...cards, ...links.flatMap((l) => l.unknown ?? [])].map((p) => p.x);
  return { layout, cards, links, width: size.width ?? 0, height: size.height ?? 0, first: Math.min(...xs), last: Math.max(...xs) };
}

/** The middle of a card's side and a point straight out of it: arrows leave and enter there. */
function side(card: Point & { width: number; height: number }, way: number, across: boolean): Point[] {
  const at = (out: number) =>
    across ? { x: card.x + way * (card.width / 2 + out), y: card.y } : { x: card.x, y: card.y + way * (card.height / 2 + out) };
  return [at(0), at(16)];
}

/** As high as its texts need. */
function cardHeight(e: RcaEvent, width: number, root: boolean, scored: boolean): number {
  const lines = (text: string, char: number) => Math.min(2, Math.ceil((text.length * char) / (width - 90)));
  return 44 + 20 * lines(e.entity.name, 8.6) + 20 * lines(e.title, 7.3) + 16 * lines(detail(e), 6.3) + (root ? 28 : 0) + (scored ? 24 : 0);
}

/** What the title doesn't say yet ("5xx share 100%"), without the service: the card names it above. */
function detail(e: RcaEvent): string {
  const { name } = e.entity;
  const text = e.summary
    .replace(` on ${name}`, "")
    .replace(new RegExp(`^(\\w+ )?${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}:? `), "");
  const title = e.title.toLowerCase().split(" ");
  const said = title.filter((word) => text.toLowerCase().split(" ").includes(word)).length;
  return said >= title.length / 2 ? "" : text.charAt(0).toUpperCase() + text.slice(1);
}

/** "namespace/workload" for a workload, its pods and its Service; "kind/namespace/name" for the rest. */
function serviceOf(e: RcaEntity): string {
  // What Kubernetes adds to a pod's name: random letters (it never uses vowels), or a number.
  const pod = /(-[bcdfghjklmnpqrstvwxz2456789]{6,10})?-[bcdfghjklmnpqrstvwxz2456789]{5}$|-\d+$/;
  if (e.kind === "Pod") return `${e.namespace}/${e.name.replace(pod, "")}`;
  return ["Workload", "Service"].includes(e.kind) ? `${e.namespace}/${e.name}` : `${e.kind}/${e.namespace ?? "-"}/${e.name}`;
}

/** How many arrows back from a symptom each event is. */
function stepsFrom({ seeds, edges }: RcaGraph): Map<string, number> {
  const steps = new Map(seeds.map((id) => [id, 0]));
  for (const [id, n] of steps) {
    for (const e of edges) if (e.effect === id && !steps.has(e.cause)) steps.set(e.cause, n + 1);
  }
  return steps;
}

/** Straight lines with rounded corners. */
function rounded(points: Point[], radius = 16): string {
  const toward = (p: Point, to: Point) => {
    const length = Math.hypot(to.x - p.x, to.y - p.y) || 1;
    const r = Math.min(radius, length / 2) / length;
    return `${p.x + (to.x - p.x) * r},${p.y + (to.y - p.y) * r}`;
  };
  const corners = points
    .slice(1, -1)
    .map((p, i) => `L${toward(p, points[i])} Q${p.x},${p.y} ${toward(p, points[i + 2])}`);
  const last = points[points.length - 1];
  return `M${points[0].x},${points[0].y} ${corners.join(" ")} L${last.x},${last.y}`;
}
