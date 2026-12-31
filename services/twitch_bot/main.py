import asyncio
import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from django.core.cache import cache as django_cache
from django.db import close_old_connections
from django.db.utils import InterfaceError, OperationalError
from twitchio.exceptions import HTTPException

from twitchio import eventsub
from twitchio.ext import commands
from asgiref.sync import sync_to_async
from prometheus_client import start_http_server

from services.common_setup import setup_django
from services.twitch_bot.healthcheck import clear_heartbeat, mark_healthy


setup_django()

logger = logging.getLogger("twitch_bot")


def _flush_errors_and_exit(exit_code: int = 1) -> None:
    try:
        import sentry_sdk
        sentry_sdk.flush(timeout=5.0)
    except Exception:
        pass
    os._exit(exit_code)


# --- In-process telemetry counters (reset every stats interval) ---
_stats: dict[str, int] = {
    "messages_seen": 0,
    "commands_seen": 0,
    "events_registered": 0,
    "cooldowns": 0,
    "errors": 0,
}
_db_consecutive_failures = 0

# How long (seconds) with no incoming messages before the watchdog forces a reconnect.
_WATCHDOG_TIMEOUT_SECONDS = int(os.getenv("TWITCH_WATCHDOG_TIMEOUT", "300"))
# How often (seconds) to emit the periodic stats log line.
_STATS_INTERVAL_SECONDS = int(os.getenv("TWITCH_STATS_INTERVAL", "300"))
# How long (seconds) to wait for database operations before timing out.
_DB_OPERATION_TIMEOUT_SECONDS = int(os.getenv("TWITCH_DB_TIMEOUT", "10"))
# How many times to retry a DB operation after transient disconnect failures.
_DB_OPERATION_RETRIES = int(os.getenv("TWITCH_DB_RETRIES", "1"))
# Base backoff (seconds) before retrying transient DB disconnects.
_DB_RETRY_BACKOFF_SECONDS = float(
    os.getenv("TWITCH_DB_RETRY_BACKOFF_SECONDS", "0.5")
)
# Hard stop after this many consecutive DB call failures (0 disables fail-fast exit).
_DB_MAX_CONSECUTIVE_FAILURES = int(
    os.getenv("TWITCH_DB_MAX_CONSECUTIVE_FAILURES", "10")
)
# How many reconnect attempts the watchdog should try before forcing process restart.
_WATCHDOG_MAX_RECONNECT_ATTEMPTS = int(
    os.getenv("TWITCH_WATCHDOG_MAX_RECONNECT_ATTEMPTS", "3")
)
_METRICS_ENABLED = os.getenv("TWITCH_METRICS_ENABLED", "true").lower() == "true"
_METRICS_PORT = int(os.getenv("TWITCH_METRICS_PORT", "9090"))
_CHANNEL_RELOAD_INTERVAL_SECONDS = int(
    os.getenv("TWITCH_CHANNEL_RELOAD_SECONDS", "60")
)
_REPLY_GRANT_CACHE_SECONDS = int(os.getenv("TWITCH_REPLY_GRANT_CACHE_SECONDS", "30"))
# Negative results (no grant yet) are cached for a much shorter window so a
# newly-added broadcaster grant is recognized promptly without a restart.
_REPLY_GRANT_NEGATIVE_CACHE_SECONDS = int(
    os.getenv("TWITCH_REPLY_GRANT_NEGATIVE_CACHE_SECONDS", "5")
)
_TWITCH_APP_TOKEN_CACHE_TTL_SECONDS = int(
    os.getenv("TWITCH_APP_TOKEN_CACHE_TTL_SECONDS", "3000")
)
_TWITCH_CHANNEL_GAME_CACHE_TTL_SECONDS = int(
    os.getenv("TWITCH_CHANNEL_GAME_CACHE_TTL_SECONDS", "45")
)
# Crash counter: if the main loop crashes more than this many times within
# the cooldown window, escalate to os._exit(1) so the container process dies
# and Docker/K8s restarts it fresh instead of retrying a broken state forever.
_CRASH_COOLDOWN_SECONDS = int(
    os.getenv("TWITCH_CRASH_COOLDOWN_SECONDS", "60"),
)
_CRASH_LIMIT = int(os.getenv("TWITCH_CRASH_LIMIT", "5"))
# Timeout (seconds) for database calls in async threads to prevent hangs.
_DB_CALL_TIMEOUT_SECONDS = int(
    os.getenv("TWITCH_DB_CALL_TIMEOUT_SECONDS", "30"),
)
_crash_times: list[float] = []

# --- Outbound chat pacing ----------------------------------------------------
# Twitch rejects chat sends that exceed its per-account limit: the helix
# /chat/messages call answers HTTP 429 "sending messages too quickly", or the
# EventSub reply path raises MessageRejectedError (msg_rejected). Without
# pacing, one chat burst silently swallows real command replies, so sends are
# metered through a token bucket and retried when Twitch throttles us.
_SEND_RATE_PER_SEC = float(os.getenv("TWITCH_SEND_RATE_PER_SEC", "0.6"))
_SEND_BURST = int(os.getenv("TWITCH_SEND_BURST", "6"))
_SEND_MAX_WAIT_SECONDS = float(os.getenv("TWITCH_SEND_MAX_WAIT_SECONDS", "20"))
_SEND_RETRY_BACKOFF_SECONDS = float(
    os.getenv("TWITCH_SEND_RETRY_BACKOFF_SECONDS", "3")
)
_SEND_MAX_ATTEMPTS = int(os.getenv("TWITCH_SEND_MAX_ATTEMPTS", "3"))


class _SendRateLimiter:
    """Token-bucket pacer for outbound chat messages."""

    def __init__(self, rate_per_sec: float, burst: int) -> None:
        self._rate = max(float(rate_per_sec), 0.01)
        self._burst = max(int(burst), 1)
        self._tokens = float(self._burst)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    def reset(self) -> None:
        self._tokens = float(self._burst)
        self._updated = time.monotonic()

    def _refill(self, now: float) -> None:
        if now > self._updated:
            self._tokens = min(
                self._burst, self._tokens + (now - self._updated) * self._rate
            )
            self._updated = now

    async def acquire(self, max_wait: float) -> float:
        """Wait for a token. Raises asyncio.TimeoutError past *max_wait*."""
        waited = 0.0
        while True:
            async with self._lock:
                now = time.monotonic()
                self._refill(now)
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return waited
                wait_for = (1.0 - self._tokens) / self._rate
            if waited + wait_for > max_wait:
                raise asyncio.TimeoutError(
                    f"chat send pacing wait of {wait_for:.1f}s exceeds {max_wait:.1f}s"
                )
            await asyncio.sleep(wait_for)
            waited += wait_for


_send_rate_limiter = _SendRateLimiter(_SEND_RATE_PER_SEC, _SEND_BURST)


def _is_chat_rate_limited(exc: BaseException) -> bool:
    """True when *exc* means Twitch throttled the send (not a real failure)."""
    if type(exc).__name__ == "MessageRejectedError":
        return True
    if getattr(exc, "status", None) == 429:
        return True
    text = str(exc).lower()
    return (
        "too many requests" in text
        or "sending messages too quickly" in text
        or "msg_rejected" in text
    )

