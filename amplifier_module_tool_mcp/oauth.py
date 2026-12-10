"""Portable SDK OAuth with host-owned storage and interaction, without new DCR."""

import math
from urllib.parse import urlsplit

from mcp.client.auth import OAuthClientProvider, OAuthFlowError
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, ProtectedResourceMetadata


class ClientConfigurationRequired(OAuthFlowError):
    """Configure CIMD or an issuer-bound pre-registered OAuth client."""


def _secure_url(value, *, document=False):
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.fragment
            or any(c.isspace() for c in value)
            or (parsed.scheme != "https" and not (
                not document and parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}))
            or (document and parsed.path in {"", "/"})):
        raise ValueError("OAuth requires a secure URL without credentials or fragments")
    return value


class _Storage:
    def __init__(self, storage, static_client):
        self.storage, self.static_client = storage, static_client

    async def get_tokens(self):
        return await self.storage.get_tokens()

    async def set_tokens(self, tokens):
        return await self.storage.set_tokens(tokens)

    async def get_client_info(self):
        stored = await self.storage.get_client_info()
        if stored is not None and self.static_client is not None:
            if stored.client_id != self.static_client.client_id or stored.issuer != self.static_client.issuer:
                raise ClientConfigurationRequired("Stored credentials belong to another OAuth client; sign in again")
        return stored or self.static_client

    async def set_client_info(self, info):
        return await self.storage.set_client_info(info)


class OAuthProvider(OAuthClientProvider):
    """SDK owns discovery, PKCE, issuer/resource checks, tokens and refresh.

    SDK 2.3 has no DCR opt-out. This public HTTP auth-flow wrapper rejects the
    registration write before dispatch. Its client-info invariant is qualified
    against the selected SDK; it is not a second OAuth implementation.
    """

    async def async_auth_flow(self, request):
        flow = super().async_auth_flow(request)
        try:
            outgoing = await anext(flow)
            while True:
                if (outgoing is not request and outgoing.method not in {"GET", "HEAD"}
                        and self.context.client_info is None):
                    raise ClientConfigurationRequired(
                        "Configure a supported client metadata URL or an issuer-bound "
                        "pre-registered OAuth client. New dynamic registration is disabled.")
                # Static identities never use a guessed token endpoint, including
                # refresh before discovery. SDK verifies the discovered issuer.
                if (outgoing is not request and outgoing.method not in {"GET", "HEAD"}
                        and self.context.client_info is not None
                        and self.context.client_info.issuer
                        and self.context.oauth_metadata is None):
                    raise ClientConfigurationRequired(
                        "OAuth discovery metadata is missing; sign in again before refreshing credentials.")
                _secure_url(str(outgoing.url))
                response = yield outgoing
                outgoing = await flow.asend(response)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()


def restore_oauth_state(provider, saved_state):
    """Restore only host-trusted, exact-configuration private state."""
    context = provider.context
    expiry = saved_state.get("expiresAt")
    if expiry is not None and (type(expiry) not in (float, int)
                               or not math.isfinite(expiry) or expiry <= 0):
        raise ValueError("Invalid saved OAuth expiry")
    context.token_expiry_time = expiry
    if saved_state.get("oauthMetadata"):
        context.oauth_metadata = OAuthMetadata.model_validate(saved_state["oauthMetadata"])
    if saved_state.get("protectedResource"):
        context.protected_resource_metadata = ProtectedResourceMetadata.model_validate(saved_state["protectedResource"])
    context.auth_server_url = saved_state.get("authServerUrl")


def snapshot_oauth_state(provider):
    context = provider.context
    return {
        "expiresAt": context.token_expiry_time,
        "oauthMetadata": context.oauth_metadata.model_dump(mode="json") if context.oauth_metadata else None,
        "protectedResource": context.protected_resource_metadata.model_dump(mode="json") if context.protected_resource_metadata else None,
        "authServerUrl": context.auth_server_url,
    }


def create_oauth_provider(server_url, client_metadata, storage, *, redirect_handler=None,
                          callback_handler=None, client_metadata_url=None,
                          static_client=None, saved_state=None, validate_resource_url=None):
    """Return an SDK provider. ``static_client`` is a model or SDK-shaped dict.

    Static confidential/public identities require ``issuer`` and ``client_id``.
    Existing saved identities/tokens remain usable; this function writes nothing.
    Hosts persist snapshot_oauth_state(provider) with tokens, and own redirect UI.
    """
    _secure_url(server_url)
    if client_metadata_url:
        _secure_url(client_metadata_url, document=True)
    if static_client is not None:
        static_client = OAuthClientInformationFull.model_validate(static_client)
        if not static_client.issuer or not static_client.client_id:
            raise ClientConfigurationRequired("A pre-registered client requires its issuer and client ID")
        _secure_url(static_client.issuer)
        if client_metadata_url:
            raise ValueError("Choose CIMD or a pre-registered client, not both")
    provider = OAuthProvider(
        server_url, client_metadata, _Storage(storage, static_client),
        redirect_handler=redirect_handler, callback_handler=callback_handler,
        client_metadata_url=client_metadata_url, validate_resource_url=validate_resource_url)
    restore_oauth_state(provider, saved_state or {})
    return provider