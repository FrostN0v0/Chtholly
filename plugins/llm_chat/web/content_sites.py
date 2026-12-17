"""Public site adapters. Caption timestamps describe the published track, not an inferred transcript."""

from __future__ import annotations

import re
import math
import json
import base64
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from collections.abc import Iterable

from .policy import URL_MAX_CHARS, WebAccessError, normalize_public_url
from .content_http import PublicResponse, fetch_public

_GITHUB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_BILI_VIDEO = re.compile(r"/(?:video)/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,19})(?:/|$)", re.IGNORECASE)
_YOUTUBE_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
_PLAYER = re.compile(r"(?:\bytInitialPlayerResponse\s*=\s*|\bwindow\[\"ytInitialPlayerResponse\"\]\s*=\s*)")
_MAX_CUES = 350


def _json_policy(url: str, host: str) -> str:
    normalized = normalize_public_url(url)
    parsed = urlsplit(normalized)
    if parsed.scheme != "https" or parsed.hostname != host or parsed.port not in (None, 443):
        raise WebAccessError("The public site API redirected outside its service")
    return normalized


async def _api(url: str, host: str, timeout: float, max_bytes: int, **headers: str) -> dict[str, Any]:
    response = await fetch_public(
        url, timeout=timeout, max_bytes=max_bytes, url_policy=lambda candidate: _json_policy(candidate, host),
        headers={"Accept": "application/json", **headers},
    )
    if not 200 <= response.status < 300:
        raise WebAccessError("The site API did not return the requested public resource")
    return response.json_object()


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


async def github_page(url: str, timeout: float, max_bytes: int, max_chars: int) -> dict[str, Any] | None:
    parsed = urlsplit(url)
    if parsed.hostname not in {"github.com", "www.github.com"} or parsed.port not in (None, 443):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or not all(_GITHUB_NAME.fullmatch(part) for part in parts[:2]):
        return None
    root = f"https://api.github.com/repos/{parts[0]}/{parts[1]}"
    endpoint = ""
    if len(parts) == 2:
        endpoint = root + "/readme"
    elif (
        len(parts) == 4 and parts[2] in {"issues", "pull"} and parts[3].isascii()
        and parts[3].isdecimal() and len(parts[3]) <= 12
    ):
        endpoint = root + ("/pulls/" if parts[2] == "pull" else "/issues/") + parts[3]
    if not endpoint:
        return None
    data = await _api(endpoint, "api.github.com", timeout, max_bytes)
    if len(parts) == 2:
        if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            return None
        try:
            body = base64.b64decode("".join(data["content"].split()), validate=True).decode("utf-8-sig")
        except (ValueError, UnicodeError):
            return None
        title = _text(data.get("name")) or f"{parts[0]}/{parts[1]} README"
    else:
        body = _text(data.get("body"))
        title = _text(data.get("title"))
    if not body.strip():
        return None
    return {"url": url, "title": title[:240], "content": body.strip()[:max_chars], "source_type": "github_api"}


def _caption_url(url: str, site: str) -> str:
    # Only server-published track URLs are passed here. Signed parameters are never
    # returned to the model, accepted from a tool argument, or followed off-provider.
    if len(url) > URL_MAX_CHARS * 2 or any(ord(char) < 32 or char == "\\" for char in url):
        raise WebAccessError("The video subtitle address is invalid")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username is not None or parsed.password is not None:
        raise WebAccessError("The video subtitle address is not public")
    if site == "youtube":
        allowed = host in {"www.youtube.com", "youtube.com"} and parsed.path == "/api/timedtext"
    else:
        allowed = host == "aisubtitle.hdslb.com" or host.endswith((".bilivideo.com", ".hdslb.com"))
        allowed = allowed and parsed.path.startswith("/") and parsed.path.lower().endswith(".json")
    if not allowed:
        raise WebAccessError("The video subtitle address is outside its provider")
    base = normalize_public_url(urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")))
    if not parsed.query:
        return base
    if site == "youtube":
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=40)
        query["fmt"] = ["json3"]
        return base + "?" + urlencode(query, doseq=True)
    return base + "?" + parsed.query


async def _download_cues(url: str, site: str, timeout: float, max_bytes: int) -> dict[str, Any]:
    candidate = "https:" + url if url.startswith("//") else url
    download = await fetch_public(
        candidate, timeout=timeout, max_bytes=max_bytes, max_redirects=3,
        url_policy=lambda value: _caption_url(value, site),
    )
    if not download.body:
        raise WebAccessError("The public subtitle track could not be downloaded")
    return download.json_object()


