"""Reading one subsection, and finding words inside a section (1.25.0).

A long section came back whole, or in parts by character offset, with no
way to ask where in it a phrase is or to read one subsection. Both now
work from the content of the section, which is a tree of its
subsections, each with its own label:

* get_section("7.40.020B.2") returns subsection B.2 and what is under it;
* get_section("7.40.020", find="chain link") lists the paragraphs that
  contain the phrase, each with the reference to read it by.

The section used here was written for these tests.
"""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from jsonschema import validate

from plugins.ecode.config_schema import EcodePluginConfig
from plugins.ecode.plugin import (
    CAVEAT_FIND_MORE_MATCHES,
    CAVEAT_FIND_NO_MATCH,
    CAVEAT_FIND_WORDS_NOT_PHRASE,
    CAVEAT_RENDERED_TEXT_TRUNCATED,
    CAVEAT_SECTION_FIND,
    CAVEAT_SUBSECTION_OF_SECTION,
    CAVEAT_SUBSECTION_ONLY,
    SECTION_FIND_LISTED,
    SECTION_FIND_PASSAGE_CHARS,
    SECTION_OUTPUT_SCHEMA,
    SECTIONS_OUTPUT_SCHEMA,
    EcodePlugin,
)

TITLE = "Fences and walls."


def _item(guid, number, content, children=()):
    return {"id": guid, "number": number, "title": TITLE, "content": content,
            "type": "subsection", "subtype": "litem", "label": None,
            "attachments": {}, "images": [], "children": list(children)}


def _section():
    return {
        "id": "700", "number": "§ 7.40.020", "title": TITLE,
        "type": "section", "attachments": {}, "images": [],
        "content": TITLE + " (AO No. 2001-5, § 1, 3-6-2001)",
        "children": [
            _item("701", "A.", "A fence may be built on a lot line."),
            _item("702", "B.", "Height. A fence shall not exceed:", [
                _item("703", "1.", "Four feet in a front setback."),
                _item("704", "2.", "Eight feet elsewhere, except that:", [
                    _item("705", "a.", "A chain link fence around a "
                          "sports court may be twelve feet high."),
                    _item("706", "b.", "A fence of barbed wire is "
                          "allowed only in an industrial district."),
                ]),
            ]),
            _item("707", "C.", "Barbed wire and chain link are not "
                  "allowed in a front setback.   Chain  link is allowed "
                  "elsewhere."),
        ],
    }


@pytest.fixture
def plugin():
    cfg = {
        "enabled": True,
        "base_url": "https://api.ecode360.com",
        "customer_id": "AN6998",
        "city_name": "Municipality of Anchorage",
        "timeout": 20,
    }
    p = EcodePlugin(cfg)
    p.plugin_config = EcodePluginConfig(**cfg)
    return p


def _wire(plugin, section=None):
    """A code with one section, 7.40.020, found by number through search."""
    section = section or _section()

    async def get(path, params=None, **_):
        params = params or {}
        if "/search" in path:
            hits = (
                [{"id": "700", "number": "§ 7.40.020", "title": TITLE,
                  "type": "code"}]
                if params.get("query") == "7.40.020"
                else []
            )
            body = {"results": hits, "totalResultCount": len(hits),
                    "maxPages": 1}
        elif path.endswith("/code/content/700"):
            body = section
        else:
            body = {"results": {}}
        return httpx.Response(
            200, json=body,
            request=httpx.Request("GET", "https://api.ecode360.com" + path),
        )

    plugin.client = MagicMock()
    plugin.client.get = AsyncMock(side_effect=get)


async def _get(plugin, **arguments):
    result = await plugin.execute_tool("get_section", arguments)
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, SECTION_OUTPUT_SCHEMA)
    return sc, result.content[0]["text"]


def _codes(sc):
    return [c["code"] for c in sc["caveats"]]


