from dataclasses import replace
from functools import reduce
import hashlib
import json
from operator import xor
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from deskpet_platform.device_lock import DeviceBusyError
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/flash"))
from firmware_bundle import BOARDS, FILES, check_esp_contents, load_bundle, sha256
from flash_tool import (
    ERASED, OTA_ABORTED, OTA_NEW, OTA_PENDING, OTA_VALID, Hardware, choose_active_slot,
    identify_layout, operate, ota_sector, parse_otadata, run,
)


BOARD_MAC = "02:00:00:00:00:01"
ES = BOARDS["es3c35p"]
BE = BOARDS["esp32-2432s028"]
PARTITIONS = {
    BE.board: (
        (1, 2, 0x9000, 0x5000, b"nvs"), (1, 0, 0xE000, 0x2000, b"otadata"),
        (0, 16, 0x10000, 0x280000, b"app0"), (1, 130, 0x290000, 0x170000, b"spiffs"),
    ),
    ES.board: (
        (1, 2, 0x9000, 0x5000, b"nvs"), (1, 0, 0xE000, 0x2000, b"otadata"),
        (0, 16, 0x10000, 0x500000, b"app0"), (0, 17, 0x510000, 0x500000, b"app1"),
        (1, 129, 0xA10000, 0x5E0000, b"ffat"), (1, 3, 0xFF0000, 0xC000, b"coredump"),
        (1, 2, 0xFFC000, 0x4000, b"wifi_profiles"),
    ),
}
LEGACY = (
    (1, 2, 0x9000, 0x5000, b"nvs"), (1, 0, 0xE000, 0x2000, b"otadata"),
    (0, 16, 0x10000, 0x300000, b"app0"), (0, 17, 0x310000, 0x300000, b"app1"),
    (1, 129, 0x610000, 0x9E0000, b"ffat"), (1, 3, 0xFF0000, 0x10000, b"coredump"),
)


def partition_table(entries):
    encoded = b"".join(struct.pack("<HBBII16sI", 0x50AA, *entry, 0) for entry in entries)
    return (encoded + b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(encoded).digest()).ljust(0xC00, b"\xff")


def fake_image(board, name):
    header = bytearray(24)
    header[0:2] = b"\xe9\x01"
    header[23] = 1
    struct.pack_into("<H", header, 12, board.chip_id)
    payload = name.encode()
    data = bytes(header) + struct.pack("<II", 0x40380000, len(payload)) + payload
    data = data.ljust(len(data) | 15, b"\0") + bytes([reduce(xor, payload, 0xEF)])
    return data + hashlib.sha256(data).digest()


def bundle_zip(path, board, kind, *, corrupt_file=None, change_manifest=None):
    content = {"app": fake_image(board, "new application"),
               "bootloader": fake_image(board, "rollback loader"),
               "otadata": b"\xff" * 8192, "partition_table": partition_table(PARTITIONS[board.board])}
    offsets = {"app": 0x10000, "bootloader": board.bootloader_offset,
               "otadata": 0xE000, "partition_table": 0x8000}
    profile = next(iter(board.profiles))
    roles = {"factory": tuple(content), "upgrade": ("app",), "bootloader-upgrade": ("bootloader",)}[kind]
    manifest = {
        "schema": 1, "board": board.board, "chip": board.chip, "profile": profile, "kind": kind,
        "flash_bytes": board.flash_bytes, "modules": list(board.profiles[profile]),
        "version": "0.2.0", "build_revision": "a" * 40,
        "ota_strategy": "dual_ota" if board.dual_ota else "single_app",
        "partition_table": {"id": board.partition_id, "flash_offset": "0x8000",
                            "bytes": 0xC00, "sha256": sha256(content["partition_table"])},
        "bootloader": {"flash_offset": hex(board.bootloader_offset), "bytes": len(content["bootloader"]),
                       "sha256": sha256(content["bootloader"]), "rollback_capable": board.dual_ota},
        "app_slots": [{"name": name, "flash_offset": hex(offset), "max_bytes": size}
                      for name, offset, size in board.app_slots],
        "preserve_regions": list(board.preserve_regions),
        "images": [{"role": role, "file": FILES[role], "bytes": len(content[role]),
                    "sha256": sha256(content[role]), **(
                        {} if kind == "upgrade" and board.dual_ota else {"flash_offset": hex(offsets[role])}
                    )} for role in roles],
    }
    if change_manifest:
        change_manifest(manifest)
    files = {FILES[role]: content[role] for role in roles}
    files["manifest.json"] = json.dumps(manifest).encode()
    files["SHA256SUMS"] = "".join(f"{sha256(data)}  {name}\n" for name, data in files.items()).encode()
    files["README.md"] = b"fixture"
    if corrupt_file:
        files[corrupt_file] += b"bad"
    with ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


