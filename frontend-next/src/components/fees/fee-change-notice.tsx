"use client";

import { AppAlert } from "@/components/ui";
import { useFees } from "@/hooks/use-frontend-data";
import { feeRailLabel, fmtDay, fmtGMD } from "@/lib/fmt";
import type { FeeComparison } from "@/types/frontend";

export function FeeExamples({ examples }: { examples: FeeComparison["examples"] }) {
  return examples.map(({ donation, before, after }) => (
    <div key={donation}>
      From a {fmtGMD(donation)} donation the campaign {before === after ? `still gets ${fmtGMD(after)}` : `gets ${fmtGMD(after)} instead of ${fmtGMD(before)}`}.
    </div>
  ));
}

/** Shows announced fee changes until they start. Renders nothing otherwise. */
export function FeeChangeNotice() {
  const { data: fees } = useFees();
  if (!fees?.upcoming.length) return null;

  return (
    <div style={{ display: "grid", gap: 10 }}>
      {fees.upcoming.map((change) => (
        <AppAlert
          key={change.rail}
          type="warning"
          showIcon
          title={`The fee on ${feeRailLabel(change.rail)} donations changes on ${fmtDay(change.starts_on)}`}
          description={
            <div style={{ lineHeight: 1.6 }}>
              <div>Now: {change.old_fee}.</div>
              <div>From that day: {change.new_fee}.</div>
              <FeeExamples examples={change.examples} />
              <div>Donations started before then keep the old fee.</div>
            </div>
          }
        />
      ))}
    </div>
  );
}
