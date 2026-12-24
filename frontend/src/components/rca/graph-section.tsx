"use client";

import { useMemo, useState } from "react";

import { CausalGraph } from "@/components/rca/causal-graph";
import { EventDetails } from "@/components/rca/event-details";
import { ChipGroup } from "@/components/ui/chip-group";
import type { RcaEvent, RcaGraph } from "@/types/rca";

type View = "causes" | "trace";

const HOW_TO_READ: Record<View, string> = {
  causes: "Each arrow says: this caused that. Select an event for its evidence.",
  trace:
    "The walk starts at the symptoms and follows the arrows back. On an arrow: how much of the walk takes it. On an event: its final score.",
};

/** The causal graph of a diagnosis, and the same graph the way PageRank walks it back. */
export function GraphSection({
  graph,
  focus,
  end,
  events,
  rootCause,
  path,
}: {
  graph: RcaGraph;
  focus: string;
  /** When the diagnosis ran. */
  end: string;
  events: Map<string, RcaEvent>;
  /** The event the AI named as the root cause. */
  rootCause?: string;
  path: string[];
}) {
  // A service only BARO noticed is added after the graph was built: never linked to anything.
  const found = useMemo(() => graph.events.filter((e) => e.type !== "MetricAnomaly"), [graph]);
  const drawn = useMemo(() => found.filter((e) => e.in_graph), [found]);
  const [view, setView] = useState<View>("causes");
  const [play, setPlay] = useState(0);
  const [open, setOpen] = useState<string | null>(null);
  if (drawn.length === 0) return null;
  const left = found.length - drawn.length;

  return (
    <section aria-labelledby="rca-graph-title" id="rca-graph" className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 id="rca-graph-title" className="mb-1 text-lg font-semibold">
            Causal graph
          </h2>
          <p className="text-xs text-[var(--muted-foreground)]">{HOW_TO_READ[view]}</p>
        </div>
        <ChipGroup<View>
          label="What the arrows show"
          options={[
            { value: "causes", label: "Cause to effect" },
            { value: "trace", label: "Trace back (PageRank)" },
          ]}
          value={view}
          onChange={(v) => {
            setView(v);
            if (v === "trace") setPlay((n) => n + 1);
          }}
        />
      </div>
      <CausalGraph
        graph={graph}
        events={drawn}
        focus={focus}
        end={end}
        rootCause={rootCause}
        path={path}
        scores={view === "trace" ? graph.scores : undefined}
        play={play}
        selected={open}
        onSelect={setOpen}
      />
      {events.get(path[0])?.type === "MetricAnomaly" && (
        <p className="text-sm">The selected cause is not in the graph: only BARO noticed it, and no rule links it to a symptom.</p>
      )}
      {left > 0 && (
        <p className="text-xs text-[var(--muted-foreground)]">
          {left} of the {found.length} events found {left === 1 ? "is" : "are"} not drawn, because no rule links{" "}
          {left === 1 ? "it" : "them"} to a symptom. The table &ldquo;Events found&rdquo; below lists them all.
        </p>
      )}
      {open && events.has(open) && (
        <EventDetails
          event={events.get(open)!}
          events={events}
          edges={graph.edges}
          end={end}
          onSelect={setOpen}
          onClose={() => setOpen(null)}
        />
      )}
    </section>
  );
}
