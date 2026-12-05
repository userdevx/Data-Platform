from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from engine.accounts.one_time_code import (
    CodePolicy,
    CodePurpose,
    IssuedCode,
    OneTimeCodeService,
    VerificationOutcome,
)

SECRET = b"k" * 32
START = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
EMAIL = CodePurpose.EMAIL_VERIFICATION
RESET = CodePurpose.PASSWORD_RESET


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, delta: timedelta) -> None:
        self.moment += delta


def make(clock: Clock | None = None, attempts: int = 5) -> tuple[OneTimeCodeService, Clock]:
    clock = clock or Clock(START)
    policy = CodePolicy(
        ttl=timedelta(minutes=10),
        resend_after=timedelta(seconds=60),
        digits=6,
        max_attempts=attempts,
    )
    return OneTimeCodeService(SECRET, policy, clock), clock


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def test_issue_returns_six_digits_and_stores_only_hmac():
    service, _ = make()
    code, record = service.issue("user_1", EMAIL)
    assert len(code) == 6 and code.isdigit()
    assert code not in record.to_engine_value().values()
    assert record.expires_at == START + timedelta(minutes=10)


def test_correct_code_verifies_once():
    service, _ = make()
    code, record = service.issue("user_1", EMAIL)
    outcome, record = service.verify(record, code, EMAIL)
    assert outcome is VerificationOutcome.VERIFIED
    assert record.used_at == START
    outcome, _ = service.verify(record, code, EMAIL)
    assert outcome is VerificationOutcome.USED


def test_code_valid_just_before_ten_minutes():
    service, clock = make()
    code, record = service.issue("user_1", EMAIL)
    clock.advance(timedelta(minutes=9, seconds=59))
    assert service.verify(record, code, EMAIL)[0] is VerificationOutcome.VERIFIED


def test_code_expires_at_ten_minutes_even_if_correct():
    service, clock = make()
    code, record = service.issue("user_1", EMAIL)
    clock.advance(timedelta(minutes=10))
    assert service.verify(record, code, EMAIL)[0] is VerificationOutcome.EXPIRED


def test_wrong_attempts_lock_the_code():
    service, _ = make(attempts=3)
    code, record = service.issue("user_1", EMAIL)
    outcome, record = service.verify(record, wrong(code), EMAIL)
    assert outcome is VerificationOutcome.INCORRECT and record.attempts == 1
    outcome, record = service.verify(record, wrong(code), EMAIL)
    assert outcome is VerificationOutcome.INCORRECT
    outcome, record = service.verify(record, wrong(code), EMAIL)
    assert outcome is VerificationOutcome.LOCKED
    assert service.verify(record, code, EMAIL)[0] is VerificationOutcome.LOCKED


def test_purpose_mismatch_is_incorrect_and_counts():
    service, _ = make()
    code, record = service.issue("user_1", EMAIL)
    outcome, record = service.verify(record, code, RESET)
    assert outcome is VerificationOutcome.INCORRECT and record.attempts == 1


@pytest.mark.parametrize("candidate", ["12a456", "12345", "1234567", "", "١٢٣٤٥٦"])
def test_malformed_candidates_are_incorrect(candidate):
    service, _ = make()
    _, record = service.issue("user_1", EMAIL)
    assert service.verify(record, candidate, EMAIL)[0] is VerificationOutcome.INCORRECT


def test_record_bound_to_user():
    service, _ = make()
    code, record = service.issue("user_1", EMAIL)
    tampered = replace(record, user_id="user_2")
    assert service.verify(tampered, code, EMAIL)[0] is VerificationOutcome.INCORRECT


def test_revoked_code_is_rejected():
    service, _ = make()
    code, record = service.issue("user_1", EMAIL)
    record = service.revoke(record)
    assert service.verify(record, code, EMAIL)[0] is VerificationOutcome.REVOKED


def test_resend_waits_sixty_seconds():
    service, clock = make()
    _, record = service.issue("user_1", EMAIL)
    clock.advance(timedelta(seconds=59))
    assert not service.can_resend(record)
    clock.advance(timedelta(seconds=1))
    assert service.can_resend(record)


def test_engine_value_round_trip():
    service, _ = make()
    code, record = service.issue("user_1", RESET)
    _, record = service.verify(record, wrong(code), RESET)
    assert IssuedCode.from_engine_value(record.to_engine_value()) == record


@pytest.mark.parametrize("mutate", [
    lambda v: v.pop("code_hmac"),
    lambda v: v.update(issued_at="2026-12-04T12:00:00"),
    lambda v: v.update(attempts=-1),
    lambda v: v.update(purpose="unknown"),
])
def test_invalid_engine_values_are_rejected(mutate):
    service, _ = make()
    _, record = service.issue("user_1", EMAIL)
    value = record.to_engine_value()
    mutate(value)
    with pytest.raises(ValueError):
        IssuedCode.from_engine_value(value)


def test_rejects_short_secret_and_bad_policy():
    policy = CodePolicy(timedelta(minutes=10), timedelta(seconds=60), 6, 5)
    with pytest.raises(ValueError):
        OneTimeCodeService(b"short", policy)
    for bad in (
        dict(ttl=timedelta(0)),
        dict(digits=5),
        dict(max_attempts=0),
        dict(resend_after=timedelta(seconds=-1)),
    ):
        with pytest.raises(ValueError):
            replace(policy, **bad)


def test_rejects_naive_clock_and_blank_user():
    service, _ = make(clock=Clock(datetime(2026, 12, 4, 12, 0)))
    with pytest.raises(ValueError):
        service.issue("user_1", EMAIL)
    service, _ = make()
    with pytest.raises(ValueError):
        service.issue("  ", EMAIL)
