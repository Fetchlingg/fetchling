"""Check who can send followed uploads to a group or channel."""

from pyrogram import enums
from pyrogram import errors as tg_errors

from ..errors import UserFacingError
from .ctx import access_lost

ADMIN = {enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER}
GROUPS = {enums.ChatType.GROUP, enums.ChatType.SUPERGROUP}
TARGET_ERRORS = (
    tg_errors.ChannelPrivate,
    tg_errors.ChatAdminRequired,
    tg_errors.ChatRestricted,
    tg_errors.ChatSendAudiosForbidden,
    tg_errors.ChatSendMediaForbidden,
    tg_errors.ChatSendVideosForbidden,
    tg_errors.ChatWriteForbidden,
    tg_errors.PeerIdInvalid,
    tg_errors.UserBannedInChannel,
    tg_errors.UserNotParticipant,
    tg_errors.UsernameInvalid,
    tg_errors.UsernameNotOccupied,
)


class DestinationUnavailable(UserFacingError):
    """The bot can no longer send to a followed feed's chosen chat."""

    def __init__(self):
        super().__init__("cancelled", "delivery chat unavailable")


def targets_enabled(ctx, user):
    mode = getattr(ctx.cfg, "follow_targets", "granted")
    return not access_lost(ctx, user) and (mode == "granted" or (mode == "owner" and user.plan.is_admin))


async def allowed_chat(ctx, user, ref, kind):
    if not targets_enabled(ctx, user):
        return None
    try:
        chat = await ctx.client.get_chat(ref)
        if chat.type not in GROUPS and chat.type != enums.ChatType.CHANNEL:
            return None
        member = await ctx.client.get_chat_member(chat.id, user.id)
        if member.status not in ADMIN:
            return None
        bot = await ctx.client.get_chat_member(chat.id, "me")
    except TARGET_ERRORS:
        return None
    if access_lost(ctx, user):
        return None
    if bot.status == enums.ChatMemberStatus.OWNER:
        return chat
    if chat.type == enums.ChatType.CHANNEL:
        return chat if bot.status in ADMIN and getattr(bot.privileges, "can_post_messages", False) else None
    if bot.status in ADMIN:
        return chat
    if bot.status != enums.ChatMemberStatus.MEMBER:
        return None
    permissions = chat.permissions
    media = "can_send_audios" if kind == "audio" else "can_send_videos"
    if getattr(user.settings, "doc", False):
        media = "can_send_documents"
    return chat if getattr(permissions, media, False) else None
