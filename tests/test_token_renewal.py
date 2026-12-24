"""An early token refusal is renewed once before the owner is asked to sign in."""
import importlib.util
from pathlib import Path
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/carrier_smarthome/api.py"
spec = importlib.util.spec_from_file_location("carrier_token_renewal_api", SOURCE)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class Cloud:
    """Accept only tokens that have not been revoked."""

    def __init__(self):
        self.client = api.CarrierSmartHomeClient(None, "owner", "password")
        self.client._post = self.post
        self.calls = []
        self.issued = 0
        self.valid = None
        self.refresh_allowed = True
        self.login_allowed = True
        self.accept_tokens = True
        self.mutations = 0

    def issue(self):
        self.issued += 1
        self.valid = f"token-{self.issued}"
        return {"access_token": self.valid, "expires_in": 86400, "refresh_token": "refresh"}

    async def post(self, url, data, *, token=None, form=False):
        self.calls.append(url.rsplit("/", 1)[-1])
        if url == api.NO_AUTH:
            if not self.login_allowed:
                raise api.CarrierAuthError("login refused")
            return {"data": {"assistedLogin": {"success": True, "data": self.issue()}}}
        if url == api.REFRESH:
            if not self.refresh_allowed:
                raise api.CarrierAuthError("refresh refused")
            return self.issue()
        if token != self.valid or not self.accept_tokens:
            raise api.CarrierAuthError("token refused")
        if data["operationName"] == "updateEntryLevelZone":
            self.mutations += 1
            return {"data": {"updateEntryLevelZone": {"success": True}}}
        return {"data": {"entryLevelSystems": [{"serial": "A"}]}}


class TokenRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cloud = Cloud()
        await self.cloud.client.async_get_systems()
        self.cloud.calls.clear()

    async def test_revoked_token_uses_the_refresh_token(self):
        self.cloud.valid = None
        self.assertEqual(await self.cloud.client.async_get_systems(), [{"serial": "A"}])
        self.assertEqual(self.cloud.calls, ["graphql", "token", "graphql"])

    async def test_refused_refresh_falls_back_to_the_saved_login(self):
        self.cloud.valid = None
        self.cloud.refresh_allowed = False
        await self.cloud.client.async_get_systems()
        self.assertEqual(self.cloud.calls, ["graphql", "token", "graphql-no-auth", "graphql"])

    async def test_changed_password_still_reaches_the_owner(self):
        self.cloud.valid = None
        self.cloud.refresh_allowed = self.cloud.login_allowed = False
        with self.assertRaises(api.CarrierAuthError):
            await self.cloud.client.async_get_systems()

    async def test_second_refusal_is_final(self):
        self.cloud.accept_tokens = False
        with self.assertRaises(api.CarrierAuthError):
            await self.cloud.client.async_get_systems()
        self.assertEqual(self.cloud.calls.count("graphql"), 2)

    async def test_refused_command_is_executed_exactly_once(self):
        self.cloud.valid = None
        await self.cloud.client.async_update_zone("A", 0, mode="heat")
        self.assertEqual(self.cloud.mutations, 1)


if __name__ == "__main__":
    unittest.main()
