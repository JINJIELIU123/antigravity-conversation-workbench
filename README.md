# Conversation Workbench（对话工作台）
> 和Gemini一起做科研做到腰酸背疼的时候顺手搞出来的小工具 专治猴子掰玉米——掰了棒丢一棒 希望对你有所帮助 喜欢就给我点个星星 🥳

> A native, zero-dependency Antigravity Desktop plugin for **tree-style conversation management**, **trunk-first interactive branch graphs**, **local SQLite FTS5 cross-session memory**, **auto-following the active chat**, and **one-click handoff**.

专为 **Google Antigravity 桌面 App** 打造的本地插件：无需 Node.js、无需任何第三方 API Key，纯 **Python 3.10+ + SQLite FTS5** 驱动，所有数据仅保存在本地。

---

## 界面预览（轨道树分支网图）

![对话工作台轨道树分支网图](./assets/preview-rail-graph.svg)

> 一眼看清长对话逻辑：**蓝色主干脊柱**、**已收口支线数字胶囊折叠（`◉ [2]`）**、**推翻转折（`⚡`）与已废弃封口（`✕`）**、**点击节点光环高亮完整联系**，以及**独立滚动 + 常驻详情检查器**。

---

## 核心特性

1. **树状对话管理（宏观多会话）**
   - 自定义多级文件夹（新建 / 子目录 / 重命名 / 删除，绝不误删对话）、按工作区 / 按标签分组；
   - 支持搜索、筛选（全部 / 置顶 / 星标 / 已归档）、重命名、置顶、标星、归档、本地备注；
   - 宽屏左侧全局页自动变为「左树右大纲」双栏视图。

2. **长对话双视图大纲（微观单对话）**
   - **队列视图**：按轮次 `#1, #2, #3…` 线性浏览，标出分支色标、状态徽章、工具调用次数与 token 健康度（绿/黄/红），支持一键定位到分支图。
   - **分支网图（主干优先 + 几何拓扑 + 泳道复用）**：
     - 锁定 `主干` 在第 0 列纵向推进，支线自然收口汇回主干（`merge_back`）或封口（`closed`），顺序支线自动复用泳道；
     - **转折点与已废弃识别（`pivot` / `abandoned`）**：检测到方案被推翻或否定时自动把旧分支标为 `已废弃`（虚线删除线 + 红色 `✕` 封口），并拉出 `⚡ 转折` 边指向新方案；
     - **保留几何弧线的胶囊折叠**：`>10` 轮默认折叠已收口支线为数字胶囊（如 `◉ [2]`），支持一键全局展开/折叠或点任意胶囊局部展开；
     - **点击高亮完整联系**：点击任意轮次 `#k`，自动加光环并高亮其祖先路径及直接相连的边，其余淡化；
     - **独立滚动 + 详情常驻 + 顶栏可折叠**：长对话图窗口和节点详情检查器各自独立滚动，并保持滚动位置不跳动；
     - **AI 梳理分支**：通过 `save_outline_graph` MCP 工具让助手按「主干 + 支线收口 + 转折废弃」语义重整分支结构。

3. **自动检测并跟随当前主对话**
   - 通过轻量 `PreInvocation` 钩子（仅每轮 `invocationNum == 0` 记录一次）与本地 3 秒检测，打开工作台默认就对应当前主窗口对话；手动选其他对话时自动暂停跟随，可一键切回。

4. **本地 SQLite 跨会话记忆 & 一键交接**
   - 支持 **FTS5 + 中文子串混合检索**，覆盖 `交接 / 决策 / 进度 / 踩坑 / 笔记` 5 类；
   - `SessionStart` 钩子在新对话开始时自动召回置顶与项目相关记忆；
   - 右上角 **「一键交接」** 自动汇总近期脉络与关联记忆生成交接摘要，直接开启一条全新轻量对话。

---

## 安装与使用

### 前置依赖
- **Google Antigravity** 桌面端
- **Python 3.10+**（内置 SQLite FTS5，无需额外 `pip install` 或 Node.js）

### 安装步骤
```bash
git clone https://github.com/JINJIELIU123/antigravity-conversation-workbench.git \
  ~/.gemini/config/plugins/conversation-workbench
```
确保启动脚本具备可执行权限：
```bash
chmod +x ~/.gemini/config/plugins/conversation-workbench/bin/workbench-server \
         ~/.gemini/config/plugins/conversation-workbench/bin/workbench-hook
```
重启或刷新 Antigravity 后即可在以下入口打开：
- **右侧辅助栏**：点击辅助栏 `+` 菜单 → **「对话工作台」**
- **左侧全局页**：点击左侧栏 **「对话工作台」**
- **对话内唤起**：直接发送「打开对话工作台」

---

## 隐私与数据存储

- 插件 **不联网、不上传任何对话内容、不依赖外部 API Key**。
- 所有本地文件夹、备注、分支图和跨会话记忆均保存在 `${PLUGIN_DATA}/workbench.db`（默认 `~/.gemini/antigravity/plugin_data/conversation-workbench/workbench.db`）。
- 仓库中的 `.gitignore` 已默认排除 `*.db`、`__pycache__/` 与系统临时文件。

## License

MIT License — 详见 [LICENSE](./LICENSE)。
