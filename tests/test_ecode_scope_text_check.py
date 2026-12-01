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
    CAVEAT_SCOPE_TEXT_HAS_TERMS,
    CAVEAT_SECTION_TEXT_IN_PARTS,
    SEARCH_OUTPUT_SCHEMA,
    SECTION_OUTPUT_SCHEMA,
    EcodePlugin,
)
from tests import test_ecode_heading_sections as headings
from tests.test_ecode_scoped_search import CONFIG, TOC, ZONING, _json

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


def _plugin(hits, content=DEFINITIONS, content_status=200):
    calls = []

    async def fake_get(path, params=None, **_kw):
        calls.append(path)
        if path.endswith("/code/toc"):
            return _json(TOC)
        if path.endswith("/search"):
            return _json({
                "results": hits, "query": params["query"], "page": "0",
                "maxPages": 1, "totalResultCount": len(hits),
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
