from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import timedelta

from .admin_bot import AdminBot
from .delivery import retry
from .monitor import Config, Monitor, MonitorError, load_state, now_utc, parse_timestamp
from .projects import all_project_configs


class SafeFormatter(logging.Formatter):
    def format(self, record):
        value = super().format(record)
        value = re.sub(r"https?://\S+", "<url>", value, flags=re.I)
        return re.sub(r"\d{6,}:[a-zA-Z0-9_-]{20,}", "<redacted>", value)


def report_error(action, error, project=""):
    # Never render an arbitrary external exception or its chain.
    detail = str(error)[:160] if isinstance(error, MonitorError) else type(error).__name__
    logging.error("%s %s: %s", action, project, detail)


def admin_loop(bot):
    while True:
        try:
            bot.process_updates()
        except Exception as error:
            report_error("Admin poll failed", error)
        time.sleep(2)


def retry_loop(config):
    while True:
        try:
            for project in all_project_configs(config):
                try:
                    retry(project)
                except Exception as error:
                    report_error("Delivery retry failed", error, project.project_name)
        except Exception as error:
            report_error("Delivery registry unavailable", error)
        time.sleep(30)


def next_start(start, finished, interval):
    """Fixed cadence without overlap or catch-up storms."""
    return max(start + interval, finished)


def startup_delay(config):
    # Replacing a container must not itself trigger another price check.
    if config.dry_run:
        return 0
    projects = all_project_configs(config)
    if not projects:
        return 0
    meta = load_state(projects[0].state_path).get("__monitor__", {})
    checked = meta.get("last_started_at") or meta.get("last_checked_at")
    if not checked:
        return 0
    due = parse_timestamp(checked) + timedelta(minutes=config.check_interval_minutes)
    return min(config.check_interval_minutes * 60, max(0, (due - now_utc()).total_seconds()))


def main():
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), handlers=[handler], force=True)
    config = Config.from_environment()
    bot = AdminBot(config)
    if bot.enabled:
        threading.Thread(target=admin_loop, args=(bot,), name="admin", daemon=True).start()
    if not config.dry_run:
        threading.Thread(target=retry_loop, args=(config,), name="delivery", daemon=True).start()
    interval = config.check_interval_minutes * 60
    try:
        delay = startup_delay(config)
    except Exception as error:
        report_error("Startup state unavailable", error)
        delay = 0
    logging.info("Price monitor ready; interval=%ds next_cycle_in=%ds dry_run=%s", interval, delay, config.dry_run)
    time.sleep(delay)
    while True:
        start = time.monotonic()
        try:
            projects = all_project_configs(config)
        except Exception as error:
            report_error("Registry unavailable", error)
            time.sleep(60)
            continue
        for project in projects:
            try:
                result = Monitor(project).run_once()
                logging.info(
                    "Check completed: project=%s client=%s autoload=%s active_avito=%s issues=%s alerts=%s resolved=%s",
                    project.project_name, result.client_products, result.autoload_rows, result.active_avito_items,
                    result.issues, result.alerts_sent, result.resolved_sent,
                )
            except Exception as error:
                report_error("Project check failed", error, project.project_name)
        finished = time.monotonic()
        delay = next_start(start, finished, interval) - finished
        logging.info("Cycle completed: projects=%d duration=%ds next_in=%ds", len(projects), finished-start, delay)
        time.sleep(delay)


if __name__ == "__main__":
    main()
