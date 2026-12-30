"""Fees: the public rates and upcoming changes, and the admin's announcements."""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import get_admin_user
from app.core.config import settings
from app.db.database import get_db
from app.models.fee_change import FeeChange, FeeNotice
from app.models.user import User
from app.schemas.fee_change import (
    FeeChangeCreate,
    FeeChangeList,
    FeeChangeRead,
    FeeComparison,
    FeesResponse,
    Rail,
    UpcomingFeeChange,
)
from app.services import fee_changes
from app.services.fees import RAIL_CARD, RAIL_MOBILE_MONEY, FeeRule, announced_rule

router = APIRouter(tags=["Fees"])

MAX_PROBLEMS_SHOWN = 20


def _comparison(rail: str, old: FeeRule, new: FeeRule) -> dict:
    return {
        "rail": rail,
        "old_percent": fee_changes.percent(old.rate),
        "new_percent": fee_changes.percent(new.rate),
        "old_fee": fee_changes.rule_text(old),
        "new_fee": fee_changes.rule_text(new),
        "examples": fee_changes.examples(old, new),
    }


def _change_fields(change: FeeChange) -> dict:
    return _comparison(change.rail, fee_changes.old_rule(change), fee_changes.new_rule(change))


@router.get("/fees", response_model=FeesResponse)
async def get_fees(db: AsyncSession = Depends(get_db)):
    """The rates in force and the announced changes. Public."""
    now = fee_changes.utc_now()
    rules = {rail: await fee_changes.collection_rule(db, rail, at=now) for rail in (RAIL_CARD, RAIL_MOBILE_MONEY)}
    return FeesResponse(
        **{rail: {"percent": fee_changes.percent(rule.rate), "fee": fee_changes.rule_text(rule)} for rail, rule in rules.items()},
        withdrawal_fee_gmd=settings.PLATFORM_FIXED_COMMISSION_GMD,
        upcoming=[
            UpcomingFeeChange(**_change_fields(change), starts_on=fee_changes.expected_start(change, now))
            for change in await fee_changes.upcoming_changes(db, now)
        ],
    )


async def _read(db: AsyncSession, changes: list[FeeChange]) -> list[FeeChangeRead]:
    now = fee_changes.utc_now()
    ids = [change.id for change in changes]
    counts = await fee_changes.notice_counts(db, ids)
    admins = dict(
        (await db.execute(
            select(User.id, User.full_name).where(User.id.in_({change.created_by_admin_id for change in changes}))
        )).tuples().all()
    )
    items = []
    for change in changes:
        problems = await db.execute(
            select(User.email, FeeNotice.problem)
            .join(User, User.id == FeeNotice.user_id)
            .where(FeeNotice.fee_change_id == change.id, FeeNotice.problem.is_not(None))
            .order_by(FeeNotice.id)
            .limit(MAX_PROBLEMS_SHOWN)
        )
        if change.cancelled_at is not None:
            state = "CANCELLED"
        elif fee_changes.has_started(change, now):
            state = "STARTED"
        else:
            state = "ANNOUNCED" if change.announced_at else "SENDING_EMAILS"
        items.append(FeeChangeRead(
            **_change_fields(change),
            id=change.id,
            planned_start=change.planned_start,
            starts_on=fee_changes.expected_start(change, now),
            status=state,
            created_at=change.created_at,
            created_by=admins.get(change.created_by_admin_id),
            announcement=counts[change.id]["ANNOUNCE"],
            cancellation=counts[change.id]["CANCEL"],
            problems=[{"email": email, "problem": problem} for email, problem in problems.all()],
        ))
    return items


@router.get("/admin/fee-changes", response_model=FeeChangeList)
async def list_fee_changes(db: AsyncSession = Depends(get_db), _admin: User = Depends(get_admin_user)):
    changes = (await db.execute(select(FeeChange).order_by(FeeChange.id.desc()))).scalars().all()
    active_users = (await db.execute(select(func.count(User.id)).where(User.is_active.is_(True)))).scalar_one()
    return FeeChangeList(
        first_allowed_start=fee_changes.first_allowed_start(fee_changes.utc_now()),
        active_users=active_users,
        items=await _read(db, list(changes)),
    )


@router.get("/admin/fee-changes/preview", response_model=FeeComparison)
async def preview_fee_change(
    rail: Rail,
    new_percent: Decimal = Query(ge=0, lt=100, decimal_places=2),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """What users would be told, for the admin to check before announcing it."""
    old = await fee_changes.collection_rule(db, rail)
    return _comparison(rail, old, announced_rule(rail, float(new_percent / 100)))


@router.post("/admin/fee-changes", response_model=FeeChangeRead, status_code=status.HTTP_201_CREATED)
async def create_fee_change(
    payload: FeeChangeCreate, db: AsyncSession = Depends(get_db), admin: User = Depends(get_admin_user)
):
    """Announce a new rate. This queues an email to every active user."""
    try:
        change = await fee_changes.schedule_fee_change(
            db, rail=payload.rail, new_rate=float(payload.new_percent / 100), starts_on=payload.starts_on, admin=admin
        )
    except fee_changes.FeeChangeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return (await _read(db, [change]))[0]


@router.post("/admin/fee-changes/{change_id}/cancel", response_model=FeeChangeRead)
async def cancel_fee_change(
    change_id: int, db: AsyncSession = Depends(get_db), admin: User = Depends(get_admin_user)
):
    try:
        change = await fee_changes.cancel_fee_change(db, change_id, admin)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except fee_changes.FeeChangeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return (await _read(db, [change]))[0]
