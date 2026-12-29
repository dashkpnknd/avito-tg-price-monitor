from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Sequence

from .monitor import Config, MonitorError, SheetSource, save_state


def registry_path(config: Config) -> Path:
    return config.state_path.parent / "projects.json"


def load_projects(config: Config) -> List[Dict[str, object]]:
    path = registry_path(config)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as error:
        raise MonitorError("Projects registry is not valid JSON") from error
    if isinstance(value, dict):
        value = value.get("projects", [])
    if not isinstance(value, list):
        raise MonitorError("Projects registry must contain a list")
    return [entry for entry in value if isinstance(entry, dict)]


def save_projects(config: Config, projects: Sequence[Dict[str, object]]) -> None:
    save_state(registry_path(config), {"projects": list(projects)})


def project_id(name: str, client_spreadsheet_id: str) -> str:
    payload = (name.strip() + "|" + client_spreadsheet_id.strip()).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def config_for_project(base: Config, project: Dict[str, object]) -> Config:
    for key in ("name", "client_spreadsheet_id", "autoload_spreadsheet_id", "avito_client_id", "avito_client_secret"):
        if not isinstance(project.get(key), str) or not project[key].strip():
            raise MonitorError("Incomplete project registry entry")
    try:
        name = str(project["name"]).strip()
        client_sheet = str(project["client_spreadsheet_id"]).strip()
        autoload_sheet = str(project["autoload_spreadsheet_id"]).strip()
        client_id = str(project["avito_client_id"]).strip()
        client_secret = str(project["avito_client_secret"]).strip()
        delay_hours = int(project.get("delay_hours", 5))
        repeat_hours = int(project.get("notification_repeat_hours", base.notification_repeat.total_seconds() / 3600))
    except (KeyError, TypeError, ValueError) as error:
        raise MonitorError("Project registry contains an invalid project") from error
    if not all((name, client_sheet, autoload_sheet, client_id, client_secret)) or delay_hours <= 0 or repeat_hours <= 0:
        raise MonitorError("Project registry contains an incomplete project")
    identifier = str(project.get("id") or project_id(name, client_sheet))
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier):
        raise MonitorError("Invalid project identifier")
    # A registry restore must not revive a retired workbook. Keep the
    # original state key and scope each replacement to one exact feed pair.
    path = base.state_path.parent / "retired-client-sheets.json"
    if path.exists():
        redirects = json.loads(path.read_text(encoding="utf-8"))
        replacement = redirects.get(autoload_sheet, {}).get(client_sheet)
        if replacement:
            logging.warning("Retired client workbook replaced for %s", name)
            client_sheet = replacement
    client_tab_names = project.get("client_tab_names")
    autoload_tab_names = project.get("autoload_tab_names")
    if client_tab_names is not None and (not isinstance(client_tab_names, list) or not all(isinstance(tab, str) and tab.strip() for tab in client_tab_names)):
        raise MonitorError("Project registry contains invalid client tab names")
    if autoload_tab_names is not None and (not isinstance(autoload_tab_names, list) or not all(isinstance(tab, str) and tab.strip() for tab in autoload_tab_names)):
        raise MonitorError("Project registry contains invalid autoload tab names")
    # The existing price-to-Avito script's control table leaves its optional
    # sheet-name column blank, so it searches every price-bearing client tab.
    # Historical client_tab_names list categories for setup; using them as a
    # filter here made the monitor see fewer products than the source script.
    client_sources = (SheetSource("Все листы прайса", client_sheet, ""),)
    autoload_sources = (
        tuple(SheetSource(tab.strip(), autoload_sheet, "tab:" + tab.strip()) for tab in autoload_tab_names)
        if autoload_tab_names
        else (SheetSource("Все листы Avito", autoload_sheet, ""),)
    )
    return replace(
        base,
        project_name=name,
        client_sources=client_sources,
        client_spreadsheet_ids=(client_sheet,),
        autoload_sources=autoload_sources,
        autoload_spreadsheet_ids=(autoload_sheet,),
        avito_client_id=client_id,
        avito_client_secret=client_secret,
        state_path=base.state_path.parent / ("state-%s.json" % identifier),
        mismatch_grace=timedelta(hours=delay_hours),
        notification_repeat=timedelta(hours=repeat_hours),
        monitor_enabled=True,
    )


def all_project_configs(base: Config) -> List[Config]:
    configs = [base] if base.monitor_enabled else []
    for position, project in enumerate(load_projects(base), 1):
        try:
            candidate = config_for_project(base, project)
            if any(c.state_path == candidate.state_path for c in configs):
                raise MonitorError("Duplicate project identifier")
        except (MonitorError, ValueError, OSError, AttributeError, OverflowError):
            logging.error("Invalid project configuration at position %d", position)
            continue
        configs.append(candidate)
    return configs
