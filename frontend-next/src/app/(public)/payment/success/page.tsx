"use client";

import { Suspense, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import Link from "next/link";
import EmailCaptureForm from "@/components/marketing/email-capture-form";

const GREEN = "#1f9960";
const BLUE = "#14784a";
const RED = "#d42f2f";

type DonationStatus = {
  client_reference: string;
  status: "PENDING" | "SUCCEEDED" | "FAILED" | "REFUNDED";
  amount: number;
  campaign_slug: string | null;
  campaign_title: string | null;
};

function PaymentSuccessContent() {
  const searchParams = useSearchParams();
  const ref = searchParams?.get("ref");
  const slug = searchParams?.get("slug");

  const [donation, setDonation] = useState<DonationStatus | null>(null);
  const fetchedRef = useRef(false);

  useEffect(() => {
    if (!ref || fetchedRef.current) return;
    fetchedRef.current = true;
    fetch(`/api/backend/payments/donations/${ref}/status`)
      .then((r) => r.ok ? r.json() : null)
      .then((data: DonationStatus | null) => { if (data) setDonation(data); })
      .catch(() => undefined);
  }, [ref]);

  const campaignSlug = donation?.campaign_slug ?? slug;
  const isConfirmed = donation?.status === "SUCCEEDED";
  const isFailed = donation?.status === "FAILED";
  const isRefunded = donation?.status === "REFUNDED";
  const isPending = !isConfirmed && !isFailed && !isRefunded;

  const statusColor = isConfirmed ? GREEN : isFailed ? RED : BLUE;
  const icon = isConfirmed ? "✓" : isFailed ? "✕" : isRefunded ? "↩" : null;

  return (
    <div style={{ minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center", padding: "32px 16px" }}>
      <div style={{ width: "100%", maxWidth: 460, textAlign: "center" }}>

        <div style={{
          width: 72, height: 72, borderRadius: "50%", margin: "0 auto 24px",
          background: `rgba(${isConfirmed ? "31,153,96" : isFailed ? "239,68,68" : "20,120,74"},0.1)`,
          border: `2px solid ${statusColor}`,
          display: "flex", alignItems: "center", justifyContent: "center",
          fontSize: 28, fontWeight: 900, color: statusColor,
        }}>
          {icon ?? (
            <div style={{ width: 28, height: 28, border: `3px solid ${BLUE}`, borderTopColor: "transparent", borderRadius: "50%", animation: "spin 0.9s linear infinite" }} />
          )}
        </div>

        <div style={{ fontSize: 24, fontWeight: 900, color: "#15201a", letterSpacing: "-0.03em", marginBottom: 10 }}>
          {isConfirmed ? "Donation confirmed!" : isFailed ? "Payment not completed" : isRefunded ? "Donation refunded" : "Payment received"}
        </div>

        <div style={{ fontSize: 14, color: "#626d66", lineHeight: 1.7, marginBottom: 28 }}>
          {isConfirmed && donation ? (
            <>
              Thank you — your donation of{" "}
              <strong style={{ color: GREEN }}>{donation.amount.toLocaleString()} GMD</strong>{" "}
              to <strong style={{ color: "#15201a" }}>{donation.campaign_title ?? "this campaign"}</strong> has been confirmed.
            </>
          ) : isFailed ? (
            <>The payment could not be completed. No funds have been taken. You can try again below.</>
          ) : isRefunded && donation ? (
            <>Your donation of {donation.amount.toLocaleString()} GMD was refunded to the account you paid with.</>
          ) : (
            <>
              Your payment is on its way. We&apos;re waiting for confirmation from Wave — this usually takes a few seconds.
              If it doesn&apos;t reflect on the campaign shortly, please check your Wave app.
            </>
          )}
        </div>

        {donation?.status && (
          <div style={{
            display: "inline-flex", alignItems: "center", gap: 8, padding: "6px 16px",
            borderRadius: 20, marginBottom: 28, fontSize: 11, fontWeight: 700,
            letterSpacing: "0.07em", textTransform: "uppercase",
            background: `rgba(${isConfirmed ? "31,153,96" : isFailed ? "239,68,68" : "20,120,74"},0.1)`,
            color: statusColor,
            border: `1px solid rgba(${isConfirmed ? "31,153,96" : isFailed ? "239,68,68" : "20,120,74"},0.25)`,
          }}>
            {isConfirmed ? "Confirmed" : isFailed ? "Failed" : isRefunded ? "Refunded" : "Processing"}
          </div>
        )}

        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          {campaignSlug && (
            <Link
              href={`/campaigns/${campaignSlug}`}
              style={{ display: "block", padding: "13px", borderRadius: 10, background: `${BLUE}`, color: "#fff", fontSize: 14, fontWeight: 700, textDecoration: "none", boxShadow: "0 4px 20px rgba(20,120,74,0.3)" }}
            >
              {isPending ? "Back to campaign" : isConfirmed ? "See campaign" : "Back to campaign"}
            </Link>
          )}
          {(isFailed || isPending) && campaignSlug && (
            <Link
              href={`/quick-pay/${campaignSlug}`}
              style={{ display: "block", padding: "12px", borderRadius: 10, border: "1px solid rgba(21,32,26,0.1)", background: "#fff", color: "#56625b", fontSize: 14, fontWeight: 600, textDecoration: "none" }}
            >
              {isFailed ? "Try again" : "Donate again"}
            </Link>
          )}
          {!campaignSlug && (
            <Link href="/campaigns" style={{ display: "block", padding: "13px", borderRadius: 10, background: `${BLUE}`, color: "#fff", fontSize: 14, fontWeight: 700, textDecoration: "none" }}>
              Browse campaigns
            </Link>
          )}
        </div>

        {isConfirmed && (
          <div style={{ marginTop: 28, padding: "20px 18px", borderRadius: 14, background: "#ffffff", border: "1px solid rgba(21,32,26,0.08)", textAlign: "left" }}>
            <div style={{ fontSize: 14, fontWeight: 700, color: "#15201a", marginBottom: 6 }}>
              Want to know when new campaigns go live in your community?
            </div>
            <div style={{ fontSize: 12, color: "#626d66", marginBottom: 14, lineHeight: 1.6 }}>
              One short email a week. No spam, unsubscribe anytime.
            </div>
            <EmailCaptureForm source="post_donation" campaignSlug={campaignSlug ?? undefined} buttonLabel="Notify me" />
          </div>
        )}

        {ref && (
          <div style={{ marginTop: 28, fontSize: 11, color: "#374151", letterSpacing: "0.04em" }}>
            Payment reference: <span style={{ fontFamily: "monospace", color: "#6e7872" }}>{ref}</span>
          </div>
        )}
      </div>
      <style>{`@keyframes spin { to { transform: rotate(360deg); } }`}</style>
    </div>
  );
}

export default function PaymentSuccessPage() {
  return (
    <Suspense>
      <PaymentSuccessContent />
    </Suspense>
  );
}
