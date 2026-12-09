"""
Some random spells and helpers for backend :magic:
"""

import json
import logging
import os
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import AsyncExitStack, aclosing, contextmanager
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import aiohttp
import httpx
import sentry_sdk

from src.client import RemoteResourceClient, remote_timeout
from src.constants import (
    DEFAULT_ROBOTS,
    FETCH_TIMEOUT,
    LOG_DETECTIVE_MAX_ARTIFACT_SIZE,
    STATIC_SOURCE_DIR,
)
from src.exceptions import MaximumArtifactSizeExceeded
from src.log_cleaning import (
    SNIPPET_LENGTH_THRESHOLD,
    html_careful_unescape,
    log_schema_redaction,
    snap_indexes_to_text,
)
from src.sanitization import (
    SANITIZATION_PIPELINE,
    SchemaRedactionPipeline,
)
from src.schema import (
    FeedbackLogSchema,
    FeedbackSchema,
    NameContentSchema,
)


@contextmanager
def get_temporary_dir() -> Iterator[Path]:
    temp_dir = Path(tempfile.mkdtemp())
    try:
        yield temp_dir
    finally:
        shutil.rmtree(temp_dir)


def find_file_by_name(name: str, path: Path) -> Path | None:
    """
    Find file by name in the path.

    Args:
        name: Name of the file
        path: Path where to search
    """

    for file in path.rglob(name):
        if file.is_file():
            return file

    return None


def get_logger(logger_name: str):
    """Initialize a logger for this server"""
    log = logging.getLogger(logger_name)
    if getattr(log, "initialized", False):
        return log

    log.setLevel("DEBUG")

    # Drop the default handler, we will create it ourselves
    log.handlers = []

    # STDOUT
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter(logging.BASIC_FORMAT))
    stream_handler.setLevel("INFO")
    log.addHandler(stream_handler)

    log.initialized = True  # type: ignore
    return log


def start_sentry() -> bool:
    """Initializes sentry if the `SENTRY_SDN` is defined.
    Returns bool depending on service being initialized"""
    if sentry_dsn := os.environ.get("SENTRY_SDN"):
        sentry_sdk.init(dsn=sentry_dsn, traces_sample_rate=1.0)
        return True
    return False


def read_json_file(path: Path | str) -> Any:
    """
    Read JSON file with consistent UTF-8 encoding.

    Args:
        path: Path to the JSON file

    Returns:
        Parsed JSON content
    """
    with open(path, encoding="utf-8") as fp:
        return json.load(fp)


def write_json_file(path: Path | str, data: Any, indent: int = 4) -> None:
    """
    Write JSON file with consistent UTF-8 encoding.

    Uses ensure_ascii=False to preserve Unicode characters (like Czech diacritics)
    instead of escaping them to \\uXXXX sequences.

    Args:
        path: Path to the JSON file
        data: Data to serialize as JSON
        indent: Indentation level (default: 4)
    """
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, indent=indent, ensure_ascii=False)


def read_text_file(path: Path | str) -> str:
    """
    Read text file with consistent UTF-8 encoding.

    Args:
        path: Path to the text file

    Returns:
        File content as string
    """
    with open(path, encoding="utf-8") as fp:
        return fp.read()


@dataclass
class TextDownload:
    """Decoded artifact plus its final response metadata (no open connection)."""

    response: aiohttp.ClientResponse
    text: str

    def raise_for_status(self) -> None:
        """Reject non-success responses, including a redirect without a Location."""
        if 300 <= self.response.status < 400:
            raise aiohttp.ClientResponseError(
                self.response.request_info,
                self.response.history,
                status=self.response.status,
                message=self.response.reason or "",
                headers=self.response.headers,
            )
        self.response.raise_for_status()


class _LogBody(httpx.AsyncByteStream):
    """Read directly from aiohttp without introducing another async generator."""

    def __init__(self, reader: aiohttp.StreamReader):
        self.reader = reader

    # HTTPX uses an async generator; returning an async iterator has the same contract.
    def __aiter__(self):  # pylint: disable=invalid-overridden-method
        return self

    async def __anext__(self):
        chunk = await self.reader.read(65536)
        if not chunk:
            raise StopAsyncIteration
        return chunk


class _LogResponse(httpx.Response):
    """Keep the raw HTTPX iterator alive so its owner can close it on error."""

    def __init__(self, response: aiohttp.ClientResponse, cleanup: AsyncExitStack):
        super().__init__(
            response.status,
            headers=response.raw_headers,
            stream=_LogBody(response.content),
        )
        self.cleanup = cleanup

    # Return the async generator itself so cleanup owns the exact iterator HTTPX reads.
    def aiter_raw(self, chunk_size=None):  # pylint: disable=invalid-overridden-method
        raw = super().aiter_raw(chunk_size)
        self.cleanup.push_async_callback(raw.aclose)
        return raw


async def fetch_text(
    url: str, client: RemoteResourceClient, timeout: float = FETCH_TIMEOUT
) -> TextDownload:
    """Read decompressed bytes incrementally and enforce the artifact size limit."""
    data = bytearray()
    async with (
        client.get(
            url, timeout=remote_timeout(timeout), auto_decompress=False
        ) as response,
        AsyncExitStack() as cleanup,
    ):
        # aiohttp owns the connection; HTTPX only decodes its raw byte stream.
        decoded = _LogResponse(response, cleanup)
        cleanup.push_async_callback(decoded.aclose)
        try:
            async with aclosing(decoded.aiter_bytes()) as chunks:
                async for chunk in chunks:
                    if len(data) + len(chunk) > LOG_DETECTIVE_MAX_ARTIFACT_SIZE * 1024:
                        raise MaximumArtifactSizeExceeded
                    data.extend(chunk)
        except httpx.DecodingError as exc:
            raise aiohttp.ClientPayloadError(str(exc)) from exc
        return TextDownload(response, data.decode("utf-8", errors="replace"))


