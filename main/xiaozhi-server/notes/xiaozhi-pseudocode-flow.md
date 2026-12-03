# xiaozhi-esp32-server 伪代码级流程与设计详解

> 定位：本文是《code-flow-and-logic.md》宏观版之后的**伪代码级**详细版。
> 目标读者：想真正读懂"整体 + 细节"的开发者。读完本文，你应该能回答：
> - 一条语音从 ESP32 麦克风进来，到音箱发出回复声音，中间经历了哪些阶段、每个阶段在哪个文件、哪个函数？
> - 一次 LLM 对话为什么能连续调用多个工具？`MAX_DEPTH` 在哪起作用？
> - 哪些地方是每个连接独立实例、哪些是全局共享？为什么？
> - 认证有几种？签名怎么算？OTA 怎么校验固件版本？
>
> 阅读约定：
> - `伪代码` 表示算法级描述，不追求与源码逐行一致，但**关键常量、分支条件、数据结构字段与源码一致**。
> - 表格用于描述数据结构和 JSON 报文。
> - `→` 表示调用/数据流方向。`✔` 表示该细节已对照源码核实。

---

## 目录

1. [启动与模块装配](#1-启动与模块装配)
2. [连接生命周期](#2-连接生命周期)
3. [消息路由](#3-消息路由)
4. [音频接收管线](#4-音频接收管线)
5. [意图处理](#5-意图处理)
6. [对话核心 chat()](#6-对话核心-chat)
7. [工具系统](#7-工具系统)
8. [LLM 对话构建](#8-llm-对话构建)
9. [记忆系统](#9-记忆系统)
10. [提示词工程](#10-提示词工程)
11. [TTS 管线](#11-tts-管线)
12. [音频发送](#12-音频发送)
13. [MQTT 网关](#13-mqtt-网关)
14. [认证、OTA、Vision 与其他 HTTP 服务](#14-认证ota-vision与其他-http-服务)
15. [附录：selected_module 映射与常量速查](#15-附录)

---

## 1. 启动与模块装配

### 1.1 入口 `app.py`（✔ 已核实）

```
main():
    # ① 检查 ffmpeg
    if not check_ffmpeg_installed():
        logger.error("请先安装 ffmpeg")      # Windows: 需在系统 PATH
        sys.exit(1)

    # ② 加载配置（data/.config.yaml → 与默认配置深度合并；或从 manager-api 拉取）
    config = load_config()

    # ③ 解析认证密钥 auth_key（三级优先级）✔
    if config["server"]["auth_key"]:
        auth_key = config["server"]["auth_key"]
    elif config["manager-api"]["secret"]:
        auth_key = config["manager-api"]["secret"]
    else:
        auth_key = uuid4().hex            # 随机兜底，日志警告

    # ④ 启动辅助线程
    monitor_stdin()                        # 控制台输入监控（用作调试触发）
    gc_manager(interval_seconds=300)       # 每 300s 触发一次 gc.collect()

    # ⑤ 校验 MCP 网关 endpoint 格式 ✔
    #    port 为空 → 日志警告并保持默认
    #    endpoint 含 "/mcp/" → 替换为 "/call/"（xiaozhi 协议要求）
    validate_mcp_endpoint(config)

    # ⑥ 创建两大服务并作为 asyncio 任务启动
    ws_server   = WebSocketServer(config)   # 主服务：WS 设备接入
    http_server = SimpleHttpServer(config)  # 副服务：OTA / Vision HTTP API
    ws_task   = asyncio.create_task(ws_server.start())
    http_task = asyncio.create_task(http_server.start())

    # ⑦ 等待退出
    wait_for_exit()     # Unix: SIGINT/SIGTERM 处理器
                        # Windows: 注册 KeyboardInterrupt 兜底 + forever future

    # ⑧ 清理：取消两个任务，各自有 3.0s 超时
    finally:
        cancel tasks with timeout=3.0s
```

要点：
- `check_ffmpeg_installed()`：`shutil.which("ffmpeg")` 找不到即报错退出 —— ASR/TTS 音频转换强依赖 ffmpeg。
- `monitor_stdin()`：独立线程读 `sys.stdin`，输入特定命令触发调试动作（可空实现/日志）。
- **认证密钥**只用于本进程内的 HTTP 鉴权（Vison/OTA），WS 接入鉴权在第 14 章。

### 1.2 配置加载 `config/config_loader.py`（✔ 已核实）

```
load_config():
    # 先查全局缓存（CacheType.CONFIG）
    cached = cache_manager.get(CacheType.CONFIG, "config")
    if cached: return cached

    # 本地模式：默认配置 + data/.config.yaml 深度合并
    if not config["manager-api"]["url"]:
        config = merge_configs(DEFAULT_CONFIG, load_yaml("data/.config.yaml"))

    # API 模式：首次从 manager-api 拉取
    else:
        config = get_config_from_api_async(...)   # 日志"从 manager-api 获取配置"

    ensure_directories(config)                    # 创建 data/、logs/ 等目录
    cache_manager.set(CacheType.CONFIG, "config", config)
    return config
```

- `config/settings.py`：定义 `DEFAULT_CONFIG` 全量默认值；`check_config_file()` 在导入早期校验 `data/.config.yaml` 是否存在，缺失直接 `sys.exit`（本地模式下）。✔

```
get_private_config_from_api():          # 私有配置：agent 模型 + 错词表
    tasks = [get_agent_models(), get_correct_words()]   # 并行拉取
    # 任一失败 → 抛 DeviceNotFound(10041) / DeviceBind(10042) 异常
    # 成功 → 合并进 config 的 models / correct_words
```

### 1.3 全局模块初始化 `core/utils/modules_initialize.py`（✔ 已核实）

`WebSocketServer.__init__` 里用 `initialize_modules(...)` 一次性装配**全局共享**的 Provider：

```
initialize_modules(
    vad    = "VAD"    in selected_module,   # True → 创建提供者实例
    asr    = "ASR"    in selected_module,
    llm    = "LLM"    in selected_module,
    tts    = False,                         # TTS 永远不全局创建（每连接独立）
    intent = "Intent" in selected_module,
    memory = "Memory" in selected_module,
):
    # 对每个开关为 True 的模块：
    provider_cls = PROVIDER_MAP[module][selected_module[module]]  # 按名查类
    instance = create_instance(provider_cls, config)   # 工厂方式构建，失败有兜底日志
    return { "VAD": vad_inst, "ASR": asr_inst, "LLM": llm_inst, ... }
```

| 模块 | 共享/独立 | 原因 |
|---|---|---|
| VAD | 全局共享 | 无状态，纯算法判断 |
| ASR | 全局共享实例，但**本地 ASR 可复用、远程 ASR 每连接再建**（见 2.3） | 连接独立音频流 |
| LLM | 全局共享 | 无状态请求式 |
| TTS | **每连接独立** | 每个连接有独立双队列+语速状态 |
| Intent | 全局共享 | 无状态 |
| Memory | 全局共享 | 按 role_id 分桶 |

### 1.4 HTTP 服务 `core/http_server.py`（✔ 已核实）

`SimpleHttpServer` 用 `aiohttp` 实现，`start()` 创建 `Application`、注册路由：

| 方法 | 路径 | 处理器 | 用途 |
|---|---|---|---|
| GET/POST/OPTIONS | `/xiaozhi/ota/` | `OTAHandler` | 固件 OTA |
| GET/POST/OPTIONS | `/xiaozhi/vision/` | `VisionHandler` | 视觉问答 |
| OPTIONS(任一) | — | `BaseHandler.handle_options` | CORS 预检 |

`BaseHandler` 统一加 CORS 头（`Access-Control-Allow-Headers: client-id, content-type, device-id, authorization`），详情见第 14 章。

## 2. 连接生命周期

### 2.1 接入：`WebSocketServer._handle_connection`（✔ 已核实）

```
websockets.serve(handler=_handle_connection, host, port, process_request=http header 处理, ping_interval=None)

_handle_connection(ws, path):
    # ① 提取 device-id：优先请求头 "device-id"，其次 URL query 参数
    device_id = ws.headers.get("device-id") or parse query

    # ② 接入鉴权
    if not _handle_auth(ws, device_id):
        await close(code=4001?)        # 认证失败即断开
        return

    # ③ 记录客户端 IP
    client_ip = ws.remote_address[0]

    # ④ 创建每连接核心处理器（全局共享的 vad/asr/llm/memory/intent 传入）
    conn = ConnectionHandler(config, vad, asr, llm, memory, intent, self)
    conn.device_id = device_id
    conn.client_ip  = client_ip

    # ⑤ 进入该死循环的核心流程
    await conn.handle_connection()
```

`_handle_auth` 细节在第 14 章；`ping_interval=None` 表示服务端不主动发 WS ping（心跳由应用层协议 `MESSAGE_TYPE_PING` 承载）。

### 2.2 握手与 hello（✔ 已核实）

```
handle_connection():
    # ① 注册 abort 指令回调：connection 已有的 abort_play 注册为回复打断回调
    self.abort_play.add_callback? ...  # 注册打断回调

    # ② 立即发送 hello 消息（若 ws 未关闭）✔ 核心握手
    if not self.ws.closed:
        await self._helloHandler.send_hello_message?

    # ③ 逐连接装配模块
    self._initialize_vad/asr/llm/tts/memory/intent(全局实例 + 连接私有)

    # ④ 声纹初始化（可选模块）
    self._init_voiceprint()

    # ⑤ 若走 manager-api 模式：logon 上报设备上线

    # ⑥ 进入异步接收循环
    async for message in self.ws:
        if isinstance(message, str):   # 文本：JSON 协议消息
            await handleTextMessage(message)
        else:                          # 二进制：音频帧
            await self._handle_ws_audio(message)

    # ⑦ 收尾（异常/finally）
    finally:
        await self.close()
```

### 2.3 每连接模块装配 `_initialize_tts/_initialize_asr/_initialize_voiceprint`（✔ 已核实，743-786）

```
_initialize_asr():
    # 本地 ASR 可共享：随全局实例（每连接同一对象）
    # 远程 ASR（走 API）：每连接创建一个独立客户端实例
    if config_asr_type 为远程:  self.asr = create new ASR instance(config)
    else:                  self.asr = 全局 asr 实例

_initialize_tts():
    # TTS 永远连接私有：每连接独立 TTSProvider 实例 + 独立双队列
    # 配置缺失/不可用 → DefaultTTS 兜底（返回静音/文本占位）
    self.tts = create_tts_instance(config) or DefaultTTS()

_initialize_voiceprint():
    if selected_module 含 Voiceprint:
        self.voiceprint = create instance   # 说话人识别，用于 TTS 忽略
```

要点：**ASR 本地/远程的实例策略不同**，这是理解"为什么有时候日志里每个连接都有一条 ASR 初始化"的关键。

### 2.4 连接对象 `ConnectionHandler.__init__`（✔ 已核实，80-203）

```
ConnectionHandler(config, vad, asr, llm, memory, intent, websocket_server):
    self.session_id        = uuid4().hex
    self.device_id         = ""        # 由接入层填充
    self.client_ip         = ""
    self.need_bind         = False     # 是否需要设备绑定（来自服务端消息）
    self.bind_completed_event = asyncio.Event()   # 绑定完成信号（MCP/iOS 授权后 set）
    self.read_config_from_api = manager-api.url 是否配置
    self.client_abort      = False     # 设备请求打断（语音/按钮）
    self.client_is_speaking= False
    self.client_listen_mode= "auto"    # auto / manual（listen 消息控制）
    self.client_aec        = False     # 设备声学回声消除开关（hello 里上报）
    self.executor          = ThreadPoolExecutor(max_workers=5)  # 阻塞任务池
    self.report_queue      = queue.Queue()        # 上报队列（线程间）
    self.asr_audio_queue   = ...       # ASR 音频队列（接收线程→ASR 线程）
    self.chat_history_conf = config["chat_history_conf"]?  # 0/1/2 见第 9 章
    self.wakeup_words_config, self.wakeup_words_map 等
```

### 2.5 关闭流程 `close()`（✔ 已核实，1540+）

```
close():
    self.clear_speaking()                # 置位停止发声
    self.executor.shutdown(wait=False, cancel_futures=True)
    # 取消所有 asyncio task（receive/audio/tts/report 等）
    # 关闭 ws 连接
    self.clear_queues()                  # 清空所有内部队列
    # 关闭各 Provider（tts.close / asr.close / memory.close ...）
    # 若 read_config_from_api：调用 API 通知设备下线
```

附带机制：
- `clear_queues()`（1659）：清空 TTS/音频/报告队列，防残留数据串到下一轮对话。
- `reset_audio_states()`（1689）：重置 ASR 状态、`client_have_voice`、VAD 状态等。
- `chat_and_close()`（1706）：**发完最后一句 TTS 后再关闭**（"再见"不丢）。
- `_check_timeout()`（1717）：空闲超时检查（配合 keep_alive 配置）。
- `_check_aec_cache_expiry()`（1748）：清理 AEC 扬声器音频缓存。
- 辅助函数：`_extract_direct_answer_response`（1769）、`_clean_response_garbage`（1802）、`_merge_tool_calls`（1823）——详见第 6 章。

### 2.6 生命周期状态图

```
连接建立 → 鉴权 → hello 握手 → 模块装配 → 接收循环
                                          │
              ┌───────────────────────────┼────────────────────────────┐
              ▼                           ▼                            ▼
         文本消息路由                音频帧管线                  保持心跳(PING)
       (第3章)                      (第4章)                    (第3章 PING)
              │                           │                            │
              └───────────────┬───────────┘                            │
                              ▼                                        │
                        意图处理(第5章)                                  │
                              ▼                                        │
                         chat()(第6章) ———工具系统(第7章)——————————————┤
                              ▼                                        │
                    TTS管线(第11章) —→ 音频发送(第12章)                  │
                              │                                        │
                              └──────────── 断开/超时 → close() ◄──────┘
```

## 3. 消息路由

### 3.1 入口：全局单例（✔ 已核实 `textHandle.py`）

```
# textHandle.py —— 模块级全局单例
message_registry  = TextMessageHandlerRegistry()          # 处理器注册表
message_processor = TextMessageProcessor(message_registry)

async def handleTextMessage(conn, message):
    await message_processor.process_message(conn, message)
```

### 3.2 处理器主流程 `TextMessageProcessor.process_message`（✔ 已核实）

```
process_message(conn, message):
    try:
        msg_json = json.loads(message)
        if isinstance(msg_json, dict):
            message_type = msg_json.get("type")          # "hello"/"abort"/"listen"/...
            handler = registry.get_handler(message_type)
            if handler:   await handler.handle(conn, msg_json)
            else:         日志"收到未知类型消息"
        elif isinstance(msg_json, int):                  # 纯数字：原样回发
            await conn.websocket.send(message)
    except json.JSONDecodeError:
        # 非 JSON 文本：原样回发（设备端透传/调试用）
        await conn.websocket.send(message)
```

### 3.3 消息类型枚举（✔ 已核实 `textMessageType.py`）

| 枚举值 | type 字符串 | 处理器类 |
|---|---|---|
| HELLO | `hello` | `HelloTextMessageHandler` |
| ABORT | `abort` | `AbortTextMessageHandler` |
| LISTEN | `listen` | `ListenTextMessageHandler` |
| IOT | `iot` | `IotTextMessageHandler` |
| MCP | `mcp` | `McpTextMessageHandler` |
| SERVER | `server` | `ServerTextMessageHandler` |
| PING | `ping` | `PingMessageHandler` |

注册表 `__init__` 即注册全部 7 个默认处理器，`get_handler(type)` 按枚举值查表；支持 `register_handler` 扩展（插件可注册自定义 type）。

### 3.4 各处理器行为（✔ 已核实 textHandler/* 与 handle/helloHandle、abortHandle）

```
HelloTextMessageHandler.handle(conn, data):
    # hello 报文关键字段：audio_params.format / sample_rate / channels
    # features.mcp / client_aec / wakeup_words ...
    更新 conn.client_aec、conn.client_listen_mode 等
    # 发送 hello 响应（含服务端 audio_params、server_time、messages 等）
    await conn._helloHandler.send_hello_message?  → helloMessageHandler

AbortTextMessageHandler.handle(conn, data):
    置 conn.client_abort = True
    调用 handleAbortMessage(conn)：终止当前 TTS/对话（详见 6.5/11.4）

ListenTextMessageHandler.handle(conn, data):
    mode = data["mode"]        # "auto" / "manual" / "realtime"
    state = data["state"]      # "start" / "stop" / "detect"
    conn.client_listen_mode = mode
    if state == "start":
        conn.reset_audio_states()          # 新一轮说话开始：清 ASR 状态
    elif state == "stop":
        conn.client_voice_stop = True
        if ASR 为流式(STREAM):  conn.asr._send_stop_request(...)
        else:                   conn.handle_voice_stop()   # 非流式转写
    elif state == "detect": ...            # 麦克风检测模式

IotTextMessageHandler.handle(conn, data):
    # 设备 IOT 能力上报：descriptors（能力描述） / states（状态）
    await conn.handleIotDescriptors(data["descriptors"])   # 注册设备能力→工具注册表
    await conn.handleIotStatus(data["states"])             # 更新设备状态缓存

McpTextMessageHandler.handle(conn, data):
    payload = data["payload"]
    # MCP 客户端协议：execution_request / input_request 等
    await handle_mcp_message(conn, conn.mcp_client, payload)

ServerTextMessageHandler.handle(conn, data):
    # 服务端下发的控制消息（与 WS 上行 server 消息交互）
    if data["secret"] != config["manager-api"]["secret"]: 拒绝
    action = data["action"]
    if action == "update_config":
        await conn.update_config?(data)    # 热更新配置（见 2.5 注）
    elif action == "restart": ...

PingMessageHandler.handle(conn, data):
    # 应用层心跳：若开启 enable_websocket_ping
    if config["enable_websocket_ping"]:
        await conn.websocket.send(json.dumps({"type": "pong", "time": now}))
```

### 3.5 消息时序（一轮正常对话）

```
客户端 ──hello──▶ 服务端  （握手，含音频参数协商）
客户端 ──listen(start)──▶ 服务端 （开始听，重置 ASR）
客户端 ──PCM 音频帧──▶ 服务端 （第4章管线）
客户端 ──listen(stop)──▶ 服务端 （ASR 停止，转写文本）
服务端 ──stt──▶ 客户端    （识别文本回显）
服务端 ──tts(start)──▶ 客户端 （开始播放，显示"正在说话"）
服务端 ──tts(sentence_start)──▶ 客户端
服务端 ──音频帧──▶ 客户端   （opus 流）
服务端 ──tts(sentence_end/stop)──▶ 客户端
服务端 ──abort 处理──▶ ...（打断场景双向）
```

### 3.6 心跳

- `enable_websocket_ping` 配置开关（默认有多数部署关闭，靠 TCP keepalive）。
- 客户端周期发 `{"type":"ping"}`，服务端回 `{"type":"pong","time":...}`。
- 服务端不做主动 ping（`ping_interval=None`），配合 `_check_timeout` 兜底空闲断开。

## 4. 音频接收管线

音频接收是全系统最复杂的路径，涉及「连接层解包 → VAD → ASR → 文本路由」多级。下面是完整链路。

### 4.1 链路总览

```
ESP32 麦克风 PCM(16kHz/16bit/单声道)
   │  Opus 编码 + 上行（直连 WS 或经 MQTT 网关）
   ▼
connection._route_message（接收循环）
   │  ① 绑定状态检查（bind_completed_event / need_bind → 丢弃+绑定提示音）
   │  ② MQTT 网关来源 → _process_mqtt_audio_message（解析16字节头 + AEC）
   │  ③ opus 解码为 PCM（960样本=60ms）→ asr_audio_queue.put(pcm_frame)
   ▼
asr_text_priority_thread（ASR 提供者的后台线程）
   │  从 asr_audio_queue 取 PCM → 桥接到事件循环
   ▼
receiveAudioHandle.handleAudioMessage(conn, pcm_frame)
   │  ① VAD 检测（可被唤醒抑制 2s）
   │  ② 客户端 AEC + 有语音 → 触发打断（abort）
   │  ③ 长时间无语音 → good-bye 结束语
   │  ④ conn.asr.receive_audio(conn, pcm_frame, have_voice)
   ▼
ASRProviderBase.receive_audio（生产者：缓冲 PCM）
   │  VAD 检测到语音停止（client_voice_stop）→ 触发识别
   ▼
ASRProviderBase.handle_voice_stop（并行 ASR + 声纹识别）
   │  识别文本（纯文本 or FunASR dict + speaker）
   │  长度过滤 > 0 → enqueue_asr_report + startToChat
   ▼
receiveAudioHandle.startToChat(conn, text)
   │  解析 {speaker, content} JSON（只首次保留 speaker）
   │  need_bind → 绑定引导 / 当日字数超限 → 提示
   │  正在播放且非 manual → abort
   │  handle_user_intent（第5章）→ 未被处理则走常规聊天
   ▼
conn.chat(actual_text)  → 第6章
```

### 4.2 连接层解包（✔ 已核实 connection.py）

```
# 直连 WS 二进制帧
_route_message(message):                          # 345 行
    # ① 绑定状态门控：bind_completed_event 未 set → 等待1s，超时则丢弃并播放绑定提示
    #    已确认 need_bind = True → 直接丢弃消息（设备未绑定时不处理语音/文本）
    if isinstance(message, str):                  # 文本 → 第3章路由
        await handleTextMessage(self, message)
    elif isinstance(message, bytes):              # 音频帧
        if self.vad is None or self.asr is None: return
        if self.conn_from_mqtt_gateway and len(message) >= 16:
            handled = await _process_mqtt_audio_message(message)
            if handled: return
        pcm_frame = self._decode_opus_packet(message)   # 入口直接解码，避免 VAD/ASR 重复解
        if pcm_frame:
            self.asr_audio_queue.put(pcm_frame)         # ← 入队，ASR 线程消费

_process_mqtt_audio_message(message):              # 382 行
    timestamp = int.from_bytes(message[8:12], "big")   # 16字节头：type|len|seq|ts|opus_len
    audio_data = message[16:]                          # 音频在头部之后
    pcm_frame = self._decode_opus_packet(audio_data)
    if timestamp > 0 and self.client_aec:              # 服务端AEC
        pcm_frame = self._apply_aec(timestamp, pcm_frame)
    self.asr_audio_queue.put(pcm_frame)
    return True

_apply_aec(timestamp, pcm_frame):                 # 414 行
    # aec_audio_cache: {timestamp: 扬声器PCM}（发送端 _send_to_mqtt_gateway 缓存的）
    # 1) 用互相关估计麦克风/扬声器延迟（时延对齐）
    # 2) Wiener 滤波 + 频谱相减（综合去回音）
    # 3) mic RMS < 100 → 判定无有效人声，跳过处理
    # 4) 定期清理过期缓存（_check_aec_cache_expiry）
```

关键点：
- **两种 AEC 并存的模式**：`client_aec`（ESP32 侧 SDK 自带 AEC，服务端只负责打断触发）；`conn.client_aec + MQTT` 时服务端自己做 AEC（送 `_apply_aec`）。发送端 `_send_to_mqtt_gateway` 同时缓存扬声器 PCM 用于服务端 AEC。
- Opus 解码固定 960 样本/包（= 60ms / 16kHz）。
- **解码在连接层一次完成**，入 `asr_audio_queue`；ASR 的 `asr_text_priority_thread`（后台线程）从队列取 PCM，再桥接到事件循环调用 `handleAudioMessage`——网络 I/O 与 ASR 处理解耦。

### 4.3 ASR 后台线程消费（✔ 已核实 asr/base.py 36–58）

```
open_audio_channels(conn):                     # 模块初始化时调用一次
    conn.asr_priority_thread = threading.Thread(target=asr_text_priority_thread, daemon=True).start()

asr_text_priority_thread(conn):                # 常驻线程
    while not conn.stop_event.is_set():
        message = conn.asr_audio_queue.get(timeout=1)    # 取 PCM 帧
        future = asyncio.run_coroutine_threadsafe(handleAudioMessage(conn, message), conn.loop)
        future.result()                                  # 等事件循环处理完
        # queue.Empty → continue；异常 → 记日志继续
```

### 4.3 VAD 与打断（✔ 已核实 receiveAudioHandle.py）

```
handleAudioMessage(conn, pcm_frame):
    have_voice = conn.vad.is_vad(conn, pcm_frame)      # VADProviderBase.is_vad → bool

    # 唤醒抑制：设备刚被唤醒，2s 内忽略 VAD（避免唤醒词尾音误触发）
    if conn.just_woken_up:
        have_voice = False
        若没有排定的恢复任务 → 创建 resume_vad_detection(conn)  # 2s 后置 False
        return

    # 客户端 AEC + 有语音 + 正在放音 + 非手动模式 → 立即打断
    if conn.client_aec and have_voice:
        if conn.client_is_speaking and conn.client_listen_mode != "manual":
            await handleAbortMessage(conn)

    # 长时间无语音 → 主动结束对话（say goodbye）
    await no_voice_close_connect(conn, have_voice)

    # 交给 ASR
    await conn.asr.receive_audio(conn, pcm_frame, have_voice)
```

```
no_voice_close_connect(conn, have_voice):
    if have_voice:
        conn.last_activity_time = now            # 刷新活动时间戳
        return
    if conn.last_activity_time 已初始化:
        no_voice_time = now - last_activity_time
        timeout = config.get("close_connection_no_voice_time", 120)  # 默认120s
        if not conn.close_after_chat and no_voice_time > 1000*timeout:
            conn.close_after_chat = True
            conn.client_abort = False
            if end_prompt.enable is False: 立即 conn.close()
            else: startToChat(conn, end_prompt.prompt 或默认告别语)
            # 默认："请你以```时间过得真快```未来头，用富有感情、依依不舍的话来结束这场对话吧。！"
```

### 4.4 ASR 接收与识别（✔ 已核实 asr/base.py）

```
# 开启音频通道（模块初始化时调用一次）
open_audio_channels(conn):
    启动 asr_text_priority_thread 后台线程
    # 线程循环：从 conn.asr_audio_queue 取文本消息（不是音频！）
    # 每条消息：asyncio.run_coroutine_threadsafe(handleAudioMessage(conn, message), conn.loop)
    # 注意：此队列承载已识别文本/回调，见 4.5 说明

receive_audio(conn, pcm_frame, audio_have_voice):      # 生产者
    conn.asr_audio.append(pcm_frame)                    # 累积 PCM 缓冲
    if client_listen_mode == "manual":
        return                                          # 手动模式：等 start/stop 指令才识别
    if not audio_have_voice and not conn.client_have_voice:
        conn.asr_audio = conn.asr_audio[-10:]           # 无语音：只保留最近10帧（预卷）
        return
    if interface_type != STREAM and conn.client_voice_stop:
        # 非流式：语音停止时一次性识别（listen(stop) 由 listen 处理器置位）
        pcm_bytes = b"".join(conn.asr_audio)
        if len(pcm_bytes) > 1920*15:                    # 至少15帧（~15ms/帧）才识别
            await handle_voice_stop(conn, [pcm_bytes])
        conn.reset_audio_states()
```

```
handle_voice_stop(conn, asr_audio_task):               # 并行 ASR + 声纹
    pcm_data = b"".join(asr_audio_task)
    if voiceprint_provider:  wav_data = _pcm_to_wav(pcm_data)

    asr_task       = speech_to_text_wrapper(asr_audio_task, session_id)
    voiceprint_task= voiceprint_provider.identify_speaker(wav_data, session_id)  # 有则并行

    asr_result, voiceprint_result = await asyncio.gather(两个, return_exceptions=True)

    # FunASR dict 结果 → 附加 speaker; 纯文本 → _build_enhanced_text 包 JSON
    raw_text → enhanced_text（可能为 {"speaker": .., "content": ..} JSON）
    文本长度(去标点) > 0:
        enqueue_asr_report(conn, enhanced_text, audio_snapshot)
        await startToChat(conn, enhanced_text)
```

```
speech_to_text_wrapper(pcm_data, session_id):
    # 磁盘空间检查（剩余 < 2倍音频 → 报错）
    # 三种投递方式：
    #   ① prefers_temp_file → build_temp_file 生成临时 WAV
    #   ② requires_file 且不偏好临时文件 → save_audio_to_file 持久 WAV（asr_<module>_<sid>_<uuid>.wav）
    #   ③ 直接 PCM bytes 传 speech_to_text
    # 结束清理临时/持久文件（delete_audio_file 控制）
    return await speech_to_text(pcm_data, session_id, artifacts)
```

### 4.5 流式 vs 非流式 ASR 差异（✔ 已核实 dto.py）

| 维度 | STREAM | NON_STREAM / LOCAL |
|---|---|---|
| 识别触发 | 音频帧实时送入识别 | 语音停止后一次性识别 |
| voice_stop 处理 | `asr._send_stop_request(...)`（listen 处理器） | `handle_voice_stop(conn)`（本地拼 PCM） |
| 中间结果 | 增量返回 | 无 |
| 参考实现 | FunASR 流式模式 | FunASR 非流式 / 其他本地 ASR |

`asr_text_priority_thread` 中的 `handleAudioMessage` 是**文本结果处理**（同一函数名在 `receiveAudioHandle.py`，线程安全桥接到事件循环），例如流式 ASR 每识别一段就投递一次——这解释了为什么远程 ASR 每连接独立实例：其回调/线程与连接绑定。

## 5. 意图处理

### 5.1 总入口 `handle_user_intent`（✔ 已核实 intentHandler.py）

```
handle_user_intent(conn, text) → bool(是否已处理):
    # ① 预处理：{"speaker":..,"content":..} JSON → 提取 content 用于意图分析
    #    保存 conn.current_speaker
    # ② 明确退出命令：去标点后与 conn.cmd_exit 列表逐条比较
    #    命中 → send_stt_message + conn.close() → return True
    # ③ 唤醒词检测：checkWakeupWords(conn, filtered_text)（含唤醒词组合/后缀词表）
    #    命中 → 播放唤醒提示音并 return True
    # ④ 若 conn.intent_type == "function_call"（LLM 支持 function calling 模式）：
    #    直接返回 False → 走 chat() 常规对话（不再做意图分析）
    # ⑤ 否则 LLM 意图分析：
    intent_result = await analyze_intent_with_llm(conn, text)   # conn.intent.detect_intent(...)
    if not intent_result: return False
    conn.sentence_id = str(uuid.uuid4().hex)        # 会话开始生成 sentence_id
    return await process_intent_result(conn, intent_result, text)
```

### 5.2 `process_intent_result`：意图 JSON 分发（✔ 已核实）

```
process_intent_result(conn, intent_result, original_text):
    intent_data = json.loads(intent_result)

    if "function_call" in intent_data:
        function_name = intent_data["function_call"]["name"]

        # —— 情况A：continue_chat：不做处理，走常规聊天 ——
        if function_name == "continue_chat": return False

        # —— 情况B：result_for_context：带上下文（时间/日期/农历）直接问答 ——
        if function_name == "result_for_context":
            send_stt_message(conn, original_text)
            conn.client_abort = False
            executor.submit(process_context_result):
                dialogue.put(user msg)
                context_prompt = "当前时间/今天日期/农历 + 请根据以上信息回答..." + original_text
                response = conn.intent.replyResult(context_prompt, original_text)  # 事件循环桥接
                if response: speak_txt(conn, response)
            return True

        # —— 情况C：普通工具调用 ——
        function_args 规范化（dict→JSON字符串）
        function_call_data = {"name", "id": uuid4.hex, "arguments": JSON字符串}
        send_stt_message(conn, original_text)     # 回显识别文本
        conn.client_abort = False
        enqueue_tool_report(conn, function_name, tool_input)   # 上报（先发状态）
        executor.submit(process_function_call):
            dialogue.put(user msg)
            result = conn.func_handler.handle_llm_function_call(conn, function_call_data)
                     # 统一工具处理器（第7章），timeout = config["tool_call_timeout"] 默认30s
                     # 超时 → ActionResponse(action=ERROR, "工具调用超时，请一会再试下哈")
            enqueue_tool_report(conn, function_name, tool_input, result)   # 补结果上报
            按 result.action 分发：
                RESPONSE → speak_txt(conn, result.response)           # 直接回复
                REQLLM   → dialogue.put(tool msg) + intent.replyResult # 让LLM润色后再回复
                NOTFOUND/ERROR → speak_txt(conn, response或result)    # 提示
                其他（NONE/兼容旧 action）→ speak_txt(conn, response或result)
        return True
    return False
```

`speak_txt(conn, text)`（✔ 已核实）：
```
store_tts_text(sentence_id, text)                          # 记录文本映射
tts_text_queue.put(FIRST + ACTION)                          # TTS 文本级开始信号
tts_one_sentence(conn, TEXT, content_detail=text)          # 常规 TTS（批量入队）
tts_text_queue.put(LAST + ACTION)                          # TTS 文本级结束信号
dialogue.put(Message(role="assistant", content=text))
```

### 5.3 Intent 提供者接口（✔ 已核实 intent/base.py）

```
class IntentProviderBase(ABC):
    async def detect_intent(conn, dialogue_history, text) -> str:
        """返回意图 JSON 字符串，如 {"function_call": {"name": "continue_chat", "arguments": {}}}"""
    …
# 默认实现 intent_llm.py：
detect_intent(conn, dialogue_history, text):
    # ① 用函数工具列表组装系统提示（get_intent_system_prompt(functions_list)）
    #    包括：插件函数 + MCP 工具 + 音乐相关 handler + Home Assistant 设备（若有）
    # ② 取最近 N=4 轮对话（history_count=4）作为上下文
    # ③ 调 LLM response_no_stream（result_for_context 规则等提示词）
    # ④ 解析 JSON；若继续对话 → {"function_call": {"name": "continue_chat"}}
    #    并且清理 dialogue 中的 tool/function 消息（防污染）
# 兜底 function_call.py：恒返回 continue_chat（未配置深度意图时总走常规聊天）
```

### 5.4 意图与 chat() 的关系

```
startToChat → handle_user_intent(text)
   │ return True  （意图已处理：退出/唤醒词/工具调用）     → 本轮回合结束
   └ return False （continue_chat 或无意图模块）           → send_stt_message → conn.chat(text)
```

设计意图：把「时间查询」「设备控制」「退出」等高频意图**前置**拦截，避免每次都触发完整 LLM 对话；`function_call` 模式则完全交给大模型自行决定工具调用（第 7 章）。

## 6. 对话核心 chat()

`ConnectionHandler.chat(query, depth=0)` 是整个系统的心脏：一次调用可能因为工具调用递归多次。所有关键行为已对照源码核实（1052–1501）。

### 6.1 顶层调用与递归约定

```
chat(query, depth=0):
    current_sentence_id = 局部保存（防止递归被新任务覆盖）

    if depth == 0:                                   # 顶层：新一轮对话开始
        current_sentence_id = uuid4().hex            # 生成新 sentence_id
        self.sentence_id = current_sentence_id       # 写入共享属性（音频/TTS 据此区分轮次）
        dialogue.put(Message(role="user", content=query))
        tts_text_queue.put(FIRST + ACTION)           # 通知 TTS：文本级信号（新句子开始）
    else:                                            # 递归（工具结果回来）：沿用当前 sentence_id
        current_sentence_id = self.sentence_id

    MAX_DEPTH = 5
    force_final_answer = False
    if depth >= MAX_DEPTH:                           # 深度保护：禁工具强制回答
        force_final_answer = True
        dialogue.put(Message(role="user",
            content="[系统提示] 已达到最大工具调用次数限制，请你基于目前已经获取的所有信息，
                     直接给出最终答案。不要再尝试调用任何工具。"))
```

### 6.2 工具函数装配

```
    functions = None
    if  conn.intent_type == "function_call"
        and 有 func_handler
        and not force_final_answer:
        functions = list(self.func_handler.get_functions())   # 所有可用工具定义（第7章）
        if depth == 0:
            functions.append(DIRECT_ANSWER_TOOL)   # 仅顶层注入 direct_answer 虚拟工具
            # 递归（depth>0）不注入，避免模型在文本回复时再调 direct_answer 造成循环
```

### 6.3 LLM 调用与记忆注入

```
    response_message = []
    try:
        memory_str = None
        if self.memory is not None and query:      # query 非空（用户发问）才查记忆
            memory_str = await memory.query_memory(query)   # 桥接事件循环

        # 说话人身份注入 system（仅首次出现时注入一次，避免每轮重复诱导称呼）
        speaker_for_system = None
        cs = current_speaker.strip()
        if cs 非空 且 != "未知说话人" 且 未在 system_introduced_speakers:
            system_introduced_speakers.add(cs); speaker_for_system = cs

        if intent_type == "function_call" and functions 非空:
            llm_responses = llm.response_with_functions(session_id,
                dialogue.get_llm_dialogue_with_memory(memory_str, voiceprint配置, speaker_for_system),
                functions=functions)
        else:
            llm_responses = llm.response(session_id,
                dialogue.get_llm_dialogue_with_memory(...))
    except Exception: 记日志，return None
```

### 6.4 流式响应处理（核心循环）

```
    tool_call_flag = False
    tool_calls_list = []          # [{id, name, arguments}]，支持多工具并行
    content_arguments = ""        # 文本形式的工具调用累积
    emotion_flag = True

    for response in llm_responses:
        if conn.client_abort: break                    # 用户打断 → 退出
        if 使用 response_with_functions:
            content, tools_call = response             # (文本增量, 结构化工具调用)
            if content: content_arguments += content
            if content_arguments.startswith("<tool_call>"):   # 文本格式工具调用开始
                tool_call_flag = True
            if tools_call 非空:
                tool_call_flag = True
                _merge_tool_calls(tool_calls_list, tools_call)  # 合并并行调用

            # ★ direct_answer 流式实时播报（安全缓冲 5 字符防 JSON 泄漏）
            for tc in tool_calls_list:
                if tc["name"] == "direct_answer":
                    da_text = _extract_direct_answer_response(tc["arguments"])
                    未发送部分 → 清理垃圾 → tts_text_queue.put(MIDDLE + TEXT + 增量)
        else:
            content = response                          # 普通流式文本

        # 情绪表情：一轮对话只在开头获取一次（features.emoji 开启时）
        if emotion_flag and content 非空:
            asyncio桥接 textUtils.get_emotion(conn, content)
            emotion_flag = False

        # 纯文本（非工具调用）→ 实时送 TTS
        if content 非空 and not tool_call_flag:
            response_message.append(content)
            tts_text_queue.put(MIDDLE + TEXT + content)

    异常处理：错误时送系统错误提示文案（get_system_error_response(config)）
```

### 6.5 工具调用执行

```
    if tool_call_flag:
        bHasError = False

        # ① 文本格式工具调用 <tool_call>...</tool_call> → 提取 JSON
        if len(tool_calls_list) == 0 and content_arguments:
            a = extract_json_from_string(content_arguments)
            if a 可解析:  push {id: uuid4, name, arguments: json.dumps}
            else:        bHasError = True; response_message.append(原内容)

        if not bHasError and len(tool_calls_list) > 0:
            # ② 分离 direct_answer 与真实工具
            direct_answer_calls = [name=="direct_answer"]
            real_tool_calls     = [name!="direct_answer"]

            # —— direct_answer：流式已播报，补发剩余 + 写对话历史 ——
            for tc in direct_answer_calls:
                da_response = _extract_direct_answer_response(arguments)
                补发缓冲区剩余部分 → MIDDLE+TEXT
                store_tts_text(sentence_id, da_response)
                dialogue.put(Message(role="assistant", content=da_response))
            if not real_tool_calls:
                if depth==0: tts_text_queue.put(LAST+ACTION)   # 结束本轮
                return

            # ③ 并行执行所有真实工具
            futures = []
            for tool_call_data in tool_calls_list:
                enqueue_tool_report(name, tool_input)          # 上报"调用中"
                future = run_coroutine_threadsafe(
                    func_handler.handle_llm_function_call(conn, tool_call_data), loop)
                futures.append((future, tool_call_data, tool_input))

            tool_call_timeout = config.get("tool_call_timeout", 30)   # 默认30s
            tool_results = []
            for future, tool_call_data, tool_input in futures:
                try:
                    result = future.result(timeout=tool_call_timeout)
                    tool_results.append((result, tool_call_data))
                    enqueue_tool_report(..., result)           # 上报"结果"
                except Exception:
                    tool_results.append((ActionResponse(ERROR, "哎呀，网络遇到点问题，请稍后再试下！"), data))
                    enqueue_tool_report(..., str(e))           # 上报错误

            # ④ 统一处理结果（可能递归 chat）
            _handle_function_result(tool_results, depth=depth, streamed_text=streamed_text)

    # 收尾：普通文本 → 写对话历史 + LAST 信号（仅顶层）
    else:
        if response_message 非空:
            拼接 → store_tts_text + dialogue.put(assistant)
        if depth == 0:
            tts_text_queue.put(LAST+ACTION)
            DEBUG 日志打印 get_llm_dialogue()
        return True
```

### 6.6 `_handle_function_result`（✔ 已核实 1394–1501）

```
_handle_function_result(tool_results, depth, streamed_text=""):
    need_llm_tools = []    # 需要 LLM 根据工具结果生成回复
    record_tools   = []    # 直接记录调用链，不调用 LLM

    for result, tool_call_data in tool_results:
        if result.action in [RESPONSE, NOTFOUND, ERROR]:
            text = result.response or result.result
            if streamed_text 且 text in streamed_text:
                跳过重复 TTS（已流式播报过）
            else:
                tts.tts_one_sentence(conn, TEXT, content_detail=text)   # 直接播报
                store_tts_text(sentence_id, text)
            dialogue.put(Message(role="assistant", content=text))       # 写历史
        elif result.action == REQLLM:      need_llm_tools.append(...)
        elif result.action == RECORD:      record_tools.append(...)
        else: pass

    # ★ RECORD：写入完整三段式调用链但不调 LLM
    #   assistant(tool_calls) → tool(result) → assistant(response)
    #   让模型从历史中学到工具调用模式
    if record_tools:
        dialogue.put(Message(role="assistant", tool_calls=[{id,function{arguments,name},type,index},...]))
        for result, data in record_tools:
            dialogue.put(Message(role="tool", tool_call_id=data["id"]或uuid4, content=result.result))
        dialogue.put(Message(role="assistant", content="，".join(responses)))

    # ★ REQLLM：递归调用 —— 把工具结果带给 LLM 生成最终回复
    if need_llm_tools:
        dialogue.put(Message(role="assistant", tool_calls=[...]))   # 标准 assistant 工具调用消息
        for result, data in need_llm_tools:
            dialogue.put(Message(role="tool", tool_call_id=data["id"]或uuid4, content=result.result))
        self.chat(None, depth=depth + 1)          # ← 递归入口（query=None，不重新查记忆）
```

### 6.7 关键辅助函数（✔ 已核实 1769–1849）

```
_extract_direct_answer_response(arguments_json_str):
    # 从 direct_answer 的 arguments JSON 里贪婪提取 "response": "..." 值
    # 容错处理流式不完整 JSON（提取失败返回空）

_clean_response_garbage(text):
    # 清理 direct_answer 流式增量里的 JSON 闭合符号残留（}、" 等）

_merge_tool_calls(tool_calls_list, tools_call):
    # 合并多次流式返回的结构化工具调用（OpenAI 风格 delta 合并）
    # 支持并行多工具：按 index 合并、补全 id/name/arguments
```

### 6.8 完整工具调用流程图

```
chat("关灯", depth=0)
  │ sentence_id=S1, FIRST信号, 注入 tools+direct_answer
  ▼
LLM 流式: <tool_call>{"name":"home_assistant_control","arguments":{"entity":"灯","action":"关"}}</tool_call>
  │ tool_call_flag=True → 提取 JSON → tool_calls_list=[...]
  ▼
并行执行 handle_llm_function_call → 设备IOT 控制"关灯"成功
  │ ActionResponse(action=REQLLM, result="灯已关闭")
  ▼
_handle_function_result: assistant(tool_calls) + tool("灯已关闭") 写入历史
  ▼
chat(None, depth=1)     ← 递归，force_final_answer=False，不注入 direct_answer
  │ LLM 基于工具结果生成："好的，已经帮你把灯关掉啦！"
  ▼
MIDDLE+TEXT 流式 → TTS → 播放
LAST信号 → 结束
```

**为什么需要 MAX_DEPTH=5**：防止模型陷入"查了又查"的无限工具循环；到达深度后强制基于已有信息回答。

## 7. 工具系统

### 7.1 两套 ToolType：新老体系并存（✔ 已核实）

代码库中存在**两套工具类型枚举**，理解它是理解全工具链路的关键：

| 体系 | 文件 | 枚举 |
|---|---|---|
| 老（插件式） | `plugins_func/register.py` | `ToolType(NONE=1, WAIT=2, CHANGE_SYS_PROMPT=3, SYSTEM_CTL=4, IOT_CTL=5, MCP_CLIENT=6)` |
| 新（统一执行器） | `tools/base/tools_types.py` | `ToolType(SERVER_PLUGIN, SERVER_MCP, DEVICE_IOT, DEVICE_MCP, MCP_ENDPOINT)` |

- 老体系还定义了 `Action`（`ERROR=-1 / NOTFOUND=0 / NONE=1 / RESPONSE=2 / REQLLM=3 / RECORD=4`）与 `ActionResponse(action, result, response)`——**chat() 与意图处理器消费的就是这套 Action**。
- 新体系（`ToolDefinition + ToolExecutor`）通过 `unified_tool_manager` 把五类执行器统一起来，最终执行时仍返回 `ActionResponse`。

### 7.2 插件注册（✔ 已核实 register.py + loadplugins.py）

```
register_function(name, desc, type=None)   # 装饰器
    → all_function_registry[name] = FunctionItem(name, desc, func, type)
    → module_func_map[func.__module__.split(".")[-1]].append(name)   # 模块→函数列表映射

register_device_function(name, desc, type=None)   # 设备级函数装饰器（仅登记日志）

DeviceTypeRegistry:
    generate_device_type_id(descriptor) = f"{name}:{sorted(properties)}:{sorted(methods)}"
    # 设备类型签名：同构设备（同能力）共享同一组函数
```

```
# loadplugins.py
auto_import_modules(package_name)  # pkgutil.walk_packages → 递归 import 包内所有模块
# 工具初始化时：auto_import_modules("plugins_func.functions") 触发所有 @register_function 注册
```

### 7.3 统一工具处理器（✔ 已核实 unified_tool_handler.py）

```
UnifiedToolHandler(conn):                       # conn.func_handler（connection 持有）
    tool_manager = ToolManager(conn)
    # 创建 5 个执行器并注册（按新 ToolType 分类）
    ServerPluginExecutor / ServerMCPExecutor / DeviceIoTExecutor
    DeviceMCPExecutor  / MCPEndpointExecutor

async _initialize():
    auto_import_modules("plugins_func.functions")       # ① 插件注册
    await server_mcp_executor.initialize()              # ② 服务端 MCP 客户端
    await _initialize_mcp_endpoint()                    # ③ MCP 接入点（config.mcp_endpoint）
    _initialize_home_assistant()                        # ④ HA 设备注入提示词（可选）
    finish_init = True
    current_support_functions() → 打印所有支持的工具名

get_functions() → tool_manager.get_function_descriptions()   # OpenAI tools 格式
register_iot_tools(descriptors) → device_iot_executor + refresh_tools()
cleanup() → server_mcp_executor.cleanup() + mcp_endpoint_client.close()
```

### 7.4 统一工具管理器（✔ 已核实 unified_tool_manager.py）

```
ToolManager(conn):
    executors: {ToolType → ToolExecutor}
    _cached_tools / _cached_function_descriptions      # 双重缓存

    get_all_tools():                                    # 遍历所有执行器聚合工具
        缓存命中直接返回
        冲突检测：同名工具 → 警告"工具名称冲突: {name}"（后者覆盖）
    get_function_descriptions():                        # OpenAI 格式描述列表
    execute_tool(tool_name, arguments) → ActionResponse:
        工具不存在 → ActionResponse(NOTFOUND, "工具 {name} 不存在")
        执行器未注册 → ActionResponse(ERROR, ...)
        await executor.execute(conn, tool_name, arguments)
    refresh_tools(): 缓存失效（IOT 能力变化时调用）
```

### 7.5 五类执行器分工

| 执行器 | 工具来源 | 典型工具 |
|---|---|---|
| ServerPluginExecutor | `plugins_func.functions/*`（@register_function） | 天气、新闻、时间、handle_exit_intent… |
| ServerMCPExecutor | 配置的 MCP 服务器（服务端发起） | 各 MCP 服务工具 |
| DeviceIoTExecutor | 设备 hello 上报的 descriptors（`iot` 消息） | commx_xxx 设备控制 |
| DeviceMCPExecutor | 设备内置 MCP（`mcp` 消息） | 设备本地功能 |
| MCPEndpointExecutor | `config.mcp_endpoint`（如 `xx/mcp/`） | 远程 MCP 端点 |

### 7.6 IOT/MCP 消息与工具系统的对接（✔ 已核实）

```
IotTextMessageHandler.handle(conn, data):
    descriptors → conn.func_handler.register_iot_tools(descriptors)
                  # DeviceIoTExecutor 根据 descriptor 生成设备类型函数
    states → conn.handleIotStatus(...)               # 更新设备状态

McpTextMessageHandler.handle(conn, data):
    payload → handle_mcp_message(conn, conn.mcp_client, payload)
              # DeviceMCP：设备上报的 MCP 输入/输出请求
```

### 7.7 一次完整工具调用链路（recap）

```
LLM 输出 <tool_call>或在 tools_calls 中声明
   → chat() 收集 tool_calls_list
   → conn.func_handler.handle_llm_function_call(conn, {name,id,arguments})
       → tool_manager.execute_tool(name, args)
           → 定位 ToolType → 对应 executor.execute()
               → 返回 ActionResponse(action, result, response)
   → chat()/_handle_function_result 按 Action 分发（RESPONSE/REQLLM/RECORD…）
```

**Action.RECORD 特例**：不调用 LLM，直接把 `assistant(tool_calls) → tool(result) → assistant(response)` 三段式写入对话历史，让模型从历史中**学到工具调用模式**（few-shot 记忆式）。

## 8. LLM 对话构建

### 8.1 Message 与 Dialogue（✔ 已核实 utils/dialogue.py）

```
Message:  # 对话历史单个条目
    role: str                # "system" / "user" / "assistant" / "tool"
    content: str
    uniq_id: str             # 唯一标识（消息时间戳字段）
    tool_calls: list         # 该条 assistant 消息的函数调用列表
    tool_call_id: str        # tool 消息对应的调用 id
    is_temporary: bool       # 临时消息（非持久，用于 few-shot，不入数据库）

Dialogue.put(message: Message):         # 追加消息（入内存+入数据库）
Dialogue.getMessages() -> list[Message]:  # 读取全部历史
```

```
Dialogue.getMessages() 序列化规则（给 LLM 的 messages 格式）：
    role == "assistant" 且带 tool_calls → {"role": "assistant",
                                           "content": None,
                                           "tool_calls": [...]}
    role == "tool"                       → {"role": "tool",
                                           "tool_call_id": msg.tool_call_id,
                                           "content": msg.content}
    其他                              → {"role": role, "content": content}
```

### 8.2 带记忆的对话构建（✔ 已核实）

```
get_llm_dialogue_with_memory(memory_str, voiceprint_config, current_speaker):
    system_message = copy(get_system_prompt())
    system_message.content = system_message.content.replace(
        "{{current_time}}", 当前 HH:MM)
    if memory_str:          # 有记忆 → 插入 <memory> 动态系统提示
        system_message.content += f"<memory>\n{memory_str}\n</memory>\n"
    if voiceprint_config and voiceprint_config.enable:  # 声纹
        system_message.content += (
            f"<speaker_info>\n当前说话人: {current_speaker}\n</speaker_info>\n")

    dialogue = [system_message]
    for m in self.getMessages():
        if m.is_temporary:           # 临时消息（few-shot）插在真实历史之前
            dialogue.insert(-1, 序列化(m))
        else:
            dialogue.append(序列化(m))
    _ensure_tool_calls_complete(dialogue)   # 兜底：工具调用补一条中断消息

get_llm_dialogue() → get_llm_dialogue_with_memory(None, None)   # 无记忆版本
```

```
_ensure_tool_calls_complete(dialogue):   # 防止模型因历史截断而误继续 tool_calls
    for i, m in enumerate(dialogue):
        if m.role == "assistant" and m.tool_calls:
            if i+1 >= len(dialogue) or dialogue[i+1].role != "tool":
                insert 占位 tool 消息 {"tool_call_id": ..., 
                                      "content": '{"status": "interrupted"}'}
```

```
update_system_message(content)   # 运行时替换系统提示（工具集变化后）
```

### 8.3 LLM 基类三方法（✔ 已核实 providers/llm/base.py）

```
LLMProviderBase:
    response(system_prompt, user_content: Message) -> str          # 抽象：单轮
    response_no_stream(system_prompt, user_content, *args, **kwargs) -> str
        # 默认实现：把 system_prompt + user_content 拼成 messages 调 response
    response_with_functions(messages, tools=None, *args, **kwargs) -> Generator[(token, None)]
        # 默认实现 yield 完整文本；子类实现真正的流式+工具调用解析
```

```
核心调用方对照：
    chat() → llm.response_with_functions(dialogue, tools,
                                         max_tokens, temperature,
                                         top_p, tool_choice, ...)
    remember_memory → llm.response_no_stream(short_term_memory_prompt, msgStr,
                                             max_tokens=2000, temperature=0.2)
    generate_title / intent / emoji → 各自 response_no_stream
```

### 8.4 函数提示词格式（✔ 已核实 utils/system_prompt.py）

```
get_system_prompt_for_function(functions) -> str
    # 在基础 system prompt 上追加 "TOOLS USE" 说明：
    # 可用工具 JSON 数组嵌入 system prompt（对不原生支持 function calling
    # 的模型，用文本协议 <tool_call> 触发工具）
    # 返回: base_prompt + 工具调用格式说明 + json.dumps(functions, ensure_ascii=False)
```

### 8.5 Function Calling 兼容层（✔ 已核实 connection.py）

```
_inject_tool_call_fewshot():     # 对不支持原生 tools 的模型注入 few-shot
    if 模型支持原生 tools: return  # sample_func: get_llm_response_async 校验
    few_shot_msgs = load_fewshot(fewshot_da_001, "fewshot_da_001")
        # direct_answer 示例 + handle_exit_intent 示例（JSON 内嵌）
    for msg in few_shot_msgs: dialogue.put(Message(**msg, is_temporary=True))
    # 正样本放在动态 system 提示之后 → 命中前缀缓存（LLM 优化）
```

```
LLM 侧统一的 FunctionCall 解析（流式，兼容两种协议）：
    原生协议: stream_options.include_usage → delta.tool_calls 增量拼接
    文本协议: 正则提取 <tool_call>...</tool_call>（可多段拼接）
    → ToolCall(name, call_id, arguments)
```

```
direct_answer 工具（✔ 已核实 chat()）:
    chat(dialogue, user, last_input_text, date_time, chat_id, *args, depth=0):
        if depth == 0:
            # 仅首轮注入 direct_answer
            direct_answer_tools = [
                {function: direct_answer, description: ...}
            ]
            functions += direct_answer_tools
            fewshot_da_001 相关 few-shot 注入
            force_final_answer: bool          # depth>=MAX_DEPTH 时 True
            functions += [{function: force_final_answer, description: ...}]
            if force_final_answer:
                system_prompt 追加 "You must use force_final_answer."
        response = llm.response_with_functions(...)
        tool_call_flag = False
        tool_calls_list = []
        for token, tool_calls in response:
            tool_call_flag |= tool_calls
            拼接 token/工具调用
        if tool_call_flag:
            tool_calls_list = parse_function_calls(tool_calls_str)
            if 无有效工具调用 → 返回拼接文本（当对话回复返回）
        # --- 递归出口 ---
        if not tool_call_flag:
            if len(tool_calls_list) == 1 and 唯一调用是 direct_answer:
                returns = _extract_direct_answer_response(dialogue)
                if returns: return returns["content"], False
            return response_str, False
        # --- 工具执行循环 ---
        for call in tool_calls_list:
            _handle_function_result(dialogue, call)    # 见 6.6
            if stop_response: return
        if depth+1 >= MAX_DEPTH:  # 仍未收敛 → 强制 final answer
            return response_str, False
        return chat(dialogue, user, last_input_text, date_time, chat_id,
                    *args, depth=depth+1)   # 递归进入下一轮工具调用
```

## 9. 记忆系统

### 9.1 记忆基类（✔ 已核实 providers/memory/base.py）

```
MemoryProviderBase:
    def set_llm(llm)                          # 注入 LLM（记忆摘要用）
    async def save_memory(msgs, session_id)   # 会话结束时压缩保存
    async def query_memory(query) -> str      # 检索记忆返回字符串
    def init_memory(role_id, llm, **kwargs)   # 初始化（角色维度隔离）
```

### 9.2 本地短时记忆（✔ 已核实 mem_local_short.py）

```
MemoryProvider(config, summary_memory):
    self.short_memory = ""
    self.save_to_file = True
    self.memory_path = get_project_dir() + "data/.memory.yaml"

    init_memory(role_id, llm, summary_memory, save_to_file=True):
        # 角色维度：同 role_id 共享一份记忆（一机多角色切换）
        load_memory(summary_memory)

    load_memory(summary_memory):
        if summary_memory 或 save_to_file=False:
            short_memory = summary_memory      # 云端/API 直接给，不落本地文件
        else:
            key = self.role_id
            all_memory = yaml.safe_load(data/.memory.yaml) or {}
            short_memory = all_memory[role_id]

    save_memory_to_file():
        all_memory[role_id] = short_memory     # yaml.dump(allow_unicode=True)
```

```
async save_memory(msgs, session_id) -> str:
    if len(msgs) < 2: return None             # 过短不总结
    if self.llm is None: return None

    # ① 构造总结输入
    msgStr = ""
    for msg in msgs:
        content = msg.content
        # 兼容 ASR 带情绪/语言标签的 JSON content（{"content": "..."}）
        if content 以 { 开头且以 } 结尾: 尝试解析 json 取 "content"
        msgStr += f"User: {content}\n" / f"Assistant: {content}\n"
    if short_memory: msgStr += f"历史记忆：\n{short_memory}"   # 带上旧记忆增量更新
    msgStr += f"当前时间：{time.strftime('%Y-%m-%d %H:%M:%S')}"

    # ② 调用 LLM 压缩
    if save_to_file:
        result = llm.response_no_stream(
            short_term_memory_prompt, msgStr,
            max_tokens=2000, temperature=0.2)
        json_str = extract_json_data(result)     # 兼容 ```json 代码块
        json.loads(json_str)                     # 校验 JSON 合法性
        short_memory = json_str
        save_memory_to_file()
    else:
        # save_to_file=False → 调用 Java 端聊天记录总结接口
        await generate_and_save_chat_summary(session_id or role_id)

async query_memory(query) -> str:
    return self.short_memory                    # 整体记忆全文返回
```

### 9.3 时空记忆编织者 Prompt 核心（✔ 已核实）

```
# 主题风格：动态记忆网络，有限空间保留关键信息，维护信息演变轨迹
# 三维度记忆评估（每次更新必执行）：
    时效性 40% / 情感强度 35% / 关联密度 25%
# 动态更新机制：
    名字变更：旧名移入"曾用名"，记录时间轴，追加身份蜕变记忆
# 空间优化策略（总字数 ≥900 触发）：
    删除权重分 <60 且 3 轮未提及的信息
    合并相似条目（保留时间戳最近的）
# 输出格式：必须为可解析 JSON 字符串，无解释/注释
{
  "时空档案": {"身份图谱": {"现用名": "", "特征标记": []},
               "记忆立方": [{"事件": "", "时间戳": "", "情感值": 0.9,
                             "关联项": [], "保鲜期": 30}]},
  "关系网络": {"高频话题": {"职场": 12}, "暗线联系": []},
  "待响应":   {"紧急事项": [], "潜在关怀": []},
  "高光语录": []
}
```

```
extract_json_data(json_code):                  # 兼容两种 LLM 输出
    if 含 ```json ... ``` → 截取中间
    else → 直接 json.loads
```

### 9.4 记忆如何被使用（recap）

```
会话结束（close）→ remember_memory 线程:
    msgs = dialogue.getMessages()（过滤最新的听/说内容）
    await memory.save_memory(msgs, session_id)

每轮对话（第六/八章）:
    memory_str = await memory.query_memory("")
    dialogue = get_llm_dialogue_with_memory(memory_str, voiceprint, speaker)
        # 记忆全文以 <memory> 块注入系统提示，持续引导个性化
```

## 10. 提示词工程

### 10.1 提示词管理器（✔ 已核实 prompt_manager.py）

```
PromptManager(config, logger):
    self.base_prompt_template      # 基础模板（config.prompt_template 或默认 agent-base-prompt.txt）
    self.context_provider = ContextDataProvider(config, logger)   # 设备上下文源
    self.context_data = {}         # 动态上下文缓存
    self.cache_manager / CacheType # 全局缓存（见 2.6）

    _load_base_template():
        # 从缓存 CacheType.CONFIG 读 "prompt_template:{path}"
        # 未命中 → 读文件 → 缓存（CONFIG 类型不自动过期）
        # 模板文件中可直接引用 Jinja2 变量占位符（local_address/weather_info 等）

    get_quick_prompt(user_prompt, device_id) -> str:
        # DEVICE_PROMPT 缓存：{device_prompt:{device_id}} 命中直接返回
        # 未命中 → 缓存传入的 user_prompt → 返回
```

### 10.2 上下文注入源（✔ 已核实）

```
_get_current_time_info() -> (today_date, today_weekday, lunar_date):
    current_time.py:
        get_current_time()      → "HH:MM"（{{current_time}} 在构建对话时替换，见 8.2）
        get_current_date()      → "YYYY-MM-DD"
        get_current_weekday()   → WEEKDAY_MAP[strftime(%A)] → "星期一"...
        get_current_lunar_date()→ cnlunar.Lunar(now) → "二〇二六年八月廿二" 格式

_get_location_info(client_ip) -> str:
    # LOCATION 缓存 → 未命中调 util.get_ip_info(client_ip) → city → 缓存

_get_weather_info(conn, location) -> str:
    # WEATHER 缓存 → 未命中调 plugins_func.functions.get_weather
    # 关键：线程池线程内调异步函数 —— Windows 兼容方案：
    #   conn.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_call()))
    #   + threading.Event.wait(timeout=10) 等结果（不能 run_coroutine_threadsafe().result()）
    # 结果 ActionResponse → weather_report = result.result → 缓存
```

### 10.3 上下文更新流程（✔ 已核实）

```
update_context_info(conn, client_ip):
    # 模板含 local_address/weather_info → 刷新位置+天气缓存（提前预热）
    # 模板含 dynamic_context → self.context_data = context_provider.fetch_all(device_id)
    # 在构建提示词前同步调用（连接建立后）
```

```
build_enhanced_prompt(user_prompt, device_id, client_ip=None) -> str:
    if not base_prompt_template: return user_prompt
    # ① 时间：实时获取（不缓存）
    # ② 位置/天气：仅从缓存取（update_context_info 已预热）
    # ③ 语言：selected_module.TTS 对应配置的 language（默认"中文"）
    # ④ Jinja2 渲染：
    template.render(
        base_prompt=user_prompt,          # 用户配置的个性提示词
        current_time="{{current_time}}",  # 占位符，对话时替换
        today_date, today_weekday, lunar_date,
        local_address, weather_info,
        emojiList=EMOJI_List,             # 21 个情绪 emoji
        device_id, client_ip,
        dynamic_context=self.context_data,
        language=language)
    # ⑤ 缓存到 DEVICE_PROMPT（设备级），下次 get_quick_prompt 直接命中
```

```
EMOJI_List（情绪符号池）: 😶🙂😆😂😔😠😭😍😳😲😱🤔😉😎😌🤤😘😏😴😜🙄
WEEKDAY_MAP: Monday→星期一 ... Sunday→星期日
```

### 10.4 提示词最终形态（recap）

```
系统提示 = base_prompt_template(Jinja2 渲染)
        + 函数调用说明（见 8.4，工具集变化后重建）
        + <memory> 记忆块（见 8.2，轮询注入）
        + <speaker_info> 声纹信息（若启用）
        + 时间/日期/星期/农历/位置/天气/动态上下文
```

## 11. TTS 管线

### 11.1 TTS 消息 DTO（✔ 已核实 dto/dto.py）

```
SentenceType: FIRST / MIDDLE / LAST        # 句首 / 句中 / 句尾
ContentType:  TEXT  / FILE  / ACTION       # 文本段 / 音频文件 / 动作指令
InterfaceType: DUAL_STREAM / SINGLE_STREAM / NON_STREAM   # 流式接口类型

TTSMessageDTO(sentence_id, sentence_type, content_type,
              content_detail=None, content_file=None)
# 送入 tts_text_queue 的工作单元
```

### 11.2 TTS 基类初始化（✔ 已核实 tts/base.py）

```
TTSProviderBase(config, delete_audio_file):
    # 双队列：文本消化队列 + 音频发送队列
    self.tts_text_queue  = queue.Queue()    # 文本/文件 → TTS 合成
    self.tts_audio_queue = queue.Queue()    # 合成音（Opus）→ 发送线程
    self.tts_audio_first_sentence = True
    self._sentence_text_map = {}            # sentence_id → 文本（流式字幕，最多5条）

    # 替换词加载（config.correct_words: ["原文|替换", ...]）
    # 最长匹配优先：按 key 长度降序排，re.escape 后以 "|" 连接
    self._correct_words_pattern      # 正向：原文→替换（合成前应用）
    self._reverse_words_pattern      # 反向：替换→原文（字幕/上报还原）
    self._words_by_first_char        # 首字分组的滑动窗口字典（跨分片匹配）

    # 断句标点
    self.punctuations = "。？！?！；;："                    # 普通句切割
    self.first_sentence_punctuations = "，~、,。？！?！；;："  # 首句用更宽松规则

    self.tts_stop_request / processed_chars / is_first_sentence   # 分段状态机
```

### 11.3 打开音频通道（✔ 已核实）

```
async open_audio_channels(conn):
    self.conn = conn
    if 尚未创建 opus_encoder:
        self.opus_encoder = OpusEncoderUtils(
            sample_rate=conn.sample_rate, channels=1, frame_size_ms=60)

    # 启动两个常驻线程（daemon）
    threading.Thread(target=tts_text_priority_thread)      # 文本→合成
    threading.Thread(target=_audio_play_priority_thread)   # 音频→发送
```

### 11.4 文本消化线程（✔ 已核实）

```
tts_text_priority_thread():          # while not conn.stop_event.is_set()
    message = tts_text_queue.get(timeout=1)
    if conn.client_abort: continue                    # 被打断丢弃
    if message.sentence_id != conn.sentence_id: continue    # 旧 id 过滤

    if sentence_type == FIRST:                        # 新一轮开始
        重置 current_sentence_id / tts_stop_request / processed_chars
        tts_text_buff = [] / is_first_sentence = True / tts_audio_first_sentence = True

    elif content_type == TEXT:                        # 文本段
        tts_text_buff.append(content_detail)
        segment_text = _get_segment_text()
        if segment_text: to_tts_stream(segment_text, opus_handler=handle_opus)

    elif content_type == FILE:                        # 音频文件段
        _process_remaining_text_stream()              # 先合成剩余缓冲文本
        if content_file 存在: _process_audio_file_stream(content_file, handle_opus)

    if sentence_type == LAST:                         # 句尾
        _process_remaining_text_stream()              # 兜底合成剩余文本
        tts_audio_queue.put((LAST, [], content_detail, sentence_id))
```

```
_get_segment_text():                  # 流式分句核心（滑动窗口）
    full_text = "".join(tts_text_buff)
    current_text = full_text[processed_chars:]        # 从未处理位置开始
    用 current_text.rfind(punct) 扫描（首句用宽松标点集），取最靠前的位置
    if 找到标点:
        seg = current_text[:pos+1]
        seg = textUtils.get_string_no_punctuation_or_emoji(seg)   # 去标点/emoji
        processed_chars += 原长度;  首句标志置 False
        return seg
    elif tts_stop_request and current_text:           # 停止时把剩余全吐出
        return current_text
    else: return None                                 # 还不够一句，等更多文本
```

### 11.5 合成调用（✔ 已核实）

```
to_tts_stream(text, opus_handler):     # 流式：合成→opu s→回调
    original_text = text
    text = MarkdownCleaner.clean_markdown(text)       # 清理 markdown 残留
    应用 _correct_words_pattern 替换
    for 重试 ≤5 次:
        audio_bytes = asyncio.run(self.text_to_speak(text, None))  # 子类实现
        if audio_bytes:
            tts_audio_queue.put((FIRST, None, original_text, sentence_id))  # 先字幕
            audio_bytes_to_data_stream(audio_bytes, is_opus=True,
                callback=opus_handler, sample_rate=conn.sample_rate,
                opus_encoder=self.opus_encoder)       # 音频转 Opus 流式回调
            break
# 文件模式（delete_audio_file=False）：text_to_speak(text, tmp_file) →
#   _process_audio_file_stream(tmp_file) → p3 解码 / PCM / Opus 分片
```

```
to_tts(text) -> opus_list / tmp_file：非流式版本（意图播报 speak_txt 用）
# 同样 Markdown 清理 + correct_words + 重试5次
```

### 11.6 音频发送线程 + 上报（✔ 已核实）

```
_audio_play_priority_thread():         # while not conn.stop_event.is_set()
    (sentence_type, audio_datas, text, sentence_id) = tts_audio_queue.get(0.1)
    if conn.client_abort: 清空上报积累; continue
    if sentence_type != MIDDLE:                       # 句边界 → 触发上报
        if report_on_last:                            # 累积模式（seed-tts 等）
            FIRST 只记文本，音频持续累积，LAST 时才 enqueue_tts_report
        else:                                         # 每句上报
            上一句 enqueue_tts_report(conn, text, audio)
    if audio_datas 是 bytes: enqueue_audio.append(audio_datas)
    future = asyncio.run_coroutine_threadsafe(
        sendAudioMessage(conn, sentence_type, audio_datas, text, sentence_id),
        conn.loop)
    future.result()                                   # 阻塞线程等发送完成
    if max_output_size > 0 and text: add_device_output(device_id, len(text))
```

```
辅助：
    handle_opus(opus_data): tts_audio_queue.put((MIDDLE, opus_data, None, sentence_id))
    handle_audio_file(file_audio, text): before_stop_play_files.append(...)   # 打断缓冲
    _process_before_stop_play_files(): 缓冲音频先发 + 补 LAST
    store_tts_text/get_tts_text/clear_tts_text: sentence_id→文本表（保留最近 5）
    _process_audio_file_stream: ".p3"→p3.decode_opus_from_file_stream /
        audio_format=="pcm"→PCM 流 / 否则 Opus 流；用完删临时文件
```

### 11.7 Opus 编码器（✔ 已核实 opus_encoder_utils.py）

```
OpusEncoderUtils(sample_rate, channels, frame_size_ms=60):
    frame_size = sample_rate * frame_size_ms // 1000   # 16kHz → 960 样本
    bitrate = 24000 bps / complexity = 10（最高质量）
    Encoder(APPLICATION_AUDIO)                        # 音频优化
    encoder.signal = SIGNAL_VOICE                     # 语音信号优化

    encode_pcm_to_opus_stream(pcm_data, end_of_stream, callback):
        np.frombuffer(int16) → 缓冲合并 → 以 total_frame_size 步进取帧
        每帧 encoder.encode(frame_bytes, frame_size) → callback(opus)
        流结束剩余样本补零编码为最后一帧
    reset_state() / close()
```

## 12. 音频发送

### 12.1 发送入口（✔ 已核实 sendAudioHandle.py）

```
常量：AUDIO_FRAME_DURATION = 60（毫秒/帧），PRE_BUFFER_COUNT = 5（预缓冲包数）

sendAudioMessage(conn, sentenceType, audios, text, sentence_id):
    if sentence_id 不为 None 且 != conn.sentence_id: return   # 丢弃旧句残留

    if conn.tts.tts_audio_first_sentence:                    # 首个音频日志
        tts_audio_first_sentence = False

    if sentenceType == FIRST:
        # 同一句的后续消息入流控队列（避免两路发送打架），否则立即发
        if audio_rate_controller 已存在 且 flow_control.sentence_id == conn.sentence_id:
            audio_rate_controller.add_message(lambda: send_tts_message(conn, "sentence_start", text))
        else:
            await send_tts_message(conn, "sentence_start", text)

    await sendAudio(conn, audios)

    if not conn.calling and sentenceType == LAST:            # 非通话：结束播报
        await send_tts_message(conn, "stop", None)
        if conn.close_after_chat: await conn.close()         # leave_chat 后关闭
```

### 12.2 音频发送（流控核心）（✔ 已核实）

```
sendAudio(conn, audios, frame_duration=60):
    if audios 为空: return

    rate_controller, flow_control = _get_or_create_rate_controller(...)

    for packet in audio_list:
        if conn.client_abort: return
        conn.last_activity_time = now

        if send_delay_ms > 0:
            # 自定义节奏：全部入队按 send_delay 发（预缓冲关闭）
            rate_controller.add_audio(packet)
        else:
            # 默认 60ms 节奏：前 5 包预缓冲直发，后续入队按 interval 发
            if flow_control.packet_count < PRE_BUFFER_COUNT:
                await _do_send_audio(conn, packet, flow_control)
            else:
                rate_controller.add_audio(packet)
```

```
_get_or_create_rate_controller(...):
    need_reset 条件：
        ① 控制器不存在
        ② 后台发送任务已停止（pending_send_task 为空或 done）
        ③ sentence_id 变化（新一轮对话）
    if need_reset:
        新建或 reset() 控制器
        flow_control = {packet_count: 0, sequence: 0, sentence_id: conn.sentence_id}
        _start_background_sender(...)          # 启动后台发送循环

_start_background_sender:
    async send_callback(packet):
        if conn.client_abort: raise CancelledError
        conn.last_activity_time = now
        await _do_send_audio(conn, packet, flow_control)
    rate_controller.start_sending(send_callback)
```

```
_do_send_audio(conn, opus_packet, flow_control):
    if conn.conn_from_mqtt_gateway:                        # MQTT 网关设备
        timestamp = int(now*1000) % 2^32                   # 播放位置时间戳
        await _send_to_mqtt_gateway(conn, opus_packet, timestamp, sequence)
    else:
        await conn.websocket.send(opus_packet)             # 直接发原始 opus
    flow_control.packet_count += 1 / flow_control.sequence += 1
```

### 12.3 速率控制器（✔ 已核实 audioRateController.py）

```
AudioRateController(frame_duration=60, send_delay=0):
    interval_ms = frame_duration / 2                 # 60ms 帧 → 30ms 节拍
    queue = deque()                                  # 待发队列（消息/音频）
    play_position = 0ms                              # 模拟播放游标
    start_timestamp / pending_send_task
    queue_empty_event / queue_has_data_event         # 事件同步（仅一个事件在等等）

    add_message(callback) / add_audio(packet):
        队列为空 且 距上包间隔已到 → 重置 start_timestamp（丢弃旧节拍）
        入队；queue_has_data_event.set()

    check_queue():                                   # 出队节奏
        队首是消息 → 立即执行 callback + 退队
        队首是音频 → 若 now >= play_position：
                        发该包，play_position += interval_ms，退队
                    否则：等 (play_position - now)（预缓冲已在线上，等待播放完成）

    start_sending(send_callback):                    # 后台无限循环
        await queue_has_data_event.wait()
        while queue 非空: 循环 check_queue 逻辑
        queue_empty_event.set()

    stop_sending(): 取消 pending task（stop 消息时调用）
    reset(): 清空队列/重置游标与事件状态
```

### 12.4 TTS/STT 状态消息（✔ 已核实）

```
send_tts_message(conn, state, text=None):
    if text is None and state == "sentence_start": return
    message = {"type": "tts", "state": state, "session_id": session_id}
    if text: message["text"] = textUtils.check_emoji(text)

    if state == "stop":
        current_sentence_id = conn.sentence_id          # 存档当前轮次
        # ① 播放结束提示音（可配置 enable_stop_tts_notify）
        audios = audio_to_data(stop_tts_notify_voice, is_opus=True)
        await sendAudio(conn, audios)
        # ② 等待队列清空 + 预缓冲包播放完成
        await _wait_for_audio_completion(conn)
        # ③ 轮次校验：期间新一轮对话已开始则放弃 stop
        if current_sentence_id != conn.sentence_id: return
        # ④ 停止发送循环 + 复位说话状态
        audio_rate_controller.stop_sending()
        conn.clearSpeakStatus()
    await conn.websocket.send(json.dumps(message))
```

```
_wait_for_audio_completion(conn):
    await rate_controller.queue_empty_event.wait()       # 队列清空
    if send_delay > 0:    playback_time = 2 * interval_ms / 1000
    else:                 playback_time = (PRE_BUFFER_COUNT + 2) * interval_ms / 1000
    await asyncio.sleep(playback_time)                   # 等预缓冲播完
```

```
send_stt_message(conn, text):
    if text == end_prompt.prompt:                        # 唤醒词提示
        await send_tts_message(conn, "start"); return
    # 兼容带说话人的 JSON：{"content": "...", "speaker": "..."}
    display_text = content 部分；conn.current_speaker = speaker
    stt_text = get_string_no_punctuation_or_emoji(display_text)
    send {"type": "stt", "text": stt_text, "session_id": ...}
    await send_tts_message(conn, "start")
    conn.client_is_speaking = True                       # 同步客户端说话状态

send_display_message(conn, text):                        # 纯显示（intent 播报）
    send {"type": "stt", "text": text, "session_id": ...}
```

### 12.5 MQTT 网关发送（✔ 已核实 16 字节头）

```
_send_to_mqtt_gateway(conn, opus_packet, timestamp, sequence):
    # 服务端 AEC：缓存发给本机的音频供回声参考
    if conn.client_aec and timestamp > 0:
        首次创建 _send_opus_decoder(16000,1) + aec_audio_cache{}
        pcm = decoder.decode(opus_packet, 960)
        aec_audio_cache[timestamp] = pcm
        aec_audio_cache_time[timestamp] = now

    # 16 字节头部（Big-Endian）:
    header[0]    = 1                       # type
    header[2:4]  = len(opus_packet)        # payload 长度
    header[4:8]  = sequence                # 序列号
    header[8:12] = timestamp               # 时间戳（播放位置）
    header[12:16]= len(opus_packet)        # opus 长度
    complete_packet = header + opus_packet
    await conn.websocket.send(complete_packet)
```

## 13. MQTT 网关接入

### 13.1 判定与配置下发（✔ 已核实）

```
# 设备侧连接路径：/xiaozhi/v1/?from=mqtt_gateway
ConnectionHandler.__init__:
    self.conn_from_mqtt_gateway = request_path.endswith("?from=mqtt_gateway")
    if conn_from_mqtt_gateway:  # 打印网关接入日志

# 配置下发（OTA 接口）：
OTAHandler.handle_post():
    if server.mqtt_gateway 配置了非空字符串:
        group_id        = f"GID_{device_model}".replace(":", "_").replace(" ", "_")
        mac_address_safe = device_id.replace(":", "_")
        mqtt_client_id  = f"{group_id}@@@{mac_address_safe}@@@{mac_address_safe}"
        username        = base64(json.dumps({"ip": "unknown"}))
        password        = HMAC-SHA256(mqtt_client_id + "|" + username, mqtt_signature_key) → base64
        return_json["mqtt"] = {
            endpoint: mqtt_gateway, client_id, username, password,
            publish_topic: "device-server",
            subscribe_topic: f"devices/p2p/{mac_address_safe}",
        }
    else:  # 传统 WebSocket 认证与地址下发（见 14.1）
```

### 13.2 上行音频包格式（✔ 已核实 16 字节头）

```
全部字节 Big-Endian:
    [0]      = 1                          # type
    [2:4]    = payload 长度
    [4:8]    = sequence（序列号）
    [8:12]   = timestamp（设备端本次录音的播放位置/时间戳，0 表示无 AEC 需求）
    [12:16]  = opus 长度
    [16:]    = opus 音频数据
```

### 13.3 上行路由（✔ 已核实 connection.py）

```
_route_message(message):
    if conn_from_mqtt_gateway and len(message) >= 16:
        handled = await _process_mqtt_audio_message(message)
        if handled: return                          # MQTT 音频包已消化
    # 普通二进制帧（直接 WebSocket 上行）：
    pcm_frame = _decode_opus_packet(message)
    if pcm_frame: asr_audio_queue.put(pcm_frame)

_process_mqtt_audio_message(message):
    timestamp  = int.from_bytes(message[8:12], "big")
    audio_data = message[16:]                          # 截取 opus 部分
    pcm_frame  = _decode_opus_packet(audio_data)       # opus → PCM（960帧）
    if not pcm_frame: return True
    if timestamp > 0 and conn.client_aec:              # 带时间戳 + 启用服务端 AEC
        pcm_frame = _apply_aec(timestamp, pcm_frame)
    asr_audio_queue.put(pcm_frame)                     # 入队交给 ASR
    return True

_decode_opus_packet(opus_packet):
    if not opus_packet: return None
    _init_connection_state(self)                       # 懒创建 _connection_opus_decoder
    return conn._connection_opus_decoder.decode(opus_packet, 960)   # 16kHz 解码
```

### 13.4 服务端 AEC（✔ 已核实 _apply_aec 全流程）

```
# 触发：timestamp>0 且 client_aec（TTS 端已缓存本机播放音频 aec_audio_cache）
_apply_aec(timestamp, pcm_frame) -> bytes:
    if 无缓存 or mic_rms < 100: return pcm_frame      # 静音不处理
    if 缓存时间戳不足 2 个: return pcm_frame

    # ── ① 参考帧匹配：对数功率谱相关（对相位失真鲁棒）──
    closest_idx = 缓存时间戳中离 timestamp 最近的下标
    for offset in -2..+2:                              # 前后各 2 帧
        test_ref = 缓存帧;  if test_ref_rms < 50: continue
        corr = |P_xy| / (sqrt(P_xx) * sqrt(P_yy))      # 对数功率谱相关
        记录最佳 corr 与对应参考帧

    # ── ② 频域谱减（Wiener 风格自适应）──
    scale = sum(mic_mag * ref_mag) / dot(ref_mag, ref_mag)   # 回声比例
    coef  = clamp(1.0 + scale*3 + (corr - 0.97) * 30, 0.5, 3.0)  # 自适应系数
    result_mag = max(mic_mag - ref_mag * scale * coef * 1.5,   # 过减
                     mic_mag * 0.1)                            # 下限保护
    result = irfft(result_mag * e^(j * mic_phase))             # 保留麦克风相位

    # ── ③ 高置信度回声抑制 + 限幅 ──
    if corr >= 0.97 and ref_rms > 500: output *= 0.3    # 纯回声再压
    return clip(output, -32768, 32767).astype(int16).tobytes()
```

```
aec_audio_cache 写入（TTS 发送侧）：
_send_to_mqtt_gateway(...):
    if conn.client_aec and timestamp > 0:
        懒创建 _send_opus_decoder(16000,1)
        aec_audio_cache[timestamp] = decode(opus, 960)      # 回声参考 PCM
        aec_audio_cache_time[timestamp] = now
    # 16 字节头 + opus → websocket.send(complete_packet)
```

### 13.5 MQTT 网关完整链路（recap）

```
设备   ──MQTT 上行（16字节头+opus）──>  服务端 MQTT 网关
  ↑                                        │ 桥接为 WebSocket 连接
  │                                        ▼
  └──<── MQTT 下行（16字节头+opus）<── ConnectionHandler（conn_from_mqtt_gateway=True）
                                          │ ASR/AEC/VAD/对话（余下链路与 WS 完全一致）
服务端 AEC：下行音频缓存 aec_audio_cache → 上行 mic 做回声消除
```

## 14. 认证 / OTA / Vision / 其他 HTTP

### 14.1 两套认证体系（✔ 已核实）

```
# ── ① 设备连接认证：AuthManager（HMAC-SHA256 签名三元组）── core/auth.py
AuthManager(secret_key, expire_seconds=30*24*3600):
    generate_token(client_id, username) -> str:
        ts = int(time.time())
        signature = base64url(hmac_sha256(secret, f"{client_id}|{username}|{ts}"))
        return f"{signature}.{ts}"            # token 不含明文信息
    verify_token(token, client_id, username) -> bool:
        sig_part, ts_str = token.split(".")
        if now - ts > expire_seconds: return False     # 过期
        hmac.compare_digest(sig_part, 重算签名)          # 恒定时间比较

# ── ② 应用/视觉接口认证：AuthToken（JWT + AES-GCM 双重封装）── core/utils/auth.py
AuthToken(secret_key):
    encryption_key = PBKDF2HMAC(SHA256, salt="fixed_salt_placeholder",
                                iterations=100000, length=32)  # 派生 AES-256 密钥
    generate_token(device_id) -> str:
        payload = {"device_id": device_id, "exp": now+1h}
        enc = AES-GCM(encryption_key).encrypt(json(payload))    # 加密整个 payload
        return jwt.encode({"data": base64url(enc)}, secret_key, HS256)
    verify_token(token) -> (bool, device_id):
        outer = jwt.decode(token, HS256)         # 验外层 JWT
        inner = AES-GCM.decrypt(outer["data"])   # 解内层加密 payload
        二次校验 exp → (True, device_id)
```

### 14.2 WebSocket 握手认证（✔ 已核实 websocket_server.py）

```
_handle_connection(websocket):
    # ① 补全请求头：WebSocket URL 查询参数可以携带 device-id/client-id/authorization
    if 无 device-id 头: 从 query 参数取，取不到则拒绝连接
    # ② 先认证，后建连
    await _handle_auth(websocket)
    认证失败 → send("认证失败") + close()

_handle_auth(websocket):
    if self.auth_enable:
        if 设备在白名单 allowed_devices:  直接放行（不校验 token）
        else:
            token = Authorization 头（去 "Bearer " 前缀）
            AuthManager.verify_token(token, client_id, username=device_id)
```

```
WebSocketServer 启动：
    websockets.serve(host=ip, port=8000, process_request=_http_response, ping_interval=None)
    process_request: 非 upgrade 请求返回 "Server is running"
```

### 14.3 设备引导：OTA 接口（✔ 已核实 ota_handler.py）

```
OTAHandler.handle_post(request)：
    # 设备信息（优先 headers，回退 body）
    device_id = header device-id（缺失报错）
    client_id = header client-id（缺失报错）
    device_model  = header device-model / device_model / model 或 body board.type / model
                    （缺省 "default"）
    device_version= header device-version/device_version/firmware-version/app-version/
                    application-version 或 body application.version（缺省 "0.0.0"）

    # 下发 MQTT 或 WebSocket 配置（见 13.1）：
    if server.mqtt_gateway 非空: 发 mqtt 配置
    else:
        if auth_enable 且（无白名单 或 设备不在白名单）:
            token = AuthManager.generate_token(client_id, device_id)
        return_json["websocket"] = {url: 配置的 ws 地址或 ws://ip:port/xiaozhi/v1/,
                                    token: token}

    # 固件检查：data/bin/*.bin（格式 {model}_{version}.bin，正则匹配）
    _refresh_bin_cache_if_needed():     # TTL 默认 30s，按模型降序排列版本
    for 候选 (ver, fname) in candidates:
        if _is_higher_version(ver, device_version):     # 数值逐位比较
            firmware.url = vision_explain 替换为 /xiaozhi/ota/download/{fname}
            break
    返回 {"server_time": {...}, "firmware": {version, url}, "websocket"/"mqtt": {...}}

OTAHandler.handle_download(request)：
    filename = os.path.basename(fname)                  # 防目录穿越
    正则校验 ^[A-Za-z0-9\.\-_]+\.bin$
    realpath 必须位于 bin_dir 内 → web.FileResponse 流式下载
```

### 14.4 视觉分析：MCP Vision 接口（✔ 已核实 vision_handler.py）

```
VisionHandler.handle_post(request)：
    # ① 认证
    if client_id == "web_test_client": 放行（测试客户端绕过）   # device_id=test_device
    else: AuthToken.verify_token(Bearer token) → 校验 device_id 与 token 一致

    # ② multipart 解析：question 字段 + 图片字段
    image 大小 ≤ 5MB；is_valid_image_file() 校验格式
    image → base64

    # ③ 智控台模式下动态拉取私有配置（read_config_from_api）
    # ④ 创建 VLLM 实例并调用
    vllm = create_instance(vllm_type, config)
    result = vllm.response(question, image_base64)
    返回 {"success": True, "action": "RESPONSE", "response": result}
```

### 14.5 SimpleHttpServer 路由（✔ 已核实 http_server.py）

```
SimpleHttpServer(config)：
    ota_handler = OTAHandler(config); vision_handler = VisionHandler(config)
    start(): aiohttp.web.AppRunner, host ip, port http_port=8003

    路由（仅单模块模式 read_config_from_api=False 时注册 OTA 路由）：
    GET/POST/OPTIONS  /xiaozhi/ota/                    → OTA 设备引导
    GET/OPTIONS       /xiaozhi/ota/download/{filename} → 固件下载
    GET/POST/OPTIONS  /mcp/vision/explain              → 视觉分析
    # 所有响应经 BaseHandler._add_cors_headers 附加 CORS 头
```

### 14.6 聊天记录上报（✔ 已核实 reportHandle.py）

```
report(conn, chat_type, text, audio_data, report_time)：   # 上报线程消费
    chat_type = 1 用户(ASR/PCM)  → pcm_to_wav（16kHz 单声道 WAV 头 + PCM）
    chat_type = 2 智能体(TTS/Opus)→ opus_to_wav（opuslib decode 960 → WAV）
    chat_type = 3 工具调用        → 无音频
    manage_report(mac_address, session_id, chat_type,
                  content=text, audio=wav, report_time)

入队函数（由 ASR/TTS/工具执行处调用）：
    enqueue_asr_report(conn, text, opus)     # chat_type=1
    enqueue_tts_report(conn, text, opus)     # chat_type=2
    enqueue_tool_report(conn, tool_name, tool_input, tool_result, report_tool_call)
    # 前提：read_config_from_api 且！need_bind 且 chat_history_conf != 0
    # chat_history_conf==2 → 带音频；否则不带音频上报
    # 工具上报拆分两条：(type=tool, 调用) + (type=tool_result, 结果)
```

## 15. 附录

### 15.1 selected_module → 实现映射（✔ 已核实 基于配置与运行时）

```
# config/application.yaml 中 selected_module：
selected_module:
  LongTermMemory: mem_local_short    # → MemoryProvider（mem_local_short.py）
  Intent:          intent_llm        # → IntentProvider（intent_llm.py）
  Stock:           akshare           # → StockProvider
  VAD:             silero_vad        # → VADProvider（silero_vad.py）
  ASR:             fun_asr           # → ASRProvider（fun_asr.py，流式/非流式）
  LLM:             qwen              # → LLMProvider（qwen.py，内部换 base_url）
  TTS:             edge-tts          # → TTSProvider（edge_tts.py）

# 模块装配（core/utils/modules_initialize.py）：
SELECTED_MODULE → 模块实现映射表（切换 provider 不侵入业务代码）
# 独立模块（共享单例）：VAD / ASR / LLM / LongTermMemory / Intent
# 每连接实例：TTS（create_instance + remember_memory 线程）

# 共享单例装配顺序：VAD → ASR → LLM → Memory → Intent
initialize_modules(update_asr=True, update_vad=True):
    instance_map = {}
    if update_asr: instance_map["asr"] = get_shared_instance(ASR模块)
    else:          instance_map["asr"] = 复用旧实例
    if update_vad: instance_map["vad"] = get_shared_instance(VAD模块)
    else:          instance_map["vad"] = 复用旧实例
    if "LLM" in selected_module:
        if update_llm 或 not hasattr(self, "_llm") 或 self._llm 为空:
            instance_map["llm"] = get_shared_instance(LLM模块)
        else: instance_map["llm"] = 复用旧实例
    if "Memory" in selected_module: instance_map["memory"] = get_shared_instance(记忆模块)
    if "Intent" in selected_module: instance_map["intent"] = get_shared_instance(Intent模块)
    return instance_map
```

### 15.2 协议消息速查（✔ 已核实）

```
{type: "hello"}                               设备 → 服务端（绑定/配置协商）
{type: "listen", state: "start"/"stop"}       设备 → 服务端（VAD 开关）
{type: "abort"}                               设备 → 服务端（打断 TTS/对话）
{type: "iot"} / {type: "mcp"}                 设备 → 服务端（设备能力/状态/请求）
{type: "stt", text, session_id}               服务端 → 设备（用户文本/显示）
{type: "tts", state, session_id, text?}       服务端 → 设备（语音状态与字幕）
state ∈ sentence_start / sentence_end / start / stop
音频帧（二进制 Opus / 16字节头 MQTT 包）       服务端 ⇄ 设备

{type: "server", status, message, content}    服务端 → 设备（重启等控制）
```

### 15.3 关键常量速查（✔ 已核实）

| 常量 | 值 | 位置/含义 |
|---|---|---|
| MAX_DEPTH | 5 | chat() 工具调用最大递归深度，超限强制 final answer |
| tool_call_timeout | 30s（默认） | 单次工具调用 LLM 等待超时 |
| close_connection_no_voice_time | 120s（默认） | 无语音输入自动 close+插话引导 |
| AUDIO_FRAME_DURATION | 60ms | 单帧 Opus 时长 |
| PRE_BUFFER_COUNT | 5 | 预缓冲直发包数（之后按流控节奏发） |
| AudioRateController.interval_ms | frame/2 = 30ms | 队列入队节奏间隔 |
| opus bitrate / complexity | 24000 bps / 10 | 发送编解码参数 |
| ASR 最小帧数（is_vad） | 15 帧（1920×15 字节） | 触发 VAD 检测的缓冲阈值 |
| 记忆淘汰阈值 | ≥900 字 | 权重 <60 且 3 轮未提及 删除 |
| 记忆文件 | data/.memory.yaml | role_id 分键持久化 |
| prompt 缓存 | DEVICE_PROMPT 类型、设备级 | 增强提示词缓存 |
| location/weather 缓存 | LOCATION/WEATHER 类型 | 按 IP/城市，连接后预热 |
| opus 头 16 字节 | type=1, len, seq, ts, opus_len | MQTT 网关音频包 |
| aec_audio_cache | timestamp→PCM | 服务端回声参考缓存 |
| 语音生成重试 | 5 次 | TTS 失败重试上限 |

### 15.4 线程/异步模型速查（✔ 已核实）

```
主协程（asyncio）: WebSocket 服务接收循环 → _route_message → handleTextMessage
独立线程:
    asr_text_priority_thread    # ASR 消费（asr_audio_queue → 事件循环桥接）
    tts_text_priority_thread    # TTS 文本消化（tts_text_queue）
    _audio_play_priority_thread # TTS 音频发送（tts_audio_queue → 事件循环发送）
    remember_memory 线程        # 会话结束记忆保存
    timeout_task / _aec_cache_cleanup_task / gc_manager(300s)

桥接：asyncio.run_coroutine_threadsafe(coro, conn.loop).result()
     —— 线程池内调用事件循环任务的标准方式
```

---

> 本文档以伪代码级粒度梳理了 xiaozhi-server 从启动、连接、消息路由、音频管线、
> 意图处理、对话核心、工具系统、记忆、提示词、TTS、音频发送、MQTT 网关到认证/
> OTA/Vision 的完整实现。所有章节均对照源码核实；行号与实现以当前代码为准，
> 升级后若有出入请以最新源码为准。