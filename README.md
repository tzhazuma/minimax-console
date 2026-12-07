# MiniMax 本地控制台

一个纯本地的 Web 操作台，把实验室 GPU 服务器上的三个 MiniMax 生成服务
（音乐 / 音频、视频、图像）整合到一个界面里，并负责本地 SSH 隧道、异步任务与结果留存。

- 全部代码只在本目录 `cs240proj/minimax_console/` 下。
- 前端是原生 HTML/CSS/JS，无构建工具、无 npm 依赖。
- 后端是 Python + FastAPI + uvicorn，虚拟环境为 `.venv`。
- 远程服务**未就绪时控制台仍能正常启动**，状态面板会显示具体原因，提交任务返回明确错误，不会伪造成功。
- 支持两台 GPU 主机（`10.19.138.148` / `10.19.138.149`）**一键切换**，两台机器上各装了一份
  **按需加载路由器**，控制台会显示模型是否已在显存里，并允许用户在界面上选择加载配置（profile）。
- GitHub：<https://github.com/tzhazuma/minimax-console>

## 它连接的是什么

远程 30010/30020/30030 上跑的不是模型进程本身，而是一层**按需加载路由器**：

- 常驻时**不占显存**，`GET /health` 返回 `{"loaded": false, "state": "unloaded"}`；
- 收到生成请求时才把后端模型拉进显存，然后转发请求；
- 空闲 900 秒（15 分钟）后自动卸载，把显存还给其他同学；
- `POST /api/load` / `POST /api/unload` 可以手动预加载/卸载；
- 生成请求体里的 `load_profile`（或 `profile`）字段指定本次用哪套加载配置，
  比如视频 `fp8_4gpu` / `fp8_2gpu` / `ref2va`，图像 `fp8_4gpu` / `fp8_2gpu` / `bf16_4gpu`，
  音乐 `auto_offload` / `bf16_single` / `sgl_omni`。三套服务的 profile 名不同，且随服务端配置
  变化，所以控制台**每次都用 `/api/profiles` 动态拉取**，不写死在 `config.json` 里。

因此“提交后等一两分钟才出结果”是正常现象：那是路由器在装模型。首次加载可能长达数分钟。

## 架构（文字图）

```
                        ┌──────────────────────────── 本机 127.0.0.1 ───────────────────────────┐
  浏览器  ──────────────▶  :8765  server.py (FastAPI)
  http://127.0.0.1:8765/  │         ├── 静态页面 static/index.html / app.js / styles.css        │
                          │         ├── 任务队列 ThreadPoolExecutor → 状态机 queued/running/... │
                          │         ├── 产物保存 output/<task_id>.<ext> → /api/tasks/{id}/file  │
                          │         ├── 状态轮询 /api/status（服务 /health + 路由器 /api/status）│
                          │         └── 每个目标一个 TunnelManager，按需 ensure()                │
                          │                                                                     │
                          │  :13099 tunnel_daemon.py（登录自启的守护进程，看门狗每 15 s 检查）    │
                          │         └── 同时保活 148 / 149 两条隧道                              │
                          │                                                                     │
                          │  :13010/:13020/:13030  (目标 148)   ← ssh -N -L 多端口转发            │
                          │  :13110/:13120/:13130  (目标 149，端口偏移 +100)                     │
                          └────────────┼──────────────────────────────────────────────────────┘
                                       │   aTrust VPN（10.19.138.x 必须经零信任 VPN）
                                       ▼
                    10.19.138.148:30010/30020/30030      10.19.138.149:30010/30020/30030
                    视频 H3 · 图像 H3-Image · 音乐 Music3   （同样三个按需加载路由器）
```

要点：

1. **浏览器只访问 127.0.0.1:8765**；生成请求由后端发往 `127.0.0.1:130x0`（或 149 的 `131x0`），
   再由 SSH 转发到远程 30010/30020/30030。Windows 直连大 body / 长连接的问题因此绕开。
