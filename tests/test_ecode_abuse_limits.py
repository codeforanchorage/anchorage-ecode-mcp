"""Limits on what callers can make this server do (1.26.0).

* One tool call sends eCode360 a bounded number of requests, and stops
  retrying once several of its requests have failed.
* Reading a whole title, or the same PDF pages, again is served from memory.
* A link that eCode360 now redirects is an outdated link, not a fault.
* Alarms watch the volume of requests in both directions.
"""

import logging
import pathlib
import re
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import plugins.ecode.plugin as ecode_mod
from plugins.ecode.config_schema import EcodePluginConfig
from plugins.ecode.plugin import EcodeAPIError, EcodePlugin
from tests.test_ecode_chapters_and_attachments import (
    GOOD_URL,
    _attachment_plugin,
    _pdf_response,
)
from tests.test_ecode_upstream_auth import CONFIG, _block

REQ = httpx.Request("GET", "https://api.ecode360.com/v1/x")
TFVARS = (
    pathlib.Path(__file__).parent.parent / "terraform" / "aws" / "prod.tfvars"
).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(ecode_mod, "RETRY_BACKOFF_S", 0.0)
    ecode_mod._ATTACHMENT_CACHE.clear()
    ecode_mod._ATTACHMENT_TEXT_CACHE.clear()
    yield
    ecode_mod._ATTACHMENT_CACHE.clear()
    ecode_mod._ATTACHMENT_TEXT_CACHE.clear()


def _plugin(answer):
    """A plugin whose upstream answers every request with answer(path)."""

    async def fake_get(path, params=None, **_kw):
        status, body = answer(path)
        return httpx.Response(status, json=body, request=REQ)

    p = EcodePlugin(CONFIG)
    p.plugin_config = EcodePluginConfig(**CONFIG)
    p.client = MagicMock()
    p.client.get = AsyncMock(side_effect=fake_get)
    return p


def _node(path):
    guid = path.rsplit("/", 1)[-1]
    return 200, {"id": guid, "number": "1.05.010", "title": "T",
                 "content": f"Text of {guid}.", "children": []}


GUIDS = [str(49_400_000 + n) for n in range(10)]


class TestRequestsPerCall:
    @pytest.mark.asyncio
    async def test_a_call_stops_at_the_limit(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "MAX_UPSTREAM_REQUESTS_PER_CALL", 4)
        p = _plugin(_node)
        result = await p.execute_tool("get_sections", {"sections": GUIDS})

        assert p.client.get.await_count == 4
        # what was read is returned; the rest says why it is missing
        text = result.content[0]["text"]
        assert "Text of 49400000." in text
        assert "more requests to eCode360 than one call may make (4)" in text

    @pytest.mark.asyncio
    async def test_the_count_starts_again_with_each_call(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "MAX_UPSTREAM_REQUESTS_PER_CALL", 1)
        p = _plugin(_node)
        for guid in GUIDS[:3]:
            result = await p.execute_tool("get_section", {"guid": guid})
            assert result.success, result.error_message

    @pytest.mark.asyncio
    async def test_a_full_batch_fits(self):
        p = _plugin(_node)
        result = await p.execute_tool("get_sections", {"sections": GUIDS})
        assert result.success
        assert p.client.get.await_count == 10

    @pytest.mark.asyncio
    async def test_no_limit_outside_a_tool_call(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "MAX_UPSTREAM_REQUESTS_PER_CALL", 0)
        p = _plugin(_node)
        assert await p._get_json("/customer/AN6998/code/content/1")


class TestRetriesAcrossACall:
    @pytest.mark.asyncio
    async def test_a_failing_upstream_is_not_asked_three_times_each(self):
        p = _plugin(lambda _path: (503, {"message": "down"}))
        result = await p.execute_tool("get_sections", {"sections": GUIDS})

        assert result.success is False
        # ten sections, and two retries between them (was thirty requests)
        assert p.client.get.await_count == 12

    @pytest.mark.asyncio
    async def test_one_request_still_gets_its_retries(self):
        answers = [(503, {}), (503, {}), _node("/49400000")]
        p = _plugin(lambda _path: answers.pop(0))
        result = await p.execute_tool("get_section", {"guid": "49400000"})
        assert result.success, result.error_message
        assert p.client.get.await_count == 3


class TestLargeResponsesAreKept:
    @pytest.mark.asyncio
    async def test_a_title_is_downloaded_once(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "RECENT_CACHE_ENTRY_CHARS", 50)
        p = _plugin(_node)
        await p.execute_tool("get_section", {"guid": GUIDS[0]})
        await p.execute_tool("get_section", {"guid": GUIDS[0]})

        assert p.client.get.await_count == 1
        assert ecode_mod._RECENT_CACHE == {}

    @pytest.mark.asyncio
    async def test_the_pool_is_bounded_oldest_first(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "RECENT_CACHE_ENTRY_CHARS", 50)
        size = len(ecode_mod.json.dumps(_node(GUIDS[0])[1]))
        monkeypatch.setattr(ecode_mod, "LARGE_CACHE_TOTAL_CHARS", size * 2 + 1)
        p = _plugin(_node)
        for guid in GUIDS[:3]:
            await p.execute_tool("get_section", {"guid": guid})

        kept = [key[1].rsplit("/", 1)[-1] for key in ecode_mod._LARGE_CACHE]
        assert kept == GUIDS[1:3]


