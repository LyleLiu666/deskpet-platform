"""An app-slot aware USB firmware tool for the supported DeskPet boards."""

import asyncio
from binascii import crc32
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep

from deskpet_platform.device_lock import DeviceLock
from firmware_bundle import (
    BOARDS, LEGACY_ES3C35P_TABLE, OTADATA_BYTES, OTADATA_OFFSET, SECTOR_BYTES,
    TABLE_BYTES, TABLE_OFFSET, check_esp_contents, check_esp_image, load_bundle, sha256,
)
from deskpet_platform.pairing import DEFAULT_CONFIG, DeviceConfig


ERASED = 0xFFFFFFFF
OTA_NEW, OTA_PENDING, OTA_VALID, OTA_INVALID, OTA_ABORTED = range(5)
OTA_RECORD = struct.Struct("<I20sII")


@dataclass(frozen=True)
class OtaEntry:
    sector: int
    sequence: int
    state: int

    @property
    def slot(self):
        return (self.sequence - 1) % 2


def ota_crc(sequence):
    return crc32(struct.pack("<I", sequence), ERASED) & ERASED


def parse_otadata(raw, *, offline, allow_new=False):
    if len(raw) != OTADATA_BYTES:
        raise ValueError("OTA 启动数据读取不完整。")
    entries = []
    for sector in range(2):
        sequence, label, state, checksum = OTA_RECORD.unpack_from(raw, sector * SECTOR_BYTES)
        # Migrated ES3C35P units may use a zero sequence as the unused
        # sector marker. Only accept it with the remaining fields erased.
        if sequence in (0, ERASED) and label == b"\xff" * 20 and state == checksum == ERASED:
            continue
        if (sequence in (0, ERASED) or checksum != ota_crc(sequence)
                or state not in (OTA_NEW, OTA_PENDING, OTA_VALID, OTA_INVALID, OTA_ABORTED, ERASED)):
            raise ValueError("OTA 启动记录校验失败。请先确认可用的运行槽。")
        if state == OTA_PENDING or (state == OTA_NEW and (offline or not allow_new)):
            raise ValueError("有一版固件尚待确认。请先让设备正常启动或完成回滚。")
        entries.append(OtaEntry(sector, sequence, state))
    if offline and not any(entry.state in (OTA_VALID, ERASED) for entry in entries):
        raise ValueError("启动数据没有可确认的运行槽。请连接正常运行的设备。")
    valid = [entry for entry in entries if entry.state in (OTA_VALID, ERASED)]
    if len(valid) == 2 and valid[0].sequence == valid[1].sequence:
        raise ValueError("两份启动记录的序号相同，无法安全确定运行槽。")
    return entries


def ota_sector(sequence, state):
    return OTA_RECORD.pack(sequence, b"\xff" * 20, state, ota_crc(sequence)).ljust(SECTOR_BYTES, b"\xff")


def next_sequence(entries, slot):
    sequence = max((entry.sequence for entry in entries), default=0) + 1
    if (sequence - 1) % 2 != slot:
        sequence += 1
    if sequence >= ERASED:
        raise ValueError("启动记录的序号已用完，请先备份并维护 OTA 数据。")
    return sequence


def choose_active_slot(entries, online, allow_scheduled=False):
    if online is not None:
        active, selected = online.get("active_slot"), online.get("boot_slot")
        if active not in ("app0", "app1") or selected not in ("app0", "app1"):
            raise ValueError("设备未能报告可核对的运行槽和启动槽。")
        if online.get("ota_state") not in ("valid", "unknown", "undefined"):
            raise ValueError("当前应用仍在验证或状态异常，先完成启动或回滚。")
        if active != selected and not allow_scheduled:
            raise ValueError(f"运行槽 {active} 与下次启动槽 {selected} 不同。核对后用 --allow-scheduled 确认。")
        return int(active[-1])
    valid = [entry for entry in entries if entry.state in (OTA_VALID, ERASED)]
    if not valid:
        raise ValueError("离线模式无法确认运行槽。")
    return max(valid, key=lambda entry: entry.sequence).slot


@dataclass(frozen=True)
class Hardware:
    mac: str
    chip: str
    flash_bytes: int


