import { useEffect, useRef, type ReactNode } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import type { Utterance } from "./api";

/** Keep very long chronicles fast; short conversations use native document flow. */
export default function VirtualChronicle({
  rows,
  follow,
  onPause,
  renderRow,
}: {
  rows: Utterance[];
  follow: boolean;
  onPause: () => void;
  renderRow: (row: Utterance) => ReactNode;
}) {
  const parent = useRef<HTMLDivElement>(null);
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => parent.current,
    estimateSize: () => 36,
    overscan: 12,
    getItemKey: (index) => rows[index].utterance_id,
  });
  const last = rows[rows.length - 1];
  useEffect(() => {
    if (follow && rows.length)
      virtualizer.scrollToIndex(rows.length - 1, { align: "end" });
  }, [follow, rows.length, last?.revision, virtualizer]);
  return (
    <div
      ref={parent}
      className="transcript-scroll"
      tabIndex={0}
      role="log"
      aria-label="Répliques de la transcription"
      aria-live={follow ? "polite" : "off"}
      onScroll={() => {
        const el = parent.current;
        if (el && el.scrollHeight - el.scrollTop - el.clientHeight > 200)
          onPause();
      }}
    >
      <div
        style={{
          height: virtualizer.getTotalSize(),
          position: "relative",
          width: "100%",
        }}
      >
        {virtualizer.getVirtualItems().map((item) => (
          <div
            key={item.key}
            data-index={item.index}
            ref={virtualizer.measureElement}
            style={{
              position: "absolute",
              top: 0,
              left: 0,
              width: "100%",
              transform: `translateY(${item.start}px)`,
            }}
          >
            {renderRow(rows[item.index])}
          </div>
        ))}
      </div>
    </div>
  );
}
