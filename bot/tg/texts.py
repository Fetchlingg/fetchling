"""ALL user-visible strings (Telegram HTML parse mode). Never put exception text in here.

Every user-facing English string goes through ``_()`` / ``_f()`` (see i18n.py) at the moment it is rendered,
so the reader's language is used. Module-level tables mark their strings with ``N_()`` (a no-op) so the catalog
extractor (tools/i18n_extract.py) still finds them; they are translated when looked up.
Owner-only texts stay English.
"""

from __future__ import annotations

import time
from typing import Any

from .i18n import _, _f
from .util import esc, fmt_date, fmt_duration, fmt_size, trim


def N_(text: str) -> str:
    """Mark a string for translation without translating it yet (translated where it is used)."""
    return text


# --------------------------------------------------------------------------- errors

ERRORS: dict[str, str] = {
    'convert_unavailable': N_('🔄 This converter is not available right now. Try another format later.'),
    'convert_failed': N_('🔄 Conversion failed. The file may be damaged or this format may not be supported.'),
    'convert_limit': N_('🔄 This file exceeds the conversion size, pixel, page or time limit.'),
    'convert_type': N_('🔄 The file contents do not match a supported input format.'),
    'translate_unavailable': N_('🌐 Translation is unavailable right now. Please try again later.'),
    'translate_limit': N_('🌐 This text exceeds the translation limit, or your daily allowance is used up.'),
    'translate_busy': N_('🌐 Please wait before starting another translation.'),
    'no_chapters': N_('📑 No usable chapter timestamps were found.'),
    'chapters_limit': N_('📑 This video has too many chapters to split. Download individual chapters instead.'),
    'no_captions': N_('📜 No captions are available for this video.'),
    'transcript_unavailable': N_('📜 Transcription is unavailable right now.'),
    'stt_unavailable': N_('📜 Speech transcription is temporarily unavailable. Please try again tomorrow.'),
    'stt_limit': N_("📜 You have reached today's speech transcription limit. Please try again tomorrow."),
    'stt_busy': N_('📜 Please wait a little before requesting another speech transcription.'),
    'transcript_duration': N_('📜 This media is too long for speech transcription.'),
    "music_unsupported": N_("🎧 This music link is not supported without public track metadata. Try a song link from Spotify, Apple Music, Deezer or YouTube Music."),
    "unsupported": N_("🤷 I can't download from that link. Check that it points to a video or audio page."),
    "private": N_("🔒 That content is private, so I can't access it."),
    "login_required": N_("🔑 That content needs a login (age-restricted or members-only), so I can't fetch it right now."),
    "media_size": N_("📦 This file is too large for the toolbox or the selected output. Try a shorter clip."),
    "media_duration": N_("⌛ This file is too long for the toolbox, or its duration could not be read."),
    "media_range": N_("✂️ Choose a range inside this file. GIFs can be at most 15 seconds."),
    "media_no_audio": N_("🔇 This file has no audio track."),
    "media_failed": N_("😕 I couldn't process this media file. Try another file or format."),
    "recognition_unavailable": N_("🎧 Song recognition is unavailable right now. Please try again later."),
    "geo": N_("🌍 That content isn't available from my server's region."),
    "not_found": N_("🔍 I couldn't find that. It may have been removed or the link is wrong."),
    "live": N_("🔴 This stream is still live or has not started. Send its link to wait for the finished video."),
    "too_large": N_("📦 <b>That one's too big to send.</b>\n"
                    "Telegram caps uploads at <b>2 GB</b>, and this bot's limit may be lower. "
                    "Try a lower quality, grab 🎵 audio-only, or trim a clip with <code>/cut</code>."),
    "filetype": N_("🚫 <b>That file type isn't allowed.</b>\n"
                   "I can send video, audio, images and documents. Executables and similar files are restricted."),
    "bot_check": N_("🛡 This site is rate-limiting us right now. Please try again in a few minutes."),
    "rate_limited": N_("⏱ Too many requests to that site. Please try again in a minute."),
    "bad_args": N_("⚠️ Those extra options aren't valid or aren't allowed. Check /help for what's supported."),
    "drm": N_("🔐 That content is DRM-protected and can't be downloaded."),
    "cancelled": N_("✖️ Cancelled."),
    "timeout": N_("⌛ That took too long. Please try again."),
    "quota": N_("📊 You've used all of today's downloads. The counter resets at 00:00 UTC."),
    "busy": N_("⏳ You already have a download running. Wait for it to finish, or use /cancel."),
    "generic": N_("😕 Something went wrong on my side. Please try again in a moment."),
    "restarting": N_("♻️ I'm restarting for an update. Please send the link again in a minute."),
    "interrupted": N_("♻️ I had to restart and your download was interrupted. Please send the link again."),
    "restarting_resume": N_("♻️ I'm restarting for an update. I'll start your download again by myself in a minute."),
    "interrupted_resume": N_("♻️ I had to restart and your download was interrupted. "
                             "I'll start it again by myself in a minute."),
}

