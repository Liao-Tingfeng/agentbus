# agentbus

![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1%20(MIT%20%2B%20No%20Capture)-blue.svg)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)

**面向 AI Agent 的轻量任务总线与 MCP 协作黑板——一切服务于 Agent，人类只做只读观测者。**

[English](README.md) | [简体中文](README.zh-CN.md) | [架构设计](docs/ARCHITECTURE.md) | [多 Agent 治理模板](docs/GOVERNANCE_TEMPLATE.md)

---

## 为什么做 `agentbus`？

传统项目管理工具（Jira、Linear、Notion）是为人类点鼠标、拖卡片设计的。一旦多个编程 Agent 跨仓库并行协作，这类工具会立刻暴露三个结构性痛点：

- **上下文膨胀**：每次读看板会把几十到几百 KB 的历史记录和长文档灌进模型上下文。
- **靠提示词守纪律极不可靠**：在系统提示词里写「动工前检查前置依赖、完工前拉独立评审」，大概率有效，但总会在关键时刻漏执行。
- **打扰人类注意力**：大量过程噪音涌向人类，真正需要拍板的关键决策反而被淹没。

`agentbus` 把设计方向彻底反过来：**第一用户是 Agent（通过 6 个原子 MCP 工具写入），人类界面严格只读观测。** 所有流程规则焊死在代码与 SQLite 状态机里，不靠祈祷模型记得守规矩。

---

## 60 秒快速上手

> **安装提示**：PyPI 上的 `agentbus` 包名已被其他项目占用。请直接从 GitHub 源码安装或使用 `uvx --from git+...` 运行，**不要**执行 `pip install agentbus`。

### 1. 安装并初始化本地目录（`~/.agentbus`）

```bash
# 方式一：源码安装（Python 3.10+，核心运行依赖仅有 `mcp`）
git clone https://github.com/Liao-Tingfeng/agentbus.git
cd agentbus
pip install -e .

# 一键初始化本地 SQLite WAL 库、路由模板与演示数据
agentbus init --demo

# 方式二：免安装直接通过 uvx 运行
uvx --from git+https://github.com/Liao-Tingfeng/agentbus agentbus init --demo
```

`agentbus init` 会自动输出 **Claude Code**、**Cursor**、**Codex CLI** 与 **Antigravity** 即贴即用的 MCP 接入配置。

### 2. 接入你的 AI Agent（MCP）

```bash
# Claude Code 示例
claude mcp add agentbus -- agentbus serve-mcp
```

或在 `mcp.json`（Cursor / Antigravity / Claude Desktop）中加入：

```json
{
  "mcpServers": {
    "agentbus": {
      "command": "agentbus",
      "args": ["serve-mcp"]
    }
  }
}
```

### 3. 终端只读查看实时状态

```bash
agentbus status
# SQLite mode=ro 终端总览：本人待拍板、项目并发槽位、DAG 前置阻塞与 Agent 收件箱
```

