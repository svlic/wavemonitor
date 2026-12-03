from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import update
from sqlmodel import Session, select

from wavemonitor_backend.models import (
    DECIMAL_PLACES,
    AlertEvent,
    AlertKind,
    Instrument,
    LastRuleState,
    SourceMapping,
)
from wavemonitor_backend.rules import RuleEvaluation, RuleState, percentage_point_bucket
from wavemonitor_backend.support_resistance import nearest_pair, unbreached_supports


def evaluate_and_persist_rules(
    *,
    session: Session,
    instrument: Instrument,
    source_mapping: SourceMapping,
    price: Decimal,
    observed_at: datetime,
) -> RuleEvaluation:
    from wavemonitor_backend.rules import evaluate_rules

    instrument_id = require_id(instrument.id)
    source_mapping_id = require_id(source_mapping.id)
    evaluation_cycle_started_at = instrument.rule_cycle_started_at
    cycle_started_at = utc_timestamp(evaluation_cycle_started_at)
    observed_stamp = utc_timestamp(observed_at)
    if (
        observed_stamp is not None
        and cycle_started_at is not None
        and observed_stamp < cycle_started_at
    ):
        return RuleEvaluation(alerts=(), next_state=RuleState(), invalid_state=None)

    persisted_state = load_or_create_state(
        session=session,
        instrument_id=instrument_id,
        source_mapping_id=source_mapping_id,
    )
    state_updated_at = utc_timestamp(persisted_state.updated_at)
    stored_state = rule_state_from_persisted(persisted_state)
    state_is_current = (
        cycle_started_at is None
        or (state_updated_at is not None and state_updated_at >= cycle_started_at)
    )
    previous_state = stored_state if state_is_current else RuleState()
    if previous_state.risk_reward_last_alert_at is None:
        prior_risk_reward_at = session.exec(
            select(AlertEvent.triggered_at)
            .where(
                AlertEvent.instrument_id == instrument_id,
                AlertEvent.source_mapping_id == source_mapping_id,
                AlertEvent.alert_kind == AlertKind.RISK_REWARD,
                AlertEvent.rule_cycle_started_at == evaluation_cycle_started_at,
            )
            .order_by(AlertEvent.triggered_at)
            .limit(1)
        ).first()
        if prior_risk_reward_at is not None:
            # Older versions cleared this stamp on exit; recover it from durable history.
            previous_state = replace(
                previous_state,
                risk_reward_last_alert_at=utc_timestamp(prior_risk_reward_at),
            )
    breached_supports = session.exec(
        select(AlertEvent.support).where(
            AlertEvent.instrument_id == instrument_id,
            AlertEvent.source_mapping_id == source_mapping_id,
            AlertEvent.alert_kind == AlertKind.SUPPORT_BREACH,
            AlertEvent.rule_cycle_started_at == evaluation_cycle_started_at,
        )
    ).all()
    eligible_supports = unbreached_supports(instrument.supports, breached_supports)
    support, resistance = nearest_pair(eligible_supports, instrument.resistances, price)
    previous_price = previous_state.last_price
    crossed_supports = tuple(
        level
        for level in eligible_supports
        if price < level and (previous_price is None or previous_price >= level)
    )
    if crossed_supports:
        support = min(crossed_supports)
    elif previous_state.support_breach_last_alert_at is None and any(
        price < level for level in eligible_supports
    ):
        # Recover legacy state that moved below a level without recording the crossing.
        support = min(level for level in eligible_supports if price < level)
    crossed_resistances = tuple(
        level
        for level in instrument.resistances
        if price > level and (previous_price is None or previous_price <= level)
    )
    if (
        not crossed_resistances
        and previous_state.breakout_last_alert_at is None
        and any(price > level for level in instrument.resistances)
    ):
        # Recover legacy state that moved above a level without recording the crossing.
        prior_breakout_id = session.exec(
            select(AlertEvent.id).where(
                AlertEvent.instrument_id == instrument_id,
                AlertEvent.source_mapping_id == source_mapping_id,
                AlertEvent.alert_kind == AlertKind.RESISTANCE_BREAKOUT,
                AlertEvent.rule_cycle_started_at == evaluation_cycle_started_at,
            ).limit(1)
        ).first()
        if prior_breakout_id is None:
            crossed_resistances = tuple(level for level in instrument.resistances if price > level)
    resistance = max(crossed_resistances, default=resistance)
    evaluation = evaluate_rules(
        price=price,
        support=support,
        resistance=resistance,
        near_support_threshold=instrument.near_support_threshold,
        risk_reward_threshold=instrument.risk_reward_threshold,
        previous_state=previous_state,
        observed_at=observed_at,
    )
    # The latest observation time belongs to LatestPriceStore, not the rule state.
    # Do not skip initial state, legacy recovery, or the first write of a new cycle.
    if (
        not evaluation.alerts
        and persisted_state.id is not None
        and state_is_current
        and evaluation.next_state == stored_state
        and persisted_state.last_invalid_state
        == (evaluation.invalid_state.value if evaluation.invalid_state is not None else None)
    ):
        return evaluation
    events = persist_rule_evaluation(
        session=session,
        instrument_id=instrument_id,
        source_mapping_id=source_mapping_id,
        rule_cycle_started_at=evaluation_cycle_started_at,
        evaluation=evaluation,
        observed_at=observed_at,
        state=persisted_state,
    )
    claimed_kinds = {event.alert_kind for event in events}
    return replace(
        evaluation,
        alerts=tuple(alert for alert in evaluation.alerts if alert.kind in claimed_kinds),
    )