class Esptool:
    def __init__(self, port, directory, *, python=sys.executable, reset="default_reset", baud=460800, chip_hint=None):
        self.port, self.directory, self.python, self.reset, self.baud = port, Path(directory), python, reset, baud
        self.hardware = None
        self.chip_hint = chip_hint if chip_hint in ("esp32", "esp32s3") else "auto"

    def _command(self, *args, after="no_reset", baud=None):
        chip = self.hardware.chip if self.hardware is not None else self.chip_hint
        command = [str(self.python), "-m", "esptool", "--port", self.port, "--chip", chip,
                   "--baud", str(baud or self.baud), "--before", self.reset, "--after", after, *args]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=240)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("USB 刷机命令超过等待时间。") from error
        if result.returncode:
            lines = (result.stderr or result.stdout).strip().splitlines()
            detail = next((line.strip() for line in reversed(lines) if "fatal error" in line.lower()),
                          lines[-1].strip() if lines else f"exit {result.returncode}")
            raise RuntimeError(f"USB 刷机命令失败。{detail}")
        return result.stdout

    def probe(self, *, after="no_reset"):
        try:
            output = self._command("flash_id", baud=115200, after=after)
        except RuntimeError:
            sleep(.5)
            output = self._command("flash_id", baud=115200, after=after)
        model = re.search(r"^Chip is (ESP32[^\s,(]*)", output, re.M)
        found = set(re.findall(r"^MAC:\s*([0-9a-f:]{17})", output, re.M | re.I))
        capacity = re.search(r"Detected flash size:\s*(\d+)\s*MB", output, re.I)
        if len(found) != 1 or not model or not capacity:
            raise ValueError("无法从 USB 核对板子的芯片、MAC 和 Flash 容量。")
        if model[1] == "ESP32-S3":
            chip = "esp32s3"
        elif model[1] == "ESP32" or model[1].startswith(
            ("ESP32-D0WD", "ESP32-D2WD", "ESP32-PICO", "ESP32-S0WD", "ESP32-U4WDH")
        ):
            chip = "esp32"
        else:
            raise ValueError("USB 芯片不是受支持的 ESP32 或 ESP32-S3。")
        observation = Hardware(found.pop().lower(), chip, int(capacity[1]) * 1024 * 1024)
        if self.hardware is not None and observation != self.hardware:
            raise ValueError("串口上的硬件与之前的识别结果不同。")
        self.hardware = observation
        return observation

    def read(self, offset, size):
        output = self.directory / "read.bin"
        rates = (115200,) if size <= 0x8000 else (self.baud, 115200)
        for index, baud in enumerate(rates):
            output.unlink(missing_ok=True)
            try:
                self._command("read_flash", hex(offset), hex(size), str(output), baud=baud)
                break
            except RuntimeError:
                if index == len(rates) - 1:
                    raise
        data = output.read_bytes()
        if len(data) != size:
            raise ValueError("Flash 读取结果长度不符。")
        return data

    def write(self, offset, data):
        self.probe()
        image = self.directory / "write.bin"
        image.write_bytes(data)
        self._command("write_flash", "--flash_mode", "keep", "--flash_size", "keep",
                      "--flash_freq", "keep", hex(offset), str(image))
        self._command("verify_flash", "--flash_mode", "keep", "--flash_size", "keep",
                      "--flash_freq", "keep", hex(offset), str(image))

    def matches(self, offset, data):
        image = self.directory / "compare.bin"
        image.write_bytes(data)
        try:
            self._command("verify_flash", "--flash_mode", "keep", "--flash_size", "keep",
                          "--flash_freq", "keep", hex(offset), str(image))
        except RuntimeError:
            return False
        return True

    def restart(self):
        try:
            self._command("read_mac", after="hard_reset", baud=115200)
        except RuntimeError:
            sleep(.5)
            self._command("read_mac", after="hard_reset", baud=115200)


def identify_layout(hardware, raw):
    candidates = [
        board for board in BOARDS.values()
        if (board.chip, board.flash_bytes) == (hardware.chip, hardware.flash_bytes)
    ]
    digest = sha256(raw)
    if len(raw) == TABLE_BYTES and raw == b"\xff" * TABLE_BYTES:
        return "blank", candidates
    if hardware.chip == "esp32s3" and digest == LEGACY_ES3C35P_TABLE:
        return "legacy_partition_table", []
    matched = [board for board in candidates if board.partition_sha256 == digest]
    if len(matched) > 1:
        return "ambiguous", matched
    return ("recognized" if matched else "unknown_partition_table"), matched