# blocks that the bot owner's own browser cookies usually fix (see cookies/README.txt)
COOKIE_CODES = frozenset({"login_required", "bot_check", "rate_limited", "private"})
# transient failures: the error message gets a "Try again" button
RETRY_CODES = frozenset({"bot_check", "rate_limited", "timeout", "generic"})

# Plain constants are kept for older call sites; render them with _(CONSTANT).
SESSION_EXPIRED = N_("This menu expired. Please send the link again.")
NOT_YOURS = N_("This button isn't for you.")
NO_ACTIVE_JOBS = N_("You have nothing running.")
CANCELLING = N_("Cancelling…")
CLOSED = N_("Closed")
UNKNOWN_COMMAND = N_("Unknown command. Try /help.")
SEARCH_EMPTY = N_("🔍 Nothing found. Try different words, or paste a link.")
SEARCH_FAILED = N_("😕 Search isn't working right now. Please try again, or paste a link.")
CUT_USAGE = N_(
    "✂️ <b>Cut a clip</b>\n"
    "<code>/cut &lt;link&gt; &lt;start&gt;-&lt;end&gt;</code>\n"
    "Times can be seconds, <code>m:ss</code> or <code>h:mm:ss</code>.\n"
    "Example: <code>/cut https://youtu.be/xxxx 1:30-2:45</code>"
)
CUT_ASK = N_(
    "✂️ <b>Cut a clip</b>\n"
    "Send the start and end time, for example <code>1:30-2:45</code>.\n"
    "<i>Send /cancel to stop.</i>"
)
CUT_BAD_RANGE = N_("⚠️ I couldn't read that. Send the range like <code>1:30-2:45</code> "
                   "(the end after the start, 3 hours at most).")
NO_URLS = N_("Send me a link, or type what you're looking for.")


def error_text(code: str) -> str:
    return _(ERRORS.get(code) or ERRORS["generic"])


def cookie_hint(is_owner: bool) -> str:
    """Added under errors that cookies usually fix. The owner gets the how-to, everyone else a pointer."""
    if is_owner:
        return ("🍪 <b>Sites limiting or blocking you?</b> Add cookies from your own browser: export them "
                "(see <code>cookies/README.txt</code>), then send the file here with the caption "
                "<code>/cookies</code>. Use a spare account, not your main one.")
    return _("🍪 If this keeps happening, ask the bot owner to add fresh cookies for this site.")


def quota_text(limit: int) -> str:
    return _f("📊 You've used all <b>{limit}</b> of today's downloads. "
              "The counter resets at 00:00 UTC.", limit=limit)


# --------------------------------------------------------------------------- start / help / status

def is_forever(until: int | float) -> bool:
    """Access granted without an end date (/grant <id> with no number of days)."""
    return until - time.time() > 50 * 365 * 86400


def plan_line(name: str, until: int, used: int, limit: int) -> str:
    if name == "owner":
        return _("👑 Owner · unlimited")
    if name == "granted":
        lim = _("unlimited") if limit <= 0 else _f("{used}/{limit} today", used=used, limit=limit)
        if is_forever(until):
            return _f("✅ Access granted · {limit}", limit=lim)
        return _f("✅ Access until {date} · {limit}", date=fmt_date(until), limit=lim)
    return _("🔒 No access")


def welcome(brand: str, first_name: str | None, plan: str) -> str:
    return _f("👋 <b>Hi, {name}!</b>\n\nSend a link to download a video or music.\nYou can also send a file to edit, or type a song name to search.\n🧰 Tools has more options.\n\n{plan}",
              name=esc(first_name) if first_name else _("there"), plan=plan)