def persist_rule_evaluation(
    *,
    session: Session,
    instrument_id: int,
    source_mapping_id: int,
    evaluation: RuleEvaluation,
    observed_at: datetime,
    rule_cycle_started_at: datetime | None = None,
    state: LastRuleState | None = None,
) -> list[AlertEvent]:
    if rule_cycle_started_at is None:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            raise MissingPersistedIdError
        rule_cycle_started_at = instrument.rule_cycle_started_at
    else:
        cycle_claim = session.execute(
            update(Instrument)
            .where(
                Instrument.id == instrument_id,
                Instrument.rule_cycle_started_at == rule_cycle_started_at,
            )
            .values(rule_cycle_started_at=Instrument.rule_cycle_started_at)
            .execution_options(synchronize_session=False)
        )
        if cycle_claim.rowcount != 1:
            session.rollback()
            return []
    # Claim against durable history, not transient edge state, including pre-upgrade events.
    prior_events: dict[AlertKind, list[tuple[Decimal, Decimal, Decimal]]] = {}
    if evaluation.alerts:
        for kind, price, support, resistance in session.exec(
            select(
                AlertEvent.alert_kind, AlertEvent.price, AlertEvent.support, AlertEvent.resistance
            ).where(
                AlertEvent.instrument_id == instrument_id,
                AlertEvent.source_mapping_id == source_mapping_id,
                AlertEvent.rule_cycle_started_at == rule_cycle_started_at,
                AlertEvent.alert_kind.in_({alert.kind for alert in evaluation.alerts}),
            )
        ):
            prior_events.setdefault(kind, []).append((price, support, resistance))
    events: list[AlertEvent] = []
    for alert in evaluation.alerts:
        same_kind = prior_events.get(alert.kind, [])
        if alert.kind == AlertKind.NEAR_SUPPORT:
            # Compare at stored precision so price rounding cannot re-open the same band.
            stored_price = alert.price.quantize(Decimal(1).scaleb(-DECIMAL_PLACES))
            bucket = percentage_point_bucket((stored_price - alert.support) / stored_price)
            duplicate = any(
                support == alert.support
                and percentage_point_bucket((price - support) / price) == bucket
                for price, support, _ in same_kind
            )
        elif alert.kind == AlertKind.RESISTANCE_BREAKOUT:
            duplicate = any(resistance == alert.resistance for _, _, resistance in same_kind)
        elif alert.kind == AlertKind.SUPPORT_BREACH:
            duplicate = any(support == alert.support for _, support, _ in same_kind)
        else:
            # Risk/reward remains one-shot across all level pairs in the cycle.
            duplicate = bool(same_kind)
        if duplicate:
            continue
        event = AlertEvent(
            instrument_id=instrument_id,
            source_mapping_id=source_mapping_id,
            alert_kind=alert.kind,
            price=alert.price,
            support=alert.support,
            resistance=alert.resistance,
            threshold=alert.threshold,
            message=alert.message,
            triggered_at=alert.triggered_at,
            rule_cycle_started_at=rule_cycle_started_at,
        )
        session.add(event)
        session.flush()
        events.append(event)
    if state is None:
        state = load_or_create_state(
            session=session, instrument_id=instrument_id, source_mapping_id=source_mapping_id
        )
    state.last_price = evaluation.next_state.last_price
    state.near_support_active = evaluation.next_state.near_support_active
    state.near_support_alert_bucket = evaluation.next_state.near_support_alert_bucket
    state.risk_reward_active = evaluation.next_state.risk_reward_active
    state.above_resistance_active = evaluation.next_state.above_resistance_active
    state.support_breach_active = evaluation.next_state.support_breach_active
    state.near_support_last_alert_at = evaluation.next_state.near_support_last_alert_at
    state.risk_reward_last_alert_at = evaluation.next_state.risk_reward_last_alert_at
    state.breakout_last_alert_at = evaluation.next_state.breakout_last_alert_at
    state.support_breach_last_alert_at = evaluation.next_state.support_breach_last_alert_at
    state.last_invalid_state = (
        None if evaluation.invalid_state is None else evaluation.invalid_state.value
    )
    observed_stamp = (
        observed_at if observed_at.tzinfo is not None else observed_at.replace(tzinfo=UTC)
    )
    state.updated_at = max(
        (alert.triggered_at for alert in evaluation.alerts),
        default=observed_stamp,
    )
    session.add(state)
    session.commit()
    for event in events:
        session.refresh(event)
    return events


def rule_state_from_persisted(state: LastRuleState) -> RuleState:
    return RuleState(
        last_price=state.last_price,
        near_support_active=state.near_support_active,
        near_support_alert_bucket=state.near_support_alert_bucket,
        risk_reward_active=state.risk_reward_active,
        above_resistance_active=state.above_resistance_active,
        support_breach_active=state.support_breach_active,
        near_support_last_alert_at=utc_timestamp(state.near_support_last_alert_at),
        risk_reward_last_alert_at=utc_timestamp(state.risk_reward_last_alert_at),
        breakout_last_alert_at=utc_timestamp(state.breakout_last_alert_at),
        support_breach_last_alert_at=utc_timestamp(state.support_breach_last_alert_at),
    )


def utc_timestamp(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def load_or_create_state(
    *, session: Session, instrument_id: int, source_mapping_id: int
) -> LastRuleState:
    statement = select(LastRuleState).where(
        LastRuleState.instrument_id == instrument_id,
        LastRuleState.source_mapping_id == source_mapping_id,
    )
    state = session.exec(statement).first()
    if state is not None:
        return state
    return LastRuleState(
        instrument_id=instrument_id,
        source_mapping_id=source_mapping_id,
        updated_at=datetime.min,
    )


def require_id(value: int | None) -> int:
    if value is None:
        raise MissingPersistedIdError
    return value


class MissingPersistedIdError(RuntimeError):
    def __str__(self) -> str:
        return "rule persistence requires saved instrument and source mapping rows"
