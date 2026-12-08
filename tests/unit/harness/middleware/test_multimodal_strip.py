"""The read side: what the model about to be called can still see.

Its counterpart, the Read interception that puts an attachment into history in
the first place, is covered in ``test_multimodal_read``.
"""

import base64
import io
import os  # DALTON-HOOK(attachment-native-cap): byte-total tests' noise PNGs
import types

import pypdf
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from PIL import Image

<<<<<<< HEAD:tests/unit/ptc_agent/middleware/test_multimodal_strip.py
from ptc_agent.agent.middleware._message_utils import order_tool_results_first
# DALTON-HOOK(attachment-native-cap): byte-total tests replay the offload view.
from ptc_agent.agent.middleware.file_operations.multimodal_strip import (
=======
from harness.agent.middleware._message_utils import order_tool_results_first
from harness.agent.middleware.file_operations.multimodal_strip import (
>>>>>>> upstream/main:tests/unit/harness/middleware/test_multimodal_strip.py
    _IF_NOT,
    PLACEHOLDER_GUIDANCE,
    MultimodalStripMiddleware,
    placeholder_guidance,
    remove_attachments,
    strip_unsupported_content_blocks,
)
from ptc_agent.agent.middleware.thinking_binding import without_thinking
from src.llms.llm import LLM, get_input_modalities


def _system_text(request) -> str:
    """The system message as flat text, whether it is a string or block list."""
    content = request.system_message.content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") for b in content if isinstance(b, dict)
        )
    return str(content)


def _pdf_bytes(pages: int = 1) -> bytes:
    """A structurally valid PDF. Generated rather than committed as a blob so the
    page count is a parameter — that is what the provider ceiling is measured in."""
    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _read_result(call_id: str, path: str, block: dict | None = None) -> list:
    """A Read call and its result carrying an attachment."""
    block = block or {
        "type": "file", "base64": "JVBERi0=", "mime_type": "application/pdf",
        "filename": "x.pdf", "pages": 3,
    }
    return [
        AIMessage(content="", tool_calls=[
            {"name": "Read", "args": {"file_path": path}, "id": call_id}
        ]),
        ToolMessage(
            content=[{"type": "text", "text": f"Loading: {path}"}, block],
            tool_call_id=call_id,
            id=f"t-{call_id}",
        ),
    ]


