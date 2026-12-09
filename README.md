# AI Roundtable · 多模型圆桌

一个 Python 文件，把几个大模型拉进同一个聊天室，轮流接话，你当主持人。

> A single-file, zero-dependency web app that puts several LLMs around one table and lets them take turns replying. You stay in the moderator's seat.

**项目主页 / 静态演示**：<https://5188dong-ux.github.io/ai-roundtable/>（只是展示页，真跑要在本机）

![桌面端](docs/screenshot-desktop.png)

![手机端](docs/screenshot-mobile.png)

## 为什么做这个

把 GPT、Claude、Gemini、DeepSeek、Qwen、Ollama、OpenRouter、Groq、NVIDIA NIM 这些模型放进**同一段对话记录**里互相接话，比一个个单独问更容易撞出东西。但现成的客户端要么只能一家、要么一堆安装步骤。

所以这里只有一个文件：`server.py`。它自带页面、接口和发言循环，用 Python 标准库就能跑，手机浏览器也能开。

## 特性

- **多席位轮流发言**：每席位一个 OpenAI 兼容端点，按顺序接话，也可以指定从谁开始、这一轮谁发言
- **每席独立音色**：接 `edge-tts` 后每个席位用不同微软神经语音朗读，语速音高可调；不想听就点「静音」，文字照收
- **你能随时插话**：以「我」进场，下一轮所有模型都看得到并会回应
- **外部 AI 也能占一个口**：别处不能联网的 AI（豆包、ChatGPT 等）你手工转述，同样记为一个发言口
- **会议不丢**：状态落盘，重启原样恢复；「新开会」会先把整场存档成 Markdown 再清空
- **对慢席位有耐心**：单席位超时自动跳过（默认 120 秒），状态栏显示「已等 N 秒」
- **免费层友好**：思考型模型空正文自动加倍 token；小配额席位可只带最近 N 字，避免 413
- **手机可用**：响应式布局，同一 Wi-Fi 直接访问；选择状态存服务端，手机和电脑一致
- **零第三方依赖**：只用 Python 标准库（语音功能可选）

## 快速开始

要求：Python 3.9 或更高。没有第三方依赖。

```bash
git clone https://github.com/5188dong-ux/ai-roundtable.git
cd ai-roundtable
```

**Windows**：双击 `run.cmd`
**macOS / Linux**：`./run.sh`

第一次运行会把 `providers.example.json` 复制成 `providers.json`，然后打开
`http://127.0.0.1:8788`。这时候一个席位都还没配，编辑 `providers.json` 加你自己的模型即可。

手动启动也行：

```bash
python server.py 8788     # 端口可省略，默认 8790
```

## 配一个席位

`providers.json` 里每个发言席位一条：

```json
{
  "id": "deepseek",
  "name": "DeepSeek",
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-chat",
  "key_env": "DEEPSEEK_API_KEY",
  "enabled": true
}
```

| 字段 | 说明 |
|---|---|
| `name` | 显示名，也是音色表里的键 |
| `base_url` | OpenAI 兼容端点，程序会请求 `<base_url>/chat/completions` |
| `model` | 模型 id |
| `key_env` | **环境变量名**，不是密钥本身。本机端点（`127.0.0.1` / `localhost` / `192.168.*` / `10.*`）可留空 |
| `enabled` | `false` 则该席位不出现（可留作备用） |
| `max_tokens` | 可选。思考型模型必须给够，不然只思考不出正文 |
| `timeout` | 可选，单席位超时秒数，默认 120 |
| `prompt_chars` | 可选。只带最近 N 字记录，给小配额免费层用（如 Groq 4000） |
| `note` | 可选，备注，程序不看 |

密钥放环境变量：

```bash
# macOS / Linux
export DEEPSEEK_API_KEY=sk-...
# Windows PowerShell
$env:DEEPSEEK_API_KEY = "sk-..."
```

也可以在最外层写 `"system_prompt": "..."` 覆盖默认人设。

## 语音朗读（可选）

```bash
pip install edge-tts
```

然后在 `voices.json` 里给每个席位配音色（键名和 `providers.json` 的 `name` 一致）：

```json
{
  "default": { "voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz" },
  "speakers": {
    "我":       { "voice": "zh-CN-YunjianNeural", "rate": "-20%", "pitch": "+0Hz" },
    "DeepSeek": { "voice": "zh-CN-YunyangNeural", "rate": "-20%", "pitch": "-8Hz" }
  }
}
```

