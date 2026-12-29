"""A small, persistent Telegram outbox stored under the project's state lock."""
from __future__ import annotations

import fcntl
import logging
from datetime import timedelta

from . import monitor as m


def enqueue(meta, messages, signature, keys, fresh, checked):
    existing = meta.get("outbox")
    if existing and existing["signature"] == signature and not fresh:
        # Keep the original text/time for already acknowledged parts.
        existing["keys"] = keys
        existing["observed"] = checked.isoformat()
        return
    if existing:
        # A newer measurement supersedes the pending batch. Include parts
        # that were actually acknowledged, even across a process restart.
        previous = existing["parts"] + existing["previous"]
        parts = {number: text for number, text in reversed(previous)}
        order = list(dict.fromkeys(i for i, _ in previous))
        previous = [[number, parts[number]] for number in order]
    else:
        bodies = m.cached_report_messages(meta)
        previous = [[number, bodies[i] if i < len(bodies) else None]
                    for i, number in enumerate(m.report_message_ids(meta))]
    meta["outbox"] = {
        "signature": signature, "messages": messages, "keys": keys, "fresh": fresh,
        "parts": [], "previous": previous, "observed": checked.isoformat(),
    }


def cleanup(config, state):
    meta = state["__monitor__"]
    todo = meta.get("pending_delete", [])
    while todo:
        try:
            m.delete_telegram(config, todo[0])
        except m.MonitorError as error:
            if isinstance(error, m.RequestError) and error.kind == "expired":
                meta["undeletable"] = (meta.get("undeletable", []) + [todo[0]])[-100:]
                logging.warning("Previous report cannot be removed for %s", config.project_name)
            else:
                meta["cleanup_after"] = (m.now_utc() + timedelta(
                    seconds=max(120, getattr(error, "retry_after", 0)))).isoformat()
                logging.warning("Report cleanup pending for %s", config.project_name)
                m.save_state(config.state_path, state)
                return
        todo.pop(0)
        if not todo:
            meta.pop("pending_delete", None)
            meta.pop("cleanup_after", None)
        m.save_state(config.state_path, state)


def flush(config, state):
    if config.dry_run:
        return 0
    meta = state["__monitor__"]
    job = meta.get("outbox")
    changed = 0
    if job:
        now = m.now_utc()
        if job.get("retry_at") and now < m.parse_timestamp(job["retry_at"]):
            return 0
        if now - m.parse_timestamp(job["observed"]) > timedelta(minutes=3 * config.check_interval_minutes):
            logging.warning("Stale delivery held for a new check: %s", config.project_name)
            return 0
        while len(job["parts"]) < len(job["messages"]):
            body = job["messages"][len(job["parts"])]
            reuse = not job["fresh"] and job["previous"] and job["previous"][0][1] is not None
            try:
                if reuse:
                    number, old = job["previous"][0]
                    if body != old:
                        try:
                            m.edit_telegram(config, number, body)
                        except m.RequestError as error:
                            if error.kind not in ("gone", "uneditable"):
                                raise
                            reuse = False
                        else:
                            changed += 1
                if not reuse:
                    number = m.send_telegram(config, body)
                    if number is None:
                        raise m.MonitorError("No confirmation from Telegram")
                    changed += 1
                if job["previous"] and not job["fresh"]:
                    previous, _ = job["previous"].pop(0)
                    if not reuse:
                        meta.setdefault("pending_delete", []).append(previous)
                job["parts"].append([number, body])
                job.pop("retry_at", None)
                job.pop("attempt", None)
                m.save_state(config.state_path, state)
            except m.MonitorError as error:
                # A network interruption can happen *after* Telegram accepted
                # a send. Preserve every confirmed id and back off this part.
                attempt = job["attempt"] = job.get("attempt", 0) + 1
                wait = max(getattr(error, "retry_after", 0), min(900, 60 * 2 ** min(attempt, 4)))
                job["retry_at"] = (m.now_utc() + timedelta(seconds=wait)).isoformat()
                m.save_state(config.state_path, state)
                raise
        for number, _ in job["previous"]:
            if number not in meta.get("pending_delete", []):
                meta.setdefault("pending_delete", []).append(number)
        meta.pop("report_message_id", None)
        if job["parts"]:
            meta["report_message_ids"] = [str(n) for n, _ in job["parts"]]
            meta["report_messages"] = job["messages"]
            meta["last_digest_at"] = m.now_utc().isoformat()
        else:
            for field in ("report_messages", "report_message_ids", "last_digest_at"):
                meta.pop(field, None)
        for key in job["keys"]:
            if key in state:
                state[key]["notified"] = "true"
        meta["report_signature"] = job["signature"]
        meta["report_format_version"] = "3"
        del meta["outbox"]
        m.save_state(config.state_path, state)
    if not meta.get("cleanup_after") or m.now_utc() >= m.parse_timestamp(meta["cleanup_after"]):
        cleanup(config, state)
    return changed


def retry(config):
    if config.dry_run:
        return
    meta = m.load_state(config.state_path).get("__monitor__", {})
    if not isinstance(meta, dict) or not (meta.get("outbox") or meta.get("pending_delete")):
        return
    with config.state_path.with_suffix(config.state_path.suffix + ".lock").open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = m.load_state(config.state_path)
        if "__monitor__" in state:
            changed = flush(config, state)
            if changed:
                logging.info("Report delivery resumed: project=%s parts=%d", config.project_name, changed)
