"""The supported board layouts and integrity checks for firmware bundles."""

from dataclasses import dataclass
from functools import reduce
import hashlib
import json
from operator import xor
from pathlib import Path
import re
import struct
from zipfile import ZipFile


TABLE_OFFSET = 0x8000
TABLE_BYTES = 0xC00
OTADATA_OFFSET = 0xE000
OTADATA_BYTES = 0x2000
SECTOR_BYTES = 0x1000
FILES = {"app": "firmware.bin", "bootloader": "bootloader.bin",
         "partition_table": "partitions.bin", "otadata": "boot_app0.bin"}
LEGACY_ES3C35P_TABLE = "ace02503447d0f470692e65fa76002f2d77a92dc81cd3813d8aa66718d716da9"


@dataclass(frozen=True)
class BoardLayout:
    board: str
    chip: str
    chip_id: int
    flash_bytes: int
    partition_id: str
    partition_sha256: str
    bootloader_offset: int
    app_slots: tuple[tuple[str, int, int], ...]
    preserve_regions: tuple[str, ...]
    profiles: dict[str, tuple[str, ...]]

    allow_unmarked_app: bool = False

    @property
    def dual_ota(self):
        return len(self.app_slots) == 2


def load_layout(path):
    spec = json.loads(path.read_text())
    if spec["board"] != path.stem:
        raise ValueError(f"板型与文件名不符 {path}")
    slots = tuple((name, offset, size) for name, (kind, _, offset, size)
                  in spec["partitions"].items() if kind == 0)
    return BoardLayout(
        spec["board"], spec["chip"], spec["chip_id"], spec["flash_bytes"],
        spec["partition_id"], spec["partition_sha256"], spec["bootloader_offset"], slots,
        tuple(spec["preserve_regions"]), {k: tuple(v) for k, v in spec["profiles"].items()},
        spec.get("allow_unmarked_app", False),
    )


BOARDS = {path.stem: load_layout(path)
          for path in sorted((Path(__file__).resolve().parents[1] / "boards").glob("*.json"))}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def check_app_board(data, board, allow_unmarked):
    prefix = b"DeskPetBoard="
    start = data.find(prefix)
    if start == -1 and allow_unmarked:
        return
    expected = prefix + board.encode("ascii") + b"\0"
    if start == -1 or not data.startswith(expected, start) or data.find(prefix, start+1) != -1:
        raise ValueError("应用镜像内的板型身份与目标板不符。")


def check_esp_image(data, chip_id, max_size):
    if not 24 <= len(data) <= max_size or data[0] != 0xE9 or int.from_bytes(data[12:14], "little") != chip_id:
        raise ValueError("固件头中的芯片型号或镜像尺寸与目标分区不符。")


def check_esp_contents(data, chip_id, max_size):
    check_esp_image(data, chip_id, max_size)
    cursor, checksum = 24, 0xEF
    if not 1 <= data[1] <= 16 or data[23] not in (0, 1):
        raise ValueError("固件段数或尾部校验格式无效。")
    view = memoryview(data)
    for _ in range(data[1]):
        if cursor + 8 > len(data):
            raise ValueError("固件段头不完整。")
        size = struct.unpack_from("<I", data, cursor + 4)[0]
        cursor += 8
        if size > len(data) - cursor:
            raise ValueError("固件段内容不完整。")
        checksum = reduce(xor, view[cursor:cursor + size], checksum)
        cursor += size
    checksum_at = cursor | 15
    if checksum_at >= len(data) or data[checksum_at] != checksum:
        raise ValueError("固件内部校验失败。")
    end = checksum_at + 1
    if data[23] and hashlib.sha256(view[:end]).digest() != data[end:end + 32]:
        raise ValueError("固件内部 SHA-256 校验失败。")


@dataclass(frozen=True)
class Bundle:
    layout: BoardLayout
    profile: str
    version: str
    kind: str
    bootloader_bytes: int
    bootloader_hash: str
    images: dict[str, bytes]


def _contents(archive, name, maximum):
    if archive.getinfo(name).file_size > maximum:
        raise ValueError(f"归档成员超出允许尺寸。{name}")
    return archive.read(name)


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("归档清单含重复字段。")
    return result