2. **隧道按需建立**：`server.py` 在提交任务前调用该目标的 `TunnelManager.ensure()`；端口未监听时会
   自动拉起 `ssh -N -L ...`，等待端口就绪。后台还有一个每 20 秒的 warm loop，守护进程另有
   15 秒看门狗，掉线自动重连。
3. **隧道端口开着 ≠ 服务已就绪**。SSH 在远程端口没监听时也会接受本地连接，随后连接被重置。
   状态探测会区分：`隧道未建立` / `服务未启动` / `启动中/未就绪` / `在线`。
4. 任务异步：提交立即返回 `task_id`，前端轮询 `/api/tasks/{id}`；产物落盘后可预览和下载，
   历史记录持久化在 `output/tasks.json`。任务会记住提交时选的目标主机与加载配置。

## 目录结构

```
minimax_console/
├── server.py              FastAPI 应用：静态资源、REST API、异步任务、结果解码、目标切换
├── tunnel_core.py         多端口 SSH 隧道：按需启动、保活、看门狗；每个目标一个 TunnelManager
├── tunnel_daemon.py       登录自启的隧道守护进程：同时保活 148 / 149 + 13099 状态端口
├── verify_console.py      端到端自检：控制台 → 目标 → 隧道 → 路由器 → 最小生成任务
├── config.json            目标主机、服务地址、端口、端点路径、请求模板、超时、选项
├── requirements.txt       fastapi / uvicorn
├── start_console.ps1      一键启动：venv → 守护进程 → 隧道 → uvicorn → 浏览器
├── install_tunnel.ps1     注册计划任务 + HKCU Run 键（AtLogOn，失败重启）
├── static/
│   ├── index.html         单页三 Tab：音乐 / 视频 / 图像 + 目标切换 + 加载配置
│   ├── styles.css         深色主题
│   └── app.js             轮询任务、状态灯、profile 下拉、历史、高级设置
├── .gitignore             排除 .venv / __pycache__ / logs / output
├── .venv/                 Python 3.15 虚拟环境（不入库）
├── logs/                  console.*.log、tunnel/148/ssh.*.log、tunnel/149/…（不入库）
└── output/                tasks.json + 生成产物（不入库）
```

## 安装

本机已有 Python 3.15（`C:\Program Files\Python315\python.exe`）。`start_console.ps1` 会自动
创建 `.venv` 并安装依赖；也可以手动：

