import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from solders.keypair import Keypair
from sniper_wallets import _base58_encode

import api_server as api


class WalletSecretExportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        api.TELEGRAM_AUTH_CHALLENGES.clear()
        api._WALLET_SECRET_EXPORT_GRANTS.clear()
        api._WALLET_SECRET_EXPORT_RATE_LIMIT.clear()

    def request(self, *, headers=None, query=None, json_payload=None):
        request = Mock()
        request.headers = headers or {"Origin": api.ALLOWED_ORIGIN}
        request.query = query or {}
        request.json = AsyncMock(return_value=json_payload or {})
        return request

    async def test_challenge_requires_session_and_active_managed_wallet(self):
        request = self.request()
        with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
            api, "_supabase_request", new=AsyncMock(return_value={
                "publicKey": "11111111111111111111111111111111",
                "status": "active", "custodyMode": "managed",
            })
        ):
            response = await api.sniper_wallet_secret_export_challenge(request)
        body = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertEqual(body["expiresIn"], 120)
        item = api.TELEGRAM_AUTH_CHALLENGES[body["nonce"]]
        self.assertEqual(item["purpose"], "wallet_secret_export")
        self.assertEqual(item["expected_telegram_id"], "123456")
        self.assertNotIn("secret", body)

    async def test_challenge_rejects_wallet_not_in_managed_custody(self):
        request = self.request()
        with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
            api, "_supabase_request", new=AsyncMock(return_value={
                "publicKey": "11111111111111111111111111111111",
                "status": "active", "custodyMode": "external",
            })
        ):
            response = await api.sniper_wallet_secret_export_challenge(request)
        self.assertEqual(response.status, 409)
        self.assertEqual(api.TELEGRAM_AUTH_CHALLENGES, {})

    async def test_export_status_requires_same_logged_in_owner_and_issues_one_time_grant(self):
        nonce = "wallet_export_nonce_12345678901234567890"
        api.TELEGRAM_AUTH_CHALLENGES[nonce] = {
            "expires": int(time.time()) + 120, "result": None, "used": False,
            "purpose": "wallet_secret_export", "expected_telegram_id": "123456",
        }
        request = self.request(
            headers={"Origin": api.ALLOWED_ORIGIN, "Authorization": "Bearer session"},
            query={"nonce": nonce},
        )
        with patch.object(api, "_read_survivor_session", return_value="999999"):
            denied = await api.telegram_auth_status(request)
        self.assertEqual(denied.status, 403)

        with patch.object(api, "_read_survivor_session", return_value="123456"):
            pending = await api.telegram_auth_status(request)
        self.assertEqual(json.loads(pending.text)["status"], "pending")

        api.TELEGRAM_AUTH_CHALLENGES[nonce]["result"] = {"ok": True}
        with patch.object(api, "_read_survivor_session", return_value="123456"):
            complete = await api.telegram_auth_status(request)
        body = json.loads(complete.text)
        self.assertEqual(complete.status, 200)
        self.assertTrue(body["exportGrant"])
        self.assertEqual(body["expiresIn"], 60)
        self.assertNotIn("token", body)
        self.assertNotIn(nonce, api.TELEGRAM_AUTH_CHALLENGES)
        self.assertIn(body["exportGrant"], api._WALLET_SECRET_EXPORT_GRANTS)

        with patch.object(api, "_read_survivor_session", return_value="123456"):
            replay = await api.telegram_auth_status(request)
        self.assertEqual(replay.status, 410)

    async def test_secret_export_consumes_grant_and_validates_key_matches_wallet(self):
        keypair = Keypair()
        secret = _base58_encode(bytes(keypair))
        grant = "one-time-export-grant"
        api._WALLET_SECRET_EXPORT_GRANTS[grant] = {
            "telegram_id": "123456", "expires": time.time() + 60,
        }
        request = self.request(headers={
            "Origin": api.ALLOWED_ORIGIN,
            "Authorization": "Bearer session",
            "X-Wallet-Export-Grant": grant,
        })
        rpc = AsyncMock(side_effect=[
            {"publicKey": str(keypair.pubkey()), "status": "active", "custodyMode": "managed"},
            secret,
        ])
        with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
            api, "_supabase_request", new=rpc
        ):
            response = await api.sniper_wallet_secret_export(request)
        body = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertEqual(body["secretKey"], secret)
        self.assertEqual(response.headers["Cache-Control"], "no-store, no-cache, must-revalidate, private")
        self.assertNotIn(grant, api._WALLET_SECRET_EXPORT_GRANTS)
        self.assertEqual(rpc.await_count, 2)

        with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
            api, "_supabase_request", new=AsyncMock()
        ) as replay_rpc:
            replay = await api.sniper_wallet_secret_export(request)
        self.assertEqual(replay.status, 403)
        replay_rpc.assert_not_awaited()

    async def test_secret_export_rejects_wrong_owner_and_expired_grant(self):
        api._WALLET_SECRET_EXPORT_GRANTS["wrong-owner"] = {
            "telegram_id": "777", "expires": time.time() + 60,
        }
        api._WALLET_SECRET_EXPORT_GRANTS["expired"] = {
            "telegram_id": "123456", "expires": time.time() - 1,
        }
        for grant in ("wrong-owner", "expired"):
            request = self.request(headers={
                "Origin": api.ALLOWED_ORIGIN,
                "Authorization": "Bearer session",
                "X-Wallet-Export-Grant": grant,
            })
            with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
                api, "_supabase_request", new=AsyncMock()
            ) as rpc:
                response = await api.sniper_wallet_secret_export(request)
            self.assertEqual(response.status, 403)
            rpc.assert_not_awaited()

    async def test_secret_export_rejects_key_that_does_not_match_public_address(self):
        keypair = Keypair()
        other = Keypair()
        grant = "mismatch-grant"
        api._WALLET_SECRET_EXPORT_GRANTS[grant] = {
            "telegram_id": "123456", "expires": time.time() + 60,
        }
        request = self.request(headers={
            "Origin": api.ALLOWED_ORIGIN,
            "Authorization": "Bearer session",
            "X-Wallet-Export-Grant": grant,
        })
        rpc = AsyncMock(side_effect=[
            {"publicKey": str(other.pubkey()), "status": "active", "custodyMode": "managed"},
            _base58_encode(bytes(keypair)),
        ])
        with patch.object(api, "_read_survivor_session", return_value="123456"), patch.object(
            api, "_supabase_request", new=rpc
        ):
            response = await api.sniper_wallet_secret_export(request)
        self.assertEqual(response.status, 502)
        self.assertNotIn("secretKey", json.loads(response.text))

    async def test_telegram_complete_rejects_other_telegram_account_for_export(self):
        nonce = "wallet_export_owner_check_123456789012"
        api.TELEGRAM_AUTH_CHALLENGES[nonce] = {
            "expires": int(time.time()) + 120, "result": None, "used": False,
            "purpose": "wallet_secret_export", "expected_telegram_id": "123456",
        }
        request = self.request(json_payload={
            "nonce": nonce,
            "user": {"id": 999999, "first_name": "Other"},
            "confirmed": True,
        })
        with patch.object(api, "telegram_survivor_login", new=AsyncMock()) as login:
            response = await api.telegram_auth_complete(request)
        self.assertEqual(response.status, 403)
        login.assert_not_awaited()
        self.assertNotIn(nonce, api.TELEGRAM_AUTH_CHALLENGES)

    async def test_bot_and_ui_use_explicit_private_key_export_confirmation(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        bot = (root / "bot.py").read_text(encoding="utf-8")
        api_source = (root / "api_server.py").read_text(encoding="utf-8")
        self.assertIn("Confirm wallet secret-key export", bot)
        self.assertIn("wallet_secret_export", bot)
        self.assertIn('app.router.add_post("/api/sniper/wallet/secret/challenge"', api_source)
        self.assertIn('app.router.add_post("/api/sniper/wallet/secret"', api_source)
        self.assertIn("_WALLET_SECRET_EXPORT_GRANTS.pop(grant, None)", api_source)
        self.assertIn('"Cache-Control": "no-store, no-cache, must-revalidate, private"', api_source)


if __name__ == "__main__":
    unittest.main()