无需 Docker、无需 Redis、无需启动任何 Web 服务，60 秒完成 **Project → Step → 代码硬护栏** 闭环（可选的浏览器与墨水屏只读投影统一放在 [`plugins/`](#可选插件plugins)）。

---

## 核心架构

```mermaid
flowchart LR
  subgraph Agents["AI Agent（写侧）"]
    A1["执行 Agent A"]
    A2["执行 Agent B"]
    A3["调度 / 审验方"]
  end

  subgraph Core["agentbus 内核（Python + SQLite WAL）"]
    MCP["6 个原子 MCP 工具<br/>（Facade + Command）"]
    Guards["写前护栏责任链<br/>域隔离 · 状态机 · DAG · 审验门禁 · 字宽"]
    DB[("SQLite WAL<br/>projects · steps · inbox<br/>events · trigger_events")]
    Bus["进程内 EventBus<br/>（事务后 Outbox 广播）"]
  end

  subgraph CoreRead["内核只读入口（SQLite mode=ro）"]
    CLI["终端只读视图<br/>agentbus status · snapshot"]
    Hook["会话注入 Hook<br/><30ms · 按目录域隔离"]
  end

  subgraph Plugins["可选投影与跨端插件（plugins/）"]
    UI["plugins/web-observer/<br/>127.0.0.1:8788 · SSE · 写方法 405"]
    EInk["plugins/eink-e1001/<br/>800x480 四灰桌面墨水屏"]
    SSH["plugins/ssh-bridge/ & t3-workflows/"]
  end

  A1 & A2 & A3 --> MCP --> Guards --> DB --> Bus
  Bus -.-> UI
  DB -. "mode=ro" .-> CLI & Hook & UI & EInk
```

### 6 个原子 MCP 工具

| 工具名 | 作用 | 代码层硬约束 |
|---|---|---|
| `board_read` | 读看板（默认紧凑态，省 80%+ 上下文；传 `step_id` 按需展开单步 `spec`） | 确定性实时派生项目状态，告别双写打架 |
| `board_upsert_project` | 新建或局部更新项目 | 新建必传显式 `scope`，绝不隐式落入 `work` |
| `board_upsert_step` | 新建或局部更新步骤（兼容 `id` / `step_id` 别名） | 强制校验 DAG、防抢跑、`review_tier`、原子 `inbox_id` 联动，回执附带 `project_open_summary` |
| `inbox_post` | 向其他 Agent 或 `'human'` 投递异步交接/拍板单 | 自动继承项目 `scope`、支持幂等键防重 |
| `inbox_resolve` | 将收件单标为 `acked` / `done` / `open` | `acked` 在 `board_read` 持续可见直至明确关闭 |
| `board_history` | 查询已完成步骤与不可变审计流水 | SQLite `events` + `archive/events.jsonl` 双落盘 |

---

## 核心硬约束（把纪律写进代码）

1. **三档任务优先级（`p0` / `p1` / `p2`）**：高优 `p0` 自动插队，跨 MCP、`agentbus status`、Hook 与所有外挂投影插件排序完全一致。
2. **轻量前置依赖 DAG（`depends_on`）**：
   - 自动拦截不存在的依赖、自依赖、已取消前置、跨 `scope` 隐私依赖以及多跳环路（迭代 DFS）；
   - 前置未全 `done` 时硬拒切入 `active`（仅显式 `force=True` 放行并留审计）；取消/删除被非终态下游引用的前置同样阻断；
   - 同时返回 `unmet_deps` 与带状态的 `unmet_dep_details`（如 `[{"id": "s_pre", "state": "blocked"}]`），一眼识别阻塞源头。
3. **分级审验硬门禁（`review_tier`：`l0` / `l1` / `l2`）**：
   - `l0`：纯单测直过；`l1`：快模型增量 Diff 复核；`l2`：冷启动高推理红队终审；
   - 允许任意角色向上升档；对 `l1`/`l2` 代码层硬拦截**绕过 `needs_review` 直跳 `done`**、**执行者自审自批（含缺省泛化 `actor="agent"` 与改 `owner` 逃逸）**及**自我降级**（仅显式 `force=True` 放行并审计留痕）。
4. **项目级并发槽位（`max_concurrency`：`1..8`）**：声明每个项目的允许并行数，读侧实时确定性计算 `active_count` 与 `available_slots`，支撑多 Agent 自主滚动补位而无需固定槽位分配。
5. **原子级 `inbox_id` 联动 + 写回附带全景**：`board_upsert_step` 传入 `inbox_id` 时，在同一 SQLite 事务内随 `active` 自动 `acked`、随 `done` 自动关单；每次写回附带紧凑 `project_open_summary`，多 Agent 协作无需额外轮次读板。
6. **物理只读投影边界与平滑兼容**：所有读侧表面（内核 `agentbus status`、`hooks/inject.py` 及外挂 `plugins/web-observer/`、`plugins/eink-e1001/`）均强制 `BoardStore(read_only=True)`（SQLite `mode=ro`）；底层 `projects.status` 采用标准英文枚举并透明兼容读取旧中文状态库。

---

## 我们刻意不做的功能

- **不做人类建卡/拖拽看板**：减少人为维护负担，消灭 Web 写攻击面。
- **不做无限层级的嵌套子任务树**：保持扁平 `Project → Step` + 显式 DAG 依赖，确保单次读写上下文极轻。
- **不造自定义工作流 DSL**：用清晰可读的 Python 护栏代码代替难调试的 YAML/DSL。
- **不在内核塞入 WebUI、前端打包链或外部消息中间件**：内核保持纯无头 Python + SQLite WAL，浏览器与墨水屏观测面均以独立插件挂接在 `plugins/`。

详见 [架构设计文档](docs/ARCHITECTURE.md)（含 **7 个采纳模式 vs. 12 个主动拒绝模式** 完整说明）。

---

## 可选插件（`plugins/`）

内核保持纯无头本机任务总线，以下投影与跨端插件按需选用：

- **`agentbus/hooks/inject.py`**（内置轻量 Hook）：`<30ms` 零依赖会话注入 Hook，将「此刻可执行队头」与「未来 `waiting_time`/里程碑」分栏展示，并严格隔离红队沙盒零输出。
- **[`plugins/web-observer/`](plugins/web-observer/README.md)**：可选物理只读浏览器观测台（`127.0.0.1:8788`，SQLite `mode=ro`，写方法 `405`，SSE 实时刷新，零构建链）。
- **[`plugins/eink-e1001/`](plugins/eink-e1001/README.md)**：Seeed reTerminal E1001 桌面四灰墨水屏渲染器、只读 BYOS 服务与 ESP32-S3 USB 串口固件。
- **[`plugins/ssh-bridge/`](plugins/ssh-bridge/README.md)**：跨机协作用的纯标准库 SSH stdio MCP 桥接器。
- **[`plugins/t3-workflows/`](plugins/t3-workflows/README.md)**：0-LLM 守门巡检、三道硬熔断闸门与 `l0`/`l1`/`l2` 分级审验路由模板。

---

## 开发与测试

```bash
pip install -e ".[dev]"
pytest
```

## 协议

**[MIT + No Capture License (MITNC-1.1)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.1`）—— 对普通开发者与企业保持标准 MIT 宽松授权（允许自由使用、修改、分发与商用），仅排除在基于公开作品训练通用/前沿模型的同时对公开研究施加不对称限制或实行不对称 VIP 封锁的 AI 实验室；独立第三方用户仍可依据第 2(d) 条在自选 AI 服务上进行会话级临时推理。
