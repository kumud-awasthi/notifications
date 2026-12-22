"""Data access + access control for the Notification Hub app.

The app runs as its service principal. End-user identity comes from the
X-Forwarded-Email header injected by Databricks Apps; team access is decided by
the user's workspace/account group membership.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional

from databricks import sql
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.service.settings import Config as DestConfig, EmailConfig

REGISTRY = os.environ.get("NF_REGISTRY", "techm_rogers.notification_framework")
ADMIN_GROUP = os.environ.get("NF_ADMIN_GROUP", "admins")
WAREHOUSE_ID = os.environ.get("DATABRICKS_WAREHOUSE_ID", "")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
EMAIL_RE = re.compile(r"^[^@\s,;\"]+@[^@\s,;\"]+\.[^@\s,;\"]+$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
RESERVED_PARAMS = {"job_id", "run_id", "sent_at"}

_cfg = Config()
w = WorkspaceClient()


# ------------------------------------------------------------------ SQL helpers
def _conn():
    if not WAREHOUSE_ID:
        raise RuntimeError("DATABRICKS_WAREHOUSE_ID is not set - add the sql-warehouse app resource")
    return sql.connect(server_hostname=_cfg.host,
                       http_path=f"/sql/1.0/warehouses/{WAREHOUSE_ID}",
                       credentials_provider=lambda: _cfg.authenticate)


def query(stmt: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    with _conn() as c, c.cursor() as cur:
        cur.execute(stmt, params or {})
        if cur.description is None:
            return []
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# ------------------------------------------------------------------ validation
def validate_name(label: str, value: str) -> str:
    value = (value or "").strip().lower()
    if not NAME_RE.match(value):
        raise ValueError(f"{label} must be lowercase letters, digits, underscores (2-63 chars, start with a letter)")
    return value


def parse_emails(value: str, required: bool) -> List[str]:
    emails = [e.strip() for e in re.split(r"[,;]", value or "") if e.strip()]
    if required and not emails:
        raise ValueError("At least one destination email/DL is required")
    bad = [e for e in emails if not EMAIL_RE.match(e)]
    if bad:
        raise ValueError(f"Invalid email address(es): {', '.join(bad)}")
    return emails


def placeholders(*texts: str) -> List[str]:
    out: List[str] = []
    for t in texts:
        for p in PLACEHOLDER_RE.findall(t or ""):
            if p not in out:
                out.append(p)
    return out


# ------------------------------------------------------------------ identity
# Groups are resolved with the signed-in user's own token (user authorization,
# scope iam.current-user:read). The app service principal is not a workspace
# admin, so SCIM lookups made as the SP do not return other users' groups.
_GROUP_CACHE: Dict[str, tuple] = {}
_GROUP_TTL_SECONDS = 300


def load_user_groups(email: str, user_token: Optional[str]) -> tuple:
    """Resolve and cache the user's groups; call once per request from app.py."""
    groups: tuple = tuple()
    if user_token:
        uw = WorkspaceClient(host=_cfg.host, token=user_token, auth_type="pat")
        me = uw.current_user.me()
        if (me.user_name or "").lower() != (email or "").lower():
            raise PermissionError("Forwarded user token does not match the signed-in user")
        groups = tuple(sorted({g.display for g in (me.groups or []) if g.display}))
    elif EMAIL_RE.match(email or ""):  # fallback: SP lookup (works only if SP is workspace admin)
        users = list(w.users.list(filter=f'userName eq "{email}"', attributes="id,userName,groups"))
        if users and users[0].groups:
            groups = tuple(sorted({g.display for g in users[0].groups if g.display}))
    _GROUP_CACHE[email] = (time.time(), groups)
    return groups


def user_groups(email: str) -> tuple:
    cached = _GROUP_CACHE.get(email)
    if cached and time.time() - cached[0] < _GROUP_TTL_SECONDS:
        return cached[1]
    return load_user_groups(email, None)


def is_admin(email: str) -> bool:
    return ADMIN_GROUP in user_groups(email)


def group_exists(group_name: str) -> bool:
    safe = group_name.replace('"', "")
    return any(True for _ in w.groups.list(filter=f'displayName eq "{safe}"', attributes="id"))


# ------------------------------------------------------------------ teams
def list_teams_for(email: str) -> List[Dict[str, Any]]:
    teams = query(f"SELECT * FROM {REGISTRY}.teams ORDER BY team_name")
    if is_admin(email):
        return teams
    groups = set(user_groups(email))
    return [t for t in teams if t["group_name"] in groups]


def register_team(team_name: str, group_name: str, description: str, email: str, team_dl: str = "") -> None:
    team_name = validate_name("Team name", team_name)
    team_dl = ",".join(parse_emails(team_dl, required=True))
    group_name = (group_name or "").strip()
    if not group_name:
        raise ValueError("Group name is required")
    member = group_name in user_groups(email)
    if not is_admin(email) and not member:
        raise PermissionError(f"You must be a member of group '{group_name}' to register a team for it")
    if not member and not group_exists(group_name):
        raise ValueError(f"Group '{group_name}' does not exist in this workspace")
    existing = query(f"SELECT group_name FROM {REGISTRY}.teams WHERE team_name = :t", {"t": team_name})
    if existing:
        raise ValueError(f"Team '{team_name}' is already registered (group {existing[0]['group_name']})")
    query(f"""INSERT INTO {REGISTRY}.teams (team_name, group_name, team_dl, description, created_by, created_at)
              VALUES (:t, :g, :dl, :d, :u, current_timestamp())""",
          {"t": team_name, "g": group_name, "dl": team_dl, "d": description, "u": email})


