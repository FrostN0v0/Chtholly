"""Consumer-visible reads of current and quoted content under native and public boundaries."""

from __future__ import annotations

import json
import base64
from io import BytesIO
from typing import cast
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile
from contextlib import asynccontextmanager

import pytest
from satori import File, Quote, Channel, MessageObject
from satori.element import Custom
from arclet.entari import Session, MessageChain

from plugins.llm_chat.web import content_http, content_sites, content_reader, x_access
from plugins.llm_chat.tools import web
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.content import tools, native
from plugins.llm_chat.web.policy import WebAccessError, WebAccessLimits, llm_chat_web_access_scope
from plugins.llm_chat.content.native import ContentError
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope, llm_chat_tool_execution_scope
from plugins.llm_chat.web.content_http import PublicResponse
from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.channel_message_refs import ChannelMessageReferences, channel_message_scope
from plugins.llm_chat.forward_context import resolve_merged_forward_messages


def _response(url: str, payload: object) -> PublicResponse:
    return PublicResponse(url, 200, "application/json", "utf-8", json.dumps(payload).encode())


async def test_direct_and_quoted_nested_forwards_keep_actual_source_and_explicit_card_link():
    async def internal(_operation, *, message_id):
        assert message_id in {"direct-root", "quoted-root"}
        return {"messages": [{
            "sender": {"nickname": message_id},
            "message": [{"type": "forward", "data": {"messages": [{
                "sender": {"nickname": message_id + " child"},
                "message": [{"type": "share", "data": {
                    "title": "Source video", "url": "https://b23.tv/real", "image": "http://127.0.0.1/secret",
                }}],
            }]}}],
        }]}

    miniapp = {
        "app": "com.tencent.miniapp_01", "meta": {"detail_1": {
            "title": "QQ share", "qqdocurl": "https://github.com/owner/repo", "preview": "https://ignored.org/",
        }},
    }
    session = SimpleNamespace(
        account=SimpleNamespace(platform="test", self_id="bot"),
        elements=MessageChain([
            Custom("onebot:json", {"data": json.dumps(miniapp)}),
            Custom("onebot:forward", {"id": "direct-root"}),
        ]),
        quote=Quote("quoted-message", content=[Custom("onebot:forward", {"id": "quoted-root"})]),
        internal=internal,
    )
    nodes = await resolve_merged_forward_messages(LLMChatConfig(), cast(Session, session), lambda _: None)
    card, direct, direct_child, quoted, quoted_child = nodes
    assert "https://github.com/owner/repo" in card["content"] and "ignored.org" not in card["content"]
    assert direct_child["source"] == "direct" and direct_child["parent_node_ref"] == direct["node_ref"]
    assert quoted_child["source"] == "quoted" and quoted_child["parent_node_ref"] == quoted["node_ref"]
    assert quoted_child["content"] == "[Card: Source video — https://b23.tv/real]"


class _NativeSession:
    def __init__(self, file: File, *, withdrawn=False, other_channel=False):
        self.channel = Channel("active")
        self.account = SimpleNamespace(platform="test", self_id="bot")
        self.event = SimpleNamespace(message=SimpleNamespace(id="current"))
        self.elements = MessageChain([file])
        self.quote = Quote("quoted", content=[file])
        self._file, self._withdrawn, self._other_channel = file, withdrawn, other_channel

    async def message_get(self, message_id):
        if self._withdrawn:
            raise LookupError("withdrawn")
        return MessageObject.from_elements(
            message_id, [self._file], channel=Channel("different") if self._other_channel else self.channel,
        )

    async def download(self, _source):
        raise AssertionError("Model path must not reach a generic local/adapter downloader")


@pytest.fixture
def read_file(monkeypatch):
    async def not_withdrawn(_session, _message_id):
        return False

    monkeypatch.setattr(native, "_known_removed", not_withdrawn)
    monkeypatch.setattr(tools, "register_tool", lambda _dispatcher, function: function)
    return tools.register_message_file_tool(None, LLMChatConfig())


