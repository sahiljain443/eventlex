"""Synthetic telemetry for the no-cloud demo.

``eventlex demo load`` fills ``demo.events`` (read by the Postgres JSON adapter) with seven days of
plausible identity-provider and cloud audit events across three assets, and registers those assets
in the ontology so census / profile / knowledge-import / re-verify have something real to measure.
Everything is generated; no value comes from a real system. Identities use ``example.com`` and
addresses come from the RFC 5737 documentation ranges.
"""

from __future__ import annotations

import json
import os
import random
from datetime import UTC, datetime, timedelta
from typing import Any

from eventlex import db

TABLE = "demo.events"

_USERS = [f"user{i:02d}@example.com" for i in range(1, 41)]
_COUNTRIES = ["United States", "Canada", "Germany", "India", "Brazil", "Japan", "Australia", "France"]
_COUNTRY_CODES = ["US", "CA", "DE", "IN", "BR", "JP", "AU", "FR"]
_UAS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) Mobile/15E148",
    "okta-sdk-python/2.9.0",
]


def _ip(rng: random.Random) -> str:
    net = rng.choice(["192.0.2", "198.51.100", "203.0.113"])
    return f"{net}.{rng.randint(1, 254)}"


def _okta_event(rng: random.Random, when: datetime) -> dict[str, Any]:
    roll = rng.random()
    if roll < 0.62:
        etype, outcome = "user.session.start", ("SUCCESS" if rng.random() < 0.9 else "FAILURE")
    elif roll < 0.78:
        etype, outcome = "user.authentication.auth_via_mfa", "SUCCESS"
    elif roll < 0.86:
        etype, outcome = "user.session.end", "SUCCESS"
    elif roll < 0.91:
        etype, outcome = "app.oauth2.token.grant", "SUCCESS"
    elif roll < 0.95:
        etype, outcome = "user.mfa.factor.update", "SUCCESS"
    elif roll < 0.97:
        etype, outcome = "user.account.update_password", "SUCCESS"
    elif roll < 0.985:
        etype, outcome = "user.account.lock", "SUCCESS"
    elif roll < 0.995:
        etype, outcome = "group.user_membership.add", "SUCCESS"
    else:
        etype, outcome = "user.account.privilege.grant", "SUCCESS"
    i = rng.randrange(len(_COUNTRIES))
    user = rng.choice(_USERS)
    return {
        "eventType": etype,
        "published": when.isoformat().replace("+00:00", "Z"),
        "actor": {
            "id": f"00u{abs(hash(user)) % 10**9:09d}",
            "alternateId": user,
            "displayName": user.split("@")[0].title(),
            "type": "User",
        },
        "client": {
            "ipAddress": _ip(rng),
            "userAgent": {"rawUserAgent": rng.choice(_UAS), "os": "Mac OS X", "browser": "SAFARI"},
            "geographicalContext": {"country": _COUNTRIES[i], "city": "Springfield", "state": "State"},
        },
        "outcome": {"result": outcome, "reason": None if outcome == "SUCCESS" else "INVALID_CREDENTIALS"},
        "authenticationContext": {"externalSessionId": f"idx{rng.getrandbits(48):012x}"},
        "target": [
            {"id": f"0oa{rng.getrandbits(36):09x}", "type": "AppInstance", "alternateId": "Example App"}
        ]
        if etype.startswith("app.")
        else [],
        "uuid": f"{rng.getrandbits(32):08x}-{rng.getrandbits(16):04x}-4{rng.getrandbits(12):03x}-8{rng.getrandbits(12):03x}-{rng.getrandbits(48):012x}",
    }


def _auth0_event(rng: random.Random, when: datetime) -> dict[str, Any]:
    roll = rng.random()
    if roll < 0.60:
        t = "s"
    elif roll < 0.76:
        t = "f"
    elif roll < 0.82:
        t = "fp"
    elif roll < 0.86:
        t = "fu"
    elif roll < 0.92:
        t = "seacft"
    elif roll < 0.95:
        t = "sapi"
    elif roll < 0.975:
        t = "scp"
    elif roll < 0.99:
        t = "gd_auth_succeed"
    else:
        t = "limit_wc"
    user = rng.choice(_USERS)
    i = rng.randrange(len(_COUNTRY_CODES))
    return {
        "data": {
            "type": t,
            "date": when.isoformat().replace("+00:00", "Z"),
            "user_name": user,
            "user_id": f"auth0|{abs(hash(user)) % 10**12:012d}",
            "ip": _ip(rng),
            "user_agent": rng.choice(_UAS),
            "client_name": rng.choice(["web-app", "mobile-app", "partner-portal"]),
            "connection": rng.choice(["Username-Password-Authentication", "google-oauth2"]),
            "location_info": {"country_code": _COUNTRY_CODES[i], "country_name": _COUNTRIES[i]},
            "details": {"session_id": f"sess_{rng.getrandbits(40):010x}"},
        }
    }


