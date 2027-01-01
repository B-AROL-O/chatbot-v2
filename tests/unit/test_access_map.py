"""App roles -> document access (ADR-0009): the mapping file, the ``where`` it becomes, and
that Chroma and the lexical index apply that ``where`` as intended.

No model, no network: Chroma is in memory with hand-made vectors, the lexical index is a
tmp SQLite file.
"""

from __future__ import annotations

import chromadb
import pytest

from sme_chatbot.api.access_map import load_access_map, parse_access_map
from sme_chatbot.core.events import AccessGrant, RequestIdentity
from sme_chatbot.tools.access_filter import build_where
from sme_chatbot.tools.lexical_index import LexicalIndex, _translate

_SENTINEL = "__none__"

MAP = {
    "roles": {
        "Chatbot.Staff": {"unrestricted": True},
        "Chatbot.Acme": {"customers": ["ACME"]},
        "Chatbot.Service90002": {"serials": [90002], "categories": ["Manual"]},
    }
}

# document_id -> (customer, serial, category), as ingestion stores them (lowercase).
LIBRARY = {
    "acme-manual": ("acme", "90001", "manual"),
    "acme-cert": ("acme", "90001", "certification"),
    "beta-manual": ("beta", "90002", "manual"),
    "beta-report": ("beta", "90002", "report"),
    "gamma-manual": ("gamma", "90003", "manual"),
}


def _identity(*roles: str, **kwargs) -> RequestIdentity:
    return RequestIdentity(user_id="u", grants=parse_access_map(MAP).grants_for(list(roles)), **kwargs)


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------


def test_a_role_grants_its_keys_lowercased_and_a_numeric_serial_as_text():
    mapping = parse_access_map(MAP)
    assert mapping.roles["Chatbot.Staff"] is None
    assert mapping.roles["Chatbot.Acme"] == AccessGrant(values={"customer": ("acme",)})
    assert mapping.roles["Chatbot.Service90002"] == AccessGrant(
        values={"category": ("manual",), "serial": ("90002",)}
    )


def test_roles_combine_and_an_unrestricted_one_wins():
    mapping = parse_access_map(MAP)
    assert mapping.grants_for(["Chatbot.Acme", "Chatbot.Service90002"]) == [
        mapping.roles["Chatbot.Acme"],
        mapping.roles["Chatbot.Service90002"],
    ]
    assert mapping.grants_for(["Chatbot.Acme", "Chatbot.Staff"]) is None


@pytest.mark.parametrize("roles", [[], ["Other.Role"], ["chatbot.acme"], None, "Chatbot.Acme", [42]])
def test_a_token_with_no_mapped_role_is_granted_nothing(roles):
    # Exact comparison, as Entra issues roles; a claim that is not a list grants nothing.
    assert parse_access_map(MAP).grants_for(roles) == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (None, "exactly one top-level key"),
        ({"roles": {}, "extra": 1}, "exactly one top-level key"),
        ({"roles": {}}, "at least one app role"),
        ({"roles": {"R": {}}}, "give unrestricted"),
        ({"roles": {"R": None}}, "give unrestricted"),
        ({"roles": {"R": {"customer": ["acme"]}}}, "unknown key"),
        ({"roles": {"R": {"unrestricted": "yes"}}}, "unrestricted must be true"),
        ({"roles": {"R": {"unrestricted": True, "customers": ["acme"]}}}, "stand alone"),
        ({"roles": {"R": {"customers": []}}}, "non-empty list"),
        ({"roles": {"R": {"customers": "acme"}}}, "non-empty list"),
        ({"roles": {"R": {"serials": [" "]}}}, "invalid value"),
        ({"roles": {"R": {"serials": [True]}}}, "invalid value"),
    ],
)
def test_a_file_that_would_not_mean_what_it_says_is_refused(data, message):
    with pytest.raises(ValueError, match=message):
        parse_access_map(data)


def test_loading_names_the_file_in_every_error(tmp_path):
    with pytest.raises(ValueError, match="ACCESS_MAP_FILE=.*can't be read"):
        load_access_map(str(tmp_path / "missing.yaml"))
    bad = tmp_path / "bad.yaml"
    bad.write_text("roles: [unclosed", encoding="utf-8")
    with pytest.raises(ValueError, match="ACCESS_MAP_FILE=.*not valid YAML"):
        load_access_map(str(bad))
    wrong = tmp_path / "wrong.yaml"
    wrong.write_text("roles:\n  R:\n    tenants: [x]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ACCESS_MAP_FILE=.*unknown key"):
        load_access_map(str(wrong))