class TestRemoveAttachments:
    """What stands in for an attachment taken out to fit the context window."""

    def test_a_pdf_read_names_its_path_and_pages(self):
        msgs = _read_result("c1", "docs/a.pdf")
        (_, result) = remove_attachments(msgs, {"t-c1"})
        assert result.content[1]["text"] == (
            "[docs/a.pdf (3 pages) was removed from the conversation to fit the context "
            "window. Read it again by page range if you need it.]"
        )
        assert result.content[0] == msgs[1].content[0]

    def test_a_one_page_pdf_is_one_page(self):
        msgs = _read_result("c1", "docs/a.pdf")
        (_, result) = remove_attachments(msgs, {"t-c1"}, pages=lambda block: 1)
        assert result.content[1]["text"].startswith("[docs/a.pdf (1 page) was removed")

    def test_an_image_read_names_its_path(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}
        (_, result) = remove_attachments(_read_result("c1", "charts/c.png", image), {"t-c1"})
        assert result.content[1]["text"] == (
            "[Image charts/c.png was removed from the conversation to fit the context window.]"
        )

    def test_an_upload_names_what_it_carries(self):
        upload = HumanMessage(id="h1", content=[
            {"type": "text", "text": "[Attached PDF: q3.pdf (saved to work/uploads/q3.pdf)]"},
            {"type": "file", "base64": "JVBERi0=", "mime_type": "application/pdf",
             "filename": "q3.pdf"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
        ])
        (result,) = remove_attachments([upload], {"h1"}, pages=lambda block: None)
        assert [b["text"] for b in result.content[1:]] == [
            "[q3.pdf was removed from the conversation to fit the context window. "
            "Read it again by page range if you need it.]",
            "[Image was removed from the conversation to fit the context window.]",
        ]

    def test_an_unsaved_upload_asks_for_it_again_instead_of_a_read(self):
        upload = HumanMessage(id="h1", content=[
            {"type": "file", "base64": "JVBERi0=", "mime_type": "application/pdf",
             "filename": "q3.pdf", "unsaved": True},
        ])
        (result,) = remove_attachments([upload], {"h1"}, pages=lambda block: 12)
        assert result.content == [{"type": "text", "text": (
            "[q3.pdf (12 pages) was removed from the conversation to fit the context "
            "window, and no copy was saved. Ask the user to attach it again if you need it.]"
        )}]

    def test_an_image_uploaded_with_no_saved_copy_asks_for_it_again(self):
        upload = HumanMessage(id="h1", content=[
            {"type": "text", "text": "[Attached image: chart.png]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            {"type": "text", "text": "[Attached image: kept.png (saved to work/uploads/kept.png)]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,def"}},
        ])
        (result,) = remove_attachments([upload], {"h1"})
        assert [b["text"] for b in result.content] == [
            "[Attached image: chart.png]",
            "[Image chart.png was removed from the conversation to fit the context window, "
            "and no copy was saved. Ask the user to attach it again if you need it.]",
            "[Attached image: kept.png (saved to work/uploads/kept.png)]",
            "[Image was removed from the conversation to fit the context window.]",
        ]

    @pytest.mark.parametrize("path", [None, "work/uploads/chart.png"], ids=["unsaved", "saved"])
    def test_the_label_the_server_writes_is_the_one_read_back(self, path):
        from src.server.models.additional_context import MultimodalContext
        from src.server.utils.multimodal_context import inject_multimodal_context, inline_attachment

        image = inline_attachment(
            MultimodalContext(type="image", data="data:image/png;base64,YWJj", description="chart.png")
        )
        image.route, image.path = "native", path
        (written,) = inject_multimodal_context([{"role": "user", "content": "what is this?"}], [image])
        upload = HumanMessage(id="h1", content=written["content"])
        (result,) = remove_attachments([upload], {"h1"})
        asked = "Ask the user to attach it again" in result.content[1]["text"]
        assert asked is (path is None)

    def test_messages_not_named_are_the_same_objects(self):
        msgs = _read_result("c1", "docs/a.pdf")
        assert remove_attachments(msgs, {"other"}) is msgs
        assert remove_attachments(msgs, set()) is msgs


class TestStripUnsupportedContentBlocks:
    def test_vision_model_passes_through(self):
        """Vision model (has_image=True, has_pdf=True): messages returned unchanged."""
        msgs = [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
            AIMessage(content="I see an image"),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=True, has_pdf=True)
        assert result is msgs  # exact same object, no copy

    def test_the_guidance_rides_on_the_first_placeholder_only(self):
        msgs = [
            HumanMessage(content=[
                {"type": "text", "text": "first"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
            HumanMessage(content=[
                {"type": "text", "text": "second"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,def"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,ghi"}},
            ]),
        ]
        result = strip_unsupported_content_blocks(
            msgs, has_image=False, has_pdf=False, guidance="Ask for a description."
        )
        placeholders = [
            b["text"] for m in result for b in m.content if "not visible" in b["text"]
        ]
        assert len(placeholders) == 3
        assert "Ask for a description." in placeholders[0]
        assert all("Ask for a description" not in p for p in placeholders[1:])

    def test_a_url_read_is_not_said_to_be_in_the_workspace(self):
        # The server fetched it; nothing wrote it into the workspace.
        url = "https://example.test/report.pdf"
        msgs = [
            *_read_result("c1", "docs/a.pdf"),
            *_read_result("c2", url),
            *_read_result("c3", "docs/b.pdf"),
        ]
        result = strip_unsupported_content_blocks(
            msgs, has_image=True, has_pdf=False, guidance=placeholder_guidance
        )
        texts = [m.content[1]["text"] for m in result if isinstance(m, ToolMessage)]

        # DALTON-HOOK(dense-image-reading): a URL is not in the workspace. This
        # call passes no tool list, so the note stays on the generic reading.
        assert texts[0].endswith(f" {PLACEHOLDER_GUIDANCE}]")
        assert texts[1] == (
            "[PDF attached in a prior turn, not visible to the current model. "
            f"文件在 {url}，不在工作区。{PLACEHOLDER_GUIDANCE}]"
        )
        assert "文件仍在工作区" not in texts[1]
        assert "先用 Python 提取" not in texts[1]
        # Each guidance is said once, on the first block it applies to.
        assert texts[2] == "[PDF attached in a prior turn, not visible to the current model.]"

    def test_text_only_strips_image_blocks(self):
        msgs = [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is not msgs
        content = result[0].content
        assert len(content) == 2
        assert content[0] == {"type": "text", "text": "Look at this"}
        assert content[1]["type"] == "text"
        assert "not visible" in content[1]["text"]

    def test_text_only_strips_pdf_blocks(self):
        msgs = [
            HumanMessage(content=[
                {"type": "file", "base64": "abc", "mime_type": "application/pdf", "filename": "doc.pdf"},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        content = result[0].content
        assert content[0]["type"] == "text"
        assert "PDF" in content[0]["text"]

    def test_text_only_strips_anthropic_native_image_blocks(self):
        """Regression: an Anthropic-lineage turn leaves ``type: image`` blocks,
        not ``image_url``. Missing that shape let the most common vision→text-only
        switch replay raw blocks and 400."""
        msgs = [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": "abc",
                }},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is not msgs
        content = result[0].content
        assert content[0] == {"type": "text", "text": "Look at this"}
        assert content[1]["type"] == "text"
        assert "not visible" in content[1]["text"]
        # The checkpoint keeps the original block — the strip is read-side only.
        assert msgs[0].content[1]["type"] == "image"

    def test_text_only_strips_langchain_v1_image_blocks(self):
        """The v1 shape keys the payload on `base64` instead of `source`; matching
        on the block type alone keeps either from slipping through."""
        msgs = [
            HumanMessage(content=[
                {"type": "image", "base64": "abc", "mime_type": "image/png"},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is not msgs
        assert result[0].content[0]["type"] == "text"

    @pytest.mark.parametrize(
        "block",
        [
            {"type": "file", "base64": "abc", "mime_type": None},
            {"type": "file", "base64": "abc"},
            {"type": "file", "base64": "abc", "mime_type": "image/png"},
        ],
        ids=["null-mime", "no-mime-key", "non-pdf-mime"],
    )
    def test_unclassifiable_file_blocks_fail_closed(self, block):
        """`pdf` is the only file-modality flag we have, so a file block we can't
        classify is one a model without it cannot accept. Matching on mime left
        these through — and on a null mime the old `.startswith` raised outright."""
        msgs = [HumanMessage(content=[block])]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is not msgs
        assert result[0].content[0]["type"] == "text"

    def test_text_only_strips_anthropic_native_document_blocks(self):
        """``document`` is what Anthropic calls a PDF block, so one echoed back
        by a provider arrives under that type rather than the ``file`` we write."""
        msgs = [
            HumanMessage(content=[
                {"type": "document", "source": {
                    "type": "base64", "media_type": "application/pdf", "data": "abc",
                }},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is not msgs
        assert result[0].content[0]["type"] == "text"
        assert "PDF" in result[0].content[0]["text"]

    def test_a_document_block_honors_the_page_ceiling(self):
        msgs = [HumanMessage(content=[{"type": "document", "base64": "abc", "pages": 900}])]
        result = strip_unsupported_content_blocks(
            msgs, has_image=False, has_pdf=True, max_pdf_pages=100
        )
        assert result is not msgs
        assert "900 pages" in result[0].content[0]["text"]

    def test_a_pdf_model_keeps_document_blocks(self):
        msgs = [HumanMessage(content=[{"type": "document", "base64": "abc"}])]
        assert strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=True) is msgs

    def test_vision_model_keeps_anthropic_native_image_blocks(self):
        msgs = [
            HumanMessage(content=[
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": "abc",
                }},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=True, has_pdf=False)
        assert result is msgs

    def test_mixed_content_preserves_text_blocks(self):
        msgs = [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this chart"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=True)
        content = result[0].content
        assert any(b.get("text") == "Look at this chart" for b in content)

    def test_string_content_unchanged(self):
        msgs = [HumanMessage(content="hello"), AIMessage(content="hi")]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is msgs  # no list content, no changes
        assert result[0].content == "hello"

    def test_image_supported_pdf_not(self):
        msgs = [
            HumanMessage(content=[
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
            HumanMessage(content=[
                {"type": "file", "base64": "xyz", "mime_type": "application/pdf", "filename": "doc.pdf"},
            ]),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=True, has_pdf=False)
        # Image preserved
        assert result[0].content[0]["type"] == "image_url"
        # PDF stripped
        assert result[1].content[0]["type"] == "text"
        assert "PDF" in result[1].content[0]["text"]

    def test_original_messages_not_mutated(self):
        original_content = [
            {"type": "text", "text": "test"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
        ]
        msgs = [HumanMessage(content=original_content.copy())]
        strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        # Original message content should be unchanged
        assert msgs[0].content[1]["type"] == "image_url"

    def test_no_visual_blocks_passes_through(self):
        """Messages with only text blocks pass through unchanged."""
        msgs = [
            HumanMessage(content=[{"type": "text", "text": "hello"}]),
            AIMessage(content="response"),
        ]
        result = strip_unsupported_content_blocks(msgs, has_image=False, has_pdf=False)
        assert result is msgs


def _request(manifest_model):
    """A model-call request carrying only what _resolve_target reads."""
    metadata = {"manifest_model": manifest_model} if manifest_model else {}
    return types.SimpleNamespace(model=types.SimpleNamespace(metadata=metadata))


class TestResolveModalities:
    """The middleware runs inside ModelResilienceMiddleware, so the client on the
    request is the one that will actually be called — including after a fallback.
    """

    def test_reads_the_stamped_model_not_the_configured_one(self):
        mw = MultimodalStripMiddleware(model_name="gpt-6.2-sol")
        # Configured for a vision model, but resilience substituted a text-only
        # client; judging on the configured name would replay image blocks at it.
        assert mw._resolve_target(_request("glm-5.3"))[1] == ["text"]

    def test_custom_modalities_apply_only_to_the_configured_model(self):
        mw = MultimodalStripMiddleware(model_name="my-custom-vlm", custom_modalities=["text", "image"])
        assert mw._resolve_target(_request("my-custom-vlm"))[1] == ["text", "image"]
        # A fallback is a different model — the override must not follow it over.
        assert mw._resolve_target(_request("glm-5.3"))[1] == ["text"]

    def test_an_unstamped_client_is_text_only_even_under_a_vision_parent(self):
        """Regression: a bare-string subagent resolves via ``init_chat_model`` and
        carries no stamp. Lending it the configured model's modalities let a
        vision parent replay image blocks into a text-only subagent — the exact
        400 this strip exists to prevent."""
        mw = MultimodalStripMiddleware(model_name="claude-sonnet-5-5")
        assert "image" in get_input_modalities("claude-sonnet-5-5")  # parent sees images
        assert mw._resolve_target(_request(None))[1] == ["text"]

    def test_a_client_with_no_metadata_at_all_is_text_only(self):
        mw = MultimodalStripMiddleware(model_name="claude-sonnet-5-5")
        no_metadata = types.SimpleNamespace(model=types.SimpleNamespace())
        assert mw._resolve_target(no_metadata)[1] == ["text"]

    def test_no_model_name_at_all_is_text_only(self):
        """Fail closed: over-stripping costs a placeholder, under-stripping a 400."""
        mw = MultimodalStripMiddleware()
        assert mw._resolve_target(_request(None))[1] == ["text"]

    def test_a_custom_modalities_override_does_not_survive_an_unstamped_client(self):
        """The override describes the configured model; an unattributable client
        is not that model."""
        mw = MultimodalStripMiddleware(model_name="my-custom-vlm", custom_modalities=["text", "image"])
        assert mw._resolve_target(_request(None))[1] == ["text"]


class TestReceives:
    """What compaction counts toward its trigger: the blocks this strip
    would send a model as they are, nothing it turns into a placeholder."""

    PDF = {"type": "file", "base64": "JVBERi0=", "mime_type": "application/pdf", "pages": 20}
    IMAGE = {"type": "image", "base64": "iVBORw0KGgo=", "mime_type": "image/png"}

    def test_a_text_only_model_is_sent_neither(self):
        receives = MultimodalStripMiddleware().receives(_request("glm-5.3").model)
        assert not receives(self.PDF) and not receives(self.IMAGE)
        assert receives({"type": "text", "text": "x"})

    def test_a_pdf_model_is_sent_one_within_its_page_ceiling(self):
        receives = MultimodalStripMiddleware().receives(_request("glm-5.3-flash-cn").model)
        assert receives(self.PDF) and receives(self.IMAGE)
        assert not receives({**self.PDF, "pages": 142})  # over its 100 pages

    def test_an_override_applies_to_the_configured_model_only(self):
        mw = MultimodalStripMiddleware(model_name="glm-5.3", custom_modalities=["text", "image"])
        assert mw.receives(_request("glm-5.3").model)(self.IMAGE)
        assert not mw.receives(_request(None).model)(self.IMAGE)


class _ModelCallRequest:
    """Minimal stand-in for the model-call request: a stamped client, a history,
    and the ``override`` the middleware must go through to replace messages.

    DALTON-HOOK(attachment-native-cap): carries ``state`` for the byte-total
    tests' recorded removals.
    """

    def __init__(self, manifest_model, messages, system_message=None, state=None, tools=None):
        self.model = types.SimpleNamespace(metadata={"manifest_model": manifest_model})
        self.messages = messages
        self.system_message = system_message
        self.state = state
        # DALTON-HOOK(dense-image-reading): None means the tool list is absent.
        self.tools = tools

    def override(self, **kwargs):
        clone = _ModelCallRequest.__new__(_ModelCallRequest)
        clone.model = self.model
        clone.messages = kwargs.get("messages", self.messages)
        clone.system_message = kwargs.get("system_message", self.system_message)
        clone.state = kwargs.get("state", self.state)
        clone.tools = kwargs.get("tools", self.tools)
        return clone


class TestAwrapModelCall:
    """The seam itself: capability resolution and the strip are covered above,
    but nothing exercised the method that joins them and calls ``override``."""

    @staticmethod
    def _image_history():
        # A real image: a vision target now also has each image fitted to its
        # pixel limit, and bytes that do not decode are replaced.
        png = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(png, "PNG")
        url = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()
        return [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image_url", "image_url": {"url": url}},
            ]),
        ]

    @pytest.mark.asyncio
    async def test_a_vision_target_is_handed_the_request_untouched(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        request = _ModelCallRequest("claude-sonnet-5-5", self._image_history())
        response = await MultimodalStripMiddleware().awrap_model_call(request, handler)
        assert getattr(response, "model_response", response) == "ok"
        assert seen["request"] is request, "vision target must not be cloned or stripped"

    @pytest.mark.asyncio
    async def test_a_text_only_target_is_handed_stripped_messages(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        history = self._image_history()
        request = _ModelCallRequest("glm-5.3", history)
        await MultimodalStripMiddleware().awrap_model_call(request, handler)

        forwarded = seen["request"]
        assert forwarded is not request, "must forward an override, not the original"
        assert forwarded.messages[0].content[1]["type"] == "text"
        # Read-side only: the checkpoint's copy still holds the real block.
        assert history[0].content[1]["type"] == "image_url"

    @pytest.mark.asyncio
    async def test_a_text_only_target_with_nothing_to_strip_is_not_cloned(self):
        """No visual blocks means no override — the request passes through as-is."""
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        request = _ModelCallRequest("glm-5.3", [HumanMessage(content="plain text")])
        await MultimodalStripMiddleware().awrap_model_call(request, handler)
        assert seen["request"] is request


class TestManifestModelStampRoundTrip:
    """Producer and consumer of ``manifest_model`` live in different modules and
    agree only by string. Both sides are asserted against one real client so a
    rename on either cannot pass."""

    def test_the_key_the_producer_writes_is_the_key_the_middleware_reads(self):
        client = LLM("claude-sonnet-5-5", api_key="unused-offline").get_llm()
        assert client.metadata["manifest_model"] == "claude-sonnet-5-5"

        # Configured for a text-only model, handed a vision client: the stamp is
        # what must win, which only works if both sides name the same key.
        mw = MultimodalStripMiddleware(model_name="glm-5.3")
        _, modalities = mw._resolve_target(types.SimpleNamespace(model=client))
        assert "image" in modalities

    def test_the_stamp_is_the_manifest_key_not_the_provider_model_id(self):
        """``get_input_modalities`` looks up models.json keys; the API model id
        would silently resolve to text-only for every renamed model."""
        client = LLM("claude-sonnet-5-5", api_key="unused-offline").get_llm()
        stamped = client.metadata["manifest_model"]
        assert get_input_modalities(stamped) != ["text"]


class TestTheGuidanceRidesInThePlaceholder:
    """Decided on the call where the strip fired, so it lands on the model that
    actually cannot see the file rather than being frozen into the transcript
    at tool time under whatever model was configured then. It rides inside the
    placeholder, next to the block it explains, and the system prompt is left
    untouched so the cached prefix does not move on that call."""

    def _request(self):
        return _ModelCallRequest("glm-5.3", [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]),
        ], system_message=SystemMessage(content=[{"type": "text", "text": "prefix"}]))

    @pytest.mark.asyncio
    async def test_the_guidance_reaches_the_model_that_actually_cannot_see(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        await MultimodalStripMiddleware().awrap_model_call(self._request(), handler)

        placeholder = seen["request"].messages[0].content[1]["text"]
        assert placeholder.startswith("[Image attached in a prior turn, not visible to the current model.")
        assert PLACEHOLDER_GUIDANCE in placeholder
        # DALTON-HOOK(dense-image-reading): this request exposes no tool list,
        # so the note does not order a Python extract. The English placeholder
        # already says the block is not visible.
        assert "先使用实际可用的文本提取或 OCR（光学字符识别）工具" in placeholder
        assert "当前模型尚未看到这项内容" not in placeholder
        assert "先用 Python 提取" not in placeholder
        assert _system_text(seen["request"]) == "prefix"


class TestGuidanceFollowsToolCapability:
    """DALTON-HOOK(dense-image-reading): the note follows the block, vision, and tools.

    An image a text model cannot see is handed off even when the call has
    Read. A vision model with only Read is told to read the original, not to
    crop. Code may crop. A PDF the model cannot accept is handed off; only a
    PDF over the page ceiling is read by page. An unsaved image asks for a
    new upload.
    """

    @staticmethod
    async def _note(tools, *, model="glm-5.2", content=None):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        if content is None:
            content = [
                {"type": "text", "text": "Look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ]
        history = [HumanMessage(content=content)]
        await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest(model, history, tools=tools), handler
        )
        blocks = seen["request"].messages[0].content
        return " ".join(
            block["text"]
            for block in blocks
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )

    @pytest.mark.asyncio
    async def test_code_tools_may_extract_with_python(self):
        """Text model, image block, code tools: extract, and cropping may be named."""
        text = await self._note([{"name": "ExecuteCode"}, {"name": "Read"}])
        assert "先用 Python 提取" in text
        assert "裁剪" in text
        assert "尚未复核" in text
        assert "具备看图能力的代理" in text

    @pytest.mark.asyncio
    async def test_a_text_model_with_only_read_hands_an_image_off(self):
        """Text model, image block, only Read: hand off. Do not tell it to crop or view."""
        text = await self._note([{"name": "Read"}])
        assert "具备看图能力的代理" in text
        assert "当前模型不能查看图片" in text
        assert "裁剪" not in text
        assert "先用 Python 提取" not in text
        assert "Python" not in text
        assert "图片读取工具" not in text
        assert "直接读取原图" not in text

    @pytest.mark.asyncio
    async def test_a_vision_model_with_only_read_is_not_told_to_crop(self):
        """Vision model, only Read: read the original. The note must not require a crop."""
        raw = base64.b64encode(b"not an image").decode()
        text = await self._note(
            [{"name": "Read"}],
            model="claude-sonnet-5-5",
            content=[{
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{raw}"},
            }],
        )
        assert "not visible" in text
        assert "直接读取原图" in text
        assert "裁剪" not in text
        assert "先用 Python 提取" not in text
        assert "Python" not in text
        assert "不能查看图片" not in text

    @pytest.mark.asyncio
    async def test_an_unsupported_pdf_with_only_read_is_handed_off(self):
        """glm-5.2 cannot accept a PDF. Read must not be told to page through it."""
        text = await self._note(
            [{"name": "Read"}],
            content=[{
                "type": "file",
                "base64": "abc",
                "mime_type": "application/pdf",
                "filename": "doc.pdf",
            }],
        )
        assert "具备 PDF 读取能力的代理" in text
        assert "当前模型不支持 PDF" in text
        assert "按页" not in text
        assert "分页" not in text
        assert "裁剪" not in text
        assert "先用 Python 提取" not in text

    @pytest.mark.asyncio
    async def test_an_unsupported_pdf_with_code_extracts_then_hands_off(self):
        text = await self._note(
            [{"name": "ExecuteCode"}],
            content=[{
                "type": "file",
                "base64": "abc",
                "mime_type": "application/pdf",
                "filename": "doc.pdf",
            }],
        )
        assert "具备 PDF 读取能力的代理" in text
        assert "先用 Python 提取" in text
        assert "尚未复核" in text
        assert "按页" not in text
        assert "分页" not in text
        assert "裁剪" not in text

    @pytest.mark.asyncio
    async def test_an_unsaved_image_on_a_text_model_asks_for_a_new_upload(self):
        """A model switch strips the image. The label names no saved copy."""
        text = await self._note(
            [{"name": "ExecuteCode"}, {"name": "Read"}],
            content=[
                {"type": "text", "text": "[Attached image: chart.png]"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ],
        )
        assert "请用户重新上传" in text
        assert "先用 Python 提取" not in text
        assert "裁剪" not in text
        assert "文件仍在工作区" not in text

    @pytest.mark.asyncio
    async def test_neither_tool_asks_a_capable_agent(self):
        text = await self._note([{"name": "web_search"}])
        assert "请交由具备看图能力的代理读取" in text
        assert "Python" not in text
        assert "图片读取工具" not in text
        assert "裁剪" not in text

    def test_a_url_with_code_is_not_described_as_already_in_the_workspace(self):
        text = placeholder_guidance("https://example.test/a.png", "code")
        assert "https://example.test/a.png" in text
        assert "不在工作区" in text
        assert "文件仍在工作区" not in text
        assert "并用 Python 提取" in text
        assert "当前模型尚未看到这项内容" not in text

    def test_vision_read_only_guidance_does_not_require_a_crop(self):
        text = placeholder_guidance(
            "work/shot.png", "image", kind="image", model_sees_images=True
        )
        assert "直接读取原图" in text
        assert "裁剪" not in text

    def test_code_on_an_image_may_name_a_crop(self):
        text = placeholder_guidance(
            "work/shot.png", "code", kind="image", model_sees_images=False
        )
        assert "裁剪" in text
        assert "先用 Python 提取" in text
        assert "尚未复核" in text


def _batch(*after_ai):
    """A turn whose assistant message issued two parallel tool calls."""
    return [
        HumanMessage(content="look at the chart and list the files"),
        AIMessage(content="", tool_calls=[
            {"name": "Read", "args": {"file_path": "chart.png"}, "id": "toolu_A",
             "type": "tool_call"},
            {"name": "bash", "args": {"command": "ls"}, "id": "toolu_B",
             "type": "tool_call"},
        ]),
        *after_ai,
    ]


def _media():
    return HumanMessage(content=[
        {"type": "text", "text": "[Viewing image]"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
    ])


class TestToolResultsPrecedeInjectedMedia:
    """The read-side repair for histories written before the move onto the result.

    Injection used to return a Command carrying [ToolMessage, HumanMessage], so a
    visual Read that was not last in a parallel batch interleaved its media
    between two tool results. Anthropic requires a user turn's tool_result blocks
    to come before any other content; the raw order earns a 400, and those
    messages are checkpointed, so the 400 repeats on every replay of an existing
    thread. New turns cannot produce the shape.
    """

    @pytest.mark.asyncio
    async def test_media_between_two_results_is_moved_after_both(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        history = _batch(
            ToolMessage(content="Read image", tool_call_id="toolu_A"),
            _media(),
            ToolMessage(content="file1", tool_call_id="toolu_B"),
        )
        request = _ModelCallRequest("claude-sonnet-5-5", history)
        await MultimodalStripMiddleware().awrap_model_call(request, handler)

        kinds = [type(m).__name__ for m in seen["request"].messages]
        assert kinds == ["HumanMessage", "AIMessage", "ToolMessage", "ToolMessage",
                         "HumanMessage"]
        # Read-side only: the checkpoint's copy keeps the order it was written in.
        assert [type(m).__name__ for m in history][2:] == ["ToolMessage", "HumanMessage",
                                                            "ToolMessage"]

    def test_the_repair_produces_a_payload_anthropic_accepts(self):
        """The contract this exists for, asserted where it is actually enforced —
        block order inside the converted user turn, not message order."""
        from langchain_anthropic.chat_models import _format_messages

        broken = _batch(
            ToolMessage(content="Read image", tool_call_id="toolu_A"),
            _media(),
            ToolMessage(content="file1", tool_call_id="toolu_B"),
        )
        _, before = _format_messages(broken, model="claude-sonnet-4-6")
        assert [b["type"] for b in before[-1]["content"]] == [
            "tool_result", "text", "image", "tool_result"
        ], "precondition: the raw order interleaves a tool_result after content"

        _, after = _format_messages(order_tool_results_first(broken), model="claude-sonnet-4-6")
        kinds = [b["type"] for b in after[-1]["content"]]
        assert kinds.index("text") > max(
            i for i, k in enumerate(kinds) if k == "tool_result"
        ), "every tool_result must precede any other block"

    @pytest.mark.parametrize(
        "tail",
        [
            pytest.param(
                [ToolMessage(content="a", tool_call_id="toolu_A"),
                 ToolMessage(content="b", tool_call_id="toolu_B"), _media()],
                id="media-already-last",
            ),
            pytest.param(
                [ToolMessage(content="a", tool_call_id="toolu_A")],
                id="single-result",
            ),
            pytest.param([], id="no-results-yet"),
        ],
    )
    def test_an_already_valid_turn_is_returned_unchanged(self, tail):
        """Identity, not equality — an unnecessary copy would defeat the caller's
        `is not` check and clone every request in the process."""
        messages = _batch(*tail)
        assert order_tool_results_first(messages) is messages

    def test_a_turn_with_no_tool_calls_is_untouched(self):
        messages = [
            HumanMessage(content="hi"),
            AIMessage(content="hello"),
            HumanMessage(content="thanks"),
        ]
        assert order_tool_results_first(messages) is messages

    def test_relative_order_inside_each_group_is_preserved(self):
        """Two injected reads in one batch must stay in the order they ran."""
        first, second = _media(), _media()
        messages = _batch(
            ToolMessage(content="a", tool_call_id="toolu_A"),
            first,
            ToolMessage(content="b", tool_call_id="toolu_B"),
            second,
        )
        tail = order_tool_results_first(messages)[2:]
        assert [m.content for m in tail[:2]] == ["a", "b"]
        assert tail[2] is first and tail[3] is second

    def test_an_earlier_healthy_batch_is_left_alone(self):
        """Only the offending run is rewritten; earlier turns keep their shape."""
        good_media = _media()
        messages = [
            *_batch(ToolMessage(content="a", tool_call_id="toolu_A"), good_media),
            AIMessage(content="", tool_calls=[
                {"name": "Read", "args": {"file_path": "x.png"}, "id": "toolu_C",
                 "type": "tool_call"},
                {"name": "bash", "args": {"command": "ls"}, "id": "toolu_D",
                 "type": "tool_call"},
            ]),
            ToolMessage(content="c", tool_call_id="toolu_C"),
            _media(),
            ToolMessage(content="d", tool_call_id="toolu_D"),
        ]
        result = order_tool_results_first(messages)
        assert result[2].content == "a" and result[3] is good_media
        assert [type(m).__name__ for m in result[5:]] == [
            "ToolMessage", "ToolMessage", "HumanMessage"
        ]


def _pdf_block(pages):
    return HumanMessage(content=[
        {"type": "text", "text": "[Viewing PDF: filing.pdf]"},
        {"type": "file", "base64": "abc", "mime_type": "application/pdf",
         "filename": "filing.pdf", "pages": pages},
    ])


#: Default instance: the note it carries is the one ``_blocks_reaching`` produces.
_STRIP = MultimodalStripMiddleware()


async def _blocks_reaching(model, message):
    """The content blocks the middleware actually hands the target."""
    seen = {}

    async def handler(request):
        seen["request"] = request
        return "ok"

    await _STRIP.awrap_model_call(_ModelCallRequest(model, [message]), handler)
    return seen["request"].messages[0].content, seen["request"]


class TestPDFPageCeilingIsPerTarget:
    """The page ceiling belongs to the model that reads the block, not to the
    tool call that made it: Anthropic publishes 600 at a 1M context and 100
    below it, so one global cap is wrong for someone whichever value it takes."""

    @pytest.mark.asyncio
    async def test_a_long_pdf_survives_to_a_1m_context_route(self):
        blocks, _ = await _blocks_reaching("claude-sonnet-5-5", _pdf_block(300))
        assert [b["type"] for b in blocks] == ["text", "file"]

    @pytest.fixture
    def route_200k(self, monkeypatch):
        """No shipped Anthropic model sits below a 1M context any more. A model
        missing from the manifest would also be held to 100 pages, but it would
        have no PDF modality either, so the 80-page case below only passes when
        this entry is the one being read."""
        monkeypatch.setitem(
            LLM.get_model_config().llm_config,
            "_route_200k",
            {
                "model_id": "_route_200k",
                "provider": "anthropic",
                "context": 200_000,
                "input_modalities": ["text", "image", "pdf"],
            },
        )
        return "_route_200k"

    # DALTON-HOOK(dense-image-reading): over-page PDFs page; unsupported PDFs go to a capable agent
    @pytest.mark.asyncio
    async def test_an_over_page_pdf_with_read_is_read_by_page(self, route_200k):
        """The model accepts PDFs. This file is over the page ceiling, so page it."""
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest(route_200k, [_pdf_block(300)], tools=[{"name": "Read"}]),
            handler,
        )
        text = seen["request"].messages[0].content[1]["text"]
        assert "分页读取" in text
        assert "超过当前模型的页数上限" in text
        assert "具备 PDF 读取能力" not in text
        assert "先用 Python 提取" not in text

    @pytest.mark.asyncio
    async def test_the_same_pdf_is_stripped_for_a_200k_route(self, route_200k):
        blocks, request = await _blocks_reaching(route_200k, _pdf_block(300))
        assert [b["type"] for b in blocks] == ["text", "text"]
        assert "300 pages" in blocks[1]["text"]
        assert PLACEHOLDER_GUIDANCE in blocks[1]["text"]

    @pytest.mark.asyncio
    async def test_an_unsaved_upload_over_it_is_not_pointed_at_a_copy(self, route_200k):
        """A composer PDF inlined because nothing could save it: no workspace
        copy exists, so only what to tell the user follows."""
        upload = HumanMessage(content=[
            {"type": "text", "text": "[Attached PDF: filing.pdf]"},
            {"type": "file", "base64": "abc", "mime_type": "application/pdf",
             "filename": "filing.pdf", "pages": 300, "unsaved": True},
        ])
        blocks, _ = await _blocks_reaching(route_200k, upload)
        assert blocks[1]["text"] == (
            "[PDF filing.pdf (300 pages) is over the current model's 100-page limit "
            f"and was not sent. {_IF_NOT}]"
        )

    @pytest.mark.asyncio
    async def test_a_pdf_inside_the_200k_ceiling_still_reaches_it(self, route_200k):
        blocks, _ = await _blocks_reaching(route_200k, _pdf_block(80))
        assert [b["type"] for b in blocks] == ["text", "file"]

    @pytest.mark.asyncio
    async def test_a_provider_documenting_no_page_limit_keeps_the_block(self):
        blocks, _ = await _blocks_reaching("gpt-6.2-sol", _pdf_block(900))
        assert [b["type"] for b in blocks] == ["text", "file"]

    @pytest.mark.asyncio
    async def test_an_unstamped_block_is_left_alone(self, route_200k):
        """Blocks written before the stamp existed. Re-deriving the count would
        mean decoding every PDF in history per call; leaving them keeps the old
        behaviour rather than regressing threads that already work."""
        legacy = HumanMessage(content=[
            {"type": "text", "text": "[Viewing PDF: old.pdf]"},
            {"type": "file", "base64": "abc", "mime_type": "application/pdf",
             "filename": "old.pdf"},
        ])
        blocks, _ = await _blocks_reaching(route_200k, legacy)
        assert [b["type"] for b in blocks] == ["text", "file"]


class TestPageStampStaysLocal:
    def test_the_stamp_never_reaches_the_wire(self):
        """The count rides on the block so the read side can judge it. That is
        only safe because every provider converter drops keys it doesn't know —
        if one passed it through, it would be an unknown field in the payload."""
        from langchain_anthropic.chat_models import _format_messages

        _, payload = _format_messages([_pdf_block(300)], model="claude-sonnet-4-6")
        document = [b for b in payload[0]["content"] if b["type"] == "document"][0]
        assert "pages" not in document
        assert "pages" not in document["source"]

    def test_the_unsaved_mark_never_reaches_the_wire(self):
        from langchain_anthropic.chat_models import _format_messages

        message = _pdf_block(3)
        message.content[1]["unsaved"] = True
        _, payload = _format_messages([message], model="claude-sonnet-4-6")
        document = [b for b in payload[0]["content"] if b["type"] == "document"][0]
        assert "unsaved" not in document and "unsaved" not in document["source"]


class TestImageSideRule:
    """A thread keeps the side its images were first sent at: one whose first
    call already holds thinking was sent them by count, and fitting them to
    the fixed 2000px side would invalidate that thinking."""

    @staticmethod
    def _history(*, thinking: bool) -> list:
        png = io.BytesIO()
        Image.new("RGB", (2400, 1200), "white").save(png, "PNG")
        url = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()
        answer = [{"type": "thinking", "thinking": "a chart", "signature": "sig"}] if thinking else []
        return [
            HumanMessage(content=[
                {"type": "text", "text": "Look at this"},
                {"type": "image_url", "image_url": {"url": url}},
            ]),
            AIMessage(
                content=[*answer, {"type": "text", "text": "A chart."}],
                response_metadata={"model_name": "claude-sonnet-5-5"},
            ),
            HumanMessage(content="And now?"),
        ]

    @staticmethod
    async def _call(history: list, state: dict) -> tuple[int, object]:
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        request = _ModelCallRequest("claude-sonnet-5-5", history)
        request.state = state
        response = await MultimodalStripMiddleware().awrap_model_call(request, handler)
        image = next(
            block
            for block in seen["request"].messages[0].content
            if isinstance(block, dict) and block.get("type") != "text"
        )
        url = image.get("image_url", {}).get("url") or image["source"]["data"]
        data = base64.b64decode(url.split(",", 1)[-1])
        return Image.open(io.BytesIO(data)).width, response

    @pytest.mark.asyncio
    async def test_a_thread_from_before_the_fixed_side_keeps_its_images_by_count(self):
        width, response = await self._call(self._history(thinking=True), {})

        assert width == 2400
        assert response.command.update == {"image_side_rule": "count"}
        assert await self._call(self._history(thinking=True), {"image_side_rule": "count"}) == (
            2400,
            "ok",
        )

    @pytest.mark.asyncio
    async def test_a_thread_with_thinking_and_no_image_behind_it_takes_the_fixed_side(self):
        """Only an image sent ahead of thinking ties the thread to the count:
        one arriving after it fits to the fixed side from its first call, so a
        later image count never refits it."""
        history = self._history(thinking=True)
        history = [HumanMessage(content="Hi"), history[1], history[0]]

        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        request = _ModelCallRequest("claude-sonnet-5-5", history)
        request.state = {}
        response = await MultimodalStripMiddleware().awrap_model_call(request, handler)

        assert response.command.update == {"image_side_rule": "fixed"}

    @pytest.mark.asyncio
    async def test_a_new_thread_fits_its_images_to_the_fixed_side(self):
        width, response = await self._call(self._history(thinking=False), {})

        assert width == 2000
        assert response.command.update == {"image_side_rule": "fixed"}


def _noise_png(width: int, height: int) -> bytes:
    """A PNG random noise keeps near its raw size: many bytes for few pixels."""
    img = Image.new("RGB", (width, height))
    img.putdata(list(zip(os.urandom(width * height * 3)[0::3],
                         os.urandom(width * height * 3)[0::3],
                         os.urandom(width * height * 3)[0::3])))
    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def _image_data_url(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


class TestByteTotalRecordsTheRemoval:
    """The request's image byte total is the one fit outcome that moves between
    calls — what fits changes as images arrive. DALTON-HOOK(attachment-native-cap):
    left-out blocks are recorded per block in ``_left_out_image_blocks`` so
    fitting images in the same message are still sent, while every bound
    answer after a newly trimmed message goes into ``_unsent_thinking_ids``."""

    #: ~4.4 MB each, under the per-image ceiling and every pixel limit.
    PER_IMAGE = 1240 * 1240 * 3

    @staticmethod
    def _images(n: int, prefix: str, width: int = 1240, height: int = 1240) -> list:
        blocks = []
        for k in range(n):
            blocks.append({
                "type": "text",
                "text": f"[Attached image: {prefix}{k}.png (saved to work/uploads/{prefix}{k}.png)]",
            })
            blocks.append({
                "type": "image_url",
                "image_url": {"url": _image_data_url(_noise_png(width, height))},
            })
        return blocks

    @staticmethod
    def _bound_answer(answer_id: str) -> AIMessage:
        return AIMessage(
            content=[
                {"type": "thinking", "thinking": "reasoned", "signature": "sig"},
                {"type": "text", "text": "Here is what the images show."},
            ],
            id=answer_id,
            response_metadata={"reasoning_origin": "anthropic"},
        )

    @pytest.mark.asyncio
    async def test_round_one_under_the_total_sends_the_images_and_the_thinking(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
        ]
        response = await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", history), handler
        )

        # Everything fits: three image blocks go out as they are, and the
        # answer keeps its thinking. The only record is the thread's side rule.
        assert seen["request"].messages[0] is history[0]
        assert seen["request"].messages[1] is history[1]
        assert getattr(response, "model_response", response) == "ok"
        assert response.command.update == {"image_side_rule": "count"}

    @pytest.mark.asyncio
    async def test_ten_3mib_images_in_one_message_keeps_budget_images_and_subsequent_thinking(self):
        """DALTON-HOOK(attachment-native-cap): 10 ~3 MiB images in one message
        keep the newest 6 within the 20 MiB budget, replace only the oldest 4
        with Read-path notes, and keep a later bound answer's thinking intact
        when no further blocks are left out."""
        seen: list = []

        async def handler(request):
            seen.append(request)
            return "ok"

        m1 = HumanMessage(content=self._images(10, "img", width=1050, height=1000), id="m1")
        strip = MultimodalStripMiddleware()
        first = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [m1], state={}), handler
        )

        sent_m1 = seen[0].messages[0]
        kept_imgs = [b for b in sent_m1.content if b.get("type") == "image_url"]
        assert len(kept_imgs) == 6
        for k in range(6):
            assert kept_imgs[k] == m1.content[2 * (k + 4) + 1]
        for k in range(4):
            note = sent_m1.content[2 * k + 1]
            assert note["type"] == "text"
            assert f"img{k}.png" in note["text"]
            assert f"work/uploads/img{k}.png" in note["text"]
            assert "can be viewed with Read" in note["text"]

        state = dict(first.command.update)
        assert state["_left_out_image_blocks"] == {"m1:1", "m1:3", "m1:5", "m1:7"}
        assert "_removed_attachment_ids" not in state
        assert "_unsent_thinking_ids" not in state

        # Next turn: bound answer a1 was produced against sent_m1; a text-only
        # follow-up keeps m1 byte-identical and preserves a1's thinking.
        a1 = self._bound_answer("a1")
        m2 = HumanMessage(content=[{"type": "text", "text": "follow up"}], id="m2")
        second = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [m1, a1, m2], state=state), handler
        )
        assert seen[1].messages[0].content == sent_m1.content
        assert seen[1].messages[1] is a1
        assert second == "ok"

    @pytest.mark.asyncio
    async def test_the_second_rounds_overflow_records_the_removal_and_drops_the_thinking(self):
        seen = {}

        async def handler(request):
            seen["request"] = request
            return "ok"

        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
            HumanMessage(content=self._images(3, "fresh"), id="m2"),
        ]
        request = _ModelCallRequest("claude-sonnet-5-5", history, state={})
        response = await MultimodalStripMiddleware().awrap_model_call(request, handler)

        sent = seen["request"].messages
        # m2 (13.2 MB) + m1's newest image chart2.png (4.4 MB) fit within 20 MB;
        # only chart0.png and chart1.png in m1 become left-out notes with their
        # workspace paths, while chart2.png stays as an image_url.
        assert [b.get("type") for b in sent[0].content] == [
            "text", "text", "text", "text", "text", "image_url"
        ]
        assert "chart0.png" in sent[0].content[1]["text"]
        assert "work/uploads/chart0.png" in sent[0].content[1]["text"]
        assert "can be viewed with Read" in sent[0].content[1]["text"]
        assert "chart1.png" in sent[0].content[3]["text"]
        assert "work/uploads/chart1.png" in sent[0].content[3]["text"]
        assert sent[0].content[5] == history[0].content[5]
        # The answer after m1 went without its thinking: sending it behind the
        # changed prefix would have the API drop or refuse that thinking.
        assert sent[1].content == [{"type": "text", "text": "Here is what the images show."}]
        # The newest round rides untouched.
        assert sent[2] is history[2]

        update = response.command.update
        assert update["_left_out_image_blocks"] == {"m1:1", "m1:3"}
        assert "_removed_attachment_ids" not in update
        assert update["_unsent_thinking_ids"] == {"a1"}

    @pytest.mark.asyncio
    async def test_a_later_call_reads_the_same_bytes_and_records_nothing_new(self):
        """Once recorded, replaying ``_left_out_image_blocks`` and
        ``_unsent_thinking_ids`` renders identically and records nothing further."""
        seen: list = []

        async def handler(request):
            seen.append(request)
            return "ok"

        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
            HumanMessage(content=self._images(3, "fresh"), id="m2"),
        ]
        strip = MultimodalStripMiddleware()
        first = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", history, state={}), handler
        )
        replayed = without_thinking(history, {"a1"})
        state = {
            "_left_out_image_blocks": {"m1:1", "m1:3"},
            "_unsent_thinking_ids": {"a1"},
            "image_side_rule": "count",
        }
        response = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", replayed, state=state), handler
        )

        assert seen[1].messages[0].content == seen[0].messages[0].content
        assert seen[1].messages[1] is replayed[1]
        assert seen[1].messages[2] is replayed[2]
        assert response == "ok"
        assert first.command.update["_left_out_image_blocks"] == {"m1:1", "m1:3"}

    @pytest.mark.asyncio
    async def test_with_compaction_off_the_record_still_holds_the_second_round(self):
        """``compaction.enabled=false`` runs no offload view, so the strip
        replays ``_left_out_image_blocks`` and ``_unsent_thinking_ids`` itself.
        Across two calls off the raw checkpoint, the second call renders the
        first call's notes, kept images, and stripped thinking identically, and
        preserves thinking on answers written after the cut."""
        seen: list = []

        async def handler(request):
            seen.append(request)
            return "ok"

        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
            HumanMessage(content=self._images(3, "fresh"), id="m2"),
        ]
        strip = MultimodalStripMiddleware()
        first = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", history, state={}), handler
        )
        state = dict(first.command.update)
        assert state["_left_out_image_blocks"] == {"m1:1", "m1:3"}
        assert state["_unsent_thinking_ids"] == {"a1"}

        a2 = self._bound_answer("a2")
        m3 = HumanMessage(content=[{"type": "text", "text": "next"}], id="m3")
        second = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [*history, a2, m3], state=state), handler
        )

        round_one, round_two = seen[0].messages, seen[1].messages
        assert round_two[0].content == round_one[0].content
        assert round_two[1].content == [{"type": "text", "text": "Here is what the images show."}]
        assert round_two[1].content == round_one[1].content
        assert round_two[2] is history[2]
        assert round_two[3] is a2
        assert second == "ok"

    @pytest.mark.asyncio
    async def test_same_step_writes_from_compaction_and_the_strip_union_without_refusal(self):
        """DALTON-HOOK(attachment-native-cap): compaction's ``Fitted.update``
        and the strip's image byte total can both write in the same model call;
        ``_removed_attachment_ids``, ``_left_out_image_blocks``, and
        ``_unsent_thinking_ids`` all use ``_union`` instead of raising
        ``InvalidUpdateError``."""
        from typing import get_type_hints

        from langchain.agents.middleware.types import ModelResponse
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Command

        from ptc_agent.agent.middleware.compaction.fitting import Fitted
        from ptc_agent.agent.middleware.compaction.types import CompactionState
        from ptc_agent.agent.middleware.file_operations.multimodal_strip import ImageSideState
        from ptc_agent.agent.middleware.thinking_binding import UnsentThinkingState, _union

        for schema in (CompactionState, ImageSideState):
            for field in ("_removed_attachment_ids", "_left_out_image_blocks"):
                hint = get_type_hints(schema, include_extras=True)[field]
                callables = [m for m in getattr(hint, "__metadata__", ()) if callable(m)]
                assert callables[-1] is _union
        thinking_hint = get_type_hints(UnsentThinkingState, include_extras=True)[
            "_unsent_thinking_ids"
        ]
        assert [m for m in getattr(thinking_hint, "__metadata__", ()) if callable(m)][-1] is _union

        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
            HumanMessage(content=self._images(3, "fresh"), id="m2"),
        ]

        async def handler(_request):
            return ModelResponse(result=[AIMessage("ok", id="a2")])

        strip_resp = await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", history, state={"_removed_attachment_ids": {"held"}}),
            handler,
        )
        fitted = Fitted(response=strip_resp.model_response, removed={"fit-pdf"}, unsent=set(), spared=0, sent_bound_thinking=False)
        fit_cmd = Command(update=fitted.update({"_removed_attachment_ids": {"held"}}))

        graph = StateGraph(CompactionState)
        graph.add_node("model", lambda _state: [strip_resp.command, fit_cmd])
        graph.add_edge(START, "model")
        graph.add_edge("model", END)
        app = graph.compile()

        out = await app.ainvoke({"messages": [], "_removed_attachment_ids": {"held"}})
        assert out["_removed_attachment_ids"] == {"held", "fit-pdf"}
        assert out["_left_out_image_blocks"] == {"m1:1", "m1:3"}
        assert out["_unsent_thinking_ids"] == {"a1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("strip_first", [True, False])
    async def test_compaction_cleanup_shrinks_the_set_under_the_union_reducer(self, strip_first):
        """DALTON-HOOK(attachment-native-cap): when ``Compaction.update`` (with
        or without ``Fitted.update``) or ``window.trim`` shrinks
        ``_removed_attachment_ids`` and ``_left_out_image_blocks`` to the kept
        messages, the union reducer drops the retired ids as upstream requires,
        while still unioning any same-step addition in either command order."""
        from langchain.agents.middleware.types import ModelResponse
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Command

        from ptc_agent.agent.middleware.compaction.compact import Compaction
        from ptc_agent.agent.middleware.compaction.fitting import Fitted
        from ptc_agent.agent.middleware.compaction.summarize import Summary
        from ptc_agent.agent.middleware.compaction.types import CompactionState
        from ptc_agent.agent.middleware.compaction.utils import build_summary_message

        summarized = [
            HumanMessage("old turn", id="old-removed"),
            AIMessage("old reply", id="old-a"),
        ]
        kept = [
            HumanMessage("kept pdf", id="kept-old"),
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            self._bound_answer("a1"),
            HumanMessage(content=self._images(3, "fresh"), id="m2"),
        ]
        summary_msg = build_summary_message("condensed", None)
        compaction = Compaction(
            event={"summary_message": summary_msg, "cutoff_index": 2, "anchor_message_id": "kept-old"},
            summary=Summary("condensed", "model", summarized),
            original_count=len(summarized) + len(kept),
            preserved=kept,
        )
        prior_state = {
            "_removed_attachment_ids": {"old-removed", "kept-old"},
            "_left_out_image_blocks": {"old-removed:1", "kept-old:1"},
        }

        # Alone, Compaction.update drops the summarized ids through the graph reducer.
        compact_only = compaction.update(prior_state)
        assert compact_only["_removed_attachment_ids"] == {"kept-old"}
        assert compact_only["_left_out_image_blocks"] == {"kept-old:1"}
        solo_graph = StateGraph(CompactionState)
        solo_graph.add_node("compact", lambda _s: Command(update=compact_only))
        solo_graph.add_edge(START, "compact")
        solo_graph.add_edge("compact", END)
        solo_out = await solo_graph.compile().ainvoke({"messages": [], **prior_state})
        assert solo_out["_removed_attachment_ids"] == {"kept-old"}
        assert solo_out["_left_out_image_blocks"] == {"kept-old:1"}

        # In the same step as the strip (and with Fitted.update also adding an id),
        # the summarized ids stay dropped while kept + fit + strip ids union.
        async def handler(_request):
            return ModelResponse(result=[AIMessage("ok", id="a2")])

        strip_resp = await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", kept[1:], state=prior_state),
            handler,
        )
        fitted = Fitted(
            response=strip_resp.model_response,
            removed={"fit-new"},
            unsent=set(),
            spared=0,
            # Upstream #653/#655 added the field; the union-reducer contract
            # under test does not depend on it.
            sent_bound_thinking=False,
        )
        compact_cmd = Command(update={**compact_only, **fitted.update(compact_only)})
        cmds = [strip_resp.command, compact_cmd] if strip_first else [compact_cmd, strip_resp.command]

        graph = StateGraph(CompactionState)
        graph.add_node("model", lambda _state: cmds)
        graph.add_edge(START, "model")
        graph.add_edge("model", END)
        out = await graph.compile().ainvoke({"messages": [], **prior_state})
        assert out["_removed_attachment_ids"] == {"kept-old", "fit-new"}
        assert out["_left_out_image_blocks"] == {"kept-old:1", "m1:1", "m1:3"}
        assert "old-removed" not in out["_removed_attachment_ids"]
        assert "old-removed:1" not in out["_left_out_image_blocks"]

    @pytest.mark.asyncio
    async def test_thinking_only_message_removed_by_without_thinking_keeps_unreadable_placeholder_aligned(self):
        """DALTON-HOOK(attachment-native-cap): when ``without_thinking`` removes
        a thinking-only AIMessage after a newly trimmed message, ``unreadable``
        positions are remapped to the surviving messages so the unreadable image
        gets its placeholder on this very call, not one turn later."""
        seen: list = []

        async def handler(request):
            seen.append(request)
            return "ok"

        bad_block = {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + base64.b64encode(b"not-a-png").decode("ascii")},
        }
        thinking_only = AIMessage(
            content=[{"type": "thinking", "thinking": "reasoned", "signature": "sig"}],
            id="a-only",
            response_metadata={"reasoning_origin": "anthropic"},
        )
        history = [
            HumanMessage(content=self._images(3, "chart"), id="m1"),
            thinking_only,
            HumanMessage(content=[*self._images(3, "fresh"), bad_block], id="m2"),
        ]
        response = await MultimodalStripMiddleware().awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", history, state={}), handler
        )

        sent = seen[0].messages
        assert len(sent) == 2
        assert sent[0].id == "m1"
        assert sent[1].id == "m2"
        # The unreadable image in m2 (moved from index 2 to 1) is replaced immediately.
        assert not any(b.get("type") == "image_url" and "not-a-png" in str(b) for b in sent[1].content)
        assert sent[1].content[-1]["type"] == "text"
        assert "not visible to the current model" in sent[1].content[-1]["text"]
        assert response.command.update["_unsent_thinking_ids"] == {"a-only"}

    @pytest.mark.asyncio
    async def test_count_side_rule_excludes_left_out_images_on_refit_replay_and_new_small_image(self):
        """DALTON-HOOK(attachment-native-cap): left-out blocks are excluded on
        the second pass of the initial call so the first omitting request is
        byte-identical to a subsequent call with no new images, and appending a
        new small image keeps historic wide images unscaled when surviving
        images stay within the 20-image threshold."""
        seen: list = []

        async def handler(request):
            seen.append(request)
            return "ok"

        small_buf = io.BytesIO()
        Image.new("RGB", (20, 20), color=(1, 2, 3)).save(small_buf, "PNG")
        small_url = _image_data_url(small_buf.getvalue())

        wide_buf = io.BytesIO()
        Image.new("RGB", (2500, 100), color=(4, 5, 6)).save(wide_buf, "PNG")
        wide_block = {"type": "image_url", "image_url": {"url": _image_data_url(wide_buf.getvalue())}}

        # 6 ~4.4 MB images (> 20 MB total -> oldest 2 left out: m1:1, m1:3)
        # + 1 wide (2500px) + 14 small = 21 total initially, 19 surviving after omission.
        m1 = HumanMessage(content=self._images(6, "old"), id="m1")
        m2 = HumanMessage(
            content=[wide_block, *({"type": "image_url", "image_url": {"url": small_url}} for _ in range(14))],
            id="m2",
        )
        strip = MultimodalStripMiddleware()
        first = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [m1, m2], state={"image_side_rule": "count"}),
            handler,
        )
        state = {"image_side_rule": "count", **dict(first.command.update)}
        assert state["_left_out_image_blocks"] == {"m1:1", "m1:3"}
        assert seen[0].messages[1].content[0] == wide_block

        # Call 2 with NO new images: every image block is byte-identical to Call 1.
        a1 = self._bound_answer("a1")
        m3_text = HumanMessage(content=[{"type": "text", "text": "follow up"}], id="m3")
        await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [m1, m2, a1, m3_text], state=state),
            handler,
        )
        assert seen[1].messages[0].content == seen[0].messages[0].content
        assert seen[1].messages[1].content == seen[0].messages[1].content
        assert seen[1].messages[2] is a1

        # Call 3 (codex scenario): appending 1 small image makes 20 surviving
        # (22 total incl. 2 left-out, <= 20 surviving) -> wide image stays 2500px and a1 keeps thinking.
        m4_img = HumanMessage(content=[{"type": "image_url", "image_url": {"url": small_url}}], id="m4")
        third = await strip.awrap_model_call(
            _ModelCallRequest("claude-sonnet-5-5", [m1, m2, a1, m3_text, m4_img], state=state),
            handler,
        )
        assert seen[2].messages[1].content[0] == wide_block
        assert seen[2].messages[2] is a1
        assert third == "ok"
