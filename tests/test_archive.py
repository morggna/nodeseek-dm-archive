#!/usr/bin/env python3
"""Unit & HTTP integration tests for NodeSeek DM Archive."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from db import ArchiveDB  # noqa: E402
from server import ArchiveApp, create_server  # noqa: E402


class ArchiveDBTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.sqlite3"
        self.db = ArchiveDB(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_incremental_sync_preserves_pushed_out_conversations_and_old_messages(self) -> None:
        owner = 10000
        res1 = self.db.sync_list(
            owner_uid=owner,
            items=[
                {
                    "sender_id": 1001,
                    "sender_name": "alice",
                    "receiver_id": owner,
                    "receiver_name": "me",
                    "content": "鸡还出吗",
                    "created_at": "2026-11-01T10:00:00Z",
                    "max_id": 500,
                },
                {
                    "sender_id": owner,
                    "sender_name": "me",
                    "receiver_id": 1002,
                    "receiver_name": "bob",
                    "content": "已收款",
                    "created_at": "2026-11-02T10:00:00Z",
                    "max_id": 510,
                },
            ],
        )
        self.assertEqual(set(res1["peers_needing_sync"]), {1001, 1002})

        t1 = self.db.sync_thread(
            owner_uid=owner,
            peer_uid=1001,
            peer_name="alice",
            messages=[
                {
                    "id": 499,
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "你好请问 DMIT 怎么卖",
                    "created_at": "2026-11-01T09:50:00Z",
                    "viewed": True,
                },
                {
                    "id": 500,
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "鸡还出吗",
                    "created_at": "2026-11-01T10:00:00Z",
                    "viewed": True,
                },
            ],
        )
        self.assertEqual(t1["inserted"], 2)
        self.assertEqual(t1["total_messages"], 2)

        self.db.update_remark(peer_uid=1001, remark="DMIT 买家", owner_uid=owner)

        # Unchanged alice should NOT need sync; bob still has 0 messages -> needs sync
        res2 = self.db.sync_list(
            owner_uid=owner,
            items=[
                {
                    "sender_id": 1001,
                    "sender_name": "alice",
                    "receiver_id": owner,
                    "content": "鸡还出吗",
                    "created_at": "2026-11-01T10:00:00Z",
                    "max_id": 500,
                },
                {
                    "sender_id": owner,
                    "receiver_id": 1002,
                    "receiver_name": "bob",
                    "content": "已收款",
                    "created_at": "2026-11-02T10:00:00Z",
                    "max_id": 510,
                },
            ],
        )
        self.assertEqual(res2["peers_needing_sync"], [1002])

        # Later list pushes alice AND bob out (only charlie remains);
        # bob had 0 messages synced -> self-healing recovery must STILL include bob!
        res3 = self.db.sync_list(
            owner_uid=owner,
            items=[
                {
                    "sender_id": 1003,
                    "sender_name": "charlie",
                    "receiver_id": owner,
                    "content": "拼车吗",
                    "created_at": "2026-11-05T12:00:00Z",
                    "max_id": 600,
                },
            ],
        )
        self.assertIn(1002, res3["peers_needing_sync"])
        self.assertIn(1003, res3["peers_needing_sync"])

        # Manual backfill of old UID 9999
        bf = self.db.sync_thread(
            owner_uid=owner,
            peer_uid=9999,
            peer_name="old_seller",
            messages=[
                {
                    "id": 101,
                    "sender_id": 9999,
                    "receiver_id": owner,
                    "content": "账号密码发你了",
                    "created_at": "2026-08-01T08:00:00Z",
                }
            ],
        )
        self.assertEqual(bf["inserted"], 1)

        # Manual backfill of empty UID should NOT create an empty conversation row
        empty_bf = self.db.sync_thread(owner_uid=owner, peer_uid=8888, peer_name="stranger", messages=[])
        self.assertEqual(empty_bf["total_messages"], 0)

        # Even if upstream later returns only newer message for alice, old message #499 is preserved
        t2 = self.db.sync_thread(
            owner_uid=owner,
            peer_uid=1001,
            peer_name="alice",
            messages=[
                {
                    "id": 700,
                    "sender_id": owner,
                    "receiver_id": 1001,
                    "content": "已出",
                    "created_at": "2026-11-06T09:00:00Z",
                }
            ],
        )
        self.assertEqual(t2["inserted"], 1)
        self.assertEqual(t2["total_messages"], 3)

        thread = self.db.get_thread(peer_uid=1001, owner_uid=owner)
        self.assertEqual(thread["conversation"]["remark"], "DMIT 买家")
        self.assertEqual([m["message_id"] for m in thread["messages"]], [499, 500, 700])

        found = self.db.list_conversations(owner_uid=owner, query="DMIT")
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["items"][0]["peer_uid"], 1001)

        md = self.db.export_markdown(owner_uid=owner, peer_uid=1001)
        self.assertIn("DMIT 买家", md)
        self.assertIn("你好请问 DMIT 怎么卖", md)

    def test_participant_validation_and_monotonic_snapshots(self) -> None:
        owner = 10000
        # Reject cross-account messages in sync_thread
        with self.assertRaises(ValueError):
            self.db.sync_thread(
                owner_uid=owner,
                peer_uid=1001,
                messages=[
                    {
                        "id": 1,
                        "sender_id": 77777,  # different account!
                        "receiver_id": 1001,
                        "content": "wrong account",
                        "created_at": "2026-11-01T00:00:00Z",
                    }
                ],
            )

        # Reject cross-account items in sync_list
        with self.assertRaises(ValueError):
            self.db.sync_list(
                owner_uid=owner,
                items=[
                    {
                        "sender_id": 77777,
                        "receiver_id": 1001,
                        "content": "wrong account",
                        "created_at": "2026-11-01T00:00:00Z",
                        "max_id": 10,
                    }
                ],
            )

        # Insert valid message #50 for peer 1001
        self.db.sync_thread(
            owner_uid=owner,
            peer_uid=1001,
            messages=[
                {
                    "id": 50,
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "msg 50",
                    "created_at": "2026-11-01T10:00:00Z",
                }
            ],
        )
        # Cannot reassign message #50 to peer 1002
        with self.assertRaises(ValueError):
            self.db.sync_thread(
                owner_uid=owner,
                peer_uid=1002,
                messages=[
                    {
                        "id": 50,
                        "sender_id": 1002,
                        "receiver_id": owner,
                        "content": "stolen id",
                        "created_at": "2026-11-01T10:00:00Z",
                    }
                ],
            )

        # Newer live list preview (id=200) must NOT be rolled back by older preview (id=199 same timestamp)
        # nor by stale list snapshot nor by delayed older thread
        self.db.sync_list(
            owner_uid=owner,
            items=[
                {
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "newest 200",
                    "created_at": "2026-11-02T10:00:00Z",
                    "max_id": 200,
                }
            ],
        )
        stale_res = self.db.sync_list(
            owner_uid=owner,
            items=[
                {
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "older 199",
                    "created_at": "2026-11-02T10:00:00Z",
                    "max_id": 199,
                }
            ],
        )
        self.assertTrue(stale_res["stale_snapshot"])

        # Delayed thread with only msg #50 must NOT overwrite preview #200
        self.db.sync_thread(
            owner_uid=owner,
            peer_uid=1001,
            messages=[
                {
                    "id": 50,
                    "sender_id": 1001,
                    "receiver_id": owner,
                    "content": "msg 50",
                    "created_at": "2026-11-01T10:00:00Z",
                }
            ],
        )
        conv = self.db.get_thread(peer_uid=1001, owner_uid=owner)["conversation"]
        self.assertEqual(conv["last_message_id"], 200)
        self.assertEqual(conv["last_message_content"], "newest 200")
        self.assertTrue(conv["in_live_list"])


class ArchiveServerHTTPTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ArchiveDB(Path(self.tmp.name) / "http.sqlite3")
        self.token = "test-secret-token-123456"
        self.app = ArchiveApp(
            db=self.db,
            archive_token=self.token,
            session_secret="test-session-secret",
            public_url="http://198.51.100.10:8790",
        )
        self.httpd = create_server(self.app, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_auth_origin_bearer_ticket_header_safety_and_log_redaction(self) -> None:
        log_buf = io.StringIO()
        with redirect_stderr(log_buf):
            st, _, raw = self._req("GET", "/api/health")
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["ok"])

            # Protected endpoints reject unauthenticated requests
            st, _, _ = self._req("GET", "/api/stats")
            self.assertEqual(st, 401)
            st, _, _ = self._req("GET", "/userscript/nodeseek-dm-archive.user.js")
            self.assertEqual(st, 401)

            # Login returns origin-bound session_token and sets NO Set-Cookie header
            st, _, _ = self._req("POST", "/api/auth/login", body={"token": "wrong"})
            self.assertEqual(st, 401)

            st, hdrs, raw = self._req("POST", "/api/auth/login", body={"token": self.token})
            self.assertEqual(st, 200)
            self.assertIsNone(hdrs.get("Set-Cookie"))
            session_tok = json.loads(raw)["session_token"]
            bearer_hdr = {"Authorization": f"Bearer {session_tok}"}

            # Sync a valid message
            st, _, raw = self._req(
                "POST",
                "/api/sync/thread",
                body={
                    "owner_uid": 10000,
                    "peer_uid": 42,
                    "peer_name": "tester",
                    "messages": [
                        {
                            "id": 9001,
                            "sender_id": 42,
                            "receiver_id": 10000,
                            "content": "TOP_SECRET_SEARCH_TERM_XYZ",
                            "created_at": "2026-12-01T06:00:00Z",
                        }
                    ],
                },
                headers={"X-Archive-Token": self.token},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["inserted"], 1)

            # Search must NOT leak query string to stderr logs
            st, _, raw = self._req(
                "GET",
                "/api/conversations?owner_uid=10000&q=TOP_SECRET_SEARCH_TERM_XYZ",
                headers=bearer_hdr,
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["total"], 1)

            # Export must sanitize site parameter in Content-Disposition
            st, hdrs, _ = self._req(
                "GET",
                "/api/export?format=json&owner_uid=10000&site=evil%0d%0aX-Injected:1",
                headers=bearer_hdr,
            )
            self.assertEqual(st, 200)
            disp = hdrs.get("Content-Disposition", "")
            self.assertIn("nodeseek-dm-ns-all-", disp)
            self.assertNotIn("evil", disp)

            # Short-lived ticket allows up to 3 reads (handles browser + Tampermonkey double-fetch) then rejects 4th
            st, _, raw = self._req("POST", "/api/auth/download-ticket", headers=bearer_hdr)
            self.assertEqual(st, 200)
            ticket_url = json.loads(raw)["url"]

            for _ in range(3):
                st, _, script_raw = self._req("GET", ticket_url)
                self.assertEqual(st, 200)
                script_text = script_raw.decode("utf-8")
                self.assertIn(self.token, script_text)
                self.assertNotIn("__ARCHIVE_", script_text)
                self.assertIn("// @connect      198.51.100.10", script_text)
                self.assertIn('attachShadow({ mode: "closed" })', script_text)

            # 4th attempt is rejected
            st, _, _ = self._req("GET", ticket_url)
            self.assertEqual(st, 401)

            # Remark update works with explicit owner_uid
            st, _, raw = self._req(
                "PATCH",
                "/api/conversations/42/remark",
                body={"remark": "good remark", "owner_uid": 10000},
                headers=bearer_hdr,
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["remark"], "good remark")

        logs = log_buf.getvalue()
        self.assertNotIn("TOP_SECRET_SEARCH_TERM_XYZ", logs)
        self.assertNotIn("ticket=", logs)


if __name__ == "__main__":
    unittest.main()