_twitch_app_token_cache: dict[str, str | float] = {
    "token": "",
    "expires_at": 0.0,
}
# Maps channel_login -> {"user_id": str}  (permanent: user_id never changes)
_twitch_channel_user_id_cache: dict[str, str] = {}
# Maps channel_login -> {"game_id": str, "game_name": str, "expires_at": float}
_twitch_channel_game_cache: dict[str, dict[str, str | float]] = {}

from simpwatch.models import Identity, SimpEvent, TwitchBotGrant, TwitchBroadcasterGrant  # noqa: E402

from simpwatch.command_parsing import (  # noqa: E402
    PRIDE_EMOTE_NAMES,
    is_happy_pride_easter_egg,
    parse_bot_ban_args,
    parse_bot_simp_args,
    parse_bot_mention_command,
    parse_twitch_ban_args,
    parse_twitch_bamder_reason,
    parse_twitch_criminal_reason,
    parse_twitch_reason,
    parse_twitch_target,
)
from simpwatch.metrics import (  # noqa: E402
    twitch_commands_total,
    twitch_cooldowns_total,
    twitch_errors_total,
    twitch_events_registered_total,
    twitch_irc_idle_seconds,
    twitch_messages_total,
    twitch_watchdog_reconnect_attempts,
)
from simpwatch.scoring import (  # noqa: E402
    IdentityInput,
    get_banthem_counts,
    get_bamder_counts,
    get_crime_count_for_person_in_game,
    get_death_count_for_person_in_game,
    get_leaderboard_entries,
    get_or_create_named_person,
    get_or_create_twitch_target,
    get_person_score_and_rank,
    get_score_and_rank_for_person,
    normalize_username,
    register_simp,
)
from simpwatch.twitch_channels import (  # noqa: E402
    get_monitored_channels,
    get_reply_channels,
)


def _run_db_operation(coro_func, *args, **kwargs):
    """Run one DB operation with connection hygiene for worker threads."""
    close_old_connections()
    try:
        return coro_func(*args, **kwargs)
    finally:
        close_old_connections()


async def _db_call(coro_func, *args, **kwargs):
    """Wrap a sync_to_async call with timeout and error handling."""
    global _db_consecutive_failures

    def _exit_if_db_unhealthy() -> None:
        if (
            _DB_MAX_CONSECUTIVE_FAILURES > 0
            and _db_consecutive_failures >= _DB_MAX_CONSECUTIVE_FAILURES
        ):
            logger.critical(
                "Database failures reached threshold (%d). "
                "Exiting process for container restart.",
                _DB_MAX_CONSECUTIVE_FAILURES,
            )
            clear_heartbeat()
            _flush_errors_and_exit()

    for attempt in range(_DB_OPERATION_RETRIES + 1):
        try:
            result = await asyncio.wait_for(
                sync_to_async(_run_db_operation)(coro_func, *args, **kwargs),
                timeout=_DB_OPERATION_TIMEOUT_SECONDS,
            )
            _db_consecutive_failures = 0
            return result
        except asyncio.TimeoutError:
            _db_consecutive_failures += 1
            _stats["errors"] += 1
            twitch_errors_total.labels("db_timeout").inc()
            logger.error(
                "Database operation timed out after %ds: %s",
                _DB_OPERATION_TIMEOUT_SECONDS,
                coro_func.__name__,
            )
            _exit_if_db_unhealthy()
            raise
        except (OperationalError, InterfaceError) as exc:
            if attempt < _DB_OPERATION_RETRIES:
                twitch_errors_total.labels("db_retry").inc()
                backoff_seconds = _DB_RETRY_BACKOFF_SECONDS * (2**attempt)
                logger.warning(
                    "Transient database error in %s; retrying (%d/%d) in %.2fs: %s",
                    coro_func.__name__,
                    attempt + 1,
                    _DB_OPERATION_RETRIES,
                    backoff_seconds,
                    exc,
                )
                if backoff_seconds > 0:
                    await asyncio.sleep(backoff_seconds)
                continue
            _db_consecutive_failures += 1
            _stats["errors"] += 1
            twitch_errors_total.labels("db_exception").inc()
            logger.exception("Database operation failed in %s", coro_func.__name__)
            _exit_if_db_unhealthy()
            raise
        except Exception:
            _db_consecutive_failures += 1
            _stats["errors"] += 1
            twitch_errors_total.labels("db_exception").inc()
            logger.exception("Database operation failed in %s", coro_func.__name__)
            _exit_if_db_unhealthy()
            raise