OWNER_HELP = ("\n\n👑 <b>Owner commands</b>\n"
              "/grant &lt;user_id&gt; [days] — let someone use the bot\n"
              "/revoke &lt;user_id&gt; — take access away\n"
              "/users — who has access\n"
              "/cookies — cookie status (send a cookie file with the caption /cookies to add one)\n"
              "/admin · /health · /logs · /backup · /update · /uncache")


def help_text(brand: str, is_owner: bool = False) -> str:
    return _("❓ <b>Help</b>\nPick a topic to see how it works.") + (OWNER_HELP if is_owner else "")


def status_text(name: str, until: int, used: int, limit: int, total: int, max_mb: int, user_id: int = 0) -> str:
    lines = [_("📊 <b>Your status</b>"), "", plan_line(name, until, used, limit)]
    lines += [
        _f("📦 Max file size: {size}", size=fmt_size(max_mb * 1024 * 1024)),
        _f("📥 Total downloads: <b>{total}</b>", total=total),
    ]
    if user_id:
        lines.append(_f("🆔 Your user id: <code>{id}</code>", id=user_id))
    return "\n".join(lines)


# --------------------------------------------------------------------------- progress

PHASES = {
    "starting": N_("⏳ Starting…"),
    "downloading": N_("⬇️ Downloading"),
    "processing": N_("⚙️ Processing…"),
    "uploading": N_("⬆️ Uploading"),
    "done": N_("✅ Done"),
    "pausing": N_("⏸ Short pause so the site doesn't block us…"),
    "backoff": N_("🛡 The site is slowing us down. Waiting a bit, then I'll retry automatically…"),
}


def bar(pct: float, cells: int = 10) -> str:
    filled = max(0, min(cells, int(round(pct / 100 * cells))))
    return "▰" * filled + "▱" * (cells - filled)


def fmt_speed(bps: float | None) -> str:
    return f"{bps / 1048576:.1f} MB/s" if bps else ""


def render_status(state: Any, header: str = "", queue_pos: int = 0) -> str:
    """Status message text from a ProgressState (duck-typed) plus an optional header and queue position."""
    head = f"{header}\n\n" if header else ""
    if queue_pos > 0:
        return head + _f("⏳ In queue (#{pos})…", pos=queue_pos)
    phase = getattr(state, "phase", "starting")
    label = _(PHASES.get(phase, PHASES["starting"]))
    count = getattr(state, "item_count", 0) or 0
    if count > 1 and phase in ("downloading", "uploading"):
        label += " · " + _f("part {i}/{n}", i=getattr(state, "item_index", 0) or 1, n=count)
    if phase not in ("downloading", "uploading"):
        return f"{head}{label}"
    done = getattr(state, "downloaded", 0) or 0
    total = getattr(state, "total", None)
    pct = (done / total * 100) if total else 0.0
    parts = [f"{min(100, int(pct))}%" if total else fmt_size(done)]
    speed = fmt_speed(getattr(state, "speed", None))
    if speed:
        parts.append(speed)
    eta = getattr(state, "eta", None)
    if eta is not None and eta >= 0:
        parts.append(_("ETA") + " " + (fmt_duration(eta) or "0:00"))
    return f"{head}{label}\n{bar(pct)}\n{' · '.join(parts)}"


def status_looking_up() -> str:
    return _("🔎 Looking it up…")


def status_waiting_shared() -> str:
    return _("⏳ Someone else is fetching this right now. Hang tight…")


def playlist_header(index: int, count: int, title: str) -> str:
    return f"📃 <b>{index}/{count}</b> · {esc(trim(title, 80))}"


def title_header(title: str) -> str:
    return f"<b>{esc(trim(title, 100))}</b>" if title else ""


