"""How the publisher's search reads a query, where that is not how it is
written (1.24.4).

Three behaviours of the upstream search, each checked against the live
service before this was written:

* a colon inside a quoted phrase makes a later quoted phrase vanish
  ('"8:00 a.m." OR "5:00 p.m."' returns nothing; each alone matches), so
  the colon goes upstream as a space;
* AND beside OR with no parentheses requires only the ANDed terms
  ('fence OR hedge AND height' returns what 'hedge AND height' returns);
* a title:"..." phrase before a plain quoted phrase is misread.

And one of this server's own: the text check of a one-section search did
not find a section number that the text prints with a subsection letter.
"""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from jsonschema import validate

from plugins.ecode.config_schema import EcodePluginConfig
from plugins.ecode.plugin import (
    CAVEAT_AND_OR_UNGROUPED,
    CAVEAT_FIELD_PHRASE_FIRST,
    SEARCH_OUTPUT_SCHEMA,
    EcodePlugin,
)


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


def _page(query, total):
    rows = [
        {"id": str(49400000 + i), "number": f"1.{i:02d}.010",
         "title": "T", "text": "snippet", "type": "section"}
        for i in range(min(total, 20))
    ]
    return {
        "results": rows,
        "query": query,
        "page": "0",
        "maxPages": max(1, -(-total // 20)),
        "totalResultCount": total,
    }


async def _search(plugin, query, total=3):
    plugin.client = MagicMock()
    plugin.client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            # The upstream echoes the query as it received it.
            json=_page(EcodePlugin._phrase_colons_to_spaces(query), total),
            request=httpx.Request("GET", "https://api.ecode360.com/v1/x"),
        )
    )
    result = await plugin.execute_tool("search_code", {"query": query})
    assert result.success, result.error_message
    sc = result.structured_content
    validate(sc, SEARCH_OUTPUT_SCHEMA)
    sent = plugin.client.get.call_args_list[0].kwargs["params"]["query"]
    return sc, result.content[0]["text"], sent


def _codes(sc):
    return [c["code"] for c in sc["caveats"]]


class TestColonInsideAPhrase:
    @pytest.mark.parametrize(
        "query, sent",
        [
            ('"8:00 a.m." OR "5:00 p.m."', '"8 00 a.m." OR "5 00 p.m."'),
            ('"as follows: the"', '"as follows  the"'),
            ('title:"hours: weekdays" AND fee', 'title:"hours  weekdays" AND fee'),
            # A colon outside quotes is field syntax and stays.
            ("title:fences AND height", "title:fences AND height"),
            ('title:"fences" OR title:"walls"', 'title:"fences" OR title:"walls"'),
            ("8:00 OR 5:00", "8:00 OR 5:00"),
            # An unclosed quote: only the closed phrase is touched.
            ('"8:00 a.m." OR "5:00 p.m.', '"8 00 a.m." OR "5:00 p.m.'),
            ('"5:00 p.m.', '"5:00 p.m.'),
            ("", ""),
        ],
    )
    def test_only_a_colon_inside_a_closed_phrase_becomes_a_space(
        self, query, sent
    ):
        assert EcodePlugin._phrase_colons_to_spaces(query) == sent

    @pytest.mark.asyncio
    async def test_the_search_is_sent_without_the_colon(self, plugin):
        query = '"8:00 a.m." OR "5:00 p.m."'
        sc, text, sent = await _search(plugin, query)
        assert sent == '"8 00 a.m." OR "5 00 p.m."'
        # The result still names the query as the caller wrote it.
        assert sc["query"] == query
        assert query in text

    @pytest.mark.asyncio
    async def test_a_query_without_such_a_colon_goes_as_written(self, plugin):
        query = 'title:"snow removal" AND sidewalk'
        _sc, _text, sent = await _search(plugin, query)
        assert sent == query


