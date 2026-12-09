import gzip
import zlib
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import httpx
import pytest

from src.constants import DEFAULT_ROBOTS
from src.exceptions import MaximumArtifactSizeExceeded
from src.spells import (
    ensure_text,
    fetch_text,
    get_robots,
    read_json_file,
    read_text_file,
    write_json_file,
)


class TestEnsureText:
    def test_bytes_decoded_as_utf8(self):
        """Bytes should be decoded as UTF-8."""
        utf8_bytes = "Příliš žluťoučký kůň".encode()
        result = ensure_text(utf8_bytes)
        assert result == "Příliš žluťoučký kůň"
        assert isinstance(result, str)

    def test_string_passed_through(self):
        """String input should be returned as-is."""
        text = "Příliš žluťoučký kůň"
        result = ensure_text(text)
        assert result == text
        assert isinstance(result, str)

    def test_empty_bytes(self):
        """Empty bytes should return empty string."""
        assert ensure_text(b"") == ""

    def test_empty_string(self):
        """Empty string should return empty string."""
        assert ensure_text("") == ""


def text_session(content, encodings=()):
    """Provide an async response that yields the supplied bytes."""

    body = BytesIO(content)

    async def read(size):
        return body.read(min(7, size))

    @asynccontextmanager
    async def get(_url, **_kwargs):
        yield SimpleNamespace(
            status=200,
            raw_headers=[(b"Content-Encoding", value.encode()) for value in encodings],
            content=SimpleNamespace(read=read),
        )

    return SimpleNamespace(get=get)


class TestFetchText:
    @pytest.mark.parametrize(
        ("encodings", "wire"),
        [
            ((), b"build log"),
            (("identity",), b"build log"),
            (("gzip",), gzip.compress(b"build log")),
            (("deflate",), zlib.compress(b"build log")),
            (("deflate",), zlib.compress(b"build log", wbits=-15)),
            (("gzip, deflate",), zlib.compress(gzip.compress(b"build log"))),
            (("deflate", "GZip"), gzip.compress(zlib.compress(b"build log"))),
            (("gzip, gzip",), gzip.compress(gzip.compress(b"build log"))),
            (("br",), bytes.fromhex("0f04806275696c64206c6f6703")),
            (("zstd",), bytes.fromhex("28b52ffd04584900006275696c64206c6f676363fdcc")),
        ],
    )
    async def test_previous_httpx_decoding(self, encodings, wire):
        """Match HTTPX on fragmented wire data, including optional codecs."""
        headers = [("Content-Encoding", value) for value in encodings]
        expected = httpx.Response(200, headers=headers, content=wire).text
        download = await fetch_text(
            "https://example.com/build.log.gz", text_session(wire, encodings)
        )
        assert download.text == expected

    async def test_corrupt_inner_encoding(self):
        """Report a decoding failure through the remote download error handler."""
        client = text_session(zlib.compress(b"not a gzip stream"), ("gzip, deflate",))
        with pytest.raises(aiohttp.ClientPayloadError):
            await fetch_text("https://example.com/build.log.gz", client)

    @pytest.mark.parametrize("length", [1024, 1025])
    async def test_stacked_decoded_limit(self, monkeypatch, length):
        """Count decoded bytes, not either of the compressed representations."""
        monkeypatch.setattr("src.spells.LOG_DETECTIVE_MAX_ARTIFACT_SIZE", 1)
        wire = zlib.compress(gzip.compress(b"x" * length))
        client = text_session(wire, ("gzip, deflate",))
        if length == 1024:
            download = await fetch_text("https://example.com/log", client)
            assert download.text == "x" * length
        else:
            with pytest.raises(MaximumArtifactSizeExceeded):
                await fetch_text("https://example.com/log", client)

    async def test_encoding_set_to_utf8(self):
        """Response encoding should be set to UTF-8."""
        url = "http://example.com/log.txt"
        czech_text = "Příliš žluťoučký kůň"

        client = text_session(czech_text.encode("utf-8"))
        response = await fetch_text(url, client=client)
        assert response.text == czech_text

    async def test_raises_on_oversized_response(self):
        """Response exceeding size limit should raise MaximumArtifactSizeExceeded."""
        url = "http://example.com/huge.log"
        oversized_content = b"x" * 2048

        client = text_session(oversized_content)
        with (
            patch("src.spells.LOG_DETECTIVE_MAX_ARTIFACT_SIZE", 1),
            pytest.raises(MaximumArtifactSizeExceeded),
        ):
            await fetch_text(url, client=client)

    async def test_accepts_response_within_limit(self):
        """Response within size limit should not raise."""
        url = "http://example.com/small.log"
        small_content = "x" * 512

        client = text_session(small_content.encode("utf-8"))
        with patch("src.spells.LOG_DETECTIVE_MAX_ARTIFACT_SIZE", 1):
            response = await fetch_text(url, client=client)
            assert response.text == small_content

    async def test_accepts_response_at_exact_limit(self):
        """Response exactly at the size limit should not raise."""
        url = "http://example.com/exact.log"
        exact_content = "x" * 1024

        client = text_session(exact_content.encode("utf-8"))
        with patch("src.spells.LOG_DETECTIVE_MAX_ARTIFACT_SIZE", 1):
            response = await fetch_text(url, client=client)
            assert response.text == exact_content


class TestJsonFileIO:
    def test_roundtrip_with_czech_characters(self, tmp_path):
        data = {
            "fail_reason": "Chyba při kompilaci",
            "how_to_fix": "Přidejte závislost na balíček",
            "nested": {"message": "Žluťoučký kůň úpěl ďábelské ódy"},
        }
        file_path = tmp_path / "test.json"

        write_json_file(file_path, data)
        result = read_json_file(file_path)

        assert result == data

    def test_unicode_not_escaped(self, tmp_path):
        data = {"text": "šěčřžýáíé"}
        file_path = tmp_path / "test.json"

        write_json_file(file_path, data)

        # read raw file content to verify no escaping
        raw_content = file_path.read_text(encoding="utf-8")
        assert "šěčřžýáíé" in raw_content
        assert "\\u" not in raw_content


class TestReadTextFile:
    def test_reads_utf8_content(self, tmp_path):
        content = "Příliš žluťoučký kůň úpěl ďábelské ódy"
        file_path = tmp_path / "test.txt"
        file_path.write_text(content, encoding="utf-8")

        result = read_text_file(file_path)

        assert result == content


class TestGetRobots:
    """Tests for robots.txt retrieval function"""

    def test_file_retrieval(self, clear_robots_cache):  # pylint: disable=unused-argument
        """Test that robots.txt file is properly returned"""
        robots_txt = get_robots()
        assert isinstance(robots_txt, str)
        assert robots_txt != DEFAULT_ROBOTS

    @patch("src.spells.STATIC_SOURCE_DIR", "this/path/does/not/exist")
    def test_default_fallback(self, clear_robots_cache):  # pylint: disable=unused-argument
        """Test that default fallback is used if file is not accessible"""
        robots_txt = get_robots()
        assert isinstance(robots_txt, str)
        assert robots_txt == DEFAULT_ROBOTS
