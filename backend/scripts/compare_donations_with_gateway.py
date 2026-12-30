#!/usr/bin/env python3
"""Compare our donations with the gateway's own list of payments.

Read-only: prints differences and changes nothing. Needs the live gateway key,
so run it where the API runs. Three kinds of difference:

  PAID HERE, NOT THERE   we credited a donation the gateway has not been paid
  PAID THERE, NOT HERE   the gateway was paid and we did not credit it
  AMOUNT DIFFERS         both say paid, for different amounts

Usage:
  python scripts/compare_donations_with_gateway.py
"""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

import app.models

# Relationships refer to models by name, so every model module must be loaded.
for _module in pkgutil.iter_modules(app.models.__path__):
    importlib.import_module(f"app.models.{_module.name}")

from app.db.database import AsyncSessionLocal
from app.models.donation import Donation
from app.services.hexai_service import HexAIPaymentService
from app.services.payout_service import normalize_gateway_status

PAGE = 100


async def gateway_payments() -> dict[str, dict]:
    """Every payment the gateway has, by our reference. The paid one wins if a reference repeats."""
    service, payments, offset = HexAIPaymentService(), {}, 0
    while rows := (await service.list_collections(limit=PAGE, offset=offset)).get("data") or []:
        for row in rows:
            known = payments.get(row["client_reference"])
            if known is None or normalize_gateway_status(known["status"]) != "SUCCEEDED":
                payments[row["client_reference"]] = row
        offset += len(rows)
        await asyncio.sleep(1)  # stay well inside the gateway's request limit
    return payments


async def compare() -> int:
    payments = await gateway_payments()
    async with AsyncSessionLocal() as session:
        donations = (await session.execute(select(Donation).order_by(Donation.id))).scalars().all()

    found = 0
    for d in donations:
        payment = payments.get(d.client_reference)
        paid_there = payment is not None and normalize_gateway_status(payment["status"]) == "SUCCEEDED"
        there = f"{payment['status']} {payment['amount']} {payment['currency']}" if payment else "unknown"
        if d.status == "SUCCEEDED" and not paid_there:
            kind = "PAID HERE, NOT THERE"
        elif d.status != "SUCCEEDED" and paid_there:
            kind = "PAID THERE, NOT HERE"
        elif paid_there and (payment["currency"] != "GMD" or abs(float(payment["amount"]) - d.amount) >= 0.01):
            kind = "AMOUNT DIFFERS"
        else:
            continue
        found += 1
        print(
            f"{kind:<21} {d.client_reference:<16} campaign {d.campaign_id:<5} here: {d.status} {d.amount:.2f} "
            f"({d.provider or 'no rail'}, {d.reconciliation_source or 'no source'})  gateway: {there}"
        )
    print(f"\n{len(donations)} donations here, {len(payments)} payments at the gateway, {found} differences")
    return found


if __name__ == "__main__":
    asyncio.run(compare())