def update_team_dl(team_name: str, team_dl: str, email: str) -> None:
    assert_team_access(team_name, email)
    team_dl = ",".join(parse_emails(team_dl, required=True))
    query(f"UPDATE {REGISTRY}.teams SET team_dl = :dl WHERE team_name = :t", {"dl": team_dl, "t": team_name})


def assert_team_access(team_name: str, email: str) -> None:
    if team_name not in {t["team_name"] for t in list_teams_for(email)}:
        raise PermissionError(f"You do not have access to team '{team_name}'")


# ------------------------------------------------------------------ templates
def list_templates(team_names: List[str]) -> List[Dict[str, Any]]:
    if not team_names:
        return []
    return [r for r in query(f"SELECT * FROM {REGISTRY}.templates ORDER BY team_name, template_name")
            if r["team_name"] in team_names]


def _sync_destination(template_id: str, to_list: List[str], cc_list: List[str],
                      existing_id: Optional[str]) -> Optional[str]:
    """Create/update a Databricks EMAIL notification destination used by job notifications."""
    name = f"nf-{template_id}"
    cfg = DestConfig(email=EmailConfig(addresses=to_list + cc_list))
    if existing_id:
        w.notification_destinations.update(id=existing_id, display_name=name, config=cfg)
        return existing_id
    return w.notification_destinations.create(display_name=name, config=cfg).id


def upsert_template(form: Dict[str, Any], email: str) -> Dict[str, Any]:
    team = form["team_name"]
    assert_team_access(team, email)
    tname = validate_name("Template name", form["template_name"])
    template_id = f"{team}.{tname}"
    method = form["delivery_method"].upper()
    if method not in ("SMTP", "GRAPH"):
        raise ValueError("Delivery method must be SMTP or GRAPH")
    if not form["subject_template"].strip() or not form["body_template"].strip():
        raise ValueError("Subject and body are required")
    to_list = parse_emails(form["to_dl"], required=True)
    cc_list = parse_emails(form.get("cc_dl", ""), required=False)
    sender = ""  # all teams send from the shared job-communications mailbox

    current = query(f"SELECT notification_destination_id FROM {REGISTRY}.templates WHERE template_id = :id",
                    {"id": template_id})
    dest_id, warning = (current[0]["notification_destination_id"] if current else None), None
    if form.get("sync_destination", True):
        try:
            dest_id = _sync_destination(template_id, to_list, cc_list, dest_id)
        except Exception as e:  # SP may lack workspace-admin rights for destinations
            warning = f"Template saved, but the job notification destination could not be synced: {e}"

    query(f"""
        MERGE INTO {REGISTRY}.templates AS t
        USING (SELECT :id AS template_id) AS s ON t.template_id = s.template_id
        WHEN MATCHED THEN UPDATE SET
          description = :descr, subject_template = :subj, body_template = :body,
          delivery_method = :method, to_dl = :to_dl, cc_dl = :cc_dl, sender = :sender,
          notification_destination_id = :dest, is_active = :active,
          version = coalesce(t.version, 0) + 1, updated_by = :u, updated_at = current_timestamp()
        WHEN NOT MATCHED THEN INSERT (template_id, team_name, template_name, description, subject_template,
          body_template, delivery_method, to_dl, cc_dl, sender, notification_destination_id, is_active,
          version, updated_by, updated_at)
        VALUES (:id, :team, :tname, :descr, :subj, :body, :method, :to_dl, :cc_dl, :sender, :dest, :active,
          1, :u, current_timestamp())
    """, {"id": template_id, "team": team, "tname": tname, "descr": form.get("description", ""),
          "subj": form["subject_template"], "body": form["body_template"], "method": method,
          "to_dl": ",".join(to_list), "cc_dl": ",".join(cc_list), "sender": sender or None,
          "dest": dest_id, "active": bool(form.get("is_active", True)), "u": email})
    return {"template_id": template_id, "notification_destination_id": dest_id, "warning": warning}


def set_template_active(template_id: str, active: bool, email: str) -> None:
    rows = query(f"SELECT team_name FROM {REGISTRY}.templates WHERE template_id = :id", {"id": template_id})
    if not rows:
        raise ValueError(f"Template {template_id} not found")
    assert_team_access(rows[0]["team_name"], email)
    query(f"""UPDATE {REGISTRY}.templates SET is_active = :a, updated_by = :u, updated_at = current_timestamp()
              WHERE template_id = :id""", {"a": active, "u": email, "id": template_id})


def recent_sends(team_names: List[str], limit: int = 200) -> List[Dict[str, Any]]:
    if not team_names:
        return []
    rows = query(f"SELECT * FROM {REGISTRY}.send_log ORDER BY sent_at DESC LIMIT {int(limit) * 5}")
    return [r for r in rows if r["team_name"] in team_names][:limit]