def playlist_summary(sent: int, failed: int, skipped_quota: bool, title: str, rate_stop: bool = False,
                     *, interrupted: bool = False, failed_titles: list[str] | None = None) -> str:
    lines = [f"📃 <b>{esc(trim(title, 100))}</b>", _f("✅ Sent: <b>{n}</b>", n=sent)]
    if failed:
        lines.append(_f("⚠️ Skipped: <b>{n}</b> (unavailable or too large)", n=failed))
        names = [t for t in (failed_titles or []) if t]
        lines += [f"  • {esc(trim(t, 60))}" for t in names[:8]]
        if len(names) > 8:
            lines.append(_f("  …and {n} more", n=len(names) - 8))
    if skipped_quota:
        lines.append(_("📊 Stopped early: daily limit reached."))
    if rate_stop:
        lines.append(_("🛡 Stopped early: the site kept rate-limiting us. Send the link again later to get the rest "
                       "(finished items come back instantly)."))
    if interrupted:
        lines.append(error_text("interrupted"))
    return "\n".join(lines)


# --------------------------------------------------------------------------- captions & cards

def caption(title: str, meta: str, part: tuple[int, int] | None = None) -> str:
    head = f"<b>{esc(trim(title, 900))}</b>" if title else ""
    bits = []
    if part and part[1] > 1:
        bits.append(_f("Part {i}/{n}", i=part[0], n=part[1]))
    if meta:
        bits.append(meta)
    tail = f"\n<i>{esc(' · '.join(bits))}</i>" if bits else ""
    return (head + tail).strip()


def meta_line(kind: str, height: int | None, duration: int | float | None, audio_fmt: str = "") -> str:
    dur = fmt_duration(duration)
    if kind == "audio":
        label = f"🎵 {audio_fmt.upper()}" if audio_fmt else _("🎵 Audio")
    elif kind == "document":
        label = _("📄 File")
    else:
        label = f"🎚 {height}p" if height else _("🎚 Best")
    return f"{label} · {dur}" if dur else label


def video_card(title: str, uploader: str | None, duration: float | None, hint: str = "") -> str:
    lines = [f"🎬 <b>{esc(trim(title, 300))}</b>"]
    if uploader:
        lines.append(f"👤 {esc(trim(uploader, 60))}")
    if duration:
        lines.append(f"⏱ {fmt_duration(duration)}")
    lines += ["", hint or _("Choose a quality:")]
    return "\n".join(lines)


def playlist_card(title: str, count: int, limit_note: str = "", audio_only: bool = False) -> str:
    out = _f("📃 <b>Playlist detected:</b> {title} — {count} items", title=esc(trim(title, 200)), count=count)
    if limit_note:
        out += f"\n<i>{esc(limit_note)}</i>"
    if audio_only:
        return out + "\n\n" + _("Get them all as audio, or pick the tracks you want.")
    return out + "\n\n" + _("Would you like all of them as video or audio? Or pick the tracks you want.")


def playlist_pick_text(title: str, count: int, selected: int) -> str:
    return _f("☑️ <b>{title}</b>\nTap tracks to select them ({selected} of {count} selected), "
              "then choose video or audio.", title=esc(trim(title, 150)), selected=selected, count=count)


def search_header(query: str) -> str:
    return _f("🔎 Results for <b>{query}</b>:", query=esc(trim(query, 80)))


def search_button(title: str, duration: float | None) -> str:
    dur = fmt_duration(duration)
    label = f"▶ {trim(title, 52)}"
    return f"{label} ({dur})" if dur else label


# --------------------------------------------------------------------------- history

def history_header(total: int, offset: int, shown: int) -> str:
    if not total:
        return _("🕘 <b>Your history is empty.</b>\nEverything you download shows up here. Only you can see it.")
    return _f("🕘 <b>Your downloads</b> ({first}–{last} of {total})\nTap one to get it again. "
              "Only you can see this list.", first=offset + 1, last=offset + shown, total=total)


def history_clear_confirm() -> str:
    return _("🗑 Clear your whole download history? The files you already have in this chat stay.")


def history_cleared(n: int) -> str:
    return _f("🗑 Cleared {n} entries.", n=n)


def history_gone() -> str:
    return _("That entry is no longer in your history.")


def history_custom_gone() -> str:
    return _("That version was made with custom options and isn't saved anymore. Send the link again with the same options.")


# --------------------------------------------------------------------------- subscriptions

