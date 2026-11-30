"""Authenticated, bounded file transfer to the paired board's storage card."""
import asyncio
from contextlib import suppress
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import math
from pathlib import Path
import re
import secrets
import shutil
import socket
import tempfile
import threading
import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from .channel import AckTimeout, CommandRejected, DeviceError

MAX_FILE_BYTES = 128 * 1024 * 1024
BACKGROUND_RECEIPT_GRACE = 60
MUSIC_DIRECTORIES = ("music/", "media/")


def transfer_timeout(size, *, background):
    # A busy board can write considerably more slowly than it reads HTTP.
    bytes_per_second = (8 if background else 48) * 1024
    return max(300, 60 + math.ceil(size / bytes_per_second))


def validate_music_path(path):
    if not isinstance(path, str) or not path.startswith(MUSIC_DIRECTORIES):
        raise ValueError("请指定 music/ 或 media/ 下的 MP3 或 FLAC 文件。")
    name = path[6:]
    try:
        length = len(name.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("歌曲名须使用有效的 UTF-8 字符。") from error
    if (not 1 <= length <= 120 or name.startswith(".") or not name.lower().endswith((".mp3", ".flac"))
            or any(ord(char) < 32 or ord(char) == 127 or char in '/\\<>:"|?*' for char in name)):
        raise ValueError("歌曲名须为有效的 MP3 或 FLAC 文件名，最长 120 字节。")


def voice_asset_path(path):
    return isinstance(path, str) and (path == "DeskPet/wake_model.bin" or
                                     re.fullmatch(r"roles/[A-Za-z0-9_-]{1,48}/persona[.]json", path) is not None)


def validate_path(path):
    if voice_asset_path(path):
        return
    if isinstance(path, str) and path.startswith(MUSIC_DIRECTORIES):
        return validate_music_path(path)
    if not isinstance(path, str) or len(path) > 110 or not path.startswith(("roles/", "desk/", "photos/", "themes/", "wallpapers/")):
        raise ValueError("储存卡路径无效。")
    if any(not part or part.startswith(".") or part.lower().endswith((".upload", ".previous", ".removing")) or
           not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
           for part in path.split("/")):
        raise ValueError("储存卡路径无效。")


def file_info(source):
    size = crc = 0
    with source.open("rb") as stream:
        while chunk := stream.read(256 * 1024):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise ValueError("文件超过 128 MiB 限制。")
            crc = zlib.crc32(chunk, crc)
    if not size:
        raise ValueError("不能传输空文件。")
    return size, crc


class CardRelay:
    def __init__(self, device_ip, encrypted):
        self.device_ip = device_ip
        self.encrypted = encrypted
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.served = False
        self.closed = False
        self.connection = None

    def start(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((self.device_ip, 9))
            host = probe.getsockname()[0]
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                with relay.lock:
                    permitted = (self.client_address[0] == relay.device_ip and
                                 self.path == "/" + relay.token and not relay.served and not relay.closed)
                    if permitted:
                        relay.served = True
                        relay.connection = self.connection
                if not permitted:
                    self.send_error(404)
                    return
                try:
                    self.connection.settimeout(30)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(relay.encrypted.stat().st_size))
                    self.end_headers()
                    with relay.encrypted.open("rb") as stream:
                        # sendall times out on an entire chunk. Keep chunks small
                        # so a slow TF card can still make steady progress.
                        shutil.copyfileobj(stream, self.wfile, length=8 * 1024)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://{host}:{self.server.server_port}/{self.token}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def close(self):
        with self.lock:
            self.closed = True
            if self.connection is not None:
                with suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def encrypt_file(source, destination, key, iv, path, size, crc):
    derived = hmac.new(key, b"desk-card-v1/key", hashlib.sha256).digest()
    encryptor = Cipher(algorithms.AES(derived), modes.GCM(iv)).encryptor()
    encryptor.authenticate_additional_data(f"desk-card-v1\n{path}\n{size}\n{crc:08x}".encode("utf-8"))
    digest, actual_size, actual_crc = hashlib.sha256(), 0, 0
    with source.open("rb") as input_file, destination.open("wb") as output_file:
        while chunk := input_file.read(256 * 1024):
            digest.update(chunk)
            actual_size += len(chunk)
            actual_crc = zlib.crc32(chunk, actual_crc)
            output_file.write(encryptor.update(chunk))
        output_file.write(encryptor.finalize())
        output_file.write(encryptor.tag)
    if actual_size != size or actual_crc != crc:
        raise ValueError("文件在传输准备期间发生变化，请重试。")
    return digest.hexdigest()


async def wait_for_fetch(channel, fields, resume, accepted):
    async def reconnect(previous):
        # This task is cancelled by the transfer deadline. Keep the original
        # relay alive while discovery or the control handshake is transiently unavailable.
        delay = 1
        while True:
            try:
                return await resume(previous)
            except (AckTimeout, OSError):
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5)

    if resume:
        # This ID is independent of a control connection's epoch and sequence.
        status_fields = {"transfer_id": secrets.token_hex(16)}
        fields = {**fields, **status_fields}
    else:
        status_fields = {}
    kind, request = "card_fetch", {"background": True, **fields}
    interrupted = None
    while True:
        try:
            result = await channel.send(kind, **request)
        except CommandRejected as error:
            if interrupted is not None and error.code == "unknown_card_transfer":
                if accepted.is_set():
                    raise
                raise interrupted from error
            if not resume or error.code != "handshake_required":
                raise
            channel.online = False
            channel = await reconnect(channel)
            # The board rejects an expired epoch before dispatch. Resend only
            # a command it explicitly rejected; an ambiguous send polls by ID.
            continue
        except (DeviceError, OSError) as error:
            disconnected = isinstance(error, (AckTimeout, OSError)) or str(error) == "handshake_required"
            if not resume or not disconnected or channel.online:
                raise
            interrupted = error
            channel = await reconnect(channel)
            kind, request = "card_fetch_status", status_fields
            continue
        interrupted = None
        if result.get("transfer_status") != "pending":
            return result
        accepted.set()
        if not status_fields:
            status_fields = {"operation": result["seq"]}
        kind, request = "card_fetch_status", status_fields
        # The board continues writing between polls.
        await asyncio.sleep(1)


