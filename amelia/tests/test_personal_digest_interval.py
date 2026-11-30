from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from test_personal_telegram import OWNER, FakeLLM, FakeTransport, make_config

from amelia.clients.personal.digest import DIGEST_KIND
from amelia.clients.personal.suite import PersonalSuite
from amelia.core.kernel import Kernel


async def test_suite_restart_updates_digest_interval_in_place(tmp_path):
    run_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    kernel = Kernel(make_config(tmp_path, scheduler_enabled=False, tg_digest_interval=1800))
    kernel.llm = kernel.memory.llm = FakeLLM()
    await kernel.start()
    try:
        digest_id = await kernel.scheduler.schedule(
            "дайджест Telegram", run_at, kind=DIGEST_KIND, every=3600, user_id=OWNER,
        )
        other_id = await kernel.scheduler.schedule(
            "напомни", run_at, kind="remind", every=7200, user_id=OWNER,
        )
        for _ in range(2):
            suite = PersonalSuite(kernel, AsyncMock(), transport=FakeTransport())
            try:
                await suite.start()
            finally:
                await suite.stop()

        jobs = {job.id: job for job in await kernel.scheduler.pending(OWNER, include_internal=True)}
        assert set(jobs) == {digest_id, other_id}
        assert jobs[digest_id].every == 1800
        now = datetime.now(timezone.utc)
        assert now < jobs[digest_id].when <= now + timedelta(seconds=1800)
        assert (jobs[other_id].every, jobs[other_id].when) == (7200, run_at)
    finally:
        await kernel.stop()