改完不用重启，下一次朗读就生效。没装 `edge-tts` 也不影响文字开会。

## 怎么用

- 底部选一个发言口（默认「我」），写一句，**Ctrl+Enter** 或点「发言」发送。框里 **Enter 是换行**，可以写多行
- 点 **接一轮**：所有勾选的席位依次回应；**跑这么多轮** 可以连跑
- 顶栏「⋯」里是：话题、连跑轮数、新开会、自动朗读、静音、附件、从谁开始、谁发言
- **谁发言**：勾掉的不说话；**从谁开始**：这一轮由谁开场。多轮时会自动往后轮转
- **附件**：文本文件（`.md` `.txt` `.json` `.csv` `.srt` 等），单文件上限 4000 字、合计 12000 字，每个席位都能读到
- **新开会**：先把整场存成 `_archive/时间_轮数_条数.md`，再清空成新会议室
- **手机**：同一 Wi-Fi 下打开 `http://<本机内网IP>:<端口>`，页面上的「出场」那行会显示地址

## HTTP 接口

别的程序也能驱动这场会：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/state` | 整场状态（话题、消息、轮次、勾选） |
| GET | `/api/providers` | 席位列表（`active` / `skipped` 及跳过的原因） |
| GET | `/api/order?start_at=&only=&k=0` | 预览这一轮的发言顺序 |
| POST | `/api/start` | `{rounds, topic?, only?, start_at?}` 开始发言 |
| POST | `/api/stop` | 停止 |
| POST | `/api/newroom` | `{topic?}` 存档后开新会 |
| POST | `/api/select` | `{only, start_at}` 更新勾选（各设备共用） |
| POST | `/api/say` | `{text, name}` 以某个身份发言 |
| GET | `/api/say_get?k=&name=&text=&id=` | 给「只能打开网址、发不了 POST」的 AI 用，一条链接就发一句 |
| GET | `/api/brief?n=20` | 生成给外部 AI 看的简报（话题＋最近发言＋发言方法） |
| POST | `/api/upload` | `{name, text}` 挂附件 |
| GET | `/api/tts?i=<消息序号>` | 该条消息的朗读音频（mp3） |

`/api/brief` + `/api/say_get` 组合起来，任何能访问网址的 AI 都能自己进场发言。

## 局域网与安全

- 默认绑定 `0.0.0.0`，但**只放行本机与私有网段**（回环、`10/8`、`172.16/12`、`192.168/16`、`169.254/16`）
- 想从公网隧道（如 Tailscale Funnel、frp）进来：在程序同目录放一个 `_token.txt`，里面写口令，然后访问 `?k=口令`
- 仓库里没有任何密钥；`_state.json`、`_archive/`、`_tts/`、`_token.txt` 都在 `.gitignore` 里——公开分享前别把它们提交上去，里面有你的会议内容和账号线索

## 常见问题

**某席位返回空正文**（`finish=length`）
思考型模型把 token 烧在思考上。给它配 `max_tokens`（如 5000–8000）；程序检测到这种情况会自动加倍预算，最多到 12000，成功后不再重试。

**Groq 报 `HTTP 413 Request too large`**
免费层单次请求有 token 上限，会议变长就会超。给这个席位配 `"prompt_chars": 4000`，它只带最近 4000 字。

**`HTTP 429` / `rate-limited upstream`**
免费模型的额度用完了或被上游限流，换模型或等几分钟。程序不会傻等，会直接跳过并在会议里留一条说明。

**某个席位卡住不动**
状态栏会显示「已等 N 秒」，到 `timeout`（默认 120 秒）自动跳过继续下一位。

**点了朗读没声音**
浏览器不允许自动播放，先手动点某条的 ▶，之后自动朗读才会连续播。

**放在 WSL / Docker 里，手机连不上**
要把端口映射到宿主，并确认放行的是宿主网段。

## 目录结构

```
server.py              # 全部代码：页面 + 接口 + 发言循环 + 语音
providers.example.json # 席位配置模板
voices.example.json    # 音色配置模板
run.cmd / run.sh       # 一键启动
_state.json            # 会议状态（自动生成）
_archive/              # 新开会时留下的存档（自动生成）
_tts/                  # 语音缓存（自动生成）
```

## 许可

[MIT](LICENSE)