```powershell
cd C:\Users\tzh03\Downloads\cs240proj\minimax_console
& 'C:\Program Files\Python315\python.exe' -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

隧道依赖：

- SSH 私钥 `~/.ssh/id_ed25519_kimi_5090`，远程账号 `tangzh@10.19.138.148`；
- 本机与 `10.19.138.x` 之间必须连上深信服 aTrust 零信任 VPN；
- 优先使用 Git 自带 ssh（`C:\Program Files\Git\usr\bin\ssh.exe`），因为 Windows OpenSSH 对
  私钥 ACL 更严格，可能拒绝该密钥。

安装隧道自启（可选，但推荐）：

```powershell
powershell -ExecutionPolicy Bypass -File .\install_tunnel.ps1
```

它会注册计划任务 `MiniMaxConsole-AutoTunnel`（AtLogOn + 电池/空闲/无执行时长限制 + 崩溃重启）
和 HKCU Run 键 `MiniMaxConsoleAutoTunnel`。卸载：

```powershell
powershell -ExecutionPolicy Bypass -File .\install_tunnel.ps1 -Uninstall
```

> 非管理员无法注册 AtStartup 触发器（报 0x80070005），所以脚本只用 AtLogOn；Run 键是第二个
> 独立的登录启动钩子。

## 配置项（config.json）

```jsonc
{
  "server": {
    "host": "127.0.0.1", "port": 8765,
    "output_dir": "output", "log_dir": "logs",
    "max_parallel": 3, "warm_tunnel": true,
    "status_cache_seconds": 2.0
  },
  "active_target": "148",            // 当前使用的目标主机
  "targets": [                       // 每台机器一个目标，端口彼此错开
    { "id": "148", "label": "148 · 10.19.138.148",
      "host": "10.19.138.148", "user": "tangzh", "local_port_offset": 0 },
    { "id": "149", "label": "149 · 10.19.138.149",
      "host": "10.19.138.149", "user": "tangzh", "local_port_offset": 100 }
  ],
  "ssh": {
    "key": "~/.ssh/id_ed25519_kimi_5090",   // 两个目标共用同一把私钥
    "ssh_bin": "",                  // 空 = 自动找 Git ssh
    "log_dir": "logs/tunnel",       // 实际写到 logs/tunnel/<target_id>/
    "watchdog_interval": 15,       // 秒
    "connect_timeout": 8,          // ssh ConnectTimeout
    "ensure_timeout": 25,          // 等待本地端口就绪的上限
    "daemon_status_port": 13099
  },
  "services": {
    "video": {
      "label": "视频", "kind": "video",
      "remote_port": 30010, "local_port": 13010,   // 目标 148 用 13010，149 自动 +100 = 13110
      "base_url": "",               // 空 = http://127.0.0.1:<local_port>
      "api_key": "",
      "health_paths": ["/health", "/v1/models", "/"],
      "generate_paths": ["/v1/video/generations", "/v1/chat/completions"],
      "response_type": "auto",      // auto | json | binary
      "estimated_seconds": 120,
      "timeout": 1200,
      "payload_template": { /* 支持 {{prompt}} {{duration}} {{aspect_ratio}} ... */ },
      "options": { /* 前端下拉框选项 */ }
    }
    // music / image 同构
  }
}
```

- **目标（targets）**：`local_port = 服务 local_port + target.local_port_offset`。
  所以 148 是 `13010/13020/13030`，149 是 `13110/13120/13130`；两条隧道可以同时存在，
  切换目标不会打断另一台机器的转发。`active_target` 会被 UI 的切换按钮改写。
- **profile 不在配置里**：加载配置列表完全由服务端路由器的 `/api/profiles` 决定，前端每 5 秒
  随 `/api/status` 刷新一次，服务端改了 profile 名字/显存估算，界面自动跟着变。
- **路径不确定时**默认按 OpenAI 风格：图像 `POST /v1/images/generations`，音乐
  `POST /v1/audio/speech`（路由器同时接受 `/v1/audio/generations`），视频
  `POST /v1/video/generations`；`generate_paths` 按顺序尝试，404/405 自动换下一个。
- **响应解析**是 `auto`：支持二进制响应体、JSON 里的 URL / data URI / base64（`url`、`b64_json`、
  `audio`、`video`、`image`、`data`、`images[]`、OpenAI `choices[].message.content` 等）。
  若 URL 指向 `10.19.138.148:<remote_port>`，会自动改写到本地转发端口再下载。
- 参考图以 data URI 放入请求模板变量：`{{image_part}}` / `{{image_data_uri}}` /
  `{{first_frame_part}}` / `{{last_frame_part}}` 等；未提供时对应键/列表项会被自动删除。
- 音乐的后端是 `/v1/audio/speech`：`input` = 歌词（必填，控制台留空时自动填 `[instrumental]`），
  `instructions` = 风格描述，`audio_duration` = 秒数。界面上的“歌词”输入框对应 `input`。
- 高级设置对话框可以改 `base_url`、`health_paths`、`generate_paths`、`response_type`、
  `timeout`、`payload_template`，保存即写入 `config.json` 并生效。修改 `ssh`、目标或端口后需重启控制台/守护进程。

## 双目标：148 / 149

页面左上角的“目标”是一个分段按钮，点一下即切换，`POST /api/target {"id":"149"}` 会把
`active_target` 写回 `config.json`、清空状态缓存、并为该目标按需建立 SSH 转发。

| 目标 | SSH | 视频 | 图像 | 音乐 | 日志 |
|------|-----|------|------|------|------|
| `148` | `tangzh@10.19.138.148` | `127.0.0.1:13010` | `127.0.0.1:13020` | `127.0.0.1:13030` | `logs/tunnel/148/` |
| `149` | `tangzh@10.19.138.149` | `127.0.0.1:13110` | `127.0.0.1:13120` | `127.0.0.1:13130` | `logs/tunnel/149/` |

- 每个目标有独立的 `TunnelManager`（独立 ssh 进程、独立日志目录），互不影响。
- 任务提交时会把当前目标记进任务（`task.target_id`），由提交时选中的目标执行，切换目标不会
  让排队中的任务跑到另一台机器上。
- 命令行也可以指定：`POST /api/generate {"kind":"music", "prompt":"…", "target":"149"}`。
- 两台机器的 profile 列表与显存估算**可能不同**（服务端配置本来就不同），界面按当前目标实时拉取。

## 按需加载（router）与控制台接口

控制台把服务端路由器当作“又一个状态源”来读，`/api/status` 里每个服务多出一个 `router` 对象：

```jsonc
"music": {
  "state": "online", "latency_ms": 67.5,
  "router": {
    "available": true,
    "model_id": "MiniMax-Music3",
    "state": "loaded",              // unloaded | loading | loaded | error
    "loaded": true,
    "profile": "auto_offload",       // 当前显存里用的是哪套配置
    "default_profile": "bf16_single",
    "profiles": { "auto_offload": {…}, "bf16_single": {…}, "sgl_omni": {…} },
    "profile_options": [ {"value": "auto_offload", "label": "auto_offload · 约 12 GB · 默认", …} ],
    "gpus": [ … ], "gpu_free_mib": 2600, "gpu_used_mib": 29000,
    "idle_timeout_s": 900, "idle_for_s": 59.3, "uptime_s": 1203.5,
    "backend_port": 30130, "last_error": null
  }
}
```

页面顶部每个服务卡片第二行就是这句话：`已加载 · auto_offload · 1 卡（GPU 2）· 空闲 2.6 GB`
或 `未加载（按需唤醒，不占显存）· 已空闲 408s · 闲置 900s 自动卸载`。

### 控制台自己暴露的接口

| 方法 | 路径 | 作用 |
|------|------|------|
| GET | `/api/health` | 控制台自身健康 |
| GET | `/api/status` | 目标 + 隧道 + 三个服务 + 每个服务的 `router` 状态（2 s 缓存） |
| GET | `/api/targets` | 所有目标及各自的本地端口、当前目标 |
| POST | `/api/target` | 切换目标，body `{"id":"149"}` |
| GET | `/api/config` | 当前目标视角的服务配置（含 `targets`、`target.id`） |
| PUT | `/api/services/{kind}` | 改单个服务的 base_url / 路径 / 模板 / 超时 |
| GET | `/api/services/{kind}/profiles` | 代理路由器 `GET /api/profiles`（动态 profile 列表） |
| GET | `/api/services/{kind}/router` | 代理路由器 `GET /api/status`（实时，不走缓存） |
| POST | `/api/services/{kind}/load` | 代理路由器 `POST /api/load`，body `{"profile":"…"}`（会占显存） |
| POST | `/api/services/{kind}/unload` | 代理路由器 `POST /api/unload`（立即交还显存） |
| POST | `/api/generate` | 提交任务，body 支持 `kind/prompt/duration/…/load_profile/target` |
| GET | `/api/tasks`、`/api/tasks/{id}`、`/api/tasks/{id}/file` | 任务列表 / 单任务 / 产物（支持 Range） |
| POST | `/api/tunnel/ensure` | 立即确保当前（或 `?target=`）目标的转发 |
| GET | `/` | 控制台页面 |

## 启动与停止

```powershell
# 默认：后台起 uvicorn，起/复用隧道守护进程，检查隧道，打开浏览器
powershell -ExecutionPolicy Bypass -File .\start_console.ps1