class TestOneSubsection:
    @pytest.mark.asyncio
    async def test_a_subsection_comes_back_alone(self, plugin):
        _wire(plugin)
        sc, text = await _get(plugin, guid="7.40.020B.2")

        assert sc["ref"] == "§ 7.40.020B.2"
        assert sc["guid"] == "704"
        assert sc["subsection"] == {
            "path": "B.2", "section_guid": "700", "section_ref": "§ 7.40.020",
        }
        assert sc["text"].startswith("Eight feet elsewhere")
        assert "sports court" in sc["text"]          # what is under it
        assert "Four feet" not in sc["text"]          # its sibling
        assert "lot line" not in sc["text"]           # the rest
        assert CAVEAT_SUBSECTION_ONLY in _codes(sc)
        assert CAVEAT_SUBSECTION_OF_SECTION not in _codes(sc)
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_SUBSECTION_ONLY)
        assert "subsection B.2 of § 7.40.020 ONLY" in note
        assert "Reference '7.40.020B.2' was resolved to guid 704" in text
        assert "'7.40.020'" in note
        assert note in text
        # The section's history note is not this subsection's.
        assert sc["history"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "asked, path, guid",
        [
            ("7.40.020B", "B", "702"),
            ("§ 7.40.020B.2.a", "B.2.a", "705"),
            ("7.40.020B2a", "B.2.a", "705"),
            # Case is forgiven where it leaves one candidate.
            ("7.40.020b.2.A", "B.2.a", "705"),
            ("7.40.020C", "C", "707"),
        ],
    )
    async def test_the_forms_a_subsection_is_written_in(
        self, plugin, asked, path, guid
    ):
        _wire(plugin)
        sc, _ = await _get(plugin, guid=asked)
        assert sc["subsection"]["path"] == path
        assert sc["guid"] == guid

    @pytest.mark.asyncio
    @pytest.mark.parametrize("asked", ["7.40.020D", "7.40.020B.3", "7.40.020B.2.c"])
    async def test_a_subsection_that_is_not_there_gives_the_section(
        self, plugin, asked
    ):
        _wire(plugin)
        sc, _ = await _get(plugin, guid=asked)
        assert sc["guid"] == "700"
        assert sc["subsection"] is None
        assert CAVEAT_SUBSECTION_OF_SECTION in _codes(sc)
        assert "lot line" in sc["text"]

    @pytest.mark.asyncio
    async def test_the_whole_section_is_unchanged(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020")
        assert sc["guid"] == "700" and sc["subsection"] is None
        assert sc["find"] is None
        assert sc["history"]["latest_citation"] == "AO No. 2001-5"

    @pytest.mark.asyncio
    async def test_the_cached_section_is_not_written_to(self, plugin):
        section = _section()
        _wire(plugin, section)
        await _get(plugin, guid="7.40.020B.2")
        assert section == _section()

    @pytest.mark.asyncio
    async def test_a_batch_reads_a_subsection_too(self, plugin):
        _wire(plugin)
        result = await plugin.execute_tool(
            "get_sections", {"sections": ["7.40.020C", "7.40.020"]}
        )
        assert result.success, result.error_message
        sc = result.structured_content
        validate(sc, SECTIONS_OUTPUT_SCHEMA)
        first, second = sc["sections"]
        assert first["subsection"]["path"] == "C"
        assert first["text"].startswith("Barbed wire and chain link")
        assert second["subsection"] is None

    def test_two_labels_alike_are_not_guessed_between(self):
        data = {"children": [_item("1", "a.", "x"), _item("2", "A.", "y")]}
        assert EcodePlugin._subsection_node(data, "A")[0]["id"] == "2"
        assert EcodePlugin._subsection_node(data, "a")[0]["id"] == "1"
        twins = {"children": [_item("1", "A.", "x"), _item("2", "A.", "y")]}
        assert EcodePlugin._subsection_node(twins, "A") is None

    def test_a_label_of_a_number_and_a_letter(self):
        data = {"children": [_item("1", "1A.", "x", [_item("2", "1.", "y")])]}
        node, path = EcodePlugin._subsection_node(data, "1A.1")
        assert node["id"] == "2" and path == "1A.1"


class TestFindInASection:
    @pytest.mark.asyncio
    async def test_the_paragraphs_with_the_phrase_are_listed(self, plugin):
        _wire(plugin)
        sc, text = await _get(plugin, guid="7.40.020", find="chain link")

        find = sc["find"]
        assert find["query"] == "chain link"
        assert find["match"] == "phrase"
        assert find["total_matches"] == 2
        assert [m["ref"] for m in find["matches"]] == [
            "7.40.020B.2.a", "7.40.020C",
        ]
        assert [m["guid"] for m in find["matches"]] == ["705", "707"]
        # Case and spacing are ignored, and every occurrence is counted.
        assert find["matches"][1]["count"] == 2
        assert all(m["complete"] for m in find["matches"])
        # A paragraph's own text, not what is nested under it.
        assert find["matches"][0]["text"].startswith("A chain link fence")
        # The section itself is not returned.
        assert "lot line" not in text
        assert sc["text"] in text
        assert sc["length"]["shown_to"] == 0
        assert sc["length"]["text_chars"] > 100
        assert CAVEAT_SECTION_FIND in _codes(sc)
        assert CAVEAT_RENDERED_TEXT_TRUNCATED not in _codes(sc)
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_SECTION_FIND)
        assert "NOT the whole section" in note
        assert "'7.40.020B.2.a'" in note
        for caveat in sc["caveats"]:
            assert caveat["message"] in text
        assert sc["guid"] == "700"

    @pytest.mark.asyncio
    async def test_a_reference_from_find_reads_that_subsection(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020", find="sports court")
        ref = sc["find"]["matches"][0]["ref"]
        read, _ = await _get(plugin, guid=ref)
        assert read["guid"] == sc["find"]["matches"][0]["guid"]
        assert "sports court" in read["text"]

    @pytest.mark.asyncio
    async def test_words_apart_are_found_when_the_phrase_is_not(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020", find="industrial barbed")
        assert sc["find"]["match"] == "all_words"
        assert [m["ref"] for m in sc["find"]["matches"]] == ["7.40.020B.2.b"]
        assert CAVEAT_FIND_WORDS_NOT_PHRASE in _codes(sc)

    @pytest.mark.asyncio
    async def test_a_word_is_not_found_inside_a_longer_one(self, plugin):
        _wire(plugin)
        # "court" is there; the fallback looks for whole words.
        sc, _ = await _get(plugin, guid="7.40.020", find="cour industrial")
        assert sc["find"]["match"] == "none"

    @pytest.mark.asyncio
    async def test_nothing_found_is_not_an_error(self, plugin):
        _wire(plugin)
        sc, text = await _get(plugin, guid="7.40.020", find="electric fence")
        assert sc["find"] == {
            "query": "electric fence", "match": "none",
            "total_matches": 0, "matches": [],
        }
        assert CAVEAT_FIND_NO_MATCH in _codes(sc)
        assert CAVEAT_SECTION_FIND not in _codes(sc)
        assert "does not show the section is silent" in text

    @pytest.mark.asyncio
    async def test_the_section_s_own_line_is_searched(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020", find="2001-5")
        assert [m["ref"] for m in sc["find"]["matches"]] == ["7.40.020"]

    @pytest.mark.asyncio
    async def test_find_within_one_subsection(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020B", find="barbed wire")
        assert sc["subsection"]["path"] == "B"
        assert [m["ref"] for m in sc["find"]["matches"]] == ["7.40.020B.2.b"]
        assert CAVEAT_SUBSECTION_ONLY in _codes(sc)

    @pytest.mark.asyncio
    async def test_a_long_paragraph_is_shown_around_the_match(self, plugin):
        section = _section()
        section["children"][0]["content"] = (
            "word " * 400 + "a razor wire fence " + "word " * 400
        )
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="razor wire")
        match = sc["find"]["matches"][0]
        assert match["complete"] is False
        assert "razor wire" in match["text"]
        assert len(match["text"]) <= SECTION_FIND_PASSAGE_CHARS + 10
        assert match["text"].startswith("... ") and match["text"].endswith(" ...")
        assert "[part of a long paragraph]" in text

    @pytest.mark.asyncio
    async def test_more_matches_than_are_listed(self, plugin):
        section = _section()
        section["children"] = [
            _item(str(800 + i), f"{i}.", f"Rule {i} on fences.")
            for i in range(1, SECTION_FIND_LISTED + 6)
        ]
        _wire(plugin, section)
        sc, _ = await _get(plugin, guid="7.40.020", find="fences")
        # the section's own heading line matches too
        assert sc["find"]["total_matches"] == SECTION_FIND_LISTED + 6
        assert len(sc["find"]["matches"]) == SECTION_FIND_LISTED
        assert CAVEAT_FIND_MORE_MATCHES in _codes(sc)

    @pytest.mark.asyncio
    async def test_a_paragraph_without_a_label_has_no_reference(self, plugin):
        section = _section()
        term = _item("900", "", '"Hedge" means a row of shrubs.')
        term["title"] = '"Hedge"'
        section["children"].append(term)
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="row of shrubs")
        match = sc["find"]["matches"][0]
        assert match["ref"] is None
        assert match["guid"] == "900"
        # The term opens its own text, so it is not printed as a heading too.
        assert match["heading"] is None
        assert match["text"].startswith('"Hedge" means')
        assert "guid 900" in text
        # With no reference, the note points to the guid.
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_SECTION_FIND)
        assert "'900'" in note

    @pytest.mark.asyncio
    async def test_a_paragraph_s_own_heading_is_shown(self, plugin):
        section = _section()
        part = _item("901", "", "A row of shrubs is a hedge.")
        part["title"] = "Hedges."
        section["children"].append(part)
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="row of shrubs")
        assert sc["find"]["matches"][0]["heading"] == "Hedges."
        assert "Hedges." in text

    @pytest.mark.asyncio
    async def test_only_the_section_s_own_line_matches(self, plugin):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020", find="2001-5")
        note = next(c["message"] for c in sc["caveats"]
                    if c["code"] == CAVEAT_SECTION_FIND)
        # Nothing narrower to point to: only the whole section is named.
        assert "e.g." not in note
        assert "with '7.40.020' for all of § 7.40.020" in note

    @pytest.mark.asyncio
    async def test_a_heading_without_text_says_so(self, plugin):
        section = _section()
        section["children"] = []
        section["content"] = TITLE
        _wire(plugin, section)
        sc, text = await _get(plugin, guid="7.40.020", find="barbed wire")
        assert CAVEAT_FIND_NO_MATCH in _codes(sc)
        assert "it has no text of its own here" in text

    @pytest.mark.asyncio
    async def test_a_chapter_names_each_section_s_paragraphs(self, plugin):
        chapter = {
            "id": "700", "number": "Ch. 7.40", "title": "Fences",
            "type": "chapter", "content": "", "attachments": {},
            "images": [], "children": [_section()],
        }
        chapter["children"][0]["id"] = "710"
        _wire(plugin, chapter)
        sc, _ = await _get(plugin, guid="700", find="sports court")
        assert [m["ref"] for m in sc["find"]["matches"]] == ["7.40.020B.2.a"]

    @pytest.mark.asyncio
    async def test_find_and_offset_together_are_refused(self, plugin):
        _wire(plugin)
        result = await plugin.execute_tool(
            "get_section", {"guid": "7.40.020", "find": "fence", "offset": 50}
        )
        assert not result.success
        assert "cannot be combined" in result.error_message
        plugin.client.get.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("find", [5, ["fence"], "x" * 201])
    async def test_a_bad_find_is_refused(self, plugin, find):
        _wire(plugin)
        result = await plugin.execute_tool(
            "get_section", {"guid": "7.40.020", "find": find}
        )
        assert not result.success
        assert "find" in result.error_message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("find", ["", "   ", None])
    async def test_an_empty_find_reads_the_section(self, plugin, find):
        _wire(plugin)
        sc, _ = await _get(plugin, guid="7.40.020", find=find)
        assert sc["find"] is None
        assert "lot line" in sc["text"]

    @pytest.mark.asyncio
    async def test_get_sections_does_not_take_find(self, plugin):
        _wire(plugin)
        result = await plugin.execute_tool(
            "get_sections", {"sections": ["7.40.020"], "find": "fence"}
        )
        assert not result.success
        assert "does not take `find`" in result.error_message
