"""The list of PDFs attached to whole titles: one search per container,
and kept in the shared cache (1.23.4).

The list comes from one search (TITLE_ATTACHMENT_QUERY). Sections read
together in one batch each started that search when none had finished,
and every new container ran it before its first such read, where the
search can wait several seconds on eCode360.
"""

import asyncio
import json
import time

import pytest

from plugins.ecode import plugin as ecode_mod
from plugins.ecode.plugin import EcodePlugin
from tests.test_ecode_shared_cache import FakeS3
from tests.test_ecode_title_attachments import (
    COMMENTARY,
    NOTE,
    _plugin,
    _searches,
    _section,
)

KEY = "v1/title-attachments.json"
CODE_DATE = "2026-11-25"


def _slow_search(p, delay=0.05):
    """Make the fake search yield, as a real request does, so that two
    batch members can be inside it at once."""
    inner = p.client.get.side_effect

    async def get(path, params=None, **kw):
        if path.endswith("/search"):
            await asyncio.sleep(delay)
        return await inner(path, params, **kw)

    p.client.get.side_effect = get
    return p


def _two_sections():
    return {
        "c1705": _section("c1705", f"Powers. {NOTE}"),
        "s2115040": _section("s2115040", f"Uses. {NOTE}"),
    }


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()

    async def dated(self):
        return CODE_DATE

    monkeypatch.setattr(EcodePlugin, "_code_last_updated", dated)
    monkeypatch.setattr(
        EcodePlugin, "_shared_cache_client", staticmethod(lambda: (fake, "bkt"))
    )
    return fake


def _cold_container():
    ecode_mod._STATIC_CACHE.clear()
    ecode_mod._RECENT_CACHE.clear()


class TestOneSearchPerBatch:
    @pytest.mark.asyncio
    async def test_a_batch_of_two_runs_the_search_once(self):
        p = _slow_search(_plugin(_two_sections()))
        result = await p.execute_tool(
            "get_sections", {"sections": ["s2115040", "c1705"]}
        )

        assert result.success, result.error_message
        first, second = result.structured_content["sections"]
        assert len(first["title_attachments"]) == 1
        assert len(second["title_attachments"]) == 2
        assert len(_searches(p)) == 1

    @pytest.mark.asyncio
    async def test_a_failed_search_is_not_remembered(self, monkeypatch):
        monkeypatch.setattr(ecode_mod, "RETRY_BACKOFF_S", 0)
        p = _plugin(_two_sections(), search_status=500)
        result = await p.execute_tool("get_section", {"guid": "c1705"})
        assert result.success
        assert result.structured_content["title_attachments"] == []

        good = _plugin(_two_sections())
        result = await good.execute_tool("get_section", {"guid": "c1705"})
        assert len(result.structured_content["title_attachments"]) == 2


class TestSharedCache:
    @pytest.mark.asyncio
    async def test_first_container_searches_and_stores(self, s3):
        p = _plugin(_two_sections())
        result = await p.execute_tool("get_section", {"guid": "c1705"})

        assert len(result.structured_content["title_attachments"]) == 2
        assert len(_searches(p)) == 1
        assert s3.puts == [("bkt", KEY, "application/json")]
        stored = json.loads(s3.objects[KEY])
        assert stored["code_last_updated"] == CODE_DATE
        assert stored["path"] == "/title-attachments"
        urls = [r["url"] for r in stored["data"]["index"]["ttl cha"]]
        assert COMMENTARY in urls

    @pytest.mark.asyncio
    async def test_next_container_reads_it_instead_of_searching(self, s3):
        await _plugin(_two_sections()).execute_tool(
            "get_section", {"guid": "c1705"}
        )
        _cold_container()

        p = _plugin(_two_sections())
        result = await p.execute_tool(
            "get_sections", {"sections": ["s2115040", "c1705"]}
        )

        first, second = result.structured_content["sections"]
        assert len(first["title_attachments"]) == 1
        assert len(second["title_attachments"]) == 2
        assert _searches(p) == []
        assert len(s3.puts) == 1  # nothing rewritten on a hit

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "changes",
        [
            {"code_last_updated": "2026-11-10"},
            {"fetched_at": time.time() - 8 * 24 * 3600},
            {"data": {"index": {"ttl cha": [{"name": 1, "url": "x"}]}}},
            {"data": {"index": ["not", "a", "dict"]}},
            {"data": {"content": "a different kind of object"}},
        ],
    )
    async def test_an_unusable_object_means_a_search(self, s3, changes):
        body = {
            "version": 1,
            "path": "/title-attachments",
            "code_last_updated": CODE_DATE,
            "fetched_at": time.time() - 60,
            "data": {"index": {"ttl cha": [{"name": "A", "url": "u"}]}},
        }
        body.update(changes)
        s3.objects[KEY] = json.dumps(body).encode()

        p = _plugin(_two_sections())
        result = await p.execute_tool("get_section", {"guid": "c1705"})

        assert len(result.structured_content["title_attachments"]) == 2
        assert len(_searches(p)) == 1
        assert len(s3.puts) == 1

    @pytest.mark.asyncio
    async def test_an_unreachable_bucket_still_reads(self, s3):
        s3.get_error = RuntimeError("down")
        s3.put_error = RuntimeError("down")
        p = _plugin(_two_sections())
        result = await p.execute_tool("get_section", {"guid": "c1705"})

        assert result.success
        assert len(result.structured_content["title_attachments"]) == 2

    @pytest.mark.asyncio
    async def test_an_empty_list_is_not_shared(self, s3, monkeypatch):
        monkeypatch.setattr(
            "tests.test_ecode_title_attachments.ATTACHMENT_HITS", []
        )
        p = _plugin(_two_sections())
        result = await p.execute_tool("get_section", {"guid": "c1705"})

        assert result.structured_content["title_attachments"] == []
        assert s3.puts == []

    @pytest.mark.asyncio
    async def test_without_a_code_date_the_bucket_is_left_alone(
        self, s3, monkeypatch
    ):
        async def unknown(self):
            return None

        monkeypatch.setattr(EcodePlugin, "_code_last_updated", unknown)
        p = _plugin(_two_sections())
        result = await p.execute_tool("get_section", {"guid": "c1705"})

        assert len(result.structured_content["title_attachments"]) == 2
        assert s3.gets == [] and s3.puts == []
