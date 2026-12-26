"""Rows of ``provider_models_cache.json`` and the cross-process lock for its read-modify-write.

Parallel prefetch workers, SWR refresh threads and other Hermes processes (dashboard, desktop,
CLI) all rewrite the one cache file; each write must re-read it under this lock or a slow writer
puts back the snapshot it loaded before its fetch, dropping rows written meanwhile.
"""

import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional, TypeGuard

from hermes_cli.models_catalog_static import CuratedFallbackModels

logger = logging.getLogger(__name__)

_thread_lock = threading.Lock()
_holder = threading.local()


@contextmanager
def provider_models_cache_lock(path: Path):
    from hermes_cli.auth import _file_lock
    with _thread_lock, _file_lock(path.with_name(path.name + ".lock"), _holder, 10.0,
                                  f"Timed out waiting for the provider models cache lock ({path})"):
        yield


def write_under_cache_lock(path: Path, write: Callable[[], None]) -> None:
    """Run ``write`` (re-read, set one row, save) under the thread + cross-process lock.

    The file is a cache: an unwritable home or a wedged lock skips the write instead of failing
    the model listing that triggered it."""
    try:
        with provider_models_cache_lock(path):
            write()
    except (OSError, TimeoutError):
        logger.debug("provider models cache write skipped (%s)", path, exc_info=True)


def _cache_entry(fp: str, models: list[str], at: Optional[float] = None) -> dict:
    """One provider row of the disk cache: credential fingerprint, write time, model ids."""
    return {"fp": fp, "at": time.time() if at is None else at, "models": list(models)}


def _cache_entry_valid(
    entry: Any, fp: str, *, allow_empty: bool = False) -> TypeGuard[dict[str, Any]]:
    """Well-formed cache row for fingerprint *fp*. Requires a numeric ``at`` so corrupt disk state
    degrades to a cache miss instead of raising; empty model lists are valid only when the caller
    opts into an authoritative empty catalog."""
    return (
        isinstance(entry, dict)
        and entry.get("fp") == fp
        and isinstance(entry.get("models"), list)
        and (allow_empty or bool(entry["models"]))
        and isinstance(entry.get("at"), (int, float))
        and not isinstance(entry.get("at"), bool))


def _live_result_entry(fp: str, live: list[str], existing: Any, at: Optional[float] = None) -> Optional[dict]:
    """Row to store for a ``provider_model_ids`` result, or ``None`` to keep *existing*: a curated
    fallback never replaces the account's real catalog for the same credentials, and when it is
    stored it is flagged so it expires on the short fallback TTL."""
    if not isinstance(live, CuratedFallbackModels):
        return _cache_entry(fp, live, at)
    if _cache_entry_valid(existing, fp) and not existing.get("fallback"):
        return None
    return {**_cache_entry(fp, live, at), "fallback": True}


def rows_to_recheck(cache: dict) -> dict:
    """The rows an explicit refresh keeps: real catalogs, flagged so the next read that may use the
    network asks the provider first. A successful answer replaces the row; if the provider can't be
    reached, its last good list is still there to serve."""
    return {
        key: {**row, "recheck": True, "retry_at": None} for key, row in cache.items()
        if isinstance(row, dict) and isinstance(row.get("models"), list) and row["models"] and not row.get("fallback")}


# How long a kept list is served before an unreachable provider is asked again.
_RECHECK_RETRY_SECONDS = 60


def kept_rows(normalized: str, entry: dict, *, force_refresh: bool = False) -> list[str]:
    """A saved row served because no live answer came. Account-gated models stay hidden, which only a
    successful discovery may advertise, unless a refresh kept this row: it showed them before."""
    from hermes_cli import models
    verified = entry.get("recheck") and not entry.get("fallback") and not force_refresh
    return models._chat_catalog_rows([
        m for m in entry["models"] if verified or not models._model_requires_account_discovery(normalized, m)])


def recheck_deferred(row: dict, now: float) -> bool:
    """Whether the provider just failed to answer: serve its kept list without asking again yet."""
    retry_at = row.get("retry_at")
    return isinstance(retry_at, (int, float)) and now < retry_at <= now + _RECHECK_RETRY_SECONDS


def defer_recheck(cache_key: str) -> None:
    """Start the wait after a failed recheck. A row that is no longer flagged was answered meanwhile."""
    from hermes_cli import models

    def write() -> None:
        cache = models._load_provider_models_cache()
        row = cache.get(cache_key)
        if isinstance(row, dict) and row.get("recheck"):
            cache[cache_key] = {**row, "retry_at": time.time() + _RECHECK_RETRY_SECONDS}
            models._save_provider_models_cache(cache)

    write_under_cache_lock(models._provider_models_cache_path(), write)


def defer_openrouter_recheck() -> None:
    """:func:`defer_recheck` for OpenRouter's own saved list, flagged by having no manifest."""
    from hermes_cli import models
    path = models._openrouter_catalog_disk_path()

    def write() -> None:
        saved = models._read_json_cache(path)
        if saved and saved.get("manifest_at") is None:
            models._write_json_cache(path, {**saved, "retry_at": time.time() + _RECHECK_RETRY_SECONDS})

    write_under_cache_lock(path, write)