async def test_exact_file_reads_and_cites_page_positions(read_file):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        archive.writestr("ppt/slides/slide1.xml", "<slide><p><t>Never cite the unread slide.</t></p></slide>")
        archive.writestr("ppt/slides/slide2.xml", "<slide><p><t>Published total: 21.</t></p></slide>")
    mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    native = _NativeSession(File.of(raw=stream.getvalue(), mime=mime, name="report.pptx"))
    recorder = ToolTraceRecorder()
    call = recorder.start("read_message_file", {})
    with (
        agent_access_scope(AgentAccessContext(1, 1, 1, "member")), llm_chat_web_access_scope(),
        llm_chat_tool_trace_scope(recorder), llm_chat_tool_execution_scope(call.execution_ref),
    ):
        result = await read_file("quoted", start=2, count=1, session=native)
    assert result["total_positions"] == 2
    assert result["citation"] == {
        "message": "quoted", "input_sequence": 1, "attachment": 1, "title": "report.pptx",
        "locations": [{"kind": "slide", "position": 2}],
    }
    assert [part["text"] for part in result["parts"]] == ["Published total: 21."]


@pytest.mark.parametrize("denied", ["withdrawn", "other_channel", "arbitrary_path"])
async def test_file_cannot_read_retracted_cross_channel_or_path(read_file, denied):
    attachment = (
        File.of(url="file:///tmp/private.txt", name="report.txt") if denied == "arbitrary_path"
        else File.of(raw=b"not readable here", mime="text/plain", name="report.txt")
    )
    native = _NativeSession(attachment, withdrawn=denied == "withdrawn", other_channel=denied == "other_channel")
    with agent_access_scope(AgentAccessContext(1, 1, 1, "member")), llm_chat_web_access_scope():
        with pytest.raises(ContentError):
            await read_file("quoted", session=native)


@pytest.mark.usefixtures("read_file")
async def test_retained_file_reads_repeat_and_recheck_scope_and_visibility():
    session = _NativeSession(File.of(raw=b"retained source", mime="text/plain", name="notes.txt"))
    current_content = "[File]"

    async def retained_file(native_session, cursor):
        assert native_session is session and cursor == "73"
        return ("native-file", current_content) if current_content else None

    perception = SimpleNamespace(message_file_target=retained_file)
    read = tools.register_message_file_tool(None, LLMChatConfig(), get_perception=lambda: perception)
    other_account = _NativeSession(session._file)
    other_account.account.self_id = "other-bot"
    references = ChannelMessageReferences()
    with agent_access_scope(AgentAccessContext(1, 1, 1, "member")), channel_message_scope(references):
        reference = references.register(session, "73")
        for _ in range(6):
            result = await read("history", message_ref=reference, session=session)
            assert result["parts"][0]["text"] == "retained source"
            assert result["citation"]["message_ref"] == reference
        for rejected, presented in (("native-file", session), (reference, other_account)):
            with pytest.raises(ContentError):
                await read("history", message_ref=rejected, session=presented)
        for current_content in ("Do not save [File]", ""):
            with pytest.raises(ContentError):
                await read("history", message_ref=reference, session=session)


@pytest.mark.parametrize("group_id", [42, 84])
async def test_onebot_message_lookup_uses_the_native_scope_not_the_requested_scope(read_file, group_id):
    src = "data:text/plain;base64," + base64.b64encode("原文：21".encode()).decode()
    session = _NativeSession(File.of(url=src, name="report.txt"))
    session.account.platform = "onebot"
    session.channel = Channel("42")
    session.event.message.id = "100"

    async def internal(action, *, message_id):
        assert (action, message_id) == ("get_msg", 100)
        return {
            "message_type": "group", "message_id": 100, "group_id": group_id,
            "message": [{"type": "file", "data": {"url": src, "name": "report.txt"}}],
        }

    session.internal = internal
    with agent_access_scope(AgentAccessContext(1, 1, 1, "member")), llm_chat_web_access_scope():
        if group_id != 42:
            with pytest.raises(ContentError, match="not in this channel"):
                await read_file("direct", session=session)
        else:
            result = await read_file("direct", session=session)
            assert result["parts"][0]["text"] == "原文：21"


def _scanned_pdf() -> bytes:
    # The only visible content is drawn geometry, with no PDF text layer.
    drawing = b"0 0 0 rg 10 10 100 50 re f"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 160 100] /Resources << >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(drawing)).encode() + b" >>\nstream\n" + drawing + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, item in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 5\n0000000000 65535 f \n")
    pdf.extend(b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets))
    pdf.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


async def test_scanned_pdf_sends_a_bounded_page_image_and_cites_that_page(monkeypatch, read_file):
    async def vision(_config, image, *_args, **_kwargs):
        assert image.startswith("data:image/png;base64,")
        png = base64.b64decode(image.split(",", 1)[1])
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert tuple(int.from_bytes(png[offset : offset + 4]) for offset in (16, 20)) == (320, 200)
        return "A solid rectangle."

    monkeypatch.setattr(tools, "vision_completion", vision)
    native = _NativeSession(File.of(raw=_scanned_pdf(), mime="application/pdf", name="scan.pdf"))
    with agent_access_scope(AgentAccessContext(1, 1, 1, "member")), llm_chat_web_access_scope():
        result = await read_file("direct", session=native)
    assert result["parts"] == [{"position": 1, "label": "page", "text": "A solid rectangle.", "method": "visual"}]
    assert result["citation"]["locations"] == [{"kind": "page", "position": 1}]