class MemoryFlash:
    def __init__(self, board, *, blank=False):
        self.hardware = Hardware(BOARD_MAC, board.chip, board.flash_bytes)
        self.data = bytearray(b"\xff" * board.flash_bytes)
        self.writes = []
        self.fail_offset = None
        if not blank:
            self.put(0x8000, partition_table(PARTITIONS[board.board]))
            self.put(board.bootloader_offset, fake_image(board, "old bootloader"))
            for _, offset, _ in board.app_slots:
                self.put(offset, fake_image(board, "old application"))
            self.put(0x9100, b"user pairing and network settings")

    def probe(self):
        return self.hardware

    def read(self, offset, size):
        return bytes(self.data[offset:offset + size])

    def matches(self, offset, data):
        return self.read(offset,len(data)) == data

    def put(self, offset, data):
        self.data[offset:offset + len(data)] = data

    def write(self, offset, data):
        if self.fail_offset == offset:
            raise RuntimeError("simulated write failure")
        self.writes.append(offset)
        self.put(offset, data)


class FirmwareFlashTests(unittest.TestCase):
    def setUp(self):
        # Exercise the historical two-board catalog and add collisions explicitly.
        catalog = patch.dict(BOARDS, {ES.board: ES, BE.board: BE}, clear=True)
        catalog.start()
        self.addCleanup(catalog.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def bundle(self, board, kind, **changes):
        return load_bundle(bundle_zip(self.root / f"{board.board}-{kind}.zip", board, kind, **changes))

    def run_flash(self, flash, action, **options):
        return operate(flash, action, state_directory=self.root, confirm=BOARD_MAC, **options)

    def online(self, active, selected=None, state="valid"):
        return {"board": ES.board, "chip": ES.chip, "mac": BOARD_MAC, "partition_id": ES.partition_id,
                "active_slot": f"app{active}", "boot_slot": f"app{active if selected is None else selected}",
                "ota_state": state}

    def test_shared_partition_requires_independent_board_identity(self):
        second = replace(ES, board="other-s3")
        flash = MemoryFlash(ES)
        with patch.dict(BOARDS, {second.board: second}):
            result = self.run_flash(flash, "identify")
            self.assertEqual(result["status"], "ambiguous")
            self.assertIn(second.board, result["candidate_boards"])
            self.assertNotIn("board", result)
            online = dict(self.online(0), board=second.board)
            self.assertEqual(self.run_flash(flash, "identify", online=online)["board"], second.board)
            for action in ("upgrade", "bootloader-upgrade"):
                bundle = self.bundle(ES, action)
                for options in ({}, {"board": ES.board}, {"confirm_board": ES.board},
                                {"board": second.board, "confirm_board": second.board},
                                {"board": ES.board, "confirm_board": second.board},
                                {"online": online}):
                    with self.subTest(action=action, options=options), self.assertRaises(ValueError):
                        self.run_flash(flash, action, bundle=bundle, **options)
                    self.assertEqual(flash.writes, [])
            flash.put(0xe000, ota_sector(1, OTA_VALID))
            boot = self.bundle(ES, "bootloader-upgrade")
            result = self.run_flash(flash, "bootloader-upgrade", bundle=boot,
                                    board=ES.board, confirm_board=ES.board)
            self.assertEqual(result["status"], "written")
            self.assertEqual(flash.writes, [ES.bootloader_offset])

    def test_offline_preflight_returns_to_normal_boot_before_lock_failure(self):
        flash = MagicMock()
        flash.probe.return_value = Hardware(BOARD_MAC, BE.chip, BE.flash_bytes)
        arguments = SimpleNamespace(
            bundle=None, offline=True, config=self.root / "device.json", state_dir=self.root,
            port="fixture", esptool_python="python", reset="default_reset", baud=460800, confirm=None,
        )
        with patch("flash_tool.Esptool", return_value=flash), patch(
            "flash_tool.DeviceLock", side_effect=DeviceBusyError("fixture occupied")
        ), self.assertRaisesRegex(DeviceBusyError, "fixture occupied"):
            run(arguments)
        flash.probe.assert_called_once_with(after="hard_reset")
        flash.write.assert_not_called()

    def test_checks_esp_image_contents_even_when_a_zip_has_matching_checksums(self):
        verified = bytearray(fake_image(BE, "valid app"))
        check_esp_contents(verified, BE.chip_id, 4096)
        verified[32] ^= 1
        with self.assertRaisesRegex(ValueError, "内部校验"):
            check_esp_contents(verified, BE.chip_id, 4096)

    def test_identification_and_factory_confirmation_on_blank_flash(self):
        for board in (BE, ES):
            with self.subTest(board=board.board):
                flash = MemoryFlash(board, blank=True)
                info = self.run_flash(flash, "identify")
                self.assertEqual((info["status"], info["candidate_boards"]), ("blank", [board.board]))
                bundle = self.bundle(board, "factory")
                with self.assertRaisesRegex(ValueError, "丝印"):
                    self.run_flash(flash, "factory", bundle=bundle, board=board.board)
                self.assertEqual(flash.writes, [])
                result = self.run_flash(flash, "factory", bundle=bundle, board=board.board, confirm_board=board.board)
                self.assertEqual(result["status"], "written")
                self.assertEqual(flash.writes, [board.bootloader_offset, 0x8000, 0xE000, 0x10000])
                self.assertEqual(flash.read(0x9000, 8192), b"\xff" * 8192)

    def test_be0098_upgrade_and_rollback_keep_nvs_and_partition_table(self):
        flash = MemoryFlash(BE)
        original = flash.read(0x10000, 0x280000)
        data = flash.read(0x8000, 0x8000)
        bundle = self.bundle(BE, "upgrade")
        self.assertEqual(self.run_flash(flash, "upgrade", bundle=bundle)["target_slot"], "app0")
        self.assertEqual(flash.writes, [0x10000])
        self.assertTrue(flash.read(0x10000, 128).startswith(bundle.images["app"]))
        # Restoring the verified backup also works after an interrupted
        # upgrade erased the current app header.
        flash.put(0x10000,b"\xff"*24)
        self.assertEqual(self.run_flash(flash, "rollback")["target_slot"], "app0")
        self.assertEqual(flash.read(0x10000, len(original)), original)
        self.assertEqual(flash.read(0x8000, 0x8000), data)

    def test_old_es_bootloader_requires_separate_upgrade(self):
        flash = MemoryFlash(ES)
        app = self.bundle(ES, "upgrade")
        boot = self.bundle(ES, "bootloader-upgrade")
        with self.assertRaisesRegex(ValueError, "bootloader-upgrade"):
            self.run_flash(flash, "upgrade", bundle=app, online=self.online(0))
        self.assertEqual(flash.writes, [])
        self.run_flash(flash, "bootloader-upgrade", bundle=boot, online=self.online(0))
        self.assertEqual(flash.writes, [0])
        result = self.run_flash(flash, "identify", bundle=app, online=self.online(0))
        self.assertIs(result["bootloader_rollback"], True)

    def test_es_assistant_bundle_retains_the_normal_ota_layout(self):
        modules = ["core", "audio_output", "role_video", "role_burst_audio",
                   "media_player", "voice_io", "assistant"]

        def assistant(manifest):
            manifest["profile"] = "es3c35p-assistant"
            manifest["modules"] = modules

        bundle = self.bundle(ES, "upgrade", change_manifest=assistant)
        self.assertEqual(bundle.profile, "es3c35p-assistant")
        self.assertEqual(tuple(offset for _, offset, _ in bundle.layout.app_slots), (0x10000, 0x510000))
        self.assertEqual(set(bundle.images), {"app"})

        modules.pop()
        with self.assertRaisesRegex(ValueError, "Profile"):
            self.bundle(ES, "upgrade", change_manifest=assistant)

    def test_dual_upgrade_protects_running_slot_even_when_the_next_boot_is_different(self):
        bundle = self.bundle(ES, "upgrade")
        for active in (0, 1):
            with self.subTest(active=active):
                flash = MemoryFlash(ES)
                flash.put(0, self.bundle(ES, "bootloader-upgrade").images["bootloader"])
                flash.put(0xE000, ota_sector(1 + active, OTA_VALID))
                flash.put(0xF000, ota_sector(4 - active, OTA_NEW))
                online = self.online(active, 1 - active)
                with self.assertRaisesRegex(ValueError, "--allow-scheduled"):
                    self.run_flash(flash, "upgrade", bundle=bundle, online=online)
                self.assertEqual(flash.writes, [])
                result = self.run_flash(flash, "upgrade", bundle=bundle, online=online, allow_scheduled=True)
                target = 1 - active
                self.assertEqual(result["target_slot"], f"app{target}")
                self.assertEqual(flash.writes, [0xF000, ES.app_slots[target][1], 0xE000])
                latest, protected = parse_otadata(flash.read(0xE000, 8192), offline=False, allow_new=True)
                self.assertEqual((latest.slot, latest.state), (target, OTA_NEW))
                self.assertEqual((protected.slot, protected.state), (active, OTA_VALID))
                self.assertNotIn(ES.app_slots[active][1], flash.writes)

    def test_application_write_failure_keeps_last_known_good_boot_selection(self):
        flash = MemoryFlash(ES)
        flash.put(0, self.bundle(ES, "bootloader-upgrade").images["bootloader"])
        flash.fail_offset = 0x510000
        app = self.bundle(ES, "upgrade")
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            self.run_flash(flash, "upgrade", bundle=app, online=self.online(0, state="unknown"))
        self.assertEqual(flash.writes, [0xE000])
        self.assertEqual(choose_active_slot(parse_otadata(flash.read(0xE000, 8192), offline=True), None), 0)

    def test_offline_metadata_requires_valid_crc_and_stable_active_slot(self):
        empty = b"\xff" * 4096
        self.assertEqual(choose_active_slot(parse_otadata(ota_sector(2, OTA_VALID) + ota_sector(3, OTA_ABORTED),
                                                        offline=True), None), 1)
        self.assertEqual(choose_active_slot(parse_otadata(ota_sector(1, ERASED) + empty, offline=True), None), 0)
        unused_legacy = b"\0" * 4 + empty[4:]
        legacy = parse_otadata(ota_sector(1, ERASED) + unused_legacy, offline=True)
        self.assertEqual(choose_active_slot(legacy, None), 0)
        broken = bytearray(ota_sector(1, OTA_VALID))
        broken[28] ^= 1
        for invalid in (empty, ota_sector(2, OTA_NEW), ota_sector(2, OTA_PENDING), bytes(broken)):
            with self.subTest(invalid=invalid[:4]), self.assertRaises(ValueError):
                parse_otadata(invalid + empty, offline=True)

    def test_legacy_layout_wrong_package_and_corrupt_archives_never_write(self):
        with self.assertRaisesRegex(ValueError, "归档成员校验"):
            self.bundle(BE, "upgrade", corrupt_file="firmware.bin")
        with self.assertRaisesRegex(ValueError, "写入地址"):
            self.bundle(BE, "upgrade", change_manifest=lambda value: value["images"][0].update(flash_offset="0x9000"))
        flash = MemoryFlash(ES)
        package = self.bundle(BE, "upgrade")
        with self.assertRaisesRegex(ValueError, "另一种板型"):
            self.run_flash(flash, "upgrade", bundle=package)
        flash.put(0x8000, partition_table(LEGACY))
        self.assertEqual(identify_layout(flash.hardware, flash.read(0x8000, 0xC00))[0], "legacy_partition_table")
        with self.assertRaisesRegex(ValueError, "旧 3 MiB"):
            self.run_flash(flash, "upgrade", bundle=package)
        self.assertEqual(flash.writes, [])


if __name__ == "__main__":
    unittest.main()
