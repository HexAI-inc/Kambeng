"use client";

import { useState } from "react";
import { isAxiosError } from "axios";

import { FeeExamples } from "@/components/fees/fee-change-notice";
import { AppAlert, AppButton, AppCard, AppDatePicker, AppInput, AppSelect, AppTag, useAppFeedback } from "@/components/ui";
import { useCancelFeeChange, useFeeChanges, useFees, usePreviewFeeChange, useScheduleFeeChange } from "@/hooks/use-frontend-data";
import { feeRailLabel, fmtDate, fmtDay } from "@/lib/fmt";
import type { FeeChange, FeeNoticeCounts, FeeRail } from "@/types/frontend";

const STATUS: Record<FeeChange["status"], { label: string; color: string }> = {
  SENDING_EMAILS: { label: "Sending emails", color: "orange" },
  ANNOUNCED: { label: "Announced", color: "green" },
  STARTED: { label: "Started", color: "default" },
  CANCELLED: { label: "Cancelled", color: "red" },
};

const RAILS: FeeRail[] = ["card", "mobile_money"];
const labelStyle = { display: "block", fontSize: 12, fontWeight: 600, color: "#56625b", marginBottom: 6 } as const;
const textStyle = { fontSize: 13, color: "#56625b", lineHeight: 1.6 } as const;

function errorText(error: unknown) {
  const detail = isAxiosError(error) ? (error.response?.data as { detail?: unknown } | undefined)?.detail : undefined;
  return typeof detail === "string" ? detail : "Something went wrong. Please try again.";
}

function Counts({ title, counts }: { title: string; counts: FeeNoticeCounts }) {
  const items = [
    ["Sent", counts.sent],
    ["Refused", counts.refused],
    ["Waiting", counts.waiting],
    ...(counts.unclear ? [["Not certain", counts.unclear]] : []),
  ] as [string, number][];
  return (
    <div>
      <div style={labelStyle}>{title}</div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 20 }}>
        {items.map(([label, value]) => (
          <div key={label}>
            <div style={{ fontSize: 18, fontWeight: 800, color: "#15201a" }}>{value.toLocaleString()}</div>
            <div style={{ fontSize: 12, color: "#626d66" }}>{label}</div>
          </div>
        ))}
      </div>
    </div>
  );
}