def ensure_text(content: str | bytes) -> str:
    """
    Ensure content is a UTF-8 decoded string.

    Args:
        content: String or bytes content

    Returns:
        UTF-8 decoded string
    """
    if isinstance(content, bytes):
        return content.decode("utf-8")
    return content


def clean_string(string: str, pipeline: SchemaRedactionPipeline) -> str:
    """
    Perform sanitization on a string (without adjusting indexes).
    """
    result = html_careful_unescape(string)
    for redaction in pipeline.steps:
        result = redaction.pattern.sub(redaction.replacement, result)
    return result


def clean_log_schema(log_schema: FeedbackLogSchema) -> FeedbackLogSchema:
    """
    Clean and sanitize a FeedbackLogSchema object by adding snippet texts,
    unescaping HTML entities, snapping snippet indexes to nearby newlines,
    and redacting personal information.

    Args:
        log_schema: The FeedbackLogSchema object to clean.
        pipeline: The SchemaRedactionPipeline containing redaction steps.

    Returns:
        The cleaned and sanitized FeedbackLogSchema object.
    """
    # 1) add snippet texts
    for snippet in log_schema.snippets:
        if snippet.text:
            continue
        if snippet.end_index == -1:
            snippet.end_index = len(log_schema.content)
        if snippet.start_index > snippet.end_index:
            snippet.start_index, snippet.end_index = (
                snippet.end_index,
                snippet.start_index,
            )
        if snippet.end_index - snippet.start_index < SNIPPET_LENGTH_THRESHOLD:
            continue
        snippet.text = log_schema.content[snippet.start_index : snippet.end_index]
    # 2) fix html escapes
    for snippet in log_schema.snippets:
        if snippet.text:
            snippet.text = clean_string(snippet.text, SANITIZATION_PIPELINE)
        snippet.user_comment = clean_string(snippet.user_comment, SANITIZATION_PIPELINE)
    log_schema.content = html_careful_unescape(log_schema.content)
    # 3) adjust indexes (let's use only ratio) + \n snapping
    snap_indexes_to_text(log_schema, ratio=0.02)
    # 4) redact personal info (with proper index adjustments)
    for step in SANITIZATION_PIPELINE.steps:
        log_schema.content = log_schema_redaction(
            log_schema.content, step, log_schema.snippets
        )
    return log_schema


def sanitize_uploaded_schema(input_schema: FeedbackSchema) -> FeedbackSchema:
    """
    Run sanitization on every viable string within a FeedbackSchema

    Args:
        input_schema: FeedbackSchema of a currently uploaded logs + snippets

    Returns:
        FeedbackSchema with sanitized/redacted personal data
    """

    sanitized_logs: dict[str, FeedbackLogSchema] = {
        name: clean_log_schema(schema) for name, schema in input_schema.logs.items()
    }

    result = FeedbackSchema(
        fail_reason=clean_string(input_schema.fail_reason, SANITIZATION_PIPELINE),
        how_to_fix=clean_string(input_schema.how_to_fix, SANITIZATION_PIPELINE),
        logs=sanitized_logs,
    )
    if isinstance(input_schema.spec_file, NameContentSchema):
        result.spec_file = NameContentSchema(
            name=input_schema.spec_file.name,
            content=clean_string(input_schema.spec_file.content, SANITIZATION_PIPELINE),
        )
    if isinstance(input_schema.container_file, NameContentSchema):
        result.container_file = NameContentSchema(
            name=input_schema.container_file.name,
            content=clean_string(
                input_schema.container_file.content, SANITIZATION_PIPELINE
            ),
        )

    return result


def _try_parse_date(name: str) -> date | None:
    try:
        return date.fromisoformat(name)
    except ValueError:
        return None


def build_filtered_archive(feedback_dir: str, since_date: date) -> Path | None:
    """
    Build a tar.gz archive containing only result date-folders from since_date onward.

    Returns the path to the temporary archive file, or None if no data matched.
    The caller is responsible for deleting the file after use.
    """
    feedback_path = Path(feedback_dir)
    if not feedback_path.is_dir():
        return None

    result_dirs = sorted(
        d
        for d in feedback_path.iterdir()
        if d.is_dir()
        and (parsed := _try_parse_date(d.name)) is not None
        and parsed >= since_date
        and any(f.is_file() for f in d.rglob("*.json"))
    )

    if not result_dirs:
        return None

    fd, tmp_name = tempfile.mkstemp(suffix=".tar.gz")
    os.close(fd)
    success = False
    try:
        with tarfile.open(tmp_name, "w:gz") as tar:
            for d in result_dirs:
                tar.add(d, arcname=f"results/results/{d.name}")
        success = True
    finally:
        if not success:
            os.unlink(tmp_name)

    return Path(tmp_name)


@lru_cache(maxsize=1)
def get_robots() -> str:
    """Return contents robots.txt, if the file doesn't exist return built-in default."""

    try:
        with open(
            os.path.join(STATIC_SOURCE_DIR, "robots.txt"), encoding="utf-8"
        ) as robots:
            return robots.read()
    except FileNotFoundError:
        return DEFAULT_ROBOTS