def _ordinal(n: int) -> str:
    """Return the ordinal string for a positive integer (e.g. 1 -> '1st')."""
    if 11 <= (n % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _format_banthem_reply(actor_name: str, target_name: str, reason: str, total: int) -> str:
    if reason:
        return (
            f"{actor_name} thinks {target_name} should be banned for {reason}! "
            f"{target_name} has acted up {total} times, unbelievable!"
        )
    return (
        f"{target_name} is being a stinker and should be banned! "
        f"{target_name} has acted up {total} times, unbelievable!"
    )
def _validate_bot_token_for_eventsub(
    access_token: str,
    expected_bot_id: str,
) -> None:
    """Validate bot token identity/scopes required for EventSub chat subscriptions."""

    required_scopes = {"user:bot", "user:read:chat", "user:write:chat"}
    req = urllib.request.Request(
        "https://id.twitch.tv/oauth2/validate",
        headers={"Authorization": f"OAuth {access_token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))

    token_user_id = str(payload.get("user_id", "")).strip()
    scopes = set(payload.get("scopes", []))
    missing_scopes = sorted(required_scopes - scopes)
    if token_user_id != expected_bot_id:
        raise RuntimeError(
            "TWITCH_BOT_ACCESS_TOKEN does not belong to TWITCH_BOT_ID. "
            "Regenerate tokens for the bot account and update .env values."
        )
    if missing_scopes:
        raise RuntimeError(
            "TWITCH_BOT_ACCESS_TOKEN is missing required scopes for EventSub chat: "
            f"{', '.join(missing_scopes)}. Regenerate using `just twitch-token` "
            "with TWITCH_TOKEN_SCOPES including user:bot user:read:chat user:write:chat."
        )


def _refresh_bot_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
) -> tuple[str, str]:
    """Refresh an expired access token using the refresh token.

    Returns a tuple of (new_access_token, new_refresh_token).
    """
    params = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    req = urllib.request.Request(
        "https://id.twitch.tv/oauth2/token",
        data=urllib.parse.urlencode(params).encode("utf-8"),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))

    new_access_token = payload.get("access_token", "").strip()
    new_refresh_token = payload.get("refresh_token", "").strip()

    if not new_access_token or not new_refresh_token:
        raise RuntimeError(
            "Twitch token refresh failed: missing access_token or refresh_token in response"
        )

    logger.info("Successfully refreshed bot access token via refresh_token")
    return new_access_token, new_refresh_token


def _get_twitch_app_access_token() -> str:
    now = time.time()
    cached_token = str(_twitch_app_token_cache.get("token") or "")
    cached_expires_at = float(_twitch_app_token_cache.get("expires_at") or 0.0)
    if cached_token and now < cached_expires_at:
        return cached_token

    client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
    client_secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return ""

    try:
        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://id.twitch.tv/oauth2/token",
            data=body,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        logger.warning("Failed to fetch Twitch app token for death command", exc_info=True)
        return ""

    token = str(payload.get("access_token", "")).strip()
    if not token:
        return ""

    expires_in = int(payload.get("expires_in") or _TWITCH_APP_TOKEN_CACHE_TTL_SECONDS)
    ttl = min(expires_in - 300, _TWITCH_APP_TOKEN_CACHE_TTL_SECONDS)
    _twitch_app_token_cache["token"] = token
    _twitch_app_token_cache["expires_at"] = now + max(ttl, 60)
    return token


def _fetch_twitch_channel_game(channel_login: str) -> tuple[str, str]:
    client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
    if not client_id:
        return "", ""

    token = _get_twitch_app_access_token()
    if not token:
        return "", ""

    headers = {
        "Client-Id": client_id,
        "Authorization": f"Bearer {token}",
    }
    login = channel_login.strip().lower()
    if not login:
        return "", ""

    # Resolve user_id (cached permanently — user_id never changes for a login)
    user_id = _twitch_channel_user_id_cache.get(login, "")
    if not user_id:
        user_url = f"https://api.twitch.tv/helix/users?{urllib.parse.urlencode({'login': login})}"
        try:
            req = urllib.request.Request(user_url, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                user_data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            logger.debug("Failed fetching Twitch user for channel=%s", login, exc_info=True)
            return "", ""

        users = user_data.get("data", [])
        if not users:
            return "", ""

        user_id = str(users[0].get("id", "")).strip()
        if not user_id:
            return "", ""

        _twitch_channel_user_id_cache[login] = user_id

    # Resolve current game (cached for a short TTL to avoid hammering Helix)
    now = time.time()
    cached_game = _twitch_channel_game_cache.get(login)
    if cached_game and now < cached_game.get("expires_at", 0.0):
        return str(cached_game.get("game_id", "")), str(cached_game.get("game_name", ""))

    stream_url = (
        f"https://api.twitch.tv/helix/streams?"
        f"{urllib.parse.urlencode({'user_id': user_id})}"
    )
    try:
        req = urllib.request.Request(stream_url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            stream_data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        logger.debug("Failed fetching Twitch stream for channel=%s", login, exc_info=True)
        return "", ""

    streams = stream_data.get("data", [])
    if not streams:
        _twitch_channel_game_cache[login] = {
            "game_id": "",
            "game_name": "",
            "expires_at": now + _TWITCH_CHANNEL_GAME_CACHE_TTL_SECONDS,
        }
        return "", ""

    stream = streams[0]
    game_id = str(stream.get("game_id", "")).strip()
    game_name = str(stream.get("game_name", "")).strip()
    _twitch_channel_game_cache[login] = {
        "game_id": game_id,
        "game_name": game_name,
        "expires_at": now + _TWITCH_CHANNEL_GAME_CACHE_TTL_SECONDS,
    }
    return game_id, game_name


def _has_active_broadcaster_grant(username: str) -> bool:
    return TwitchBroadcasterGrant.objects.filter(
        username=username,
        is_active=True,
    ).exists()


def _get_bot_grant_from_db() -> tuple[str, str, str, str] | None:
    """Fetch active bot grant from database.

    Returns (username, user_id, access_token, refresh_token) or None if not found.
    """
    try:
        import base64
        import hashlib
        from cryptography.fernet import Fernet
        from django.conf import settings

        grant = TwitchBotGrant.objects.filter(is_active=True).first()
        if not grant:
            return None

        username = grant.bot_username
        user_id = grant.bot_user_id
        access_token_encrypted = grant.access_token
        refresh_token_encrypted = grant.refresh_token

        # Decrypt tokens
        raw_key = (
            getattr(settings, "TWITCH_GRANT_ENCRYPTION_KEY", "").strip()
            or settings.SECRET_KEY
        )
        digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
        fernet_key = base64.urlsafe_b64encode(digest)
        cipher = Fernet(fernet_key)

        try:
            access_token = cipher.decrypt(access_token_encrypted.encode("utf-8")).decode("utf-8")
            refresh_token = cipher.decrypt(refresh_token_encrypted.encode("utf-8")).decode("utf-8")
        except Exception:
            logger.error(
                "Failed to decrypt bot grant tokens — TWITCH_GRANT_ENCRYPTION_KEY in the bot "
                "container does not match the key used by the web container. "
                "Set the same TWITCH_GRANT_ENCRYPTION_KEY in both deployments."
            )
            return None

        return username, user_id, access_token, refresh_token
    except Exception as e:
        logger.warning("Failed to fetch bot grant from DB: %s", e, exc_info=True)
        return None


class TwitchSimpBot(commands.Bot):
    def __init__(self) -> None:
        # Load env var defaults; DB grant is loaded asynchronously in setup_hook
        # to avoid Django's SynchronousOnlyOperation guard when called inside asyncio.
        self._bot_username = os.getenv("TWITCH_BOT_USERNAME", "").strip()
        self._bot_access_token = os.getenv("TWITCH_BOT_ACCESS_TOKEN", "").strip()
        self._bot_refresh_token = os.getenv("TWITCH_BOT_REFRESH_TOKEN", "").strip()
        self._bot_id = os.getenv("TWITCH_BOT_ID", "").strip() or None
        self._db_grant_loaded: bool = False

        self._client_secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip() or None
        self._channel_logins: list[str] = []
        self._channel_loaded: bool = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._stats_task: asyncio.Task[None] | None = None
        self._channel_reload_task: asyncio.Task[None] | None = None
        self._last_message_at: float = time.monotonic()
        self._last_irc_at: float = time.monotonic()
        self._watchdog_reconnect_attempts: int = 0
        self._reply_channels: set[str] = set()
        self._reply_grant_cache: dict[str, tuple[float, bool]] = {}
        super().__init__(
            client_id=os.getenv("TWITCH_CLIENT_ID", "").strip(),
            client_secret=self._client_secret,
            bot_id=self._bot_id,
            owner_id=None,
            prefix="!",
        )
        self.nick = self._bot_username

    async def setup_hook(self) -> None:
        # Load bot grant from DB here — this is an async context so we must use
        # asyncio.to_thread to avoid Django's SynchronousOnlyOperation guard.
        db_grant = await asyncio.to_thread(_get_bot_grant_from_db)
        if db_grant:
            username, user_id, access_token, refresh_token = db_grant
            self._bot_username = username
            self._bot_id = user_id
            self._bot_access_token = access_token
            self._bot_refresh_token = refresh_token
            self.nick = username
            self._db_grant_loaded = True
            logger.info("Loaded bot grant from database: username=%s", username)
        elif self._bot_username:
            logger.info("Using bot grant from environment variables: username=%s", self._bot_username)

        if not self._bot_id:
            raise RuntimeError(
                "TWITCH_BOT_ID is required for EventSub websocket subscriptions."
            )

        if not self._bot_access_token or not self._bot_refresh_token:
            raise RuntimeError(
                "TWITCH_BOT_ACCESS_TOKEN and TWITCH_BOT_REFRESH_TOKEN are required to subscribe to Twitch chat via EventSub."
            )

        # Try to validate the current token; if it's expired, refresh it automatically.
        try:
            await asyncio.to_thread(
                _validate_bot_token_for_eventsub,
                self._bot_access_token,
                self._bot_id,
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                logger.warning(
                    "Bot access token is expired (401). Attempting to refresh using refresh_token..."
                )
                try:
                    client_id = os.getenv("TWITCH_CLIENT_ID", "").strip()
                    client_secret = self._client_secret
                    new_access_token, new_refresh_token = await asyncio.to_thread(
                        _refresh_bot_token,
                        client_id,
                        client_secret,
                        self._bot_refresh_token,
                    )
                    self._bot_access_token = new_access_token
                    self._bot_refresh_token = new_refresh_token

                    # Validate the new token
                    await asyncio.to_thread(
                        _validate_bot_token_for_eventsub,
                        self._bot_access_token,
                        self._bot_id,
                    )
                    logger.info(
                        "Bot token successfully refreshed and validated. "
                        "Updating stored grant in database..."
                    )
                    # Save refreshed tokens back to DB if grant was loaded from there
                    if self._db_grant_loaded:
                        try:
                            from datetime import datetime, timezone as dt_timezone, timedelta
                            from simpwatch.views import _encrypt_token
                            expires_at = datetime.now(dt_timezone.utc) + timedelta(seconds=3600)

                            def _save_refreshed_tokens() -> None:
                                grant = TwitchBotGrant.objects.filter(
                                    bot_username=self._bot_username.lower()
                                ).first()
                                if grant:
                                    grant.access_token = _encrypt_token(new_access_token)
                                    grant.refresh_token = _encrypt_token(new_refresh_token)
                                    grant.expires_at = expires_at
                                    grant.save(update_fields=["access_token", "refresh_token", "expires_at"])
                                    logger.info("Updated bot grant in database with refreshed tokens")

                            await asyncio.to_thread(_save_refreshed_tokens)
                        except Exception as db_err:
                            logger.warning("Failed to update bot grant in database: %s", db_err)
                except Exception as refresh_err:
                    logger.exception("Failed to refresh expired bot token")
                    raise RuntimeError(
                        f"Bot access token is expired and refresh failed: {refresh_err}"
                    ) from refresh_err
            else:
                raise

        await self.add_token(self._bot_access_token, self._bot_refresh_token)

        # Load channel config from DB. We do this late (in setup_hook) rather than
        # __init__ to give the DB time to be ready and to use asyncio.to_thread.
        try:
            self._channel_logins = await asyncio.to_thread(get_monitored_channels)
            self._reply_channels = await asyncio.to_thread(get_reply_channels)
            self._channel_loaded = True
        except Exception:
            logger.exception("Failed to load channels from database")

        await self._subscribe_to_channels()

    async def event_ready(self):
        logger.info("Twitch bot ready user=%s channels=%s", self.user, self._channel_logins)
        self._last_message_at = time.monotonic()
        self._last_irc_at = time.monotonic()
        self._watchdog_reconnect_attempts = 0
        twitch_watchdog_reconnect_attempts.set(0)
        self._start_background_tasks()

    async def _subscribe_to_channels(self) -> None:
        if not self._channel_logins:
            raise RuntimeError(
                "No monitored Twitch channels configured in the database. Add channels via Django admin (simpwatch > Twitch channels)."
            )

        users = await self.fetch_users(logins=self._channel_logins)
        users_by_login = {user.name.lower(): user for user in users}

        missing = [login for login in self._channel_logins if login not in users_by_login]
        if missing:
            raise RuntimeError(
                f"Unable to resolve Twitch channel logins: {', '.join(missing)}"
            )

        for user in users:
            if user.id == self.bot_id:
                continue

            subscription = eventsub.ChatMessageSubscription(
                broadcaster_user_id=user.id,
                user_id=self.bot_id,
            )
            await self.subscribe_websocket(subscription, as_bot=True)

    async def event_raw_data(self, _data: str) -> None:
        # Any inbound EventSub websocket traffic indicates the connection is alive.
        self._last_irc_at = time.monotonic()

    async def event_disconnect(self):
        logger.warning("Twitch bot disconnected")
        self._stop_background_tasks()

    async def event_error(self, payload, data: str | None = None, **_kwargs) -> None:
        _stats["errors"] += 1
        twitch_errors_total.labels("event_error").inc()
        error = getattr(payload, "error", payload)
        original = getattr(payload, "original", data)
        logger.error("TwitchIO event error original=%r error=%r", original, error)

    async def _send_message(self, message, content: str) -> None:
        """Send a chat message, paced and retried when Twitch throttles us."""
        for attempt in range(1, _SEND_MAX_ATTEMPTS + 1):
            try:
                await _send_rate_limiter.acquire(_SEND_MAX_WAIT_SECONDS)
            except asyncio.TimeoutError:
                _stats["errors"] += 1
                twitch_errors_total.labels("chat_send_dropped").inc()
                logger.error(
                    "Dropping chat reply: send pacing saturated channel=%s content=%r",
                    self._message_channel_name(message),
                    content[:80],
                )
                return
            try:
                await self._send_message_once(message, content)
                return
            except Exception as exc:
                if not _is_chat_rate_limited(exc) or attempt >= _SEND_MAX_ATTEMPTS:
                    raise
                _stats["errors"] += 1
                twitch_errors_total.labels("chat_rate_limited").inc()
                delay = _SEND_RETRY_BACKOFF_SECONDS * attempt
                logger.warning(
                    "Chat send rate limited (attempt %d/%d), backing off %.1fs "
                    "channel=%s",
                    attempt,
                    _SEND_MAX_ATTEMPTS,
                    delay,
                    self._message_channel_name(message),
                )
                await asyncio.sleep(delay)

    async def _send_message_once(self, message, content: str) -> None:
        """One delivery attempt. Rate-limit errors are re-raised to the caller."""
        if hasattr(message, "respond"):
            channel_name = self._message_channel_name(message).strip().lower()
            if not await self._is_reply_authorized_for_channel(channel_name):
                logger.warning(
                    "Skipping Twitch reply for channel=%s: missing active broadcaster grant",
                    channel_name,
                )
            else:
                try:
                    await message.respond(content)
                    return
                except Exception as exc:
                    if _is_chat_rate_limited(exc):
                        raise
                    if isinstance(exc, HTTPException):
                        status = getattr(exc, "status", None)
                        detail = str(exc)
                        channel_name = self._message_channel_name(message)
                        if status == 401 and "channel:bot" in detail:
                            logger.error(
                                "Twitch reply unauthorized for channel=%s. "
                                "Either grant channel:bot to this app for that broadcaster "
                                "or make the bot a moderator in the channel.",
                                channel_name,
                            )
                        else:
                            logger.exception(
                                "Failed to send EventSub response via message.respond"
                            )
                    else:
                        logger.exception(
                            "Failed to send EventSub response via message.respond"
                        )

        # Fallback: try channel.send (IRC or test mocks)
        channel = getattr(message, "channel", None)
        if channel is not None and hasattr(channel, "send"):
            await channel.send(content)
            return

        ctx = self.get_context(message)
        await ctx.send(content)

    async def _is_reply_authorized_for_channel(self, channel_name: str) -> bool:
        if not channel_name:
            return False

        now = time.monotonic()
        cached = self._reply_grant_cache.get(channel_name)
        if cached is not None:
            ts, allowed = cached
            ttl = (
                _REPLY_GRANT_CACHE_SECONDS
                if allowed
                else _REPLY_GRANT_NEGATIVE_CACHE_SECONDS
            )
            if now - ts <= ttl:
                return allowed

        allowed = await _db_call(_has_active_broadcaster_grant, channel_name)
        self._reply_grant_cache[channel_name] = (now, bool(allowed))
        return bool(allowed)

    @staticmethod
    def _message_channel_name(message) -> str:
        channel = getattr(message, "channel", None)
        broadcaster = getattr(message, "broadcaster", None)
        return (
            getattr(channel, "name", None)
            or getattr(broadcaster, "name", None)
            or "?"
        )

    @staticmethod
    def _message_author_name(message) -> str:
        chatter = getattr(message, "chatter", None)
        author = getattr(message, "author", None)
        return (
            getattr(chatter, "name", None)
            or getattr(author, "name", None)
            or "?"
        )

    @staticmethod
    def _message_author_id(message) -> str:
        chatter = getattr(message, "chatter", None)
        author = getattr(message, "author", None)
        return str(getattr(chatter, "id", None) or getattr(author, "id", None) or "")

    @staticmethod
    def _message_display_name(message) -> str:
        chatter = getattr(message, "chatter", None)
        author = getattr(message, "author", None)
        return (
            getattr(chatter, "display_name", None)
            or getattr(author, "display_name", None)
            or TwitchSimpBot._message_author_name(message)
        )

    def _is_self_authored(self, message) -> bool:
        """True when *message* was sent by this bot's own account."""
        author_id = self._message_author_id(message)
        if author_id:
            for attr in ("_bot_id", "bot_id"):
                try:
                    value = getattr(self, attr, None)
                except Exception:
                    value = None
                if value and str(value) == author_id:
                    return True

        author_name = (self._message_author_name(message) or "").strip().lower()
        if not author_name:
            return False
        for attr in ("nick", "_bot_username"):
            try:
                value = getattr(self, attr, None)
            except Exception:
                value = None
            if value and str(value).strip().lower() == author_name:
                return True
        return False

    async def _send_crimecheck_summary(
        self, message, target_username: str | None = None
    ) -> None:
        broadcaster = self._message_channel_name(message)
        lookup = target_username or broadcaster
        target_person = await _db_call(get_or_create_twitch_target, lookup)
        game_id, game_name = await asyncio.to_thread(
            _fetch_twitch_channel_game,
            broadcaster,
        )
        if not game_id:
            if target_username:
                await self._send_message(
                    message,
                    f"I can't tell what game {broadcaster} is playing right now.",
                )
                return
            await self._send_message(
                message,
                f"I can't tell what game {broadcaster} is playing right now.",
            )
            return

        crime_count = await _db_call(
            get_crime_count_for_person_in_game,
            target_person,
            game_id,
        )
        game_label = game_name or "Unknown"
        crime_word = "crime" if crime_count == 1 else "crimes"
        display = (target_username or broadcaster).upper()
        await self._send_message(
            message,
            f"{display} has committed {crime_count} {crime_word} while playing {game_label}.",
        )

    async def _send_deathcheck_summary(self, message) -> None:
        broadcaster = self._message_channel_name(message)
        target_person = await _db_call(get_or_create_twitch_target, broadcaster)
        game_id, game_name = await asyncio.to_thread(
            _fetch_twitch_channel_game,
            broadcaster,
        )
        if not game_id:
            await self._send_message(
                message,
                f"I can't tell what game {broadcaster} is playing right now.",
            )
            return

        death_count = await _db_call(
            get_death_count_for_person_in_game,
            target_person,
            game_id,
        )
        game_label = game_name or "Unknown"
        death_word = "time" if death_count == 1 else "times"
        await self._send_message(
            message,
            f"{broadcaster} has died {death_count} {death_word} while playing {game_label}.",
        )

    # ------------------------------------------------------------------
    # Background task management
    # ------------------------------------------------------------------

    def _start_background_tasks(self) -> None:
        self._stop_background_tasks()
        mark_healthy()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        self._stats_task = asyncio.create_task(self._stats_loop())
        self._channel_reload_task = asyncio.create_task(
            self._channel_reload_loop()
        )

    def _stop_background_tasks(self) -> None:
        for attr in (
            "_heartbeat_task",
            "_watchdog_task",
            "_stats_task",
            "_channel_reload_task",
        ):
            task: asyncio.Task | None = getattr(self, attr, None)
            if task is not None:
                task.cancel()
            setattr(self, attr, None)
        clear_heartbeat()

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                mark_healthy()
                try:
                    django_cache.set(
                        "twitch:bot:heartbeat",
                        str(int(time.time())),
                        timeout=120,
                    )
                except Exception:
                    pass
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise

    async def _channel_reload_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_CHANNEL_RELOAD_INTERVAL_SECONDS)
                if _CHANNEL_RELOAD_INTERVAL_SECONDS <= 0:
                    continue
                try:
                    new_channels = await asyncio.wait_for(
                        asyncio.to_thread(get_monitored_channels),
                        timeout=_DB_CALL_TIMEOUT_SECONDS,
                    )
                    new_reply = await asyncio.wait_for(
                        asyncio.to_thread(get_reply_channels),
                        timeout=_DB_CALL_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Timed out reloading channel config from DB after %ds; will retry",
                        _DB_CALL_TIMEOUT_SECONDS,
                    )
                    continue
                except Exception:
                    logger.warning(
                        "Failed to reload channel config from DB; will retry"
                    )
                    continue

                # Always clear the reply-grant cache on each reload cycle so a
                # newly-authorized broadcaster grant is picked up without a
                # restart. The grant check re-queries the DB on the next message.
                self._reply_grant_cache.clear()

                if set(new_channels) != set(self._channel_logins) or new_reply != self._reply_channels:
                    # NOTE: do NOT self.close() here and keep running: close()
                    # tears down the shared HTTP session while the process (and
                    # its EventSub/IRC receivers) stays alive, leaving the bot
                    # able to read chat but unable to send anything
                    # ("Session is closed" on every reply). Exit instead so
                    # Kubernetes restarts the pod fresh with the new config.
                    logger.warning(
                        "Channel config changed. monitored=%s reply=%s; exiting "
                        "process for container restart with new config",
                        new_channels,
                        sorted(new_reply),
                    )
                    clear_heartbeat()
                    _flush_errors_and_exit()
        except asyncio.CancelledError:
            raise

    async def _watchdog_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                idle_seconds = time.monotonic() - self._last_irc_at
                twitch_irc_idle_seconds.set(idle_seconds)
                if idle_seconds > _WATCHDOG_TIMEOUT_SECONDS:
                    self._watchdog_reconnect_attempts += 1
                    twitch_watchdog_reconnect_attempts.set(
                        self._watchdog_reconnect_attempts
                    )
                    channels = list(self._channel_logins)
                    logger.warning(
                        "Watchdog: no IRC activity for %.0fs (threshold %ds), "
                        "forcing reconnect attempt %d/%d channels=%s",
                        idle_seconds,
                        _WATCHDOG_TIMEOUT_SECONDS,
                        self._watchdog_reconnect_attempts,
                        _WATCHDOG_MAX_RECONNECT_ATTEMPTS,
                        channels,
                    )
                    try:
                        await asyncio.wait_for(self.close(), timeout=5)
                    except asyncio.TimeoutError:
                        twitch_errors_total.labels("watchdog_close_timeout").inc()
                        logger.error("Failed to close bot connection (timeout)")
                    except Exception:
                        twitch_errors_total.labels("watchdog_close_exception").inc()
                        logger.exception("Error closing bot connection")

                    if (
                        self._watchdog_reconnect_attempts
                        >= _WATCHDOG_MAX_RECONNECT_ATTEMPTS
                    ):
                        logger.error(
                            "Watchdog reconnect attempts exhausted (%d), "
                            "forcing process restart",
                            self._watchdog_reconnect_attempts,
                        )
                        clear_heartbeat()
                        _flush_errors_and_exit()

                    # Don't disable the watchdog after one failed reconnect attempt.
                    self._last_irc_at = time.monotonic()
        except asyncio.CancelledError:
            raise

    async def _stats_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_STATS_INTERVAL_SECONDS)
                logger.info(
                    "stats messages_seen=%d commands_seen=%d "
                    "events_registered=%d cooldowns=%d errors=%d "
                    "irc_idle_seconds=%.0f watchdog_reconnect_attempts=%d",
                    _stats["messages_seen"],
                    _stats["commands_seen"],
                    _stats["events_registered"],
                    _stats["cooldowns"],
                    _stats["errors"],
                    time.monotonic() - self._last_irc_at,
                    self._watchdog_reconnect_attempts,
                )
                for key in _stats:
                    _stats[key] = 0
        except asyncio.CancelledError:
            raise

    async def event_message(self, message):
        if getattr(message, "echo", False):
            return
        if self._is_self_authored(message):
            # EventSub chat messages carry no echo flag, so the bot's own
            # replies come back as fresh input. Processing them makes the
            # "happy pride" easter egg reply to itself in a loop and burns
            # the account's chat rate limit, which silently drops real
            # command replies.
            logger.debug(
                "Ignoring own chat message channel=%s content=%r",
                self._message_channel_name(message),
                (
                    getattr(message, "text", None)
                    or getattr(message, "content", "")
                    or ""
                )[:80],
            )
            return

        self._last_message_at = time.monotonic()
        self._last_irc_at = time.monotonic()
        self._watchdog_reconnect_attempts = 0
        twitch_messages_total.inc()
        twitch_watchdog_reconnect_attempts.set(0)
        _stats["messages_seen"] += 1
        content = (getattr(message, "text", None) or getattr(message, "content", "") or "").strip()

        reply = getattr(message, "reply", None)
        if reply is not None:
            parent_user = getattr(reply, "parent_user", None)
            if parent_user is not None:
                parent_mention = getattr(parent_user, "mention", "")
                if parent_mention:
                    content = content.removeprefix(f"{parent_mention} ").strip()

        logger.debug(
            "message channel=%s author=%s content=%r",
            self._message_channel_name(message),
            self._message_author_name(message),
            content[:80],
        )

        try:
            await self._process_message(message, content)
        except Exception as exc:
            _stats["errors"] += 1
            twitch_errors_total.labels("event_message_exception").inc()
            logger.exception(
                "Unhandled error processing message channel=%s author=%s content=%r",
                self._message_channel_name(message),
                self._message_author_name(message),
                content[:80],
            )
            if isinstance(exc, RuntimeError) and "Session is closed" in str(exc):
                # The shared HTTP session is dead (e.g. close() ran without a
                # reconnect). Receives keep working but every send fails, so
                # exit for a container restart instead of running deaf-mute.
                twitch_errors_total.labels("session_closed_exit").inc()
                logger.critical(
                    "Twitch HTTP session is closed; exiting process for container restart"
                )
                clear_heartbeat()
                _flush_errors_and_exit()

    async def _process_message(self, message, content: str) -> None:
        source_broadcaster = getattr(message, "source_broadcaster", None)
        if source_broadcaster is not None:
            broadcaster = getattr(message, "broadcaster", None)
            if (
                broadcaster is not None
                and hasattr(broadcaster, "id")
                and hasattr(source_broadcaster, "id")
                and source_broadcaster.id != broadcaster.id
            ):
                logger.debug(
                    "Skipping shared chat relay broadcaster=%s source_broadcaster=%s",
                    broadcaster.name,
                    source_broadcaster.name,
                )
                return

        bot_cmd = parse_bot_mention_command(content, self.nick or self._bot_username or "")
        if bot_cmd is not None:
            _stats["commands_seen"] += 1
            command, args = bot_cmd
            twitch_commands_total.labels(command).inc()
            try:
                await self._handle_bot_command(message, command, args)
            except asyncio.TimeoutError:
                twitch_errors_total.labels("bot_command_timeout").inc()
                logger.error("Database timeout handling bot command")
            return

        lowered = content.lower()
        _is_simp = lowered == "!simp" or lowered.startswith("!simp ")
        _is_ban = lowered == "!ban" or lowered.startswith("!ban ")
        _is_bamder = lowered == "!bamder" or lowered.startswith("!bamder ")
        _is_criminal = lowered == "!criminal" or lowered.startswith("!criminal ")
        _is_backgroundcheck = (
            lowered == "!backgroundcheck" or lowered.startswith("!backgroundcheck ")
        )
        _is_death = (
            lowered == "!death"
            or lowered.startswith("!death ")
            or lowered == "!died"
            or lowered.startswith("!died ")
        )
        _is_deathcheck = lowered == "!deathcheck" or lowered.startswith("!deathcheck ")
        if not _is_simp and not _is_ban and not _is_bamder and not _is_criminal and not _is_backgroundcheck and not _is_death and not _is_deathcheck:
            if is_happy_pride_easter_egg(content, getattr(message, "emotes", None)):
                emote1 = random.choice(PRIDE_EMOTE_NAMES)
                emote2 = random.choice(PRIDE_EMOTE_NAMES)
                await self._send_message(message, f"{emote1} HAPPY PRIDE {emote2}")
            return

        _stats["commands_seen"] += 1
        if _is_bamder:
            twitch_commands_total.labels("bamder").inc()
        elif _is_ban:
            twitch_commands_total.labels("ban").inc()
        elif _is_criminal:
            twitch_commands_total.labels("criminal").inc()
        elif _is_backgroundcheck:
            twitch_commands_total.labels("backgroundcheck").inc()
        elif _is_death:
            twitch_commands_total.labels("death").inc()
        elif _is_deathcheck:
            twitch_commands_total.labels("deathcheck").inc()
        else:
            twitch_commands_total.labels("simp").inc()

        actor_input = IdentityInput(
            platform=Identity.Platform.TWITCH,
            platform_user_id=self._message_author_id(message),
            username=self._message_author_name(message),
            display_name=self._message_display_name(message),
        )
        game_id = ""
        game_name = ""

        try:
            if _is_bamder:
                target_person = await _db_call(get_or_create_named_person, "pamder")
                reason = parse_twitch_bamder_reason(content)
                event_type = str(SimpEvent.EventType.BAMDER)
            elif _is_ban:
                parsed = parse_twitch_ban_args(content)
                if parsed is None:
                    await self._send_message(
                        message,
                        "Usage: !ban @username [reason <text>|because <text>]",
                    )
                    return
                target_username, reason = parsed
                target_person = await _db_call(get_or_create_twitch_target, target_username)
                event_type = str(SimpEvent.EventType.BANTHEM)
            elif _is_criminal:
                reason = parse_twitch_criminal_reason(content)
                if not reason:
                    await self._send_message(
                        message,
                        "Usage: !criminal <reason> — a reason is required.",
                    )
                    return
                broadcaster = self._message_channel_name(message)
                target_person = await _db_call(get_or_create_twitch_target, broadcaster)
                event_type = str(SimpEvent.EventType.CRIMINAL)
                game_id, game_name = await asyncio.to_thread(
                    _fetch_twitch_channel_game,
                    broadcaster,
                )
            elif _is_backgroundcheck:
                target_username = parse_twitch_target(content)
                await self._send_crimecheck_summary(
                    message, target_username=target_username
                )
                return
            elif _is_death:
                broadcaster = self._message_channel_name(message)
                target_person = await _db_call(get_or_create_twitch_target, broadcaster)
                reason = parse_twitch_bamder_reason(content)
                event_type = str(SimpEvent.EventType.DEATH)
                game_id, game_name = await asyncio.to_thread(
                    _fetch_twitch_channel_game,
                    broadcaster,
                )
            elif _is_deathcheck:
                await self._send_deathcheck_summary(message)
                return
            else:
                parts = content.split()
                if len(parts) > 1 and parts[1].startswith("@"):
                    bot_name = (self.nick or self._bot_username or "bot").lstrip("@")
                    await self._send_message(
                        message,
                        f"Use @{bot_name} simp @username for targeted simp callouts."
                    )
                    return

                broadcaster = self._message_channel_name(message)
                target_person = await _db_call(get_or_create_twitch_target, broadcaster)
                reason = parse_twitch_reason(content)
                event_type = str(SimpEvent.EventType.SIMP)

            event = await _db_call(
                register_simp,
                actor=actor_input,
                target=target_person,
                platform=Identity.Platform.TWITCH,
                event_type=event_type,
                source=self._message_channel_name(message),
                reason=reason,
                game_id=game_id,
                game_name=game_name,
                raw_content=content,
                message_id=str(getattr(message, "id", "")),
                dedupe_key=f"twitch:{getattr(message, 'id', '')}",
            )
            if event:
                _stats["events_registered"] += 1
                twitch_events_registered_total.labels(event_type).inc()
                logger.info(
                    "event registered platform=twitch type=%s actor=%s target=%s "
                    "channel=%s event_id=%d points=%d game_id=%s game=%s",
                    event_type,
                    actor_input.username,
                    target_person.name,
                    self._message_channel_name(message),
                    event.id,
                    event.points,
                    getattr(event, "game_id", ""),
                    getattr(event, "game_name", ""),
                )
                if self._message_channel_name(message) in self._reply_channels:
                    if event_type == str(SimpEvent.EventType.BAMDER):
                        today, this_week, total = await _db_call(get_bamder_counts, target_person)
                        await self._send_message(
                            message,
                            f"Pamder has acted out AGAIN! "
                            f"This is the {_ordinal(today)} time today, "
                            f"{_ordinal(this_week)} time this week, "
                            f"{_ordinal(total)} time total. "
                            f"Someone oughta do something about that..."
                        )
                    elif event_type == str(SimpEvent.EventType.BANTHEM):
                        today, this_week, total = await _db_call(get_banthem_counts, target_person)
                        await self._send_message(
                            message,
                            _format_banthem_reply(
                                actor_input.display_name or actor_input.username,
                                target_person.name,
                                reason,
                                total,
                            ),
                        )
                    elif event_type == str(SimpEvent.EventType.CRIMINAL):
                        crime_count = await _db_call(
                            get_crime_count_for_person_in_game,
                            target_person,
                            event.game_id,
                        )
                        game_label = event.game_name or "Unknown"
                        await self._send_message(
                            message,
                            f"Call the Sherriff! {target_person.name} has commited a crime! "
                            f"They've been locked up {crime_count} times. "
                            f"WANTED for {event.reason} during {game_label}",
                        )
                    elif event_type == str(SimpEvent.EventType.DEATH):
                        game_label = event.game_name or "Unknown"
                        death_count = await _db_call(
                            get_death_count_for_person_in_game,
                            target_person,
                            event.game_id,
                        )
                        death_word = "death" if death_count == 1 else "deaths"
                        scope_label = f"in {game_label}" if event.game_id else "overall"
                        count_suffix = f" That's {death_count} {death_word} {scope_label}."
                        await self._send_message(
                            message,
                            f"Death logged for {target_person.name} in {game_label}." + count_suffix,
                        )
                    else:
                        score, rank = await _db_call(get_score_and_rank_for_person, target_person)
                        if rank is not None:
                            await self._send_message(
                                message,
                                f"{target_person.name} is ranked #{rank} with {score} point(s)."
                            )
                        else:
                            await self._send_message(
                                message,
                                f"{target_person.name} has been registered!"
                            )
            else:
                _stats["cooldowns"] += 1
                if _is_bamder:
                    twitch_cooldowns_total.labels("bamder").inc()
                elif _is_ban:
                    twitch_cooldowns_total.labels("ban").inc()
                elif _is_criminal:
                    twitch_cooldowns_total.labels("criminal").inc()
                elif _is_death:
                    twitch_cooldowns_total.labels("death").inc()
                else:
                    twitch_cooldowns_total.labels("simp").inc()
                logger.debug(
                    "cooldown active type=%s actor=%s target=%s channel=%s",
                    event_type,
                    actor_input.username,
                    target_person.name,
                    self._message_channel_name(message),
                )
        except asyncio.TimeoutError:
            twitch_errors_total.labels("process_message_timeout").inc()
            logger.error(
                "Database timeout processing message from %s in channel %s",
                actor_input.username,
                self._message_channel_name(message),
            )
        except Exception:
            # Already logged by _db_call or event_message
            pass

    async def _handle_bot_command(self, message, command: str, args: list[str]) -> None:
        channel = getattr(message, "channel", None)
        if channel is None or not hasattr(channel, "send"):
            channel = None

        try:
            if command == "simpcheck":
                target_username = (
                    normalize_username(args[0]) if args else self._message_channel_name(message)
                )
                score, rank = await _db_call(get_person_score_and_rank, target_username)
                if rank is None:
                    await self._send_message(message, f"{target_username} has no score yet.")
                else:
                    await self._send_message(
                        message,
                        f"{target_username} is ranked #{rank} with {score} point(s)."
                    )

            elif command == "backgroundcheck":
                target_username = normalize_username(args[0]) if args else None
                await self._send_crimecheck_summary(
                    message, target_username=target_username
                )

            elif command == "deathcheck":
                await self._send_deathcheck_summary(message)

            elif command == "standings":
                limit = 3
                if args:
                    try:
                        limit = max(1, min(int(args[0]), 10))
                    except ValueError:
                        pass
                entries = await _db_call(get_leaderboard_entries)
                top = entries[:limit]
                if not top:
                    await self._send_message(message, "No standings yet!")
                else:
                    parts = [
                        f"#{i + 1} {row['person'].name} ({row['points']} pts)"
                        for i, row in enumerate(top)
                    ]
                    await self._send_message(message, f"Top {len(top)} simps: " + ", ".join(parts))

            elif command == "simp":
                parsed = parse_bot_simp_args(args)
                if parsed is None:
                    bot_name = (self.nick or self._bot_username or "bot").lstrip("@")
                    await self._send_message(
                        message,
                        f"Usage: @{bot_name} simp @username [reason <text>|because <text>]"
                    )
                    return

                target_username, reason = parsed
                actor_input = IdentityInput(
                    platform=Identity.Platform.TWITCH,
                    platform_user_id=self._message_author_id(message),
                    username=self._message_author_name(message),
                    display_name=self._message_display_name(message),
                )
                target_person = await _db_call(get_or_create_twitch_target, target_username)
                event = await _db_call(
                    register_simp,
                    actor=actor_input,
                    target=target_person,
                    platform=Identity.Platform.TWITCH,
                    event_type=str(SimpEvent.EventType.SIMP),
                    source=self._message_channel_name(message),
                    reason=reason,
                    raw_content=(getattr(message, "text", None) or getattr(message, "content", "") or ""),
                    message_id=str(getattr(message, "id", "")),
                    dedupe_key=f"twitch:mention:{getattr(message, 'id', '')}",
                )
                if event:
                    _stats["events_registered"] += 1
                    twitch_events_registered_total.labels("simp").inc()
                    logger.info(
                        "event registered platform=twitch type=simp actor=%s target=%s "
                        "channel=%s event_id=%d points=%d",
                        self._message_author_name(message),
                        target_person.name,
                        self._message_channel_name(message),
                        event.id,
                        event.points,
                    )
                    score, rank = await _db_call(get_score_and_rank_for_person, target_person)
                    if rank is not None:
                        await self._send_message(
                            message,
                            f"{target_person.name} is ranked #{rank} with {score} point(s)."
                        )
                else:
                    _stats["cooldowns"] += 1
                    twitch_cooldowns_total.labels("simp").inc()
                    logger.debug(
                        "cooldown active type=simp actor=%s target=%s channel=%s",
                        self._message_author_name(message),
                        target_person.name,
                        self._message_channel_name(message),
                    )

            elif command == "ban":
                parsed = parse_bot_ban_args(args)
                if parsed is None:
                    bot_name = (self.nick or self._bot_username or "bot").lstrip("@")
                    await self._send_message(
                        message,
                        f"Usage: @{bot_name} ban @username [reason <text>|because <text>]"
                    )
                    return

                target_username, reason = parsed
                actor_input = IdentityInput(
                    platform=Identity.Platform.TWITCH,
                    platform_user_id=self._message_author_id(message),
                    username=self._message_author_name(message),
                    display_name=self._message_display_name(message),
                )
                target_person = await _db_call(get_or_create_twitch_target, target_username)
                event = await _db_call(
                    register_simp,
                    actor=actor_input,
                    target=target_person,
                    platform=Identity.Platform.TWITCH,
                    event_type=str(SimpEvent.EventType.BANTHEM),
                    source=self._message_channel_name(message),
                    reason=reason,
                    raw_content=(getattr(message, "text", None) or getattr(message, "content", "") or ""),
                    message_id=str(getattr(message, "id", "")),
                    dedupe_key=f"twitch:mention:{getattr(message, 'id', '')}",
                )
                if event:
                    _stats["events_registered"] += 1
                    twitch_events_registered_total.labels(str(SimpEvent.EventType.BANTHEM)).inc()
                    logger.info(
                        "event registered platform=twitch type=banthem actor=%s target=%s channel=%s event_id=%d points=%d",
                        self._message_author_name(message),
                        target_person.name,
                        self._message_channel_name(message),
                        event.id,
                        event.points,
                    )
                    today, this_week, total = await _db_call(get_banthem_counts, target_person)
                    await self._send_message(
                        message,
                        _format_banthem_reply(
                                actor_input.display_name or actor_input.username,
                                target_person.name,
                                reason,
                                total,
                            ),
                    )
                else:
                    _stats["cooldowns"] += 1
                    twitch_cooldowns_total.labels("ban").inc()
                    logger.debug(
                        "cooldown active type=banthem actor=%s target=%s channel=%s",
                        self._message_author_name(message),
                        target_person.name,
                        self._message_channel_name(message),
                    )
        except asyncio.TimeoutError:
            twitch_errors_total.labels("bot_command_timeout").inc()
            logger.error("Database timeout in bot command: %s", command)


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if _METRICS_ENABLED:
        start_http_server(_METRICS_PORT)
        logger.info("Twitch metrics exporter listening on port %d", _METRICS_PORT)

    clear_heartbeat()

    required_env = {
        "TWITCH_CLIENT_ID": os.getenv("TWITCH_CLIENT_ID", "").strip(),
        "TWITCH_CLIENT_SECRET": os.getenv("TWITCH_CLIENT_SECRET", "").strip(),
    }

    db_grant = _get_bot_grant_from_db()
    if db_grant:
        logger.info(
            "Using database-backed bot grant for startup preflight: username=%s",
            db_grant[0],
        )
    else:
        required_env.update(
            {
                "TWITCH_BOT_ID": os.getenv("TWITCH_BOT_ID", "").strip(),
                "TWITCH_BOT_ACCESS_TOKEN": os.getenv("TWITCH_BOT_ACCESS_TOKEN", "").strip(),
                "TWITCH_BOT_REFRESH_TOKEN": os.getenv("TWITCH_BOT_REFRESH_TOKEN", "").strip(),
            }
        )

    missing = [name for name, value in required_env.items() if not value]
    if missing:
        logger.error(
            "Twitch bot disabled: missing required EventSub configuration: %s",
            ", ".join(missing),
        )
        raise SystemExit(1)

    while True:
        try:
            async def runner() -> None:
                async with TwitchSimpBot() as bot:
                    await bot.start(load_tokens=False, save_tokens=False)

            asyncio.run(runner())
        except Exception as exc:
            clear_heartbeat()
            logger.exception("Twitch bot crashed: %s", exc)

            now = time.monotonic()
            _crash_times.append(now)
            window_start = now - _CRASH_COOLDOWN_SECONDS
            _crash_times[:] = [t for t in _crash_times if t > window_start]
            crash_count = len(_crash_times)
            if crash_count >= _CRASH_LIMIT:
                logger.error(
                    "Crash limit reached (%d crashes in %ds), forcing process exit "
                    "so the container/Pod restarts fresh.",
                    crash_count,
                    _CRASH_COOLDOWN_SECONDS,
                )
                _flush_errors_and_exit()

            time.sleep(5)