def test_a_valid_file_loads(tmp_path):
    path = tmp_path / "access.yaml"
    path.write_text(
        'roles:\n  Chatbot.Staff:\n    unrestricted: true\n  Chatbot.Service90002:\n    serials: ["90002"]\n',
        encoding="utf-8",
    )
    assert set(load_access_map(str(path)).roles) == {"Chatbot.Staff", "Chatbot.Service90002"}


# ---------------------------------------------------------------------------
# The where filter
# ---------------------------------------------------------------------------


def test_an_unrestricted_identity_adds_no_clause():
    assert build_where(_identity("Chatbot.Staff")) is None


def test_no_grant_matches_nothing():
    assert build_where(_identity()) == {"document_id": {"$in": [_SENTINEL]}}


def test_one_grant_is_bare_and_its_keys_are_anded():
    assert build_where(_identity("Chatbot.Acme")) == {"customer": {"$in": ["acme"]}}
    assert build_where(_identity("Chatbot.Service90002")) == {
        "$and": [{"category": {"$in": ["manual"]}}, {"serial": {"$in": ["90002"]}}]
    }


def test_grants_of_several_roles_are_ored_and_other_filters_anded_with_them():
    where = build_where(_identity("Chatbot.Acme", "Chatbot.Service90002"), category="Certification")
    assert where == {
        "$and": [
            {
                "$or": [
                    {"customer": {"$in": ["acme"]}},
                    {"$and": [{"category": {"$in": ["manual"]}}, {"serial": {"$in": ["90002"]}}]},
                ]
            },
            {"category": "certification"},
        ]
    }


# ---------------------------------------------------------------------------
# Chroma applies it: the only access gate
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def library():
    collection = chromadb.EphemeralClient().get_or_create_collection("access_map_test")
    ids = list(LIBRARY)
    collection.add(
        ids=ids,
        documents=[f"documento {doc}" for doc in ids],
        metadatas=[
            {"document_id": doc, "customer": c, "serial": s, "category": k} for doc, (c, s, k) in LIBRARY.items()
        ],
        embeddings=[[1.0, float(i)] for i in range(len(ids))],
    )
    return collection


def _visible(collection, identity: RequestIdentity, **filters) -> set[str]:
    where = build_where(identity, **filters)
    return set(collection.get(where=where)["ids"]) if where else set(collection.get()["ids"])


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ((), set()),
        (("Other.Role",), set()),
        (("Chatbot.Acme",), {"acme-manual", "acme-cert"}),
        (("Chatbot.Service90002",), {"beta-manual"}),
        (("Chatbot.Acme", "Chatbot.Service90002"), {"acme-manual", "acme-cert", "beta-manual"}),
        (("Chatbot.Staff",), set(LIBRARY)),
    ],
)
def test_each_role_set_sees_exactly_its_documents(library, roles, expected):
    assert _visible(library, _identity(*roles)) == expected


def test_filters_and_the_request_scope_only_narrow_the_roles(library):
    acme = _identity("Chatbot.Acme")
    assert _visible(library, acme, category="certification") == {"acme-cert"}
    assert _visible(library, acme, customer="beta") == set()
    assert _visible(library, acme, serial="90002") == set()
    # A chat request's scope.machines cannot reach beyond the roles either.
    assert _visible(library, _identity("Chatbot.Acme", permitted_serials=["90001", "90002"])) == {
        "acme-manual",
        "acme-cert",
    }
    assert _visible(library, _identity("Chatbot.Service90002", permitted_serials=["90001"])) == set()


# ---------------------------------------------------------------------------
# The lexical index keeps restricted callers' recall
# ---------------------------------------------------------------------------


def test_the_lexical_prefilter_translates_the_grants():
    clauses, params = _translate(build_where(_identity("Chatbot.Acme", "Chatbot.Service90002")))
    assert clauses == ["((m.customer IN (?)) OR (m.category IN (?) AND m.serial IN (?)))"]
    assert params == ["acme", "manual", "90002"]


def test_an_alternative_the_lexical_index_cannot_express_drops_the_whole_or():
    # Dropping it only widens the candidates; Chroma's re-fetch still applies the grants.
    assert _translate({"$or": [{"customer": "acme"}, {"version_id": {"$ne": "v1"}}]}) == ([], [])


def test_the_lexical_index_returns_only_the_granted_candidates(tmp_path):
    index = LexicalIndex(tmp_path / "lexical.sqlite3")
    try:
        ids = list(LIBRARY)
        index.add(
            ids,
            ["coppia di serraggio della testa"] * len(ids),
            [{"document_id": doc, "customer": c, "serial": s, "category": k} for doc, (c, s, k) in LIBRARY.items()],
        )
        where = build_where(_identity("Chatbot.Acme", "Chatbot.Service90002"))
        assert set(index.search("coppia serraggio", limit=10, where=where)) == {
            "acme-manual",
            "acme-cert",
            "beta-manual",
        }
    finally:
        index.close()