# 只想前台调试（Ctrl+C 结束）
powershell -ExecutionPolicy Bypass -File .\start_console.ps1 -Foreground

# 不自动开浏览器
powershell -ExecutionPolicy Bypass -File .\start_console.ps1 -NoBrowser
```

打开 `http://127.0.0.1:8765/`。停止后台控制台：

```powershell
$pid = Get-Content .\logs\console.pid
Stop-Process -Id $pid
```

## 隧道：如何工作与如何验证

```powershell
# 查看守护进程持有的隧道状态（targets 里是 148 / 149 两条）
curl http://127.0.0.1:13099/status

# 手动触发一次建立/重连（两个目标一起 ensure）
curl -X POST http://127.0.0.1:13099/ensure

# 不依赖守护进程，单次确保并打印 JSON
.\.venv\Scripts\python.exe tunnel_daemon.py --ensure-once --config config.json
.\.venv\Scripts\python.exe tunnel_daemon.py --ensure-once --target 149 --config config.json
```

成功时 `forwards` 里三个 `up` 均为 `true`：

```
127.0.0.1:13010 -> 10.19.138.148:30010     13020 -> :30020     13030 -> :30030
127.0.0.1:13110 -> 10.19.138.149:30010     13120 -> :30020     13130 -> :30030
```

