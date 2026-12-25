"""yt-dlp profile builder, retry-loop runner, and stderr classification helpers.

Single source of truth for the duplicated download scaffolding that previously
lived in both ``app.py`` (audio) and ``alert.py`` (video).
"""

from typing import Callable, List, Literal, Optional, Sequence, Tuple
from urllib.parse import urlparse


# ── Stderr classification ──────────────────────────────────────────

def looks_like_network_issue(stderr_text: str) -> bool:
    s = (stderr_text or "").lower()
    markers = [
        "failed to resolve",
        "getaddrinfo failed",
        "errno 11001",
        "name or service not known",
        "temporary failure in name resolution",
        "no address associated with hostname",
        "network is unreachable",
        "connection refused",
        "failed to establish a new connection",
        "max retries exceeded",
        "connection aborted",
        "connection reset",
    ]
    return any(m in s for m in markers)


def summarize_ytdlp_error(stderr_text: str) -> str:
    """Return a concise yt-dlp error message from stderr."""
    if not stderr_text:
        return "Download failed"

    if looks_like_network_issue(stderr_text):
        return ("No internet connection — couldn't reach the video host. "
                "Check your Wi-Fi/network (or VPN) and try again.")

    lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
    error_lines = [ln for ln in lines if ln.startswith("ERROR:")]
    if error_lines:
        return error_lines[-1]

    warn_lines = [ln for ln in lines if ln.startswith("WARNING:")]
    if warn_lines:
        return warn_lines[-1]

    return lines[-1] if lines else "Download failed"


def is_final_ytdlp_error(stderr_text: str) -> bool:
    """True when another yt-dlp profile cannot change the outcome, so the retry
    loop should stop instead of making the user wait through every profile."""
    s = (stderr_text or "").lower()
    markers = [
        "is not a valid url",
        "unsupported url",
        "failed to resolve",
        "getaddrinfo failed",
        "network is unreachable",
        "failed to establish a new connection",
        "this video is unavailable",
        "private video",
        "video has been removed",
        "account associated with this video has been terminated",
        "members-only",
        "no space left on device",
        "error: stopped responding",
    ]
    return any(m in s for m in markers)


_SITE_NAMES = {
    "youtube": "YouTube", "youtu.be": "YouTube", "tiktok": "TikTok",
    "instagram": "Instagram", "facebook": "Facebook", "fb.watch": "Facebook",
    "twitch": "Twitch", "twitter": "X", "x.com": "X",
}


def explain_download_error(stderr_text: str, url: str = "") -> str:
    """Turn yt-dlp output into one or two plain sentences that say what to do."""
    s = (stderr_text or "").lower()
    host = (urlparse(url if "://" in url else f"https://{url}").hostname or "") if url else ""
    site = next((name for key, name in _SITE_NAMES.items() if key in host), host.removeprefix("www."))
    site_or = site or "The site"

    def has(*markers):
        return any(m in s for m in markers)

    if has("was not found. open"):
        return "yt-dlp isn't installed yet. Open App > Check dependencies to install it."
    if has("no space left on device"):
        return "The disk is full. Free some space, then try again."
    if has("is not a valid url"):
        return "That doesn't look like a video link. Copy the full link from your browser and paste it here."
    if has("unsupported url", "no video could be found", "there is no video in this post"):
        return "There's no video at that link. Paste the link of the video itself."
    if looks_like_network_issue(s):
        return f"Couldn't reach {site or 'that site'}. Check the link and your internet connection, then try again."
    if looks_like_age_restricted_issue(s):
        return (f"{site_or} only shows this video to signed-in adults, so it can't be downloaded here. "
                "Save the video yourself, then use Add file.")
    if has("private video", "this video is private"):
        return "That video is private."
    if has("login required", "log in", "sign in", "cookies", "registered users", "members-only"):
        return (f"{site_or} asks for a sign-in to show this video. Use App > Update yt-dlp, then try again. "
                "If it still asks, save the video yourself and use Add file.")
    if has("video is unavailable", "video unavailable", "has been removed", "no longer available",
           "content is not available", "content isn't available", "not available in your",
           "http error 404", "terminated"):
        return "That video isn't available. It may be deleted, private or blocked in your country."
    if has("stopped responding"):
        return f"{site_or} stopped responding. Try again in a minute."
    return (f"{site_or} didn't hand over the video. Use App > Update yt-dlp, then try again. "
            "If it still fails, save the video yourself and use Add file.")


