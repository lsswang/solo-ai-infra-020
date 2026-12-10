"""pytest 共享夹具。"""

from __future__ import annotations

import pytest

from laota_survey.fixtures import (
    build_adversarial_document,
    build_console_fixture,
    dump_utf8,
)
from laota_survey.reference import build_reference
from laota_survey.parser import StreamingJSONParser
from laota_survey.ingest import SurveyIngest


@pytest.fixture(scope="session")
def adversarial_bytes() -> bytes:
    return build_adversarial_document()


@pytest.fixture(scope="session")
def adversarial_ref(adversarial_bytes):
    return build_reference(adversarial_bytes)


@pytest.fixture
def console_document_bytes() -> bytes:
    doc, _meta = build_console_fixture()
    return dump_utf8(doc)


def run_stream(data: bytes, *, chunk: str = "full", seed: int = 1,
               offset_base: int = 0, unit: str = "root",
               inherited=None) -> SurveyIngest:
    """用指定分块方式跑完整文件并 finish，返回编排台账。"""
    ing = SurveyIngest()
    p = StreamingJSONParser(ing, offset_base=offset_base, unit=unit, inherited=inherited)
    if chunk == "full":
        p.feed(data)
    elif chunk == "1b":
        for b in data:
            p.feed_byte(b)
    elif chunk == "two":
        k = len(data) // 2
        p.feed(data[:k])
        p.feed(data[k:])
    elif chunk == "random":
        import random
        rng = random.Random(seed)
        pos = 0
        while pos < len(data):
            n = rng.randint(1, 64)
            p.feed(data[pos:pos + n])
            pos += n
    else:
        raise ValueError(chunk)
    p.finish()
    return ing
