"""App role -> document access, from the YAML file ``ACCESS_MAP_FILE`` names (ADR-0009).

::

    roles:
      Chatbot.Staff:
        unrestricted: true
      Chatbot.Service.90001:
        serials: ["90001"]
        categories: [manual]

A role grants the whole library (``unrestricted: true``) or the chunks whose
``customer``, ``serial`` and ``category`` match its lists: the keys of one role
combine with AND, a caller's roles with OR. A role the file does not name grants
nothing. Anything else in the file is an error, raised at startup.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sme_chatbot.core.events import AccessGrant

# File key -> chunk metadata key (access_filter.build_where lowercases these values).
GRANT_KEYS = {"customers": "customer", "serials": "serial", "categories": "category"}


@dataclass(frozen=True)
class AccessMap:
    """The parsed file: each role's grant, ``None`` for an unrestricted role."""

    roles: dict[str, AccessGrant | None]

    def grants_for(self, roles: object) -> list[AccessGrant] | None:
        """What a token's ``roles`` claim allows: ``None`` = everything, ``[]`` = nothing.

        Roles are compared exactly, as Entra issues them. A claim that is not a
        list of strings grants nothing.
        """
        if not isinstance(roles, list):
            return []
        grants: list[AccessGrant] = []
        for role in roles:
            if not isinstance(role, str) or role not in self.roles:
                continue
            grant = self.roles[role]
            if grant is None:
                return None
            if grant not in grants:
                grants.append(grant)
        return grants


def _values(role: str, key: str, raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"role {role!r}: {key} must be a non-empty list")
    values = []
    for item in raw:
        # YAML reads an unquoted 90001 as a number; a serial is still meant.
        if isinstance(item, bool) or not isinstance(item, (str, int)) or not str(item).strip():
            raise ValueError(f"role {role!r}: {key} has an invalid value {item!r}")
        values.append(str(item).strip().lower())
    return tuple(sorted(set(values)))


def parse_access_map(data: object) -> AccessMap:
    """Validate the loaded YAML; raises ``ValueError`` naming the first problem."""
    if not isinstance(data, dict) or set(data) != {"roles"}:
        raise ValueError("the file must have exactly one top-level key, roles")
    roles = data["roles"]
    if not isinstance(roles, dict) or not roles:
        raise ValueError("roles must map at least one app role to its grant")
    parsed: dict[str, AccessGrant | None] = {}
    for role, spec in roles.items():
        if not isinstance(role, str) or not role.strip():
            raise ValueError(f"invalid role name {role!r}")
        if not isinstance(spec, dict) or not spec:
            raise ValueError(f"role {role!r}: give unrestricted: true, or customers, serials or categories")
        unknown = set(spec) - set(GRANT_KEYS) - {"unrestricted"}
        if unknown:
            raise ValueError(f"role {role!r}: unknown key(s) {', '.join(sorted(map(str, unknown)))}")
        if "unrestricted" in spec:
            if spec["unrestricted"] is not True or len(spec) != 1:
                raise ValueError(f"role {role!r}: unrestricted must be true and stand alone")
            parsed[role] = None
            continue
        parsed[role] = AccessGrant(
            values={GRANT_KEYS[key]: _values(role, key, raw) for key, raw in sorted(spec.items())}
        )
    return AccessMap(roles=parsed)


def load_access_map(path: str) -> AccessMap:
    """Read and validate the file; raises ``ValueError`` with the path in the message."""
    import yaml

    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"ACCESS_MAP_FILE={path!r} can't be read: {exc.strerror or exc}") from None
    except yaml.YAMLError as exc:
        raise ValueError(f"ACCESS_MAP_FILE={path!r} is not valid YAML: {exc}") from None
    try:
        return parse_access_map(data)
    except ValueError as exc:
        raise ValueError(f"ACCESS_MAP_FILE={path!r}: {exc}") from None