class TestAndBesideOrWithoutParentheses:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "fence OR hedge AND height",
            "hedge AND height OR fence",
            "fence or hedge and height",
            # Two terms side by side are ORed.
            "fence hedge AND height",
            '"chain link" OR "barbed wire" OR "razor wire" AND means',
            # Mixed inside a group.
            "permit AND (fence OR hedge AND height)",
            "(fence OR hedge AND height) AND permit",
        ],
    )
    async def test_noted(self, plugin, query):
        sc, text, sent = await _search(plugin, query)
        assert CAVEAT_AND_OR_UNGROUPED in _codes(sc)
        note = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_AND_OR_UNGROUPED
        )
        assert "(a OR b) AND c" in note
        assert note in text
        assert sent == query, "the query itself is not regrouped"

    @pytest.mark.asyncio
    async def test_noted_on_an_empty_result_too(self, plugin):
        sc, _text, _sent = await _search(
            plugin, "fence OR hedge AND height", total=0
        )
        assert CAVEAT_AND_OR_UNGROUPED in _codes(sc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "(fence OR hedge) AND height",
            "height AND (fence OR hedge)",
            "fence AND hedge AND height",
            "fence OR hedge OR wall",
            "fence hedge wall",
            '"fence height"',
            # The words inside a phrase are not operators.
            '"weights and measures" OR "sealer"',
            '"fence and hedge height" OR wall',
            "fence AND NOT hedge",
            "fence AND -hedge",
            "fence +height",
            'title:"fences" AND height',
            "(fence OR hedge) AND (height OR setback)",
            "(fence AND height) OR (hedge AND setback)",
        ],
    )
    async def test_not_attached_to_other_queries(self, plugin, query):
        sc, _text, _sent = await _search(plugin, query)
        assert CAVEAT_AND_OR_UNGROUPED not in _codes(sc)


class TestFieldPhraseBeforeAPhrase:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            'title:"swing shift" OR "night shift"',
            'title:"swing shift" AND "overtime pay"',
            'title:"swing shift" OR title:"night shift" OR "overtime pay"',
            '(title:"swing shift") OR "night shift"',
        ],
    )
    async def test_noted(self, plugin, query):
        sc, text, _sent = await _search(plugin, query)
        assert CAVEAT_FIELD_PHRASE_FIRST in _codes(sc)
        note = next(
            c["message"] for c in sc["caveats"]
            if c["code"] == CAVEAT_FIELD_PHRASE_FIRST
        )
        assert 'title:"swing shift"' in note
        assert note in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            # The order that works: plain phrases first.
            '"night shift" OR title:"swing shift"',
            'title:"swing shift" OR title:"night shift"',
            'title:"swing shift"',
            'title:"swing shift" AND overtime',
            'title:swing OR "night shift"',
            '"night shift" OR "swing shift"',
        ],
    )
    async def test_not_attached_to_other_queries(self, plugin, query):
        sc, _text, _sent = await _search(plugin, query)
        assert CAVEAT_FIELD_PHRASE_FIRST not in _codes(sc)


class TestSectionNumberInScopeText:
    @staticmethod
    def _found(term, text):
        patterns = EcodePlugin._query_term_patterns(term)
        assert len(patterns) == 1
        return bool(patterns[0][1].search(text))

    @pytest.mark.parametrize(
        "text",
        [
            "$500.00 § 10.20.041A Failure to keep records",
            "see section 10.20.041.",
            "under 10.20.041(B), the",
            "10.20.041B.2 applies",
        ],
    )
    def test_a_number_before_a_subsection_letter_is_found(self, text):
        assert self._found('"10.20.041"', text)
        assert self._found("10.20.041", text)

    @pytest.mark.parametrize(
        "text",
        [
            "see section 10.20.0415",   # a longer number
            "see section 10.20.041.5",  # a part of the section, by number
            "see section 110.20.041",
            "version 10.20.041beta",
        ],
    )
    def test_another_number_is_not_a_match(self, text):
        assert not self._found('"10.20.041"', text)

    def test_a_regulation_number_is_treated_the_same(self):
        assert self._found('"R3.70.010"', "per § R3.70.010A the board")

    def test_an_ordinary_word_still_needs_a_word_boundary(self):
        assert not self._found("fence", "fenceline")
        assert not self._found('"2026"', "2026A")
