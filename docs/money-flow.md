# How Money Flows Through Kambeng

_A deep dive into every path money takes through the platform: donations in, withdrawals out, platform commissions, the ledger that records it all, and the reconciliation machinery that keeps the three in agreement. Written 2026-07-12 against the `development` branch._

---

## 1. The cast

| Actor | Role |
|---|---|
| **Donor** | Gives money to a campaign. Needs no account — quick-pay is anonymous-friendly. |
| **Organizer** | Owns campaigns, withdraws raised funds to their Wave account. Must be KYC-approved to withdraw. |
| **Admin** | Reconciles stuck payments, manages payouts, withdraws platform commissions. |
| **HexAI Payment Gateway (HPG)** | The money rail. Handles Wave mobile-money **collections** (donations in) and **payouts** (withdrawals out). Charges its fee once, on the collection. |
| **Stripe** | Secondary rail for card donations. |
| **Wave** | The mobile-money wallet where organizers actually receive funds. Kambeng never touches it directly — HPG does. |

Money never sits in a Kambeng-controlled account per se: donations land in the platform's HPG wallet, and withdrawals are paid out of it. The database tracks **claims** on that wallet.

## 2. Fee structure

All fees are configured in [backend/app/core/config.py](../backend/app/core/config.py) via environment variables:

