"""`python -m iconomy.ops.run_job <nome>` — run a worker job right now.

The crons are fine in production but a nuisance while testing: the decay
keeper only wakes at 03:00 UTC and the completion check every five minutes.
This enqueues the job immediately so a smoke test does not wait on a clock.

The job still runs inside the worker, with the worker's configuration — this
only puts it on the queue.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from arq import create_pool
from arq.connections import RedisSettings

from iconomy.config import get_settings

# Only the jobs it makes sense to trigger by hand. `heartbeat` is excluded:
# running it tells you nothing you cannot see in the logs.
JOBS = (
    "index_chain_events",
    "process_pending_intents",
    "check_course_completions",
    "decay_keeper",
)


async def _run(job: str) -> int:
    settings = get_settings()
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
    try:
        enqueued = await redis.enqueue_job(job)
    finally:
        await redis.aclose()

    if enqueued is None:
        print(f"{job} não foi enfileirado (já há uma execução pendente com o mesmo id).")
        return 1
    print(f"{job} enfileirado ({enqueued.job_id}).")
    print("Acompanhe a saída no terminal do worker.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m iconomy.ops.run_job")
    parser.add_argument("job", choices=JOBS, help="qual job do worker executar agora")
    sys.exit(asyncio.run(_run(parser.parse_args().job)))


if __name__ == "__main__":
    main()
