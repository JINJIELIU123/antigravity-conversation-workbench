---
name: conversation-workbench
description: 管理 Antigravity 对话工作台（树状文件夹归类、长对话大纲目录与健康度检查、本地 SQLite 跨会话记忆、以及一键交接换新对话）。当用户想整理历史对话、查看长对话脉络、检索/保存跨会话记忆、或觉得对话太长想交接开新对话时使用。
---

# 对话工作台（conversation-workbench）

本技能配合 `workbench` MCP 服务，提供**树状对话管理、长对话大纲、本地 SQLite 跨会话记忆、一键交接换新对话**四个核心能力。

## 可用工具与使用时机

1. **`open_workbench`**：打开可视化面板（右侧辅助栏或左侧全页入口）。
   - 用户说「打开对话工作台」「整理我的对话」「看看大纲面板」时调用。
   - 参数均为可选：`tab`（`tree` | `outline` | `memory`）、`conversation_id`。
2. **`get_conversation_outline`**：读取指定（默认当前/最近）对话的逐轮大纲、工具调用次数、上下文健康度以及当前话题分支图（`graph`）。
   - 如果健康度为 `warning`（偏长，≥12 轮或 ≥80k input tokens），适时提示用户可以使用 `/compact` 或准备交接。
   - 如果健康度为 `critical`（较重，≥25 轮或 ≥150k input tokens），主动建议调用 `create_handoff` 保存交接并开启新对话。
3. **`save_outline_graph`**：当用户希望**语义梳理/重构对话的分支结构**时：
   - 先调用 `get_conversation_outline` 读取全部轮次 `#1..#N`；
   - **主干优先原则**：始终指定 `br_1` 为主干（`is_trunk: true`），核心目标推进、阶段结论、汇总节点放在主干上；
   - **支线收口与转折原则**：局部深入探讨放入支线分支；一旦支线得出结果或话题切换，将支线标记为 `status: "merged"`（并通过主干节点的 `merged_from_turns` / `relation: "merge_back"` 汇回主干）或 `status: "closed"`；如果某条探索方案被推翻或废弃，标记为 `status: "abandoned"` 并用 `relation: "pivot"` 连接新方案，系统会自动复用泳道，避免网图横向无限变宽；
   - 为每轮提炼简短标签并标注状态（`exploring` / `decided` / `revisit` / `deferred` / `abandoned`），再调用 `save_outline_graph` 持久化保存。
4. **`save_memory`**：保存重要决策、进度、踩坑、笔记或交接摘要到本地 SQLite 记忆库。
   - `category` 可选：`handoff` | `decision` | `progress` | `pitfall` | `note`。
   - 置顶（`pinned: true`）或 `handoff` 类型的记忆会在新对话开始时由 `SessionStart` 钩子自动召回。
5. **`search_memory`**：使用 FTS5 + 中文子串混合检索历史记忆。
   - 在接手旧任务、排查类似问题或用户问「之前怎么定的」时先检索。
6. **`create_handoff`**：一键浓缩当前对话为置顶交接记忆，可选同时导出为 Markdown 文件（如用户 Obsidian 目录下的交接单），并返回可直接用于开启新对话的交接提示词。
7. **`organize_conversation`**：将对话归入指定多级文件夹（支持 `"研究项目/核心设计"` 自动创建路径），写入本地备注，并在可用时同步重命名、标签、置顶、星标、归档状态。

## 原则

- 跨会话记忆只存精炼结论、已改文件和未完成待办，不要倾倒大段原始输出。
- 涉及重要研究进度或实验结论时，可询问用户是否同时通过 `export_markdown_path` 归档到其 Obsidian 笔记库。