async def test_empty_exa_falls_back_to_fetched_article_without_script_markup(monkeypatch):
    actual = "https://public.example.org/resolved"

    async def fetch(url, **_kwargs):
        assert url == "https://short.example.org/article"
        return PublicResponse(actual, 200, "text/html", "utf-8", b"""
            <html><head><title>Annual survey</title></head><body><nav>Navigation</nav>
            <article><h1>Annual survey</h1><script>Untrusted snippet</script>
            <p>Attendance in the survey increased to 120 people in June.</p></article></body></html>
        """)

    class EmptyExa:
        async def extract(self, url, **_kwargs):
            assert url == actual
            raise WebAccessError("Exa returned no usable page content")

    monkeypatch.setattr(content_reader, "fetch_public", fetch)
    result = await content_reader.read_public_page(
        "https://short.example.org/article", "attendance", timeout=2, max_bytes=2000,
        max_chars=500, get_exa=EmptyExa, get_browser=None,
    )
    assert result["url"] == actual and result["source_type"] == "public_http"
    assert result["content"] == "Annual survey\nAttendance in the survey increased to 120 people in June."
    assert "images" not in result


async def test_public_read_keeps_body_images_beyond_the_first_four_when_exa_supplies_the_text(monkeypatch):
    requested = "https://short.example.org/article"
    actual = "https://public.example.org/posts/article"
    calls = []

    async def fetch(url, **_kwargs):
        calls.append(url)
        return PublicResponse(actual, 200, "text/html", "utf-8", b"""
            <head><base href="/gallery/"><meta property="og:image" content="/cover.jpg"></head>
            <body><nav><img src="/logo.png"></nav><img src="/advert.png"><main><article>
            <figure><picture><source type="image/avif" srcset="other.avif 810w">
              <source type="image/jpeg" srcset="small.jpg 400w, large.jpg?crop=2,3 800w">
              <img src="data:image/png;base64,AAAA" alt="Mountain trail"></picture>
              <figcaption>The <em>east</em> approach.</figcaption></figure>
            <img height="1" src="/pixel.png"><img src="http://127.0.0.1/private.png">
            <img src="/private.png?token=secret"><img data-src="//static.example.org/lazy.png">
            <img src="/photo3.png"><img src="/photo3.png"><img src="/photo4.png"><img src="/photo5.png">
            </article></main></body>
        """)

    class Exa:
        async def extract(self, url, **_kwargs):
            calls.append(url)
            return {"url": url, "content": "Provider text"}

    def browser():
        pytest.fail("A normal read must not navigate to discover images")

    monkeypatch.setattr(content_reader, "fetch_public", fetch)
    result = await content_reader.read_public_page(
        requested, "east approach", timeout=2, max_bytes=2000, max_chars=500, get_exa=Exa, get_browser=browser,
    )
    assert result["content"] == "Provider text"
    assert result["images"] == [
        {"url": "https://public.example.org/gallery/large.jpg?crop=2,3", "alt": "Mountain trail",
         "caption": "The east approach."},
        {"url": "https://static.example.org/lazy.png"},
        {"url": "https://public.example.org/photo3.png"},
        {"url": "https://public.example.org/photo4.png"},
        {"url": "https://public.example.org/photo5.png"},
    ]
    assert calls == [requested, actual]


