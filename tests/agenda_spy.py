"""Test double for `secretaria_provisioning.set_professional_active`, installed for EVERY test.

Revoking, giving back or removing a doctor's access now first asks secretarIA to hide (or show)
the doctor's agenda record, and the mesh is unconfigured in tests: without this spy every test
that revokes a doctor with a `professional_id` would get `502 secretaria_unavailable`.

A test that wants a particular answer sets `spy.result` (every call) or fills `spy.queue` (one
answer per call, consumed first); one that inspects what was asked reads `spy.calls`. With
neither, the spy behaves like a secretarIA that always moves the record: switching OFF answers
"it was active and now is not", switching ON the opposite.
"""

from uuid import UUID

from brain_api.services.secretaria_provisioning import ACTIVE_OK, ProfessionalActiveResult


class AgendaSpy:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.result: ProfessionalActiveResult | None = None
        self.queue: list[ProfessionalActiveResult] = []

    async def __call__(
        self,
        tenant_id: UUID,
        professional_id: UUID,
        *,
        active: bool,
        only_if_unconfigured_invitee: bool = False,
    ) -> ProfessionalActiveResult:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "professional_id": professional_id,
                "active": active,
                "only_if_unconfigured_invitee": only_if_unconfigured_invitee,
            }
        )
        if self.queue:
            return self.queue.pop(0)
        if self.result is not None:
            return self.result
        return ProfessionalActiveResult(
            ACTIVE_OK, was_active=not active, is_active=active, changed=True
        )
