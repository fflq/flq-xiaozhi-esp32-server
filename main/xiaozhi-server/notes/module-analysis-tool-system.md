# 模块分析：工具系统（Tool System）

> 本文件是《xiaozhi-pseudocode-flow.md》第 7 章「工具系统」的**逐文件、逐类、逐分支**级详解。
> 目标：读完后能不看源码就把工具系统的注册、装配、分发、执行、生命周期、边界情况全部复述出来。
> 所有标注「✔ 已核实」的结论均对应当前源码逐行确认。

---

## 目录

1. [模块定位与全局架构](#1-模块定位与全局架构)
2. [关键文件清单](#2-关键文件清单)
3. [核心数据类型](#3-核心数据类型)
4. [插件注册层 plugins_func/](#4-插件注册层-plugins_func)
5. [统一工具层 core/providers/tools/](#5-统一工具层-coreproviderstools)
6. [五大执行器详解](#6-五大执行器详解)
7. [调用链全流程](#7-调用链全流程)
8. [动态注册与生命周期](#8-动态注册与生命周期)
9. [关键机制与坑](#9-关键机制与坑)
10. [配置项汇总](#10-配置项汇总)
11. [扩展指南：如何新增一个工具](#11-扩展指南如何新增一个工具)

---

## 1. 模块定位与全局架构

### 1.1 一句话定位

工具系统是「**LLM 函数调用 → 真实世界动作**」之间的统一分发层：LLM 输出 `function_call`，系统把它翻译成一次 `ActionResponse`（动作+结果），再由上层决定「直接说话 / 再让 LLM 加工 / 只记历史」。

### 1.2 为什么有两套 ToolType

这是本项目最大的历史包袱，必须首先记住：

| 位置 | 枚举值 | 用途 |
|---|---|---|
| `plugins_func/register.py` | `NONE/WAIT/CHANGE_SYS_PROMPT/SYSTEM_CTL/IOT_CTL/MCP_CLIENT`（旧） | 老版插件装饰器 `@register_function` 的第三个参数，标注**该函数怎么被调用**（要不要传 conn） |
| `core/providers/tools/base/tool_types.py` | `SERVER_PLUGIN/SERVER_MCP/DEVICE_IOT/DEVICE_MCP/MCP_ENDPOINT`（新） | 新版统一工具层，标注**该工具由哪个执行器(Executor)负责** |

两套枚举**互不映射**，职责完全不同：

- 旧 `ToolType` → 决定 `ServerPluginExecutor.execute` 内部的**调用签名**（见 6.1）。
- 新 `ToolType` → 决定 `ToolManager` 把工具**路由到哪个执行器**。

### 1.3 分层架构图

```
┌─────────────────────────── 上层调用方 ───────────────────────────┐
│  A. core/connection.py: chat()           （主流程，function_call 模式）│
│  B. core/handle/intentHandler.py          （intent 模式的快捷函数，如 play_music）│
└────────────────────────────┬──────────────────────────────────────┘
                             ▼
              UnifiedToolHandler.handle_llm_function_call()
                     │  (多函数合并 / 参数JSON解析 / 发显示消息)
                     ▼
                   ToolManager.execute_tool(name, arguments)
                     │  找到 tool_name → ToolDefinition.tool_type
                     ▼
        ┌────────────┼────────────┬────────────┬────────────┐
        ▼            ▼            ▼            ▼            ▼
ServerPlugin   ServerMCP    DeviceMCP    DeviceIoT    MCPEndpoint
  Executor      Executor     Executor     Executor     Executor
  (旧注册表)  (stdio/SSE/   (设备WebSocket  (设备WebSocket  (远端WS接入点
                 HTTP MCP)   JSON-RPC)      IoT 指令)      JSON-RPC)
        │            │            │            │            │
        └────────────┴────────────┴────────────┴────────────┘
                             ▼
                     ActionResponse(action, result, response)
                             │
        ┌────────────────────┼────────────────────┐
        ▼                    ▼                    ▼
  connection._handle_    intentHandler        chat() 递归
  function_result        (RESPONSE/REQLLM)    (REQLLM→depth+1)
```

> ✔ 已核实：`UnifiedToolHandler` 在 `core/connection.py:36` 被 import，`func_handler` 在 `connection.py:1041` 创建，`handle_llm_function_call` 有两个调用方：`connection.py:1336` 与 `intentHandler.py:174`。

---

## 2. 关键文件清单

| 文件 | 职责 |
|---|---|
| `plugins_func/register.py` | 旧注册中心：`ToolType`(旧)、`Action`、`ActionResponse`、`FunctionItem`、`DeviceTypeRegistry`、`all_function_registry`、`module_func_map`、`@register_function`、`FunctionRegistry` |
| `plugins_func/loadplugins.py` | `auto_import_modules()` 自动导入 `plugins_func/functions/` 下所有模块 |
| `plugins_func/functions/*.py` | 14 个内置插件函数（get_time、web_search、play_music、hass_*、change_role 等） |
| `core/providers/tools/base/tool_types.py` | 新 `ToolType` 枚举 + `ToolDefinition` dataclass |
| `core/providers/tools/base/tool_executor.py` | `ToolExecutor` 抽象基类（3 个抽象方法） |
| `core/providers/tools/unified_tool_manager.py` | `ToolManager`：执行器注册表、工具缓存、`execute_tool` 分发 |
| `core/providers/tools/unified_tool_handler.py` | `UnifiedToolHandler`：对外的唯一门面，持有 5 个执行器 |
| `core/providers/tools/server_plugins/plugin_executor.py` | `ServerPluginExecutor`：执行旧注册表里的插件函数 |
| `core/providers/tools/server_mcp/mcp_executor.py` | `ServerMCPExecutor`：服务端 MCP 工具执行 |
| `core/providers/tools/server_mcp/mcp_manager.py` | `ServerMCPManager`：管理多个 MCP server，3 次重试+重连 |
| `core/providers/tools/server_mcp/mcp_client.py` | `ServerMCPClient`：真正的 MCP 客户端（stdio/SSE/streamable-http） |
| `core/providers/tools/device_mcp/mcp_executor.py` | `DeviceMCPExecutor`：设备端 MCP 工具执行 |
| `core/providers/tools/device_mcp/mcp_client.py` | `MCPClient`：设备端 MCP 会话状态机 |
| `core/providers/tools/device_mcp/mcp_handler.py` | 设备端 MCP 的 WS 收发：初始化握手、工具列表、`call_mcp_tool` |
| `core/providers/tools/device_iot/iot_executor.py` | `DeviceIoTExecutor`：IoT 查询/控制工具执行 |
| `core/providers/tools/device_iot/iot_handler.py` | `handleIotDescriptors` / `handleIotStatus`：IoT 描述符与状态上报 |
| `core/providers/tools/device_iot/iot_descriptor.py` | `IotDescriptor`：IoT 设备的能力模型 |
| `core/providers/tools/mcp_endpoint/mcp_endpoint_executor.py` | `MCPEndpointExecutor`：MCP 接入点工具执行 |
| `core/providers/tools/mcp_endpoint/mcp_endpoint_client.py` | `MCPEndpointClient`：接入点会话状态机 |
| `core/providers/tools/mcp_endpoint/mcp_endpoint_handler.py` | 接入点 WS 收发：`connect_mcp_endpoint`、握手、工具列表、`call_mcp_endpoint_tool` |
| `core/handle/helloHandle.py` | hello 消息里识别 `features.mcp` → 创建 `conn.mcp_client` 并触发 MCP 握手 |
| `core/handle/textHandler/mcpMessageHandler.py` | WS 收到 `{"type":"mcp"}` → 交给 `handle_mcp_message` |
| `core/handle/textHandler/iotMessageHandler.py` | WS 收到 `{"type":"iot"}` → 交给 `handleIotDescriptors/handleIotStatus` |
| `core/utils/util.py` | `sanitize_tool_name`（工具名清洗，行 570） |

---

## 3. 核心数据类型

### 3.1 旧 ToolType（`plugins_func/register.py:9-22`）✔

```python
class ToolType(Enum):
    NONE             = (1, "调用完工具后，不做其他操作")
    WAIT             = (2, "调用工具，等待函数返回")
    CHANGE_SYS_PROMPT= (3, "修改系统提示词，切换角色性格或职责")
    SYSTEM_CTL       = (4, "系统控制...需要传递conn参数")
    IOT_CTL          = (5, "IOT设备控制，需要传递conn参数")
    MCP_CLIENT       = (6, "MCP客户端")
```

每个成员有 `.code`（int）和 `.message`（str）。

### 3.2 新 ToolType（`core/providers/tools/base/tool_types.py:10-17`）✔

```python
class ToolType(Enum):
    SERVER_PLUGIN = "server_plugin"   # 服务端插件（旧注册表函数）
    SERVER_MCP    = "server_mcp"      # 服务端 MCP
    DEVICE_IOT    = "device_iot"      # 设备端 IoT
    DEVICE_MCP    = "device_mcp"      # 设备端 MCP
    MCP_ENDPOINT  = "mcp_endpoint"    # MCP 接入点
```

### 3.3 Action 枚举（`plugins_func/register.py:25-36`）✔

```python
class Action(Enum):
    ERROR    = (-1, "错误")
    NOTFOUND = (0,  "没有找到函数")
    NONE     = (1,  "啥也不干")
    RESPONSE = (2,  "直接回复")
    REQLLM   = (3,  "调用函数后再请求llm生成回复")
    RECORD   = (4,  "记录工具调用到对话历史，不调用LLM")
```

这是**消费端的分发开关**，全局只有这一套，定义在老文件里。

### 3.4 ActionResponse（`plugins_func/register.py:38-42`）✔

```python
class ActionResponse:
    def __init__(self, action: Action, result=None, response=None):
        self.action = action   # 动作类型
        self.result = result   # "喂给 LLM 的"结果（REQLLM/RECORD 走这里）
        self.response = response  # "直接播报的"文本（RESPONSE/ERROR 走这里）
```

> 关键语义：`result` 是给模型看的原始材料，`response` 是给用户听的话。消费端按 action 决定用哪个字段。

### 3.5 FunctionItem（`plugins_func/register.py:45-50`）✔

```python
class FunctionItem:
    def __init__(self, name, description, func, type):
        self.name = name
        self.description = description   # OpenAI function 描述 dict
        self.func = func
        self.type = type                 # 旧的 ToolType！
```

### 3.6 ToolDefinition（`core/providers/tools/base/tool_types.py:20-27`）✔

```python
@dataclass
class ToolDefinition:
    name: str                    # 工具名称
    description: Dict[str, Any]  # OpenAI 函数调用格式描述
    tool_type: ToolType          # 新 ToolType（路由用）
    parameters: Optional[Dict[str, Any]] = None  # 额外参数
```

### 3.7 ToolExecutor 抽象基类（`core/providers/tools/base/tool_executor.py:9-27`）✔

```python
class ToolExecutor(ABC):
    @abstractmethod
    async def execute(self, conn, tool_name, arguments) -> ActionResponse: ...
    @abstractmethod
    def get_tools(self) -> Dict[str, ToolDefinition]: ...
    @abstractmethod
    def has_tool(self, tool_name) -> bool: ...
```

所有 5 个执行器都继承它，因此 `ToolManager` 可以统一处理。

---

## 4. 插件注册层 plugins_func/

### 4.1 register.py 详解

#### 4.1.1 全局注册表（行 80-82）✔

```python
all_function_registry = {}   # 函数名 -> FunctionItem（导入即注册，全局唯一）
module_func_map = {}         # 模块名(文件名) -> [函数名列表]
```

#### 4.1.2 `@register_function` 装饰器（行 85-96）✔

```python
def register_function(name, desc, type=None):
    def decorator(func):
        all_function_registry[name] = FunctionItem(name, desc, func, type)
        module_name = func.__module__.split(".")[-1]   # 取文件名
        module_func_map.setdefault(module_name, []).append(name)
        return func
    return decorator
```

要点：
- **只要模块被 import，装饰器就执行**，函数自动进注册表（无需手动调用注册）。
- `module_func_map` 记录「哪个文件注册了哪些函数」→ 供配置里用**模块名**（=文件名）代替函数名。
- 一个文件里可以注册多个函数（例如 `hass_state.py` 注册了 `hass_get_state` 和 `hass_set_state`）。

#### 4.1.3 FunctionRegistry（行 109-146）✔

```python
class FunctionRegistry:
    def __init__(self): self.function_registry = {}
    def register_function(self, name, func_item=None): ...  # 直接给 item 或从 all_function_registry 取
    def unregister_function(self, name): ...
    def get_function(self, name): ...
    def get_all_functions(self): ...
    def get_all_function_desc(self): ...  # 返回 [每条的 description]
```

> ⚠️ **死代码**：`FunctionRegistry` 全项目零引用（grep 证实只存在于 `register.py:109` 的定义处）。当前主流程用的是 `ToolManager`，`FunctionRegistry` 仅是早期注册方案的遗留，可安全忽略。

#### 4.1.4 DeviceTypeRegistry（行 53-76）✔

```python
class DeviceTypeRegistry:
    def __init__(self): self.type_functions = {}  # type_signature -> {func_name: FunctionItem}
    def generate_device_type_id(self, descriptor):  # name:props:methods 拼签名
    def get_device_functions(self, type_id): ...
    def register_device_type(self, type_id, functions): ...
```

> ⚠️ **死代码**：`DeviceTypeRegistry` 与 `register_device_function` 全项目零引用（grep 证实仅存于 `register.py:53/99` 定义处）。`register_device_function` 只打日志（行 99-106），从不写入任何注册表。当前设备端 IoT 走的是 `IotDescriptor` + `DeviceIoTExecutor`（见 6.4）✔。

### 4.2 loadplugins.py（行 9-25）✔

```python
def auto_import_modules(package_name):
    package = importlib.import_module(package_name)
    package_path = package.__path__
    for _, module_name, _ in pkgutil.iter_modules(package_path):
        importlib.import_module(f"{package_name}.{module_name}")
```

- 遍历 `plugins_func/functions/` 下所有 `.py`，逐个 import → 触发各文件的 `@register_function` 装饰器 → 填充 `all_function_registry`。
- 由 `UnifiedToolHandler._initialize()` 在连接初始化时调用（`unified_tool_handler.py:61`）。

### 4.3 内置插件函数清单 ✔

| 文件 | 函数名 | 旧 ToolType |
|---|---|---|
| get_time.py | `get_lunar` | WAIT (2) |
| web_search.py | `web_search` | SYSTEM_CTL (4) |
| play_music.py | `play_music` | SYSTEM_CTL (4) |
| handle_exit_intent.py | `handle_exit_intent` | SYSTEM_CTL (4) |
| change_role.py | `change_role` | CHANGE_SYS_PROMPT (3) |
| get_weather.py | `get_weather` | SYSTEM_CTL (4) |
| get_news_from_newsnow.py | (新闻) | SYSTEM_CTL (4) |
| get_news_from_chinanews.py | (新闻) | SYSTEM_CTL (4) |
| search_from_ragflow.py | `search_from_ragflow` | SYSTEM_CTL (4) |
| call_device.py | `call_device` | SYSTEM_CTL (4) |
| hass_state.py | `hass_get_state` / `hass_set_state` | SYSTEM_CTL (4) |
| hass_init.py | —（无 @register_function，只导 `append_devices_to_prompt`） | — |
| hass_play_music.py | `hass_play_music` | SYSTEM_CTL (4) |
| change_role.py | `change_role` | CHANGE_SYS_PROMPT (3) |

> ✔ 已核实：内置函数基本都用 `SYSTEM_CTL`（要传 conn），仅 `get_lunar` 用 `WAIT`（不传 conn）、`change_role` 用 `CHANGE_SYS_PROMPT`（传 conn）。
> ⚠️ 注意：配置里写 `"get_time"` 是**模块名**（文件名），展开后是 `get_lunar`。

---

## 5. 统一工具层 core/providers/tools/

### 5.1 UnifiedToolHandler（`unified_tool_handler.py:19-243`）

对外唯一门面。每个连接实例持有一个（`conn.func_handler`）。

#### 5.1.1 构造（行 22-55）✔

```python
def __init__(self, conn):
    self.tool_manager = ToolManager(conn)
    self.server_plugin_executor = ServerPluginExecutor(conn)
    self.server_mcp_executor    = ServerMCPExecutor(conn)
    self.device_iot_executor    = DeviceIoTExecutor(conn)
    self.device_mcp_executor    = DeviceMCPExecutor(conn)
    self.mcp_endpoint_executor  = MCPEndpointExecutor(conn)
    # 按新 ToolType 注册到 ToolManager
    self.tool_manager.register_executor(ToolType.SERVER_PLUGIN, server_plugin_executor)
    self.tool_manager.register_executor(ToolType.SERVER_MCP,    server_mcp_executor)
    self.tool_manager.register_executor(ToolType.DEVICE_IOT,    device_iot_executor)
    self.tool_manager.register_executor(ToolType.DEVICE_MCP,    device_mcp_executor)
    self.tool_manager.register_executor(ToolType.MCP_ENDPOINT,  mcp_endpoint_executor)
    self.finish_init = False
```

#### 5.1.2 异步初始化 `_initialize()`（行 57-79）✔

顺序固定：
1. `auto_import_modules("plugins_func.functions")` → 装载全部插件函数进注册表
2. `await self.server_mcp_executor.initialize()` → 读 `data/.mcp_server_settings.json` 起所有 MCP server（独立协程并发）
3. `await self._initialize_mcp_endpoint()` → 若配置 `mcp_endpoint` 非空且非占位串 → `connect_mcp_endpoint()` 挂到 `conn.mcp_endpoint_client`
4. `self._initialize_home_assistant()` → `hass_init.append_devices_to_prompt(conn)`（ImportError 静默忽略）
5. `self.finish_init = True` → 打日志 `current_support_functions()`

> 任何一步异常只记 error，**不中断后续步骤**，`finish_init` 会保持 False。

#### 5.1.3 `handle_llm_function_call(conn, function_call_data)`（行 139-183）✔

```python
async def handle_llm_function_call(self, conn, function_call_data) -> Optional[ActionResponse]:
    try:
        # 分支1：多函数调用（一次性传多个）
        if "function_calls" in function_call_data:
            responses = [ await tool_manager.execute_tool(call["name"], call.get("arguments", {}))
                          for call in function_call_data["function_calls"] ]
            return self._combine_responses(responses)

        # 分支2：单函数调用
        function_name = function_call_data["name"]
        arguments = function_call_data.get("arguments", {})
        if isinstance(arguments, str):           # LLM 可能返回字符串 JSON
            try:
                arguments = json.loads(arguments) if arguments else {}
            except json.JSONDecodeError:
                return ActionResponse(action=Action.ERROR, response="无法解析函数参数")

        # 发一条显示消息到设备："% 函数名"（屏幕上提示正在调用工具）
        try:
            await send_display_message(self.conn, f"% {function_name}")
        except Exception:  # 只 warning
            pass

        return await self.tool_manager.execute_tool(function_name, arguments)
    except Exception as e:
        return ActionResponse(action=Action.ERROR, response=str(e))
```

#### 5.1.4 `_combine_responses`（行 185-216）✔

```python
def _combine_responses(self, responses):
    if not responses:                 return ActionResponse(NONE, "无响应")
    # 任一 ERROR → 直接返回第一个错误
    for r in responses:
        if r.action == Action.ERROR:  return r
    # 合并 contents 与 responses_text（用 "; " 连接）
    # 最终 action：任一 REQLLM → REQLLM，否则 RESPONSE
    return ActionResponse(action=final_action, result="; ".join(contents) or None,
                          response="; ".join(responses_text) or None)
```

#### 5.1.5 其他门面方法 ✔

| 方法 | 作用 |
|---|---|
| `get_functions()` | `tool_manager.get_function_descriptions()` → OpenAI 格式列表，喂给 LLM |
| `current_support_functions()` | 打日志 + 返回全部工具名 |
| `upload_functions_desc()` | `tool_manager.refresh_tools()`（强制缓存失效） |
| `has_tool(name)` | 查缓存 |
| `register_iot_tools(descriptors)` | 转给 `device_iot_executor.register_iot_tools` + `refresh_tools` |
| `get_tool_statistics()` | 每个执行器的工具数统计 |
| `cleanup()` | `server_mcp_executor.cleanup()` + 关闭 `conn.mcp_endpoint_client` |

### 5.2 ToolManager（`unified_tool_manager.py:9-124`）

#### 5.2.1 状态 ✔

```python
self.executors: Dict[ToolType, ToolExecutor] = {}
self._cached_tools: Optional[Dict[str, ToolDefinition]] = None
self._cached_function_descriptions: Optional[List[Dict]] = None
```

#### 5.2.2 缓存与失效 ✔

- `register_executor()` 注册执行器后调用 `_invalidate_cache()`（行 22）。
- `get_all_tools()`：遍历所有执行器 `get_tools()`，合并成 `{name: ToolDefinition}`；**同名工具 → warning「工具名称冲突」后覆盖**（行 40-42）。
- `get_function_descriptions()`：在 `get_all_tools()` 基础上取每个 `description`（已是 OpenAI 格式 dict），缓存。
- `refresh_tools()` / `upload_functions_desc()`：显式失效。
- 注意：缓存是**惰性**的，只有调用 `get_all_tools`/`get_function_descriptions` 时才重算。动态注册（IoT/MCP 就绪）后必须调 `refresh_tools()`。

#### 5.2.3 `execute_tool(tool_name, arguments)`（行 73-102）✔ 分发核心

```python
async def execute_tool(self, tool_name, arguments) -> ActionResponse:
    try:
        tool_type = self.get_tool_type(tool_name)          # 从缓存查定义
        if not tool_type:
            return ActionResponse(NOTFOUND, response=f"工具 {tool_name} 不存在")
        executor = self.executors.get(tool_type)
        if not executor:
            return ActionResponse(ERROR, response=f"工具类型 {tool_type.value} 的执行器未注册")
        return await executor.execute(self.conn, tool_name, arguments)
    except Exception as e:
        return ActionResponse(ERROR, response=str(e))
```

> 分发依据：缓存的 `ToolDefinition.tool_type`（新枚举）→ 从 `self.executors` 取执行器 → 调 `await executor.execute(conn, name, args)`。

---

## 6. 五大执行器详解

### 6.1 ServerPluginExecutor（`server_plugins/plugin_executor.py:12-156`）✔

**本质**：旧注册表 → 新分发层的桥接器。

#### 6.1.1 `execute`（行 19-55）：按旧 ToolType.code 决定调用签名

```python
func_item = all_function_registry.get(tool_name)
if not func_item:
    return ActionResponse(NOTFOUND, f"插件函数 {tool_name} 不存在")
try:
    if hasattr(func_item, "type"):
        code = func_item.type.code
        if code in (4, 5):            # SYSTEM_CTL, IOT_CTL → 传 conn
            result = func_item.func(conn, **arguments)
        elif code == 2:               # WAIT → 不传 conn
            result = func_item.func(**arguments)
        elif code == 3:               # CHANGE_SYS_PROMPT → 传 conn
            result = func_item.func(conn, **arguments)
        else:                          # NONE/MCP_CLIENT等 → 不传
            result = func_item.func(**arguments)
    else:
        result = func_item.func(**arguments)   # 无 type 一律不传 conn

    if asyncio.iscoroutine(result):    # 兼容 async def 插件
        result = await result
    return result                      # 直接返回插件函数的返回值（应为 ActionResponse）
except Exception as e:
    return ActionResponse(ERROR, response=str(e))
```

> 签名对照速记：**code 4/5 → conn**，**code 3 → conn**，**code 2 → 无 conn**。

#### 6.1.2 `get_tools()`（行 94-135）：工具白名单 = 必须函数 + 配置函数

```python
necessary_functions = ["handle_exit_intent", "get_lunar"]     # 永远注入
config_functions = self.config["Intent"][self.config["selected_module"]["Intent"]]
                    .get("functions", [])                      # 从所选 intent 模块读
config_functions = self._expand_plugin_names(config_functions)  # 模块名→函数名
all_required_functions = list(set(necessary_functions + config_functions))  # 去重

for func_name in all_required_functions:
    func_item = all_function_registry.get(func_name)
    if func_item:
        # 用 config["plugins"][函数名|模块名]["description"] 覆盖默认描述（如果配置了）
        # 新闻插件特例：把 news_sources 塞进 source 参数描述
        tools[func_name] = ToolDefinition(name=func_name,
                                          description=func_item.description,
                                          tool_type=ToolType.SERVER_PLUGIN)
```

#### 6.1.3 `_expand_plugin_names`（行 57-80）

```python
for name in config_functions:
    if name in module_func_map:      # 是模块名（文件名）→ 展开成多个函数名
        expanded.extend(module_func_map[name])
    elif name in all_function_registry:
        expanded.append(name)         # 精确函数名
    else:
        expanded.append(name)         # 未知 → 保留（可能是 MCP 等别的工具）
```

#### 6.1.4 `has_tool`（行 137-139）

```python
return tool_name in all_function_registry   # 只看注册表，不看白名单/缓存
```

#### 6.1.5 描述覆盖（行 82-92, 141-156）

- `_get_plugin_description`：先精确匹配 `config["plugins"][func_name]`，再反查 `module_func_map` 找模块名匹配。
- `_init_news_source_description`：默认 `"澎湃新闻;百度热搜;财联社"`，把分号转顿号写进 `source` 参数描述。

### 6.2 ServerMCP 三件套（server_mcp/）✔

#### 6.2.1 ServerMCPExecutor（`mcp_executor.py`）

```python
async def initialize(self):
    if not self._initialized:
        self.mcp_manager = ServerMCPManager(self.conn)
        await self.mcp_manager.initialize_servers()

async def execute(self, conn, tool_name, arguments):
    # 前置：未初始化 → ERROR("MCP管理器未初始化")
    actual_tool_name = tool_name[4:] if tool_name.startswith("mcp_") else tool_name  # 剥 mcp_ 前缀
    result = await self.mcp_manager.execute_tool(actual_tool_name, arguments)
    return ActionResponse(REQLLM, result=str(result))     # ★ 永远 REQLLM，喂给 LLM 加工
    # ValueError → NOTFOUND；其他 → ERROR

def get_tools(self):
    return {工具名: ToolDefinition(..., tool_type=SERVER_MCP)
            for mcp_tools in mcp_manager.get_all_tools()}  # 每个 {"function":{...}}

def cleanup(self):
    await self.mcp_manager.cleanup_all()
```

> ★ 重要：服务端 MCP 执行结果**强制 REQLLM**（原始结果 str 塞进 result），让 LLM 再组织语言。

#### 6.2.2 ServerMCPManager（`mcp_manager.py`）

- 配置文件：`data/.mcp_server_settings.json`（`get_project_dir() + "data/..."`），取 `json["mcpServers"]`（行 24-47）。
- 并发初始化（行 78-99）：每个 server 一个 `_init_server` 任务（`asyncio.gather`）；单 server 超时 **10 秒**（行 57）；既无 `command` 也无 `url` → 跳过。
- `_init_server`（行 49-76）：加锁后 `clients[name] = client` + `tools.extend(client.get_available_tools())`。
- 初始化完成后（行 95-99）：`conn.func_handler.tool_manager.refresh_tools()` + `current_support_functions()` → 通知缓存刷新。
- `execute_tool`（行 115-175）：找到**第一个**拥有该工具的 client；**最多 3 次重试**，间隔 2 秒，重试前先 `cleanup()` 旧 client 再按配置重连（行 151-172）；`ValueError` 表示任意服务都找不到该工具。

#### 6.2.3 ServerMCPClient（`mcp_client.py`）

- 生命周期：`initialize()` 创建 `_worker` 任务（asyncio.create_task）并等待 `_ready_evt`（行 58-67）。
- `_worker`（行 165-261）：
  - `command` 存在 → **stdio**（`npx` 用 `shutil.which("npx")` 定位；合并 env）
  - `url` 存在 → **SSE**（默认 transport="sse"，或 `streamable-http`/`http`）；旧配置兼容 `API_ACCESS_TOKEN` → 塞进 `Authorization: Bearer` header（行 197-199）
  - 建 `ClientSession` → `initialize()` → `list_tools()`（行 244-252）
  - **工具名清洗**：`tools_dict[sanitize_tool_name(t.name)] = t` + `name_mapping[sanitized] = t.name`（行 248-251）→ 真实调用时才还原真实名。
  - 挂起在 `_shutdown_evt`，等 `cleanup()`。
- `call_tool`（行 115-142）：`name_mapping` 还原真实名；**跨线程安全**：若当前循环 ≠ worker 循环，用 `asyncio.run_coroutine_threadsafe` + `wrap_future`（行 138-142）。
- `cleanup`（行 73-84）：`set()` shutdown 事件，`wait_for(worker_task, timeout=20)`。

### 6.3 DeviceMCP 三件套（device_mcp/）✔

> 与服务端 MCP 的区别：**服务端 MCP 由服务器拉起子进程/连远程 MCP**；**设备端 MCP 是设备（ESP32 等）上跑的 MCP server**，服务器通过已有 WebSocket 用 JSON-RPC 转发调用。

#### 6.3.1 DeviceMCPExecutor（`mcp_executor.py`）

```python
async def execute(self, conn, tool_name, arguments):
    if not hasattr(conn, "mcp_client") or not conn.mcp_client:
        return ActionResponse(ERROR, "设备端MCP客户端未初始化")
    if not await conn.mcp_client.is_ready():
        return ActionResponse(ERROR, "设备端MCP客户端未准备就绪")
    args_str = json.dumps(arguments) if arguments else "{}"
    result = await call_mcp_tool(conn, conn.mcp_client, tool_name, args_str)
    # 结果若是 {"action": "..."} JSON（视觉大模型专用）→ 直接映射 Action
    if isinstance(result, str):
        resultJson = json.loads(result) or None
    if resultJson 是 dict 且含 "action":
        return ActionResponse(action=Action[resultJson["action"]],
                              response=resultJson.get("response",""))
    return ActionResponse(REQLLM, result=str(result))     # 平时强制 REQLLM
    # ValueError → NOTFOUND；其他 → ERROR
```

> ★ 特例：如果设备端 MCP 返回 `{"action": "RESPONSE", "response": "..."}` 形式的 JSON，直接采用（视觉大模型不经过二次 LLM）。否则一律 REQLLM。

#### 6.3.2 MCPClient 会话状态机（`mcp_client.py`）

```python
class MCPClient:
    def __init__(self):
        self.tools = {}            # sanitized_name -> tool_data
        self.name_mapping = {}     # sanitized_name -> 原始名
        self.ready = False
        self.call_results = {}     # id -> Future（等设备回包）
        self.next_id = 1
        self.lock = asyncio.Lock()
        self._cached_available_tools = None
```

方法：`has_tool` / `get_available_tools`（带缓存）/ `is_ready` / `set_ready` / `add_tool`（sanitize 后存）/ `get_next_id` / `register_call_result_future` / `resolve_call_result` / `reject_call_result` / `cleanup_call_result`。

> 全部用 `asyncio.Lock` 保护，因为 WS 收包与业务执行在不同协程并发访问。

#### 6.3.3 mcp_handler.py：设备端 MCP 的帧协议

- `send_mcp_message`（行 103-115）：先检查 `conn.features.get("mcp")` → 包成 `{"type": "mcp", "payload": payload}` 发 WS。
- `send_mcp_initialize_message`（行 238-270）：握手报文，**id=1**：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{
   "protocolVersion":"2024-11-05",
   "capabilities":{"roots":{"listChanged":true},"sampling":{},"vision":{"url":vision_url,"token":token}},
   "clientInfo":{"name":"XiaozhiClient","version":"1.0.0"}}}
```

  - `vision_url` 来自 `get_vision_url(conn.config)`；`token` 用 `AuthToken(conn.config["server"]["auth_key"])` 对 `device-id` 签发（行 243-250）。
- `send_mcp_tools_list_request`（行 273-281）：**id=2**，`method:"tools/list"`。
- `send_mcp_tools_list_continue_request`（行 284-293）：分页续取，仍用 **id=2** + `params.cursor`。
- `handle_mcp_message(conn, mcp_client, payload)`（行 118-235）分发：
  - 含 `result`：
    - `id` 在 `call_results` → **工具调用响应**，`resolve_call_result(id, result)` 直接返回。
    - `id==1` → 握手响应，打日志 serverInfo，`sleep(1)` 后发 `tools/list`（行 141-155）。
    - `id==2` → 工具列表响应（行 157-219）：逐个 `add_tool`；**把所有工具描述里的原始名替换为 sanitized 名**（行 194-205）；有 `nextCursor` → 发续取；否则 `set_ready(True)` + `refresh_tools()` + `current_support_functions()`。
  - 含 `method` → 客户端主动请求（仅日志）。
  - 含 `error` → 按 id `reject_call_result(id, Exception(...))`。

- `call_mcp_tool(conn, mcp_client, tool_name, args, timeout=30)`（行 296-403）核心：
  1. 检查 ready + has_tool。
  2. `tool_call_id = get_next_id()`；注册 `result_future`。
  3. **参数解析**（行 317-364）：字符串 → `json.loads`；解析失败 → 用正则 `\{[^{}]*\}` 抓多个 JSON 对象**合并**成一个 dict（兼容 LLM 拼出多个对象的情况）。
  4. 发 `{"jsonrpc":"2.0","id":tool_call_id,"method":"tools/call","params":{"name":实际名,"arguments":{...}}}`。
  5. `await asyncio.wait_for(result_future, timeout)`（默认 **30 秒**）：
     - 超时 → `cleanup_call_result` + `raise TimeoutError`。
     - 结果 `isError == True` → RuntimeError。
     - `content[0].text` → 直接返回该文本（不再 JSON 解析）；否则 `str(raw_result)`。

### 6.4 DeviceIoT（device_iot/）✔

#### 6.4.1 IotDescriptor（`iot_descriptor.py`）

```python
class IotDescriptor:
    def __init__(self, name, description, properties, methods):
        self.properties = []   # [{"name","description","value"}]
        # value 按 type 给默认值：number→0, boolean→False, 其他→""
        self.methods = []      # [{"description","name","parameters":{k:{"description","type"}}}]
```

#### 6.4.2 iot_handler.py

- `handleIotDescriptors(conn, descriptors)`（行 15-66）：
  1. **等待** `conn.func_handler.finish_init`，最多 5 秒（否则 return，行 17-27）。
  2. 对每个描述符：无 properties 且无 methods → 跳过；无 properties → **从 methods 的参数里补造 properties**（行 37-48）。
  3. 构建 `IotDescriptor` 存 `conn.iot_descriptors[name]`（行 57）。
  4. 有变化 → `conn.func_handler.register_iot_tools(descriptors)` → `current_support_functions()`（行 61-65）。
- `handleIotStatus(conn, states)`（行 68-87）：按 name 匹配描述符，逐 property 更新 value，**类型不一致 → 拒绝更新并报错**。

#### 6.4.3 DeviceIoTExecutor（`iot_executor.py`）

工具名**动态生成**，两种模式（行 28-96）：

```
查询工具：get_{device_name}_{property_name}   → Action.RESPONSE
控制工具：{device_name}_{method_name}          → Action.REQLLM
```

- `get_` 前缀 → 查询（行 28-53）：`tool_name.split("_", 2)` 拆出 device/property；从 `conn.iot_descriptors`（不区分大小写）取 property 的当前 value；成功 → `response_success` 模板里替换 `{value}` → **RESPONSE**；失败 → `response_failure` → **ERROR**。
- 非 get_ 前缀 → 控制（行 54-94）：`split("_", 1)` 拆 device/method；控制参数过滤掉 `response_success/response_failure`；拼 `{"type":"iot","commands":[{"name","method","parameters"}]}` 发 WS（`_send_iot_command` 行 111-133）；`sleep(0.1)` 等设备反馈；替换 `response_success` 里的 `{参数名}` 与 `{value}` 占位符 → **REQLLM**（让 LLM 用模板+参数生成自然语言回复）。
- `register_iot_tools(descriptors)`（行 135-230）：

```python
for descriptor in descriptors:
    # properties → 每个属性一个 get_{device}_{prop} 查询工具
    #   参数只有 response_success（必填，须含 {value}）和 response_failure（必填）
    # methods   → 每个方法一个 {device}_{method} 控制工具
    #   参数 = 方法原始参数 + response_success/response_failure，全部 required
```

> ⚠️ 名称解析坑：设备名/属性名里**不能再含下划线**，否则 `split("_", 2)` / `split("_", 1)` 解析错位（详见 9.4）。

### 6.5 MCPEndpoint（mcp_endpoint/）✔

> 「MCP 接入点」：服务器主动以 **websocket 直连**一个远程 MCP 端点（URL 由配置 `mcp_endpoint` 指定，类似第三方 MCP 网关）。

#### 6.5.1 mcp_endpoint_handler.py

- `connect_mcp_endpoint(url, conn)`（行 14-42）：
  - 空 / 含「你的」/ "null" → 返回 None。
  - `websockets.connect(url)`；建 `MCPEndpointClient`；`set_websocket`；起 `_message_listener` 协程；然后**同步顺序**发：initialize（id=1）→ `notifications/initialized` 通知 → `tools/list`（id=2）。
- `_message_listener`（行 45-56）：`async for message in websocket` → `handle_mcp_endpoint_message`；连接关闭/异常 → `set_ready(False)`。
- `handle_mcp_endpoint_message`（行 58-221）：与设备端 MCP 高度相似 —— `call_results` 优先、id==1 握手、id==2 工具列表（含 nextCursor 分页 + 描述名替换 + `set_ready(True)` + `refresh_tools`）。
- `call_mcp_endpoint_tool`（行 286-392）：与 `call_mcp_tool` 完全同构（JSON-RPC over websocket、id 自增、30 秒超时、isError 判定、content[0].text）。

#### 6.5.2 MCPEndpointClient（`mcp_endpoint_client.py`）

与设备端 `MCPClient` 同构，外加 `websocket` 字段与 `set_websocket/send_message/close`（行 97-112）。

#### 6.5.3 MCPEndpointExecutor（`mcp_endpoint_executor.py`）

与 DeviceMCPExecutor 同构：检查 `conn.mcp_endpoint_client` 存在且 `is_ready` → `call_mcp_endpoint_tool` → 结果 JSON 含 `action` 直接映射，否则 `REQLLM(str(result))`（行 49-60）。

---

## 7. 调用链全流程

### 7.1 主流程：`connection.py: chat()` (function_call)

完整时序 ✔（对应 `connection.py:1052-1500`）：

```
用户语音 → ASR → chat(query, depth=0)
  │
  ├─ depth==0: 新 sentence_id、dialogue 放 user 消息、TTS 发 FIRST
  ├─ depth>=MAX_DEPTH(5): 注入"已达到最大工具调用次数限制"强制直接回答（禁工具）
  │
  ├─ functions = func_handler.get_functions()（intent_type=="function_call" 且非强制）
  ├─ 调 LLM（流式）→ 可能产出 tool_calls / function_call
  │
  └─ 有 tool_calls（行 1311-1369）:
      ├─ 先 TTS 播报/记录已流式文本 → dialogue assistant 消息
      ├─ 对每个 tool_call:
      │    enqueue_tool_report(上报工具调用)
      │    future = run_coroutine_threadsafe(
      │              func_handler.handle_llm_function_call(self, tool_call_data),
      │              self.loop)
      │    futures_with_data.append((future, tool_call_data, tool_input))
      ├─ tool_call_timeout = config.get("tool_call_timeout", 30)   # 默读 30 秒
      ├─ 逐个 future.result(timeout=tool_call_timeout)
      │    └─ 超时/异常 → ActionResponse(ERROR, "哎呀，网络遇到点问题，请稍后再试下！")
      ├─ 上报结果 (enqueue_tool_report, report_tool_call=False)
      └─ self._handle_function_result(tool_results, depth, streamed_text)
```

### 7.2 `_handle_function_result`：Action 分发（行 1394-1500）✔

```python
need_llm_tools = []; record_tools = []

for result, tool_call_data in tool_results:
    if result.action in (RESPONSE, NOTFOUND, ERROR):
        text = result.response if result.response else result.result
        if streamed_text and text in streamed_text:
            pass  # 已播过，跳过（防重复 TTS）
        else:
            tts_one_sentence(conn, TEXT, content_detail=text)
        dialogue.put(Message(role="assistant", content=text))
    elif result.action == REQLLM:
        need_llm_tools.append((result, tool_call_data))
    elif result.action == RECORD:
        record_tools.append((result, tool_call_data))
    else:  # NONE
        pass
```

**RECORD 分支**（行 1420-1464）：写「标准三段式」到对话历史——
1. `Message(role="assistant", tool_calls=[...])`（构造含 id/function/type/index 的 tool_calls）
2. 对每条：`Message(role="tool", tool_call_id=id或新uuid, content=result)`
3. `Message(role="assistant", content="，".join(response_parts))` —— **必须补一条 assistant 收尾**，避免出现 `user→tool` 的非法邻接（行 1457-1464 注释明确写了理由：保证下一条是 user 而非接 tool）。

**REQLLM 分支**（行 1466-1500）：同样写 assistant(tool_calls) + tool 消息 → **`self.chat(None, depth+1)` 递归**（行 1500），让 LLM 带着工具结果生成最终回答。到达 MAX_DEPTH 由 7.1 的强制回答兜底。

> 供需表：`result.response` 用于「直接播报」（RESPONSE/NOTFOUND/ERROR）；`result.result` 用于「喂 LLM / 记历史」（REQLLM/RECORD）。

### 7.3 次流程：intentHandler.py（intent 模式快捷函数）✔

`intent_llm` 模式下识别出的 `function_call`（如 play_music）走 `core/handle/intentHandler.py:166-226`：

```python
result = run_coroutine_threadsafe(
    conn.func_handler.handle_llm_function_call(conn, function_call_data),
    conn.loop).result(timeout=tool_call_timeout)

if result.action == Action.RESPONSE:      # 直接回复
    speak_txt(conn, result.response)
elif result.action == Action.REQLLM:      # 工具结果 → replies with LLM
    dialogue.put(Message(role="tool", content=result.result))
    llm_result = conn.intent.replyResult(result.result, original_text)
    speak_txt(conn, llm_result or result.result)
elif result.action in (NOTFOUND, ERROR):
    speak_txt(conn, result.response or result.result)
elif function_name != "play_music":       # 兼容旧行为
    speak_txt(conn, result.response or result.result)
```

> 与主流程的差异：intent 路径**不递归 chat()**，而是直接调 `intent.replyResult` 生成一次回复。play_music 走 `RECORD` 时对它不播报（音乐由 TTS 队列 FILE 消息实际播放，见 play_music.py:199-230）。

### 7.4 完整示例走查：用户问「今天农历几号」

```
1. ASR "今天农历几号" → chat()
2. LLM(带 functions=[get_lunar,...]) → function_call {name:"get_lunar", arguments:"{}"}
3. handle_llm_function_call:
     arguments = json.loads("{}") → {}
     send_display_message(conn, "% get_lunar")       # 屏幕提示
     ToolManager.execute_tool("get_lunar", {})
       → ToolType.SERVER_PLUGIN → ServerPluginExecutor
       → func_item.type.code==2(WAIT) → func(**{})   # 不传 conn
       → get_lunar() 内部查缓存/算农历 → ActionResponse(REQLLM, 农历文本)
4. _handle_function_result:
     REQLLM → need_llm_tools
     dialogue: assistant(tool_calls) + tool(农历文本)
     chat(None, depth=1)  → LLM 用农历文本生成自然回复 → TTS 播报
```

### 7.5 完整示例走查：播放音乐

```
1. 意图识别（intent_llm）→ function_call {name:"play_music", arguments:{"song_name":"...}}
2. intentHandler → handle_llm_function_call → ServerPluginExecutor
     code==4(SYSTEM_CTL) → play_music(conn, song_name=...)   # 传 conn
     play_music → handle_music_command → 匹配本地音乐 → 往 TTS 队列塞 FILE 消息(实际播放)
     → ActionResponse(RECORD, result="指令已接收", response="正在为您播放音乐")
3. intentHandler: action==RECORD 且 function_name=="play_music" → 不额外播报
   （音乐引导语+音频已由 play_music 内部塞进 TTS 队列）
```

---

## 8. 动态注册与生命周期

### 8.1 时间线（单个连接）

```
设备连接 → helloHandle.handleHelloMessage
   │  features.mcp == true → conn.mcp_client = MCPClient()        (helloHandle:56)
   │  → create_task(send_mcp_initialize_message(conn))            (helloHandle:65) → 设备回 tools 列表 → set_ready + refresh_tools
   ▼
ConnectionHandler 初始化
   │  intent 装配 → func_handler = UnifiedToolHandler(self)        (connection.py:1041)
   │  → run_coroutine_threadsafe(func_handler._initialize, loop)   (connection.py:1045)
   │     1. auto_import_modules → 插件进 all_function_registry
   │     2. ServerMCPExecutor.initialize → 拉起服务端 MCP（10s 超时/个）
   │     3. MCP 接入点（config["mcp_endpoint"]）
   │     4. Home Assistant 设备入提示词
   │     5. finish_init = True
   ▼
  聊天中随时可能到达的异步事件：
   │  {"type":"iot", "descriptors":[...]} → handleIotDescriptors → conn.iot_descriptors + register_iot_tools + refresh
   │  {"type":"iot", "states":[...]}      → handleIotStatus → 更新 property value
   │  {"type":"mcp", "payload":{...result...}} → handle_mcp_message → resolve/reject future
```

### 8.2 缓存一致性要点

- `ToolManager` 有 `_cached_tools` / `_cached_function_descriptions` 两份缓存。
- **失活途径**：`register_executor`、`refresh_tools`、`upload_functions_desc`。
- **动态注册后的刷新点**（代码里都有显式调用）：
  - ServerMCPManager 初始化完 → `refresh_tools` + `current_support_functions`（mcp_manager.py:95-99）
  - 设备端 MCP tools 列表收齐 → `refresh_tools` + `current_support_functions`（mcp_handler.py:216-218）
  - MCP 接入点 tools 列表收齐 → 同上（mcp_endpoint_handler.py:177-185）
  - IoT 描述符注册完 → `register_iot_tools` 内部 `refresh_tools`（unified_tool_handler.py:221）

---

## 9. 关键机制与坑

### 9.1 两套 ToolType（务必区分）★

| 场景 | 用哪套 |
|---|---|
| `@register_function(..., type=...)` 装饰器 | 旧 ToolType（决定传不传 conn） |
| `ToolDefinition.tool_type` / `register_executor` | 新 ToolType（决定路由到哪个执行器） |
| `Module_name` 配置（`Intent.functions`） | 与旧注册表交互（module_func_map 展开） |

### 9.2 工具名冲突

`ToolManager.get_all_tools` 遇到重名 → `warning("工具名称冲突")` 并**后者覆盖前者**（unified_tool_manager.py:40-42）。注册顺序固定（SERVER_PLUGIN 最先），所以**插件名会被同名 MCP 工具覆盖**。

### 9.3 mcp_ 前缀

仅 `ServerMCPExecutor` 剥 `mcp_` 前缀（`tool_name[4:]`）。注意：**工具名清洗用的 `sanitize_tool_name` 只替换非法字符为 `_`**，不会主动加 `mcp_`。若配置/远端工具名直接带 `mcp_`，执行时会剥掉再找（mcp_executor.py:37-38, 81-83）。

### 9.4 IoT 工具名下划线拆分陷阱

`get_` 查询用 `split("_", 2)`，控制用 `split("_", 1)`——**设备名/属性名/方法名中出现下划线会解析错位**。生成工具名时 `device_name.lower()` 与 `prop.lower()` 原样拼接，未做转义。

### 9.5 设备端 / 接入点 MCP 的「action JSON 特例」

两个 Executor 都检测结果字符串是否为 `{"action": "..."}` dict，是则按 `Action[name]` 直接映射（视觉大模型专用通道），否则 REQLLM。**大小写敏感**：`Action[resultJson["action"]]` 要求值等于枚举名（如 `"RESPONSE"`）。

### 9.6 `play_music` 在 intentHandler 的特殊处理

`intentHandler.py:215` 的 `elif function_name != "play_music"`：RECORD/NONE 类 action 只有在**非 play_music** 时才播报 response——因为 play_music 已通过 TTS 队列里插入的 `ContentType.FILE` 消息播放了实际音乐（play_music.py:215-222）。

### 9.7 工具调用超时

- 统一配置键 `tool_call_timeout`，默认 **30** 秒（connection.py:1344、intentHandler.py:170）。
- 主流程超时 → 造一个 `ActionResponse(ERROR, "哎呀，网络遇到点问题，请稍后再试下！")` 防卡死（connection.py:1360-1363）。
- 设备端/接入点 MCP 的 `call_*_tool` 自身也有 30 秒 `asyncio.wait_for`。

### 9.8 跨线程执行

`handle_llm_function_call` 都是 `asyncio.run_coroutine_threadsafe(..., self.loop)` 提交到连接的事件循环（connection.py:1335-1340、intentHandler.py:173-178）。工具内部若同步阻塞长操作（如 get_lunar 的 cnlunar 计算），会占住事件循环——插件函数尽量 async。

### 9.9 MCP 工具名清洗（sanitize）

`sanitize_tool_name` = `re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]", "_", name)`（util.py:573），**保留中文**。服务器用它做 `tools_dict` 的 key，并维护 `name_mapping` 还原真实名调用。

---

## 10. 配置项汇总

| 配置键 | 位置 | 作用 |
|---|---|---|
| `Intents[selected_module].functions` | config | 服务端插件白名单（模块名或函数名均可，会展开） |
| `plugins.<函数名>.description` | config | 覆盖插件函数的 OpenAI 描述文本 |
| `plugins.<函数名>.news_sources` | config | 新闻工具 `source` 参数的候选值（默认"澎湃新闻;百度热搜;财联社"） |
| `plugins.web_search.{provider,api_key,max_results}` | config | web_search：metaso / tavily |
| `plugins.search_from_ragflow.{base_url,api_key,dataset_ids}` | config | RAGFlow 知识库检索 |
| `plugins.play_music.{music_dir,music_ext,refresh_time}` | config | 本地音乐目录/扩名/刷新周期 |
| `data/.mcp_server_settings.json` → `mcpServers` | 文件 | 服务端 MCP server 定义（command/url/args/env/transport/headers/timeout...） |
| `mcp_endpoint` | config | MCP 接入点 WS URL（含"你的"/"null"/空 → 跳过） |
| `server.auth_key` | config | 设备端 MCP 初始化 vision token 的签名密钥 |
| `tool_call_timeout` | config | 工具调用总超时（默认 30 秒） |

---

## 11. 扩展指南：如何新增一个工具

### 11.1 新增服务端插件函数（最快路径）

1. 在 `plugins_func/functions/` 下新建 `my_tool.py`，或在既有文件追加：

```python
from plugins_func.register import register_function, ToolType, ActionResponse, Action

my_tool_function_desc = {
    "type": "function",
    "function": {
        "name": "my_tool",
        "description": "我的新工具做什么",
        "parameters": {"type": "object", "properties": {...}, "required": [...]},
    },
}

@register_function("my_tool", my_tool_function_desc, ToolType.SYSTEM_CTL)  # 或 WAIT
async def my_tool(conn, **kwargs):
    ...
    return ActionResponse(Action.REQLLM, result_text)   # 或 RESPONSE / RECORD
```

2. 在 `Intents[你的intent].functions` 里加 `"my_tool"`（或模块名 `"my_tool"`）。
3. 重启服务（`auto_import_modules` 在连接初始化时执行）。

> 返回 Action 选择：想让 LLM 加工结果 → `REQLLM`+result；想直接播报 → `RESPONSE`+response；只想记历史 → `RECORD`+result。

### 11.2 新增服务端 MCP server

1. 编辑 `data/.mcp_server_settings.json`：

```json
{ "mcpServers": {
   "my-server": { "command": "npx", "args": ["-y", "some-mcp-package"] }
}}

// 或远程： { "url": "https://...", "transport": "sse" | "streamable-http", "headers": {...} }
```

2. 重启。工具自动出现在 functions 列表，执行走 REQLLM。

### 11.3 新增 IoT 设备能力

设备在 `{"type":"iot","descriptors":[...]}` 里上报描述符（name/description/properties/methods）→ 服务器自动生成 `get_*` 查询工具与 `{device}_{method}` 控制工具（工具名规则见 6.4.3），无需改服务端代码。

### 11.4 新增设备端 MCP server（设备侧）

设备需实现 JSON-RPC over WS：id=1 initialize（含 vision 能力）→ id=2 tools/list（支持 nextCursor 分页）→ 之后响应 tools/call。工具名建议避免非法字符（会被 `sanitize_tool_name` 清洗）。

---

> 相关文件：`notes/xiaozhi-pseudocode-flow.md`（第 7 章工具系统宏观流程）、`notes/code-flow-and-logic.md`（全局数据流）。