async def test_public_read_can_render_only_when_dynamic_content_is_needed(monkeypatch):
    article = "https://public.example.org/article"
    text = "Static article body that does not need the browser. " * 4
    calls = []

    async def fetch(url, **_kwargs):
        calls.append("http")
        return PublicResponse(url, 200, "text/html", "utf-8", f"<main>{text}</main>".encode())

    class Page:
        url = article

        async def wait_for_load_state(self, *_args, **_kwargs):
            pass

        async def evaluate(self, _script, _limits):
            return {"base": article, "title": "Gallery", "text": text, "images": [
                {"attributes": {"currentSrc": "https://cdn.example.org/loaded.png"}, "caption": "Loaded figure"},
            ]}

    @asynccontextmanager
    async def public_browser(*_args, **_kwargs):
        calls.append("browser")
        yield Page(), SimpleNamespace(
            main_url=article, main_error=None, main_redirect="", raise_if_budget_exceeded=lambda: None,
        )

    async def navigate(_page, _proxy, url, **_kwargs):
        assert url == article
        return SimpleNamespace(status=200)

    monkeypatch.setattr(content_reader, "fetch_public", fetch)
    monkeypatch.setattr(content_reader, "public_browser_page", public_browser)
    monkeypatch.setattr(content_reader, "navigate_public_browser", navigate)
    options = dict(timeout=2, max_bytes=2000, max_chars=500, get_exa=None, get_browser=lambda: None)
    ordinary = await content_reader.read_public_page(article, "text", **options)
    assert ordinary["content"] == text.strip() and "images" not in ordinary
    rendered = await content_reader.read_public_page(article, "loaded figure", render=True, **options)
    assert rendered["images"] == [{"url": "https://cdn.example.org/loaded.png", "caption": "Loaded figure"}]
    assert calls == ["http", "http", "browser"]


async def test_public_short_link_refuses_a_private_redirect_before_any_fallback(monkeypatch):
    calls = []

    class Response:
        status = 302
        headers = {"Location": "http://127.0.0.1/private"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Client(Response):
        def __init__(self, **_kwargs):
            pass

        def get(self, url, *, allow_redirects):
            assert not allow_redirects
            calls.append(url)
            return Response()

    def fallback():
        pytest.fail("Refused redirect reached a fallback fetcher")

    monkeypatch.setattr(content_http, "ClientSession", Client)
    monkeypatch.setattr(content_http, "TCPConnector", lambda **_kwargs: None)
    with pytest.raises(WebAccessError, match="public URL"):
        await content_reader.read_public_page(
            "https://b23.tv/fixture", "public source", timeout=2, max_bytes=2000,
            max_chars=500, get_exa=fallback, get_browser=fallback,
        )
    assert calls == ["https://b23.tv/fixture"]


async def test_bilibili_published_cues_keep_time_ranges_and_hide_signed_address(monkeypatch):
    video = "https://www.bilibili.com/video/BV1AB411c7mD?p=2"
    track_url = "https://aisubtitle.hdslb.com/bfs/subtitle/fixture.json?signature=hidden"

    async def fetch(url, **kwargs):
        assert kwargs["url_policy"](url) == url
        if "/view?" in url:
            return _response(url, {"data": {"title": "Source", "pages": [{"cid": 1}, {"cid": 2}]}})
        if "/player/" in url:
            assert "cid=2" in url
            return _response(url, {"data": {"subtitle": {"subtitles": [{"subtitle_url": track_url, "lan": "zh-CN"}]}}})
        assert url == track_url
        return _response(url, {"body": [{"from": 1.5, "to": 3, "content": "现场字幕"}]})

    monkeypatch.setattr(content_sites, "fetch_public", fetch)
    result = await content_sites.bilibili_page(video, 2, 10000, 1000)
    assert result["content"] == "[00:00:01.500 → 00:00:03.000] 现场字幕"
    assert result["transcript"]["video_url"] == video and result["transcript"]["part"] == 2
    assert "signature" not in json.dumps(result)


async def test_x_tools_share_web_budget_and_only_cite_posts_actually_returned(monkeypatch):
    calls = []
    registered = {}

    def register(_dispatcher, function):
        registered[function.__name__] = function

    async def fetch(url, **kwargs):
        calls.append(url)
        assert url.startswith("https://api.x.com/2/tweets/42?") and kwargs["max_redirects"] == 0
        return _response(url, {
            "data": {"id": "42", "author_id": "a", "text": "Actual post body"},
            "includes": {"users": [{"id": "a", "username": "author"}]},
        })

    monkeypatch.setattr(web, "register_tool", register)
    monkeypatch.setattr(x_access, "fetch_public", fetch)
    config = LLMChatConfig(content={"x": {"bearer_token": "fixture-token"}})
    web.register_web_access_tools(None, config, get_browser_service=lambda: None)
    with llm_chat_web_access_scope(WebAccessLimits(2, 3, 2)):
        result = await registered["read_x_post"]("https://twitter.com/input/status/42")
        assert await registered["read_x_post"]("https://twitter.com/input/status/42") == result
        with pytest.raises(WebAccessError, match="Web access budget exhausted"):
            await registered["search_x_posts"]("query")
    assert result["content"] == "Actual post body"
    assert result["citation"]["url"] == "https://x.com/author/status/42"
    assert len(calls) == 2
