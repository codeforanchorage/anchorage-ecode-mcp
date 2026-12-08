"""Fixes from a review of the plugin (1.24.2).

- find_references: a four-part number is searched for with a wildcard, so
  the search also finds longer numbers that begin with it. Those are other
  sections: they are not the section itself and do not cite it.
- find_references: a letter after the last part of a four-part number.
- find_references: "nothing cites it" is not said while pages remain.
- get_section: a subsection of a four- or five-part section reads that
  section, not the three-part heading above it.
- recent_ordinances: an ordinance whose disposition is a whole title.
- search_code: curly quotation marks around the term in '"term" AND means'.
- An argument that belongs to another tool is refused, not dropped.
"""

import pytest
from jsonschema import validate

from plugins.ecode.plugin import (
    CAVEAT_DEFINITION_LOOKUP,
    CAVEAT_LONGER_NUMBERS_LEFT_OUT,
    CAVEAT_MORE_REFERENCES,
    CAVEAT_NO_REFERENCES_FOUND,
    CAVEAT_SUBSECTION_OF_SECTION,
    REFERENCES_OUTPUT_SCHEMA,
    EcodePlugin,
)
from tests.test_ecode_audit_2026_11_18 import (
    DEFINITION_HIT,
    DEFINITION_NODE,
    _codes,
    _route,
)
from tests.test_ecode_audit_2026_11_18 import plugin  # noqa: F401
from tests.test_ecode_references import _hit, _refs, _sent_query, _wire
from tests.test_ecode_scoped_search import _node


class TestLongerNumbersAreOtherSections:
    @pytest.mark.asyncio
    async def test_a_longer_number_is_neither_self_nor_a_citation(
        self, plugin  # noqa: F811
    ):
        _wire(plugin, [
            _hit("1", "§\xa023.10.104.1", "Own.", "x"),
            _hit("2", "§\xa023.10.104.1A", "Own subsection.", "x"),
            _hit("3", "§\xa023.10.104.15", "Another section.", "x"),
            _hit("4", "§\xa023.10.110", "Cites a longer number.",
                 "as required by 23.10.104.15 and 23.10.104.16.A"),
            _hit("5", "§\xa023.10.120", "Cites it.",
                 "under <em>23.10.104.1</em> and 23.10.104.13.2"),
            _hit("6", "§\xa023.10.130", "Cites a subsection.",
                 "see 23.10.104.1.2 ."),
            _hit("7", "§\xa023.10.140", "Number not in the excerpt.", "fees"),
        ])
        sc, text = await _refs(plugin, {"section": "23.10.104.1"})
        validate(sc, REFERENCES_OUTPUT_SCHEMA)
        assert sorted(r["guid"] for r in sc["references"]) == [
            "3", "5", "6", "7"
        ]
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_LONGER_NUMBERS_LEFT_OUT)
        assert note.startswith("1 hit(s)") and note in text

    @pytest.mark.asyncio
    async def test_three_part_numbers_are_unchanged(self, plugin):  # noqa: F811
        _wire(plugin, [
            _hit("1", "§\xa09.14.040", "Own.", "CAC 9.14.040"),
            _hit("2", "§\xa09.48.130", "Traffic offenses fine schedule.",
                 "§ 9.14.040A.3.a $200.00"),
        ])
        sc, _ = await _refs(plugin, {"section": "9.14.040"})
        assert [r["guid"] for r in sc["references"]] == ["2"]
        assert CAVEAT_LONGER_NUMBERS_LEFT_OUT not in _codes(sc)


class TestLetterAfterAFourPartNumber:
    @pytest.mark.parametrize(
        "given, number, base",
        [
            ("23.10.104.15A", "23.10.104.15A", "23.10.104.15"),
            ("23.10.104.15A.2", "23.10.104.15A.2", "23.10.104.15"),
            ("23.10.104.15(A)", "23.10.104.15.A", "23.10.104.15"),
            ("9.28.019.B", "9.28.019B", "9.28.019"),
        ],
    )
    def test_number_and_base(self, given, number, base):
        assert EcodePlugin._reference_arg({"section": given}) == (number, base)

    @pytest.mark.asyncio
    async def test_the_full_stop_is_kept_in_the_search(self, plugin):  # noqa: F811
        _wire(plugin, [])
        await _refs(plugin, {"section": "23.10.104.15A"})
        assert _sent_query(plugin) == "23.10.104.15A*"


class TestNothingCitesItWhilePagesRemain:
    @pytest.mark.asyncio
    async def test_first_page_of_several(self, plugin):  # noqa: F811
        own = [_hit(str(i), f"9.04.010B{{{i}}}", "A definition.")
               for i in range(20)]
        _wire(plugin, own, total=110, max_pages=6)
        sc, _ = await _refs(plugin, {"section": "9.04.010"})
        assert _codes(sc) == [CAVEAT_NO_REFERENCES_FOUND, CAVEAT_MORE_REFERENCES]
        message = sc["caveats"][0]["message"]
        assert "more pages remain" in message
        assert "No other part of the published code" not in message

    @pytest.mark.asyncio
    async def test_the_only_page(self, plugin):  # noqa: F811
        _wire(plugin, [_hit("1", "§\xa09.04.010", "Own.")])
        sc, _ = await _refs(plugin, {"section": "9.04.010"})
        assert sc["caveats"][0]["message"].startswith(
            "No other part of the published code cites 9.04.010."
        )


