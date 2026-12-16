# phone-bridge

浏览器 ↔ 本地 AI coding agent 的桥接。一个 Python 标准库单文件脚本，把聊天页面接到本机运行的 ACP (Agent Client Protocol) agent，支持 **Devin CLI**(`devin acp`) 和 **Junie CLI**(`junie --acp=true --model=junie-lite`)。

```
浏览器 ──HTTP/SSE──> phone-bridge.py ──stdio JSON-RPC──> Devin / Junie ACP agent
```

可从浏览器向本机 Devin 或 Junie agent 发送任务、查看流式回复并恢复 ACP 会话。

## 功能

- 📱 手机浏览器聊天界面（流式输出 agent 回复）
- 📂 历史会话列表：查看并恢复所选 ACP agent 提供的会话，加载时显示 agent 回放的用户/助手消息
- 🆕 一键新会话，`--cwd` 指定工作目录
- 🔒 会话锁感知：被 IDE 占用的会话标记 🔒，不会误抢
- 🛡️ 默认只监听本机回环地址；需要局域网访问时必须启用 token 认证
- ♻️ agent 进程看门狗：子进程崩溃自动重启并尝试恢复会话

## 快速开始

```bash
# Devin：依赖 Python 3.8+、Devin CLI 及已登录的凭证
python3 phone-bridge.py --cwd ~/your-project

# Junie：依赖 Python 3.8+、Junie CLI，并先在终端完成 Junie CLI 登录
python3 phone-bridge.py --agent junie --cwd ~/your-project
```

本机浏览器打开 `http://127.0.0.1:8790`。默认仅允许本机访问，无需令牌。
如确需从同一 Wi-Fi 的其他设备访问，显式监听所有网卡并设置令牌：

```bash
python3 phone-bridge.py --host 0.0.0.0 --cwd ~/your-project --token your-secret
```

然后在手机浏览器打开 `http://<mac-ip>:8790/?k=your-secret`。不要在网络监听时省略令牌。

参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--port` | 8790 | 监听端口 |
| `--host` | `127.0.0.1` | 监听地址；非回环地址必须同时设置 `--token` |
| `--cwd` | 当前目录 | agent 会话工作目录 |
| `--agent` | `devin` | ACP agent：`devin` 或 `junie` |
| `--devin` | `~/.local/bin/devin` | Devin CLI 路径 |
| `--junie` | `~/.local/bin/junie` | Junie CLI 路径 |
| `--junie-model` | `junie-lite` | Junie CLI 模型预设 |
| `--token` | 无 | 可选访问令牌；非回环监听时必需，API 需 `X-Bridge-Token` 头 |
| `--cors-origin` | IntelliJ 本地页面 | 允许额外的网页源跨域调用 API，可重复指定完整 origin |
| `--allow-null-origin` | 关闭 | 显式允许 `Origin: null`；必须同时设置令牌且只允许回环监听 |

从 IntelliJ 的 `http://localhost:63342` 页面访问时，默认已允许 `localhost` 和 `127.0.0.1` 的 `63342` 源。若页面使用其他来源，通过 `--cors-origin http://localhost:端口` 明确加入；不要使用通配符。API 使用 CORS 预检，流式聊天也会返回对应的跨域响应头。

从 `file://` 打开的页面会使用 `Origin: null`，而浏览器无法让服务区分具体是哪一个本地文件；沙盒网页也可能使用相同来源。因此默认拒绝该来源。若确需让本地文件页面连接，可仅在本机回环监听时显式启用，并设置强随机令牌：

```bash
python3 phone-bridge.py --cwd ~/your-project --allow-null-origin --token '<strong-random-token>'
```

然后在页面的“访问令牌”输入框填写同一个令牌。不要将此服务改为非回环监听；即使允许 `Origin: null`，所有 API 请求仍须通过令牌认证。使用完毕后建议停止桥接服务。

## 会话机制（重要）

- Devin 会话与 Devin IDE/CLI 共享；Junie 模式只使用 Junie CLI ACP 能列出/恢复的会话
- **同一 ACP 会话同一时间只能由一个进程驱动**；遇到锁定时先在原客户端释放会话
- Junie 模式不会接管 IntelliJ 中正在进行的 Junie 对话；通过 `session/list` 可见的会话取决于 Junie CLI ACP 实现和当前工作目录
- 列表里的 `title` 是显示名，`sessionId` 才是 API 需要的内部 ID

## 外网访问（可选）

同一 Wi-Fi 之外需要隧道。推荐 **Tailscale**（设备级加密组网）或 **cloudflared** 临时隧道：

```bash
cloudflared tunnel --url http://localhost:8790
# 得到 https://xxx.trycloudflare.com, 手机任意网络可开
# 务必加 --token, 隧道链接=持有即用
```

## 局限

- 历史消息显示依赖 ACP agent 在 `session/load` 时回放 `session/update`；若 agent 未实现回放，仍可继续发送消息，但页面无法显示旧消息
- agent→client 的权限请求自动批准；仅在你信任的工作目录使用
- Junie 需预先完成 CLI 登录；本桥接复用 Junie CLI 的认证配置，不读取 IDE 会话内容

## 文件

- `phone-bridge.py` — 全部代码，零第三方依赖
