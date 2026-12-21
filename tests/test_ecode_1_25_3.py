"""Fewer waits in a scoped search, and three clearer answers (1.25.3).

* A scoped search asks for its first pages together instead of waiting
  for the first page before asking for the second.
* A definition whose heading names several terms ('"Lot" or "parcel."')
  is an exact match for each of them.
* When nothing is titled as the term asked for, find_definition tries the
  term without its first word or two and says that it did.
* A chapter's listing says the chapter can be read in one call.
"""

import pytest
from jsonschema import validate

from plugins.ecode.plugin import (
    CAVEAT_CHAPTER_READ_WHOLE,
    CAVEAT_NO_DEFINITION_FOUND,
    CAVEAT_SHORTER_TERM_DEFINED,
    DEFINITION_OUTPUT_SCHEMA,
    SCOPE_SCAN_EAGER_PAGES,
    EcodePlugin,
)
from tests.test_ecode_scoped_search import (
    DEF_VEHICLE,
    DUI,
    _by_query,
    _hit,
    _plugin,
)
from tests.test_ecode_search_waves_and_definition_scope import (
    _track_searches,
)


def _codes(sc):
    return [c["code"] for c in sc["caveats"]]


def _note(sc, code):
    return next(c["message"] for c in sc["caveats"] if c["code"] == code)


async def _define(plugin, **args):
    result = await plugin.execute_tool("find_definition", args)
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, DEFINITION_OUTPUT_SCHEMA)
    text = result.content[0]["text"]
    for caveat in sc["caveats"]:
        assert caveat["message"] in text
    return sc, text


def _queries(plugin):
    return [
        (params["query"], int(params["page"]))
        for path, params in plugin.calls
        if path.endswith("/search")
    ]


class TestFirstPagesTogether:
    @pytest.mark.asyncio
    async def test_a_two_page_query_is_one_wave(self):
        other = _hit("s928020", "§\xa09.28.020", "DUI.")
        p = _plugin({0: [DEF_VEHICLE] * 20, 1: [other]}, max_pages=2)
        state = _track_searches(p)

        result = await p.execute_tool(
            "search_code", {"query": "vehicle", "within": "Chapter 9.28"}
        )

        assert result.success, result.error_message
        started = sorted(page for _q, page in state["started"])
        assert started == list(range(SCOPE_SCAN_EAGER_PAGES))
        # all in flight at once: no second wait after the first page
        assert state["max"] == SCOPE_SCAN_EAGER_PAGES
        sc = result.structured_content
        # the hit on the second page was read; all 21 hits were checked
        assert [row["guid"] for row in sc["rows"]] == ["s928020"]
        assert "all 21 hit(s)" in sc["summary"]

    @pytest.mark.asyncio
    async def test_a_page_past_the_end_may_fail_without_harm(self):
        p = _plugin({0: [DUI]}, max_pages=1, failing=(1, 2))

        result = await p.execute_tool(
            "search_code", {"query": "vehicle", "within": "Title 9"}
        )

        assert result.success, result.error_message
        assert len(result.structured_content["rows"]) == 1

    @pytest.mark.asyncio
    async def test_a_failed_page_of_the_query_still_fails_the_scan(self):
        p = _plugin({0: [DUI] * 20, 1: [DUI]}, max_pages=2, failing=(1,))

        result = await p.execute_tool(
            "search_code", {"query": "vehicle", "within": "Title 9"}
        )

        assert result.success is False


class TestHeadingNamingSeveralTerms:
    def test_each_quoted_name_is_a_defined_term(self):
        p = _plugin({})
        assert p._defined_terms('"Lot" or "parcel."') == {
            "lot or parcel", "lot", "parcel"
        }
        assert p._defined_terms("“Lot,” “tract” and “parcel.”") >= {
            "lot", "tract", "parcel"
        }

    def test_other_words_between_the_names_are_not_alternatives(self):
        p = _plugin({})
        assert p._defined_terms('"Lot" does not include "parcel"') == {
            "lot does not include parcel"
        }
        assert p._defined_terms('"Lot"') == {"lot"}
        assert p._defined_terms(None) == {""}

    @pytest.mark.asyncio
    async def test_the_second_name_is_an_exact_match(self):
        both = _hit("d7", "21.15.040{63}", '"Lot" or "parcel."')
        longer = _hit("d8", "21.15.040{64}", '"Parcel map."')
        p = _plugin({0: [longer, both]})

        sc, text = await _define(p, term="parcel")

        assert [(d["guid"], d["exact_match"]) for d in sc["definitions"]] == [
            ("d7", True), ("d8", False)
        ]
        assert "(1 exact match(es))" in sc["summary"]
        assert '"Lot" or "parcel."  [related term]' not in text


MOTOR = _hit("d5", "9.04.010B{60}", '"Motor vehicle"')
LOT_LINE = _hit("d6", "21.15.040{70}", '"Motor vehicle"')