def _cloudtrail_event(rng: random.Random, when: datetime) -> dict[str, Any]:
    roll = rng.random()
    if roll < 0.50:
        name, src = "AssumeRole", "sts.amazonaws.com"
    elif roll < 0.70:
        name, src = "GetSecretValue", "secretsmanager.amazonaws.com"
    elif roll < 0.85:
        name, src = "ConsoleLogin", "signin.amazonaws.com"
    elif roll < 0.93:
        name, src = "PutBucketPolicy", "s3.amazonaws.com"
    elif roll < 0.97:
        name, src = "CreateAccessKey", "iam.amazonaws.com"
    elif roll < 0.99:
        name, src = "AttachUserPolicy", "iam.amazonaws.com"
    else:
        name, src = "StopLogging", "cloudtrail.amazonaws.com"
    user = rng.choice(_USERS).split("@")[0]
    account = "123456789012"
    return {
        "eventVersion": "1.09",
        "eventTime": when.isoformat().replace("+00:00", "Z"),
        "eventSource": src,
        "eventName": name,
        "awsRegion": rng.choice(["us-east-1", "eu-west-1"]),
        "sourceIPAddress": _ip(rng),
        "userAgent": rng.choice(["aws-cli/2.15.0", "console.amazonaws.com", "Boto3/1.36.0"]),
        "userIdentity": {
            "type": "IAMUser",
            "userName": user,
            "arn": f"arn:aws:iam::{account}:user/{user}",
            "accountId": account,
        },
        "recipientAccountId": account,
        "errorCode": "AccessDenied" if rng.random() < 0.05 else None,
        "eventID": f"{rng.getrandbits(32):08x}-{rng.getrandbits(16):04x}-4{rng.getrandbits(12):03x}-8{rng.getrandbits(12):03x}-{rng.getrandbits(48):012x}",
    }


ASSETS = [
    {
        "scope": "idp_okta",
        "family": "system:log",
        "gen": _okta_event,
        "realm": "internal",
        "description": "Workforce identity provider system log (synthetic)",
    },
    {
        "scope": "idp_auth0",
        "family": "auth0:logs",
        "gen": _auth0_event,
        "realm": "external",
        "description": "Customer identity provider log stream (synthetic)",
    },
    {
        "scope": "cloudtrail",
        "family": "aws:cloudtrail",
        "gen": _cloudtrail_event,
        "realm": "internal",
        "description": "Cloud management-plane audit trail (synthetic)",
    },
]


async def load_demo_data(*, rows: int = 3000, days: int = 7, seed: int = 7) -> dict[str, Any]:
    rng = random.Random(seed)  # noqa: S311 — synthetic demo data, not security material
    now = datetime.now(UTC)
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"""
            CREATE SCHEMA IF NOT EXISTS demo;
            CREATE TABLE IF NOT EXISTS {TABLE} (
                event_id    BIGSERIAL PRIMARY KEY,
                source_name TEXT NOT NULL,
                family      TEXT,
                event_time  TIMESTAMPTZ NOT NULL,
                raw         JSONB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_demo_events_source_time ON {TABLE} (source_name, event_time DESC);
            TRUNCATE {TABLE};
            """
        )
        counts: dict[str, int] = {}
        for spec in ASSETS:
            n = rows if spec["scope"] != "cloudtrail" else max(rows // 3, 50)
            batch = []
            for _ in range(n):
                # weekday-heavy: workforce sources go quiet at weekends
                when = now - timedelta(seconds=rng.random() * days * 86400)
                if when.weekday() >= 5 and rng.random() < 0.6:
                    continue
                batch.append((spec["scope"], spec["family"], when, json.dumps(spec["gen"](rng, when))))
            await conn.executemany(
                f"INSERT INTO {TABLE} (source_name, family, event_time, raw) VALUES ($1, $2, $3, $4::jsonb)",  # noqa: S608 — constant table
                batch,
            )
            counts[spec["scope"]] = len(batch)
        # register the assets so discovery can plan them
        for spec in ASSETS:
            await conn.execute(
                """
                INSERT INTO ontology.identity_realms (realm_key, description) VALUES ($1, $1) ON CONFLICT DO NOTHING
                """,
                spec["realm"],
            )
            await conn.execute(
                """
                INSERT INTO ontology.telemetry_assets
                    (asset_id, source, scope, registry_status, selector, family_key, identity_realm, sensitivity,
                     profile_priority, tags, profile_notes)
                VALUES ($1, 'postgres_json', $2, 'registered', $2, 'family', $3, 'low', 1, ARRAY['demo'],
                        jsonb_build_object('description', $4::text))
                ON CONFLICT (asset_id) DO UPDATE SET registry_status = 'registered', selector = EXCLUDED.selector,
                    family_key = 'family', identity_realm = EXCLUDED.identity_realm, sensitivity = 'low',
                    profile_priority = 1, updated_at = now()
                """,
                f"postgres_json:{spec['scope']}",
                spec["scope"],
                spec["realm"],
                spec["description"],
            )
    os.environ.setdefault("EVENTLEX_SOURCES", "postgres_json")
    return {
        "table": TABLE,
        "rows": counts,
        "assets": [f"postgres_json:{s['scope']}" for s in ASSETS],
        "days": days,
    }
