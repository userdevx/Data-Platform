"""Internal compare-and-set activation for verified native enrollment."""

from __future__ import annotations

from engine.accounts.models import (
    AccountRole,
    AccountStatus,
    UserAccount,
)
from engine.accounts.repository import (
    ACCOUNT_SOURCE_CATEGORY,
    ACCOUNT_PROFILE_TYPE,
    AccountRepository,
)
from engine.accounts.service import AccountService
from engine.models import DataRecord


class ActivationRejectedError(RuntimeError):
    """The account cannot safely be activated."""


class _TransactionView:
    """Expose the existing transaction snapshot to the Account Engine."""

    def __init__(self, records):
        self._records = records

    def get_all_records(self):
        return self._records

    def write(
        self,
        *,
        source,
        category,
        data_type,
        value,
        unit,
    ):
        identifier = max(
            (
                record["id"]
                for record in self._records
                if type(record.get("id")) is int
            ),
            default=0,
        ) + 1

        record = DataRecord.create(
            id=identifier,
            source=source,
            category=category,
            data_type=data_type,
            value=value,
            unit=unit,
        ).to_dict()

        self._records.append(record)

        return record


def _validate_profiles(records):
    seen = {}

    for record in records:
        if (
            record.get("category") != ACCOUNT_SOURCE_CATEGORY
            or record.get("data_type") != ACCOUNT_PROFILE_TYPE
        ):
            continue

        try:
            value = record["value"]

            account = UserAccount.from_engine_value(
                value
            )

            if (
                account.to_engine_value() != value
                or record["source"] != account.user_id
                or record["unit"] != "record"
            ):
                raise ValueError("Noncanonical account")

            identity = (
                account.user_id,
                account.updated_at,
            )

            if (
                identity in seen
                and seen[identity] != value
            ):
                raise ValueError("Conflicting account versions")

            seen[identity] = value

        except (
            KeyError,
            TypeError,
            ValueError,
        ):
            raise ActivationRejectedError(
                "Invalid account profile history"
            ) from None


def _activate_pending(
    backend,
    expected: UserAccount,
) -> UserAccount:
    """Internal activation called only after verified enrollment."""

    def transaction(records):
        _validate_profiles(records)

        view = _TransactionView(records)

        accounts = AccountService(
            repository=AccountRepository(
                writer=view,
                query_service=view,
            )
        )

        current = accounts.get_account(
            expected.user_id
        )

        if (
            current is None
            or current.status != AccountStatus.PENDING
            or current.role != AccountRole.USER
            or current.to_engine_value()
            != expected.to_engine_value()
            or accounts.get_matrix_identity(
                expected.user_id
            ) is not None
        ):
            raise ActivationRejectedError(
                "Account changed before activation"
            )

        activated = accounts.set_status(
            current.user_id,
            AccountStatus.ACTIVE,
        )

        persisted = accounts.get_account(
            current.user_id
        )

        if (
            activated.updated_at <= current.updated_at
            or persisted is None
            or persisted.to_engine_value()
            != activated.to_engine_value()
        ):
            raise ActivationRejectedError(
                "Account activation could not be confirmed"
            )

        return activated

    return backend.transact_records(transaction)
