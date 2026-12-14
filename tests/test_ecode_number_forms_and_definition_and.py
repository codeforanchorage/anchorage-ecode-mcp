"""Numbers and queries written in forms the tools used to mishandle (1.24.1).

- find_references: a building-code section numbered in four or five parts
  ("23.10.104.15") lost the full stop before its last part and was searched
  for as "23.10.10415", so nothing ever cited it.
- search_code / find_definition `within`: a regulations title given by its
  number alone ("R21") was refused, though "21" was taken.
- search_code: '"term" AND means' matching nothing gets the definition
  lookup that '"term means"' already got.
- get_sections: several references written as one comma-separated string.
"""

import pytest
from jsonschema import validate

from plugins.ecode.plugin import (
    CAVEAT_DEFINITION_LOOKUP,
    CAVEAT_NO_MATCH_IN_CODE,
    SEARCH_OUTPUT_SCHEMA,
    EcodePlugin,
)
from tests.test_ecode_audit_2026_11_18 import (
    DEFINITION_HIT,
    DEFINITION_NODE,
    _codes,
    _route,
)
from tests.test_ecode_audit_2026_11_18 import plugin  # noqa: F401
from tests.test_ecode_batch_and_definitions import DEFS, SNOW, _routed_plugin
from tests.test_ecode_references import _refs, _sent_query, _wire
from tests.test_ecode_scoped_search import (
    EVERYWHERE,
    NAMED_TOC,
    _guids,
    _plugin,
    _run,
)


class TestBuildingCodePartNumbers:
    @pytest.mark.parametrize(
        "given, number, base",
        [
            ("23.10.104.15", "23.10.104.15", "23.10.104.15"),
            ("§ 23.70.702.1", "23.70.702.1", "23.70.702.1"),
            # a subsection of such a part, as the code writes it
            ("23.10.104.15.1A.1", "23.10.104.15.1A.1", "23.10.104.15"),
            ("23.10.104.15(A)(1)", "23.10.104.15.A.1", "23.10.104.15"),
            # unchanged: a subsection letter written after a full stop
            ("9.28.019.B.2", "9.28.019B.2", "9.28.019"),
            ("9.28.019B.2", "9.28.019B.2", "9.28.019"),
        ],
    )
    def test_number_and_base(self, given, number, base):
        assert EcodePlugin._reference_arg({"section": given}) == (number, base)

    @pytest.mark.asyncio
    async def test_the_full_stop_is_kept_in_the_search(self, plugin):  # noqa: F811
        _wire(plugin, [])
        sc, _ = await _refs(plugin, {"section": "23.10.104.15"})
        assert sc["section"] == "23.10.104.15"
        assert _sent_query(plugin) == "23.10.104.15*"

    @pytest.mark.asyncio
    async def test_a_sibling_part_is_a_reference_not_the_section_itself(
        self, plugin  # noqa: F811
    ):
        _wire(plugin, [
            {"id": "1", "number": "§\xa023.10.104.15", "title": "Own.",
             "text": "x", "type": "code"},
            {"id": "2", "number": "§\xa023.10.104.16", "title": "Sibling.",
             "text": "see 23.10.104.15", "type": "code"},
        ])
        sc, _ = await _refs(plugin, {"section": "23.10.104.15"})
        assert [r["guid"] for r in sc["references"]] == ["2"]


class TestWithinBareTitleNumber:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("within", ["R9", "r9"])
    async def test_regulations_title_by_number(self, within):
        p = _plugin({0: EVERYWHERE}, toc=NAMED_TOC)
        sc, _ = await _run(p, within)
        assert _guids(sc) == ["sr9"]
        assert sc["within"]["guid"] == "r9"

    @pytest.mark.asyncio
    async def test_code_title_by_number_still_works(self):
        p = _plugin({0: EVERYWHERE}, toc=NAMED_TOC)
        sc, _ = await _run(p, "9")
        assert _guids(sc) == ["s928020"]

    @pytest.mark.asyncio
    async def test_a_title_that_does_not_exist_is_named_as_such(self):
        p = _plugin({0: EVERYWHERE}, toc=NAMED_TOC)
        result = await p.execute_tool(
            "search_code", {"query": "fee", "within": "R77"}
        )
        assert not result.success
        assert "does not name a title" in result.error_message


def _and_means_upstream(path, params):
    if "/code/content/" in path:
        return DEFINITION_NODE
    query = params.get("query", "")
    hits = [DEFINITION_HIT] if query.startswith("title:") else []
    return {"results": hits, "page": "0", "maxPages": 1 if hits else 0,
            "totalResultCount": len(hits)}


class TestTermAndMeans:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            '"Labor agreement" AND means',
            '"Labor agreement" and "means"',
            '"labor agreement" AND shall mean',
            '+"Labor agreement" +means',
        ],
    )
    async def test_definition_is_looked_up(self, plugin, query):  # noqa: F811
        _route(plugin, _and_means_upstream)
        result = await plugin.execute_tool("search_code", {"query": query})
        sc, text = result.structured_content, result.content[0]["text"]
        validate(sc, SEARCH_OUTPUT_SCHEMA)

        assert sc["rows"] == [] and sc["total_count"] == 0
        # 'AND shall mean' leaves "mean" outside the AND, which gets its
        # own note; the definition lookup does not depend on it.
        assert [
            c for c in _codes(sc) if c != "and_or_without_parentheses"
        ] == [CAVEAT_NO_MATCH_IN_CODE, CAVEAT_DEFINITION_LOOKUP]
        assert sc["related_definitions"][0]["defined_in"] == "3.70.010"
        assert "means a collective bargaining agreement" in text
        # nothing to relax: the terms were already joined with AND
        assert "relaxed_match" not in sc
        assert "why the query did not match" in next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_DEFINITION_LOOKUP
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            '"Labor agreement" AND wages',
            '"Labor agreement" OR means',
            '"Labor agree*" AND means',
            '"Labor agreement" AND "wage" AND means',
        ],
    )
    async def test_other_queries_get_no_lookup(self, plugin, query):  # noqa: F811
        _route(plugin, _and_means_upstream)
        result = await plugin.execute_tool("search_code", {"query": query})
        sc = result.structured_content
        assert CAVEAT_DEFINITION_LOOKUP not in _codes(sc)
        assert "related_definitions" not in sc


class TestSectionsInOneString:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "given", ["111, 222", "111;222", "111,\n222,", " 111 , 222 "]
    )
    async def test_a_separated_string_is_split(self, given):
        p = _routed_plugin(content={"111": SNOW, "222": DEFS})
        result = await p.execute_tool("get_sections", {"sections": given})
        assert result.success, result.error_message
        assert [s["requested"] for s in result.structured_content["sections"]] == [
            "111", "222",
        ]

    @pytest.mark.parametrize(
        "given, expected",
        [
            # a name with a comma in it is one reference
            ("Charter, Article IV", ["Charter, Article IV"]),
            ("21.05.010, 21.05.020", ["21.05.010", "21.05.020"]),
            ("21.05.010", ["21.05.010"]),
        ],
    )
    def test_only_numbers_and_guids_are_split(self, given, expected):
        assert EcodePlugin._sections_arg({"sections": given})[0] == expected