@pytest.fixture
def extractions(monkeypatch):
    runs = []
    real = EcodePlugin._extract_pdf

    def counted(*args):
        runs.append(args[1:3])
        return real(*args)

    monkeypatch.setattr(EcodePlugin, "_extract_pdf", staticmethod(counted))
    return runs


class TestPdfPagesAreKept:
    @pytest.mark.asyncio
    async def test_the_same_pages_are_extracted_once(self, extractions):
        p = _attachment_plugin(_pdf_response(["one", "two"]))
        first = await p.execute_tool("read_attachment", {"url": GOOD_URL})
        # A caller changing its result must not change the next one.
        expected = first.content[0]["text"]
        first.structured_content["pages"][0]["text"] = "changed"
        ecode_mod._ATTACHMENT_CACHE.clear()
        again = await p.execute_tool("read_attachment", {"url": GOOD_URL})

        assert len(extractions) == 1
        assert len(p.requests) == 1
        assert again.content[0]["text"] == expected
        assert again.structured_content["pages"][0]["text"] == "one"

    @pytest.mark.asyncio
    async def test_page_and_layout_are_separate_entries(self, extractions):
        p = _attachment_plugin(_pdf_response(["one", "two"]))
        for args in ({}, {"page": 2}, {"layout": False}):
            await p.execute_tool("read_attachment", {"url": GOOD_URL, **args})
        assert extractions == [(1, True), (2, True), (1, False)]

    @pytest.mark.asyncio
    async def test_a_new_copy_of_the_pdf_drops_its_pages(self, extractions):
        p = _attachment_plugin(_pdf_response(["one"]))
        await p.execute_tool("read_attachment", {"url": GOOD_URL})
        url = p._attachment_url_arg({"url": GOOD_URL})
        assert len(ecode_mod._ATTACHMENT_PAGES_CACHE) == 1
        await p._download_attachment(url, fresh=True)
        assert ecode_mod._ATTACHMENT_PAGES_CACHE == {}

    @pytest.mark.asyncio
    async def test_entries_are_bounded(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "ATTACHMENT_PAGES_CACHE_ENTRIES", 2)
        p = _attachment_plugin(_pdf_response(["one", "two", "three"]))
        for page in (1, 2, 3):
            await p.execute_tool(
                "read_attachment", {"url": GOOD_URL, "page": page}
            )
        assert [k[1] for k in ecode_mod._ATTACHMENT_PAGES_CACHE] == [2, 3]

    @pytest.mark.asyncio
    async def test_a_refused_page_is_not_kept(self):
        p = _attachment_plugin(_pdf_response(["one"]))
        result = await p.execute_tool(
            "read_attachment", {"url": GOOD_URL, "page": 9}
        )
        assert result.success is False
        assert ecode_mod._ATTACHMENT_PAGES_CACHE == {}


class TestOutdatedLink:
    @pytest.mark.asyncio
    async def test_a_redirect_reads_as_an_old_link(self, caplog):
        p = _attachment_plugin(
            lambda _r: httpx.Response(307, headers={"location": "/user/login"})
        )
        with caplog.at_level(logging.WARNING, logger=ecode_mod.logger.name):
            result = await p.execute_tool("read_attachment", {"url": GOOD_URL})

        assert result.success is False
        assert "Take the current url" in result.error_message
        assert len(p.requests) == 1
        # the tool-errors alarm counts ERROR lines
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.asyncio
    async def test_an_upstream_error_is_still_a_fault(self):
        p = _attachment_plugin(lambda _r: httpx.Response(502))
        with pytest.raises(EcodeAPIError):
            await p._download_attachment(GOOD_URL)


class TestVolumeAlarms:
    @pytest.mark.parametrize("name", ["request_volume", "upstream_requests"])
    def test_each_notifies(self, name):
        block = _block("aws_cloudwatch_metric_alarm", name)
        assert "alarm_actions = local.alarm_actions" in block
        assert 'treat_missing_data  = "notBreaching"' in block

    @pytest.mark.asyncio
    async def test_the_filter_matches_what_the_http_client_logs(self, caplog):
        """The count rests on a log line httpx writes, not this plugin."""
        block = _block("aws_cloudwatch_log_metric_filter", "upstream_requests")
        phrase = re.search(r'pattern\s*=\s*"\\"(.+)\\""', block).group(1)
        transport = httpx.MockTransport(lambda _r: httpx.Response(200))
        with caplog.at_level(logging.INFO, logger="httpx"):
            async with httpx.AsyncClient(
                base_url=f"{CONFIG['base_url']}/v1", transport=transport
            ) as client:
                await client.get("/customer/AN6998")
        assert any(phrase in r.getMessage() for r in caplog.records)

    def test_one_address_at_the_waf_limit_is_noticed(self):
        block = _block("aws_cloudwatch_metric_alarm", "request_volume")
        threshold = int(re.search(r"threshold\s*=\s*(\d+)", block).group(1))
        limit = int(
            re.search(r"^waf_rate_limit_per_5min\s*=\s*(\d+)", TFVARS, re.M)
            .group(1)
        )
        assert threshold < limit
