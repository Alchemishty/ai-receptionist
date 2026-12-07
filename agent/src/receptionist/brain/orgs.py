"""Owner-facing company creation, safe alias suggestions and explicit confirmation."""

import structlog

from receptionist.brain.alias_suggester import AliasSuggester
from receptionist.brain.ports.storage import NameTokenStore, OrgStore
from receptionist.core.config import PolicyConfig
from receptionist.core.ids import OrgId
from receptionist.core.orgs import (
    AliasRejectedError,
    Org,
    build_org_index,
    code_alias_suggestions,
    match_org,
    name_tokens,
    normalise_org_name,
    validate_alias,
)

_log = structlog.get_logger()


class OrgService:
    def __init__(
        self,
        orgs: OrgStore,
        tokens: NameTokenStore,
        suggester: AliasSuggester,
        policy: PolicyConfig,
    ) -> None:
        self._orgs = orgs
        self._tokens = tokens
        self._suggester = suggester
        self._policy = policy

    async def add(self, name: str) -> Org:
        return await self._orgs.get_or_create(name)

    async def suggest(self, name: str) -> tuple[str, ...]:
        key = normalise_org_name(name)
        if not key:
            raise ValueError(f"company name {name!r} has no key once normalised")
        if self._policy.alias_suggestions_max < 1:
            raise ValueError("alias_suggestions_max must be at least 1")
        index = build_org_index(await self._orgs.all())
        org_id = match_org(name, index)
        candidates = code_alias_suggestions(name)
        try:
            tokens = name_tokens(key)
            forms = await self._tokens.devanagari_for(tokens)
            devanagari = (
                (" ".join(forms[t] for t in tokens),)
                if tokens and all(t in forms for t in tokens)
                else ()
            )
            candidates += devanagari + await self._suggester.suggest(name)
        except Exception as error:
            # Suggestions never prevent creation. Error type only: vendor messages may
            # contain caller-derived text. A model failure uses code suggestions only.
            _log.warning("alias_suggester_failed", error_type=type(error).__name__)
        seen = {key}
        if org_id is not None:
            seen.update(normalise_org_name(a) for a in index.orgs[org_id].aliases)
        result: list[str] = []
        for alias in candidates:
            alias_key = normalise_org_name(alias)
            if alias_key in seen or validate_alias(alias, org_id, index, self._policy) is not None:
                continue
            seen.add(alias_key)
            result.append(alias)
            if len(result) == self._policy.alias_suggestions_max:
                break
        return tuple(result)

    async def confirm_alias(self, org_id: OrgId, alias: str) -> None:
        index = build_org_index(await self._orgs.all())
        if org_id not in index.orgs:
            raise KeyError(f"no company with id {org_id}")
        rejection = validate_alias(alias, org_id, index, self._policy)
        if rejection is not None:
            raise AliasRejectedError(alias, rejection)
        await self._orgs.add_alias(org_id, alias)