页面顶部“SSH 隧道”状态灯与 `/api/status` 的 `tunnel.forwards` 同步。`process_running=false`
但 `up=true` 是正常的：SSH 可能由守护进程或 `--ensure-once` 启动，当前进程不是它的父进程。

## 自检

控制台启动后：

```powershell
.\.venv\Scripts\python.exe verify_console.py
# 只看状态、不提交任务
.\.venv\Scripts\python.exe verify_console.py --skip-generate
# 只验证某个服务 / 指定加载配置 / 指定目标 / 指定等待上限
.\.venv\Scripts\python.exe verify_console.py --kind music --profile auto_offload --target 148 --timeout 900
```

五步流程：

1. `/api/health`；
2. `/api/targets` —— 两个目标及各自的本地转发端口；
3. `/api/status` —— 隧道三条转发的 `up`、三个服务的状态、每个服务的 `router`（已加载 / profile /
   空闲秒数 / GPU）；
4. `/api/services/{kind}/profiles` —— 动态 profile 列表与显存估算；
5. 对**在线**服务提交最小生成任务 → 拿到 `task_id` → 轮询到 `succeeded/failed` → 下载前 1 KB 产物。

离线服务记 SKIP、绝不记 PASS；任务失败时打印远端返回的真实错误片段；等待超时则如实报告
“任务在 N 秒内未结束”而不是伪造成功。退出码 0 = 全部检查通过。

## 常见问题

**模型还没加载 / 正在加载**
现象：服务卡片写着“未加载（按需唤醒）”，提交后任务停在“生成中（按需加载 …）”，需要等几十秒到
几分钟。这是正常行为：路由器正在把模型装进显存。想省掉等待，可以在界面上点“预加载（占显存）”，
或者用 `POST /api/services/{kind}/load {"profile":"…"}`。用完后点“卸载”立即交还显存。

**服务端路由器报 `model load failed: … 'sglang'`**
现象：视频/图像第一次提交就返回 `{"error":{"message":"model load failed: [Errno 2] No such file or
directory: 'sglang'","type":"router_load_error"}}`。这是**服务端**环境问题（SGLang 没装好，
后端进程起不来），不是控制台的问题；控制台会把这个错误原文显示在任务卡片里。等 remote 修好后
再提交即可。

**音乐返回 HTTP 422 `Field required: input`**
说明服务端换了接口契约。当前音乐后端是 `/v1/audio/speech`，字段为 `input`（歌词，必填）、
`instructions`（风格）、`audio_duration`（秒）。在“高级设置”里改 `payload_template` 即可，不用改代码。

**VPN 掉线（aTrust）**
现象：状态灯变红，`/api/status` 的隧道 `last_error` 出现 `Connection timed out` / `No route to host`；
提交任务报“SSH 隧道无法建立”。处理：重连 aTrust，点击右上角“重连”或等待看门狗（15 s）/
warm loop（20 s）。SSH 本身已配置 `ServerAliveInterval=20` 与 `ExitOnForwardFailure`。

**隧道端口开着但服务不可用**
现象：隧道灯绿，三个服务灯红/橙，提示“隧道端口已监听但远程服务无响应”，提交报
`WinError 10054 / 10061`。原因：远程 30010/30020/30030 没有进程监听，或服务仍在加载权重。
这无法由本机修复；等另一个 agent 把服务起来，或检查远程 `ss -ltnp | grep 300`。

