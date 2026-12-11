"use client";

import { useEffect, useMemo, useRef } from "react";

import { CATEGORY } from "@/components/rca/shared";
import { cn } from "@/lib/utils";
import type { DependencySource, EventCategory, RcaEdge, RcaEvent, RcaResource, RcaResources } from "@/types/rca";

/*
 * The causal graph drawn on the resources it happened to: one box per Kubernetes object
 * (Service, workload, Pod, node…) with its events inside as rows. Causal links run from an
 * event's row to the row it explains; grey lines between boxes are how the objects are joined
 * (a workload owns its pods, a Service selects its workloads, one workload calls another).
 * This is the "visual resolution path" of entity-based root-cause tools (Dynatrace Davis):
 * affected entities as nodes, each listing its events, joined by the dependencies the problem
 * travelled along.
 */

const BOX_W = 236;
const HEAD_H = 40;
const ROW_H = 26;
const BOX_PAD = 6;
const COL_GAP = 60;
const ROW_GAP = 48;
const PAD = 12;
// Room at the sides for causal links that loop round the outside of a box.
const LOOP = 30;
const PAD_X = LOOP + 14;
// Smallest scale the graph shrinks to before it scrolls: 12 px titles stay above 9 px.
const MIN_SCALE = 0.75;

// Accent bar per category — the same hues as the category badges.
const BAR: Record<EventCategory, string> = Object.fromEntries(
  Object.entries(CATEGORY).map(([c, v]) => [c, v.bar]),
) as Record<EventCategory, string>;

const LINK_LABEL: Record<string, string> = {
  owns: "owns",
  selects: "selects",
  calls: "calls",
  runs_on: "runs on",
  uses: "uses",
};
const OBSERVED: DependencySource[] = ["metric", "trace", "log"];
const KIND_ORDER = ["Service", "Workload", "Pod", "Node", "ConfigMap", "Secret", "PVC", "HPA", "Ingress"];

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/** `Entity.key` from its parts. Not read from a field: older runs stored it redacted. */
function keyOf(e: { kind: string; namespace: string | null; name: string }): string {
  return `${e.kind}/${e.namespace || "-"}/${e.name}`;
}

interface Box {
  key: string;
  resource: Pick<RcaResource, "kind" | "sub" | "namespace" | "name">;
  events: RcaEvent[];
  x: number;
  y: number;
  h: number;
}

interface Join {
  from: string;
  to: string;
  kind: string;
  declared: boolean;
  title: string;
}

/** The boxes to draw: those with an event, and the ones the backend joined to them. */
function boxesOf(events: RcaEvent[], resources: RcaResources | null | undefined) {
  const known = new Map((resources?.nodes ?? []).map((n) => [n.id, n]));
  const boxes = new Map<string, Box>();
  for (const ev of events) {
    const key = keyOf(ev.entity);
    // The backend's node carries the real workload kind; an event's entity may not.
    const box = boxes.get(key) ?? { key, resource: known.get(key) ?? ev.entity, events: [], x: 0, y: 0, h: 0 };
    box.events.push(ev);
    boxes.set(key, box);
  }
  const joins: Join[] = [];
  for (const l of resources?.links ?? []) {
    // One step out from what has an event: a pod's workload, a Service's workloads, a caller.
    if (!boxes.has(l.source) && !boxes.has(l.target)) continue;
    for (const end of [l.source, l.target]) {
      const r = known.get(end);
      if (!boxes.has(end) && r) boxes.set(end, { key: end, resource: r, events: [], x: 0, y: 0, h: 0 });
    }
    if (!boxes.has(l.source) || !boxes.has(l.target)) continue;
    const declared = l.kind === "calls" && !l.sources.some((s) => OBSERVED.includes(s));
    joins.push({
      from: l.source,
      to: l.target,
      kind: l.kind,
      declared,
      title: l.kind === "calls" ? `Calls (seen in ${l.sources.join(", ") || "?"})` : LINK_LABEL[l.kind] ?? l.kind,
    });
  }
  for (const b of boxes.values()) {
    b.events.sort((a, c) => a.start.localeCompare(c.start));
    b.h = HEAD_H + Math.max(1, b.events.length) * ROW_H + BOX_PAD;
  }
  return { boxes, joins };
}