export default function AdminFeesPage() {
  const { message, modal } = useAppFeedback();
  const { data: fees } = useFees();
  const { data, isError } = useFeeChanges();
  const preview = usePreviewFeeChange();
  const schedule = useScheduleFeeChange();
  const cancel = useCancelFeeChange();

  const [rail, setRail] = useState<FeeRail>("card");
  const [percent, setPercent] = useState("");
  const [startsOn, setStartsOn] = useState("");
  const [formKey, setFormKey] = useState(0);

  const current = fees?.[rail].percent;
  const newPercent = Number(percent);
  const ready = percent.trim() !== "" && Number.isFinite(newPercent) && startsOn !== "" && Boolean(data);

  const confirmSchedule = async () => {
    if (!ready || !data) return;
    let change;
    try {
      change = await preview.mutateAsync({ rail, new_percent: newPercent });
    } catch (error) {
      message.error(errorText(error));
      return;
    }
    modal.confirm({
      width: 520,
      title: `Announce this ${feeRailLabel(rail)} fee from ${fmtDay(startsOn)}?`,
      content: (
        <div style={textStyle}>
          <p>Now: {change.old_fee}.</p>
          <p>New: {change.new_fee}.</p>
          <FeeExamples examples={change.examples} />
          <p style={{ marginTop: 14 }}>We email all {data.active_users.toLocaleString()} active users now. This can&apos;t be undone, but you can cancel the change before it starts.</p>
        </div>
      ),
      okText: "Email users and schedule",
      cancelText: "Go back",
      onOk: async () => {
        try {
          await schedule.mutateAsync({ rail, new_percent: newPercent, starts_on: startsOn });
          message.success("Saved. The emails go out in the next few minutes.");
          setPercent("");
          setStartsOn("");
          setFormKey((key) => key + 1);
        } catch (error) {
          message.error(errorText(error));
        }
      },
    });
  };

  const confirmCancel = (change: FeeChange) => {
    modal.confirm({
      title: "Cancel this fee change?",
      content: `The ${feeRailLabel(change.rail)} fee stays ${change.old_fee}. Users who were told get an email saying so.`,
      okText: "Cancel the change",
      okButtonProps: { danger: true },
      cancelText: "Keep it",
      onOk: async () => {
        try {
          await cancel.mutateAsync(change.id);
          message.success("The change is cancelled.");
        } catch (error) {
          message.error(errorText(error));
        }
      },
    });
  };

  return (
    <div style={{ minHeight: "100vh", padding: "28px clamp(16px,4vw,48px)" }}>
      <div style={{ maxWidth: 900, margin: "0 auto", display: "flex", flexDirection: "column", gap: 20 }}>
        <div>
          <h1 style={{ margin: "0 0 4px", fontSize: 22, fontWeight: 900, color: "#15201a", letterSpacing: "-0.03em" }}>Fees</h1>
          <p style={{ margin: 0, fontSize: 13, color: "#56625b" }}>
            {fees ? `Now: ${fees.card.percent}% on card donations, ${fees.mobile_money.percent}% on mobile money.` : " "}
          </p>
        </div>

        {isError && <AppAlert type="error" showIcon title="We could not load the fee changes. Reload the page to try again." />}

        <AppCard title="Announce a new fee">
          <p style={{ ...textStyle, marginTop: 0 }}>
            Every active user gets one email. The new fee starts by itself, at least 14 full days after the emails went out.
            {" "}A new fee is rounded up to a whole dalasi and has a minimum. To bring only that to a fee, enter the percentage it has now.
          </p>
          <div key={formKey} style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", gap: 14, marginBottom: 18 }}>
            <div>
              <label htmlFor="fee-rail" style={labelStyle}>Fee on</label>
              <AppSelect
                id="fee-rail"
                value={rail}
                onChange={setRail}
                options={RAILS.map((value) => ({ value, label: `${value === "card" ? "Card" : "Mobile money"} donations` }))}
                style={{ width: "100%", height: 44 }}
              />
            </div>
            <div>
              <label htmlFor="fee-percent" style={labelStyle}>New fee{current === undefined ? "" : ` (now ${current}%)`}</label>
              <AppInput id="fee-percent" type="number" min={0} max={99} step="0.01" suffix="%" value={percent} onChange={(event) => setPercent(event.target.value)} />
            </div>
            <div>
              <label htmlFor="fee-start" style={labelStyle}>First day</label>
              <AppDatePicker
                id="fee-start"
                format="D MMMM YYYY"
                style={{ width: "100%", height: 44 }}
                disabledDate={(day) => !data || day.format("YYYY-MM-DD") < data.first_allowed_start}
                onChange={(day) => setStartsOn(day && !Array.isArray(day) ? day.format("YYYY-MM-DD") : "")}
              />
              {data && <div style={{ fontSize: 12, color: "#626d66", marginTop: 6 }}>Earliest: {fmtDay(data.first_allowed_start)}</div>}
            </div>
          </div>
          <AppButton type="primary" disabled={!ready} loading={preview.isPending || schedule.isPending} onClick={() => void confirmSchedule()}>
            Review and announce
          </AppButton>
        </AppCard>

        {data?.items.map((change) => (
          <AppCard
            key={change.id}
            title={
              <span style={{ whiteSpace: "normal" }}>
                {change.rail === "card" ? "Card" : "Mobile money"}: {change.old_percent === change.new_percent ? `${change.new_percent}%, rounded up` : `${change.old_percent}% to ${change.new_percent}%`}
              </span>
            }
            extra={<AppTag color={STATUS[change.status].color}>{STATUS[change.status].label}</AppTag>}
          >
            <div style={{ display: "grid", gap: 16 }}>
              <div style={textStyle}>
                {change.status === "STARTED" ? "Started" : change.status === "CANCELLED" ? "Would have started" : "Starts"} on {fmtDay(change.starts_on)}.
                {" "}Announced on {fmtDate(change.created_at)}{change.created_by ? ` by ${change.created_by}` : ""}.
                <div>Old: {change.old_fee}.</div>
                <div>New: {change.new_fee}.</div>
              </div>
              {change.starts_on !== change.planned_start && (
                <AppAlert
                  type="warning"
                  showIcon
                  title={`The start moved from ${fmtDay(change.planned_start)} to ${fmtDay(change.starts_on)}`}
                  description="The emails went out late, and users get 14 full days' notice."
                />
              )}
              <Counts title="Announcement emails" counts={change.announcement} />
              {change.status === "CANCELLED" && <Counts title="Cancellation emails" counts={change.cancellation} />}
              {change.status === "SENDING_EMAILS" && change.announcement.waiting === 0 && change.announcement.sent === 0 && (
                <AppAlert type="error" showIcon title="No email got through, so this change will not start. Cancel it, fix the problem and announce it again." />
              )}
              {change.problems.length > 0 && (
                <div>
                  <div style={labelStyle}>Emails with a problem</div>
                  {change.problems.map((item, index) => (
                    <div key={index} style={{ ...textStyle, overflowWrap: "anywhere" }}>{item.email ?? "No address"}: {item.problem}</div>
                  ))}
                </div>
              )}
              {(change.status === "SENDING_EMAILS" || change.status === "ANNOUNCED") && (
                <div>
                  <AppButton danger loading={cancel.isPending} onClick={() => confirmCancel(change)}>Cancel this change</AppButton>
                </div>
              )}
            </div>
          </AppCard>
        ))}
        {data?.items.length === 0 && <div style={{ ...textStyle, textAlign: "center" }}>No fee change has been announced yet.</div>}
      </div>
    </div>
  );
}
