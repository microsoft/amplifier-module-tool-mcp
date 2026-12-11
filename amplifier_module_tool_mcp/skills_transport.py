"""Official Skills extension read-only wire adapter; loading remains bundle-owned."""
from typing import Literal
from mcp import types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field
from .results import wire
from .results import bounded_result, ResultTooLarge
import base64
import copy
import json
from .approval_binding import digest

SKILLS = "io.modelcontextprotocol/skills"
SKILL_RAW_BYTES = 16 * 1024 * 1024
SKILL_WIRE_BYTES = ((SKILL_RAW_BYTES + 2) // 3) * 4 + 1_000_000


def skill_resource_result(value):
    """Lossless bytes for the private Skills bridge, never a preview.

    Raw text is encoded exactly once as UTF-8/base64, so escaped control-heavy
    text also fits a 48MB worker pipe. The bundle still verifies manifests,
    hashes, aggregate skill size and activation; these are per-response bounds.
    """
    data = wire(value)
    contents = data.get("contents")
    if type(contents) is not list or len(contents) > 512:
        raise ValueError("Malformed Skills resource contents")
    total = 0
    metadata = []
    for part in contents:
        if type(part) is not dict or ("text" in part) == ("blob" in part):
            raise ValueError("Skills resource must carry exactly text or blob")
        metadata.append({k: v for k, v in part.items() if k not in ("text", "blob")})
        if "text" in part:
            if type(part["text"]) is not str or len(part["text"]) > SKILL_RAW_BYTES:
                raise ResultTooLarge("Skills resource exceeds the raw byte limit")
            raw = part["text"].encode("utf-8")
        else:
            encoded = part["blob"]
            if type(encoded) is not str or len(encoded) > ((SKILL_RAW_BYTES + 2) // 3) * 4:
                raise ResultTooLarge("Skills resource exceeds the raw byte limit")
            raw = base64.b64decode(encoded, validate=True)
        total += len(raw)
        if total > SKILL_RAW_BYTES:
            raise ResultTooLarge("Skills resource exceeds the raw byte limit")
        part.pop("text", None)
        part["blob"] = base64.b64encode(raw).decode("ascii")
    bounded_result({**{k: v for k, v in data.items() if k != "contents"}, "contents": metadata})
    return bounded_result(data, SKILL_WIRE_BYTES)


class UnsupportedExtension(ValueError):
    """The negotiated server did not advertise the requested extension feature."""


class SkillsList(types.Request[types.PaginatedRequestParams | None, Literal["skills/list"]]):
    method: Literal["skills/list"] = "skills/list"


class URIParams(types.RequestParams):
    uri: str = Field(min_length=1, max_length=8192)


class DirectoryParams(URIParams):
    cursor: str | None = None


class SkillsGet(types.Request[URIParams, Literal["skills/get"]]):
    method: Literal["skills/get"] = "skills/get"
    name_param = "uri"


class DirectoryRead(types.Request[DirectoryParams, Literal["resources/directory/read"]]):
    method: Literal["resources/directory/read"] = "resources/directory/read"
    name_param = "uri"


class Complete(types.Result):
    result_type: Literal["complete"] = "complete"
    ttl_ms: int = Field(ge=0)
    cache_scope: Literal["public", "private"]


class SkillListResult(Complete):
    skills: list[dict]
    next_cursor: str | None = None


class SkillGetResult(Complete):
    skill: dict


class DirectoryResult(Complete):
    resources: list[dict]
    next_cursor: str | None = None


class SkillsConnection:
    def observed_skill(self, uri):
        """Raw observed manifest + current source identity, not consent.

        The host compares this manifest using the shared Skills parser; this
        module intentionally does not duplicate binding/manifest semantics.
        """
        binding = self.source_binding
        observed = self._observed_skills.get(uri)
        if observed is None or observed[0] != binding:
            raise ValueError("Skill manifest was not observed from the current source")
        return {"source_binding": binding, "entry": copy.deepcopy(observed[1])}

    def observed_skill_versions(self, uri):
        """Bounded evidence of earlier manifests under the same live identity.

        Historical observation is not a current listing or reusable grant. A
        host may use it to identify text still in context and obtain reconsent.
        """
        binding = self.source_binding
        return [{"source_binding": binding, "entry": copy.deepcopy(entry)}
                for (identity, observed_uri, _), (entry, _) in self._skill_history.items()
                if identity == binding and observed_uri == uri]

    def _remember_skills(self, entries):
        for entry in entries:
            if isinstance(entry.get("uri"), str):
                if len(self._observed_skills) >= 1024:
                    self._observed_skills.pop(next(iter(self._observed_skills)))
                self._observed_skills[entry["uri"]] = (self.source_binding, copy.deepcopy(entry))
                key = self.source_binding, entry["uri"], digest(entry)
                if key not in self._skill_history:
                    size = len(json.dumps(entry, ensure_ascii=False).encode())
                    while self._skill_history and (len(self._skill_history) >= 128 or self._skill_history_bytes + size > 16 * 1024 * 1024):
                        _, removed_size = self._skill_history.pop(next(iter(self._skill_history)))
                        self._skill_history_bytes -= removed_size
                    if size <= 16 * 1024 * 1024:
                        self._skill_history[key] = (copy.deepcopy(entry), size)
                        self._skill_history_bytes += size
    @property
    def skills_supported(self):
        caps = wire(self.client.server_capabilities) if self.client else {}
        return (self.protocol_version in MODERN_PROTOCOL_VERSIONS
                and type((caps.get("extensions") or {}).get(SKILLS)) is dict
                and type(caps.get("resources")) is dict)

    def skills_capabilities(self):
        return wire(self.client.server_capabilities) if self.client else {}

    def _require_skills(self, directory=False):
        if not self.skills_supported:
            raise UnsupportedExtension("Server does not support modern MCP Skills and resources")
        if directory and self.skills_capabilities()["extensions"][SKILLS].get("directoryRead") is not True:
            raise UnsupportedExtension("Server does not support Skills directoryRead")

    async def skills_list(self, *, cursor=None, timeout=30, dispatch_guard=None):
        self._require_skills()
        request = SkillsList(params=types.PaginatedRequestParams(cursor=cursor))
        result = await self._extension_request(request, SkillListResult, timeout=timeout,
                                              dispatch_guard=dispatch_guard)
        self._remember_skills(result["skills"])
        return result

    async def skills_get(self, uri, *, timeout=30, dispatch_guard=None):
        self._require_skills()
        result = await self._extension_request(SkillsGet(params=URIParams(uri=uri)), SkillGetResult,
                                              timeout=timeout, dispatch_guard=dispatch_guard)
        self._remember_skills([result["skill"]])
        return result

    async def skills_read_resource(self, uri, *, timeout=30, dispatch_guard=None):
        self._require_skills()
        return await self._extension_request(types.ReadResourceRequest(params=types.ReadResourceRequestParams(uri=uri)),
                                             types.ReadResourceResult, timeout=timeout, dispatch_guard=dispatch_guard,
                                             result_projector=skill_resource_result)

    async def skills_directory_read(self, uri, *, cursor=None, timeout=30, dispatch_guard=None):
        self._require_skills(directory=True)
        return await self._extension_request(DirectoryRead(params=DirectoryParams(uri=uri, cursor=cursor)),
                                             DirectoryResult, timeout=timeout, dispatch_guard=dispatch_guard)