| Setting | Default | Applied |
|---|---|---|
| `HEXAI_COLLECTION_FEE_PERCENT` | 2% | Deducted by HPG from every successful **mobile-money donation** (Wave; past APS donations paid the same) before it lands in the platform wallet |
| `HEXAI_CARD_COLLECTION_FEE_PERCENT` | 6% | The same, for **card donations**, which run over Waychit. It goes to **8%** on 18 January 2027; see [The card fee goes to 8%](#the-card-fee-goes-to-8) |
| `HEXAI_MINIMUM_COLLECTION_FEE_GMD`, `HEXAI_MINIMUM_COLLECTION_FEE_PERCENT` | D1, 0 | Minimum fee on a mobile-money donation: an amount plus a share of the gift. Counts from the first announced change of that rail |
| `HEXAI_CARD_MINIMUM_COLLECTION_FEE_GMD`, `HEXAI_CARD_MINIMUM_COLLECTION_FEE_PERCENT` | D1, 5% | The same, for card donations |
| `HEXAI_WITHDRAWAL_FEE_PERCENT` | 0 | The gateway does not charge payouts, so no gateway fee comes off a **withdrawal** (organizer or admin-commission) |
| `HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD` | 0 | Smallest gateway fee on a withdrawal. It applies even when the percentage is 0, so both must be 0 for "no fee" |
| `PLATFORM_FIXED_COMMISSION_GMD` | D10 | Kambeng's flat commission per organizer withdrawal, per the TOR — this is the platform's revenue |
| `MINIMUM_DONATION_GMD` | D10 | Smallest donation the API accepts (one-off and recurring) |
| `ADMIN_COMMISSION_WAVE_NUMBER` | — | Destination Wave account for platform commission withdrawals (falls back to the requesting admin's number) |

The rate is the **rail's**, not a flat platform number: [fees.py](../backend/app/services/fees.py) picks it from `Donation.provider`, so a D1,000 card gift credits D940 where the same gift over Wave credits D980.

**A donation keeps the fee it was charged.** The fee is stored on the donation (`Donation.collection_fee`) when it is credited, and the campaign audit, the admin pages and the scripts read it from there. Donations credited before the fee was stored have none; they were charged 2% on mobile money and 6% on cards, and `recorded_collection_fee` in fees.py keeps those two rates for them. Changing a rate setting therefore never changes a past figure. Withdrawals store their own fees on the `payouts` row, so past ones keep the 2% they paid.

### Announced fee changes

The two collection rates above are only the **starting** rates. An admin changes a rail's fee on the admin page **Fees**, and [fee_changes.py](../backend/app/services/fee_changes.py) does the rest:

- **14 days' notice.** The new fee starts at 00:00 on a day that begins at least 14 full days later. An earlier date is refused.
- **One email per active user**, sent by the worker every 5 minutes until all are out. It is a service notice, so it ignores marketing choices. The site shows the change until it starts. Users who sign up later get no email.
- **The start only moves later.** No notice is sent less than 14 full days before the start: if emails are still waiting by then, the start moves first, and the admin page shows it. Nothing starts while an email waits, or when no email was accepted at all.
- **It starts by itself.** The fee is looked up by date (`collection_rule`), so no job has to run that day. The day the donor **started** the payment counts: started before the change and paid after it, the old fee applies.
- **Cancelling** works until the start. Users who were told get a second email.

An announced fee is the percentage or the rail's minimum fee, whichever is higher, **rounded up** to the dalasi. It keeps the minimum it was announced with, so a later change of those settings needs a new announcement. To bring only the rounding and the minimum to a rail, announce the percentage it already has. Until a rail's first change starts, its fee rounds down and has no minimum.

| Donation | Mobile money 2%: before, after | Card: 6% before, 8% after |
|---|---|---|
| D10 | D0, D1 | D0, D2 |
| D25 | D0, D1 | D1, D3 |
| D125 | D2, D3 | D7, D10 |
| D1,000 | D20, D20 | D60, D80 |

### The card fee goes to 8%

From **18 January 2027** the gateway (HPG) charges one fixed fee: 2% on Wave and **8% on cards**. Kambeng passes that on, so card donations go from 6% to 8% on the same day. The change is announced on the admin page Fees and starts by itself.

- **Both start on the same day.** If the gateway is first, Kambeng pays the difference on every card donation. If Kambeng is first, campaigns pay more than the gateway takes.
- **Do not change `HEXAI_CARD_COLLECTION_FEE_PERCENT`.** That would charge 8% at once, without the 14 days' notice our terms promise.
- Only one change per rail can wait at a time. To announce another, cancel the waiting one first.

### Whole dalasi, always

Kambeng deals in whole dalasi. Nothing in the system stores, sends or displays bututs, because the payment rail refuses payouts that carry them (D134.06 is rejected where D134.00 settles — HPG integration notice, 20 Sep 2026) and a balance the rail can't pay out is not a balance.

[money.py](../backend/app/services/money.py) is the single place that decides how:

| Rule | Direction | Why |
|---|---|---|
| Amounts entering the API (donations, recurring plans, withdrawals, campaign and goal targets) | rejected if fractional (422) | the person typing it should hear about it, not discover a silent rounding later |
| Credits, payouts, balances (`floor_dalasi`) | **down** | a balance is never larger than the money behind it |
| Collection fees until the rail's first announced change (`floor_dalasi`), and past donations without a stored fee | **down** | the fee users know until they are told otherwise |
| Collection fees from that change on (`ceil_dalasi`) | **up** | recording less than we are billed would leave the wallet short |
| A percentage fee on payouts (`ceil_dalasi`; none today) | **up** | recording less than we are billed would leave the wallet short |
| Payout remainder (`split_whole_dalasi`) | carried forward | a sub-dalasi remainder stays in the balance for the next withdrawal — never dropped |

Because gross amounts arrive whole and every fee is whole, `gross == net + fees` holds exactly in whole dalasi. All arithmetic runs on integer bututs internally (`0.1 + 0.2` is not `0.3`).

**While collection fees round down**, the gateway's cut can be more than the whole dalasi we record, so `campaign.amount_raised` can run marginally ahead of the HPG wallet. That gap is the platform's to absorb, and `build_campaign_amount_reconciliation` measures it. Once a rail's announced change has started, its fee covers the cut and new donations no longer add to the gap.

### Minimum donation

`MINIMUM_DONATION_GMD` (default **D10**) is the smallest donation the API accepts, on one-off donations and recurring plans alike ([app/schemas/money.py](../backend/app/schemas/money.py)). Below it the rail's cut and the per-transaction overhead swallow the gift. The recurring worker applies the same floor: a legacy plan below the minimum is skipped with a `recurring_charge_below_minimum` warning rather than charged.

**Worked example — donor gives D2,000; organizer later withdraws it:**

| | Card, 6% (until the change) | Card, 8% (after it) | Wave, 2% |
|---|---|---|---|
| Donor pays | D2,000 | D2,000 | D2,000 |
| Gateway fee at collection | −D120 | −D160 | −D40 |
| Credited to campaign (`amount_raised`) | D1,880 | D1,840 | D1,960 |
| Kambeng commission at withdrawal (flat) | −D10 | −D10 | −D10 |
| Organizer receives on Wave | **D1,870** | **D1,830** | **D1,950** |

## 3. Reference prefixes — how transactions are routed

Every external transaction carries a `client_reference` whose **prefix determines how webhooks and reconciliation route it**:

| Prefix | Meaning | Created by |
|---|---|---|
| `DON-` | One-time donation | `POST /payments/donate` |
| `REC-` | Recurring-donation charge | Scheduler worker (`recurring_charge_service`) |
| `PAYOUT-` | Organizer withdrawal | `POST /payments/withdraw` (the only withdrawal endpoint — a legacy unguarded one was removed 2026-07-12) |
| `OUT-` | Organizer withdrawal (older format, still recognized) | historical |
| `ADMIN-COMM-` | Platform commission withdrawal | `POST /admin/commissions/withdraw` |

## 4. Flow 1 — One-time donation (Wave via HPG)

**Code path:** [payments.py `POST /payments/donate`](../backend/app/api/routes/payments.py) → [hexai_service.initiate_donation](../backend/app/services/hexai_service.py) → resolution via [payment_reconciliation.reconcile_donation_status](../backend/app/services/payment_reconciliation.py)

```mermaid
sequenceDiagram
    participant D as Donor
    participant K as Kambeng API
    participant H as HPG
    D->>K: POST /payments/donate (amount, campaign, optional goal)
    K->>H: POST /collections/initiate (DON-xxx)
    H-->>K: redirect_url
    K->>K: Donation(PENDING) + Ledger DONATION(PENDING)
    K-->>D: redirect to Wave payment page
    D->>H: pays on Wave
    H->>K: webhook transaction.completed (SUCCEEDED)
    K->>K: reconcile_donation_status(...)
```

Step by step:

1. **Initiate.** The API asks HPG for a collection session *first*; only if HPG accepts does it write a `Donation` row (`status=PENDING`, optionally attributed to a `CampaignGoal` via `goal_id`, and linked to the donor's account via `user_id` when they're logged in — anonymous quick-pay stays unlinked) and a mirrored `TransactionLedger` row (`DONATION`, `PENDING`, gross = net at this point since fees aren't known to be owed until success). Linked donations power the donor's giving history at `GET /payments/donations/me`.
2. **Donor pays** on the Wave page HPG returned. Kambeng is not in that loop.
3. **Resolution.** Exactly one of five paths finalizes the donation — all of them funnel through `reconcile_donation_status`, which is the **only** function allowed to move donation money state:
   - **Webhook** (`POST /webhooks/hexai`, HMAC-verified against `HEXAI_WEBHOOK_SECRET`): `DON-`/`REC-` references with a terminal status. The message only says which payment to look at: the API asks HPG for that payment, and HPG's answer decides (see below).
   - **Client poll** (`GET /payments/donations/{ref}/status`): the payment success page polls; if the donation is still PENDING the API asks HPG the same way and reconciles on the spot (source `WEBHOOK`, reason `hexai_poll_confirmed`). The page asks every five seconds for a minute; the API asks HPG at most once in 15 seconds for each donation.
   - **Scheduled check** (every five minutes, [pending_donations.py](../backend/app/services/pending_donations.py)): finds a payment when no message arrives and the donor does not come back (source `WEBHOOK`, reason `scheduled_check`). See below.
   - **Stripe confirm** (see Flow 2).
   - **Manual admin** (`POST /payments/admin/donations/{ref}/approve|reject`): audited via `DONATION_MANUAL_APPROVED`.

**Asking HPG** ([gateway_check.py](../backend/app/services/gateway_check.py)). Before a pending donation changes, the API reads the payment at `collections/status/{ref}` with its own key:

- Paid, with the same amount in GMD: credited. Failed, cancelled or expired: `FAILED`. Still open: nothing changes.
- Refunded: booked as a refund, also when we never heard of the payment (see Refunds).
- Another amount or currency, or a payment HPG does not know: nothing changes and admins get an email. After comparing, they can compare it in `/admin/gateway`.
- No answer: nothing changes, and the webhook answers 503 so that HPG sends the message again (5 attempts over about 51 minutes).

In production, messages HPG marks as test traffic are ignored, for donations and payouts.

**The scheduled check** runs in the worker. It reads HPG's list of paid payments of the last day, and asks about each open donation: every run in its first hour, then once an hour, then once a day, for a week. After that, `/admin/gateway` still finds it. It also reads the list of refunded payments, so a refund whose message was lost is booked as well. New donations go first, and one run makes at most 15 requests, because HPG accepts 100 in 15 minutes from us, donors included. If the job has not finished for about 15 minutes, admins get an email, then one every six hours. That email comes from the worker itself, so it cannot tell that the worker is down.

**When HPG is slow.** Starting a payment and confirming a code wait up to 45 seconds. If a new payment gets no answer, the donor is asked to wait and try again: without a payment link nothing can be paid. If a code gets no answer, the wallet may have been charged, so the donation stays `PENDING` and the donor sees "Waiting for confirmation".

`scripts/compare_donations_with_gateway.py` lists every donation that differs from HPG's own list. It changes nothing.

**What `reconcile_donation_status` guarantees** (all under `SELECT ... FOR UPDATE`):

- **Idempotent**: re-delivering the same terminal status is a no-op.
- **Conflict-safe**: a donation already finalized as `SUCCEEDED` cannot flip to `FAILED` (raises `DonationTransitionConflictError`) — no source can overwrite another.
- **Paid after a failed try**: a donor can try again on the same payment page. `FAILED` becomes `SUCCEEDED` once, and only after HPG has just confirmed the payment. A donation an admin rejected stays rejected: if HPG then reports it paid, admins get an email, and only an admin can approve it (HPG is asked again). `/admin/gateway` lists every pending or failed donation that HPG has as paid.
- On success it computes the HPG collection fee **at the fee of that donation's rail on the day it was started** (2% mobile money and 6% card until an announced change), stores it on the donation (`collection_fee`) and `hexai_fee`/`net_amount` on the ledger row, and **credits `campaign.amount_raised` with the NET amount** — D980 of a D1,000 Wave gift, D940 of the same gift by card, both whole dalasi. Goal progress (`goal.amount_raised`) gets the same net credit, and a `TARGET`-mode campaign auto-`CLOSED`s when it reaches its target.
- Ledger row is flipped to `SUCCEEDED`/`FAILED` with reconciliation metadata (source, reason, admin, timestamp).

### Refunds

When a payment goes back to the donor, HPG sends `payment.refunded` with the donation's reference. Only full refunds exist. [donation_refunds.py](../backend/app/services/donation_refunds.py) books it once, however often the event arrives:

- HPG is asked first, as for a payment. Only when its own record says refunded, for the donation's amount, is the refund booked. No answer: the webhook answers 503 and HPG sends the message again.
- The donation becomes `REFUNDED`, and `refunded_at` holds the day of the refund (the day we found it, when the message was lost). A late payment event cannot credit it again.
- The campaign and its goal lose what the donation gave them: the net amount at the fee it was charged, plus a fee Kambeng covered and any match. The match returns to its pool. A campaign or goal that was completed and is now below its target opens again.
- **Reports:** the payment stays in the figures of its own day, marked as refunded. The refund comes off on the day it was made. In the ledger the payment becomes `REVERSED` and the refund is a `REFUND` row, also `REVERSED`, with negative amounts. Together they are zero, so totals over `SUCCEEDED` rows need neither.
- **Already withdrawn:** the campaign's balance goes below zero and is shown that way to its organizer and in Reconciliations. Nothing can be withdrawn until new donations fill the gap, or an admin writes it off against commissions. Admins get an email at once, and the daily money audit repeats it until the balance is back at zero.
- **A refund we can't book** (unknown reference, not the whole amount, or not in HPG's own record) changes nothing, and admins get an email.

`payment.refund_failed` changes nothing: the donor was not paid back and the donation stands.

> **Key invariant:** `campaign.amount_raised` is always **net of collection fees** — it represents money that actually exists in the platform's HPG wallet, which is what makes the withdrawal balance math in §6 sound.

## 5. Flow 2 — Card donation (Stripe)

**Code path:** [payments.py `/payments/stripe/create-payment-intent` and `/payments/stripe/confirm`](../backend/app/api/routes/payments.py)

Same `Donation` + ledger rows as Flow 1, different rail: the frontend creates a Stripe PaymentIntent, the donor pays by card, then the frontend calls `/stripe/confirm`. The server **retrieves the PaymentIntent from Stripe server-side** (never trusts the client) and only reconciles to `SUCCEEDED` (source `STRIPE`) if Stripe itself says `succeeded`. From there it's the same `reconcile_donation_status` machinery — same net-credit, same idempotency.

## 6. Flow 3 — Recurring donations

**Code path:** [scheduler_worker](../backend/app/workers/scheduler_worker.py) → [recurring_charge_service.process_recurring_charges](../backend/app/services/recurring_charge_service.py), daily at 02:00 UTC

Recurring donations are **donor-initiated, not auto-charged** — Wave has no card-on-file equivalent here:

1. Donor sets up a plan (`POST /payments/donations/recurring`: amount, frequency WEEKLY/MONTHLY/QUARTERLY/ANNUAL, anchor date).
2. Each night the worker finds plans with `next_charge_date <= today`, and for each: creates an HPG collection session (`REC-` reference), inserts a PENDING `Donation` + ledger row, and **emails the donor a payment link**.
3. If the donor pays, the normal donation resolution (Flow 1, step 3) takes over.
4. `next_charge_date` advances regardless of whether the donor pays — an unpaid link simply expires as a PENDING donation.
5. If the campaign went inactive, the plan is auto-deactivated instead of charged.

> The worker runs **only** in the dedicated worker container. It was previously also scheduled in the API process, which double-created charge sessions and dunning emails — fixed by consolidating all jobs into `scheduler_worker.py`.

## 7. Flow 4 — Organizer withdrawal (payout)

**Code path:** [payments.py `POST /payments/withdraw`](../backend/app/api/routes/payments.py) → [hexai_service.initiate_payout](../backend/app/services/hexai_service.py) → resolution via [payout_service.apply_payout_status](../backend/app/services/payout_service.py)

### Preconditions and balance math

1. **KYC gate**: `current_user.kyc_status == "APPROVED"` or 403.
2. **Ownership**: only the campaign owner.
3. **Balance**: `available = campaign.amount_raised − Σ net of SUCCEEDED payouts − Σ net of PENDING payouts`. Because `amount_raised` is already net of collection fees and we subtract *net* payout amounts, this equals what genuinely remains in the HPG wallet for this campaign. PENDING payouts reserve their amount (they're already in flight at the gateway); a FAILED payout releases its hold.
4. **Fees**: `net = gross − D10`, Kambeng's flat commission per the TOR. There is no gateway fee here: the gateway took all of its fees at collection. Rejected if net < D1, so the practical minimum withdrawal is D11.
5. **Whole dalasi**: the payment rail refuses any payout carrying butut precision — D134.06 is rejected where D134.00 settles (HPG integration notice, 20 Sep 2026; it is what made the 16 Sep payout fail ~30s after a `200 PROCESSING` with an unhelpful `Request invalid`). The net is therefore floored to a whole dalasi via [`money.split_whole_dalasi`](../backend/app/services/money.py), and the sub-dalasi remainder is subtracted from the recorded `gross_amount` so it stays in the campaign's available balance for the next withdrawal — never rounded up (which would pay out money the balance doesn't back), never dropped (which would lose the organizer's money a few bututs at a time). `initiate_payout` re-checks this and raises `amount_not_whole` (400) rather than letting a fractional amount reach the rail; the endpoint surfaces any gateway 4xx as a 400, since resending it unchanged cannot succeed.

### Execution order (deliberate)

1. The `campaigns` row is locked and the balance checked against it.
2. The payout is written and committed: a `Payout` row (`PAYOUT-<ms-timestamp>-<random>`, full fee breakdown, `status=PENDING`) and a `TransactionLedger` row (`WITHDRAWAL`, `PENDING`, same breakdown).
3. HPG's `payouts/send` is called, with the payout's `client_reference` as the `idempotency-key`.

What happens next depends on HPG's answer:

| HPG's answer | Payout |
|---|---|
| Accepted | stays `PENDING`, HPG's transaction id is stored, "Withdrawal initiated" email goes out |
| Refused (4xx) | `FAILED`, the hold on the balance and any fee waiver are released |
| None, or one that doesn't settle it (timeout, 5xx, 408, 409) | stays `PENDING` and keeps its hold |

A payout HPG never answered has `gateway_requested_at` but no `gateway_transaction_id`. It is looked up at HPG by our reference (`GET /client/transactions?type=PAYOUT&search=…`): when the same withdrawal is requested again, on every status check below, and every 10 minutes by the `settle_unanswered_payouts` job. If HPG has it, its id and status are recorded. If HPG has no record of it 10 minutes after we last asked:

- requesting the same withdrawal again sends the same payout again, with the same reference and key;
- a status check marks it `FAILED` (the scheduled job waits an hour).

HPG being unreachable is never read as "no record".

### Resolution — five paths, one function

All payout state changes go through `payout_service.apply_payout_status` (idempotent; updates the matching `WITHDRAWAL` ledger row in the same commit; sends the confirmed/failed email to the organizer; logs every transition with its source):

| Path | Trigger | Source tag |
|---|---|---|
| **Webhook** | HPG notifies. Matched by `PAYOUT-`/`OUT-`/`ADMIN-COMM-` prefix on **any** event name; body parsed leniently (transaction under `transaction`/`payout`/`data` or top-level); status wording normalized (`SUCCESS`, `COMPLETED`, `PAID`, `DELIVERED` → SUCCEEDED; `CANCELLED`, `REJECTED`, `EXPIRED`, … → FAILED) | `WEBHOOK` |
| **Owner poll** | `GET /payments/withdraw/status/{ref}` — if PENDING, asks HPG directly and reconciles | `POLL` |
| **Scheduled check** | `settle_unanswered_payouts` in the worker, every 10 minutes, for payouts HPG never answered | `WORKER` |
| **Admin verify** (guard rail 1) | `POST /admin/payouts/{id}/verify` — "Verify with HPG" button on `/admin/payouts`; fetches the gateway's real status and applies it if terminal | `VERIFY` |
| **Manual override** (guard rail 2) | `POST /admin/payouts/{id}/mark-succeeded` — "Mark paid" button; **only** PENDING→SUCCEEDED (409 otherwise), written to the admin audit log as `PAYOUT_MANUAL_OVERRIDE` | `MANUAL` |

> History note: payout webhooks were effectively unhandled until 2026-07-11 — a strict body schema 422-rejected nonstandard shapes before logging, only one event name was matched, and only exact-uppercase statuses counted. That's why payouts sat PENDING for weeks; the guard rails exist so a lost webhook can never strand money state again.

## 8. Flow 5 — Platform commissions

**Where revenue comes from:** the flat D10 `platform_commission` on each successful organizer withdrawal. It is *not* moved anywhere at withdrawal time — it simply stays in the platform's HPG wallet because the organizer only received `net`.

**Accounting** ([admin.py `GET /admin/commissions`](../backend/app/api/routes/admin.py)):

```
earned     = Σ platform_commission over SUCCEEDED campaign payouts (campaign_id NOT NULL)
withdrawn  = Σ platform_commission over SUCCEEDED admin payouts   (campaign_id IS NULL)
pending    = Σ platform_commission over PENDING  admin payouts    (campaign_id IS NULL)
available  = earned − withdrawn − pending
```

**Withdrawal** (`POST /admin/commissions/withdraw`): validates against `available`, one request at a time, saves a `Payout` with `campaign_id=NULL` and reference `ADMIN-COMM-…`, audit-logs `COMMISSION_WITHDRAWAL_INITIATED`, and then sends via HPG (no payout fee; floored to a whole dalasi like every payout — the remainder stays in `available_commissions`) to `ADMIN_COMMISSION_WAVE_NUMBER`. It is sent, retried and resolved like the payouts in Flow 4 (the `ADMIN-COMM-` prefix is in the webhook's payout matcher).

## 9. The three books

Money state lives in three places that must agree:

| Book | Table | What it answers |
|---|---|---|
| **Operational** | `donations`, `payouts` | "What is the state of this specific transaction?" Drives UI, webhooks, reconciliation. |
| **Aggregate** | `campaigns.amount_raised`, `campaign_goals.amount_raised` | "How much has this campaign raised (net)?" Drives progress bars and withdrawal balances. Donations change it only through `reconcile_donation_status` and `refund_donation`. |
| **Audit** | `transaction_ledgers` | "Every money movement with its fee breakdown." Drives admin reports and `total_platform_revenue` in `/admin/system/stats`. |

Supporting records: `admin_audit_logs` (manual approvals/overrides/commission withdrawals) and structured logs (every transition carries `action`, `client_reference`, source).

`scripts/reconcile_campaign_totals.py` can audit `amount_raised` against the donation history when drift is suspected.

## 10. Known gaps and sharp edges

Ordered by risk:

1. **Unpaid recurring links accumulate as PENDING donations** with PENDING ledger rows, indistinguishable at a glance from payment failures. Consider expiring them after N days.
2. **Fee assumptions are config, not contract.** The fee on each rail has to be the same as what HPG charges. If HPG changes a rate and no matching change is announced here for the same day, `amount_raised` silently drifts from wallet reality. The reconciliation script is the safety net.

**Fixed 2026-07-12** (kept here for history):

- ~~Legacy `POST /campaigns/{slug}/withdraw` skipped KYC, balance check, and ledger~~ — endpoint deleted; `/payments/withdraw` is the only withdrawal path, and a regression test asserts the old route stays dead.
- ~~Ledger rows went stale on webhook/verify/manual payout resolution~~ — `apply_payout_status` now updates the `WITHDRAWAL` ledger row in the same commit, and the owner-poll endpoint routes through the same service instead of duplicating the logic.
- ~~PENDING payouts didn't reserve balance~~ — in-flight payouts now reduce `available_balance`; FAILED releases the hold.

## 11. Quick reference — where to look when money misbehaves

| Symptom | First stop |
|---|---|
| Donation paid but campaign total didn't move | `GET /payments/donations/{ref}/status` (self-heals via HPG poll), then `/admin/donations/pending` → manual approve |
| Payout stuck PENDING | `/admin/payouts` → **Verify with HPG**, then **Mark paid** if confirmed out-of-band |
| Campaign balance is below zero | A donation was refunded after the money was withdrawn: `/admin/reconciliations` shows the gap and can write it off |
| Campaign total looks wrong | `scripts/reconcile_campaign_totals.py` (dry-run by default), then `scripts/recompute_whole_dalasi_totals.py` to re-record at the right rail fee |
| Revenue numbers disagree between admin screens | Ledger rows resolved before 2026-07-12 may still be PENDING (the sync fix isn't retroactive) — reconcile old `WITHDRAWAL` ledger rows against the payouts table |
| Webhook signature failures in logs | `HEXAI_WEBHOOK_SECRET` mismatch; check `sig_preview` in the `hexai_webhook_invalid_signature` log entries |

## 12. Correcting the historical record

Two rules arrived after money had already moved, so the stored data predates them:

- **Card donations were recorded at 2%** instead of the 6% Waychit cost then. Every card donation credited its campaign roughly 4% that never landed in the HPG wallet — a claim on money that isn't there, which surfaces as a payout the wallet can't cover.
- **Amounts carried bututs**, from percentage fees applied to fractional values.

[`scripts/recompute_whole_dalasi_totals.py`](../backend/scripts/recompute_whole_dalasi_totals.py) re-records every settled donation at the fee it was charged (its own rail's rate at the time), in whole dalasi: it recomputes `campaign.amount_raised`, each `CampaignGoal.amount_raised`, and the `hexai_fee`/`net_amount` on the matching `DONATION` ledger rows. It is **dry-run by default** and prints every delta plus how much of the total is the card-rate correction; `--apply` commits.

One caveat before applying: promotional credits (matched donations, rebates, absorbed fees) are not part of the donation sum, so a campaign that received them will legitimately show a higher `amount_raised` than the script computes. Read the deltas against `promo_applications` before committing on a database where promos have run.
