import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp.shared.auth import OAuthClientMetadata, OAuthClientInformationFull, AuthorizationCodeResult, OAuthToken

from amplifier_module_tool_mcp.oauth import (
    ClientConfigurationRequired, create_oauth_provider, snapshot_oauth_state,
)


class Storage:
    def __init__(self, client=None, tokens=None):
        self.client, self.tokens = client, tokens

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, value):
        self.tokens = value

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, value):
        self.client = value


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["none", "cimd", "static", "stored", "issuer-change", "bad-state", "cancel"])
async def test_real_sdk_flow_new_dcr_blocked_and_modern_identities_work(identity):
    seen, redirect = [], {}
    metadata = OAuthClientMetadata(redirect_uris=["http://localhost/callback"],
                                   token_endpoint_auth_method="none")
    static = OAuthClientInformationFull(
        client_id="registered", issuer="https://auth.test",
        redirect_uris=["http://localhost/callback"], token_endpoint_auth_method="none")
    storage = Storage(client=static if identity == "stored" else None)
    if identity == "issuer-change":
        static.issuer = "https://other-issuer.test"

    async def present(url):
        redirect.update(parse_qs(urlsplit(url).query))

    async def callback():
        if identity == "cancel":
            raise asyncio.CancelledError()
        if identity == "bad-state":
            return AuthorizationCodeResult(code="fixture-code", state="wrong", iss="https://auth.test")
        return AuthorizationCodeResult(code="fixture-code", state=redirect["state"][0], iss="https://auth.test")

    provider = create_oauth_provider(
        "https://resource.test/mcp", metadata, storage,
        redirect_handler=present, callback_handler=callback,
        static_client=static if identity in {"static", "issuer-change", "bad-state", "cancel"} else None,
        client_metadata_url="https://client.test/client.json" if identity == "cimd" else None)

    async def peer(request):
        seen.append((request.method, str(request.url)))
        if request.url.host == "resource.test" and request.url.path == "/mcp":
            if request.headers.get("authorization"):
                return httpx2.Response(200, json={"ok": True})
            return httpx2.Response(401, headers={
                "WWW-Authenticate": 'Bearer resource_metadata="https://resource.test/.well-known/oauth-protected-resource"'})
        if request.url.host == "resource.test":
            return httpx2.Response(200, json={"resource": "https://resource.test/mcp",
                                            "authorization_servers": ["https://auth.test"]})
        if ".well-known" in request.url.path:
            return httpx2.Response(200, json={
                "issuer": "https://auth.test", "authorization_endpoint": "https://auth.test/authorize",
                "token_endpoint": "https://auth.test/token", "registration_endpoint": "https://auth.test/register",
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                "client_id_metadata_document_supported": identity == "cimd",
            })
        if request.url.path == "/token":
            assert b"code_verifier=" in request.content
            return httpx2.Response(200, json={"access_token": "fixture", "token_type": "Bearer", "expires_in": 3600})
        pytest.fail("Unexpected OAuth dispatch: " + str(request.url))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(peer), auth=provider) as http:
        if identity in {"none", "issuer-change"}:
            with pytest.raises(ClientConfigurationRequired, match="registration"):
                await http.post("https://resource.test/mcp")
        elif identity == "bad-state":
            with pytest.raises(Exception, match="[Ss]tate"):
                await http.post("https://resource.test/mcp")
        elif identity == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await http.post("https://resource.test/mcp")
        else:
            assert (await http.post("https://resource.test/mcp")).status_code == 200
            assert redirect["code_challenge_method"] == ["S256"]
            assert redirect["client_id"] == [
                "https://client.test/client.json" if identity == "cimd" else "registered"]
            assert snapshot_oauth_state(provider)["expiresAt"] > time.time()
    assert not any(url.endswith("/register") for _, url in seen)
    assert not provider.context.lock.locked()
    if identity in {"none", "issuer-change", "bad-state", "cancel"}:
        assert not any(url.endswith("/token") for _, url in seen)


@pytest.mark.asyncio
async def test_restore_expiry_refresh_targets_saved_authorization_server():
    stored = OAuthClientInformationFull(client_id="registered", issuer="https://auth.test",
                                        redirect_uris=["http://localhost/callback"])
    storage = Storage(stored, OAuthToken(access_token="old", refresh_token="refresh",
                                        token_type="Bearer", expires_in=-1))
    saved = {"expiresAt": time.time() - 5, "authServerUrl": "https://auth.test",
             "oauthMetadata": {"issuer": "https://auth.test",
                               "authorization_endpoint": "https://auth.test/authorize",
                               "token_endpoint": "https://auth.test/token",
                               "response_types_supported": ["code"]}}
    provider = create_oauth_provider("https://resource.test/mcp",
                                    OAuthClientMetadata(redirect_uris=["http://localhost/callback"]),
                                    storage, saved_state=saved)
    seen = []
    async def peer(request):
        seen.append(str(request.url))
        if request.url.path == "/token":
            assert request.url.host == "auth.test"
            return httpx2.Response(200, json={"access_token": "new", "token_type": "Bearer", "expires_in": 600})
        assert request.headers["authorization"] == "Bearer new"
        return httpx2.Response(200)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(peer), auth=provider) as http:
        await http.post("https://resource.test/mcp")
    assert seen == ["https://auth.test/token", "https://resource.test/mcp"]


@pytest.mark.parametrize("url", ["http://remote.test/client.json", "https://user:pass@host/client.json",
                               "https://host/", "https://host/client.json#fragment"])
def test_cimd_configuration_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        create_oauth_provider("https://resource.test/mcp",
                              OAuthClientMetadata(redirect_uris=["http://localhost/callback"]),
                              Storage(), client_metadata_url=url)