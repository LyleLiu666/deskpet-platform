# 电脑端小智语音网关

板端选择板载模式，将 `chat.url` 指向电脑的 `ws://<局域网 IP>:8765/xiaozhi/v1`。电脑负责调用三个语音服务。供应商令牌保留在电脑，板端的 `chat.token` 只用于连接网关。

## 启动

将下列内容保存为 `bridge.json`，把 URL 和模型换为各供应商的完整 API 地址与模型 ID。三个服务可以分属不同账号。配置通过 `token_env` 引用环境变量，也支持本地配置中的 `token`。连接无需鉴权的自建兼容服务时可省略这两个字段。板端连接网关仍需独立的设备令牌。

```json
{
  "asr": {
    "url": "https://asr.example/v1/audio/transcriptions",
    "token_env": "ASR_KEY",
    "model": "whisper-1"
  },
  "chat": {
    "url": "https://chat.example/v1/chat/completions",
    "token_env": "CHAT_KEY",
    "model": "my-chat-model"
  },
  "tts": {
    "url": "https://tts.example/v1/audio/speech",
    "token_env": "TTS_KEY",
    "model": "my-speech-model",
    "voice": "my-voice"
  }
}
```

在电脑环境中设置三个供应商变量和单独的设备令牌 `DESKPET_BRIDGE_TOKEN`。在项目目录启动服务，把示例 IP 换为电脑实际的局域网地址。

```sh
uv run --locked python -m deskpet_platform.xiaozhi_bridge --config bridge.json --host 192.168.1.10
```

通过现有 `desk_agent_config` 提交板端补丁。

```json
{
  "mode": "onboard",
  "chat": {"url": "ws://192.168.1.10:8765/xiaozhi/v1", "token": "<设备令牌>", "model": ""},
  "asr": {"model": ""},
  "tts": {"model": "", "voice": ""}
}
```

留空的模型或音色使用电脑配置。板端传来的非空偏好优先。连接配对电脑的 IP 时，网关可收到角色上下文；其他服务器需要在补丁中显式设置 `allow_persona_sync: true`。更换服务器地址会重置这项授权。局域网 `ws://` 使用明文传输，跨网部署可在网关前配置 TLS 并使用 `wss://`。

## 服务接口

| 服务 | 支持的接口 |
| --- | --- |
| ASR | 默认发送 WAV 至 OpenAI 兼容的 multipart 转写接口。阿里云 Paraformer 可使用 `{"api":"dashscope","token_env":"ASR_KEY","model":"paraformer-realtime-v2"}`，支持可选 `workspace`。 |
| LLM | OpenAI 兼容的流式 Chat Completions。模型应支持 SSE 和原生工具调用。设备响应 MCP 工具列表与调用，板端继续执行自身权限和确认规则。 |
| TTS | 默认调用 OpenAI 兼容的 Speech 接口，接收 24 kHz 单声道有符号 16 位小端 PCM。Edge TTS 可使用 `{"api":"edge","voice":"zh-CN-XiaoxiaoNeural"}`。 |

板端以 16 kHz、60 ms Opus 上传。网关在每轮收音结束后转写，收到完整首句或足够长的逗号分句就开始合成，下发 24 kHz、60 ms Opus。打断会取消当前模型和语音请求；正常播完后，板端可在同一连接续听。

## 角色与唤醒模型

把可选的 `persona.json` 放在 TF 卡的 `/roles/<角色 ID>/` 下，与版本目录同级。示例如下。

```json
{"device_name":"暖灯舞者","prompt":"你是暖灯舞者，说话温和，回答简短。","voice":"my-voice"}
```

角色文件可用同一个 `desk_upload_files` 工具传入，目标路径为 `roles/<角色 ID>/persona.json`。角色文件按字段提供默认值。`persona.prompt`、`persona.device_name`、`tts.voice` 中用户设置的非空值优先，清空对应字段可恢复跟随角色。受信连接可以通过 MCP 的 `persona_status` 获取最新生效配置。

在固件的 `firmware/deskpet-idf` 目录执行 `python3 pack-wake-model.py <WakeNet模型目录> wake_model.bin --wake-word '你好托肯'`。目录名应为 ESP-SR 识别的模型名。通过配对设备的 `desk_upload_files` 传输，`source` 填写电脑上的绝对路径，`path` 填写 `DeskPet/wake_model.bin`。板端将生成的包放到 TF 卡 `/DeskPet/wake_model.bin`，下次打开监听器时生效。外部包缺失、校验失败或引擎无法初始化时，设备尝试内置模型。