def _durable_file(path, data):
    with path.open("xb") as stream:
        os.chmod(path, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def store_backup_image(directory, name, data):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / name
    if not destination.exists():
        with TemporaryDirectory(dir=directory) as scratch:
            pending = Path(scratch) / name
            _durable_file(pending, data)
            os.replace(pending, destination)
    if destination.read_bytes() != data:
        raise ValueError("本地回退镜像校验失败。")
    return destination


def write_backup(directory, metadata, app=None):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if app is not None:
        digest = sha256(app)
        name = f"app0-{digest}.bin"
        store_backup_image(directory, name, app)
        metadata = {**metadata, "file": name, "sha256": digest}
    with TemporaryDirectory(dir=directory) as scratch:
        pending = Path(scratch) / "previous.json"
        _durable_file(pending, (json.dumps(metadata, sort_keys=True) + "\n").encode())
        os.replace(pending, directory / "previous.json")


def protect_active(flash, entries, protected):
    # Establish a verified return slot before changing the other application
    # or the next boot selection. Even a power loss leaves a working choice.
    latest = max(entries, key=lambda entry: entry.sequence, default=None)
    if latest is not None and latest.slot == protected and latest.state == OTA_VALID:
        return latest
    good = [entry for entry in entries if entry.slot == protected and entry.state == OTA_VALID]
    if good:
        sector = 1 - max(good, key=lambda entry: entry.sequence).sector
    else:
        sector = min(range(2), key=lambda index: next(
            (entry.sequence for entry in entries if entry.sector == index), 0))
    anchor = OtaEntry(sector, next_sequence(entries, protected), OTA_VALID)
    flash.write(OTADATA_OFFSET + anchor.sector * SECTOR_BYTES, ota_sector(anchor.sequence, OTA_VALID))
    return anchor


def select_dual(flash, entries, anchor, target, state):
    new_sequence = next_sequence([*entries, anchor], target)
    flash.write(OTADATA_OFFSET + (1 - anchor.sector) * SECTOR_BYTES, ota_sector(new_sequence, state))


def _online_match(layout, hardware, online, *, board_confirmed=False):
    if online is None:
        return
    reported_board = online.get("board", layout.board if board_confirmed else None)
    if (online.get("mac") != hardware.mac or reported_board != layout.board
            or online.get("chip") != layout.chip or online.get("partition_id") != layout.partition_id):
        raise ValueError("在线设备信息与 USB 硬件或分区表不一致。")


def _read_old_app(flash, layout, slot, *, entire=False):
    _, offset, capacity = layout.app_slots[slot]
    app = flash.read(offset, capacity if entire else 24)
    validator = check_esp_contents if entire else check_esp_image
    validator(app, layout.chip_id, capacity)
    return app


def single_backup(directory, layout, mac):
    try:
        saved = json.loads((directory / "previous.json").read_text())
    except FileNotFoundError as error:
        raise ValueError("本机没有这块板的回退记录。") from error
    if saved.get("board") != layout.board or saved.get("mac") != mac:
        raise ValueError("回退记录与设备不符。")
    name, digest = saved.get("file"), saved.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or name != f"app0-{digest}.bin":
        raise ValueError("回退记录的文件名或校验信息无效。")
    app = (directory / name).read_bytes()
    check_esp_contents(app, layout.chip_id, layout.app_slots[0][2])
    if sha256(app) != digest:
        raise ValueError("回退应用镜像校验失败。")
    return app


def backup_single_current(flash, directory, layout, mac):
    # A previous interrupted upgrade can have saved the correct old image.
    # Reuse it only when the chip verifies those exact bytes at the app offset.
    try:
        previous = single_backup(directory, layout, mac)
    except (OSError, ValueError):
        previous = None
    if previous is not None and flash.matches(layout.app_slots[0][1], previous):
        return previous
    return _read_old_app(flash, layout, 0, entire=True)


def operate(flash, action, *, bundle=None, online=None, board=None, confirm_board=None,
            confirm=None, allow_scheduled=False, state_directory=None):
    hardware = flash.probe()
    if online is not None and online.get("mac") != hardware.mac:
        raise ValueError("已配对设备与 USB 上的 MAC 不一致。")
    raw = flash.read(TABLE_OFFSET, TABLE_BYTES)
    status, candidates = identify_layout(hardware, raw)
    result = {"status": status, "mac": hardware.mac, "chip": hardware.chip,
              "flash_bytes": hardware.flash_bytes, "partition_sha256": sha256(raw),
              "candidate_boards": [layout.board for layout in candidates]}
    board_confirmed = False
    if status == "ambiguous":
        reported = online.get("board") if online else None
        if reported:
            if reported not in result["candidate_boards"]:
                raise ValueError("在线设备板型与分区候选不一致。")
            layout = BOARDS[reported]
        elif action == "identify":
            return result
        elif board == confirm_board and board in result["candidate_boards"] and bundle and bundle.layout.board == board:
            layout = bundle.layout
            board_confirmed = True
        else:
            raise ValueError("多个板型共用分区。查看丝印并使用 --board 和 --confirm-board 确认固件所属板型。")
        status = result["status"] = "recognized"
    elif status == "recognized":
        layout, = candidates
    if status == "recognized":
        if any(choice is not None and choice != layout.board for choice in (board, confirm_board)):
            raise ValueError("显式选择的板型与设备不一致。")
        _online_match(layout, hardware, online, board_confirmed=board_confirmed)
        result.update(board=layout.board, profiles=sorted(layout.profiles), device_info=online)
        if layout.dual_ota and bundle is not None and bundle.layout == layout:
            result["bootloader_rollback"] = (
                sha256(flash.read(layout.bootloader_offset, bundle.bootloader_bytes)) == bundle.bootloader_hash
            )
    if action == "identify":
        return result
    if confirm != hardware.mac:
        raise ValueError(f"确认目标板的 MAC 后使用 --confirm {hardware.mac}。")
    if action == "factory":
        if status != "blank" or bundle is None or bundle.kind != "factory":
            raise ValueError("首刷需要空白板及对应的 factory 包。")
        if board != confirm_board or board not in result["candidate_boards"] or bundle.layout.board != board:
            raise ValueError("查看硬件丝印后，用 --board 和 --confirm-board 明确选择同一板型。")
        layout = bundle.layout
        offsets = {"bootloader": layout.bootloader_offset, "partition_table": TABLE_OFFSET,
                   "otadata": OTADATA_OFFSET, "app": layout.app_slots[0][1]}
        for role, data in bundle.images.items():
            size = ((len(data) + SECTOR_BYTES - 1) // SECTOR_BYTES) * SECTOR_BYTES
            if flash.read(offsets[role], size) != b"\xff" * size:
                raise ValueError("首刷目标区域已有数据，停止写入。")
        for role in ("bootloader", "partition_table", "otadata", "app"):
            flash.write(offsets[role], bundle.images[role])
        return {**result, "status": "written", "board": layout.board, "profile": bundle.profile}
    if status == "legacy_partition_table":
        raise ValueError("此 ES3C35P 仍用旧 3 MiB 双槽布局。请先备份并执行专用分区迁移。")
    if status != "recognized":
        raise ValueError("分区表与已支持的板型不符，停止写入。")
    if bundle is not None and bundle.layout != layout:
        raise ValueError("固件归档属于另一种板型。")
    backup = state_directory / hardware.mac.replace(":", "")
    if action == "bootloader-upgrade":
        if not layout.dual_ota or bundle is None or bundle.kind != action:
            raise ValueError("引导程序升级需要对应的 bootloader-upgrade 包。")
        if result.get("bootloader_rollback"):
            return {**result, "status": "already_current"}
        entries = parse_otadata(
            flash.read(OTADATA_OFFSET, OTADATA_BYTES), offline=online is None,
            allow_new=bool(online and online.get("active_slot") != online.get("boot_slot")),
        )
        active = choose_active_slot(entries, online, allow_scheduled)
        _read_old_app(flash, layout, active)
        previous = flash.read(layout.bootloader_offset, TABLE_OFFSET - layout.bootloader_offset)
        boot_backup = store_backup_image(backup, f"bootloader-{sha256(previous)}.bin", previous)
        flash.write(layout.bootloader_offset, bundle.images["bootloader"])
        return {**result, "status": "written", "bootloader_rollback": True, "backup": str(boot_backup)}
    if action == "upgrade" and (bundle is None or bundle.kind != "upgrade"):
        raise ValueError("应用升级需要 upgrade 包。")
    if action not in ("upgrade", "rollback"):
        raise ValueError("未知刷机操作。")
    if layout.dual_ota:
        if bundle is None or not result.get("bootloader_rollback"):
            raise ValueError("尚未验证自动回滚引导程序。先使用对应的 bootloader-upgrade 包。")
        entries = parse_otadata(
            flash.read(OTADATA_OFFSET, OTADATA_BYTES), offline=online is None,
            allow_new=bool(online and online.get("active_slot") != online.get("boot_slot")),
        )
        active = choose_active_slot(entries, online, allow_scheduled)
    else:
        entries, active = [], 0
    if action == "upgrade" or layout.dual_ota:
        _read_old_app(flash, layout, active)
    if action == "upgrade":
        target = 1 - active if layout.dual_ota else 0
        metadata = {"board": layout.board, "active_slot": active, "mac": hardware.mac}
        app = None if layout.dual_ota else backup_single_current(flash, backup, layout, hardware.mac)
        write_backup(backup, metadata, app)
        if layout.dual_ota:
            anchor = protect_active(flash, entries, active)
        flash.write(layout.app_slots[target][1], bundle.images["app"])
        if layout.dual_ota:
            select_dual(flash, entries, anchor, target, OTA_NEW)
        return {**result, "status": "written", "profile": bundle.profile, "target_slot": f"app{target}"}
    if not layout.dual_ota:
        app = single_backup(backup, layout, hardware.mac)
        flash.write(layout.app_slots[0][1], app)
        return {**result, "status": "written", "target_slot": "app0"}
    try:
        saved = json.loads((backup / "previous.json").read_text())
    except FileNotFoundError as error:
        raise ValueError("本机没有这块板的回退记录。") from error
    if saved.get("board") != layout.board or saved.get("mac") != hardware.mac:
        raise ValueError("回退记录与设备不符。")
    protected = saved.get("active_slot")
    if type(protected) is not int or protected not in (0, 1):
        raise ValueError("本机记录没有可回退的应用槽。")
    if protected == active:
        return {**result, "status": "already_rolled_back", "target_slot": f"app{active}"}
    _read_old_app(flash, layout, protected)
    anchor = protect_active(flash, entries, active)
    select_dual(flash, entries, anchor, protected, OTA_VALID)
    return {**result, "status": "written", "target_slot": f"app{protected}"}


async def online_info(path):
    from deskpet_platform.channel import AckTimeout
    from deskpet_platform.client import Client
    from deskpet_platform.device_lock import DeviceBusyError
    from deskpet_platform.notifications import request_worker_yield

    try:
        config = DeviceConfig.load(path)
    except FileNotFoundError:
        return None
    try:
        async with asyncio.timeout(15):
            while True:
                try:
                    async with Client(config) as client:
                        info = await client.device_info()
                        return {**info, "mac": config.identity} if info is not None else None
                except DeviceBusyError:
                    if not request_worker_yield(path):
                        raise
                    await asyncio.sleep(.25)
    except (AckTimeout, OSError, TimeoutError):
        return None


def add_arguments(parser):
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("operation", choices=("identify", "factory", "bootloader-upgrade", "upgrade", "rollback"))
    parser.add_argument("--port", required=True)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--board", choices=BOARDS)
    parser.add_argument("--confirm-board", choices=BOARDS)
    parser.add_argument("--confirm", help="The MAC address returned by identify")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--allow-scheduled", action="store_true")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--esptool-python", default=sys.executable)
    parser.add_argument("--reset", choices=("default_reset", "usb_reset", "no_reset"), default="default_reset")
    parser.add_argument("--baud", type=int, default=460800)


def run(args):
    from zipfile import BadZipFile
    try:
        bundle = load_bundle(args.bundle) if args.bundle else None
    except FileNotFoundError as error:
        raise ValueError("找不到指定的固件归档。") from error
    except BadZipFile as error:
        raise ValueError("固件归档不是完整的 ZIP。") from error
    online = None if args.offline else asyncio.run(online_info(args.config))
    state = args.state_dir or args.config.parent / "firmware-backups"
    with TemporaryDirectory(prefix="deskpet-usb-") as directory:
        flash = Esptool(args.port, directory, python=args.esptool_python, reset=args.reset, baud=args.baud,
                        chip_hint=online.get("chip") if online else None)
        # Unknown ports are probed with a return to normal boot before
        # attempting a lock. An occupied device must never be left in ROM.
        identity = online["mac"] if online is not None else args.confirm
        if identity is None:
            identity = flash.probe(after="hard_reset").mac
        with DeviceLock(identity):
            try:
                result = operate(flash, args.operation, bundle=bundle, online=online, board=args.board,
                                 confirm_board=args.confirm_board, confirm=args.confirm,
                                 allow_scheduled=args.allow_scheduled, state_directory=state)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                try:
                    flash.restart()
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
                raise
            flash.restart()
            return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    try:
        print(json.dumps(run(parser.parse_args()), ensure_ascii=False))
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"刷机操作失败：{error}\n")
