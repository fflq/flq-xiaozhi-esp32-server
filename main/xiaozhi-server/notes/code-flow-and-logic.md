# Xiaozhi ESP32 Server 代码流程与逻辑

## 项目概述

这是一个 **AI 语音助手服务端**，通过 WebSocket 接收 ESP32 设备的音频流，经过 ASR（语音识别）→ LLM（大语言模型）→ TTS（语音合成）流程，返回语音回复。

---

## 整体架构

```
┌─────────────┐     WebSocket      ┌──────────────────┐
│  ESP32 设备  │ ◄──────────────► │  WebSocketServer  │
│  (客户端)    │                   │  (端口 8000)      │
└─────────────┘                   └────────┬─────────┘
                                           │
                                           ▼
                                   ┌──────────────────┐
                                   │ ConnectionHandler │
                                   │  (每连接一个)      │
                                   └────────┬─────────┘
                                            │
        ┌───────────────────────────────────┼───────────────────────────────────┐
        ▼                                   ▼                                   ▼
   ┌─────────┐                        ┌──────────┐                        ┌──────────┐
   │   VAD   │                        │   ASR    │                        │   LLM    │
   │ 语音活动 │                        │ 语音识别  │                        │ 大语言模型 │
   │  检测    │                        │          │                        │          │
   └─────────┘                        └──────────┘                        └──────────┘
                                           │                                   │
                                           ▼                                   ▼
                                     ┌──────────┐                        ┌──────────┐
                                     │   TTS    │                        │  Memory  │
                                     │ 语音合成  │◄───────────────────────│  记忆模块  │
                                     └──────────┘                        └──────────┘
```

---

## 启动流程 (app.py)

```
main()
  │
  ├── check_ffmpeg_installed()        # 检查 ffmpeg 是否可用
  ├── load_config()                   # 加载 config.yaml 配置
  ├── auth_key 生成/验证              # JWT 认证密钥
  │
  ├── 启动 WebSocketServer            # 端口 8000，处理设备连接
  ├── 启动 SimpleHttpServer           # 端口 8003，OTA + 视觉分析 API
  ├── 启动 GC 管理器                  # 每 5 分钟清理内存
  │
  └── wait_for_exit()                 # 阻塞等待退出信号
```

---

## WebSocket 连接流程

### 1. 设备连接 (WebSocketServer)

```
设备发起 WebSocket 连接
  │
  ├── 解析 device-id（从 header 或 query 参数）
  ├── 认证检查（auth_enable 时验证 JWT token）
  │     ├── 白名单设备 → 跳过认证
  │     └── 其他设备 → 验证 Bearer token
  │
  └── 创建 ConnectionHandler（每连接一个实例）
        └── handler.handle_connection(websocket)
```

### 2. 连接初始化 (ConnectionHandler)

```
handle_connection()
  │
  ├── 获取客户端 IP、device-id
  ├── 初始化时间戳
  ├── 启动超时检查任务（_check_timeout）
  │
  ├── 后台初始化（_background_initialize）← 不阻塞消息接收
  │     ├── 异步获取差异化配置（_initialize_private_config_async）
  │     │     └── 从 API 获取设备专属配置（LLM/TTS/Memory/Intent 等）
  │     └── 线程池初始化组件（_initialize_components）
  │           ├── 初始化 TTS
  │           ├── 初始化 ASR（本地共享/远程独立）
  │           ├── 初始化声纹识别
  │           ├── 加载记忆模块
  │           ├── 加载意图识别
  │           ├── 注入系统提示词
  │           └── 注入工具调用 few-shot 示例
  │
  └── 进入消息循环：async for message in websocket
        └── _route_message(message)
```

---

## 消息处理流程

### 文本消息 (JSON)

```
_route_message(message) → isinstance(message, str)
  │
  └── handleTextMessage()
        └── TextMessageProcessor.process_message()
              └── 根据消息类型路由到对应 Handler
                    ├── hello    → helloHandle    # 设备握手
                    ├── abort    → abortHandle     # 打断当前播放
                    ├── listen   → listenHandle    # 切换监听模式
                    ├── iot      → iotDescriptor   # IoT 设备描述
                    └── ...
```

### 音频消息 (二进制 Opus)

```
_route_message(message) → isinstance(message, bytes)
  │
  ├── 解码 Opus → PCM（_decode_opus_packet）
  │     └── opuslib_next.Decoder.decode()
  │
  ├── 如果是 MQTT 网关：解析 16 字节头部 + AEC 处理
  │
  └── 入队到 asr_audio_queue
        └── ASR 模块消费
              │
              ├── VAD 检测：is_vad(conn, pcm_frame)
              │     └── 有人说话？ → have_voice = True
              │
              ├── 如果 have_voice：
              │     ├── 更新活动时间戳
              │     ├── 收集音频帧到 asr_audio
              │     └── 检测到语音结束时 → 触发 ASR 识别
              │
              └── ASR 识别完成 → 调用 startToChat(conn, text)
```

---

