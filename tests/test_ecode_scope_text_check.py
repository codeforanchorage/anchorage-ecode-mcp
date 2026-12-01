"""Two places where the server's answer disagreed with the code's text.

1. search_code(within=<one section>) that finds nothing: the publisher's
   search does not match a phrase against a defined term printed in
   quotation marks, so a definitions section can hold the very words the
   search missed. The server reads the section and says so.
2. A heading section whose only content is a history note still lists the
   sections numbered under it.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from jsonschema import validate

from plugins.ecode.config_schema import EcodePluginConfig
from plugins.ecode.plugin import (
    CAVEAT_NO_MATCH_IN_CODE,
    CAVEAT_NO_MATCH_IN_SCOPE,
    CAVEAT_SCOPE_SCAN_PARTIAL,
    CAVEAT_SCOPE_TEXT_HAS_TERMS,
    CAVEAT_SECTION_TEXT_IN_PARTS,
    SCOPE_SCAN_PAGES,
    SEARCH_OUTPUT_SCHEMA,
    SECTION_OUTPUT_SCHEMA,
    EcodePlugin,
)
from tests import test_ecode_heading_sections as headings
from tests.test_ecode_scoped_search import (
    CONFIG,
    TOC,
    ZONING,
    _hit,
    _json,
    _node,
)

DEFINITIONS = {
    "id": "s904010",
    "number": "§\xa09.04.010",
    "title": "Definitions.",
    "type": "section",
    "content": "The following words have the meanings given here:",
    "attachments": {},
    "images": [],
    "children": [
        {"id": "d1", "number": "", "title": '"Motor carrier"',
         "type": "definition", "children": [], "attachments": {},
         "images": [],
         "content": '"Motor carrier" means a person who carries freight '
                    "for hire."},
    ],
}


def _plugin(hits, content=DEFINITIONS, content_status=200, toc=TOC,
            max_pages=1):
    calls = []

    async def fake_get(path, params=None, **_kw):
        calls.append(path)
        if path.endswith("/code/toc"):
            return _json(toc)
        if path.endswith("/search"):
            return _json({
                "results": hits, "query": params["query"], "page": "0",
                "maxPages": max_pages,
                "totalResultCount": len(hits) * max_pages,
            })
        if "/code/content/" in path:
            return _json(content if content_status == 200
                         else {"message": "boom"}, content_status)
        return _json({"message": "unexpected"}, 404)

    p = EcodePlugin(CONFIG)
    p.plugin_config = EcodePluginConfig(**CONFIG)
    p.client = MagicMock()
    p.client.get = AsyncMock(side_effect=fake_get)
    p.calls = calls
    return p


async def _search(plugin, query, within="9.04.010"):
    result = await plugin.execute_tool(
        "search_code", {"query": query, "within": within})
    assert result.success, result.error_message
    validate(result.structured_content, SEARCH_OUTPUT_SCHEMA)
    return result.structured_content, result.content[0]["text"]


def _codes(structured):
    return [c["code"] for c in structured["caveats"]]


class TestSectionScopeTextCheck:
    @pytest.mark.asyncio
    async def test_words_the_search_missed_are_reported(self):
        sc, text = await _search(_plugin([ZONING]), '"motor carrier"')

        assert sc["rows"] == []
        assert _codes(sc) == [
            CAVEAT_NO_MATCH_IN_SCOPE, CAVEAT_SCOPE_TEXT_HAS_TERMS]
        message = sc["caveats"][1]["message"]
        assert 'does contain "motor carrier"' in message
        assert "get_section (guid s904010)" in message
        assert "Note: " + message in text

    @pytest.mark.asyncio
    async def test_reported_when_the_query_matched_nothing_at_all(self):
        sc, _ = await _search(_plugin([]), '"motor carrier" AND freight')

        assert CAVEAT_NO_MATCH_IN_CODE in _codes(sc)
        message = sc["caveats"][-1]["message"]
        assert sc["caveats"][-1]["code"] == CAVEAT_SCOPE_TEXT_HAS_TERMS
        assert '"motor carrier", "freight"' in message

    @pytest.mark.asyncio
    async def test_nothing_added_when_the_text_lacks_the_words(self):
        p = _plugin([ZONING])
        sc, _ = await _search(p, '"school bus" OR tractor')

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]
        assert any("/code/content/s904010" in c for c in p.calls)

    @pytest.mark.asyncio
    async def test_a_wildcard_matches_a_longer_word(self):
        sc, _ = await _search(_plugin([ZONING]), "carr* AND zebra")

        assert 'does contain "carr"*.' in sc["caveats"][-1]["message"]

    @pytest.mark.asyncio
    async def test_excluded_and_heading_terms_are_not_looked_for(self):
        sc, _ = await _search(
            _plugin([ZONING]),
            'zebra NOT freight -person title:"motor carrier"')

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]

    @pytest.mark.asyncio
    async def test_a_word_inside_a_longer_word_is_not_a_match(self):
        sc, _ = await _search(_plugin([ZONING]), "carrie")

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]

    @pytest.mark.asyncio
    async def test_a_failed_read_leaves_the_result_as_it_was(self):
        sc, _ = await _search(
            _plugin([ZONING], content_status=500), '"motor carrier"')

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]

    @pytest.mark.asyncio
    async def test_a_wider_scope_is_not_read(self):
        p = _plugin([ZONING])
        sc, _ = await _search(p, '"motor carrier"', within="Chapter 9.04")

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]
        assert not any("/code/content/" in c for c in p.calls)

    @pytest.mark.asyncio
    async def test_not_read_when_the_search_found_the_section(self):
        from tests.test_ecode_scoped_search import DEFS_9

        p = _plugin([DEFS_9])
        sc, _ = await _search(p, '"motor carrier"')

        assert len(sc["rows"]) == 1
        assert not any("/code/content/" in c for c in p.calls)

    @pytest.mark.asyncio
    async def test_common_words_are_not_reported(self):
        sc, _ = await _search(
            _plugin([ZONING]), "is a zebra allowed for the person")

        message = sc["caveats"][-1]["message"]
        assert sc["caveats"][-1]["code"] == CAVEAT_SCOPE_TEXT_HAS_TERMS
        assert 'does contain "person".' in message
        for word in ('"is"', '"for"', '"the"'):
            assert word not in message

    @pytest.mark.asyncio
    async def test_only_common_words_found_adds_nothing(self):
        sc, _ = await _search(_plugin([ZONING]), 'zebra for the who "a" "The"')

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]

    @pytest.mark.asyncio
    async def test_a_common_word_inside_a_phrase_is_kept(self):
        sc, _ = await _search(_plugin([ZONING]), '"for hire"')

        assert 'does contain "for hire".' in sc["caveats"][-1]["message"]

    @pytest.mark.asyncio
    async def test_terms_the_text_lacks_are_named(self):
        sc, _ = await _search(_plugin([]), '"motor carrier" AND zebra')

        message = sc["caveats"][-1]["message"]
        assert 'does contain "motor carrier".' in message
        assert 'It does not contain "zebra"' in message
        assert "Do not treat the words found as absent" in message

    @pytest.mark.asyncio
    async def test_a_wildcard_inside_a_word_is_not_looked_for(self):
        sc, _ = await _search(_plugin([ZONING]), "fr*t OR c?rrier")

        assert _codes(sc) == [CAVEAT_NO_MATCH_IN_SCOPE]

    @pytest.mark.asyncio
    async def test_a_partial_scan_is_not_blamed_on_the_search(self):
        p = _plugin([ZONING], max_pages=SCOPE_SCAN_PAGES + 1)
        sc, _ = await _search(p, "freight")

        assert CAVEAT_SCOPE_SCAN_PARTIAL in _codes(sc)
        message = sc["caveats"][-1]["message"]
        assert sc["caveats"][-1]["code"] == CAVEAT_SCOPE_TEXT_HAS_TERMS
        assert message.startswith("The hits checked so far include none")
        assert "publisher's search" not in message
        assert "get_section (guid s904010)" in message


HEADING_TOC = {
    **TOC,
    "children": [
        *TOC["children"],
        _node("t23", "Title", "23", "Building Codes", "chapter", "Ttl 23", [
            _node("ch2399", "Chapter", "23.99", "APPEALS", "article",
                  "Ch 23.99", [
                _node("h100", "Section", "§ 23.99.100", "Appeals."),
                _node("p1", "Section", "§ 23.99.100.1", "Filing."),
                _node("p2", "Section", "§ 23.99.100.2", "Hearing."),
                _node("s200", "Section", "§ 23.99.200", "Fees."),
            ]),
        ]),
    ],
}


class TestScopeOfAHeadingSection:
    """A heading section's text sits in the sections numbered under it,
    which the outline lists beside it."""

    @pytest.mark.asyncio
    async def test_a_search_within_a_heading_takes_in_its_parts(self):
        hits = [
            _hit("p2", "§ 23.99.100.2", "Hearing."),
            _hit("s200", "§ 23.99.200", "Fees."),
        ]
        p = _plugin(hits, toc=HEADING_TOC)
        sc, _ = await _search(p, "hearing", within="23.99.100")

        assert [r["guid"] for r in sc["rows"]] == ["p2"]

    @pytest.mark.asyncio
    async def test_a_part_as_scope_does_not_take_in_its_siblings(self):
        hits = [_hit("p2", "§ 23.99.100.2", "Hearing.")]
        p = _plugin(hits, toc=HEADING_TOC, content_status=500)
        sc, _ = await _search(p, "hearing", within="23.99.100.1")

        assert sc["rows"] == []

    @pytest.mark.asyncio
    async def test_the_scope_is_named_without_a_doubled_full_stop(self):
        p = _plugin([ZONING], content_status=500)
        sc, text = await _search(p, "zebra")

        message = sc["caveats"][0]["message"]
        assert "Definitions. The query" in message
        assert ".." not in message
        p = _plugin([ZONING], content_status=500)
        sc, _ = await _search(p, "zebra", within="s904010")
        assert "Section 9.04.010 Definitions. " in sc["caveats"][0]["message"]


class TestHeadingWithHistoryNote:
    @pytest.mark.asyncio
    async def test_a_heading_with_only_a_history_note_lists_its_parts(self):
        noted = headings._section(
            "h100", "§\xa023.99.100", "Appeals.",
            "(AO No. 2020-85, §\xa01, 10-27-2020)")
        p = headings._plugin({"h100": noted})
        result = await p.execute_tool("get_section", {"guid": "h100"})

        assert result.success, result.error_message
        sc = result.structured_content
        validate(sc, SECTION_OUTPUT_SCHEMA)
        assert [x["guid"] for x in sc["parts"]] == ["p1", "p2", "p21"]
        assert CAVEAT_SECTION_TEXT_IN_PARTS in _codes(sc)
        # The note itself is still shown and parsed.
        assert "AO No. 2020-85" in result.content[0]["text"]
        assert sc["history"]["latest_date"] == "2020-10-27"

    @pytest.mark.asyncio
    async def test_title_then_history_note_is_still_a_heading(self):
        noted = headings._section(
            "h100", "§\xa023.99.100", "Appeals.",
            "Appeals. (AO No. 2020-85, §\xa01, 10-27-2020)")
        p = headings._plugin({"h100": noted})
        result = await p.execute_tool("get_section", {"guid": "h100"})

        assert len(result.structured_content["parts"]) == 3

    @pytest.mark.asyncio
    async def test_text_with_a_history_note_is_not_a_heading(self):
        full = headings._section(
            "h100", "§\xa023.99.100", "Appeals.",
            "An appeal may be filed within 30 days. "
            "(AO No. 2020-85, §\xa01, 10-27-2020)")
        p = headings._plugin({"h100": full})
        result = await p.execute_tool("get_section", {"guid": "h100"})

        assert result.structured_content["parts"] == []
