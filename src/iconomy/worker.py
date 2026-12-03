from typing import Any, ClassVar

from arq import cron
from arq.connections import RedisSettings

from iconomy.circulation.decay import DecayKeeper
from iconomy.config import Settings, get_settings
from iconomy.core.db import Database
from iconomy.core.logging import configure_logging, get_logger
from iconomy.core.preflight import check_startup_config
from iconomy.courses.completion import CompletionChecker
from iconomy.indexer.outbox import OutboxProcessor
from iconomy.indexer.reconcile import ReconciliationProcessor
from iconomy.indexer.service import ChainIndexer
from iconomy.ops.alerts import Alerter
from iconomy.ops.gas_watch import SignerBalanceWatch
from iconomy.peacecoin import PeaceCoinAdapter, SignerService, build_adapter, build_signer

logger = get_logger("worker")


async def heartbeat(ctx: dict[str, Any]) -> str:
    healthy = await ctx["database"].ping()
    logger.info("heartbeat", database=healthy)
    return "ok"


async def index_chain_events(ctx: dict[str, Any]) -> None:
    indexer: ChainIndexer | None = ctx.get("indexer")
    if indexer is None:
        return
    await indexer.tick()


async def process_pending_intents(ctx: dict[str, Any]) -> int:
    outbox: OutboxProcessor | None = ctx.get("outbox")
    if outbox is None:
        return 0
    return await outbox.tick()


async def decay_keeper(ctx: dict[str, Any]) -> int:
    keeper: DecayKeeper | None = ctx.get("decay_keeper")
    if keeper is None:
        return 0
    return await keeper.tick()


async def check_course_completions(ctx: dict[str, Any]) -> int:
    checker: CompletionChecker | None = ctx.get("completion_checker")
    if checker is None:
        return 0
    return await checker.check_all()


async def reconcile_submitted_intents(ctx: dict[str, Any]) -> int:
    reconciler: ReconciliationProcessor | None = ctx.get("reconciler")
    if reconciler is None:
        return 0
    return await reconciler.tick()


async def check_signer_balances(ctx: dict[str, Any]) -> int:
    watch: SignerBalanceWatch | None = ctx.get("gas_watch")
    if watch is None:
        return 0
    return await watch.tick()


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, pretty=settings.is_local)
    # Fail fast before wiring anything: a broken config in staging/production
    # must stop here, not surface as lost wallets later.
    check_startup_config(settings)
    ctx["settings"] = settings
    ctx["database"] = Database(str(settings.database_url), echo=settings.database_echo)
    ctx["signer"] = build_signer(settings, ctx["database"])
    ctx["peacecoin"] = _build_peacecoin(settings, ctx["signer"])
    ctx["outbox"] = OutboxProcessor(ctx["database"], ctx["peacecoin"]) if ctx["peacecoin"] else None
    ctx["decay_keeper"] = (
        DecayKeeper(ctx["database"], ctx["peacecoin"]) if ctx["peacecoin"] else None
    )
    ctx["indexer"] = _build_indexer(settings, ctx["database"])
    ctx["completion_checker"] = CompletionChecker(ctx["database"])
    alerter = Alerter(
        settings.alert_webhook_url.get_secret_value() if settings.alert_webhook_url else None
    )
    ctx["reconciler"] = (
        ReconciliationProcessor(ctx["database"], ctx["peacecoin"], alerter)
        if ctx["peacecoin"]
        else None
    )
    ctx["gas_watch"] = (
        SignerBalanceWatch(settings, alerter) if settings.peacecoin_adapter == "chain" else None
    )
    logger.info(
        "worker_startup",
        indexer_enabled=ctx["indexer"] is not None,
        outbox_enabled=ctx["outbox"] is not None,
        reconciler_enabled=ctx["reconciler"] is not None,
        alerts_enabled=alerter.enabled,
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["database"].dispose()
    logger.info("worker_shutdown")


def _build_peacecoin(settings: Settings, signer: SignerService) -> PeaceCoinAdapter | None:
    """Only wire the adapter if the chain config is complete. The outbox and
    decay keeper opt out when it is missing — their cron becomes a no-op."""
    if settings.peacecoin_adapter != "chain":
        # Fake adapter cannot submit to a real chain; outbox needs chain here.
        # (Fase B dev runs call the fake adapter directly from HTTP tests.)
        return None
    if settings.peacecoin_rpc_url is None or settings.peacecoin_token_address is None:
        logger.warning("outbox_disabled_missing_chain_config")
        return None
    return build_adapter(settings, signer)


def _build_indexer(settings: Settings, database: Database) -> ChainIndexer | None:
    if settings.peacecoin_adapter != "chain":
        return None
    if settings.peacecoin_rpc_url is None:
        logger.warning("indexer_disabled_missing_rpc_url")
        return None
    if settings.peacecoin_token_address is None:
        logger.warning("indexer_disabled_missing_token_address")
        return None
    return ChainIndexer(
        database,
        rpc_url=str(settings.peacecoin_rpc_url),
        token_address=settings.peacecoin_token_address,
        sbt_registry_address=settings.peacecoin_sbt_registry_address,
    )


class WorkerSettings:
    functions: ClassVar[list[Any]] = [
        heartbeat,
        index_chain_events,
        process_pending_intents,
        decay_keeper,
        check_course_completions,
        reconcile_submitted_intents,
        check_signer_balances,
    ]
    cron_jobs: ClassVar[list[Any]] = [
        cron(heartbeat, minute=0, run_at_startup=False),
        # Indexer every 15 seconds (RF-08 budget: ≤30s).
        cron(index_chain_events, second={0, 15, 30, 45}, run_at_startup=False),
        # Outbox every 20 seconds (10, 30, 50 interleave with the indexer).
        cron(process_pending_intents, second={10, 30, 50}, run_at_startup=False),
        # Decay daily at 03:00 UTC (RN-01).
        cron(decay_keeper, hour=3, minute=0, run_at_startup=False),
        # Completion check every 5 minutes (RF-05).
        cron(
            check_course_completions,
            minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
            run_at_startup=False,
        ),
        # Reconcile submitted intents every 2 minutes (D5 — Bloco 4.1).
        cron(
            reconcile_submitted_intents,
            minute={
                0,
                2,
                4,
                6,
                8,
                10,
                12,
                14,
                16,
                18,
                20,
                22,
                24,
                26,
                28,
                30,
                32,
                34,
                36,
                38,
                40,
                42,
                44,
                46,
                48,
                50,
                52,
                54,
                56,
                58,
            },
            run_at_startup=False,
        ),
        # Relayer gas alarm every 15 minutes (Bloco 4.3).
        cron(check_signer_balances, minute={0, 15, 30, 45}, run_at_startup=False),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(str(get_settings().redis_url))
