"""Reconciliation of submitted intents (Bloco 4.1).

The branch that matters most for the pilot: `adminMint` emits only a plain
Transfer, which the indexer never consumes, so a welcome grant stays
`submitted` and its `token_grants` row `pending` forever. Reconciliation is the
only thing that closes it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import falcon.util
from sqlalchemy import select, update

from iconomy.accounts.grants import TokenGrant, TokenGrantStatus
from iconomy.accounts.models import User
from iconomy.core.db import Database
from iconomy.enrollments.models import Enrollment, EnrollmentStatus
from iconomy.indexer.models import OnchainIntent, OnchainIntentKind, OnchainIntentStatus
from iconomy.indexer.reconcile import MIN_AGE, STUCK_AFTER, ReconciliationProcessor
from iconomy.peacecoin.adapter import TxOutcome

if TYPE_CHECKING:
    from iconomy.peacecoin.fake import FakePeaceCoin


def _intent(
    database: Database,
    kind: OnchainIntentKind,
    *,
    tx_hash: str,
    age: timedelta,
    payload: dict | None = None,
) -> uuid.UUID:
    intent_id = uuid.uuid4()
    submitted_at = datetime.now(UTC) - age

    async def insert() -> None:
        async with database.session() as session:
            session.add(
                OnchainIntent(
                    id=intent_id,
                    kind=kind,
                    idempotency_key=str(intent_id),
                    status=OnchainIntentStatus.SUBMITTED,
                    tx_hash=tx_hash,
                    payload=payload or {},
                )
            )
            await session.flush()
            # updated_at is server-set to now; backdate it so the age gate
            # treats this as a submission made `age` ago.
            await session.execute(
                update(OnchainIntent)
                .where(OnchainIntent.id == intent_id)
                .values(updated_at=submitted_at)
            )

    falcon.util.async_to_sync(insert)
    return intent_id


def _status(database: Database, intent_id: uuid.UUID) -> OnchainIntentStatus:
    async def read() -> OnchainIntentStatus:
        async with database.session() as session:
            return (
                await session.execute(
                    select(OnchainIntent.status).where(OnchainIntent.id == intent_id)
                )
            ).scalar_one()

    return falcon.util.async_to_sync(read)


def _grant_for(database: Database, intent_id: uuid.UUID, amount_wei: int) -> uuid.UUID:
    grant_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            # token_grants.user_id is a FK; borrow any user.
            user_id = (await session.execute(select(User.id))).scalars().first()
            assert user_id is not None
            session.add(
                TokenGrant(
                    id=grant_id,
                    user_id=user_id,
                    amount=amount_wei,
                    reason="boas-vindas",
                    intent_id=intent_id,
                    status=TokenGrantStatus.PENDING,
                )
            )

    falcon.util.async_to_sync(insert)
    return grant_id


def _grant_status(database: Database, grant_id: uuid.UUID) -> TokenGrantStatus:
    async def read() -> TokenGrantStatus:
        async with database.session() as session:
            return (
                await session.execute(select(TokenGrant.status).where(TokenGrant.id == grant_id))
            ).scalar_one()

    return falcon.util.async_to_sync(read)


def _a_user(database: Database) -> uuid.UUID:
    user_id = uuid.uuid4()

    async def insert() -> None:
        async with database.session() as session:
            session.add(
                User(
                    id=user_id,
                    external_subject=str(user_id),
                    email=f"{user_id}@example.org",
                    name="Pessoa",
                    is_institutional=False,
                    wallet_address="0x" + "1" * 40,
                )
            )

    falcon.util.async_to_sync(insert)
    return user_id


OLD = MIN_AGE + timedelta(minutes=1)


def test_a_successful_admin_mint_is_confirmed_and_the_grant_completed(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    tx = "0x" + "a" * 64
    intent_id = _intent(database, OnchainIntentKind.ADMIN_MINT, tx_hash=tx, age=OLD)
    _a_user(database)
    grant_id = _grant_for(database, intent_id, 1000 * 10**18)
    # Fake reports SUCCESS for any hash by default.

    changed = falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    assert changed == 1
    assert _status(database, intent_id) == OnchainIntentStatus.CONFIRMED
    assert _grant_status(database, grant_id) == TokenGrantStatus.COMPLETED


def test_a_reverted_admin_mint_fails_the_grant(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    tx = "0x" + "b" * 64
    peacecoin.set_tx_outcome(tx, TxOutcome.REVERTED)
    intent_id = _intent(database, OnchainIntentKind.ADMIN_MINT, tx_hash=tx, age=OLD)
    _a_user(database)
    grant_id = _grant_for(database, intent_id, 1000 * 10**18)

    falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    assert _status(database, intent_id) == OnchainIntentStatus.FAILED
    assert _grant_status(database, grant_id) == TokenGrantStatus.FAILED


def test_a_fresh_intent_is_left_alone(database: Database, peacecoin: FakePeaceCoin) -> None:
    tx = "0x" + "c" * 64
    intent_id = _intent(
        database, OnchainIntentKind.ADMIN_MINT, tx_hash=tx, age=timedelta(seconds=30)
    )

    changed = falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    assert changed == 0
    assert _status(database, intent_id) == OnchainIntentStatus.SUBMITTED


def test_an_indexed_kind_is_never_confirmed_here(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    """A send succeeds on-chain but reconciliation must not confirm it — the
    indexer owns that transition, and jumping it would skip the feed row."""
    tx = "0x" + "d" * 64
    intent_id = _intent(database, OnchainIntentKind.SEND_WITH_MESSAGE, tx_hash=tx, age=OLD)

    changed = falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    assert changed == 0
    assert _status(database, intent_id) == OnchainIntentStatus.SUBMITTED


def test_a_reverted_send_fails_even_though_it_is_indexed(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    """A revert is terminal whatever the kind: the indexer will never see an
    event for a reverted tx, so reconciliation is what fails it."""
    tx = "0x" + "e" * 64
    peacecoin.set_tx_outcome(tx, TxOutcome.REVERTED)
    intent_id = _intent(database, OnchainIntentKind.SEND_WITH_MESSAGE, tx_hash=tx, age=OLD)

    falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    assert _status(database, intent_id) == OnchainIntentStatus.FAILED


def test_a_reverted_redemption_drops_the_enrollment(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    user_id = _a_user(database)
    course_id = uuid.uuid4()

    async def seed() -> None:
        from datetime import datetime as dt

        from iconomy.courses.models import Course, CourseStatus

        async with database.session() as session:
            session.add(
                Course(
                    id=course_id,
                    title="Curso",
                    description="Descrição suficientemente longa.",
                    instructor_id=user_id,
                    workload_hours=10,
                    access_types=["distribution_code"],
                    status=CourseStatus.PUBLISHED,
                    published_at=dt.now(UTC),
                )
            )
            session.add(
                Enrollment(
                    course_id=course_id,
                    user_id=user_id,
                    access_type="distribution_code",
                    status=EnrollmentStatus.ACTIVE,
                )
            )

    falcon.util.async_to_sync(seed)

    tx = "0x" + "f" * 64
    peacecoin.set_tx_outcome(tx, TxOutcome.REVERTED)
    _intent(
        database,
        OnchainIntentKind.REDEEM_DISTRIBUTION_CODE,
        tx_hash=tx,
        age=OLD,
        payload={"user_id": str(user_id), "course_id": str(course_id)},
    )

    falcon.util.async_to_sync(ReconciliationProcessor(database, peacecoin).tick)

    async def read_enrollment() -> EnrollmentStatus:
        async with database.session() as session:
            return (
                await session.execute(
                    select(Enrollment.status).where(Enrollment.user_id == user_id)
                )
            ).scalar_one()

    assert falcon.util.async_to_sync(read_enrollment) == EnrollmentStatus.DROPPED


def test_a_stuck_intent_alerts_but_is_not_resubmitted(
    database: Database, peacecoin: FakePeaceCoin
) -> None:
    tx = "0x" + "1" * 64
    peacecoin.set_tx_outcome(tx, TxOutcome.PENDING)
    intent_id = _intent(
        database, OnchainIntentKind.ADMIN_MINT, tx_hash=tx, age=STUCK_AFTER + timedelta(minutes=1)
    )

    sent: list[str] = []

    class _Alerter:
        async def send(self, message: str) -> None:
            sent.append(message)

    processor = ReconciliationProcessor(database, peacecoin, _Alerter())  # type: ignore[arg-type]
    falcon.util.async_to_sync(processor.tick)

    # A terminal stuck state prevents repeated alerts and automatic retries.
    assert _status(database, intent_id) == OnchainIntentStatus.STUCK
    assert len(sent) == 1
    assert "presa" in sent[0]

    # The next cron pass no longer selects it, so the alert is one-shot.
    assert falcon.util.async_to_sync(processor.tick) == 0
    assert len(sent) == 1
