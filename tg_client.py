import asyncio
import re
import urllib.parse
from telethon import TelegramClient, errors
from telethon.tl import functions, types


def parse_proxy(proxy_cfg):
    if not proxy_cfg:
        return None
    if isinstance(proxy_cfg, dict):
        proto = proxy_cfg.get("protocol") or proxy_cfg.get("type") or "socks5"
        host = proxy_cfg.get("host")
        port = proxy_cfg.get("port")
        if not host or not port:
            return None
        user = proxy_cfg.get("username")
        pwd = proxy_cfg.get("password")
        rdns = bool(proxy_cfg.get("rdns", True))
        return (proto, host, int(port), rdns, user, pwd) if user else (proto, host, int(port), rdns)
    if isinstance(proxy_cfg, str):
        u = urllib.parse.urlparse(proxy_cfg.strip())
        if not u.hostname or not u.port:
            return None
        proto = (u.scheme or "socks5").lower()
        user = urllib.parse.unquote(u.username) if u.username else None
        pwd = urllib.parse.unquote(u.password) if u.password else None
        return (proto, u.hostname, int(u.port), True, user, pwd) if user else (proto, u.hostname, int(u.port), True)
    return None


async def create_client(session_path, api_id, api_hash, proxy_cfg=None):
    proxy = parse_proxy(proxy_cfg)
    client = TelegramClient(str(session_path), int(api_id), str(api_hash), proxy=proxy)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError(f"unauthorized session: {session_path}")
    return client


async def get_webapp_init_data(client, bot_username, start_param="", platform="android"):
    bot = await client.get_input_entity(bot_username)
    sp = (start_param or "").strip()
    try:
        res = await client(
            functions.messages.RequestMainWebViewRequest(
                peer=bot,
                bot=bot,
                platform=platform,
                start_param=sp if sp else None,
            )
        )
    except Exception:
        res = await client(
            functions.messages.RequestWebViewRequest(
                peer=bot,
                bot=bot,
                platform=platform,
                url="",
                start_param=sp if sp else None,
            )
        )
    parsed = urllib.parse.urlparse(res.url)
    frag = urllib.parse.parse_qs(parsed.fragment)
    auth_raw = (frag.get("tgWebAppData") or [""])[0]
    if not auth_raw:
        qs = urllib.parse.parse_qs(parsed.query)
        auth_raw = (qs.get("tgWebAppData") or [""])[0]
    if not auth_raw:
        raise RuntimeError("missing tgWebAppData in webview url")
    return auth_raw


async def mute_peer(client, peer):
    try:
        input_peer = await client.get_input_entity(peer)
        await client(
            functions.account.UpdateNotifySettingsRequest(
                peer=types.InputNotifyPeer(peer=input_peer),
                settings=types.InputPeerNotifySettings(
                    mute_until=2147483647,
                    silent=True,
                ),
            )
        )
    except Exception:
        pass


async def join_telegram_url(client, url, mute=True):
    url = (url or "").strip()
    if not url:
        return False

    inv_match = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", url)
    user_match = re.search(r"t\.me/([A-Za-z0-9_]{3,})$", url.split("?")[0].rstrip("/"))

    target_peer = None
    if inv_match:
        inv_hash = inv_match.group(1)
        try:
            updates = await client(functions.messages.ImportChatInviteRequest(inv_hash))
            chats = getattr(updates, "chats", None) or []
            if chats:
                target_peer = chats[0]
        except errors.UserAlreadyParticipantError:
            try:
                info = await client(functions.messages.CheckChatInviteRequest(inv_hash))
                target_peer = getattr(info, "chat", None)
            except Exception:
                pass
        except errors.InviteRequestSentError:
            return True
        except errors.FloodWaitError as fw:
            if fw.seconds <= 30:
                await asyncio.sleep(fw.seconds + 1)
                return await join_telegram_url(client, url, mute=mute)
            raise
        if mute and target_peer is not None:
            await mute_peer(client, target_peer)
        return True

    if user_match:
        uname = user_match.group(1)
        try:
            entity = await client.get_input_entity(uname)
            await client(functions.channels.JoinChannelRequest(entity))
            target_peer = entity
        except errors.UserAlreadyParticipantError:
            target_peer = uname
        except errors.FloodWaitError as fw:
            if fw.seconds <= 30:
                await asyncio.sleep(fw.seconds + 1)
                return await join_telegram_url(client, url, mute=mute)
            raise
        if mute and target_peer is not None:
            await mute_peer(client, target_peer)
        return True

    return False