class TestShorterTerm:
    def test_candidates(self):
        shorter = EcodePlugin._shorter_terms
        assert shorter("commercial motor vehicle") == ["motor vehicle"]
        assert shorter("large commercial motor vehicle") == [
            "commercial motor vehicle", "motor vehicle"
        ]
        assert shorter("motor vehicle") == []
        assert shorter("vehicle") == []
        # never a phrase that opens with a joining word
        assert shorter("certificate of occupancy") == []
        assert shorter("notice of the hearing") == []

    @pytest.mark.asyncio
    async def test_shorter_term_is_found_and_said_to_be_shorter(self):
        p = _by_query(_plugin({}), {
            'title:"motor vehicle"': ({0: [MOTOR]}, 1),
        })

        sc, text = await _define(p, term="commercial motor vehicle")

        assert _queries(p) == [
            ('title:"commercial motor vehicle"', 0),
            ('title:"motor vehicle"', 0),
        ]
        assert sc["term"] == "commercial motor vehicle"
        assert sc["shorter_term"] == "motor vehicle"
        assert [d["guid"] for d in sc["definitions"]] == ["d5"]
        # titled as the shorter term, so not an exact match for the request
        assert sc["definitions"][0]["exact_match"] is False
        assert sc["summary"].startswith(
            "No definition is titled 'commercial motor vehicle'; "
            "1 definition(s) of the shorter term 'motor vehicle'"
        )
        note = _note(sc, CAVEAT_SHORTER_TERM_DEFINED)
        assert "not of 'commercial motor vehicle'" in note
        assert '"commercial motor vehicle" AND means' in note
        assert CAVEAT_NO_DEFINITION_FOUND not in _codes(sc)
        assert "[related term]" in text

    @pytest.mark.asyncio
    async def test_the_longest_shorter_term_wins(self):
        p = _by_query(_plugin({}), {
            'title:"commercial motor vehicle"': (
                {0: [_hit("d9", "9.04.010B{20}",
                          '"Commercial motor vehicle"')]}, 1),
            'title:"motor vehicle"': ({0: [MOTOR]}, 1),
        })

        sc, _text = await _define(p, term="large commercial motor vehicle")

        assert sc["shorter_term"] == "commercial motor vehicle"
        assert [d["guid"] for d in sc["definitions"]] == ["d9"]

    @pytest.mark.asyncio
    async def test_a_term_that_is_defined_costs_no_second_search(self):
        p = _by_query(_plugin({}), {
            'title:"commercial motor vehicle"': (
                {0: [_hit("d9", "9.04.010B{20}",
                          '"Commercial motor vehicle"')]}, 1),
            'title:"motor vehicle"': ({0: [MOTOR]}, 1),
        })

        sc, _text = await _define(p, term="commercial motor vehicle")

        assert _queries(p) == [('title:"commercial motor vehicle"', 0)]
        assert sc["shorter_term"] is None
        assert sc["definitions"][0]["exact_match"] is True
        assert CAVEAT_SHORTER_TERM_DEFINED not in _codes(sc)

    @pytest.mark.asyncio
    async def test_nothing_shorter_either_is_the_plain_no_definition(self):
        p = _by_query(_plugin({}), {})

        sc, _text = await _define(p, term="commercial motor vehicle")

        assert sc["definitions"] == []
        assert sc["shorter_term"] is None
        assert _codes(sc) == [CAVEAT_NO_DEFINITION_FOUND]

    @pytest.mark.asyncio
    async def test_within_keeps_the_shorter_lookup_in_scope(self):
        p = _by_query(_plugin({}), {
            'title:"motor vehicle"': ({0: [LOT_LINE, MOTOR]}, 1),
        })

        sc, _text = await _define(
            p, term="commercial motor vehicle", within="Title 9"
        )

        assert sc["shorter_term"] == "motor vehicle"
        assert [d["guid"] for d in sc["definitions"]] == ["d5"]
        assert "within Title 9" in sc["summary"]
        assert "within Title 9" in _note(sc, CAVEAT_SHORTER_TERM_DEFINED)


def _child(guid, number):
    return {"guid": guid, "label": "Section", "number": number,
            "title": "T.", "type": "section"}


class TestChapterListingSaysItReadsWhole:
    def test_a_chapter_with_sections_names_the_one_call(self):
        p = _plugin({})
        text, sc = p._format_structure({
            "guid": "ch928", "label": "Chapter", "number": "Chapter 9.28",
            "title": "SERIOUS TRAFFIC OFFENSES", "type": "container",
            "children": [_child("a1", "§ 9.28.010"),
                         _child("a2", "§ 9.28.020"),
                         _child("a3", "§ 9.28.030")],
        })

        note = _note(sc, CAVEAT_CHAPTER_READ_WHOLE)
        assert "get_section('ch928')" in note
        assert "all 3" in note
        assert note in text

    def test_a_title_and_a_one_section_chapter_do_not(self):
        p = _plugin({})
        _text, title = p._format_structure({
            "guid": "t9", "label": "Title", "number": "Title 9",
            "title": "Vehicles and Traffic", "type": "container",
            "children": [_child("c1", "Chapter 9.04"),
                         _child("c2", "Chapter 9.28")],
        })
        _text, single = p._format_structure({
            "guid": "ch904", "label": "Chapter", "number": "Chapter 9.04",
            "title": "DEFINITIONS", "type": "container",
            "children": [_child("a1", "§ 9.04.010")],
        })

        assert CAVEAT_CHAPTER_READ_WHOLE not in _codes(title)
        assert CAVEAT_CHAPTER_READ_WHOLE not in _codes(single)
