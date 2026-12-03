"""Operational alerts over a webhook (Bloco 4.1, 4.3).

A single POST of a short text message, shaped to work with Discord, Slack and
Teams incoming webhooks alike — all three accept `{"content": "..."}` or
`{"text": "..."}`, so we send both keys and let each ignore the one it does
not know.

An alert must never take down the thing raising it: a failed POST is logged
and swallowed. If no webhook is configured, alerting is a no-op, so callers
need no branch of their own.
"""

from __future__ import annotations

import httpx

from iconomy.core.logging import get_logger

logger = get_logger(__name__)

_TIMEOUT_SECONDS = 5.0


class Alerter:
    def __init__(self, webhook_url: str | None) -> None:
        self._webhook_url = webhook_url

    @property
    def enabled(self) -> bool:
        return bool(self._webhook_url)

    async def send(self, message: str) -> None:
        if not self._webhook_url:
            logger.info("alert_not_sent_no_webhook", message=message)
            return
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    self._webhook_url, json={"content": message, "text": message}
                )
                response.raise_for_status()
        except Exception as exc:
            # The alert channel being down must not break the job that is
            # trying to warn about something else.
            logger.warning("alert_delivery_failed", error=str(exc), message=message)
