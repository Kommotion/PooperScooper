import asyncio
import logging

import wavelink

from cogs.utils.lavalink_server import LavalinkSettings, load_lavalink_settings

log = logging.getLogger(__name__)


def lavalink_is_ready() -> bool:
    """True when at least one Wavelink node is actually connected."""
    nodes = getattr(wavelink.Pool, "nodes", None) or {}
    for node in nodes.values():
        if getattr(node, "status", None) == wavelink.NodeStatus.CONNECTED:
            return True
    return False


async def _eject_pool_nodes() -> None:
    nodes = list((getattr(wavelink.Pool, "nodes", None) or {}).values())
    for node in nodes:
        close = getattr(node, "close", None)
        if not callable(close):
            continue
        try:
            await close(eject=True)
        except Exception:
            log.debug("Failed to eject Wavelink node", exc_info=True)
    try:
        await wavelink.Pool.close()
    except Exception:
        log.debug("Failed to close Wavelink pool", exc_info=True)
    leftover = getattr(wavelink.Pool, "nodes", None)
    if isinstance(leftover, dict):
        leftover.clear()


async def connect_lavalink(bot, credentials: dict) -> None:
    settings = load_lavalink_settings(credentials)
    if not settings.enabled:
        log.info("Lavalink is disabled in config; skipping Wavelink connection.")
        return

    if lavalink_is_ready():
        log.debug("Wavelink already connected; skipping.")
        return

    if wavelink.Pool.nodes:
        log.info("Wavelink has stale nodes; ejecting before reconnect.")
        await _eject_pool_nodes()

    uri = f"http://{settings.host}:{settings.port}"
    nodes = [wavelink.Node(uri=uri, password=settings.password)]
    await wavelink.Pool.connect(nodes=nodes, client=bot, cache_capacity=100)
    log.info("Connected to Lavalink at %s", uri)


async def connect_lavalink_with_retry(bot, credentials: dict) -> bool:
    """Try to connect Wavelink until Lavalink is up or the configured timeout elapses."""
    settings = load_lavalink_settings(credentials)
    if not settings.enabled:
        return False

    timeout = settings.startup_timeout_seconds
    for attempt in range(1, timeout + 1):
        try:
            await connect_lavalink(bot, credentials)
            return True
        except Exception as e:
            if attempt == 1 or attempt % 10 == 0:
                log.info("Waiting for Lavalink (%s/%ss): %s", attempt, timeout, e)
            await asyncio.sleep(1)

    log.error("Gave up connecting to Lavalink after %ss", timeout)
    return False


async def reconnect_lavalink(bot, credentials: dict) -> None:
    """Disconnect and reconnect Wavelink (e.g. after Lavalink restart)."""
    await _eject_pool_nodes()
    await connect_lavalink(bot, credentials)


def get_connection_settings(credentials: dict) -> LavalinkSettings:
    return load_lavalink_settings(credentials)