def load_bundle(path: Path) -> Bundle:
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("归档含重复文件名。")
        try:
            raw_manifest = _contents(archive, "manifest.json", 16384)
            manifest = json.loads(raw_manifest, object_pairs_hook=_unique_object)
            if manifest["schema"] != 1 or type(manifest["schema"]) is not int:
                raise ValueError("固件归档版本不受支持。")
            layout = BOARDS[manifest["board"]]
            profile, version, kind = manifest["profile"], manifest["version"], manifest["kind"]
            roles = {"factory": tuple(FILES), "upgrade": ("app",),
                     "bootloader-upgrade": ("bootloader",)}[kind]
            if kind == "bootloader-upgrade" and not layout.dual_ota:
                raise ValueError("该板型使用单应用槽，没有独立引导程序升级包。")
            if (manifest["chip"] != layout.chip or manifest["flash_bytes"] != layout.flash_bytes
                    or manifest["modules"] != list(layout.profiles[profile])
                    or manifest["ota_strategy"] != ("dual_ota" if layout.dual_ota else "single_app")
                    or manifest["preserve_regions"] != list(layout.preserve_regions)
                    or not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[\w.-]+)?", version)
                    or not re.fullmatch(r"[0-9a-f]{40}", manifest["build_revision"])):
                raise ValueError("归档的板型、Profile 或构建资料不符。")
            if manifest["partition_table"] != {
                "id": layout.partition_id, "flash_offset": hex(TABLE_OFFSET),
                "bytes": TABLE_BYTES, "sha256": layout.partition_sha256,
            }:
                raise ValueError("归档要求的分区表与已支持的布局不符。")
            if manifest["app_slots"] != [
                {"name": name, "flash_offset": hex(offset), "max_bytes": size}
                for name, offset, size in layout.app_slots
            ]:
                raise ValueError("归档应用槽布局不符。")
            bootloader = manifest["bootloader"]
            boot_size, boot_hash = bootloader["bytes"], bootloader["sha256"]
            if (bootloader["flash_offset"] != hex(layout.bootloader_offset)
                    or bootloader["rollback_capable"] is not layout.dual_ota
                    or type(boot_size) is not int or not 24 <= boot_size <= TABLE_OFFSET - layout.bootloader_offset
                    or not valid_digest(boot_hash)):
                raise ValueError("引导程序的尺寸或完整性信息无效。")
            records = manifest["images"]
            allowed_names = {"manifest.json", "SHA256SUMS", "README.md", *(FILES[role] for role in roles)}
            if set(names) != allowed_names or {record["role"] for record in records} != set(roles) or len(records) != len(roles):
                raise ValueError("固件归档的写入成员不符。")
            images = {}
            checksums = {}
            offsets = {"app": layout.app_slots[0][1], "bootloader": layout.bootloader_offset,
                       "partition_table": TABLE_OFFSET, "otadata": OTADATA_OFFSET}
            sizes = {"app": layout.app_slots[0][2], "bootloader": boot_size,
                     "partition_table": TABLE_BYTES, "otadata": OTADATA_BYTES}
            for record in records:
                role = record["role"]
                name = FILES[role]
                offset = None if kind == "upgrade" and layout.dual_ota else hex(offsets[role])
                if record["file"] != name or record.get("flash_offset") != offset:
                    raise ValueError("归档成员的写入地址无效。")
                data = _contents(archive, name, sizes[role])
                digest = sha256(data)
                if record["bytes"] != len(data) or record["sha256"] != digest:
                    raise ValueError(f"归档成员校验失败。{name}")
                if role in ("app", "bootloader"):
                    check_esp_contents(data, layout.chip_id, sizes[role])
                if role == "app":
                    check_app_board(data, layout.board, layout.allow_unmarked_app)
                if role == "bootloader" and (len(data) != boot_size or digest != boot_hash):
                    raise ValueError("引导程序与归档清单不符。")
                if role == "partition_table" and digest != layout.partition_sha256:
                    raise ValueError("分区表文件与归档清单不符。")
                if role == "otadata" and len(data) != OTADATA_BYTES:
                    raise ValueError("启动数据文件尺寸不符。")
                images[role] = data
                checksums[name] = digest
            checksums["manifest.json"] = sha256(raw_manifest)
            sums = _contents(archive, "SHA256SUMS", 4096).decode("ascii").splitlines()
            if sorted(sums) != sorted(f"{value}  {name}" for name, value in checksums.items()):
                raise ValueError("SHA256SUMS 与归档内容不符。")
        except (KeyError, TypeError) as error:
            raise ValueError("固件归档缺少受支持的清单字段。") from error
        return Bundle(layout, profile, version, kind, boot_size, boot_hash, images)
