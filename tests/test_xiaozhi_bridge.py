import asyncio
import io
import json
import httpx
import unittest
from unittest.mock import AsyncMock, patch

import av
from aiohttp import WSServerHandshakeError, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from deskpet_platform.xiaozhi_bridge import OpusInput, OpusOutput, Service, Session, create_app, synthesis_pcm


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

    async def test_keyless_local_services_and_silence_on_one_connection(self):
        observed = []
        transcripts = iter(["   ", "你好"])

        async def provider(request):
            group = request.match_info["group"]
            observed.append((group, request.headers.get("Authorization")))
            if group == "asr":
                await request.post()
                return web.json_response({"text": next(transcripts)})
            if group == "chat":
                data = {"choices": [{"delta": {"content": "听到了。"}, "finish_reason": "stop"}]}
                return web.Response(text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n")
            return web.Response(body=bytes(2880))

        app = web.Application()
        app.router.add_post("/{group}", provider)
        async with TestServer(app) as upstream:
            services = {g: {"url": str(upstream.make_url("/" + g)), "model": g} for g in ("asr","chat","tts")}
            async with TestClient(TestServer(create_app(services, "device"))) as client:
                async with client.ws_connect("/xiaozhi/v1", headers={"Authorization": "Bearer device"}) as ws:
                    await ws.send_json({"type": "hello", "version": 1, "transport": "websocket",
                                        "audio_params": {"format": "opus", "sample_rate": 16000,
                                                         "channels": 1, "frame_duration": 60}})
                    await ws.receive_json()
                    for packet, expected in ((False, ""), (True, ""), (True, "你好")):
                        await ws.send_json({"type": "listen", "state": "start"})
                        if packet:
                            await ws.send_bytes(OpusOutput(16000).packet(bytes(1920)))
                        await ws.send_json({"type": "listen", "state": "stop"})
                        stt = await ws.receive_json(timeout=2)
                        self.assertEqual((stt["type"], stt["text"]), ("stt", expected))
                        self.assertEqual((await ws.receive_json())["state"], "start")
                        if expected:
                            self.assertEqual((await ws.receive_json())["state"], "sentence_start")
                            self.assertEqual((await ws.receive(timeout=2)).type, WSMsgType.BINARY)
                        self.assertEqual((await ws.receive_json(timeout=2))["state"], "stop")
        self.assertEqual(observed, [(g, None) for g in ("asr","asr","chat","tts")])

    async def test_replayed_or_excess_device_calls_do_not_execute(self):
        from deskpet_platform.voice_agent import MAX_TOOL_ROUNDS
        for repeat, expected in ((True, 1), (False, MAX_TOOL_ROUNDS)):
            with self.subTest(repeat=repeat):
                rpc = AsyncMock(return_value={"content": []})
                service = Service.load("chat", {"url": "http://local.test/chat", "model": "test", "token": "test"})
                session = Session(None, {"chat": service}, {}, {})
                session.rpc = rpc
                session.tools = [{"type": "function", "function": {"name": "open_page"}}]

                def completion(request):
                    call_id = "same" if repeat else f"call-{rpc.await_count}"
                    call = {"index": 0, "id": call_id, "function": {"name": "open_page", "arguments": "{}"}}
                    data = {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}
                    return httpx.Response(200, text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n")

                async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
                    with self.assertRaises(ValueError):
                        await session.chat(client, [], asyncio.Queue())
                self.assertEqual(rpc.await_count, expected)

    async def test_disconnect_during_recognition_closes_upstream(self):
        recognizing = asyncio.Event()
        disconnected = asyncio.Event()

        async def recognize(request):
            await request.read()
            response = web.StreamResponse()
            await response.prepare(request)
            recognizing.set()
            try:
                while request.transport and not request.transport.is_closing():
                    await asyncio.sleep(0.01)
            finally:
                disconnected.set()
            return response

        app = web.Application()
        app.router.add_post("/asr", recognize)
        async with TestServer(app) as upstream:
            services = {g: {"url": str(upstream.make_url("/" + g)), "model": g} for g in ("asr", "chat", "tts")}
            async with TestClient(TestServer(create_app(services, "device"))) as client:
                ws = await client.ws_connect("/xiaozhi/v1", headers={"Authorization": "Bearer device"})
                await ws.send_json({"type": "hello", "version": 1, "transport": "websocket",
                                    "audio_params": {"format": "opus", "sample_rate": 16000,
                                                     "channels": 1, "frame_duration": 60}})
                await ws.receive_json()
                await ws.send_json({"type": "listen", "state": "start"})
                await ws.send_bytes(OpusOutput(16000).packet(bytes(1920)))
                await ws.send_json({"type": "listen", "state": "stop"})
                await asyncio.wait_for(recognizing.wait(), 2)
                await ws.close()
                await asyncio.wait_for(disconnected.wait(), 2)