/**
 * Rows by causal depth between boxes: a box sits one row below the boxes whose events
 * caused its own, so root causes are on top and symptoms at the bottom — the reading order
 * of the chain in each cause card. A box with no event of its own takes the row of what it
 * is joined to; a caller goes one row lower (it sees the failure after what it calls).
 */
function layout(boxes: Map<string, Box>, joins: Join[], edges: RcaEdge[], boxOf: Map<string, string>) {
  const causal = edges
    .map((e) => [boxOf.get(e.cause), boxOf.get(e.effect)] as const)
    .filter((p): p is readonly [string, string] => !!p[0] && !!p[1] && p[0] !== p[1]);
  const depth = new Map<string, number>();
  for (const b of boxes.values()) if (b.events.length) depth.set(b.key, 0);
  // Longest-path relaxation; capped so a cycle (A→B→A) can't loop forever.
  for (let i = 0; i < boxes.size; i++) {
    let changed = false;
    for (const [a, b] of causal) {
      const d = depth.get(a)! + 1;
      if (d > depth.get(b)! && d < boxes.size) {
        depth.set(b, d);
        changed = true;
      }
    }
    if (!changed) break;
  }
  for (let i = 0; i < 2; i++) {
    for (const j of joins) {
      const callerOf = j.kind === "calls";
      if (!depth.has(j.from) && depth.has(j.to)) depth.set(j.from, depth.get(j.to)! + (callerOf ? 1 : 0));
      if (!depth.has(j.to) && depth.has(j.from)) depth.set(j.to, depth.get(j.from)!);
    }
  }
  for (const b of boxes.values()) if (!depth.has(b.key)) depth.set(b.key, 0);

  const rows = new Map<number, Box[]>();
  for (const b of boxes.values()) rows.set(depth.get(b.key)!, [...(rows.get(depth.get(b.key)!) ?? []), b]);
  const ordered = [...rows.entries()].sort((a, b) => a[0] - b[0]).map(([, row]) => row);
  const widest = Math.max(1, ...ordered.map((row) => row.length));
  const width = PAD_X * 2 + widest * BOX_W + (widest - 1) * COL_GAP;
  const neighbours = new Map<string, string[]>();
  const near = (a: string, b: string) => neighbours.set(a, [...(neighbours.get(a) ?? []), b]);
  for (const [a, b] of causal) {
    near(a, b);
    near(b, a);
  }
  for (const j of joins) {
    near(j.from, j.to);
    near(j.to, j.from);
  }
  // Same name (Service and Deployment "api", pod "api-7d9f-x") side by side.
  const family = (b: Box) => (b.resource.kind === "Pod" ? b.resource.name.replace(/-[a-z0-9]+-[a-z0-9]+$/, "") : b.resource.name);

  const slot = new Map<string, number>();
  let y = PAD;
  for (const row of ordered) {
    const pos = (b: Box) => {
      const p = (neighbours.get(b.key) ?? []).filter((k) => slot.has(k)).map((k) => slot.get(k)!);
      return p.length ? p.reduce((s, v) => s + v, 0) / p.length : Number.POSITIVE_INFINITY;
    };
    row.sort(
      (a, b) =>
        pos(a) - pos(b) ||
        family(a).localeCompare(family(b)) ||
        KIND_ORDER.indexOf(a.resource.kind) - KIND_ORDER.indexOf(b.resource.kind),
    );
    const rowWidth = row.length * BOX_W + (row.length - 1) * COL_GAP;
    const left = (width - rowWidth) / 2;
    row.forEach((b, i) => {
      slot.set(b.key, i + (widest - row.length) / 2); // centred rows: compare on the same scale
      b.x = left + i * (BOX_W + COL_GAP);
      b.y = y;
    });
    y += Math.max(...row.map((b) => b.h)) + ROW_GAP;
  }
  return { width, height: y - ROW_GAP + PAD };
}