def _clock(seconds: float) -> str:
    millis = round(seconds * 1000)
    seconds_i, fraction = divmod(millis, 1000)
    minutes, second = divmod(seconds_i, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{second:02}.{fraction:03}"


def _transcript(rows: Iterable[tuple[object, object, object]], chars: int) -> tuple[str, list[dict[str, Any]]]:
    output, cues = [], []
    for start, end, text in rows:
        text = " ".join(_text(text).split())
        if (
            not text or type(start) not in (int, float) or type(end) not in (int, float)
            or not (0 <= start <= end <= 7 * 24 * 3600) or not math.isfinite(start) or not math.isfinite(end)
        ):
            continue
        timing = f"[{_clock(start)} → {_clock(end)}] "
        if chars <= len(timing):
            break
        text = text[: chars - len(timing)]
        output.append(timing + text)
        cues.append({"start_seconds": round(start, 3), "end_seconds": round(end, 3), "text": text})
        chars -= len(output[-1]) + 1
        if len(cues) == _MAX_CUES:
            break
    return "\n".join(output), cues


def _tracks(raw: object) -> list[dict[str, Any]]:
    return [track for track in raw if isinstance(track, dict)] if isinstance(raw, list) else []


async def bilibili_page(url: str, timeout: float, max_bytes: int, max_chars: int) -> dict[str, Any] | None:
    parsed = urlsplit(url)
    match = _BILI_VIDEO.match(parsed.path)
    if parsed.hostname not in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"} or not match:
        return None
    video = match[1]
    identifier = {"bvid": "BV" + video[2:]} if video[:2].casefold() == "bv" else {"aid": video[2:]}
    api = "https://api.bilibili.com/x/"
    data = (await _api(f"{api}web-interface/view?{urlencode(identifier)}", "api.bilibili.com", timeout, max_bytes)).get("data")
    if not isinstance(data, dict):
        return None
    title = _text(data.get("title"))
    description = _text(data.get("desc"))
    result: dict[str, Any] = {"url": url, "title": title[:240], "content": (title + "\n" + description).strip()[:max_chars], "source_type": "bilibili_metadata"}
    part = parse_qs(parsed.query).get("p", ["1"])[0]
    index = int(part) if part.isascii() and part.isdecimal() and len(part) <= 4 else 1
    pages = data.get("pages")
    if not isinstance(pages, list) or not 1 <= index <= len(pages) or not isinstance(pages[index - 1], dict):
        return result if result["content"] else None
    cid = pages[index - 1].get("cid")
    if type(cid) is not int or cid < 1:
        return result if result["content"] else None
    try:
        summary_track = data.get("subtitle") if data.get("cid") == cid else None
        tracks = _tracks(summary_track.get("list")) if isinstance(summary_track, dict) else []
        if not tracks:
            player = (await _api(
                f"{api}player/v2?{urlencode({**identifier, 'cid': cid})}", "api.bilibili.com", timeout, max_bytes,
                Referer="https://www.bilibili.com/",
            )).get("data")
            subtitle = player.get("subtitle") if isinstance(player, dict) else None
            tracks = _tracks(subtitle.get("subtitles")) if isinstance(subtitle, dict) else []
        if tracks:
            track = tracks[0]
            subtitle_url = _text(track.get("subtitle_url") or track.get("subtitleUrl"))
            if subtitle_url.startswith("http://"):
                subtitle_url = "https://" + subtitle_url[7:]
            body = (await _download_cues(subtitle_url, "bilibili", timeout, max_bytes)).get("body")
            content, cues = _transcript(
                ((row.get("from"), row.get("to"), row.get("content")) for row in _tracks(body)), max_chars,
            )
            if cues:
                result.update(content=content, source_type="published_subtitles", transcript={
                    "video_url": url, "part": index, "language": _text(track.get("lan")),
                    "track": _text(track.get("lan_doc")), "cues": cues,
                })
    except (WebAccessError, ValueError):
        pass
    return result if result["content"] else None


def _youtube_events(raw: object) -> Iterable[tuple[object, object, object]]:
    for event in _tracks(raw):
        start, duration = event.get("tStartMs"), event.get("dDurationMs")
        if type(start) is not int or type(duration) is not int or not (0 <= start <= start + duration <= 604_800_000):
            continue
        text = "".join(_text(segment.get("utf8")) + " " for segment in _tracks(event.get("segs")))
        yield start / 1000, (start + duration) / 1000, text


async def youtube_page(response: PublicResponse, html: str, timeout: float, max_bytes: int, max_chars: int) -> dict[str, Any] | None:
    parsed = urlsplit(response.url)
    if parsed.hostname not in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
        return None
    video_id = parse_qs(parsed.query).get("v", [""])[0] if parsed.path == "/watch" else parsed.path.removeprefix("/shorts/")
    if not _YOUTUBE_VIDEO.fullmatch(video_id):
        return None
    match = _PLAYER.search(html)
    if match is None:
        return None
    try:
        player, _ = json.JSONDecoder().raw_decode(html, match.end())
    except (ValueError, RecursionError):
        return None
    if not isinstance(player, dict):
        return None
    details = player.get("videoDetails")
    if not isinstance(details, dict) or details.get("videoId") != video_id:
        return None
    title = _text(details.get("title"))
    description = _text(details.get("shortDescription"))
    result: dict[str, Any] = {"url": response.url, "title": title[:240], "content": (title + "\n" + description).strip()[:max_chars], "source_type": "youtube_metadata"}
    captions = player.get("captions")
    renderer = captions.get("playerCaptionsTracklistRenderer") if isinstance(captions, dict) else None
    tracks = _tracks(renderer.get("captionTracks")) if isinstance(renderer, dict) else []
    if tracks:
        track = next((item for item in tracks if item.get("kind") != "asr"), tracks[0])
        try:
            source = await _download_cues(_text(track.get("baseUrl")), "youtube", timeout, max_bytes)
            content, cues = _transcript(_youtube_events(source.get("events")), max_chars)
            if cues:
                result.update(content=content, source_type="published_subtitles", transcript={
                    "video_url": response.url, "language": _text(track.get("languageCode")),
                    "track": "automatic" if track.get("kind") == "asr" else "published", "cues": cues,
                })
        except (WebAccessError, ValueError):
            pass
    return result if result["content"] else None
