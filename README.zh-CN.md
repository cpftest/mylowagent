# MyLowAgent

[English](README.md) | **简体中文**

一个跑在本地的 AI agent：**先规划、再执行、执行不了就自动拆小**，并在浏览器里实时显示整棵任务树的进度。

默认连接你现有的 Ollama：

- 地址：`http://192.168.3.39:11434`
- 模型：`bonsai-2:latest`

界面为纯本地 Web（`127.0.0.1:8770`），后端只用 Python 标准库，**无需安装任何第三方依赖**。

---

## 快速开始

```bash
cd /home/cpf/proj/mylowagent

# 直接启动（默认工作目录 = 当前目录，自动打开浏览器）
python3 -m mylowagent

# 指定 agent 的工作目录和端口
python3 -m mylowagent --workspace ~/proj/demo --port 8770

# 禁止执行 shell 命令（只允许读写文件）
python3 -m mylowagent --no-shell
```

打开 <http://127.0.0.1:8770>，在输入框描述任务，点击“开始执行”。

### 选择模型

页面顶部可以直接填写 **模型服务地址** 和 **模型**：

- 地址填入 Ollama 地址，例如 `http://192.168.3.39:11434`；省略协议时会自动补 `http://`。
- 模型下拉框会自动列出该地址上的全部模型（来自 `/api/tags`），点开即可选择。
- 想用列表外的模型时，选择“自定义 / 手动输入…”，然后直接输入模型名（例如 `qwen2.5-coder:7b`）。
- 修改地址后会自动刷新模型列表和右上角的连通状态；也可以点“刷新模型列表”手动重试。
- 地址和模型只对之后启动的任务生效，可同时运行的任务各自使用自己的模型。

> 选择会保存在浏览器本地，下次打开页面自动恢复。

### 局域网访问

默认只监听本机。要让同一局域网的其他设备访问：

```bash
# 先查看本机 IP（例如 192.168.3.12）
hostname -I

# 监听所有网卡，并设置访问口令（强烈建议）
python3 -m mylowagent --bind 0.0.0.0 --token '换成你自己的口令'
```

启动信息会打印可用的局域网地址。其他设备打开：

```
http://192.168.3.12:8770/?token=换成你自己的口令
```

口令校验通过后会写入 HttpOnly Cookie 并重定向到不带口令的地址，后续页面和 SSE 都自动携带。

- 不想开监听时，更安全的替代方案是 SSH 隧道：
  ```bash
  ssh -L 8770:127.0.0.1:8770 用户名@192.168.3.12
  # 然后在本机打开 http://127.0.0.1:8770
  ```
- 如果启用了防火墙，只需放行可信网段：
  ```bash
  sudo ufw allow from 192.168.3.0/24 to any port 8770 proto tcp
  ```
- **注意**：口令通过明文 HTTP 传输，只适合可信局域网；不要在公网或不可信 Wi-Fi 下这样用，优先 SSH 隧道。即使有口令，也请把 `--workspace` 指向专门的目录，不要指向家目录或重要项目。

也可以安装成命令：

```bash
pip install -e .
mylowagent --workspace ~/proj/demo
```

---

## 它是怎么工作的

```
用户目标
   │
   ├─ 1. 规划：调用模型把目标拆成 3~6 个可执行步骤
   │      每个步骤都要求“一个能力有限的模型在 N 次工具调用内完成”
   │      规划器会把仍然偏大的步骤标记 complex=true
   │
   ├─ 2. 预拆分：执行到 complex 步骤前，自动再拆成 2~4 个更小的子步骤
   │
   ├─ 3. 执行叶子步骤：ReAct 循环（观察 → 操作 → 验证）
   │      工具：list_dir / read_file / write_file / run_command / finish
   │      自报成功后，再进行一次独立复核：把「完成标准 + 工具真实输出」交给模型判断
   │      复核不通过 → 按失败处理，继续拆分
   │
   ├─ 4. 失败自动拆分：如果叶子步骤没完成，
   │      把失败原因交给模型 → 继续拆成子步骤 → 依次执行
   │      递归深度上限可配置（默认 3 层），节点总数默认上限 60
   │
   └─ 5. 汇总：全部叶子完成后标记目标完成；否则给出失败原因
```

关键点：

- **步骤足够小**：规划提示词明确限制每一步的动作规模，并要求可验证的完成标准（`done_when`）。
- **失败即拆分**：模型调用 `finish(success=false, summary=原因)`、超过动作上限，或独立复核不通过，都会触发拆分重试，而不是直接放弃。
- **不轻信自报成功**：每个使用过工具的叶子步骤，在标记完成前都会用一次轻量复核调用核对「完成标准」和「工具真实输出」；复核结果无法解析时沿用自报结果，避免卡死。
- **进度可见**：规划、拆分、模型调用、每次工具调用、独立复核、命令输出、token 用量都会实时推送到浏览器。
- **停止**：点击“停止”会中断正在生成的 Ollama 请求（关闭 HTTP 流），并把未完成节点标记为取消。

---

## 配置

