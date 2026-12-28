"""One slash-command sync per bot start.

interactions.py starts a full sync for every extension loaded after the bot is
connected. The core bot loads about 20, so each restart sent its whole command
list 20 times at once. Discord allows 2 a minute; the rest ran out of retries
and died on the library's empty reply ("'NoneType' object is not iterable").
The client is built with ``sync_ext=False`` and calls this after the last load.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("interactions")


async def sync_commands_once(bot) -> bool:
    """Sync all registered commands. Never raises: a failed sync leaves the
    commands Discord already has, and the next restart tries again."""
    try:
        await bot.synchronise_interactions()
    except Exception:
        logger.exception("Command sync failed; Discord keeps its current commands")
        return False
    logger.info("Command sync finished")
    return True