async def wait_for_background_fetch(channel, fields, resume, relay, deadline):
    loop = asyncio.get_running_loop()
    if deadline <= loop.time():
        raise DeviceError("card_transfer_unconfirmed")
    accepted = asyncio.Event()
    fetch = asyncio.create_task(wait_for_fetch(channel, fields, resume, accepted))
    try:
        _, pending = await asyncio.wait({fetch}, timeout=max(0, deadline - loop.time()))
        if pending:
            # Preserve both the authenticated receipt and its one-use HTTP
            # connection while the board finishes an accepted transfer.
            if accepted.is_set() and relay.served:
                hard_deadline = deadline + BACKGROUND_RECEIPT_GRACE
                await asyncio.wait({fetch}, timeout=max(0, hard_deadline - loop.time()))
            if not fetch.done():
                raise DeviceError("card_transfer_unconfirmed")
        return fetch.result()
    finally:
        if not fetch.done():
            fetch.cancel()
        await asyncio.gather(fetch, return_exceptions=True)


async def upload_file(channel, device_ip, key, path, source, *, expected_sha256=None, background=False, resume=None):
    validate_path(path)
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("设备配对凭据不可用。")
    source = Path(source)
    size, crc = await asyncio.to_thread(file_info, source)
    timeout = transfer_timeout(size, background=background)
    iv = secrets.token_bytes(12)

    async def resume_fetch(previous):
        nonlocal channel, device_ip
        channel = await resume(previous)
        device_ip = channel.transport.peer_address or device_ip
        return channel

    with tempfile.TemporaryDirectory(prefix="deskpet-card-") as directory:
        encrypted = Path(directory) / "payload"
        actual_sha256 = await asyncio.to_thread(encrypt_file, source, encrypted, key, iv, path, size, crc)
        if expected_sha256 is not None and not hmac.compare_digest(actual_sha256, expected_sha256):
            raise ValueError("角色文件自检查后已变化，请重新安装。")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        # Each HTTP retry uses a fresh one-use address, as in the reference controller.
        for attempt in range(3):
            relay = CardRelay(device_ip, encrypted).start()
            retry_delay = 0
            try:
                fields = dict(path=path, bytes=size, crc32=crc, iv=iv.hex(), url=relay.url)
                if background:
                    result = await wait_for_background_fetch(
                        channel, fields, resume_fetch if resume else None, relay, deadline
                    )
                else:
                    result = await channel.send("card_fetch", timeout=timeout, **fields)
                if result.get("stored") is not True or (not relay.served and result.get("unchanged") is not True):
                    raise RuntimeError("设备未确认储存卡文件已写入。")
                break
            except CommandRejected as error:
                # The board explicitly reports this only when no worker was
                # started, so no write can still be running behind the retry.
                worker_unavailable = (background and error.code == "card_transfer_failed" and
                                      error.stage == "worker_start")
                # Legacy asynchronous firmware reports an unscheduled or
                # finished failure under the same code, with no stage field.
                # An absent reply remains unconfirmed and is handled above.
                legacy_failed = (background and resume is None and error.code == "card_transfer_failed"
                                 and error.stage is None)
                if (attempt == 2 or (background and deadline <= loop.time()) or
                        not (worker_unavailable or legacy_failed) and
                        error.stage not in ("http_open", "http_headers", "http_body", "http_tag")):
                    raise
                if worker_unavailable:
                    retry_delay = min(3 * (attempt + 1), max(0, deadline - loop.time()))
            finally:
                await asyncio.to_thread(relay.close)
            if retry_delay:
                await asyncio.sleep(retry_delay)
    return {"path": path, "bytes": size, "crc32": f"{crc:08x}",
            "unchanged": result.get("unchanged") is True}


async def upload_usb(channel, path, source, *, expected_sha256=None):
    validate_path(path)
    source = Path(source)
    size, crc = await asyncio.to_thread(file_info, source)
    result = await channel.send("card_usb_begin", path=path, bytes=size, crc32=crc, timeout=300)
    unchanged = result.get("unchanged") is True
    if not unchanged:
        offset, digest = 0, hashlib.sha256()
        try:
            with source.open("rb") as stream:
                while block := stream.read(384):
                    result = await channel.send("card_usb_chunk", offset=offset, data=block.hex())
                    offset += len(block)
                    digest.update(block)
                    if result.get("offset") != offset:
                        raise RuntimeError("小板储存卡写入位置不符。")
            if expected_sha256 is not None and not hmac.compare_digest(digest.hexdigest(), expected_sha256):
                raise ValueError("角色文件自检查后已变化，请重新安装。")
            result = await channel.send("card_usb_commit", timeout=300)
            if result.get("stored") is not True:
                raise RuntimeError("设备未确认储存卡文件已写入。")
        except BaseException:
            if channel.online:
                with suppress(OSError, RuntimeError):
                    await channel.send("card_usb_abort")
            raise
    return {"path": path, "bytes": size, "crc32": f"{crc:08x}", "unchanged": unchanged}