所有配置都可以用环境变量或命令行参数覆盖。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MYLOWAGENT_OLLAMA_HOST` | `http://192.168.3.39:11434` | Ollama 地址 |
| `MYLOWAGENT_MODEL` | `bonsai-2:latest` | 模型名 |
| `MYLOWAGENT_WORKSPACE` | 当前目录 | agent 的工作目录 |
| `MYLOWAGENT_MAX_DEPTH` | `3` | 最大递归拆分深度 |
| `MYLOWAGENT_MAX_STEPS` | `6` | 根任务规划的最大步骤数 |
| `MYLOWAGENT_MAX_SPLIT_STEPS` | `4` | 每次拆分产生的子步骤上限 |
| `MYLOWAGENT_MAX_ACTIONS` | `8` | 单个叶子步骤的最大工具调用次数 |
| `MYLOWAGENT_MAX_NODES` | `60` | 任务树节点总数上限 |
| `MYLOWAGENT_VERIFY` | `true` | 成功前是否做独立复核 |
| `MYLOWAGENT_NUM_PREDICT_VERIFY` | `200` | 复核调用的最大输出 token |
| `MYLOWAGENT_ALLOW_SHELL` | `true` | 是否允许执行命令 |
| `MYLOWAGENT_COMMAND_TIMEOUT` | `60` | 单条命令超时（秒） |
| `MYLOWAGENT_THINK` | `false` | 是否开启模型 thinking |
| `MYLOWAGENT_NUM_CTX` | `16384` | 上下文长度 |
| `MYLOWAGENT_PORT` | `8770` | Web 端口 |
| `MYLOWAGENT_BIND` | `127.0.0.1` | 监听地址，局域网访问用 `0.0.0.0` |
| `MYLOWAGENT_TOKEN` | 空 | 访问口令；为空不校验 |
| `MYLOWAGENT_STATE_DIR` | `~/.local/state/mylowagent` | 运行记录目录 |

> `bonsai-2:latest` 是 thinking 模型。实测关闭 thinking 后速度约 3~4 tok/s，开启会明显更慢，因此默认关闭。

### 参数建议

- 任务总是“差一点就完成” → 调大 `--max-actions` 或让规划步骤更细（减小 `--max-depth` 不会让步骤更细，只会减少拆分层数）。
- 任务拆分过碎、调用次数太多 → 减小 `--max-depth`，或增大 `--max-actions`。
- 觉得复核太慢 → 启动时加 `--no-verify`，代价是可能把自报成功当真。
- 模型 404 → 先执行 `ollama pull bonsai-2:latest`。

---

## 安全边界

- 文件工具的路径被限制在 `workspace` 内，符号链接逃逸会被拒绝。
- `run_command` 在工作目录中执行，默认 60 秒超时；带黑名单（`rm -rf /`、`mkfs`、`dd` 写块设备、关机、`sudo`、`curl | sh`、`git push`、`ssh` 等）和交互式命令拦截。
- Web 服务默认只监听 `127.0.0.1`。**不要**把它直接暴露到公网或不可信局域网：agent 能在工作目录内读写文件并执行命令。
- 局域网访问请使用 `--bind 0.0.0.0 --token <口令>`，或改用 SSH 隧道；口令只经过明文 HTTP，不可信网络下必须用隧道。
- 接口接受三种口令形式：URL 查询参数 `?token=`（仅首次打开页面）、`X-Auth-Token` 请求头、`Authorization: Bearer`；页面通过后使用 HttpOnly Cookie。
- 建议在独立目录或容器里运行，重要数据先备份。

---

## 目录结构

```
mylowagent/
  config.py      配置
  llm.py         Ollama 客户端（流式 / JSON / tool calling / 中止）
  planner.py     规划与 JSON 解析
  executor.py    叶子任务的 ReAct 工具循环
  verifier.py    成功前的独立复核
  tools.py       文件与命令工具（含路径与命令安全策略）
  agent.py       递归规划/拆分/执行的编排器
  tasktree.py    任务树、运行状态、事件总线
  server.py      HTTP + SSE + 静态页面
  web/           前端（原生 HTML/CSS/JS，无构建步骤）
  __main__.py    命令行入口
```

运行结束后，完整任务树会保存到 `~/.local/state/mylowagent/runs/<run_id>.json`，便于复盘。

---

## HTTP 接口（可选）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/info` | 当前默认模型、工作目录和预算 |
| `GET` | `/api/health?host=&model=` | 指定服务的连通性与模型是否存在 |
| `GET` | `/api/models?host=` | 列出指定 Ollama 地址上的模型 |
| `POST` | `/api/runs` | `{"task": "...", "options": {...}}` 启动一次运行 |
| `GET` | `/api/runs/<id>` | 运行快照（任务树 + 统计） |
| `GET` | `/api/runs/<id>/events` | SSE 事件流，支持断线重放 |
| `POST` | `/api/runs/<id>/cancel` | 取消运行 |

`options` 支持：`max_depth`、`max_actions`、`allow_shell`、`model`、`ollama_host`。后两项不传时使用启动默认值。

事件类型：`run`（状态变化）、`node`（节点新增/更新）、`log`、`stats`、`token`（模型流式正文）、`done`。

---

## 已知限制

- 规划、执行、复核都由同一个 9B 模型完成，复杂任务仍可能失败；递归拆分是兜底，不是万能。
- 独立复核能显著减少“假成功”，但复核本身也可能误判；对关键任务建议在 `done_when`/任务描述里写清可执行验证，例如“运行 `pytest` 且退出码为 0”。
- 模型速度约 3~4 tok/s，长任务需要耐心；界面会持续显示当前阶段和耗时。
- 目前只支持顺序执行，暂不支持并行子任务。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试不访问 Ollama，覆盖规划 JSON 解析、递归拆分、复核集成、路径逃逸和危险命令拦截。
