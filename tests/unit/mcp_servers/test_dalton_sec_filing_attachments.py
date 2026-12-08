"""Unit tests for `dalton_sec_mcp_server.get_filing_attachments` format support."""

from __future__ import annotations

import inspect
from unittest.mock import create_autospec

import pytest
from edgar import Company, Filing, Filings
from edgar.attachments import Attachment

from plugins.dalton_sec import dalton_sec_mcp_server as ds
from ptc_agent.core.tool_generator import ToolFunctionGenerator


def _wire_fake_filing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    document: str = "ex99-1.htm",
    text_value: str | bytes | None = "Revenue ... 100 ...",
    markdown_value: str | None = "| Metric | Q1 | Q2 | Q3 | Q4 |\n|---|---|---|---|---|\n| Revenue | 10 | 20 | 30 | 40 |",
    html_content: str | bytes | None = "<table><tr><th>Metric</th><th>Q4</th></tr><tr><td>Revenue</td><td>40</td></tr></table>",
    is_binary: bool = False,
    is_text: bool = True,
) -> Attachment:
    """Stub EDGAR calls with `create_autospec` doubles (no network)."""
    att = create_autospec(Attachment, instance=True)
    att.sequence_number = "2"
    att.document = document
    att.document_type = "EX-99.1"
    att.display_description = "Earnings Release"
    att.size = 4096
    att.url = f"https://www.sec.gov/Archives/edgar/data/999001/000099900126000012/{document}"
    att.text.return_value = text_value
    att.markdown.return_value = markdown_value
    att.content = html_content
    att.is_binary.return_value = is_binary
    att.is_text.return_value = is_text

    filing = create_autospec(Filing, instance=True)
    filing.form = "6-K"
    filing.filing_date = "2026-02-20"
    filing.report_date = "2025-12-31"
    filing.accession_no = "0000999001-26-000012"
    filing.attachments = [att]

    filings = create_autospec(Filings, instance=True)
    filings.__len__.return_value = 1
    filings.head.return_value = [filing]
    filings.filter.return_value = filings

    company = create_autospec(Company, instance=True)
    company.name = "Acme Holdings Ltd"
    company.cik = "0000999001"

    monkeypatch.setattr(
        ds,
        "resolve_cik",
        create_autospec(ds.resolve_cik, return_value=("0000999001", "Acme Holdings Ltd")),
    )
    monkeypatch.setattr(
        ds,
        "_get_edgar_company",
        create_autospec(ds._get_edgar_company, return_value=company),
    )
    monkeypatch.setattr(
        ds,
        "_edgar_filings",
        create_autospec(ds._edgar_filings, return_value=filings),
    )
    return att