export function CausalGraph({
  events,
  edges,
  resources,
  focus,
  ranks,
  path,
  selected,
  onSelect,
}: {
  events: RcaEvent[];
  edges: RcaEdge[];
  /** The graph's resources and their joins (graph.resources); older runs lack it. */
  resources?: RcaResources | null;
  /** The diagnosed namespace: resources elsewhere show theirs. */
  focus: string;
  /** event id → hypothesis rank, for the "#1" markers. */
  ranks: Map<string, number>;
  /** The focused cause's chain, root first: every link on it is highlighted, the rest dimmed. */
  path: string[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  const view = useMemo(() => {
    const { boxes, joins } = boxesOf(events, resources);
    const boxOf = new Map([...boxes.values()].flatMap((b) => b.events.map((e) => [e.id, b.key] as const)));
    const live = edges.filter((e) => boxOf.has(e.cause) && boxOf.has(e.effect));
    const size = layout(boxes, joins, live, boxOf);
    return { boxes, joins, live, ...size };
  }, [events, edges, resources]);
  const { boxes, joins, live, width, height } = view;
  const box = useRef<HTMLDivElement>(null);
  const onPath = useMemo(() => new Set(path), [path]);
  const pathLinks = useMemo(() => new Set(path.slice(1).map((id, i) => `${path[i]}→${id}`)), [path]);

  // Where an event's row is: its box and its index inside.
  const rowOf = useMemo(() => {
    const m = new Map<string, { b: Box; y: number }>();
    for (const b of boxes.values()) {
      b.events.forEach((ev, i) => m.set(ev.id, { b, y: b.y + HEAD_H + i * ROW_H + ROW_H / 2 }));
    }
    return m;
  }, [boxes]);

  // A graph a little wider than its column shrinks to fit (down to MIN_SCALE, still
  // readable); a wider one scrolls sideways, and the focused root is brought to the middle
  // so "focus a cause" never needs a hunt across the graph.
  const root = path[0];
  useEffect(() => {
    const el = box.current;
    const at = root ? rowOf.get(root) : undefined;
    if (!el || !at || el.scrollWidth <= el.clientWidth) return;
    const scale = el.scrollWidth / width;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({
      left: Math.max(0, (at.b.x + BOX_W / 2) * scale - el.clientWidth / 2),
      behavior: reduce ? "auto" : "smooth",
    });
  }, [root, rowOf, width]);

  return (
    <div ref={box} className="overflow-x-auto rounded-lg border bg-[var(--card)]">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        style={{ width: "100%", maxWidth: width, minWidth: Math.round(width * MIN_SCALE) }}
        role="group"
        aria-label={`Causal graph: ${events.length} events on ${boxes.size} resources, ${live.length} causal links. Causes on top, symptoms below.`}
        className="mx-auto block h-auto"
      >
        <defs>
          <marker id="rca-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
            <path d="M0,0 L10,5 L0,10 z" className="fill-[var(--muted-foreground)]" />
          </marker>
          <marker id="rca-arrow-on" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto">
            <path d="M0,0 L10,5 L0,10 z" className="fill-[var(--brand)]" />
          </marker>
          <marker id="rca-join" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
            <path d="M0,0 L10,5 L0,10 z" className="fill-[var(--muted-foreground)] opacity-60" />
          </marker>
        </defs>

        {joins.map(join)}

        {[...boxes.values()].map((b) => {
          const r = b.resource;
          const kind = r.sub || r.kind;
          const where = r.namespace && r.namespace !== focus ? `${kind} · ${r.namespace}` : kind;
          return (
            <g key={b.key}>
              <rect
                x={b.x}
                y={b.y}
                width={BOX_W}
                height={b.h}
                rx={8}
                className="fill-[var(--background)] stroke-[var(--border)]"
                strokeDasharray={b.events.length ? undefined : "4 3"}
              />
              <text x={b.x + 10} y={b.y + 15} className="fill-[var(--muted-foreground)] text-[10px]">
                {clip(where, 38)}
              </text>
              <text x={b.x + 10} y={b.y + 31} className="fill-[var(--foreground)] font-mono text-[12px] font-semibold">
                <title>{`${kind} ${r.namespace ? `${r.namespace}/` : ""}${r.name}`}</title>
                {clip(r.name, 30)}
              </text>
              {b.events.length === 0 && (
                <text x={b.x + 10} y={b.y + HEAD_H + ROW_H / 2 + 4} className="fill-[var(--muted-foreground)] text-[11px] italic">
                  No event detected
                </text>
              )}
              {b.events.map((ev, i) => row(ev, b, i))}
            </g>
          );
        })}

        {/* Causal links over the boxes, so a link that skips a row stays readable. */}
        {live.filter((e) => !isActive(e)).map(edge)}
        {live.filter(isActive).map(edge)}
      </svg>
    </div>
  );

  function row(ev: RcaEvent, b: Box, i: number) {
    const rank = ranks.get(ev.id);
    const isSelected = selected === ev.id;
    const dimmed = onPath.size > 0 && !onPath.has(ev.id) && !isSelected;
    const y = b.y + HEAD_H + i * ROW_H;
    const label = `${ev.title} on ${b.resource.sub || b.resource.kind} ${b.resource.name}: ${ev.summary}${
      rank ? `. Root-cause candidate #${rank}` : ""
    }`;
    return (
      <g
        key={ev.id}
        role="button"
        tabIndex={0}
        aria-label={label}
        aria-pressed={isSelected}
        onClick={() => onSelect(ev.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect(ev.id);
          }
        }}
        className={cn(
          "group cursor-pointer outline-none transition-opacity motion-reduce:transition-none",
          dimmed && "opacity-40 hover:opacity-100",
        )}
      >
        <rect
          x={b.x + 4}
          y={y + 1}
          width={BOX_W - 8}
          height={ROW_H - 2}
          rx={5}
          className={cn(
            "fill-transparent stroke-transparent group-hover:fill-[var(--muted)] group-focus-visible:stroke-[var(--ring)]",
            onPath.has(ev.id) && "stroke-[var(--brand)]",
            isSelected && "fill-[var(--muted)] stroke-[var(--foreground)]",
          )}
          strokeWidth={isSelected ? 2 : 1.5}
        />
        <rect x={b.x + 10} y={y + 8} width={10} height={10} rx={2} className={BAR[ev.category]} />
        <text x={b.x + 27} y={y + 17} className="fill-[var(--foreground)] text-[12px] font-medium">
          <title>{ev.summary}</title>
          {clip(ev.title, rank !== undefined ? 25 : 29)}
        </text>
        {rank !== undefined && (
          <g>
            <rect x={b.x + BOX_W - 38} y={y + 5} width={26} height={16} rx={8} className="fill-[var(--primary)]" />
            <text
              x={b.x + BOX_W - 25}
              y={y + 17}
              textAnchor="middle"
              className="fill-[var(--primary-foreground)] text-[10px] font-semibold"
            >
              #{rank}
            </text>
          </g>
        )}
      </g>
    );
  }

  function isActive(e: RcaEdge): boolean {
    if (pathLinks.size) return pathLinks.has(`${e.cause}→${e.effect}`);
    return selected === e.cause || selected === e.effect;
  }

  /**
   * A causal link, from the cause's row to the effect's row. It enters a box from a side
   * only when that box lies wholly on that side; boxes that overlap in x (one above the
   * other, or the same box) are joined round the outside, on the side the effect leans to,
   * so a link never cuts across a box's header or rows.
   */
  function edge(e: RcaEdge) {
    const a = rowOf.get(e.cause)!;
    const b = rowOf.get(e.effect)!;
    const [ax0, ax1, bx0, bx1] = [a.b.x, a.b.x + BOX_W, b.b.x, b.b.x + BOX_W];
    let d: string;
    if (a.b !== b.b && bx0 >= ax1) {
      d = `M${ax1},${a.y} C${ax1 + 40},${a.y} ${bx0 - 40},${b.y} ${bx0 - 2},${b.y}`;
    } else if (a.b !== b.b && bx1 <= ax0) {
      d = `M${ax0},${a.y} C${ax0 - 40},${a.y} ${bx1 + 40},${b.y} ${bx1 + 2},${b.y}`;
    } else if (a.b !== b.b && bx0 < ax0) {
      const x = Math.min(ax0, bx0) - LOOP;
      d = `M${ax0},${a.y} C${x},${a.y} ${x},${b.y} ${bx0 - 2},${b.y}`;
    } else {
      const x = Math.max(ax1, bx1) + LOOP;
      d = `M${ax1},${a.y} C${x},${a.y} ${x},${b.y} ${bx1 + 2},${b.y}`;
    }
    const active = isActive(e);
    return (
      <path
        key={`${e.cause}→${e.effect}`}
        d={d}
        fill="none"
        markerEnd={active ? "url(#rca-arrow-on)" : "url(#rca-arrow)"}
        strokeWidth={active ? 2.5 + e.weight * 1.5 : 1 + e.weight * 2}
        className={cn(
          "transition-opacity motion-reduce:transition-none",
          active ? "stroke-[var(--brand)] opacity-100" : "stroke-[var(--muted-foreground)]",
          !active && (pathLinks.size ? "opacity-20" : "opacity-50"),
        )}
      >
        <title>{`${e.rule} (weight ${e.weight.toFixed(2)}): ${e.why}`}</title>
      </path>
    );
  }

  /** How two resources are joined: owns, selects, calls…, box edge to box edge. */
  function join(j: Join) {
    const a = boxes.get(j.from)!;
    const b = boxes.get(j.to)!;
    let x1: number, y1: number, x2: number, y2: number;
    if (a.y === b.y) {
      const right = b.x > a.x;
      x1 = right ? a.x + BOX_W : a.x;
      x2 = right ? b.x : b.x + BOX_W;
      y1 = y2 = a.y + HEAD_H / 2;
    } else {
      const down = b.y > a.y;
      // Boxes that overlap in x are joined by a straight vertical line through the overlap.
      const lo = Math.max(a.x, b.x);
      const hi = Math.min(a.x, b.x) + BOX_W;
      x1 = hi - lo > 24 ? (lo + hi) / 2 : a.x + BOX_W / 2;
      x2 = hi - lo > 24 ? x1 : b.x + BOX_W / 2;
      y1 = down ? a.y + a.h : a.y;
      y2 = down ? b.y : b.y + b.h;
    }
    const mx = (x1 + x2) / 2;
    const my = (y1 + y2) / 2;
    return (
      <g key={`${j.kind}:${j.from}→${j.to}`}>
        <line
          x1={x1}
          y1={y1}
          x2={x2}
          y2={y2}
          markerEnd="url(#rca-join)"
          strokeWidth={1.25}
          strokeDasharray={j.declared ? "5 3" : undefined}
          className="stroke-[var(--muted-foreground)] opacity-60"
        >
          <title>{j.title}</title>
        </line>
        <text
          x={a.y === b.y ? mx : mx + 5}
          y={a.y === b.y ? my - 4 : my + 3}
          textAnchor={a.y === b.y ? "middle" : "start"}
          // A halo in the card colour keeps the label readable over any line under it.
          style={{ paintOrder: "stroke", strokeWidth: 3, strokeLinejoin: "round" }}
          className="fill-[var(--muted-foreground)] stroke-[var(--card)] text-[10px]"
        >
          {LINK_LABEL[j.kind] ?? j.kind}
        </text>
      </g>
    );
  }
}

export function GraphLegend() {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-[var(--muted-foreground)]" aria-label="Legend">
      {(Object.keys(CATEGORY) as EventCategory[]).map((c) => (
        <li key={c} className="flex items-center gap-1.5">
          <svg aria-hidden width="10" height="10">
            <rect width="10" height="10" rx="2" className={BAR[c]} />
          </svg>
          {CATEGORY[c].label}
        </li>
      ))}
      <li className="flex items-center gap-1.5">
        <svg aria-hidden width="22" height="10">
          <line x1="0" y1="5" x2="22" y2="5" strokeWidth="2" className="stroke-[var(--brand)]" />
        </svg>
        Causal link (hover for its rule)
      </li>
      <li className="flex items-center gap-1.5">
        <svg aria-hidden width="22" height="10">
          <line x1="0" y1="5" x2="22" y2="5" strokeWidth="1.25" className="stroke-[var(--muted-foreground)] opacity-60" />
        </svg>
        Owns, selects, calls (dashed: declared in config only)
      </li>
      <li>Boxes are the resources the events happened on.</li>
    </ul>
  );
}