def subs_list(subs: list[dict], limit: int) -> str:
    if not subs:
        return _("🔔 <b>You're not following anything yet.</b>\n"
                 "Send a channel or playlist link and tap 🔔 <b>Follow for new uploads</b>.")
    cap = _f(" (max {limit})", limit=limit) if limit else ""
    lines = [_f("🔔 <b>You follow {n} channel(s)</b>{cap}", n=len(subs), cap=cap), ""]
    for s in subs:
        kind = _("audio") if s.get("kind") == "audio" else _("video")
        lines.append(f"• {esc(trim(s.get('title') or s.get('feed_url') or '?', 70))} · {kind}")
    lines += ["", _("New uploads are sent to you automatically. Tap a button to unfollow.")]
    return "\n".join(lines)


def follow_ask(title: str) -> str:
    return _f("🔔 Follow <b>{title}</b>?\nHow should I send new uploads?", title=esc(trim(title, 150)))


def follow_ok(title: str, kind: str, minutes: int) -> str:
    return _f("✅ Following <b>{title}</b>. I'll check about every {minutes} minutes and send new uploads as {kind}.",
              title=esc(trim(title, 150)), minutes=minutes, kind=_("audio") if kind == "audio" else _("video"))


def follow_already() -> str:
    return _("You already follow this one. See /following.")


def follow_limit(limit: int) -> str:
    return _f("You can follow up to {limit} channels. Unfollow one in /following first.", limit=limit)


def follow_failed() -> str:
    return _("😕 I couldn't read that channel or playlist right now. Please try again later.")


def follow_disabled() -> str:
    return _("Following channels is turned off on this bot.")


def follow_not_feed() -> str:
    return _("🔔 Following works for channels and playlists. Send a channel or playlist link.")


def unfollowed() -> str:
    return _("Unfollowed.")


def sub_new_upload(feed_title: str) -> str:
    return _f("🔔 New from <b>{title}</b>", title=esc(trim(feed_title, 120)))


# --------------------------------------------------------------------------- settings

def settings_text(plan_name: str, max_height: int) -> str:
    return _("⚙️ <b>Settings</b>\n\n"
             "⚡ <b>Quick</b>: downloads immediately.\n"
             "🎚 <b>Ask</b>: shows a card so you pick the quality.")


def quality_picker_text() -> str:
    return _("🎞 <b>Default quality</b>\nPick the quality used in Quick mode and for playlists.")


def language_text() -> str:
    return _("🌐 <b>Language</b>\nChoose the language I talk to you in.")


# --------------------------------------------------------------------------- private bot

def private_bot(brand: str, user_id: int) -> str:
    return _f("🔒 <b>{brand}</b> is a private bot.\n\n"
              "Only its owner (and people they add) can use it. If you know the owner, send them your user id:\n"
              "<code>{id}</code>\n\n"
              "Want your own? {brand} is free and open source: you can run a copy for yourself.",
              brand=esc(brand), id=user_id)


def no_access() -> str:
    return _("🔒 You don't have access to this bot (any more). Ask its owner if you think that's a mistake.")


def granted_text(until: int, brand: str = "") -> str:
    if not until or is_forever(until):
        return _f("✅ You can now use <b>{brand}</b>! Send me a link and I'll fetch it for you.", brand=esc(brand))
    return _f("✅ You can now use <b>{brand}</b> until <b>{date}</b>! Send me a link and I'll fetch it for you.",
              brand=esc(brand), date=fmt_date(until))


# --------------------------------------------------------------------------- owner (English only)

def admin_panel(stats: dict, ytdlp_version: str, cookies_summary: str, running: int, waiting: int,
                slots: int, user_jobs: int, uptime: str) -> str:
    return (
        "🛠 <b>Status</b>\n\n"
        f"👥 People with access: <b>{stats.get('users_granted', 0)}</b> besides you (/users) "
        f"· active today {stats.get('users_today', 0)}\n"
        f"📥 Downloads: today <b>{stats.get('downloads_today', 0)}</b> · total {stats.get('downloads_total', 0)}\n"
        f"⚡ Cache: {stats.get('cache_entries', 0)} entries · {stats.get('cache_hits_today', 0)} hits today\n\n"
        f"🎬 yt-dlp <code>{esc(ytdlp_version)}</code>\n"
        f"🍪 Cookies: {cookies_summary}\n"
        f"🚦 Queue: {running}/{slots} running · {waiting} waiting · {user_jobs} jobs\n"
        f"🕒 Uptime: {esc(uptime)}"
    )
