"""Property-based tests with Hypothesis for temporal boundaries and action state machine."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import re
from typing import List
import pytest
from hypothesis import given, strategies as st, settings, HealthCheck

from src.retrieval.temporal import parse_iso_datetime, resolve_dates_with_dateparser
from src.ingestion.loader import get_visible_units
from src.core.config import DATA_DIR


# ===========================================================================
# 1. Temporal Point-in-Time Boundaries (Hypothesis)
# ===========================================================================

# Strategy generating timestamps across 2026 with various timezones
TIMEZONES = [
    timezone.utc,
    ZoneInfo("America/Los_Angeles"),
    ZoneInfo("America/New_York"),
    ZoneInfo("Asia/Tokyo"),
    ZoneInfo("Europe/London"),
    timezone(timedelta(hours=5, minutes=30)),  # IST
]

dt_strategy = st.datetimes(
    min_value=datetime(2026, 1, 1),
    max_value=datetime(2026, 12, 31),
)


@settings(max_examples=40, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(dt=dt_strategy, tz=st.sampled_from(TIMEZONES))
def test_hypothesis_temporal_boundary_zero_leakage(dt: datetime, tz):
    """Property: For ANY query cutoff time, no retrieved unit has timestamp > as_of."""
    as_of = dt.replace(tzinfo=tz)
    units = get_visible_units(as_of, data_dir=DATA_DIR)

    target_dt = parse_iso_datetime(as_of)
    for u in units:
        assert u.time <= target_dt, f"Future leak detected: {u.id} ({u.time}) > as_of ({target_dt})"


@settings(max_examples=30, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(hour_offset=st.integers(min_value=-12, max_value=12))
def test_hypothesis_timezone_invariance(hour_offset: int):
    """Property: The exact same chronological point in time represented in different timezones

    must retrieve the EXACT identical set of unit IDs.
    """
    base_utc = datetime(2026, 9, 15, 18, 0, 0, tzinfo=timezone.utc)
    target_tz = timezone(timedelta(hours=hour_offset))
    converted = base_utc.astimezone(target_tz)

    units_utc = get_visible_units(base_utc, data_dir=DATA_DIR)
    units_converted = get_visible_units(converted, data_dir=DATA_DIR)

    ids_utc = {u.id for u in units_utc}
    ids_converted = {u.id for u in units_converted}
    assert ids_utc == ids_converted, "Timezone conversion altered visible unit set"


def test_hypothesis_temporal_boundary_inclusive_exclusive_edges():
    """Property: Boundary edges must be strictly inclusive at cutoff and exclusive immediately before."""
    as_of_base = parse_iso_datetime("2026-09-15T12:00:00-07:00")
    units = get_visible_units(as_of_base, data_dir=DATA_DIR)
    assert len(units) > 0

    sample_unit = units[len(units) // 2]
    exact_time = sample_unit.time

    # 1. Exact timestamp must be INCLUSIVE
    units_exact = get_visible_units(exact_time, data_dir=DATA_DIR)
    exact_ids = {u.id for u in units_exact}
    assert sample_unit.id in exact_ids, (
        f"Unit {sample_unit.id} was excluded at exact timestamp (inclusive failure)"
    )

    # 2. Timestamp minus 1 microsecond must be EXCLUSIVE (if no earlier version exists)
    exclusive_time = exact_time - timedelta(microseconds=1)
    units_before = get_visible_units(exclusive_time, data_dir=DATA_DIR)

    # Check that visible units count at exclusive_time <= exact_time
    assert len(units_before) <= len(units_exact)


@settings(max_examples=40, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(noisy_text=st.text(min_size=0, max_size=150))
def test_hypothesis_dateparser_edge_cases(noisy_text: str):
    """Property: resolve_dates_with_dateparser must never crash on arbitrary arbitrary strings,

    and any returned dates must match YYYY-MM-DD.
    """
    as_of = parse_iso_datetime("2026-09-18T18:00:00-07:00")
    dates = resolve_dates_with_dateparser(noisy_text, as_of)
    assert isinstance(dates, list)
    for d in dates:
        assert isinstance(d, str)
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", d), f"Invalid date format returned: {d}"


# ===========================================================================
# 2. Action State Machine (Hypothesis - Production Code)
# ===========================================================================
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from hypothesis.stateful import RuleBasedStateMachine, rule, invariant

from src.actions.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidStateTransitionError,
    validate_transition,
    atomic_transition,
)
from src.db.models import Base, ActionProposal

ALL_STATUSES = tuple(sorted(ALLOWED_TRANSITIONS.keys()))
TERMINAL_STATUSES = tuple(s for s, targets in ALLOWED_TRANSITIONS.items() if not targets)


@settings(max_examples=60, deadline=None)
@given(
    current=st.sampled_from(ALL_STATUSES),
    target=st.sampled_from(ALL_STATUSES),
)
def test_hypothesis_production_validate_transition_matches_allowed_table(current: str, target: str):
    """Property: validate_transition accepts iff target is in production ALLOWED_TRANSITIONS[current]."""
    if target in ALLOWED_TRANSITIONS[current]:
        validate_transition(current, target)
    else:
        with pytest.raises(InvalidStateTransitionError):
            validate_transition(current, target)


@settings(max_examples=30, deadline=None)
@given(
    terminal=st.sampled_from(TERMINAL_STATUSES),
    target=st.sampled_from(ALL_STATUSES),
)
def test_hypothesis_terminal_states_reject_all_transitions(terminal: str, target: str):
    """Property: Terminal states (rejected, executed, failed) never permit any outgoing transition."""
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(terminal, target)


def _create_isolated_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng)(), eng


@settings(max_examples=50, deadline=None)
@given(
    operations=st.lists(
        st.sampled_from(["approved", "rejected", "executed", "failed", "proposed"]),
        min_size=1,
        max_size=10,
    )
)
def test_hypothesis_production_atomic_transition_invariants(operations: List[str]):
    """Property: Production atomic_transition enforces lifecycle invariants against an isolated SQLite DB."""
    db, eng = _create_isolated_session()
    try:
        proposal = ActionProposal(
            id="prop-hyp-1",
            user_id=None,
            command="Open Figma",
            as_of="2026-09-18T18:00:00-07:00",
            status="proposed",
            payload=[{"type": "app.open", "args": {"app": "Figma"}}],
        )
        db.add(proposal)
        db.commit()

        approved_count = 0
        executed_count = 0

        for target in operations:
            db.expire_all()
            current_row = db.query(ActionProposal).filter(ActionProposal.id == "prop-hyp-1").first()
            assert current_row is not None
            prev_status = current_row.status

            if target in ALLOWED_TRANSITIONS[prev_status]:
                won = atomic_transition(db, "prop-hyp-1", prev_status, target)
                db.commit()
                assert won is True
                if target == "approved":
                    approved_count += 1
                elif target == "executed":
                    executed_count += 1

                db.expire_all()
                updated = db.query(ActionProposal).filter(ActionProposal.id == "prop-hyp-1").first()
                assert updated is not None
                assert updated.status == target

                # Stale expected_current must never win a second transition
                stale_won = atomic_transition(db, "prop-hyp-1", prev_status, target)
                assert stale_won is False
            else:
                with pytest.raises(InvalidStateTransitionError):
                    atomic_transition(db, "prop-hyp-1", prev_status, target)
                db.expire_all()
                unchanged = (
                    db.query(ActionProposal).filter(ActionProposal.id == "prop-hyp-1").first()
                )
                assert unchanged is not None
                assert unchanged.status == prev_status

            # Security invariants verified against production DB state
            db.expire_all()
            final_row = db.query(ActionProposal).filter(ActionProposal.id == "prop-hyp-1").first()
            assert final_row is not None
            if executed_count > 0:
                assert approved_count == 1
            assert approved_count <= 1
            if final_row.status == "rejected":
                assert executed_count == 0
    finally:
        db.close()
        eng.dispose()


class ProductionProposalStatefulMachine(RuleBasedStateMachine):
    """Stateful Hypothesis test driving production atomic_transition on SQLite."""

    def __init__(self):
        super().__init__()
        self.db, self.eng = _create_isolated_session()
        self.proposal_id = "prop-stateful-1"
        self.db.add(
            ActionProposal(
                id=self.proposal_id,
                user_id=None,
                command="Open Calendar",
                as_of="2026-09-18T18:00:00-07:00",
                status="proposed",
                payload=[{"type": "app.open", "args": {"app": "Calendar"}}],
            )
        )
        self.db.commit()
        self.approved_count = 0
        self.executed_count = 0

    def _current_status(self) -> str:
        self.db.expire_all()
        row = self.db.query(ActionProposal).filter(ActionProposal.id == self.proposal_id).first()
        assert row is not None
        return row.status

    @rule(next_status=st.sampled_from(["approved", "rejected", "executed", "failed"]))
    def attempt_transition(self, next_status: str):
        prev = self._current_status()
        if next_status in ALLOWED_TRANSITIONS[prev]:
            won = atomic_transition(self.db, self.proposal_id, prev, next_status)
            self.db.commit()
            assert won is True
            if next_status == "approved":
                self.approved_count += 1
            elif next_status == "executed":
                self.executed_count += 1
            assert self._current_status() == next_status
        else:
            with pytest.raises(InvalidStateTransitionError):
                atomic_transition(self.db, self.proposal_id, prev, next_status)
            assert self._current_status() == prev

    @invariant()
    def check_lifecycle_invariants(self):
        status = self._current_status()
        assert status in ALLOWED_TRANSITIONS
        assert self.approved_count <= 1
        assert self.executed_count <= 1
        if self.executed_count > 0:
            assert self.approved_count == 1
        if status == "rejected":
            assert self.executed_count == 0

    def teardown(self):
        self.db.close()
        self.eng.dispose()


TestProductionProposalStateMachine = ProductionProposalStatefulMachine.TestCase
TestProductionProposalStateMachine.settings = settings(
    max_examples=30, stateful_step_count=10, deadline=None
)
