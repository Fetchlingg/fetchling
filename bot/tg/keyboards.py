"""Inline keyboards. Every callback_data is <= 64 bytes (checked by tests). Labels go through _() (i18n).

Callback grammar (prefix:args):
  c:<job>              cancel a job            a:<sid>        audio for a delivered video
  k:<sid>              cut a clip (asks for the time range)   r:<sid>   try a failed request again
  rf:<sid>             retry the tracks a playlist run skipped
  q:<sid>              quality grid            b:<sid>        back to delivered buttons
  v:<sid>:<height>     download video (0=best) m:<sid>:<fmt>  download audio (m4a/mp3)
  s:<sid>:<i>          pick search result      x              back to the main menu   xx   close (delete) the message
  pl:<sid>:<v|a>       whole playlist as video / audio
  ps:<sid>:<page>      track picker page       pt:<sid>:<i>   toggle track i
  pa:<sid>:<all|none>  select all / none       pg:<sid>:<v|a> download the selected tracks
  pf:<sid>             follow this channel/playlist (asks video/audio)   pk:<sid>:<v|a>  confirm follow
  h:<id>               re-send history entry   hp:<offset>    history page
  hx / hxy             clear history (ask / confirm)
  su:<id>              unfollow subscription   sl             list subscriptions
  st:<action>[:<arg>]  settings (incl. st:lang, st:setl:<code>)
  adm:r                owner status refresh
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Markup

from . import texts
from .i18n import LANG_NAMES, _, _f
from .site_defaults import SITE_CHOICES, choice_label, site_name
from .util import fmt_size, trim

AUDIO_FORMATS = ("m4a", "mp3", "opus", "flac")
CODECS = ("", "av1", "vp9")  # "" = H.264, plays everywhere
AUDIO_LANGS = ("", "en", "nl", "de", "fr", "es", "it", "pt", "ja")  # "" = the original
SUB_LANGS = ("", "en", "nl", "en+nl", "orig", "en+orig")
QUALITY_STEPS = (0, 2160, 1440, 1080, 720, 480, 360)
PICK_PAGE = 8  # tracks per page in the playlist track picker
HISTORY_PAGE = 8  # entries per page in /history


def height_label(h: int) -> str:
    if h <= 0:
        return _("Best")
    if h >= 2160:
        return "4K"
    return f"{h}p"


def _rows(buttons: list[Btn], per_row: int) -> list[list[Btn]]:
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


def close_row() -> list[Btn]:
    """Delete this message (cards, search results, playlist pickers)."""
    return [Btn(_("✖ Close"), callback_data="xx")]


def menu_row() -> list[Btn]:
    """Go back to the main menu, in the same message (Settings, Help, History, Following)."""
    return [Btn(_("🏠 Main menu"), callback_data="x")]


def start_kb() -> Markup:
    return Markup(
        [
            [Btn(_("🧰 Tools"), callback_data="ui:home"), Btn(_("❓ Help"), callback_data="help")],
            [Btn(_("⚙️ Settings"), callback_data="st:open"), Btn(_("🕘 History"), callback_data="hp:0")],
            [Btn(_("🔔 Following"), callback_data="sl")],
        ]
    )


def cancel_kb(job_id: str) -> Markup:
    return Markup([[Btn(_("✖ Cancel"), callback_data=f"c:{job_id}")]])


def delivered_kb(
    sid: str, *, lyrics: bool = False, chapters: bool = False, transcript: bool = False, share_url: str = ""
) -> Markup:
    """Under a delivered file: the two things people want most, everything else behind ➕ More."""
    rows = [[Btn(_("🎵 Audio"), callback_data=f"a:{sid}"), Btn(_("🎚 Quality"), callback_data=f"q:{sid}")]]
    if lyrics:
        rows.append([Btn(_("📝 Lyrics"), callback_data=f"ly:{sid}")])
    more = [Btn(_("➕ More"), callback_data=f"mo:{sid}")]
    if share_url:
        more.append(Btn(_("↗️ Share"), switch_inline_query=share_url))
    rows.append(more)
    return Markup(rows)


def more_kb(
    sid: str, *, chapters: bool = False, transcript: bool = False, video: bool = True, site: str = ""
) -> Markup:
    rows = [[Btn(_("✂️ Clip"), callback_data=f"k:{sid}"), Btn(_("🎧 Identify song"), callback_data=f"id:{sid}")]]
    feature_rows(rows, sid, chapters, transcript)
    if video:
        rows.append(
            [Btn(_("🔗 Stream link"), callback_data=f"ln:{sid}"), Btn(_("📋 All formats"), callback_data=f"fl:{sid}:0")]
        )
    if site:
        rows.append([Btn(_f("⭐ Defaults for {site}", site=site_name(site)), callback_data=f"ds:{sid}")])
    rows.append([Btn(_("« Back"), callback_data=f"b:{sid}")])
    return Markup(rows)


def site_choices_kb(sid: str, current: str) -> Markup:
    rows = [
        [Btn(("✓ " if current == choice else "") + choice_label(choice), callback_data=f"ds:{sid}:{choice}")]
        for choice in SITE_CHOICES
    ]
    return Markup(rows + [[Btn(_("« Back"), callback_data=f"mo:{sid}")]])


def audio_lang_kb(sid: str, langs: list[dict], current: str) -> Markup:
    """Pick the audio track (dub) for the next download from this message."""
    buttons = []
    for i, a in enumerate(langs[:12]):
        on = (a["code"] == current) or (not current and a.get("original"))
        label = ("✓ " if on else "") + a["name"] + (" · " + _("original") if a.get("original") else "")
        buttons.append(Btn(label, callback_data=f"sa:{sid}:{i}"))
    rows = _rows(buttons, 2)
    rows.append([Btn(_("« Back"), callback_data=f"q:{sid}")])
    return Markup(rows)


def formats_kb(sid: str, page: int, pages: int) -> Markup:
    nav = []
    if page > 0:
        nav.append(Btn("«", callback_data=f"fl:{sid}:{page - 1}"))
    nav.append(Btn(f"{page + 1}/{pages}", callback_data=f"fl:{sid}:{page}"))
    if page < pages - 1:
        nav.append(Btn("»", callback_data=f"fl:{sid}:{page + 1}"))
    return Markup([nav, [Btn(_("« Back"), callback_data=f"b:{sid}")]])


def feature_rows(rows, sid, chapters=False, transcript=False):
    buttons = []
    if chapters:
        buttons.append(Btn(_("📑 Chapters"), callback_data=f"ch:{sid}:0"))
    if transcript:
        buttons.append(Btn(_("📜 Transcript"), callback_data=f"tr:{sid}"))
    if buttons:
        rows.append(buttons)


def chapters_kb(sid, chapters, page=0):
    from .util import fmt_duration

    pages = max(1, (len(chapters) + PICK_PAGE - 1) // PICK_PAGE)
    page = max(0, min(page, pages - 1))
    rows = [
        [Btn(f"{fmt_duration(c.start) or '0:00'} · {trim(c.title, 42)}", callback_data=f"ct:{sid}:{i}")]
        for i, c in enumerate(chapters)
        if page * PICK_PAGE <= i < (page + 1) * PICK_PAGE
    ]
    if pages > 1:
        rows.append(
            [
                Btn("«", callback_data=f"ch:{sid}:{max(0, page - 1)}"),
                Btn(f"{page + 1}/{pages}", callback_data=f"ch:{sid}:{min(pages - 1, page + 1)}"),
            ]
        )
    rows.append([Btn(_("🎵 Split into tracks"), callback_data=f"cs:{sid}")])
    rows.append(close_row())
    return Markup(rows)


def retry_kb(sid: str) -> Markup:
    return Markup([[Btn(_("🔁 Try again"), callback_data=f"r:{sid}")]])


def retry_failed_kb(sid: str, n: int) -> Markup:
    return Markup([[Btn(_f("🔁 Retry the {n} skipped", n=n), callback_data=f"rf:{sid}")]])


@dataclass
class QualityOption:
    height: int  # requested resolution token (0 = best); the exact source resolution
    cached: bool = False
    locked: bool = False
    size: int | None = None  # approx bytes
    current: bool = False  # the quality of the file this grid is attached to
    label: int = 0  # standard label shown on the button (1080 for a 1212px source); 0 = use height


def quality_label(opt: QualityOption) -> str:
    prefix = "🔒 " if opt.locked else ("✓ " if opt.current else ("⚡ " if opt.cached else ""))
    label = height_label(opt.label or opt.height)
    if opt.size and not opt.locked:
        label += f" · {fmt_size(opt.size)}"
    return prefix + label


def quality_kb(
    sid: str,
    options: Iterable[QualityOption],
    *,
    audio_cached: dict[str, bool] | None = None,
    back: bool = False,
    with_audio: bool = True,
    chapters: bool = False,
    transcript: bool = False,
    audio_langs: list[dict] | None = None,
    alang: str = "",
    tonight: bool = False,
) -> Markup:
    audio_cached = audio_cached or {}
    rows = _rows([Btn(quality_label(o), callback_data=f"v:{sid}:{o.height}") for o in options], 2)
    if audio_langs:  # the video has dubbed tracks: choose one, or keep them all in one MKV
        cur = next((a["name"] for a in audio_langs if a["code"] == alang), None) or _("Original")
        rows.append(
            [
                Btn(_f("🗣 Audio: {name}", name=cur), callback_data=f"al:{sid}"),
                Btn(_("🎞 All tracks (MKV)"), callback_data=f"mk:{sid}"),
            ]
        )
    if with_audio:
        rows.append(
            [
                Btn(("⚡ " if audio_cached.get(f) else "") + f"🎵 {f.upper()}", callback_data=f"m:{sid}:{f}")
                for f in ("m4a", "mp3")
            ]
        )
    feature_rows(rows, sid, chapters, transcript)
    if tonight:
        rows.append([Btn(_("🌙 Tonight"), callback_data=f"tn:{sid}")])
    rows.append([Btn(_("« Back"), callback_data=f"b:{sid}")] if back else close_row())
    return Markup(rows)


# --------------------------------------------------------------------------- playlists


def tonight_kb(sid: str, options: Iterable[QualityOption], *, mkv: bool) -> Markup:
    rows = _rows([Btn(quality_label(o), callback_data=f"tn:{sid}:v:{o.height}") for o in options], 2)
    rows.append([Btn(f"🎵 {fmt.upper()}", callback_data=f"tn:{sid}:a:{fmt}") for fmt in ("m4a", "mp3")])
    if mkv:
        rows.append([Btn(_("🎞 All tracks (MKV)"), callback_data=f"tn:{sid}:mk")])
    return Markup(rows + [close_row()])


def playlist_kb(sid: str, count: int, limit: int, *, audio_only: bool = False, can_follow: bool = True) -> Markup:
    n_all = min(count, limit) if limit > 0 else count
    rows: list[list[Btn]] = []
    if audio_only:
        rows.append([Btn(_f("🎵 All as audio ({n})", n=n_all), callback_data=f"pl:{sid}:a")])
    else:
        rows.append(
            [
                Btn(_f("🎬 All as video ({n})", n=n_all), callback_data=f"pl:{sid}:v"),
                Btn(_f("🎵 All as audio ({n})", n=n_all), callback_data=f"pl:{sid}:a"),
            ]
        )
    rows.append([Btn(_("☑️ Select tracks"), callback_data=f"ps:{sid}:0")])
    if can_follow:
        rows.append([Btn(_("🔔 Follow for new uploads"), callback_data=f"pf:{sid}")])
    rows.append(close_row())
    return Markup(rows)


def playlist_pick_kb(
    sid: str, titles: list[str], selected: set[int], page: int, *, audio_only: bool, limit: int
) -> Markup:
    pages = max(1, -(-len(titles) // PICK_PAGE))
    page = max(0, min(page, pages - 1))
    start = page * PICK_PAGE
    rows: list[list[Btn]] = []
    for i in range(start, min(len(titles), start + PICK_PAGE)):
        mark = "✅" if i in selected else "▫️"
        rows.append([Btn(f"{mark} {i + 1}. {trim(titles[i] or '?', 48)}", callback_data=f"pt:{sid}:{i}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(Btn("«", callback_data=f"ps:{sid}:{page - 1}"))
        nav.append(Btn(f"{page + 1}/{pages}", callback_data=f"ps:{sid}:{page}"))
        if page < pages - 1:
            nav.append(Btn("»", callback_data=f"ps:{sid}:{page + 1}"))
        rows.append(nav)
    rows.append(
        [Btn(_("Select all"), callback_data=f"pa:{sid}:all"), Btn(_("Select none"), callback_data=f"pa:{sid}:none")]
    )
    n = len(selected)
    if limit > 0:
        n = min(n, limit)
    go = [Btn(_f("🎵 Audio ({n})", n=n), callback_data=f"pg:{sid}:a")]
    if not audio_only:
        go.insert(0, Btn(_f("🎬 Video ({n})", n=n), callback_data=f"pg:{sid}:v"))
    rows.append(go)
    rows.append(close_row())
    return Markup(rows)


def follow_kind_kb(sid: str, audio_only: bool) -> Markup:
    row = [Btn(_("🎵 As audio"), callback_data=f"pk:{sid}:a")]
    if not audio_only:
        row.insert(0, Btn(_("🎬 As video"), callback_data=f"pk:{sid}:v"))
    return Markup([row, close_row()])


def search_kb(sid: str, results: list[dict]) -> Markup:
    rows = [
        [Btn(texts.search_button(r.get("title") or _("Untitled"), r.get("duration")), callback_data=f"s:{sid}:{i}")]
        for i, r in enumerate(results)
    ]
    rows.append(close_row())
    return Markup(rows)


# --------------------------------------------------------------------------- history


def history_kb(rows_in: list[dict], offset: int, total: int) -> Markup:
    icon = {"audio": "🎵", "video": "🎬", "photo": "🖼"}
    rows = [
        [
            Btn(
                f"{icon.get(r.get('kind') or '', '📄')} {trim(r.get('title') or _('Untitled'), 50)}",
                callback_data=f"h:{r['id']}",
            )
        ]
        for r in rows_in
    ]
    nav = []
    if offset > 0:
        nav.append(Btn(_("« Newer"), callback_data=f"hp:{max(0, offset - HISTORY_PAGE)}"))
    if offset + HISTORY_PAGE < total:
        nav.append(Btn(_("Older »"), callback_data=f"hp:{offset + HISTORY_PAGE}"))
    if nav:
        rows.append(nav)
    if total:
        rows.append([Btn(_("🗑 Clear history"), callback_data="hx")])
    rows.append(menu_row())
    return Markup(rows)


def history_clear_kb() -> Markup:
    return Markup([[Btn(_("🗑 Yes, clear it"), callback_data="hxy"), Btn(_("Keep it"), callback_data="hp:0")]])


# --------------------------------------------------------------------------- subscriptions


def subs_kb(subs: list[dict], *, targets: bool = False) -> Markup:
    rows = [
        [
            Btn(
                _f("✖ Unfollow: {title}", title=trim(s.get("title") or s.get("feed_url") or "?", 40)),
                callback_data=f"su:{s['id']}",
            )
        ]
        for s in subs
    ]
    if targets:
        changed = []
        for row, sub in zip(rows, subs):
            changed.append(row)
            target = [Btn(_("📬 Choose a chat"), callback_data=f"ft:{sub['id']}")]
            if sub.get("target_chat_id"):
                target.append(Btn(_("Send here"), callback_data=f"fp:{sub['id']}"))
            changed.append(target)
        rows = changed
    rows.append(menu_row())
    return Markup(rows)


# --------------------------------------------------------------------------- settings


def _target_name(code: str) -> str:
    """'en' -> 'English': the translate-to button shows a language name, never a bare code."""
    from ..translation import LANGUAGES

    return LANGUAGES.get(code, code)


def _onoff(flag: bool) -> str:
    return _("on ✅") if flag else _("off")


def codec_label(code: str) -> str:
    return {"": _("H.264 (plays everywhere)"), "av1": "AV1", "vp9": "VP9"}.get(code, code)


def audio_lang_label(code: str) -> str:
    from ..formats import language_name

    return _("Original") if not code else language_name(code)


def sub_langs_label(value: str) -> str:
    if not value:
        return _("English + original")
    from ..formats import language_name

    return " + ".join(_("original") if p == "orig" else language_name(p) for p in value.split("+"))


def settings_kb(s: Any, effective_quality: int, lang: str = "en", languages: tuple[str, ...] = ("en",)) -> Markup:
    """Simple by default: the five things most people change. Advanced mode adds the rest."""
    mode = _("⚡ Quick") if s.mode == "quick" else _("🎚 Ask")
    adv = bool(getattr(s, "advanced", False))
    rows = [
        [Btn(_f("Mode: {mode}", mode=mode), callback_data="st:mode")],
        [Btn(_f("🎞 Quality: {quality}", quality=height_label(effective_quality)), callback_data="st:q")],
        [
            Btn(_f("🎵 Audio format: {fmt}", fmt=s.audio.upper()), callback_data="st:af"),
            Btn(_f("📄 Send as file: {state}", state=_onoff(s.doc)), callback_data="st:doc"),
        ],
        [Btn(_f("💬 Subtitles: {state}", state=_onoff(s.subs)), callback_data="st:subs")],
    ]
    if len(languages) > 1:
        rows.append([Btn(_f("🌐 Language: {name}", name=LANG_NAMES.get(lang, lang)), callback_data="st:lang")])
    rows.append([Btn(_f("🧪 Advanced: {state}", state=_onoff(adv)), callback_data="st:adv")])
    if adv:
        rows.append(
            [
                Btn(_f("🚫 SponsorBlock: {state}", state=_onoff(s.sb)), callback_data="st:sb"),
                Btn(_f("⌨️ Keyboard: {state}", state=_onoff(getattr(s, "keyboard", True))), callback_data="st:keyboard"),
            ]
        )
        rows.append([Btn(_f("🎞 Codec: {codec}", codec=codec_label(getattr(s, "codec", ""))), callback_data="st:codec")])
        rows.append(
            [
                Btn(
                    _f("🗣 Audio language: {name}", name=audio_lang_label(getattr(s, "audio_lang", ""))),
                    callback_data="st:alang",
                )
            ]
        )
        rows.append(
            [
                Btn(
                    _f("💬 Subtitle languages: {name}", name=sub_langs_label(getattr(s, "sub_langs", ""))),
                    callback_data="st:slang",
                )
            ]
        )
        rows.append(
            [
                Btn(
                    _f("🌐 Translate to: {language}", language=_target_name(getattr(s, "translate_to", "") or lang)),
                    callback_data="st:target",
                )
            ]
        )
        rows.append(
            [Btn(_f("🌐 Site defaults ({n})", n=len(getattr(s, "site_defaults", {}))), callback_data="st:sites")]
        )
    rows.append(menu_row())
    return Markup(rows)


def language_kb(current: str, languages: tuple[str, ...]) -> Markup:
    rows = [
        [Btn(("✓ " if code == current else "") + LANG_NAMES.get(code, code), callback_data=f"st:setl:{code}")]
        for code in languages
    ]
    rows.append([Btn(_("« Back"), callback_data="st:open")])
    return Markup(rows)


def quality_picker_kb(selected: int, max_height: int) -> Markup:
    buttons = []
    for q in QUALITY_STEPS:
        locked = (q == 0 and max_height < 9999) or (q > max_height)
        check = "✓ " if q == selected else ""
        label = ("🔒 " if locked else check) + height_label(q)
        buttons.append(Btn(label, callback_data=f"st:setq:{q}"))
    rows = _rows(buttons, 4)
    rows.append([Btn(_("« Back"), callback_data="st:open")])
    return Markup(rows)


# --------------------------------------------------------------------------- owner (English only)


def admin_kb() -> Markup:
    return Markup([[Btn("🔄 Refresh", callback_data="adm:r")]])


def all_callback_data(markup: Markup) -> list[str]:
    return [
        b.callback_data if isinstance(b.callback_data, str) else b.callback_data.decode()
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data is not None
    ]
