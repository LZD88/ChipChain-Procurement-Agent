"""Provision table-scoped users with an administrative connection during deployment only."""
from __future__ import annotations

import os
import re

from agent.mysql_storage import MySQLStorage

READ = "SELECT"
APPEND = "SELECT,INSERT"
MUTATE = "SELECT,INSERT,UPDATE"
ALL_ROWS = "SELECT,INSERT,UPDATE,DELETE"

PERMISSIONS = {
    "source": {
        "auth_sessions": READ, "app_capability_grants": READ, "app_users": "SELECT (username)",
        "chat_threads": READ, "session_display_messages": READ, "prompt_release_state": READ,
        "prompt_bundle_versions": READ, "online_failure_inbox": "SELECT,DELETE",
        "answer_feedback": "SELECT,UPDATE (state,revision,review_note,reviewed_by,source_run_id,failure_id)",
        "feedback_audit_events": "INSERT",
    },
    "release_source": {
        "auth_sessions": READ, "app_capability_grants": READ,
        "prompt_bundle_versions": APPEND, "prompt_release_state": MUTATE,
        "prompt_release_events": APPEND, "prompt_release_gates": APPEND,
        "prompt_management_audit": APPEND, "prompt_canary_guard_state": "SELECT,UPDATE",
        "prompt_request_samples": READ, "answer_feedback": READ,
    },
    "worker": {
        "evaluation_schema": READ, "prompt_bundle_versions": READ, "evaluation_suite_versions": READ,
        "evaluation_runs": "SELECT,UPDATE", "evaluation_cases": MUTATE, "evaluation_assertion_results": ALL_ROWS,
        "evaluation_workers": ALL_ROWS,
        "evaluation_audit_events": (
            "INSERT,SELECT (resource_type,resource_id,action,outcome,metadata_json,created_at,audit_id)"
        ),
    },
    "api": {
        "evaluation_schema": READ, "evaluation_workers": READ, "evaluation_assertion_results": READ,
        "evaluation_audit_events": APPEND, "evaluation_suite_versions": APPEND,
        "evaluation_cases": APPEND, "evaluation_failure_replays": APPEND,
        "evaluation_online_failures": ALL_ROWS, "evaluation_baselines": MUTATE,
        "evaluation_runs": MUTATE, "evaluation_task_keys": MUTATE,
        "evaluation_suite_governance": MUTATE, "evaluation_failures": MUTATE,
        "evaluation_annotations": MUTATE, "prompt_bundle_versions": APPEND,
    },
    "release": {
        "evaluation_schema": READ, "evaluation_runs": APPEND, "evaluation_suite_versions": APPEND,
        "evaluation_cases": READ, "evaluation_assertion_results": READ, "evaluation_audit_events": READ,
        "prompt_bundle_versions": APPEND, "prompt_management_audit": APPEND,
    },
}
PREFIXES = {"release_source": "RELEASE_SOURCE", "source": "EVALUATION_SOURCE", "worker": "EVALUATION_DB",
            "api": "EVALUATION_API_DB", "release": "EVALUATION_RELEASE_DB"}


async def grant(db: MySQLStorage, role: str, *, user: str, host: str, password: str) -> None:
    if (not re.fullmatch(r"[A-Za-z0-9_]{1,32}", user) or user.lower() in {"root", db.settings.user.lower()}
            or host not in {"localhost", "127.0.0.1", "%"} or not password):
        raise ValueError("Set a distinct, non-admin account and password for each database role")
    async with db.cursor() as cur:
        await cur.execute("CREATE USER IF NOT EXISTS %s@%s IDENTIFIED BY %s", (user, host, password))
        for name, privileges in PERMISSIONS[role].items():
            await cur.execute(f"GRANT {privileges} ON `{db.settings.database}`.`{name}` TO %s@%s", (user, host))


async def provision(db: MySQLStorage, *roles: str) -> None:
    host = os.getenv("EVALUATION_DB_ACCOUNT_HOST", "localhost")
    accounts = [(role, os.environ[PREFIXES[role] + "_USER"], os.environ[PREFIXES[role] + "_PASSWORD"])
                for role in roles]
    if len({user for _, user, _ in accounts}) != len(roles):
        raise ValueError("Evaluation roles must use separate accounts")
    for role, user, password in accounts:
        await grant(db, role, user=user, host=host, password=password)