class TestGetFilingAttachmentsFormat:
    def test_default_format_is_text_and_preserves_exact_response_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        att = _wire_fake_filing(monkeypatch)
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document_type="EX-99.1",
        )
        expected_data_keys = {
            "ticker",
            "company",
            "cik",
            "form",
            "filing_date",
            "accession_no",
            "attachments",
            "selected",
            "text",
            "total_chars",
            "truncated",
        }
        expected_top_keys = expected_data_keys | {
            "ok",
            "status",
            "data",
            "count",
            "source",
            "symbol",
            "_sources",
            "_declared_sources",
        }
        assert set(res.keys()) == expected_top_keys
        assert set(res["data"].keys()) == expected_data_keys
        assert "format" not in res
        assert "format" not in res["data"]
        assert res["ok"] is True
        assert res["text"] == "Revenue ... 100 ..."
        assert res["truncated"] is False
        assert res["total_chars"] == len("Revenue ... 100 ...")
        att.text.assert_called_once_with()
        att.markdown.assert_not_called()

        # Explicit format="text" also omits the `format` echo key
        res_explicit = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document_type="EX-99.1",
            format="text",
        )
        assert res_explicit == res

    def test_markdown_format_calls_attachment_markdown_with_pipe_tables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        md = "| Metric | Q1 | Q2 | Q3 | Q4 |\n|---|---|---|---|---|\n| Revenue | 10 | 20 | 30 | 40 |"
        att = _wire_fake_filing(monkeypatch, markdown_value=md)
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="ex99-1.htm",
            format="markdown",
        )
        assert res["ok"] is True
        assert res["format"] == "markdown"
        assert res["data"]["format"] == "markdown"
        assert res["text"] == md
        assert res["truncated"] is False
        att.markdown.assert_called_once_with()
        att.text.assert_not_called()

    def test_html_format_returns_raw_content_and_decodes_bytes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw_html = b"<table><tr><td>Revenue</td><td>40</td></tr></table>"
        att = _wire_fake_filing(monkeypatch, html_content=raw_html)
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="ex99-1.htm",
            format="html",
        )
        assert res["ok"] is True
        assert res["format"] == "html"
        assert res["data"]["format"] == "html"
        assert res["text"] == raw_html.decode("utf-8")
        assert res["truncated"] is False
        att.text.assert_not_called()
        att.markdown.assert_not_called()

    def test_html_format_rejects_binary_pdf_with_same_error_as_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire_fake_filing(
            monkeypatch,
            document="slides.pdf",
            text_value=None,
            html_content=b"%PDF-1.7\n\x00\xff\xfe binary payload",
            is_binary=True,
            is_text=False,
        )
        res_text = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="slides.pdf",
            format="text",
        )
        res_html = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="slides.pdf",
            format="html",
        )
        assert res_html == res_text
        assert res_html["ok"] is False
        assert res_html["status"] == "error"
        assert res_html["error"] == "upstream_error"
        assert "binary or not text-extractable" in res_html["detail"]
        assert "text" not in res_html

    def test_html_format_rejects_binary_bytes_even_without_binary_extension(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire_fake_filing(
            monkeypatch,
            document="mystery.htm",
            html_content=b"%PDF-1.4\n\x00\xff\xfe",
            is_binary=False,
            is_text=True,
        )
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="mystery.htm",
            format="html",
        )
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["error"] == "upstream_error"
        assert "binary or not text-extractable" in res["detail"]
        assert "text" not in res

    @pytest.mark.parametrize(
        ("fmt", "expected_prefix", "expected_total"),
        [
            ("text", "A" * 20, 50),
            ("markdown", "| " + "M" * 18, 52),
            ("html", "<table>" + "H" * 13, 65),
        ],
    )
    def test_max_chars_truncation_is_consistent_across_formats(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fmt: str,
        expected_prefix: str,
        expected_total: int,
    ) -> None:
        _wire_fake_filing(
            monkeypatch,
            text_value="A" * 50,
            markdown_value="| " + "M" * 50,
            html_content="<table>" + "H" * 50 + "</table>",
        )
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="ex99-1.htm",
            max_chars=20,
            format=fmt,
        )
        assert res["ok"] is True
        if fmt == "text":
            assert "format" not in res
            assert "format" not in res["data"]
        else:
            assert res["format"] == fmt
            assert res["data"]["format"] == fmt
        assert res["text"] == expected_prefix
        assert len(res["text"]) == 20
        assert res["total_chars"] == expected_total
        assert res["truncated"] is True
        assert res["data"]["truncated"] is True

    @pytest.mark.parametrize("bad_fmt", ["pdf", "xml", ""])
    def test_invalid_format_returns_error(
        self, monkeypatch: pytest.MonkeyPatch, bad_fmt: str
    ) -> None:
        _wire_fake_filing(monkeypatch)
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="ex99-1.htm",
            format=bad_fmt,
        )
        assert res["ok"] is False
        assert res["status"] == "error"

    def test_markdown_none_returns_error_envelope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire_fake_filing(monkeypatch, markdown_value=None)
        res = ds.get_filing_attachments(
            ticker="ACME",
            form="6-K",
            document="ex99-1.htm",
            format="markdown",
        )
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["error"] == "upstream_error"
        assert "markdown" in res["detail"]

    def test_docstring_mentions_markdown_for_html_tables_and_meets_contract(self) -> None:
        doc = inspect.cleandoc(ds.get_filing_attachments.__doc__ or "")
        assert "markdown" in doc
        assert "HTML" in doc
        assert "table" in doc.lower()
        assert "format:" in doc
        assert len(doc) <= 920
        return_type, return_desc = ToolFunctionGenerator()._extract_return_info(doc)
        assert return_type == "dict"
        assert return_desc != "Tool execution result"
