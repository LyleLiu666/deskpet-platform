import io
import unittest
from unittest.mock import AsyncMock, patch

import av
from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from deskpet_platform.xiaozhi_bridge import OpusInput, OpusOutput, Service, create_app, synthesis_pcm


class AudioFrames(unittest.TestCase):
    def test_two_independent_streams(self):
        for rate in (16000, 24000):
            output = OpusOutput(rate)
            audio = OpusInput()
            pcm = (b'\x20\x01' * (rate * 60 // 1000))
            decoded = audio.decode(output.packet(pcm)) + audio.finish()
            self.assertEqual(len(decoded), 2880)
            self.assertGreater(len(set(decoded)), 2)



class BridgeAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_transcript_only_uses_selected_asr_without_discovering_tools(self):
        config = {"chat": {"url": "https://chat.example/chat", "model": "default"},
                  "asr": {"api": "dashscope", "token": "test-token", "workspace": "example"},
                  "tts": {"api": "edge", "voice": "sample-voice"}}
        async with TestClient(TestServer(create_app(config, "board"))) as client:
            with self.assertRaises(WSServerHandshakeError) as error:
                await client.ws_connect("/xiaozhi/v1")
            self.assertEqual(error.exception.status, 401)
            async with client.ws_connect("/xiaozhi/v1", headers={"Authorization": "Bearer board"}) as ws:
                await ws.send_json({"type": "hello", "version": 1, "transport": "websocket",
                                    "audio_params": {"format": "opus", "sample_rate": 16000,
                                                     "channels": 1, "frame_duration": 60},
                                    "preferences": {"asr_model": "custom-asr"},
                                    "features": {"mcp": True, "deskpet_dialogue": False}})
                hello = await ws.receive_json()
                self.assertEqual(hello["type"], "hello")
                with patch("deskpet_platform.xiaozhi_bridge.transcribe_dashscope_pcm",
                           new_callable=AsyncMock, return_value="recognized") as asr:
                    await ws.send_json({"type": "listen", "state": "start"})
                    await ws.send_bytes(OpusOutput(16000).packet(bytes(1920)))
                    await ws.send_json({"type": "listen", "state": "stop"})
                    frame = await ws.receive_json(timeout=2)
                    self.assertEqual((frame["type"], frame["text"]), ("stt", "recognized"))
                    self.assertEqual(asr.await_args.kwargs["model"], "custom-asr")
                    self.assertEqual(asr.await_args.args[1].workspace, "example")

    async def test_edge_audio_is_decoded_to_mono_pcm(self):
        output = io.BytesIO()
        with av.open(output, mode="w", format="mp3") as sound:
            stream = sound.add_stream("libmp3lame", rate=24000)
            frame = av.AudioFrame(format="s16", layout="mono", samples=2400)
            frame.sample_rate = 24000
            frame.planes[0].update(b"\x12\x02" * 2400)
            for packet in stream.encode(frame) + stream.encode(None):
                sound.mux(packet)

        async def chunks():
            yield {"type": "audio", "data": output.getvalue()}

        with patch("edge_tts.Communicate") as communicate:
            communicate.return_value.stream = chunks
            service = Service.load("tts", {"api": "edge", "voice": "example"})
            pcm = b"".join([chunk async for chunk in synthesis_pcm(None, service, "", service.voice, "Test.")])
            self.assertEqual(len(pcm), 4800)
            communicate.assert_called_once_with("Test.", "example")
