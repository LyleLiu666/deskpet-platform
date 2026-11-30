import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from deskpet_platform.__main__ import main as cli_main
from deskpet_platform.mcp_server import create_server
from deskpet_platform.role_example import pose
from deskpet_platform.role_packer import pack_role


class RolePackerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    def test_packs_animated_gif_with_shared_anchor_and_zero_layout_warnings(self):
        gif_path = self.work / "walk.gif"
        frames = [
            pose(lift=0, stride=-3),
            pose(lift=4, stride=0, blink=True),
            pose(lift=2, stride=3, wave=True),
            pose(lift=5, stride=2, smile=True),
        ]
        frames[0].save(
            gif_path,
            save_all=True,
            append_images=frames[1:],
            duration=[120, 100, 140, 110],
            loop=0,
            disposal=2,
        )

        out_zip = self.work / "user-gif-bot.zip"
        preview_dir = self.work / "gif-previews"
        result = pack_role(
            gif_path,
            out_zip,
            role_id="user-gif-bot",
            name="动图机器人",
            preview_dir=preview_dir,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["id"], "user-gif-bot")
        self.assertEqual(result["layout"]["status"], "ok", result["layout"])
        self.assertEqual(result["layout"]["warnings"], [])
        dx, dy = result["layout"]["stability"]["motion_interaction_offset"]
        self.assertLessEqual(dx, 2.0)
        self.assertLessEqual(dy, 3.0)
        self.assertTrue(out_zip.is_file())
        self.assertTrue(Path(result["previews"]["home_idle_gif"]).is_file())
        self.assertTrue(Path(result["previews"]["home_dance_5_gif"]).is_file())

    def test_packs_sprite_sheet_with_solid_background_removal(self):
        # 4x1 sprite sheet of 32x32 pixel-art character on a solid magenta (#ff00ff) background.
        sheet = Image.new("RGBA", (32 * 4, 32), (255, 0, 255, 255))
        for col in range(4):
            draw = ImageDraw.Draw(sheet)
            ox = col * 32
            lift = col % 2
            # Body and feet stay anchored; arm moves on col 2 & 3.
            draw.rectangle((ox + 10, 10 - lift, ox + 21, 26 - lift), fill=(40, 180, 220, 255))
            draw.rectangle((ox + 11, 27, ox + 14, 30), fill=(20, 60, 80, 255))
            draw.rectangle((ox + 17, 27, ox + 20, 30), fill=(20, 60, 80, 255))
            if col >= 2:
                draw.rectangle((ox + 22, 12 - (col - 2) * 3, ox + 26, 18), fill=(255, 200, 80, 255))
        sheet_path = self.work / "pixel-sheet.png"
        sheet.save(sheet_path)

        out_zip = self.work / "user-pixel-knight.zip"
        result = pack_role(
            sheet_path,
            out_zip,
            role_id="user-pixel-knight",
            name="像素骑士",
            columns=4,
            rows=1,
            frame_duration_ms=130,
            remove_bg=True,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source_frames"], 4)
        self.assertEqual(result["layout"]["status"], "ok", result["layout"])
        self.assertGreaterEqual(result["layout"]["right_clearance_px"], 10)

    def test_packs_directory_with_idle_run_subfolders_and_custom_background(self):
        role_src = self.work / "my-cat"
        (role_src / "idle").mkdir(parents=True)
        (role_src / "run").mkdir(parents=True)

        # Single static frame in idle/ -> should auto-synthesize 3 byte-distinct idle frames.
        pose().save(role_src / "idle" / "1.png")
        pose(lift=3, stride=-3).save(role_src / "run" / "1.png")
        pose(lift=6, stride=4, smile=True).save(role_src / "run" / "2.png")
        Image.new("RGB", (400, 300), "#2e4854").save(role_src / "background.png")

        out_zip = self.work / "user-folder-cat.zip"
        result = pack_role(
            role_src,
            out_zip,
            role_id="user-folder-cat",
            name="目录小猫",
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["idle_frames"], 3)
        self.assertEqual(result["source_frames"], 2)
        self.assertEqual(result["layout"]["status"], "ok")

    def test_mcp_tool_and_cli_pack_role_roundtrip(self):
        png_path = self.work / "single.png"
        pose(smile=True).save(png_path)
        mcp_zip = self.work / "user-mcp-pet.zip"

        server = create_server(self.work / "device.json", no_token_probe=True)

        async def call_mcp():
            _, packed = await server.call_tool(
                "desk_pack_role",
                {
                    "source": str(png_path),
                    "destination": str(mcp_zip),
                    "role_id": "user-mcp-pet",
                    "name": "MCP 桌宠",
                },
            )
            _, checked = await server.call_tool("desk_check_role", {"source": str(mcp_zip)})
            return packed, checked

        packed, checked = asyncio.run(call_mcp())
        self.assertEqual(packed["status"], "ok")
        self.assertEqual(checked["status"], "valid")
        self.assertEqual(checked["layout"]["status"], "ok")

        cli_zip = self.work / "user-cli-pet.zip"
        with patch.object(
            sys,
            "argv",
            [
                "deskpet-platform",
                "pack-role",
                "--source",
                str(png_path),
                "--output",
                str(cli_zip),
                "--id",
                "user-cli-pet",
                "--name",
                "CLI 桌宠",
            ],
        ):
            cli_main()
        self.assertTrue(cli_zip.is_file())


if __name__ == "__main__":
    unittest.main()