def looks_like_youtube_challenge_issue(stderr_text: str) -> bool:
    s = (stderr_text or "").lower()
    markers = [
        "sabr",
        "forbidden",
        "http error 403",
        "signature solving failed",
        "n challenge solving failed",
        "requested format is not available",
        "only images are available for download",
        "po token",
        "remote components challenge solver",
    ]
    return any(m in s for m in markers)


def looks_like_age_restricted_issue(stderr_text: str) -> bool:
    s = (stderr_text or "").lower()
    markers = [
        "age-restricted",
        "sign in to confirm your age",
        "confirm your age",
        "this video may be inappropriate",
        "this content may be inappropriate",
    ]
    return any(m in s for m in markers)


# ── Profile builder ────────────────────────────────────────────────

# Per-media-kind constants. Names are user-visible (alert.py surfaces video
# profile names in the job stage string) so they MUST stay byte-identical to
# what was previously hardcoded in app.py / alert.py.
_AUDIO_NAMES = {
    "default": "default",
    "web": "web client",
    "android": "android client",
    "mweb": "mweb client",
    "tv_embedded": "tv embedded client",
    "challenge": "web + challenge solver",
    "compatibility_yt": "compatibility format",
    "fallback_standard": "standard",
    "fallback_compat": "compatibility",
}

_VIDEO_NAMES = {
    "default": "default",
    "web": "web progressive",
    "android": "android progressive",
    "mweb": "mweb progressive",
    "tv_embedded": "tv embedded progressive",
    "challenge": "web progressive + challenge solver",
    "adaptive_merge": "web adaptive merge",
    "compatibility_yt": "compatibility adaptive",
    "fallback_standard": "standard",
    "fallback_compat": "compatibility",
}


def build_ytdlp_profiles(
    media_kind: Literal["audio", "video"],
    youtube: bool,
    has_deno: bool,
) -> List[dict]:
    """Build the ordered list of yt-dlp profile attempts.

    Each profile is a dict with keys ``name``, ``format``, ``sort``, ``extra``.
    Callers turn these into argv via their own ``build_*_cmd`` helpers because
    the actual command shape (``-x --audio-format wav`` for audio,
    ``--download-sections`` placement for video, etc.) still differs.
    """
    if media_kind == "audio":
        names = _AUDIO_NAMES
        progressive_format = "ba[ext=m4a]/bestaudio/b"
        sort = "ext:m4a,abr"
        adaptive_merge_format = None  # audio has no adaptive-merge profile
        compat_format = "b/bestaudio"
        fallback_standard_format = "bestaudio/b"
        fallback_standard_sort = "abr"
        fallback_compat_format = "b/bestaudio"
    elif media_kind == "video":
        names = _VIDEO_NAMES
        # The in-app preview uses QtWebEngine, whose open-source build only decodes
        # royalty-free codecs (VP8/VP9/AV1 + Opus/Vorbis in WebM) — H.264/AAC fail
        # with DEMUXER_ERROR_NO_SUPPORTED_STREAMS. So prefer a VP9/AV1 + Opus merge
        # (→ WebM); the final export is re-encoded by ffmpeg regardless, and the
        # bare `bv*+ba/b` tail still lets odd sources download.
        vp9_opus = "bv*[vcodec~='^(vp0?9|av01)']+ba[acodec=opus]/bv*+ba/b"
        progressive_format = vp9_opus
        # Exports are at most 1080 px, so 1440p/4K sources only cost download time.
        sort = "res:1080,vcodec:vp9,acodec:opus,ext:webm"
        adaptive_merge_format = vp9_opus
        compat_format = adaptive_merge_format
        fallback_standard_format = "bv*+ba/b"
        fallback_standard_sort = "res:1080"
        fallback_compat_format = "b/bv*+ba"
    else:
        raise ValueError(f"unknown media_kind: {media_kind!r}")

    if not youtube:
        return [
            {"name": names["fallback_standard"], "format": fallback_standard_format,
             "sort": fallback_standard_sort, "extra": []},
            {"name": names["fallback_compat"], "format": fallback_compat_format,
             "sort": None, "extra": []},
        ]

    # yt-dlp keeps its own choice of YouTube clients current with each release; a
    # client pinned here goes stale, so the pinned ones are only fallbacks.
    profiles: List[dict] = [
        {
            "name": names["default"],
            "format": progressive_format,
            "sort": sort,
            "extra": [],
        },
        {
            "name": names["web"],
            "format": progressive_format,
            "sort": sort,
            "extra": ["--extractor-args", "youtube:player_client=web"],
        },
        {
            "name": names["android"],
            "format": progressive_format,
            "sort": sort,
            "extra": ["--extractor-args", "youtube:player_client=android"],
        },
        {
            "name": names["mweb"],
            "format": progressive_format,
            "sort": sort,
            "extra": ["--extractor-args", "youtube:player_client=mweb"],
        },
        {
            "name": names["tv_embedded"],
            "format": progressive_format,
            "sort": sort,
            "extra": ["--extractor-args", "youtube:player_client=tv_embedded,web"],
        },
    ]

    if media_kind == "video":
        profiles.append(
            {
                "name": names["adaptive_merge"],
                "format": adaptive_merge_format,
                "sort": sort,
                "extra": ["--extractor-args", "youtube:player_client=web"],
            }
        )

    if has_deno:
        profiles.append(
            {
                "name": names["challenge"],
                "format": progressive_format,
                "sort": sort,
                "extra": [
                    "--remote-components", "ejs:github",
                    "--extractor-args", "youtube:player_client=web",
                ],
            }
        )

    profiles.append(
        {"name": names["compatibility_yt"], "format": compat_format, "sort": None, "extra": []}
    )
    return profiles


