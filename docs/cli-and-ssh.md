# 本机 AGY CLI 与 SSH 远程 AGY CLI 遥测接入指南

## 1. 本机 `agy-cli`（开箱即用）

桌宠现在会自动同时扫描以下本机数据目录（存在即生效，无需手动配置）：

- `~/.gemini/antigravity`（Antigravity Desktop）
- `~/.gemini/antigravity-cli`（Antigravity CLI）
- `~/.gemini/antigravity-ide`（Antigravity IDE）
- 以及可选环境变量 `AGY_EXTRA_APP_DATA_DIRS`（多个路径用系统分隔符分隔）

当你在本机运行 `agy` CLI 时：
- 桌宠会自动读取 `~/.gemini/antigravity-cli/sidecar_data/agy-pet/active_session.json`、`annotations/*.pbtxt` 与 `brain/*/transcript.jsonl`。
- 自动判定当前是否在运行（思考 / 执行工具 / 空闲），并在 HUD 显示 `AGY CLI 本地实时`。
- 若 Desktop 同时运行，桌宠会自动按「正在运行优先，其次最近活跃时间」在 Desktop 与 CLI 之间切换，并在 CLI 激活时自动继承 Desktop 的 5h/周配额信息。
- Token Meter 统计面板也会自动合并本地 CLI 的会话用量。

---

## 2. 远端 `ssh-agy-cli`（SSH 反向端口转发）

桌宠启动后会默认在**本机回环地址**启动一个轻量接收服务：

- 监听地址：`http://127.0.0.1:18926`（仅本机可达，不暴露局域网）
- 接收接口：`POST /api/v1/telemetry`
- 健康检查：`GET /health`
- 配置项位于 `config.json` 的 `agy` 节点：
  ```json
  "remote_bridge_enabled": true,
  "remote_bridge_port": 18926,
  "remote_bridge_token": ""
  ```

### 第一步：建立 SSH 反向转发

在你的 `~/.ssh/config` 中为目标服务器加上一行 `RemoteForward`：

```sshconfig
Host my-gpu-server
    HostName 10.0.0.2
    User ubuntu
    RemoteForward 18926 127.0.0.1:18926
```

或者临时命令行连接：

```bash
ssh -R 18926:127.0.0.1:18926 user@remote-host
```

### 第二步：在远端运行上报脚本（二选一，或同时使用）

#### 方式 A：零依赖后台守护脚本（推荐，实时更新 token/上下文/工具/速率）

将仓库里的 `tools/ssh_agy_bridge.mjs` 复制到远端机器后运行（纯 Node.js 内置模块，无需 `npm install`）：

```bash
node ~/ssh_agy_bridge.mjs
```

常用参数 / 环境变量：
- `--host gpu-01`（或 `AGY_PET_HOST_LABEL=gpu-01`）：自定义 HUD 标题前缀 `[gpu-01]`，默认取远端 hostname
- `--url http://127.0.0.1:18926/api/v1/telemetry`（或 `AGY_PET_BRIDGE_URL`）
- `--token <secret>`（或 `AGY_PET_BRIDGE_TOKEN`）：若本机 `config.json` 配置了 `remote_bridge_token`
- `--once`：采集并推送一次后退出（便于测试）

#### 方式 B：Hook 即时推送（如果远端也装了 `agy-pet` 插件）

在远端 shell profile 中设置：

```bash
export AGY_PET_BRIDGE_URL="http://127.0.0.1:18926/api/v1/telemetry"
# 如配置了 token：
# export AGY_PET_BRIDGE_TOKEN="your-secret"
```

每次 `SessionStart` / `PreInvocation` 时，`hooks/track_session.mjs` 会以非阻塞方式把当前会话推送到本机桌宠。
