import asyncio
import io
import json
import httpx
import unittest
from unittest.mock import AsyncMock, Mock, patch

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
    async def test_edge_only_speaks_text_and_exposes_no_recording_route(self):
        import wave
        from deskpet_platform.xiaozhi_bridge import create_edge_speech_app
        async with TestClient(TestServer(create_edge_speech_app("board"))) as client:
            self.assertEqual((await client.get("/xiaozhi/v1")).status, 404)
            payload = {"model": "edge", "voice": "zh-CN-XiaoxiaoNeural", "input": "你好", "response_format": "wav"}
            self.assertEqual((await client.post("/audio/speech", json=payload)).status, 401)
            async def audio(client, service, model, voice, phrase):
                self.assertEqual((service.api, voice, phrase), ("edge", payload["voice"], "你好"))
                yield bytes(960)
            with patch("deskpet_platform.xiaozhi_bridge.synthesis_pcm", new=audio):
                response = await client.post("/audio/speech", json=payload, headers={"Authorization": "Bearer board"})
                self.assertEqual(response.status, 200)
                with wave.open(io.BytesIO(await response.read())) as wav:
                    self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getnframes()), (24000, 1, 480))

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

    async def test_next_model_request_remembers_tool_even_if_interrupted(self):
        for window in ("rpc", "receipt_received", "generating", "speaking", "completed"):
            with self.subTest(window=window):
                entered = asyncio.Event()
                never = asyncio.Event()
                requests = []
                sent_calls = asyncio.Queue()

                async def send(kind, **fields):
                    if kind == "mcp":
                        sent_calls.put_nowait(fields["payload"])

                class PausedStream(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        yield event({"content": "已切换。"})
                        entered.set()
                        await never.wait()

                def event(delta, finish=None):
                    return ("data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})
                            + "\n\n").encode()

                def model(request):
                    messages = json.loads(request.content)["messages"]
                    requests.append(messages)
                    if len(requests) == 1:
                        call = {"index": 0, "id": "track", "function": {"name": "music_control", "arguments": "{}"}}
                        return httpx.Response(200, content=event({"tool_calls": [call]}, "tool_calls"))
                    if len(requests) == 2 and window == "generating":
                        return httpx.Response(200, stream=PausedStream())
                    return httpx.Response(200, content=event({"content": "已切换。"}, "stop"))

                async def speak(client, queue):
                    while await queue.get() is not None:
                        pass
                    if window == "speaking" and len(requests) == 2:
                        entered.set()
                        await never.wait()

                client_factory = httpx.AsyncClient
                def client(**options):
                    return client_factory(transport=httpx.MockTransport(model), **options)
                service = Service.load("chat", {"url": "http://test/chat", "model": "test"})
                session = Session(None, {"chat": service}, {}, {})
                session.tools = [{"type": "function", "function": {"name": "music_control"}}]
                session.send = send
                session.transcribe = AsyncMock(side_effect=["下一首", "刚才做了什么"])
                session.speak = speak
                with patch("deskpet_platform.xiaozhi_bridge.httpx.AsyncClient", side_effect=client):
                    session.turn = asyncio.create_task(session.respond(b"audio"))
                    call = await asyncio.wait_for(sent_calls.get(), 2)
                    if window != "rpc":
                        result = {"id": call["id"], "result": {"content": "played"}}
                        message = Mock(type=WSMsgType.TEXT)
                        message.json.return_value = {"type": "mcp", "payload": result}
                        await session.handle(message)
                    if window != "completed":
                        if window not in ("rpc", "receipt_received"):
                            await asyncio.wait_for(entered.wait(), 2)
                        await session.cancel()
                    else:
                        await session.turn
                    await session.respond(b"audio")
                previous = requests[-1][1:-1]
                self.assertEqual(previous[0]["content"], "下一首")
                self.assertEqual(previous[1]["tool_calls"][0]["id"], previous[2]["tool_call_id"])
                receipt = json.loads(previous[2]["content"])
                self.assertEqual(receipt, {"status": "result_unknown"} if window == "rpc" else {"content": "played"})
                if window not in ("rpc", "receipt_received"):
                    self.assertEqual(previous[3]["content"], "已切换。")
                self.assertTrue(sent_calls.empty())

    async def test_history_evicts_whole_turns(self):
        service = Service.load("chat", {"url": "http://test/chat", "model": "test"})
        session = Session(None, {"chat": service}, {}, {})
        session.tools = [{"type": "function", "function": {"name": "open_page"}}]
        session.rpc = AsyncMock(return_value={"status": "ok"})
        session.send = AsyncMock()
        session.speak = AsyncMock()
        session.transcribe = AsyncMock(side_effect=[str(i) for i in range(8)])
        requests = []

        def model(request):
            messages = json.loads(request.content)["messages"]
            if messages[-1]["role"] == "user":
                requests.append(messages[1:])
                call = {"index": 0, "id": messages[-1]["content"], "function": {"name": "open_page", "arguments": "{}"}}
                choice = {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
            else:
                choice = {"delta": {"content": "完成。"}, "finish_reason": "stop"}
            return httpx.Response(200, text="data: " + json.dumps({"choices": [choice]}) + "\n\n")

        client_factory = httpx.AsyncClient
        def client(**options):
            return client_factory(transport=httpx.MockTransport(model), **options)
        with patch("deskpet_platform.xiaozhi_bridge.httpx.AsyncClient", side_effect=client):
            for _ in range(8):
                await session.respond(b"audio")
        retained = requests[-1][:-1]
        self.assertEqual([m["content"] for m in retained if m["role"] == "user"], list("123456"))
        for i in range(0, len(retained), 4):
            user, call, receipt, reply = retained[i:i+4]
            self.assertEqual([m["role"] for m in (user, call, receipt, reply)], ["user","assistant","tool","assistant"])
            self.assertEqual(call["tool_calls"][0]["id"], receipt["tool_call_id"])

    async def test_context_budget_applies_before_every_provider_request(self):
        service = Service.load("chat", {"url": "http://test/chat", "model": "test"})
        session = Session(None, {"chat": service}, {}, {})
        session.tools = [{"type": "function", "function": {"name": "open_page"}}]
        session.rpc = AsyncMock(return_value={"content": "ok"})
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "old" * 100},
                    {"role": "assistant", "content": "old reply"}, {"role": "user", "content": "new"}]
        sent = []

        def completion(request):
            sent.append(json.loads(request.content)["messages"])
            if len(sent) == 1:
                call = {"id": "one", "index": 0, "function": {"name": "open_page", "arguments": "{}"}}
                choice = {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
            else:
                choice = {"delta": {"content": "Done."}, "finish_reason": "stop"}
            return httpx.Response(200, text="data: " + json.dumps({"choices": [choice]}) + "\n\n")

        budget = len(json.dumps(messages, ensure_ascii=False).encode())
        with patch("deskpet_platform.voice_agent.MAX_CONTEXT_BYTES", budget):
            async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
                await session.chat(client, messages, asyncio.Queue())
        self.assertEqual([len(m) for m in sent], [4, 4])
        self.assertEqual([m["role"] for m in sent[1]], ["system", "user", "assistant", "tool"])
        self.assertTrue(all(len(json.dumps(m, ensure_ascii=False).encode()) <= budget for m in sent))

    async def test_tool_preamble_does_not_count_as_the_final_answer(self):
        service = Service.load("chat", {"url": "http://test/chat", "model": "test"})
        session = Session(None, {"chat": service}, {}, {})
        session.tools = [{"type": "function", "function": {"name": "status"}}]
        session.rpc = AsyncMock(return_value={})

        def model(request):
            messages = json.loads(request.content)["messages"]
            if messages[-1]["role"] == "user":
                call = {"index": 0, "id": "one", "function": {"name": "status", "arguments": "{}"}}
                choice = {"delta": {"content": "我查一下。", "tool_calls": [call]}, "finish_reason": "tool_calls"}
            else:
                choice = {"delta": {}, "finish_reason": "stop"}
            return httpx.Response(200, text="data: " + json.dumps({"choices": [choice]}) + "\n\n")

        messages = [{"role": "user", "content": "查一下状态"}]
        async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
            with self.assertRaisesRegex(ValueError, "empty reply"):
                await session.chat(client, messages, asyncio.Queue())
        session.rpc.assert_awaited_once()