**端点路径不匹配**
现象：服务灯绿（HTTP 有响应），任务返回 `HTTP 404` / “所有候选生成端点均不可用”。
处理：打开“高级设置”，按服务实际路由修改 `generate_paths`，必要时同步改 `payload_template`
与 `response_type`。日志 `logs/console.out.log` 会记录尝试过的路径与状态码。

**显存不足导致服务未就绪**
现象：远程进程存在但 `/health` 返回 5xx，或请求长时间无响应/被重置。查远程：
`nvidia-smi`、`systemctl status`、服务日志。本控制台只做客户端，不会也不能替你启动模型。

**端口冲突**
`8765`、`13099`、`13010/13020/13030`、`13110/13120/13130` 被占用时：改 `config.json` 的
`server.port` / `ssh.daemon_status_port` / 各服务 `local_port` 或目标的 `local_port_offset`，
然后重启守护进程与控制台。`tunnel_daemon.py` 以状态端口做单实例保护，第二个实例会直接退出。

**首次 pip install 网络中断**
`start_console.ps1` 使用 `--timeout 60 --retries 5`；若仍失败可手动重跑
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。

## 仓库与推送

源码在 GitHub：<https://github.com/tzhazuma/minimax-console>（public）。

推送脚本在 `C:\Users\tzh03\Downloads\cs240proj\remote\push_to_github.sh`，它把 Windows 上的
`minimax_console/` 通过 tar 镜像到 WSL 的 `~/tzhazuma/minimax-console`，再 `git add/commit`，
最后走 SSH 推送：

```bash
# 在 WSL 里执行
bash /mnt/c/Users/tzh03/Downloads/cs240proj/remote/push_to_github.sh
```

注意：`gh` 在 `/home/linuxbrew/.linuxbrew/bin/gh`（不在默认 PATH），且 **API 调用必须带代理**，
否则报 `Get "https://api.github.com/": EOF`：

```bash
export HTTPS_PROXY=http://127.0.0.1:7897 HTTP_PROXY=http://127.0.0.1:7897
export PATH=/home/linuxbrew/.linuxbrew/bin:$PATH
```

仓库里**不含**任何密钥：私钥、`.lab_ssh_pwd`、API key 都不在 `minimax_console/` 下，
`.gitignore` 排除 `.venv/`、`__pycache__/`、`logs/`、`output/`，`config.json` 里只有主机名、
端口和路径模板（`api_key` 字段为空）。

## 当前验证状态

已验证：

- 控制台启动、静态页面（目标切换 / profile 下拉 / 按需加载状态行 / 歌词输入）渲染正常；
- `/api/health`、`/api/status`、`/api/targets`、`/api/config`；
- 隧道：148 的 `13010/13020/13030` 与 149 的 `13110/13120/13130` 六条转发全部 `up`；
- `POST /api/target` 在 148 / 149 之间切换，`/api/status` 随之切换服务地址；
- 三个服务的路由器 `/api/status`、`/api/profiles` 可读，profile 列表按服务、按主机分别拉取；
- **音乐端到端**：`verify_console.py --kind music` 提交任务 → 路由器按需加载 →
  任务 `succeeded` → 下载到 1,763,372 字节的 `audio/wav`（HTTP 206 Range 校验通过）；
- 任务失败路径：远端 4xx/5xx 的真实响应片段（例如 `HTTP 422 Field required: input`、
  `HTTP 502 RemoteDisconnected`、`router_load_error … 'sglang'`）会原样显示在任务卡片里。

未完成 / 受限于服务端：

- **视频、图像**：后端 `sglang` 未安装（`model load failed: [Errno 2] … 'sglang'`），
  两个模型都无法真正加载，因此这两条生成链路无法端到端验证。控制台本身对它们的
  状态、profile 列表、错误透传都已验证通过。
- 音乐链路在服务端重载 profile 期间会中断（`502 RemoteDisconnected`）——这是路由器正在
  卸载/重启后端，不是控制台的问题；重试即可。
