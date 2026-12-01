#!/usr/bin/env python3
"""SQLite storage and incremental sync engine for NodeSeek DM Archive."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    site TEXT NOT NULL DEFAULT 'ns',
    owner_uid INTEGER NOT NULL,
    owner_name TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (site, owner_uid)
);

CREATE TABLE IF NOT EXISTS conversations (
    site TEXT NOT NULL DEFAULT 'ns',
    owner_uid INTEGER NOT NULL,
    peer_uid INTEGER NOT NULL,
    peer_name TEXT NOT NULL DEFAULT '',
    remark TEXT NOT NULL DEFAULT '',
    last_message_id INTEGER NOT NULL DEFAULT 0,
    last_message_content TEXT NOT NULL DEFAULT '',
    last_message_at TEXT NOT NULL DEFAULT '',
    last_sender_id INTEGER NOT NULL DEFAULT 0,
    in_live_list INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_synced_at TEXT NOT NULL,
    PRIMARY KEY (site, owner_uid, peer_uid)
);

CREATE TABLE IF NOT EXISTS messages (
    site TEXT NOT NULL DEFAULT 'ns',
    owner_uid INTEGER NOT NULL,
    peer_uid INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    viewed INTEGER,
    raw_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL,
    PRIMARY KEY (site, owner_uid, message_id)
);

CREATE INDEX IF NOT EXISTS idx_conversations_order
    ON conversations (site, owner_uid, last_message_at DESC, last_message_id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_thread
    ON messages (site, owner_uid, peer_uid, created_at ASC, message_id ASC);

CREATE INDEX IF NOT EXISTS idx_messages_peer_id
    ON messages (site, owner_uid, peer_uid, message_id DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _to_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _to_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val)


def normalize_site(site: Any) -> str:
    s = _to_str(site, "ns").strip().lower()
    return s if s in ("ns", "df") else "ns"


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _participants_match(owner_uid: int, peer_uid: int, sender_id: int, receiver_id: int) -> bool:
    if sender_id <= 0 or receiver_id <= 0:
        return False
    if owner_uid == peer_uid:
        return sender_id == owner_uid and receiver_id == owner_uid
    return {sender_id, receiver_id} == {owner_uid, peer_uid}


class ArchiveDB:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        conn = self.connect()
        try:
            with conn:
                conn.executescript(SCHEMA_SQL)
        finally:
            conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _touch_account(
        self,
        conn: sqlite3.Connection,
        site: str,
        owner_uid: int,
        owner_name: str,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO accounts (site, owner_uid, owner_name, last_sync_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(site, owner_uid) DO UPDATE SET
                owner_name = CASE
                    WHEN excluded.owner_name != '' THEN excluded.owner_name
                    ELSE accounts.owner_name
                END,
                last_sync_at = excluded.last_sync_at
            """,
            (site, owner_uid, owner_name.strip(), now),
        )

    def resolve_owner_uid(self, site: str = "ns", owner_uid: Optional[int] = None) -> Optional[int]:
        site = normalize_site(site)
        if owner_uid and owner_uid > 0:
            return owner_uid
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT owner_uid FROM accounts
                WHERE site = ?
                ORDER BY last_sync_at DESC, owner_uid ASC
                LIMIT 1
                """,
                (site,),
            ).fetchone()
            if row:
                return int(row["owner_uid"])
            row = conn.execute(
                """
                SELECT owner_uid FROM conversations
                WHERE site = ?
                ORDER BY last_synced_at DESC
                LIMIT 1
                """,
                (site,),
            ).fetchone()
            return int(row["owner_uid"]) if row else None
        finally:
            conn.close()

    def sync_list(
        self,
        owner_uid: int,
        items: List[Dict[str, Any]],
        site: str = "ns",
        owner_name: str = "",
        live_complete: bool = True,
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner_uid = _to_int(owner_uid, 0)
        if owner_uid <= 0:
            raise ValueError("owner_uid must be a positive integer")
        if not isinstance(items, list):
            raise ValueError("items must be a list")

        now = utc_now_iso()
        seen_peers: List[int] = []
        peers_needing_sync: List[int] = []
        upserted = 0
        incoming_max_id = 0

        conn = self.connect()
        try:
            with conn:
                self._touch_account(conn, site, owner_uid, owner_name, now)

                live_max_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(last_message_id), 0) AS max_id
                    FROM conversations
                    WHERE site = ? AND owner_uid = ? AND in_live_list = 1
                    """,
                    (site, owner_uid),
                ).fetchone()
                db_live_max_id = int(live_max_row["max_id"])

                # Validate every item's participants belong to owner_uid before writing
                parsed_items: List[Dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    sender_id = _to_int(item.get("sender_id"), 0)
                    receiver_id = _to_int(item.get("receiver_id"), 0)
                    if sender_id <= 0 or receiver_id <= 0:
                        continue
                    if sender_id != owner_uid and receiver_id != owner_uid:
                        raise ValueError(
                            f"List item participants ({sender_id}, {receiver_id}) do not match owner_uid {owner_uid}"
                        )
                    if sender_id == owner_uid:
                        peer_uid = receiver_id
                        peer_name = _to_str(item.get("receiver_name") or item.get("member_name") or "").strip()
                        inferred_owner_name = _to_str(item.get("sender_name") or "").strip()
                    else:
                        peer_uid = sender_id
                        peer_name = _to_str(item.get("sender_name") or item.get("member_name") or "").strip()
                        inferred_owner_name = _to_str(item.get("receiver_name") or "").strip()

                    msg_id = _to_int(item.get("max_id") or item.get("message_id") or item.get("id"), 0)
                    if msg_id > incoming_max_id:
                        incoming_max_id = msg_id

                    parsed_items.append(
                        {
                            "sender_id": sender_id,
                            "peer_uid": peer_uid,
                            "peer_name": peer_name,
                            "inferred_owner_name": inferred_owner_name,
                            "msg_id": msg_id,
                            "content": _to_str(item.get("content"), ""),
                            "created_at": _to_str(item.get("created_at"), ""),
                        }
                    )

                is_stale_snapshot = (
                    incoming_max_id > 0 and db_live_max_id > 0 and incoming_max_id < db_live_max_id
                )

                for entry in parsed_items:
                    peer_uid = entry["peer_uid"]
                    peer_name = entry["peer_name"]
                    msg_id = entry["msg_id"]
                    content = entry["content"]
                    created_at = entry["created_at"]
                    sender_id = entry["sender_id"]

                    if entry["inferred_owner_name"] and not owner_name:
                        owner_name = entry["inferred_owner_name"]
                        self._touch_account(conn, site, owner_uid, owner_name, now)

                    if peer_uid not in seen_peers:
                        seen_peers.append(peer_uid)

                    existing = conn.execute(
                        """
                        SELECT last_message_id, last_message_at, message_count, peer_name
                        FROM conversations
                        WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                        """,
                        (site, owner_uid, peer_uid),
                    ).fetchone()

                    stored_msg_stats = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt, COALESCE(MAX(message_id), 0) AS max_id,
                               COALESCE(MAX(created_at), '') AS max_at
                        FROM messages
                        WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                        """,
                        (site, owner_uid, peer_uid),
                    ).fetchone()

                    stored_cnt = int(stored_msg_stats["cnt"])
                    stored_max_id = int(stored_msg_stats["max_id"])
                    stored_max_at = str(stored_msg_stats["max_at"])

                    needs_sync = (
                        stored_cnt == 0
                        or (msg_id > 0 and msg_id > stored_max_id)
                        or (msg_id == 0 and created_at != "" and created_at > stored_max_at)
                    )
                    if needs_sync and peer_uid not in peers_needing_sync:
                        peers_needing_sync.append(peer_uid)

                    if existing is None:
                        conn.execute(
                            """
                            INSERT INTO conversations (
                                site, owner_uid, peer_uid, peer_name, remark,
                                last_message_id, last_message_content, last_message_at,
                                last_sender_id, in_live_list, message_count,
                                first_seen_at, last_synced_at
                            ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                site,
                                owner_uid,
                                peer_uid,
                                peer_name,
                                msg_id,
                                content,
                                created_at,
                                sender_id,
                                0 if is_stale_snapshot else 1,
                                stored_cnt,
                                now,
                                now,
                            ),
                        )
                    else:
                        existing_last_id = int(existing["last_message_id"])
                        existing_last_at = str(existing["last_message_at"])
                        # Strict monotonic progression: never let a lower message_id overwrite a higher one
                        is_newer = (
                            (msg_id > 0 and msg_id > existing_last_id)
                            or (msg_id == 0 and existing_last_id == 0 and created_at != "" and created_at > existing_last_at)
                        )
                        conn.execute(
                            """
                            UPDATE conversations
                            SET peer_name = CASE WHEN ? != '' THEN ? ELSE peer_name END,
                                last_message_id = CASE WHEN ? THEN ? ELSE last_message_id END,
                                last_message_content = CASE WHEN ? THEN ? ELSE last_message_content END,
                                last_message_at = CASE WHEN ? THEN ? ELSE last_message_at END,
                                last_sender_id = CASE WHEN ? THEN ? ELSE last_sender_id END,
                                in_live_list = CASE WHEN ? THEN in_live_list ELSE 1 END,
                                message_count = ?,
                                last_synced_at = ?
                            WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                            """,
                            (
                                peer_name,
                                peer_name,
                                1 if is_newer else 0,
                                msg_id,
                                1 if is_newer else 0,
                                content,
                                1 if is_newer else 0,
                                created_at,
                                1 if is_newer else 0,
                                sender_id,
                                1 if is_stale_snapshot else 0,
                                stored_cnt,
                                now,
                                site,
                                owner_uid,
                                peer_uid,
                            ),
                        )
                    upserted += 1

                if live_complete and not is_stale_snapshot:
                    if seen_peers:
                        placeholders = ",".join("?" for _ in seen_peers)
                        conn.execute(
                            f"""
                            UPDATE conversations
                            SET in_live_list = 0
                            WHERE site = ? AND owner_uid = ?
                              AND peer_uid NOT IN ({placeholders})
                            """,
                            [site, owner_uid, *seen_peers],
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE conversations
                            SET in_live_list = 0
                            WHERE site = ? AND owner_uid = ?
                            """,
                            (site, owner_uid),
                        )

                # Self-healing recovery: also queue previously failed/unsynced archived peers
                # (whose thread download failed before they were pushed out of the live list).
                recovery_rows = conn.execute(
                    """
                    SELECT c.peer_uid
                    FROM conversations c
                    LEFT JOIN (
                        SELECT peer_uid, COUNT(*) AS cnt, COALESCE(MAX(message_id), 0) AS max_id
                        FROM messages
                        WHERE site = ? AND owner_uid = ?
                        GROUP BY peer_uid
                    ) m ON m.peer_uid = c.peer_uid
                    WHERE c.site = ? AND c.owner_uid = ?
                      AND (
                          COALESCE(m.cnt, 0) = 0
                          OR (c.last_message_id > 0 AND c.last_message_id > COALESCE(m.max_id, 0))
                      )
                    ORDER BY c.last_message_at DESC, c.last_message_id DESC
                    LIMIT 15
                    """,
                    (site, owner_uid, site, owner_uid),
                ).fetchall()
                for rr in recovery_rows:
                    p = int(rr["peer_uid"])
                    if p not in peers_needing_sync:
                        peers_needing_sync.append(p)
        finally:
            conn.close()

        return {
            "ok": True,
            "site": site,
            "owner_uid": owner_uid,
            "processed": upserted,
            "live_count": len(seen_peers),
            "stale_snapshot": is_stale_snapshot,
            "peers_needing_sync": peers_needing_sync,
            "synced_at": now,
        }

    def sync_thread(
        self,
        owner_uid: int,
        peer_uid: int,
        messages: List[Dict[str, Any]],
        site: str = "ns",
        peer_name: str = "",
        owner_name: str = "",
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner_uid = _to_int(owner_uid, 0)
        peer_uid = _to_int(peer_uid, 0)
        if owner_uid <= 0 or peer_uid <= 0:
            raise ValueError("owner_uid and peer_uid must be positive integers")
        if not isinstance(messages, list):
            raise ValueError("messages must be a list")

        now = utc_now_iso()
        peer_name = _to_str(peer_name, "").strip()
        inserted = 0
        updated = 0

        # Validate participants strictly before opening a write transaction
        validated_msgs: List[Dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            msg_id = _to_int(msg.get("id") or msg.get("message_id"), 0)
            if msg_id <= 0:
                continue
            sender_id = _to_int(msg.get("sender_id"), 0)
            receiver_id = _to_int(msg.get("receiver_id"), 0)
            if not _participants_match(owner_uid, peer_uid, sender_id, receiver_id):
                raise ValueError(
                    f"Message #{msg_id} participants ({sender_id}->{receiver_id}) do not match owner={owner_uid}, peer={peer_uid}"
                )
            validated_msgs.append(
                {
                    "msg_id": msg_id,
                    "sender_id": sender_id,
                    "receiver_id": receiver_id,
                    "content": _to_str(msg.get("content"), ""),
                    "created_at": _to_str(msg.get("created_at"), ""),
                    "viewed": None if msg.get("viewed") is None else (1 if msg.get("viewed") else 0),
                    "raw_json": json.dumps(msg, ensure_ascii=False, separators=(",", ":")),
                    "sender_name": _to_str(msg.get("sender_name"), "").strip(),
                    "receiver_name": _to_str(msg.get("receiver_name"), "").strip(),
                }
            )

        conn = self.connect()
        try:
            with conn:
                self._touch_account(conn, site, owner_uid, owner_name, now)

                existing_rows = {
                    int(r["message_id"]): int(r["peer_uid"])
                    for r in conn.execute(
                        """
                        SELECT message_id, peer_uid FROM messages
                        WHERE site = ? AND owner_uid = ?
                        """,
                        (site, owner_uid),
                    ).fetchall()
                }

                for m in validated_msgs:
                    msg_id = m["msg_id"]
                    if msg_id in existing_rows and existing_rows[msg_id] != peer_uid:
                        raise ValueError(
                            f"Message #{msg_id} already belongs to peer_uid={existing_rows[msg_id]}, refusing to reassign to {peer_uid}"
                        )

                    if not peer_name:
                        if m["sender_id"] == peer_uid and m["sender_name"]:
                            peer_name = m["sender_name"]
                        elif m["receiver_id"] == peer_uid and m["receiver_name"]:
                            peer_name = m["receiver_name"]

                    conn.execute(
                        """
                        INSERT INTO messages (
                            site, owner_uid, peer_uid, message_id,
                            sender_id, receiver_id, content, created_at,
                            viewed, raw_json, synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(site, owner_uid, message_id) DO UPDATE SET
                            content = CASE WHEN excluded.content != '' THEN excluded.content ELSE messages.content END,
                            created_at = CASE WHEN excluded.created_at != '' THEN excluded.created_at ELSE messages.created_at END,
                            viewed = COALESCE(excluded.viewed, messages.viewed),
                            raw_json = excluded.raw_json,
                            synced_at = excluded.synced_at
                        WHERE messages.peer_uid = excluded.peer_uid
                        """,
                        (
                            site,
                            owner_uid,
                            peer_uid,
                            msg_id,
                            m["sender_id"],
                            m["receiver_id"],
                            m["content"],
                            m["created_at"],
                            m["viewed"],
                            m["raw_json"],
                            now,
                        ),
                    )
                    if msg_id in existing_rows:
                        updated += 1
                    else:
                        inserted += 1
                        existing_rows[msg_id] = peer_uid

                total_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM messages
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                    """,
                    (site, owner_uid, peer_uid),
                ).fetchone()
                total_messages = int(total_row["cnt"])

                latest = conn.execute(
                    """
                    SELECT message_id, sender_id, content, created_at
                    FROM messages
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                    ORDER BY message_id DESC, created_at DESC
                    LIMIT 1
                    """,
                    (site, owner_uid, peer_uid),
                ).fetchone()

                if total_messages > 0 and latest is not None:
                    last_id = int(latest["message_id"])
                    last_sender = int(latest["sender_id"])
                    last_content = str(latest["content"])
                    last_at = str(latest["created_at"])

                    # Never roll back a newer conversation preview (higher last_message_id) with an older thread snapshot
                    conn.execute(
                        """
                        INSERT INTO conversations (
                            site, owner_uid, peer_uid, peer_name, remark,
                            last_message_id, last_message_content, last_message_at,
                            last_sender_id, in_live_list, message_count,
                            first_seen_at, last_synced_at
                        ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 0, ?, ?, ?)
                        ON CONFLICT(site, owner_uid, peer_uid) DO UPDATE SET
                            peer_name = CASE WHEN excluded.peer_name != '' THEN excluded.peer_name ELSE conversations.peer_name END,
                            last_message_id = CASE WHEN excluded.last_message_id >= conversations.last_message_id THEN excluded.last_message_id ELSE conversations.last_message_id END,
                            last_message_content = CASE WHEN excluded.last_message_id >= conversations.last_message_id THEN excluded.last_message_content ELSE conversations.last_message_content END,
                            last_message_at = CASE WHEN excluded.last_message_id >= conversations.last_message_id THEN excluded.last_message_at ELSE conversations.last_message_at END,
                            last_sender_id = CASE WHEN excluded.last_message_id >= conversations.last_message_id THEN excluded.last_sender_id ELSE conversations.last_sender_id END,
                            message_count = excluded.message_count,
                            last_synced_at = excluded.last_synced_at
                        """,
                        (
                            site,
                            owner_uid,
                            peer_uid,
                            peer_name,
                            last_id,
                            last_content,
                            last_at,
                            last_sender,
                            total_messages,
                            now,
                            now,
                        ),
                    )
                elif peer_name:
                    conn.execute(
                        """
                        UPDATE conversations
                        SET peer_name = ?, last_synced_at = ?
                        WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                        """,
                        (peer_name, now, site, owner_uid, peer_uid),
                    )
        finally:
            conn.close()

        return {
            "ok": True,
            "site": site,
            "owner_uid": owner_uid,
            "peer_uid": peer_uid,
            "peer_name": peer_name,
            "inserted": inserted,
            "updated": updated,
            "total_messages": total_messages,
            "synced_at": now,
        }

    def update_remark(
        self,
        peer_uid: int,
        remark: str,
        site: str = "ns",
        owner_uid: Optional[int] = None,
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner = self.resolve_owner_uid(site, owner_uid)
        if not owner:
            raise LookupError("No archived account found")
        peer_uid = _to_int(peer_uid, 0)
        if peer_uid <= 0:
            raise ValueError("peer_uid must be positive")
        remark = _to_str(remark, "").strip()[:200]
        conn = self.connect()
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE conversations
                    SET remark = ?
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                    """,
                    (remark, site, owner, peer_uid),
                )
                if cur.rowcount == 0:
                    raise LookupError("Conversation not found")
        finally:
            conn.close()
        return {"ok": True, "site": site, "owner_uid": owner, "peer_uid": peer_uid, "remark": remark}

    def get_stats(self, site: str = "ns", owner_uid: Optional[int] = None) -> Dict[str, Any]:
        site = normalize_site(site)
        conn = self.connect()
        try:
            accounts = [
                dict(r)
                for r in conn.execute(
                    "SELECT site, owner_uid, owner_name, last_sync_at FROM accounts ORDER BY last_sync_at DESC"
                ).fetchall()
            ]
            resolved_owner = owner_uid if (owner_uid and owner_uid > 0) else None
            if resolved_owner is None:
                for acc in accounts:
                    if acc["site"] == site:
                        resolved_owner = int(acc["owner_uid"])
                        break

            if resolved_owner is None:
                return {
                    "ok": True,
                    "site": site,
                    "owner_uid": None,
                    "total_conversations": 0,
                    "live_conversations": 0,
                    "archived_only_conversations": 0,
                    "total_messages": 0,
                    "last_sync_at": "",
                    "accounts": accounts,
                }

            conv_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN in_live_list = 1 THEN 1 ELSE 0 END), 0) AS live_cnt,
                    COALESCE(SUM(CASE WHEN in_live_list = 0 THEN 1 ELSE 0 END), 0) AS archived_cnt,
                    COALESCE(MAX(last_synced_at), '') AS last_sync
                FROM conversations
                WHERE site = ? AND owner_uid = ?
                """,
                (site, resolved_owner),
            ).fetchone()

            msg_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM messages
                WHERE site = ? AND owner_uid = ?
                """,
                (site, resolved_owner),
            ).fetchone()

            return {
                "ok": True,
                "site": site,
                "owner_uid": resolved_owner,
                "total_conversations": int(conv_row["total"]),
                "live_conversations": int(conv_row["live_cnt"]),
                "archived_only_conversations": int(conv_row["archived_cnt"]),
                "total_messages": int(msg_row["cnt"]),
                "last_sync_at": str(conv_row["last_sync"]),
                "accounts": accounts,
            }
        finally:
            conn.close()

    def list_conversations(
        self,
        site: str = "ns",
        owner_uid: Optional[int] = None,
        query: str = "",
        filter_mode: str = "all",
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner = self.resolve_owner_uid(site, owner_uid)
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        query = _to_str(query, "").strip()

        if owner is None:
            return {"ok": True, "site": site, "owner_uid": None, "total": 0, "items": []}

        where_parts = ["c.site = ?", "c.owner_uid = ?"]
        params: List[Any] = [site, owner]

        if filter_mode == "archived":
            where_parts.append("c.in_live_list = 0")
        elif filter_mode == "live":
            where_parts.append("c.in_live_list = 1")

        like_pat = f"%{_escape_like(query)}%" if query else ""
        if query:
            where_parts.append(
                """(
                    c.peer_name LIKE ? ESCAPE '\\'
                    OR c.remark LIKE ? ESCAPE '\\'
                    OR CAST(c.peer_uid AS TEXT) LIKE ? ESCAPE '\\'
                    OR c.last_message_content LIKE ? ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM messages m
                        WHERE m.site = c.site AND m.owner_uid = c.owner_uid
                          AND m.peer_uid = c.peer_uid
                          AND m.content LIKE ? ESCAPE '\\'
                    )
                )"""
            )
            params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

        where_sql = " AND ".join(where_parts)

        conn = self.connect()
        try:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM conversations c WHERE {where_sql}",
                    params,
                ).fetchone()["cnt"]
            )

            if query:
                rows = conn.execute(
                    f"""
                    SELECT
                        c.*,
                        (
                            SELECT COUNT(*) FROM messages m
                            WHERE m.site = c.site AND m.owner_uid = c.owner_uid
                              AND m.peer_uid = c.peer_uid
                              AND m.content LIKE ? ESCAPE '\\'
                        ) AS matched_messages,
                        (
                            SELECT m.content FROM messages m
                            WHERE m.site = c.site AND m.owner_uid = c.owner_uid
                              AND m.peer_uid = c.peer_uid
                              AND m.content LIKE ? ESCAPE '\\'
                            ORDER BY m.created_at DESC, m.message_id DESC
                            LIMIT 1
                        ) AS matched_snippet
                    FROM conversations c
                    WHERE {where_sql}
                    ORDER BY c.last_message_at DESC, c.last_message_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [like_pat, like_pat, *params, limit, offset],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT c.*, 0 AS matched_messages, '' AS matched_snippet
                    FROM conversations c
                    WHERE {where_sql}
                    ORDER BY c.last_message_at DESC, c.last_message_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*params, limit, offset],
                ).fetchall()

            items = []
            for r in rows:
                d = dict(r)
                d["in_live_list"] = bool(d["in_live_list"])
                d["matched_snippet"] = d.get("matched_snippet") or ""
                items.append(d)

            return {
                "ok": True,
                "site": site,
                "owner_uid": owner,
                "total": total,
                "items": items,
            }
        finally:
            conn.close()

    def get_thread(
        self,
        peer_uid: int,
        site: str = "ns",
        owner_uid: Optional[int] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner = self.resolve_owner_uid(site, owner_uid)
        peer_uid = _to_int(peer_uid, 0)
        if owner is None or peer_uid <= 0:
            raise LookupError("Conversation not found")

        query = _to_str(query, "").strip()
        conn = self.connect()
        try:
            conv_row = conn.execute(
                """
                SELECT * FROM conversations
                WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                """,
                (site, owner, peer_uid),
            ).fetchone()
            if conv_row is None:
                raise LookupError("Conversation not found")

            conv = dict(conv_row)
            conv["in_live_list"] = bool(conv["in_live_list"])

            if query:
                like_pat = f"%{_escape_like(query)}%"
                msg_rows = conn.execute(
                    """
                    SELECT message_id, sender_id, receiver_id, content, created_at, viewed, synced_at
                    FROM messages
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                      AND content LIKE ? ESCAPE '\\'
                    ORDER BY created_at ASC, message_id ASC
                    """,
                    (site, owner, peer_uid, like_pat),
                ).fetchall()
            else:
                msg_rows = conn.execute(
                    """
                    SELECT message_id, sender_id, receiver_id, content, created_at, viewed, synced_at
                    FROM messages
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                    ORDER BY created_at ASC, message_id ASC
                    """,
                    (site, owner, peer_uid),
                ).fetchall()

            messages = []
            for r in msg_rows:
                m = dict(r)
                m["is_self"] = int(m["sender_id"]) == owner
                messages.append(m)

            return {
                "ok": True,
                "site": site,
                "owner_uid": owner,
                "conversation": conv,
                "messages": messages,
            }
        finally:
            conn.close()

    def search_messages(
        self,
        query: str,
        site: str = "ns",
        owner_uid: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner = self.resolve_owner_uid(site, owner_uid)
        query = _to_str(query, "").strip()
        limit = max(1, min(int(limit), 300))

        if owner is None or not query:
            return {"ok": True, "site": site, "owner_uid": owner, "query": query, "items": []}

        like_pat = f"%{_escape_like(query)}%"
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT
                    m.message_id, m.peer_uid, m.sender_id, m.receiver_id,
                    m.content, m.created_at,
                    COALESCE(c.peer_name, '') AS peer_name,
                    COALESCE(c.remark, '') AS remark,
                    COALESCE(c.in_live_list, 0) AS in_live_list
                FROM messages m
                LEFT JOIN conversations c
                  ON c.site = m.site AND c.owner_uid = m.owner_uid AND c.peer_uid = m.peer_uid
                WHERE m.site = ? AND m.owner_uid = ?
                  AND (
                      m.content LIKE ? ESCAPE '\\'
                      OR COALESCE(c.peer_name, '') LIKE ? ESCAPE '\\'
                      OR COALESCE(c.remark, '') LIKE ? ESCAPE '\\'
                      OR CAST(m.peer_uid AS TEXT) LIKE ? ESCAPE '\\'
                  )
                ORDER BY m.created_at DESC, m.message_id DESC
                LIMIT ?
                """,
                (site, owner, like_pat, like_pat, like_pat, like_pat, limit),
            ).fetchall()

            items = []
            for r in rows:
                d = dict(r)
                d["in_live_list"] = bool(d["in_live_list"])
                d["is_self"] = int(d["sender_id"]) == owner
                items.append(d)

            return {
                "ok": True,
                "site": site,
                "owner_uid": owner,
                "query": query,
                "items": items,
            }
        finally:
            conn.close()

    def export_data(
        self,
        site: str = "ns",
        owner_uid: Optional[int] = None,
        peer_uid: Optional[int] = None,
    ) -> Dict[str, Any]:
        site = normalize_site(site)
        owner = self.resolve_owner_uid(site, owner_uid)
        if owner is None:
            return {"exported_at": utc_now_iso(), "site": site, "owner_uid": None, "conversations": []}

        conn = self.connect()
        try:
            if peer_uid and peer_uid > 0:
                conv_rows = conn.execute(
                    """
                    SELECT * FROM conversations
                    WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                    """,
                    (site, owner, peer_uid),
                ).fetchall()
            else:
                conv_rows = conn.execute(
                    """
                    SELECT * FROM conversations
                    WHERE site = ? AND owner_uid = ?
                    ORDER BY last_message_at DESC, last_message_id DESC
                    """,
                    (site, owner),
                ).fetchall()

            conversations = []
            for cr in conv_rows:
                c = dict(cr)
                c["in_live_list"] = bool(c["in_live_list"])
                msgs = [
                    dict(mr)
                    for mr in conn.execute(
                        """
                        SELECT message_id, sender_id, receiver_id, content, created_at, viewed
                        FROM messages
                        WHERE site = ? AND owner_uid = ? AND peer_uid = ?
                        ORDER BY created_at ASC, message_id ASC
                        """,
                        (site, owner, c["peer_uid"]),
                    ).fetchall()
                ]
                for m in msgs:
                    m["is_self"] = int(m["sender_id"]) == owner
                c["messages"] = msgs
                conversations.append(c)

            return {
                "exported_at": utc_now_iso(),
                "site": site,
                "owner_uid": owner,
                "conversation_count": len(conversations),
                "conversations": conversations,
            }
        finally:
            conn.close()

    def export_markdown(
        self,
        site: str = "ns",
        owner_uid: Optional[int] = None,
        peer_uid: Optional[int] = None,
    ) -> str:
        data = self.export_data(site=site, owner_uid=owner_uid, peer_uid=peer_uid)
        lines: List[str] = [
            f"# NodeSeek 私信归档 ({data.get('site', 'ns')})",
            "",
            f"- 账号 UID: `{data.get('owner_uid')}`",
            f"- 导出时间: `{data.get('exported_at')}`",
            f"- 会话数量: {data.get('conversation_count', 0)}",
            "",
        ]
        host = "www.deepflood.com" if data.get("site") == "df" else "www.nodeseek.com"
        for conv in data.get("conversations", []):
            name = conv.get("peer_name") or f"UID {conv.get('peer_uid')}"
            remark = f"（备注：{conv['remark']}）" if conv.get("remark") else ""
            lines.append(f"## {name} (`UID {conv['peer_uid']}`){remark}")
            lines.append(
                f"- 原对话链接: https://{host}/notification#/message?mode=talk&to={conv['peer_uid']}"
            )
            lines.append(f"- 消息总数: {len(conv.get('messages', []))}")
            lines.append("")
            for m in conv.get("messages", []):
                who = "我" if m.get("is_self") else name
                ts = m.get("created_at") or ""
                body = (m.get("content") or "").replace("\r\n", "\n")
                lines.append(f"### [{ts}] {who} (`#{m.get('message_id')}`)")
                lines.append("")
                lines.append(body)
                lines.append("")
            lines.append("---")
            lines.append("")
        return "\n".join(lines)