# ── Retry-loop runner ──────────────────────────────────────────────

def run_ytdlp_with_retries(
    job_dir,
    file_glob: str,
    build_cmd: Callable[[dict, bool], Sequence[str]],
    profiles: List[dict],
    section_modes: List[bool],
    run_subprocess: Callable[..., object],
    timeout: int = 300,
    default_error: str = "Download failed",
    on_attempt: Optional[Callable[[int, int, dict, bool], None]] = None,
    clean_first_attempt: bool = True,
) -> Tuple[bool, str, str]:
    """Execute the section_modes × profiles retry loop.

    Returns ``(success, last_stderr, last_error)``. The caller handles
    success-path file lookup and the failure-path hint formatting because
    audio (raises) and video (writes to jobs) diverge there.

    Args:
        job_dir: Path-like directory where downloads land.
        file_glob: Glob pattern for stale partials to clean (e.g. ``"clip.*"``).
        build_cmd: ``(profile, use_sections) -> argv`` to launch yt-dlp.
        profiles: From ``build_ytdlp_profiles``.
        section_modes: Ordered list of ``use_sections`` values to try.
        run_subprocess: The subprocess wrapper from app.py (passed in to
            avoid a circular import and to keep the Windows-specific flags
            in one place).
        timeout: Per-attempt timeout in seconds.
        default_error: Initial value for ``last_error`` when the loop runs
            zero attempts (defensive only).
        on_attempt: Optional callback invoked before each subprocess call as
            ``on_attempt(attempt_idx, total_attempts, profile, use_sections)``.
            Used by the video pipeline to update job progress + stage.
        clean_first_attempt: If False, skip the stale-file cleanup on the
            very first attempt. Matches alert.py's video loop, which only
            cleans on ``attempt_idx > 1``. Audio uses True (clean every time).
    """
    total_attempts = len(section_modes) * len(profiles)
    attempt_idx = 0
    last_error = default_error
    last_stderr = ""
    success = False

    for use_sections in section_modes:
        for profile in profiles:
            attempt_idx += 1
            if clean_first_attempt or attempt_idx > 1:
                for stale in job_dir.glob(file_glob):
                    stale.unlink(missing_ok=True)

            if on_attempt is not None:
                on_attempt(attempt_idx, total_attempts, profile, use_sections)

            r = run_subprocess(build_cmd(profile, use_sections), timeout=timeout)
            if r.returncode == 0:
                success = True
                break

            last_stderr = r.stderr or ""
            last_error = summarize_ytdlp_error(last_stderr)
            if is_final_ytdlp_error(last_stderr):
                return False, last_stderr, last_error

        if success:
            break

    return success, last_stderr, last_error
