"""Small corrections to what results say (1.25.1).

* find_references lists fewer places than its count of hits and did not
  say why;
* a PDF link passed as a guid was called a "search result" wherever it
  came from;
* get_section refused a subsection written in parentheses;
* find showed one occurrence of a phrase that a long paragraph has
  several times.

(The last part of a section no longer carries the "truncated" code: see
test_ecode_section_continuation. The scoped no-definition note: see
test_ecode_search_waves_and_definition_scope.)
"""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from jsonschema import validate

from plugins.ecode.plugin import (
    REFERENCES_OUTPUT_SCHEMA,
    SECTION_FIND_PASSAGE_CHARS,
    SECTION_FIND_WINDOWS,
    EcodePlugin,
)
from tests.test_ecode_section_find_and_subsection import (  # noqa: F401
    _get,
    _section,
    _wire,
    plugin,
)


def _hit(guid, number, title, text):
    return {"id": guid, "number": number, "title": title, "text": text,
            "type": "code"}


async def _references(plugin, hits):  # noqa: F811
    body = {"results": hits, "totalResultCount": len(hits), "maxPages": 1}
    plugin.client = MagicMock()
    plugin.client.get = AsyncMock(
        return_value=httpx.Response(
            200, json=body,
            request=httpx.Request("GET", "https://api.ecode360.com/v1/x"),
        )
    )
    result = await plugin.execute_tool(
        "find_references", {"section": "7.40.020"}
    )
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, REFERENCES_OUTPUT_SCHEMA)
    return sc, result.content[0]["text"]


class TestReferenceCount:
    @pytest.mark.asyncio
    async def test_the_section_s_own_hits_are_accounted_for(self, plugin):  # noqa: F811
        sc, text = await _references(plugin, [
            _hit("700", "§ 7.40.020", "Fences and walls.", "7.40.020 Fences"),
            _hit("701", "7.40.020A", "Fences and walls.", "A fence may"),
            _hit("900", "§ 14.60.030", "Fine schedule.",
                 "§ 7.40.020B Fence too high $50.00"),
        ])
        assert sc["total_count"] == 3
        assert len(sc["references"]) == 1
        assert sc["summary"].startswith("1 place(s) citing 7.40.020")
        assert "2 further hit(s) on this page are the section's own text" in (
            sc["summary"]
        )
        assert sc["summary"] in text

    @pytest.mark.asyncio
    async def test_nothing_is_added_when_every_hit_is_listed(self, plugin):  # noqa: F811
        sc, _ = await _references(plugin, [
            _hit("900", "§ 14.60.030", "Fine schedule.",
                 "§ 7.40.020B Fence too high $50.00"),
        ])
        assert "further hit" not in sc["summary"]


class TestPdfLinkAsGuid:
    @pytest.mark.asyncio
    async def test_the_message_fits_a_link_from_anywhere(self, plugin):  # noqa: F811
        _wire(plugin)
        result = await plugin.execute_tool(
            "get_section",
            {"guid": "https://live.ecode360.com/attachment/1/Table.pdf"},
        )
        assert not result.success
        assert "attachment list" in result.error_message
        assert "read_attachment" in result.error_message


class TestSubsectionInParentheses:
    @pytest.mark.parametrize(
        "written, plain",
        [
            ("9.28.019(B)(2)", "9.28.019B.2"),
            ("§ 9.28.019(B)", "§ 9.28.019B"),
            ("9.28.019 (B)(2)(a)", "9.28.019B.2.a"),
            # A number straight after the section number is a further
            # part of that number, not a subsection.
            ("23.10.104(15)", "23.10.104.15"),
            ("23.10.104(15)(A)", "23.10.104.15.A"),
            # Left as they came.
            ("9.28.019B.2", "9.28.019B.2"),
            ("49401992", "49401992"),
            ("Chapter 9.28", "Chapter 9.28"),
            ("9.28.019()", "9.28.019()"),
            ("(B)", "(B)"),
        ],
    )
    def test_the_form_the_code_writes(self, written, plain):
        assert EcodePlugin._plain_subsection_ref(written) == plain

    def test_other_values_pass_through(self):
        assert EcodePlugin._plain_subsection_ref(None) is None
        assert EcodePlugin._plain_subsection_ref(5) == 5

    @pytest.mark.asyncio
    async def test_get_section_reads_it(self, plugin):  # noqa: F811
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020(B)(2)(a)")
        assert sc["guid"] == "705"
        assert sc["subsection"]["path"] == "B.2.a"

    @pytest.mark.parametrize(
        "written, searched, base",
        [
            ("23.10.104(15)", "23.10.104.15", "23.10.104.15"),
            ("9.28.019(B)(2)", "9.28.019B.2", "9.28.019"),
            ("23.10.104.15", "23.10.104.15", "23.10.104.15"),
        ],
    )
    def test_find_references_reads_a_numeric_level_the_same_way(
        self, written, searched, base
    ):
        assert EcodePlugin._reference_arg({"section": written}) == (
            searched, base,
        )


class TestSeveralOccurrencesInALongParagraph:
    @staticmethod
    def _long(occurrences, gap=300):
        """One paragraph with 'razor wire' `occurrences` times, far apart."""
        filler = "word " * gap
        return filler + filler.join(["razor wire"] * occurrences) + " " + filler

    @pytest.mark.asyncio
    async def test_each_occurrence_is_shown(self, plugin):  # noqa: F811
        section = _section()
        section["children"][0]["content"] = self._long(3)
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="razor wire")
        match = sc["find"]["matches"][0]
        assert match["count"] == 3 and match["complete"] is False
        parts = match["text"].split("\n")
        assert len(parts) == 3
        assert all("razor wire" in part for part in parts)
        assert "[parts of a long paragraph]" in text
        # Together they take no more room than one long passage did.
        assert len(match["text"]) < 2 * SECTION_FIND_PASSAGE_CHARS

    @pytest.mark.asyncio
    async def test_no_more_than_the_limit(self, plugin):  # noqa: F811
        section = _section()
        section["children"][0]["content"] = self._long(SECTION_FIND_WINDOWS + 3)
        _wire(plugin, section)
        sc, _ = await _get(plugin, guid="7.40.020", find="razor wire")
        match = sc["find"]["matches"][0]
        assert match["count"] == SECTION_FIND_WINDOWS + 3
        assert len(match["text"].split("\n")) == SECTION_FIND_WINDOWS

    @pytest.mark.asyncio
    async def test_occurrences_close_together_share_a_part(self, plugin):  # noqa: F811
        section = _section()
        section["children"][0]["content"] = (
            "word " * 300 + "razor wire and razor wire " + "word " * 300
        )
        _wire(plugin, section)
        sc, _ = await _get(plugin, guid="7.40.020", find="razor wire")
        match = sc["find"]["matches"][0]
        assert match["count"] == 2
        assert "\n" not in match["text"]
        assert match["text"].count("razor wire") == 2

    @pytest.mark.asyncio
    async def test_one_occurrence_keeps_the_whole_allowance(self, plugin):  # noqa: F811
        section = _section()
        section["children"][0]["content"] = self._long(1)
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="razor wire")
        match = sc["find"]["matches"][0]
        assert len(match["text"]) > SECTION_FIND_PASSAGE_CHARS - 20
        assert "[part of a long paragraph]" in text