## 核心对话流程 (startToChat)

```
startToChat(conn, text)
  │
  ├── 解析说话人信息（JSON 格式 {"speaker":"...", "content":"..."}）
  ├── 检查设备绑定状态
  ├── 检查输出字数限制
  ├── 如果正在播放 → 打断（handleAbortMessage）
  │
  ├── 意图识别（handle_user_intent）
  │     ├── nointent → 跳过
  │     ├── intent_llm → 用 LLM 判断意图
  │     └── function_call → 用 LLM + 工具调用
  │           ├── 命中工具 → 执行工具并返回结果
  │           └── 未命中 → 继续常规聊天
  │
  ├── 发送 STT 状态消息（显示识别文本）
  │
  └── conn.executor.submit(conn.chat, text)  ← 线程池异步执行
```

---

## LLM 对话流程 (chat)

```
chat(query)
  │
  ├── 构建对话上下文
  │     ├── system prompt（系统提示词）
  │     ├── 记忆查询（memory.query_memory）
  │     ├── 声纹说话人信息
  │     └── 历史对话（dialogue）
  │
  ├── 调用 LLM（流式响应）
  │     ├── function_call 模式 → response_with_functions()
  │     └── 普通模式 → response()
  │
  ├── 处理流式响应
  │     ├── 普通文本 → 送入 TTS 队列
  │     ├── 工具调用 → 收集 tool_calls
  │     │     ├── direct_answer → 直接回复（不调工具）
  │     │     └── 其他工具 → 执行工具 → 递归调用 chat()（depth+1）
  │     └── 情绪表情 → 提取并发送给设备
  │
  └── TTS 合成音频
        └── TTS 模块消费 tts_text_queue
              ├── 流式合成（边生成边发送）
              ├── Opus 编码
              └── 通过 WebSocket 发送音频包
```

---

## 音频发送流程

```
TTS 生成 Opus 音频包
  │
  └── sendAudioMessage()
        ├── 句子开始 → 发送 "sentence_start" 消息
        ├── sendAudio() → 流控发送
        │     ├── 前 5 包预缓冲直接发送（减少延迟）
        │     ├── 后续包入队按 60ms/包 节奏发送
        │     └── MQTT 网关：添加 16 字节头部 + AEC 缓存
        └── 句子结束 → 发送 "stop" 消息
              └── 等待音频播放完成
                    └── clearSpeakStatus()
```

---

## 模块说明

### Providers（服务提供者）

| 模块 | 目录 | 说明 |
|------|------|------|
| **VAD** | `core/providers/vad/` | 语音活动检测，判断用户是否在说话 |
| **ASR** | `core/providers/asr/` | 语音识别（讯飞/Whisper/本地等） |
| **LLM** | `core/providers/llm/` | 大语言模型（OpenAI/Claude/本地等） |
| **TTS** | `core/providers/tts/` | 语音合成（Edge/讯飞/本地等） |
| **Memory** | `core/providers/memory/` | 对话记忆（短期/长期） |
| **Intent** | `core/providers/intent/` | 意图识别（function_call/LLM） |

### Handle（消息处理器）

| 文件 | 说明 |
|------|------|
| `helloHandle.py` | 设备握手，初始化会话 |
| `receiveAudioHandle.py` | 音频接收，VAD 处理，触发聊天 |
| `sendAudioHandle.py` | 音频发送，流控管理 |
| `textHandle.py` | 文本消息路由 |
| `abortHandle.py` | 打断当前播放 |
| `intentHandler.py` | 意图识别入口 |

### Utils（工具）

| 文件 | 说明 |
|------|------|
| `util.py` | 通用工具函数 |
| `dialogue.py` | 对话历史管理 |
| `prompt_manager.py` | 提示词管理 |
| `modules_initialize.py` | 模块初始化工厂 |
| `voiceprint_provider.py` | 声纹识别 |

---

## 数据流总结

```
设备音频 (Opus)
    │
    ▼
WebSocket 接收
    │
    ▼
Opus 解码 → PCM
    │
    ▼
VAD 检测（是否有人说话）
    │
    ▼
ASR 识别 → 文本
    │
    ▼
意图识别（可选）
    │
    ▼
LLM 对话（流式）
    │
    ▼
TTS 合成 → Opus 音频
    │
    ▼
WebSocket 发送
    │
    ▼
设备播放
```

---

## 关键设计模式

1. **异步非阻塞**：使用 `asyncio` + `ThreadPoolExecutor`，消息接收和处理解耦
2. **每连接独立**：每个 WebSocket 连接创建独立的 `ConnectionHandler`，组件可共享可独立
3. **流式处理**：LLM 和 TTS 都支持流式，边生成边播放，减少延迟
4. **工具调用递归**：`chat()` 方法支持递归调用（最大深度 5），实现多轮工具调用
5. **MQTT 网关支持**：通过 16 字节头部扩展，支持 MQTT 网关转发音频
6. **AEC 回声消除**：服务端实现频域谱减法，消除播放音频对麦克风的干扰
