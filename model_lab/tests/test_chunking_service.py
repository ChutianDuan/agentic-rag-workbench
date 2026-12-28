"""Actual chunking behavior is tested independently from retrieval models."""

import pytest

from application.rag.modules.ingest.chunking_service import chunk_text_by_title
from application.rag.shared.text_chunker import simple_chunk_text


@pytest.mark.parametrize("name", ["guide.md", "guide.txt"])
def test_no_heading_uses_same_overlapping_character_windows(name):
    text = "abcdefghij"
    chunks = chunk_text_by_title(text, name, chunk_size=6, overlap=2)
    assert chunks == simple_chunk_text(text, 6, 2) == ["abcdef", "efghij"]


def test_markdown_sections_do_not_split_on_headings_inside_code():
    text = "# API\n~~~python\n# sample\n~~~\n\n# Worker\nqueue"
    chunks = chunk_text_by_title(text, "guide.md", chunk_size=100, overlap=0)
    assert chunks == ["# API\n~~~python\n# sample\n~~~", "# Worker\nqueue"]


@pytest.mark.parametrize("overlap", [-1, 10])
def test_invalid_overlap_fails_for_both_strategies(overlap):
    with pytest.raises(ValueError):
        chunk_text_by_title("content", "guide.md", 10, overlap)
    with pytest.raises(ValueError):
        simple_chunk_text("content", 10, overlap)