BUILDING_TOC = _node("AN6998", "", "", "Code", type_="code", kids=[
    _node("t23", "Title", "23", "Building Codes", "chapter", "Ttl 23", [
        _node("c2310", "Chapter", "23.10", "Administration", "article",
              "Ch 23.10", [
                  _node("h104", "Section", "§ 23.10.104", "Permits."),
                  _node("s10415", "Section", "§ 23.10.104.15", "Fees."),
              ]),
    ]),
])


def _building_upstream(path, params):
    if path.endswith("/code/toc"):
        return BUILDING_TOC
    if "/search" in path:
        return {"results": [], "totalResultCount": 0, "maxPages": 0}
    guid = path.rsplit("/", 1)[-1]
    number = {"h104": "23.10.104", "s10415": "23.10.104.15"}[guid]
    return {"id": guid, "number": f"§\xa0{number}", "title": "T.",
            "type": "section", "content": "Body text.", "attachments": {},
            "images": [], "children": []}


class TestSubsectionOfAFourPartSection:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "asked, sub",
        [("23.10.104.15.1A.1", "1A.1"), ("23.10.104.15A", "A")],
    )
    async def test_reads_the_longest_listed_section(
        self, plugin, asked, sub  # noqa: F811
    ):
        _route(plugin, _building_upstream)
        result = await plugin.execute_tool("get_section", {"guid": asked})
        assert result.success, result.error_message
        sc = result.structured_content
        assert sc["guid"] == "s10415"
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_SUBSECTION_OF_SECTION)
        assert f"Subsection {sub} was asked for" in note


class TestWholeTitleDisposition:
    def test_the_row_is_in_scope_for_its_title_and_chapters(self, plugin):  # noqa: F811
        rows = plugin._parse_ordinance_rows(
            "2026-41 4-14-2026 Amends zoning generally Title 21 0.1 "
            "2026-42 4-14-2026 Amends fees Ch. 9.28 0.1"
        )
        assert [r["chapters"] for r in rows] == [["Title 21"], ["9.28"]]
        whole = rows[0]["chapters"]
        assert EcodePlugin._ordinance_in_scope(whole, "21")
        assert EcodePlugin._ordinance_in_scope(whole, "21.05")
        assert not EcodePlugin._ordinance_in_scope(whole, "9")
        assert not EcodePlugin._ordinance_in_scope(whole, "R21")
        assert not EcodePlugin._ordinance_in_scope(whole, "Charter")
        assert EcodePlugin._ordinance_in_scope(rows[1]["chapters"], "9")
        assert not EcodePlugin._ordinance_in_scope(rows[1]["chapters"], "9.30")


class TestCurlyQuotesInTermAndMeans:
    @pytest.mark.asyncio
    async def test_the_marks_are_not_searched_for(self, plugin):  # noqa: F811
        asked = []

        def upstream(path, params):
            if "/code/content/" in path:
                return DEFINITION_NODE
            query = params.get("query", "")
            asked.append(query)
            hits = [DEFINITION_HIT] if query.startswith("title:") else []
            return {"results": hits, "page": "0",
                    "maxPages": 1 if hits else 0,
                    "totalResultCount": len(hits)}

        _route(plugin, upstream)
        result = await plugin.execute_tool(
            "search_code", {"query": '"“Labor agreement”" AND means'}
        )
        assert CAVEAT_DEFINITION_LOOKUP in _codes(result.structured_content)
        lookups = [q for q in asked if q.startswith("title:")]
        assert lookups and all("“" not in q and "”" not in q for q in lookups)


class TestArgumentOfAnotherTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool, arguments, name",
        [
            ("find_references", {"section": "9.14.040", "within": "Title 9"},
             "within"),
            ("get_sections", {"sections": ["111"], "offset": 40000}, "offset"),
            ("get_section", {"guid": "111", "page": 2}, "page"),
            ("find_ordinance", {"ordinance": "2026-40", "limit": 5}, "limit"),
        ],
    )
    async def test_it_is_refused_before_any_request(
        self, plugin, tool, arguments, name  # noqa: F811
    ):
        _wire(plugin, [])
        result = await plugin.execute_tool(tool, arguments)
        assert not result.success
        assert f"{tool} does not take `{name}`" in result.error_message
        assert plugin.client.get.await_count == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments",
        [
            {"section": "9.14.040", "within": None},
            {"section": "9.14.040", "reason": "a name no tool uses"},
        ],
    )
    async def test_null_and_unknown_names_are_still_ignored(
        self, plugin, arguments  # noqa: F811
    ):
        _wire(plugin, [])
        result = await plugin.execute_tool("find_references", arguments)
        assert result.success, result.error_message
