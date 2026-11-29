# 06 · 全套交互界面与设计系统重构规格书（UI/UX Overhaul）

> **文档角色**：全套件 4 大交互界面的统一视觉设计系统、信息架构、微交互状态机与前后端接口契约（可直接指导编码与 Playwright 视觉验收）
> **审美基调**：**Broadcast Editorial × Tactile Studio**（影视调色剪辑台的深暖炭黑触觉精密感 × 精装出版校样的克制排版呼吸感）
> **硬工程约束**：
> 1. **零外部 CDN / 零前端构建链**：纯原生 HTML5 + 现代 CSS Variables + 模块化 Vanilla ES2022 JS，无 npm/Vite/Tailwind/Google Fonts 外链；打开即秒载、断网 100% 可用、`cutpoint_lab` 保持零第三方前端依赖。
> 2. **单一视觉真相源**：4 个界面共享同一份 `src/cutpoint_lab/studio/static/studio-tokens.css`（Studio 直接静态伺服；3 个离线/确认单文件 HTML 页面由 Python 渲染器直接读取并内联该文件，杜绝多处硬编码漂移）。
> 3. **契约严格对齐**：全面对齐 `01-contracts-and-platform.md`（`handoff.json` / `polish_manifest.json`）、`02-skill-talkcut.md`（双模 ASR / 多遍重读 / 语义反审 / 声学与 QA）、`04-polish-orchestrator-camera-qa-nle.md`（Gate 3 离线看板 / `camera_plan.json`）、`05-skill-video-broll.md`（Contact Sheet / `broll_plan.json`）。

---

## 目录

1. [统一视觉设计系统（`studio-tokens.css` 完整规格）](#1-统一视觉设计系统studio-tokenscss-完整规格)
2. [界面 1：Paper Edit Studio 全面重塑（高精剪辑工作台）](#2-界面-1paper-edit-studio-全面重塑高精剪辑工作台)
3. [界面 2：TalkCut 轻量审核确认页（`pe review --serve --open`）](#3-界面-2talkcut-轻量审核确认页pe-review---serve---open)
4. [界面 3：零服务离线 HTML 批次验收看板（`video-polish` Gate 3 `index.html`）](#4-界面-3零服务离线-html-批次验收看板video-polish-gate-3-indexhtml)
5. [界面 4：空镜 Contact Sheet 静帧选片确认页（`video-broll` `broll_contact_sheet.html`）](#5-界面-4空镜-contact-sheet-静帧选片确认页video-broll-broll_contact_sheethtml)
6. [跨页面共享架构、前端重构文件树与验收清单](#6-跨页面共享架构前端重构文件树与验收清单)

---

## 1. 统一视觉设计系统（`studio-tokens.css` 完整规格）

### 1.1 美学宣言与反模式红线

- **视觉隐喻**：「暗胡桃木与阳极氧化深炭黑剪辑台，在暖钨丝琥珀光下审阅精装校样。」
- **坚决杜绝的反模式（Anti-Slop Guardrails）**：
  - 禁止冷蓝紫 AI 渐变（`#3b6cf0`、`#6366f1`、`#8b5cf6` 紫蓝渐变背景或发光按钮）。
  - 禁止高饱和刺眼荧光绿导出按钮（旧版 `#2ea36c` 与 `#3b6cf0` 同框撞色）。
  - 禁止系统彩色 Emoji 充当 UI 图标（全面替换为统一 `1.5px` 线性内联 SVG 图标集）。
  - 禁止在文字流里滥用全封闭圆角卡片和粗网格线造成“后台管理表格感”。
  - 禁止使用 `Inter` / `Roboto` / `Arial` 或任何外链字体；全部使用本机高质量衬线 + 中文无衬线 + 等宽时间码字体栈。

### 1.2 双主题精确 CSS Variables（`src/cutpoint_lab/studio/static/studio-tokens.css`）

> 下面为可直接落盘的完整 Token 规格。默认主题为 `data-theme="dark"`（影视剪辑台）；一键切换至 `data-theme="light"`（精装暖纸出版校样），持久化于 `localStorage["talkcut.theme"]`。所有主色与正文组合均满足 WCAG 2.1 AA（正文对比度 ≥ 7:1，次级文字 ≥ 4.6:1）。

```css
/* ==========================================================================
   TalkCut / Paper Edit Studio — Unified Design System Tokens (v2.0)
   Aesthetic: Broadcast Editorial × Tactile Studio (Zero-CDN / Zero-Build)
   ========================================================================== */

:root,
[data-theme="dark"] {
  color-scheme: dark;

  /* --- 表面物理层级（由深至浅，微暖炭黑基底） --- */
  --surface-0: #0e0d0c;        /* 最深底板 / 播放器暗房衬底 */
  --surface-1: #151412;        /* 主画布 / 纸面精剪流基底 */
  --surface-2: #1c1a18;        /* 侧栏 / 顶栏 / 监看台面板 */
  --surface-3: #24221f;        /* 卡片 / 浮条 / 次级按钮 */
  --surface-4: #2e2b27;        /* Hover 抬升 / 聚焦输入框 */
  --surface-glass: rgba(24, 22, 20, 0.86); /* 吸底浮岛玻璃基底 */

  /* --- 细缝边框与物理高光 --- */
  --border-subtle: rgba(245, 238, 228, 0.07);
  --border-default: rgba(245, 238, 228, 0.12);
  --border-strong: rgba(245, 238, 228, 0.22);
  --inner-sheen: inset 0 1px 0 rgba(255, 248, 235, 0.05);

  /* --- 墨色阶梯（暖象牙白，消除冷白刺眼感） --- */
  --ink-1: #f2ece3;            /* 主正文 / 标题（对比度 ~15.4:1） */
  --ink-2: #c4bbb0;            /* 次正文 / 折叠描述（对比度 ~9.2:1） */
  --ink-3: #8c847a;            /* 时间码 / 辅助标注（对比度 ~5.0:1） */
  --ink-4: #5c564f;            /* 禁用 / 已删极弱化文字 */
  --ink-on-accent: #18130b;    /* 琥珀金主按钮上的深炭黑字 */

  /* --- 主强调色：剪辑台暖琥珀金（Studio Amber） --- */
  --accent: #e5a84b;
  --accent-hover: #f0b962;
  --accent-active: #cc9035;
  --accent-soft: rgba(229, 168, 75, 0.14);
  --accent-soft-strong: rgba(229, 168, 75, 0.24);
  --accent-border: rgba(229, 168, 75, 0.42);

  /* --- 语义状态色（克制高辨识，广电调色标准） --- */
  --ok: #3fb68b;               /* 翠玉绿：保留 / 通过 / 响度达标 */
  --ok-soft: rgba(63, 182, 139, 0.14);
  --ok-border: rgba(63, 182, 139, 0.38);

  --danger: #e05a4f;           /* 朱砂红：删除 / 吃字预警 / QC 失败 */
  --danger-soft: rgba(224, 90, 79, 0.14);
  --danger-border: rgba(224, 90, 79, 0.40);

  --warn: #e89238;             /* 灼橙琥珀：语义反审建议捞回 / 裁切预警 */
  --warn-soft: rgba(232, 146, 56, 0.15);
  --warn-border: rgba(232, 146, 56, 0.44);

  --info: #5ca8c8;             /* 青石蓝：本地库 / Playwright 实证 / 链接 */
  --info-soft: rgba(92, 168, 200, 0.14);
  --info-border: rgba(92, 168, 200, 0.38);

  --retake: #948da3;           /* 暮石板紫灰：多遍重读淘汰的早期废遍 */
  --retake-soft: rgba(148, 141, 163, 0.13);
  --retake-border: rgba(148, 141, 163, 0.32);

  /* --- 说话人色标（6 色电影色轨，低饱和高区分） --- */
  --spk-0: #e5a84b;            /* 琥珀金 */
  --spk-1: #5ca8c8;            /* 雾海青 */
  --spk-2: #7bb67d;            /* 苔藓绿 */
  --spk-3: #d47a84;            /* 陶土玫 */
  --spk-4: #a68fd1;            /* 雾紫藤 */
  --spk-5: #df8e56;            /* 浅铜橙 */

  /* --- 波形与时间轴专用色 --- */
  --wave-bar: #544e47;
  --wave-bar-active: #b89867;
  --wave-kept-fill: rgba(229, 168, 75, 0.13);
  --wave-cut-fill: rgba(224, 90, 79, 0.24);
  --wave-playhead: #f2ece3;
  --wave-seam: #e5a84b;
  --wave-fade-ramp: rgba(63, 182, 139, 0.45);

  /* --- 阴影与浮层深度 --- */
  --shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.32);
  --shadow-md: 0 8px 28px rgba(0, 0, 0, 0.48);
  --shadow-lg: 0 18px 56px rgba(0, 0, 0, 0.65);
  --backdrop-scrim: rgba(10, 9, 8, 0.72);

  /* --- 排版系统（零外链，本机高质量字栈） --- */
  --font-display: "New York", "Songti SC", "STSong", "Source Han Serif SC", "Noto Serif CJK SC", Georgia, serif;
  --font-sans: "PingFang SC", "Hiragino Sans GB", "HarmonyOS Sans SC", "Source Han Sans SC", -apple-system, BlinkMacSystemFont, "Microsoft YaHei", sans-serif;
  --font-mono: "JetBrains Mono", "SF Mono", "Menlo", "Cascadia Mono", ui-monospace, monospace;

  /* --- 字号阶梯 --- */
  --text-xs: 11px;             /* 徽章 / 快捷键键帽 / 极小指标 */
  --text-sm: 12.5px;           /* 侧栏条目 / 时间码 / 元信息 */
  --text-base: 14px;           /* 通用控件与面板文案 */
  --text-editorial: 15.5px;    /* 纸面精剪流正文（黄金审读字号） */
  --text-lg: 17px;             /* 面板/章节标题 */
  --text-xl: 21px;             /* 页面/校样标题 */
  --text-2xl: 26px;            /* 空态与仪表盘主指标 */

  --leading-tight: 1.25;
  --leading-ui: 1.5;
  --leading-editorial: 1.88;   /* 纸面审读宽松行距，防眼疲劳 */

  /* --- 间距尺（4px 基准） --- */
  --sp-1: 4px;
  --sp-2: 8px;
  --sp-3: 12px;
  --sp-4: 16px;
  --sp-5: 20px;
  --sp-6: 24px;
  --sp-8: 32px;
  --sp-10: 40px;

  /* --- 圆角阶梯（偏硬朗精密，拒绝过度圆胖） --- */
  --r-xs: 4px;                 /* 词块选区 / 键帽 / 微标签 */
  --r-sm: 6px;                 /* 按钮 / 输入框 / 徽章 */
  --r-md: 10px;                /* 卡片 / 面板 / 播放器框 */
  --r-lg: 14px;                /* 对话框 / 吸底浮岛 */
  --r-pill: 999px;             /* 胶囊筛选器 / 状态灯 */

  /* --- 克制动效系统 --- */
  --ease-out: cubic-bezier(0.22, 1, 0.36, 1);
  --ease-snap: cubic-bezier(0.2, 0.8, 0.2, 1);
  --dur-fast: 110ms;           /* 按钮悬停 / 词块高亮 */
  --dur-med: 210ms;            /* 抽屉开合 / 重读簇折叠 */
  --dur-slow: 320ms;           /* 灯箱淡入 / 视图切换 */

  /* --- Z-index 层级公约 --- */
  --z-sticky: 20;
  --z-dock: 35;
  --z-drawer: 50;
  --z-popover: 70;
  --z-modal: 90;
  --z-lightbox: 110;
  --z-toast: 130;
}

/* ==========================================================================
   Light Editorial 纸感浅色主题（精装编辑校样，一键切换）
   ========================================================================== */
[data-theme="light"] {
  color-scheme: light;

  --surface-0: #ebe6dc;        /* 暗房外衬 / 沉降槽 */
  --surface-1: #f6f3ec;        /* 主稿纸基底（暖象牙纸） */
  --surface-2: #fcfbf7;        /* 稿面与审阅卡片 */
  --surface-3: #efeae0;        /* 控件底色 / 侧栏悬停 */
  --surface-4: #e5dfd2;        /* 聚焦/按下态 */
  --surface-glass: rgba(252, 251, 247, 0.90);

  --border-subtle: rgba(28, 25, 23, 0.07);
  --border-default: rgba(28, 25, 23, 0.13);
  --border-strong: rgba(28, 25, 23, 0.24);
  --inner-sheen: inset 0 1px 0 rgba(255, 255, 255, 0.72);

  --ink-1: #1c1917;            /* 暖墨黑（对比度 ~15.8:1） */
  --ink-2: #4b453e;            /* 次正文 */
  --ink-3: #787066;            /* 时间码与元信息（对比度 ~4.7:1） */
  --ink-4: #a8a095;            /* 删除弱化字 */
  --ink-on-accent: #fffdf8;

  --accent: #b57614;           /* 深焦糖琥珀（浅底对比度 4.9:1） */
  --accent-hover: #9c630d;
  --accent-active: #835108;
  --accent-soft: rgba(181, 118, 20, 0.11);
  --accent-soft-strong: rgba(181, 118, 20, 0.20);
  --accent-border: rgba(181, 118, 20, 0.36);

  --ok: #1d7a58;
  --ok-soft: rgba(29, 122, 88, 0.10);
  --ok-border: rgba(29, 122, 88, 0.32);

  --danger: #c43e35;
  --danger-soft: rgba(196, 62, 53, 0.10);
  --danger-border: rgba(196, 62, 53, 0.32);

  --warn: #b86411;
  --warn-soft: rgba(184, 100, 17, 0.11);
  --warn-border: rgba(184, 100, 17, 0.36);

  --info: #226f8f;
  --info-soft: rgba(34, 111, 143, 0.10);
  --info-border: rgba(34, 111, 143, 0.30);

  --retake: #6d667a;
  --retake-soft: rgba(109, 102, 122, 0.10);
  --retake-border: rgba(109, 102, 122, 0.28);

  --spk-0: #b57614;
  --spk-1: #226f8f;
  --spk-2: #3b7a47;
  --spk-3: #b04a58;
  --spk-4: #6e52a3;
  --spk-5: #b85d24;

  --wave-bar: #c4bcb0;
  --wave-bar-active: #b57614;
  --wave-kept-fill: rgba(181, 118, 20, 0.12);
  --wave-cut-fill: rgba(196, 62, 53, 0.18);
  --wave-playhead: #1c1917;
  --wave-seam: #b57614;
  --wave-fade-ramp: rgba(29, 122, 88, 0.38);

  --shadow-sm: 0 2px 8px rgba(28, 25, 23, 0.06);
  --shadow-md: 0 8px 26px rgba(28, 25, 23, 0.10);
  --shadow-lg: 0 18px 48px rgba(28, 25, 23, 0.16);
  --backdrop-scrim: rgba(28, 25, 23, 0.48);
}

/* 等宽时间码与数字铁律：所有时间、百分比、帧率、LUFS 强制等宽不跳动 */
.tc, .num, time, kbd {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

/* 键帽样式（统一用于快捷键提示与 ? 浮层） */
kbd {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 20px;
  padding: 0 5px;
  font-size: var(--text-xs);
  line-height: 1;
  color: var(--ink-2);
  background: var(--surface-3);
  border: 1px solid var(--border-default);
  border-bottom-width: 2px;
  border-radius: var(--r-xs);
}

/* 减少动态偏好降级（无障碍底线） */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}
```

### 1.3 状态徽章与视觉编码全表

#### A. 词句与剪辑语义编码（Studio & Review 页共用）

| 语义状态 | CSS 类名 | 视觉编码规范 | 交互行为 |
|---|---|---|---|
| **保留（Kept）** | `.seg-kept` / `.tok` | 正常高对比 `--ink-1`，无多余框线；当前播放词以 `--accent-soft-strong` 柔光跟随 | 单击词跳播；拖拽/Shift 划选批量操作 |
| **已删（Cut / Dropped）** | `.seg-dropped` / `.tok.is-cut` | 字色 `--ink-4`，叠加 `--danger` 1.5px 删除线；句内被剪词附极淡 `--danger-soft` 衬底（`opacity: 0.72`） | 点击删除词（或 `Alt+Click`）可单点恢复；Review 页整句点「捞回」 |
| **重读淘汰（Retake Discarded）** | `.retake-cluster` / `.take-discarded` | **默认折叠**为暮石板灰胶囊（`--retake-soft` + `--retake-border`）：`重读 ×2 已折叠 · 保留末遍 ▾`；展开后废遍以斜纹左缘 + `--retake` 文字弱化呈现 | 点击胶囊展开对比所有 Take；每遍可单独试听或点击「改选此遍」 |
| **语义反审建议捞回（Semantic Flag）** | `.seg-semantic-flag` | 左侧 `3px` 灼橙竖带（`--warn`）+ 顶部微胶囊 `反审建议捞回 · 否定反转` + 淡 `--warn-soft` 衬底 | 一键「接受捞回」立即勾回原句并标记 `resolved`；「保持删除」标记 `dismissed` |
| **气口/口癖建议（Filler Hint）** | `.tok.is-filler-hint` | 朱砂细点下划线（`border-bottom: 1.5px dotted var(--danger)`），不加背景块避免满屏花哨 | 一键「剪气口」批量应用，或单点该词划删 |
| **错字校对建议（Quality Issue）** | `.tok.is-quality-issue` | 灼橙波浪下划线（`text-decoration: underline wavy var(--warn)`），遵循 `suggest-only` 原则仅标有替换建议的中文词 | 点击弹出轻巧改词气泡（采纳 / 忽略 / 全部替换） |
| **金句锁定（Golden Quote）** | `.seg-quote-locked` | 左侧 `3px` 琥珀金竖带（`--accent`）+ 实心星标胶囊（`--accent-soft` + `--accent`），标识 AI 重跑不可改动 | 点击星标取消锁定或切换是否置顶片头 |
| **说话人色标（Speaker Rail）** | `[data-speaker-idx="0..5"]` | 句首 `3px × 18px` 圆角竖条 + 极简姓名胶囊（如 `Michael` / `嘉宾`），单说话人项目自动隐藏以保持极简 | 点击说话人胶囊可在左栏按该说话人过滤/改名 |

#### B. 四态验收硬隔离徽章（Studio 状态灯 & Gate 3 离线看板共用）

> **铁律**：四个验收维度永远独立渲染，绝不使用单一「总通过」绿勾混为一谈；`human_review` 只能由人类显式点击改变。

| 维度 | 枚举值 | 徽章视觉 Token | 交互权限 |
|---|---|---|---|
| **1. `machine_qc`**（机器质检） | `pass` / `warn` / `fail` / `pending` | `pass`=`--ok`；`warn`=`--warn`；`fail`=`--danger`；`pending`=`--ink-3` | **只读**（点击展开解码/响度/接缝详情） |
| **2. `semantic_review`**（语义反审） | `pass` / `flagged`/`warn` / `skipped` / `pending` | `pass`=`--ok`；`flagged`=`--warn`；`skipped`=`--retake` | **只读透传**（点击定位反审项） |
| **3. `copy_confirmation`**（Gate 2 文案锁版） | `confirmed` / `pending` / `stale` | `confirmed`=`--ok`；`pending`=`--ink-3`；`stale`=`--danger` | **只读**（展示 `copy_sheet_sha256` 与批准证据） |
| **4. `human_review`**（人类终审） | `pending` / `approved` / `changes_requested` | 独立加框区，附人像/印章 SVG：`pending` 虚线灰框、`approved` 实心翠玉绿框、`changes_requested` 朱砂红框 | **仅人类可切换**（带 4 项细目勾选 + 批注框） |

### 1.4 极简线性 SVG 图标约定（`icons.js`）

- 统一画布 `viewBox="0 0 16 16"`、`fill="none"`、`stroke="currentColor"`、`stroke-width="1.5"`、`stroke-linecap="round"`、`stroke-linejoin="round"`。
- 常用图标全部内联封装于 `static/icons.js`（及 3 个离线 HTML 页面的 `<svg hidden><defs>` symbol sprite），总体积 < 3.8KB：
  `scissors`、`play`、`pause`、`skip-prev-seam`、`skip-next-seam`、`volume`、`waveform`、`sparkles`、`shield-alert`、`check-circle`、`layers`、`users`、`sliders`、`sun`、`moon`、`undo`、`redo`、`download`、`send-polish`、`keyboard`、`external-link`、`refresh`、`folder`、`search`、`star`、`lock`。

---

## 2. 界面 1：Paper Edit Studio 全面重塑（高精剪辑工作台）

### 2.1 旧版 5 个最大粗糙痛点诊断（基于现网代码与实拍截图）

通过实查旧版界面截图 `AI视频剪辑工具 Paper Edit 截图.png` 及 `static/index.html`、`style.css`、`rows.js`、`trim.js`、`main.js`，定位 5 大核心痛点：

1. **「表格表单」而非「纸面文稿」，词级编辑存在割裂跳变**：
   - 旧版 `.subtitle-row` 强制 4 列网格（checkbox + 序号 + 双行时间码 + 文本框 + 堆叠胶囊），视觉像数据库 CRUD 后台；更严重的是 `rows.js:179-243` 在无句内删词时渲染 `<textarea>`、一旦删了一个词才切换为 `<div class="row-text render">` 词块视图，造成跳变、无法单击任意词跳播、无法跨词拖拽划选、长句无法折叠，完全违背“像编辑文档一样剪视频”的初心。
2. **廉价冷蓝/草绿撞色 + Emoji 杂乱，视觉层次扁平**：
   - `style.css` 使用冷黑 `#101014` 配高饱和工控蓝 `#3b6cf0` 与亮草绿 `#2ea36c`，同时在按钮、工具条、弹窗中混用大量彩色系统 Emoji（`✂️ 🤖 ⭐ 🔎 🗺 ⏱`），缺乏专业影视剪辑台的视觉克制与层次；且仅支持单暗色，无暖纸浅色切换。
3. **两栏僵硬切分导致竖屏大黑边浪费与侧抽屉互相打架**：
   - 旧版 `.z-video` 固定占左栏 `37%`，竖屏口播左右两侧留出大片纯黑死区（见实拍截图左半屏）；同时右栏顶部挤进方案条 + AI/导出按钮 + 7 个 chiprow 胶囊；而项目列表、AI 面板、字幕校对、设置全部做成互斥覆盖抽屉，缺乏常驻的章节大纲、说话人过滤与属性检查器。
4. **缺少剪辑师肌肉记忆快捷键、全局撤销栈与常驻接缝微调台**：
   - `main.js:59-65` 仅支持 `Space` 与 `M` 两个快捷键——无 `J/K/L` 穿梭变速、无 `[` / `]` 跳接缝预卷试听、无 `X` 快捷删留、无前端多步 `Cmd+Z / Cmd+Shift+Z` 撤销重做栈；波形微调面板（`.trim-panel`）被迫塞进字幕行内部反复撑开/折叠，每次只能调单句的 44px 粗糙波形（`-50/-10/+10/+50ms`），无法连续过一遍全片接缝。
5. **新内核全功能（双模 ASR / 重读折叠 / 语义反审 / 语速响度 QA / 下游 Polish 交接）全无承接入口**：
   - 无法查看或切换 `cloud / local (mlx-qwen3 / sherpa-paraformer)` ASR；多遍重读在列表里散落成大量重复句干扰阅读；无语义反审捞回浮条；无 `1.0–1.5×` 实时语速预览及 `-16 LUFS / -3 dBTP` 回检状态灯；导出止步于裸 MP4，没有一键移交 `video-polish` 包装的工作流闭环。

### 2.2 全新三栏自适应剪辑台布局

#### 宏观拓扑（宽屏 `>= 1440px` 默认布局）

```text
┌───────────────────────────────────────────────────────────────────────────────────────────────┐
│ TOPBAR (44px)                                                                                 │
│ [≡] 项目名 ▾ │ [默认方案●] [AI决策助手] [＋新方案] │ [ASR: Local·MLX 0.6B] [1.1×] [QA ✓ -16.1] │ [☀/☾] [?] [导出 ▾] │
├──────────────┬──────────────────────────────────────────────────┬─────────────────────────────┤
│ LEFT NAV     │ CENTER · PAPER EDIT DOCUMENT FLOW                │ RIGHT · MONITOR & INSPECTOR │
│ (236px,      │ (minmax(500px, 1fr))                             │ (420px, 360–540px 可拖拉)   │
│  可折至 48px) │                                                  │                             │
│              │ ┌─ 语义反审浮条 (warn-soft, 有待处理时吸顶) ─────┐ │ ┌─────────────────────────┐ │
│ ▸ 项目与导入 │ │ ⚠ 2 处疑似逻辑断层建议捞回  [定位] [全部捞回]× │ │ │  高清视频监看窗 (暗房)   │ │
│ ▸ 章节大纲   │ └────────────────────────────────────────────────┘ │ │  (自适应 9:16 / 16:9    │ │
│   01 开场钩子│ ┌─ 工具微条 (36px) ──────────────────────────────┐ │ │   + 实时字幕叠层开关     │ │
│   02 架构断层│ │ [全选/反选] [剪气口] [重读折叠 ON] [搜索 ⌘F]   │ │ │   + 侧边微型 LUFS 表)   │ │
│   03 工程落盘│ └────────────────────────────────────────────────┘ │ └─────────────────────────┘ │
│              │                                                  │ [▶] 00:18.420 / 04:12.100   │
│ ▸ 说话人     │  ┃ 00:00.08  Michael                             │ ━━━━━●───────── [成片|原片]  │
│  ● Michael   │  │ 其实AI最好的一个用法，就是作为你的决策助手，   │ [1.0× 1.1× 1.25× 1.5×]      │
│    64%       │  │ 帮你去做更清晰的战略判断。       [★ 金句]     │ ─────────────────────────── │
│  ● 嘉宾      │                                                  │ SEAM INSPECTOR · 接缝微调台 │
│    36%       │  ─── ✂ 剪除 3.2s · 压实至 240ms (点击聚焦接缝) ─── │ [◀ 上一接缝 [] [下一接缝 ▶]]│
│              │                                                  │ ┌───────────┃─────────────┐ │
│ ▸ 状态视图   │  ╭─ 重读 ×2 已折叠 · 保留末遍 (相似度 0.89) ▾ ─╮ │ │  前段尾1.5s┃ 后段头1.5s  │ │
│  全部 (154)  │  ╰─────────────────────────────────────────────╯ │ │  ▁▃▆█▄▁   ┃  ▁▂▇█▅▃▁    │ │
│  仅保留 (48) │  ┃ 00:24.15  Michael                             │ └───────────┃─────────────┘ │
│  仅已删 (106)│  │ 有了这套智囊团之后，你做决策的方向会非常清晰。  │ [前出点 OUT|后入点 IN]       │
│  反审告警 (2)│                                                  │ [-100][-20][+20][+100ms]    │
│  重读簇 (6)  │  ┃ 00:36.99  [⚠ 反审: 否定前提被删] [一键捞回]   │ [▶ 试听接缝 ±1.5s] [☑自动] │
│  错字存疑 (4)│  │ ~~但前提是你不能把最终拍板权交出去。~~         │ ─────────────────────────── │
│              │                                                  │ INSPECTOR TABS (常驻下方)   │
│              │  [选中多个词时浮现微型操作气泡:]                 │ [AI方案][反审/校对][导出/封装][ASR/设置] │
│              │  ┌────────────────────────────────────┐          │                             │
│              │  │ [X 删选区] [恢复] [▶ 听选区] [改字] │          │ (当前 Tab 独立滚动区)       │
│              │  └────────────────────────────────────┘          │                             │
└──────────────┴──────────────────────────────────────────────────┴─────────────────────────────┘
```

#### 三档响应式断点规格

| 断点宽度 | 布局策略 | 细节 |
|---|---|---|
| **`>= 1440px`（桌面剪辑台）** | 三栏完整展开：`236px` 左栏 + `1fr` 中栏 + `420px`（可拖拽至 `540px`）右栏 | 播放器竖屏最大高度 `38vh` 居中衬于 `--surface-0` 暗房框内，右侧可并排显示微缩电平与时间码，彻底消除大片黑边 |
| **`1100px – 1439px`（笔记本主屏）** | 左栏自动收起为 `48px` 图标窄轨（点图标浮出 `256px` 导航抽屉），中栏 `1fr` + 右栏 `376px` | 保留中栏至少 `660px` 舒适阅读宽度 |
| **`< 1100px`（半屏 / 窄窗）** | 右栏转入顶部紧凑监看带（播放器与接缝微调并排 `240px` 高），属性抽屉转为右侧滑出覆盖层 | 中栏独享 `100%` 宽度流畅审稿 |

---

### 2.3 纸面精剪流与极速交互体系（Core Editing UX）

#### A. 真正连续的「词级纸面精剪流」（告别 `<textarea>` 跳变）

- **永远渲染为词级流**：凡具备 `has_word_timestamps == true` 的句子，统一渲染为流畅的纸面段落（`.seg-block`），内部每个词是轻量 `<span class="tok" data-seg="sentence_0001" data-ti="3">`，无多余框线、无按钮挤压，阅读体验等同 Notion / 精装校样；英文词间按 `_join_token_text` 补不可选空格。
- **零歧义指针交互分层**（彻底解决“点击词到底是要跳播还是删词？”的经典冲突）：
  1. **单击单个词（Click）**：立即**跳转播放头至该词 `start_ms`** 并聚焦该词（琥珀微底高亮）；若按住 `Alt + Click`（macOS `Option + Click`），则瞬间反选该词的删/留状态（给重度剪辑师单手快剪通道）。
  2. **拖拽划选一批词（Pointer Drag Selection）**：在纸面流中像划选文字一样拖动指针（支持同句内及跨多句！），实时以 `--accent-soft-strong` 高亮选区；松手瞬间在选区正上方弹出极简**浮动微菜单（Selection Pill）**：
     - `[X] 删除选中 (N 词 · -1.4s)` / `[X] 恢复选中` / `[▶] 试听选中` / `[E] 改写文字`（仅单句连续选区）。
  3. **Shift 跨词选区（Shift + Click）**：单击起点词后，`Shift + Click` 终点词（支持跨句），立即选中起止之间所有词并弹出浮动微菜单，按 `X` 一键删/留。
  4. **按句折叠与一键删句**：
     - 悬停段落左侧缘浮现轻量化操作位（默认隐去，绝不常驻污染版面）：`[⠿ 拖拽调序]`、`[☑ 保留/整句删]`、`[▾ 折叠长句]`、`[★ 设金句]`。
     - 长句（> 60 字）或已删除段落支持**按句折叠**为单行精简摘要（保留首 24 字 + 时长胶囊），长视频（2000+ 句）阅读压力下降 70%。
  5. **就地改字（不破坏词级流）**：双击任意词或选中词按 `E`，就地弹出锚定式极简内联改字浮框（`input` + 回车保存），改完立即触发原有的「改一处，提示改全部 + 加入纠错词典 + 加入热词表」闭环（复用 `rows.js:282-342` 逻辑）。

#### B. 专业剪辑师快捷键体系（完整键盘映射）

> 当焦点位于 `<input>` / `<textarea>` / `[contenteditable]` 内时自动放行普通字母键，仅保留 `Esc`（退出编辑）与 `Cmd/Ctrl+Enter`（确认）。所有快捷键均可在 `?` 快捷键浮层中一览。

| 快捷键 | 功能 | 详细交互行为 |
|---|---|---|
| `Space` | 播放 / 暂停 | 成片模式播保留段，原片模式线性播；试听接缝中途按 `Space` 立即退出试听回到正常播放 |
| `J` / `K` / `L` | 经典 NLE 穿梭变速 | `L` 正放（连按递增 `1.0× → 1.5× → 2.0×`）；`K` 立即暂停；`J` 步进倒放（基于 `requestAnimationFrame` 按 `-1× / -2×` 每 60ms 步进回退 `video.currentTime`，避开浏览器不支持负 `playbackRate` 的限制！） |
| `[` / `]` | 跳至上一 / 下一剪辑接缝并预卷试听 | 读取 `plan.cuts[]` 精确接缝表，立即将右侧**接缝微调台**锁到该接缝，并在成片中**自动预卷 `-1.2s` 起播，穿过接缝后再播 `+1.2s` 自动停**（完整听到“前句尾 → 跳切 → 后句头”有无吃字或咔嗒声） |
| `X` | 删 / 留当前选区或当前句 | 若有词选区：全未删则全部删、已含删词则全部恢复；若无词选区：切换当前聚焦句的保留/删除状态 |
| `P` | 重播当前聚焦接缝（`±1.5s`） | 只播接缝前 1.5s → 跳切 → 接缝后 1.5s |
| `,` / `.` | 当前接缝微调 `-20ms` / `+20ms` | 配合 `Shift + ,` / `Shift + .` 为 `-100ms` / `+100ms`；若开启“调整后自动试听”，松手 `250ms` 后自动重播该接缝 |
| `Cmd+Z` / `Cmd+Shift+Z` | 多步撤销 / 重做（最多 100 步） | 支持 Windows `Ctrl+Z` / `Ctrl+Y`；统一纳入删词、删句、批量剪气口、拖拽调序、接缝微移、重读换遍、接受语义捞回、改字 |
| `M` | 切换「成片 / 原片」监听模式 | 状态徽章瞬切，保持当前时间锚点不跳飞 |
| `S` | 切换当前句为「金句锁定」 | 等同点击星标，自动写入 `role="quote", locked=true` |
| `E` | 编辑当前词 / 句文字 | 弹出就地内联改字浮框 |
| `Cmd+F` / `/` | 聚焦纸面流全文检索 | 高亮命中词并支持 `Enter` / `Shift+Enter` 逐处跳转 |
| `?` | 打开 / 关闭快捷键速查浮层 | 居中磨砂浮层，按「播放穿梭 / 词句编辑 / 接缝精修 / 视图导航」四栏排版，`Esc` 关闭 |

#### C. 多步撤销/重做栈架构（`history.js`）

- 采用**命令快照栈**（Command Snapshot Stack，上限 100 步）：每次编辑前仅对受影响的 `row.id` 做局部结构化 diff（`{ label, affectedIds, beforeRows, afterRows, beforeOrder, afterOrder }`），内存占用极低（即使 3000 句长视频也 < 200KB）。
- 撤销/重做后自动局部更新对应 DOM 节点 + 顶部轻提示 `已撤销：删选区（5 词）`，并触发 `scheduleAutosave()`（防抖 `600ms` 同步后端 `/plan`）。

---

### 2.4 常驻接缝微调器（Seam Inspector & Waveform Scrubber）

彻底取代旧版挤在字幕行内的 `.trim-panel`，常驻于右栏播放器正下方（高度 `132px`）：

1. **双段拼接高频波形 Canvas（Retina 2× DPR）**：
   - 自动按需调用 `GET /api/projects/{id}/rms?start_ms=...&end_ms=...` 拉取接缝左侧 `1500ms`（`prev_clip` 尾）与右侧 `1500ms`（`next_clip` 头）的两段 10ms RMS 包络，中间以 `2px` 琥珀金竖线（`CUT`）拼接呈现；
   - 接缝两侧自动渲染 `6ms` 翠玉绿微型淡入淡出斜坡指示，视觉化传达「48kHz PCM 样本级微淡已护航」；
   - 波形下方标注接缝前后最后 2 个词与开头 2 个词（如 `...非常清晰 ｜ 有了这套...`），实时高亮播放头位置。
2. **微调控件**：
   - **切点侧切换**：`[前段出点 OUT]` / `[后段入点 IN]`（高亮对应侧波形边界并可鼠标直接拖拉红/金游标，10ms 吸附）；
   - **步进按钮组**：`[-100ms]`、`[-20ms]`（主推荐步进，突出边框）、`[+20ms]`、`[+100ms]` + 当前偏移等宽读数（如 `OUT -40ms · IN +20ms`）+ `[归零]`；
   - **试听控制**：`[▶ 试听接缝 ±1.5s]`（热键 `P`）+ `[☑ 调完自动试听]`；
   - **回检联动提示**：若该接缝在 `qa-*.json` 中被标为 `seam_suspect_cuts`（疑似吃字/残音），微调器顶部直接浮现朱砂预警条：`回检疑似吃字：预期「清晰」→ 实听「清」 · 建议 OUT +40ms`。

---

### 2.5 新增五大专业面板规格

#### 面板 1：云端 / 本地双模 ASR 切换与重转写（顶栏徽章 + 右栏「ASR 与设置」Tab）

- **顶栏常驻徽章**：展示当前项目字幕来源，如 `Cloud · Qwen3-3.1` 或 `Local · MLX Qwen3 0.6B`（含缓存命中微标）；点击展开配置卡。
- **双模选择器（分段控件）**：
  - `云端默认 (DashScope)`：展示 API Key 掩码与连通测试灯、热词表 ID（支持新增/编辑云端热词）；
  - `本地离线 (Zero-PyTorch)`：
    - 引擎选择：`自动 (Apple Silicon 优先 MLX)` / `mlx-qwen3`（仅 arm64 可选，非 arm64 置灰并标注原因）/ `sherpa-paraformer`（全平台通用）；
    - 模型档位：`0.6b-8bit（推荐 · ~1.4GB）` / `0.6b-4bit（轻量）` / `1.7b-4bit（高精）` / `1.7b-8bit（最高精）`（展示本地缓存已就绪绿点或首次需下载提示，并显示国内镜像 `hf-mirror` 已启用）；
    - 开关：`☑ 开启本地说话人分离（CAM++ ONNX）`；
    - 本地热词表：直接复用全局纠错词典中标为「术语」的词条，支持补充行内热词。
  - `自动回落 (Auto)`：有 Key 走云端，无 Key 自动切本地。
- **操作**：底部提供「保存为默认 ASR 策略」与「用当前模式重新转写本片」（调用 `POST /api/projects/{id}/retranscribe`，写入独立 `cache_namespace`，绝不串台）。

#### 面板 2：多遍重读折叠对比视图（纸面流内嵌 + 工具条开关）

- **触发入口**：工具微条新增 `[重读择优]` 按钮（可选「无脚本自动检测」或「粘贴/上传提词器脚本」调用 `POST /api/projects/{id}/retake-align`）。
- **折叠态（默认，零干扰阅读）**：
  - 每个 `RetakeCluster` / `TakeMatch` 仅在纸面流中显示**胜出的最后一遍**（正常保留态，右端微标 `Take 3/3`）；
  - 紧贴其上方显示一条 `26px` 高的暮石板灰折叠胶囊：`↺ 重读 ×2 已折叠（00:19.6–00:24.0 · 相似度 0.88） 展开对比 ▾`。
- **展开态（点击胶囊平滑展开）**：
  - 纵向展示该簇全部 Take（按时间顺序 `Take 1`、`Take 2`、`Take 3 · 当前选用`）：
  - 若为有脚本模式，顶部锚定一行提词器原稿，并用浅琥珀/朱砂高亮各 Take 的缺字与口误词；
  - 每个 Take 附带：`[▶ 试听]` 按钮 + 匹配度与时长（`0.94 · 4.2s`）+ `[改选此遍]` 单选按钮（切换后即时更新 `edl.rows` 与 `order`，并记入 `Cmd+Z` 撤销栈）。

#### 面板 3：语义反审警告浮条与抽屉（中栏吸顶浮条 + 右栏「反审/校对」Tab）

- **吸顶警告浮条**：当 `semantic_review.json` 存在未决 `pending_suggestions[]` 时，自动出现在中栏顶部（`--warn-soft` 暖琥珀底 + `--warn` 左竖条）：
  - 文案：`语义反审提示：发现 2 处可能影响原意的删除（1 处否定反转 · 1 处主语漂移）`
  - 快捷按钮：`[逐条定位]`、`[一键全部捞回]`、`[展开详情]`。
- **行内与抽屉卡片**：
  - 每条反审卡片严格遵守**零改字硬护栏**（仅操作原有 `segment_id` / `token` 保留状态，不改写任何字符）；
  - 展示：风险分类徽章（对齐 `02-skill-talkcut` 8 类：`主语漂移` / `否定反转` / `前提遗漏` / `范围失真` / `转折缺失` / `因果断层` / `归属错位` / `指代悬空`）+ 被删原句预览 + AI 反审理由 + `[▶ 试听上下文]` + 主按钮 `[✓ 接受捞回]` + 次按钮 `[忽略]`；「一键全部捞回」受限额护栏保护（`≤12 句且 ≤30s`）并写入可撤销 `changeset`。

#### 面板 4：1.0–1.5× 语速预览与声学 / 回检状态灯（顶栏 + 播放器 + 导出抽屉）

- **实时语速预览**：播放器控制条与顶栏同步提供语速分段胶囊 `1.0× | 1.1× | 1.15× | 1.25× | 1.5×`（支持步进 `0.05×` 精细调节）：
  - 切换时即时更新 `video.playbackRate = speed`（浏览器原生 `preservesPitch = true` 保音高试听！）；
  - 顶栏预计成片时长同步按 `editedTotal / speed` 实时重算（如 `04:42 → 1.15× 04:05`），让创作者听感与时长预算所见即所得。
- **声学与导出参数抽屉**：
  - 死气压实开关与滑块：句间最大停顿 `max_inter_gap_ms`（默认 `280ms`，范围 `100–800ms`）、句内最大停顿 `max_intra_gap_ms`（默认 `180ms`，范围 `100–500ms`）；
  - 广电声学母带开关：`☑ 48kHz PCM 拼轨 + 6ms 切点微淡 + -16 LUFS / -3 dBTP 静态线性增益`；
  - 导出后自动回检开关：`☑ 导出后运行 -xerror 解码 + 接缝 ±1.5s 防吃字回检`。
- **顶栏响度与回检状态灯**：
  - 未导出：`待导出`（中性灰点）；
  - 导出并回检通过：`QA ✓ · -16.1 LUFS / -3.4 dBTP`（翠玉绿点）；
  - 存在接缝吃字预警：`QA ⚠ · 2 处接缝疑吃字`（朱砂红点，点击直接弹出疑点清单并把接缝微调器跳至第 1 处疑点！）。

#### 面板 5：一键送入 `video-polish` 包装（顶栏导出分割按钮 + 导出抽屉）

- 当当前 Cut 已导出（产出合法 `handoff.json`）或勾选「导出并直接包装」时，露出高价值下游衔接卡：**「送入 `video-polish` 视觉包装」**：
  - 快速预设：
    - 画幅：`9:16 竖屏` / `16:9 横屏`；
    - 品牌配置：下拉读取 `~/.talkcut/brands/*.json`（默认 `superbrain-org` / 自动取色）；
    - 构图导播模式：自动依据 `speakers[]` 给出推荐（单人默认 `center`；检出 ≥2 位说话人 + 9:16 时自动高亮推荐 `light-director` 双人极速切特写，可选 `heavy-director` 唇音精准导播或 `center` 保 PPT）；
    - 可选勾选：`☑ 同时进入 video-broll 空镜规划`、`☑ 导出后打开 Gate 3 验收看板`、`☑ 同步导出剪映/FCPXML 工程`。
  - 点击「启动 `video-polish` 初始化」后，后台执行 `pe polish init`（并进入 Gate 2 `画面文字编订.md` 提醒与一键打开链接），进度实时展示在右侧导出抽屉，绝不阻塞继续编辑其他 Cut。

---

### 2.6 后端 REST API 端点规划（复用现有 + 新增精确定义）

#### A. 完整保留并复用的现有 `server.py` 端点（零破坏升级）

`GET /api/version`、`GET /api/config`、`GET /api/diagnostics`、`POST /api/feedback/submit`、`GET /api/settings`、`GET/PUT /api/settings/corrections`、`PUT /api/settings/apikey`、`POST /api/settings/apikey/test`、`GET/PUT /api/settings/vocabulary`、`GET/PUT/DELETE /api/prompts/{mode}`、`GET /api/projects`、`POST /api/projects/import-path`、`POST /api/projects/upload`、`GET /api/projects/{id}`、`GET/POST /api/projects/{id}/cuts`、`POST /api/projects/{id}/cuts/from-script`、`DELETE /api/projects/{id}/cuts/{name}`、`GET /api/projects/{id}/editor`、`GET /api/projects/{id}/rms`、`GET/PUT /api/projects/{id}/content-map`、`POST /api/projects/{id}/content-map/analyze`、`POST /api/projects/{id}/content-map/topics/{tid}/create-cut`、`GET /api/projects/{id}/quotes`、`POST /api/projects/{id}/quotes/analyze`、`POST /api/projects/{id}/quotes/{qid}/accept|reject`、`GET /api/projects/{id}/budget`、`POST /api/projects/{id}/budget/fit`、`PUT /api/projects/{id}/brief`、`GET /api/projects/{id}/export-checklist`、`GET /api/projects/{id}/quality/report`、`POST /api/projects/{id}/quality/analyze`、`POST /api/projects/{id}/quality/issues/{issue_id}`、`POST /api/projects/{id}/quality/apply-corrections`、`POST /api/projects/{id}/quality/undo/{change_id}`、`POST /api/projects/{id}/filler-sweep/analyze`、`GET /api/projects/{id}/filler-sweep/report`、`POST /api/projects/{id}/plans/generate`、`GET /media/{id}/source`（支持 Range）、`GET /media/{id}/exports/{filename}`。

#### B. 新增与向后兼容扩展端点精确定义

| # | Method & Path | 作用 | 请求 JSON（Body / Query） | 响应 JSON（`200 OK`） |
|---|---|---|---|---|
| **1** | `GET /api/settings/asr`<br>`PUT /api/settings/asr` | 读取/保存双模 ASR 配置，并探测本机可用引擎与模型缓存状态 | `PUT` Body:<br>`{"mode":"cloud"\|"local"\|"auto", "local_engine":"auto"\|"mlx-qwen3"\|"sherpa-paraformer", "local_model":"0.6b-8bit", "diarize":true, "local_hotwords":[{"text":"超脑","weight":4}]}` | `{"ok":true, "config":{...}, "capabilities":{"platform":"darwin", "arch":"arm64", "mlx_supported":true, "uv_installed":true, "cached_models":["0.6b-8bit"], "hf_endpoint":"https://hf-mirror.com", "cloud_key_ready":true}}` |
| **2** | `POST /api/projects/{id}/retranscribe` *(扩展)* | 用指定 ASR 模式强制重转写（写独立 `cache_namespace`） | Body（全可选，缺省读全局设置）:<br>`{"asr_mode":"local", "local_engine":"mlx-qwen3", "local_model":"1.7b-4bit", "diarize":true}` | `{"ok":true, "stage":"imported", "asr":{"mode":"local", "engine":"mlx-qwen3", "model":"1.7b-4bit", "cache_namespace":"local-mlx-qwen3-1.7b-4bit-diarize"}}` |
| **3** | `GET /api/projects/{id}/speakers`<br>`PUT /api/projects/{id}/speakers` | 查询项目说话人统计，支持重命名（如 `spk_0` → `Michael`）与设置默认角色 | `PUT` Body:<br>`{"speakers":[{"speaker_id":"spk_0","label":"Michael","role":"host"}]}` | `{"ok":true, "speakers":[{"speaker_id":"spk_0","label":"Michael","role":"host","speaking_ms":96200,"segment_count":21,"ratio":0.338}]}` |
| **4** | `POST /api/projects/{id}/retake-align?cut=`<br>`GET /api/projects/{id}/retake-report?cut=` | 运行多遍重读择优（支持无脚本与带脚本）并查询重读簇供折叠对比视图渲染 | `POST` Body:<br>`{"script":null\|"...", "min_score":0.60, "later_bonus":0.06, "target_cut":"retake"\|null}` | `{"ok":true, "mode":"script"\|"scriptless", "clusters":[{"cluster_id":"rt_01", "script_line":null\|"...", "kept_segment_id":"sentence_0012", "takes":[{"segment_ids":["sentence_0010"], "start_ms":19640, "end_ms":22100, "score":0.78, "heard_text":"...", "selected":false}, {"segment_ids":["sentence_0012"], "start_ms":24150, "end_ms":28400, "score":0.95, "heard_text":"...", "selected":true}]}], "review_needed":[]}` |
| **5** | `POST /api/projects/{id}/semantic-review?cut=`<br>`GET /api/projects/{id}/semantic-review?cut=`<br>`POST /api/projects/{id}/semantic-review/items/{item_id}?cut=` | 触发独立语义反审、查询待捞回报告、执行「接受捞回 / 忽略」（零改字护栏） | 触发：`{}`（异步）；<br>单条处置：`{"action":"restore"\|"dismiss"}` | 报告：`{"status":"done"\|"running"\|"idle", "checked_at":"...", "model":"qwen-max", "items":[{"id":"sr_01", "risk_type":"negation_flip", "risk_label":"否定反转", "severity":"high"\|"medium", "segment_ids":["sentence_0018"], "token_range":null\|{"start":0,"end":4}, "reason":"删除了前提限定「但不能把拍板权交出去」，导致原意反转", "status":"open"\|"restored"\|"dismissed"}]}` |
| **6** | `POST /api/projects/{id}/plan?cut=` *(扩展)* | 保存 EDL + 语速/死气压实参数，并返回含精确接缝表 `cuts[]` 的 `plan` | Body 新增可选字段：<br>`{"rows":[...], "order":[...], "pacing":{"speed":1.15}, "gap_compact":{"enabled":true, "max_inter_gap_ms":280, "max_intra_gap_ms":180}}` | `{"ok":true, "plan":{"ranges":[...], "cuts":[{"cut_index":0, "timeline_ms":4200, "source_out_ms":22920, "source_in_ms":26100, "gap_removed_ms":3180, "prev_segment_id":"sentence_0004", "next_segment_id":"sentence_0006", "kind":"delete"\|"gap_compact_inter"\|"gap_compact_intra", "seam_fade_ms":6}], "pacing":{"speed":1.15, "final_duration_ms":252100}}}` |
| **7** | `POST /api/projects/{id}/export?cut=` *(扩展)* | 触发 48kHz PCM + 6ms 微淡 + `-16 LUFS` + 微加速导出 + `handoff.json` + 自动 QA | Body 新增可选字段：<br>`{"speed":1.15, "max_inter_gap_ms":280, "max_intra_gap_ms":180, "normalize_lufs":-16.0, "run_qa":true, "brand_id":"superbrain-org"}` | `{"ok":true, "job_id":"exp_...", "status":"running"}`（轮询 `/api/projects/{id}` 的 `project.export` 返回 `video_name`, `srt_name`, `handoff_path`, `audio`, `qa`） |
| **8** | `GET /api/projects/{id}/qa?cut=`<br>`POST /api/projects/{id}/qa/run?cut=` | 读取最近一次导出回检报告或手动重跑 `fast`（`-xerror`+`ebur128`）/`full`（含接缝 ±1.5s ASR 吃字回检） | `POST` Body: `{"mode":"fast"\|"full", "seam_window_ms":1500}` | `{"status":"pass"\|"warn"\|"fail"\|"pending", "mode":"full", "checked_at":"...", "decode_ok":true, "corrupt_frames":0, "measured_lufs":-16.1, "measured_true_peak_dbtp":-3.4, "loudness_ok":true, "seam_asr_checked":18, "seam_suspect_cuts":[{"cut_index":4, "timeline_ms":42100, "prev_segment_id":"sentence_0019", "next_segment_id":"sentence_0021", "expected":"清晰", "heard":"清", "suggest_nudge":{"edge":"out","delta_ms":40}}]}` |
| **9** | `GET /api/brands` | 列出 `~/.talkcut/brands/*.json` 可用品牌预设，供「送入 Polish」下拉选择 | 无 | `{"brands":[{"id":"superbrain-org","name":"超脑机构","palette":{"accent":"#D4AF37","bg":"#0D1321"},"interview_auto_camera":false,"interview_default_tier":"light-director"}]}` |
| **10** | `POST /api/projects/{id}/polish/handoff?cut=`<br>`GET /api/projects/{id}/polish/status?cut=` | 将当前 Cut 的 `handoff.json` 送入 `video-polish` 初始化/渲染管线 | `POST` Body:<br>`{"aspect":"9:16"\|"16:9", "brand_id":"superbrain-org", "framing":"auto"\|"center"\|"light-director"\|"heavy-director", "with_broll":false, "export_nle":["jianying","fcpxml"], "stop_at":"copy_gate"\|"render_board"}` | `{"ok":true, "status":"running"\|"waiting_copy_gate"\|"done"\|"error", "stage":"init"\|"camera"\|"copy_gate"\|"render"\|"board", "copy_sheet_path":"...", "review_board_path":"...", "review_board_url":"/media/{id}/polish/{cut}/index.html", "interview_camera_prompt":null\|{...}}` |

> **向后兼容补充**：`GET /api/projects/{id}/editor` 响应体在保留全部现有字段的前提下，新增 4 个可选顶层字段：`speakers[]`、`retake_clusters[]`、`semantic_review`、`qa_summary`，以及 `project.asr` 元信息；旧客户端忽略即可，新 Studio 首屏一次加载零瀑布请求。

---

## 3. 界面 2：TalkCut 轻量审核确认页（`pe review --serve --open`）

### 3.1 设计目标与旧版痛点消除

旧版 `src/cutpoint_lab/paper_edit/review_html.py` 存在 4 个明显短板：① 独立硬编码浅灰蓝 Tailwind 配色（`#2563eb / #f5f7fa`），与 Studio 视觉完全割裂；② **无法听音频**（看到被删句子拿不准是不是口误时只能盲猜）；③ 没有语义反审捞回高亮、没有重读簇折叠；④ 想进一步精修时没有「一键切去完整 Studio」的平滑出口。

新版 `review_html.py` **100% 内联同一份 `studio-tokens.css`**，以「**精装校样红线单 · 5 秒上手**」为设计原型：单栏黄金阅读宽（`max-width: 860px`）、零多余控制项、支持暗/亮一键切换（默认遵循 `localStorage["talkcut.theme"]` 或跟随系统，提供右上角 `☀/☾` 瞬切）。

### 3.2 页面结构与布局拓扑

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ STICKY STATS BAR (56px, glass surface, max-width: 1020px 居中对齐)            │
│  项目名 · 默认方案         │ 14:53 → 04:12 (-71.8%) · 48/154 句 │ [⚠ 2 处反审] │ [☀] │
├──────────────────────────────────────────────────────────────────────────────┤
│ FILTER STRIP (36px, 居中 860px 校样区上方)                                     │
│  [全部 154] [仅保留 48] [仅已删 106] [⚠ 反审建议 2] [↺ 重读淘汰 6]   [展开全部理由] │
├──────────────────────────────────────────────────────────────────────────────┤
│ EDITORIAL REDLINE STREAM (max-width: 860px, 居中卡片流)                        │
│                                                                              │
│  ┃ 00:00.08  [🔊]  Michael                                                    │
│  ┃ ⠿  其实 AI 最好的一个用法，~~呃就是~~作为你的决策助手，帮你做战略判断。        │
│                                                                              │
│  ┌─ ⚠ 语义反审建议捞回 · 否定反转 ─────────────────────────────────────────┐   │
│  │ 00:19.64  [🔊]  ~~但前提是你绝对不能把最终拍板权交给模型。~~              │   │
│  │ 理由：删除了核心限定条件，导致前文观点被曲解为盲目依赖 AI。                │   │
│  │                                    [✓ 一键捞回此句]  [确认保持删除]      │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                              │
│  ░ 00:24.15  [🔊]  ~~那个我们刚才说到哪了，哦对……~~   [AI: 口误停顿]  [↺ 捞回]  │
│  (删除句收缩行高，悬停展示完整 AI 删除理由气泡；点击整句或右侧按钮一键捞回)       │
│                                                                              │
│  ╭─ ↺ 重读 ×2 已淘汰（已被 #14 替代 · 相似度 0.91） 展开查看 ▾ ──────────────╮   │
│  ╰─────────────────────────────────────────────────────────────────────────╯   │
│                                                                              │
├──────────────────────────────────────────────────────────────────────────────┤
│ FLOATING ACTION DOCK (吸底毛玻璃浮岛，圆角 14px，距底 16px，max-width: 860px)   │
│  已手工微调 3 处 · [↩ 撤销]  │  [切去完整 Studio 精修] [下载JSON] [✓ 确认锁版导出] │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 3.3 核心交互细节（5 秒零门槛体验）

1. **顶部精简统计条（实时联动）**：
   - **时长演进组**：`原时长 14:53 → 预计成片 04:12`（等宽 `tabular-nums`）+ **压缩率微胶囊**（`-71.8%`，使用 `--accent-soft` + `--accent`）；若项目启用了 `pacing.speed > 1.0`，紧随显示 `1.15× 加速后 03:39`。
   - **语义反审提示胶囊**：若 `semantic_review.items` 中有未处理项，显示灼橙脉冲点 `⚠ 2 处建议捞回`；点击自动平滑滚动并闪烁定位到下一条未决反审句；全部处理完后变为翠玉绿 `反审已清零 ✓`。
2. **红线修订对照流**：
   - **保留句（`.rr-kept`）**：高可读 `--ink-1` 正文（`15.5px / 1.85`）；句内被剪掉的气口/口癖词以朱砂淡底删除线内联显示，**单击删词即恢复、单击正常词即划删**（防误删全句：保留最后 1 词时弹轻 Toast 而非粗糙的 `window.alert`！）。
   - **删除句（`.rr-dropped`）**：紧凑行高，字色 `--ink-4` + 朱砂删除线，右侧挂极简 AI 理由微标签（如 `赘语`、`重读`、`偏题`），**鼠标悬停展示完整 AI 删除理由浮窗**；点击右侧 `[↺ 捞回]`（或直接点击该删除行空白处）立即一键捞回并伴随 `210ms` 翠绿闪边确认动效。
   - **点小喇叭即播该句音频（零转码秒播）**：
     - 每句时间码旁置 `24×24` 圆形小喇叭按钮（SVG `volume` 图标）；
     - 点击后利用页面隐藏的单个 `<audio id="auditionAudio" preload="none">` 加载 `GET /media/source`（HTTP `206 Partial Content` Range 请求），将 `currentTime = start_ms / 1000` 并通过 `requestAnimationFrame` 在到达 `end_ms` 时自动暂停，同时按钮图标切换为 3 柱动态声波条；再点一次立即停止；
     - 离线无 `--serve`（双击 `review.html` 文件打开）时，小喇叭优雅降级隐藏（不报错、不露死按钮），提示条注明「使用 `pe review --serve --open` 可开启单句音频试听」。
   - **重读淘汰折叠**：若存在 `retake_report.json`，被后续 Take 替代的废遍自动折叠在胜出句上方，点击可展开试听并切换选用遍。
   - **轻量调序与本地撤销**：保留 `⠿` 拖拽调序；内置 50 步 `Cmd+Z` / `Cmd+Shift+Z` 撤销栈，不再用原生 `window.alert` 打断，统一改用底部非阻塞 Toast。
3. **底部悬浮吸底操作栏（Floating Action Dock）**：
   - **主按钮（琥珀金实心）**：
     - `--serve` 模式：`✓ 确认锁版并继续导出`（若还有未处理的语义反审高危项，首次点击弹出轻量二次确认气泡「尚有 1 条反审建议未处理，仍要直接锁版吗？」，绝不静默跳过）；提交 `POST /confirm` 后按钮切换为翠玉绿「✓ 已锁版，正在终端导出…」。
     - 离线静态模式：`⬇ 导出锁定版 selection.json`（纯前端 Blob 下载）。
   - **「切去完整 Studio 精修」按钮**：
     - 当用户发现需要拖波形接缝微调或精细改字时，点击即可无损升舱：
     - `--serve` 模式：`POST /open-studio` 将当前页面已做的人工调整先原子写回 `edl.json`，再通知 CLI 退出 `review` 并拉起 `studio_web --open` 直达 `http://127.0.0.1:<port>/?project=<id>&cut=<cut>`（或在后端返回 Studio URL 直接 `window.location.href` 跳转！）。
     - 离线模式：弹出轻量浮层给出带精确 `<project_id>` 的命令一键复制按钮 `pe studio --project <id> --open`。

### 3.4 `_ReviewConfirmationServer`（`cli.py`）与 `review_html.py` 扩展契约

为实现音频试听、语义反审与一键切 Studio，仅需对现有 `cli.py` 的 `_ReviewConfirmationServer`（第 78–182 行）与 `review_html.py` 做极轻量、纯标准库增强：

| 接口 / 数据通道 | 方法与路径 | 说明 |
|---|---|---|
| 音频 Range 伺服 | `GET /media/source` | 复用 `studio/server.py` 的 `_serve_file_with_range`（优先伺服 `project.analysis_wav_path` 16kHz 极轻 WAV，缺失则退回 `project.source_path`），严格仅限当前项目源音频，杜绝路径穿越 |
| 确认锁版 | `POST /confirm` | 沿用现有契约（`rows`, `order`, `source: "review_html"`），新增可选字段 `semantic_resolutions: [{id, action}]` 与 `action: "confirm"` |
| 升舱切 Studio | `POST /open-studio` | Body 同 `/confirm`（保存用户已做的红线调整到 `edl.json`），设置 `server.handoff_to_studio = True` 并返回 `{"ok":true, "studio_url":"http://127.0.0.1:<port>/?project=...&cut=..."}`（若 CLI 决定拉起 Studio 并返回 URL 则前端自动跳转，否则返回 `{"ok":true, "action":"handoff_cli"}` 提示终端已接管打开） |
| 嵌入式 JSON 载荷 | `<script id="review-data">` | 保留 `rows` / `source` / `confirm_url`，新增可选字段：`project_id`, `cut_name`, `media_url`（`"/media/source"` 或 `null`）, `open_studio_url`（`"/open-studio"` 或 `null`）, `source_duration_ms`, `pacing_speed`, `semantic_items[]`, `retake_clusters[]`, `speakers[]` |

---

## 4. 界面 3：零服务离线 HTML 批次验收看板（`video-polish` Gate 3 `index.html`）

### 4.1 设计目标与绝对自包含铁律

严格对齐 `04-polish-orchestrator-camera-qa-nle.md`（§3.2）与 `01-contracts-and-platform.md`（`polish_manifest.json`）：
- **零后端、零 CDN、双击 `file://` 即开**：由 `src/cutpoint_lab/polish/review_dashboard.py`（纯 stdlib）生成单文件 `<review_out_dir>/index.html`，内联 `studio-tokens.css` + 精简 SVG Sprite + Vanilla ES2022 JS + 批次内嵌 JSON 清单；所有视频/封面/抽样帧一律使用**相对路径**（`./clips/<theme>/<clip>/...`），整目录打成 zip 发飞书给同事或客户即可离线审片。
- **硬隔离四态验收铁律**：前端与后端共同保证 **`human_review` 绝不被脚本预勾为 `approved`**，只能由人类在看板显式交互产生，并通过 `localStorage` 实时草稿持久化 + 导出 `review_decisions.json` 回写。

### 4.2 看板布局拓扑（宽屏三段两栏式，中屏自动流式降级）

```text
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│ BATCH HEADER (56px, sticky)                                                                     │
│  超脑访谈批次验收 · 12 切片 / 3 主题 │ QC通过 11/12 (92%) │ 人工验收 ████░░ 7/12 │ [☀] [⬇ 导出审查记录] │
├─────────────────────────────────────────────────────────────────────────────────────────────────┤
│ FILTER BAR (40px): [全部 12] [未过QC 1] [含导播预警 3] [待人工审 5] [需返工 1]  │  视图: [≡ 列表 | ⊞ 封面墙] │
├──────────────────────────────┬──────────────────────────────────────────────────────────────────┤
│ LEFT RAIL (328px, 独立滚动)   │ RIGHT STAGE · 当前切片深度验收台 (1fr, 独立滚动)                    │
│                              │                                                                  │
│ ▼ 主题 01 · Demo 到生产 (4)   │ ┌─ 四态硬隔离验收横条 ────────────────────────────────────────┐  │
│  ┌────────────────────────┐  │ │ [● Machine QC: PASS] [● Semantic: PASS] [● Copy Gate2: ✓]    │  │
│  │▶ #01 为什么卡在Demo阶段 │  │ │  ┃ HUMAN REVIEW: [待审] [✓ 通过] [✕ 需返工]                  │  │
│  │  04:44 · Light导播     │  │ │  ┃ ☑视觉无遮挡 ☑听感无吃字 ☑切镜自然 ☑文案无错字             │  │
│  │  ● ● ● ○ (四态微型灯)   │  │ └──────────────────────────────────────────────────────────────┘  │
│  └────────────────────────┘  │                                                                  │
│   #02 契约总线防返工          │ ┌──────────────────────────┐ ┌────────────────────────────────┐ │
│   03:18 · Center · ● ● ● ✓   │ │ 视频播放器                │ │ 关键词高亮字幕同步流    [🔍搜] │ │
│   #03 导播误切复核 ⚠️         │ │ (默认 preview.mp4        │ │                                │ │
│   05:02 · Heavy · ● ⚠ ● ○    │ │  [切原画 polished.mp4]    │ │  01:40  其实真正拉开差距的，   │ │
│                              │ │  [1× 1.25× 1.5× 2×])      │ │▶ 01:44  是你的【护城河】不是   │ │
│  [切到「⊞ 封面墙」时左栏可    │ │                          │ │         提示词，而是失败时     │ │
│   横向展开为全批次 3:4/16:9   │ └──────────────────────────┘ │         【只重跑最后一步】。   │ │
│   封面卡片对比画廊！]         │ 章节条: [01 断层████][02 四层隔离][03 结语] (点击直跳)           │ │
│                              │ 切镜轨: [WIDE][FOCUS L ████][⚠重叠退全景][FOCUS R] (点击直跳)   │ │
│                              │ B-roll:       [Cover·本地]        [Split·GitHub实证] (点击直跳)  │ │
│                              │                                                                  │
│                              │ ── 封面与真实渲染帧目检（点击全屏灯箱 + 9:16 平台安全区参考线） ── │
│                              │ [封面 3:4] [封面 16:9] [开场帧] [中段帧] [尾帧] [⚠ 导播预警帧#1]  │
│                              │                                                                  │
│                              │ ── 人类审查批注（支持插入当前时间码） ─────────────────────────── │
│                              │ [+ 插入 01:44] [输入框：写下需返工位置或通过备注...]              │
└──────────────────────────────┴──────────────────────────────────────────────────────────────────┘
```

### 4.3 五大核心模块交互规范

1. **左栏切片列表 + 封面卡画廊双模**：
   - **列表模式**：按 `theme` 折叠分组；每条切片卡片仅显示 4 项高信噪比元素——序号与标题、时长与构图档位胶囊（`Center` / `Light` / `Heavy`）、4 个 `7px` 圆点构成的**四态微灯阵列**（悬停出文字 tooltip），选中态左缘亮起 `3px` 琥珀金竖条。
   - **封面卡画廊模式（Cover Gallery）**：点击筛选栏右侧 `[⊞ 封面墙]`，切换为多列响应式封面画廊，支持切换 `3:4`（小红书/视频号）/ `4:3`（B站）/ `16:9`（YouTube/公众号）三画幅并排展示批次内所有切片封面，卡片底部附切片标题与四态徽章；创作者 3 秒即可横评整批封面的字体大小、人物占比、配色是否统一和谐，点击任意封面卡直接切回该切片的深度验收台。
2. **播放器 + 可点击章节进度条 + 双事件轨（B-roll & 导播切镜）**：
   - **画质切换**：默认挂载轻量 `preview.mp4`（540p，多切片瞬切不卡顿），顶部右上角提供 `[预览 540p | 原画 1080p]` 瞬切按钮（无缝保留当前 `currentTime` 与播放状态！）；内置倍速 `1× / 1.25× / 1.5× / 2×` 及 `Space` / `J/K/L` 键盘控制。
   - **章节进度条（Chapter Scrub Bar）**：紧贴播放器底部，按各章节时长比例分割为带圆角细缝的进度段，当前播放章节用 `--accent` 渐变推进填充，未播章节呈 `--surface-3`；悬停浮现章节完整标题与时间窗，**单击任意章节段直接 `video.currentTime = chapter.start_ms / 1000` 跳转播放**。
   - **导播切镜轨（Camera Track）**：若存在 `camera_plan`，在章节条下渲染一条 `18px` 精简时间轨：
     - `wide` 全景段呈中性暖灰、`focus` 单人特写段按说话人色标（`--spk-0` / `--spk-1`）着色；
     - `review_ranges[]`（画外音/重叠说话/低置信自动退全景预警区）以**朱砂红斜纹高亮块**标出；点击任意预警块直接跳播该时刻，并在下方展示原因（如 `ambiguous_activity · 重叠说话已保守退全景`）。
   - **B-roll 事件轨（B-roll Track）**：若存在 `broll_plan`，在切镜轨下渲染一条 `18px` 轨道，用不同边框样式区分 `Cover`（实心块）/ `Overlay`（描边卡）/ `Split`（双色块），标注来源标签；点击直接跳至该槽位入点前后 `-0.5s` 核验入画是否抢拍、有无黑边或遮脸。
3. **关键词高亮字幕同步滚动区**：
   - 紧邻播放器右侧（竖屏片并排比例堪称完美，彻底消除竖屏播放器留白！）；
   - 解析内嵌的 `segments[]` 与 `quotes[].highlight_keywords[]`，把金句高亮词用暖琥珀底强调渲染；
   - 播放时通过 `timeupdate`（或 150ms 节流）自动高亮当前句并柔和滚动至可视区中上部（用户手动滚动浏览时自动暂停跟随 4 秒，避免抢滚动条）；
   - 点击任意字幕行立即跳播该句；顶部内置即时关键词搜索框，方便快速定位某句台词核验画面。
4. **实拍抽样帧 & 全屏安全区灯箱（Lightbox）**：
   - 横向展示封面图 + `frames/opening.jpg`、`middle.jpg`、`tail.jpg` + `frames/review_*.jpg`（导播预警帧带朱砂角标）；
   - 点击任意图片弹出全屏磨砂灯箱：支持 `←` / `→` 切换前后帧、`Esc` 关闭，以及核心利器——**`[叠加 9:16 平台安全区参考线]` 开关**（用纯 SVG 按抖音/视频号/小红书真实禁区比例绘出顶 `0..160px`、底 `1660..1920px`、右互动栏 `x:940..1080` 半透明红色警戒框，1 秒验出标题/字幕/水印有没有被 App UI 遮挡！）。
5. **四态分离验收操作 & `review_decisions.json` 导出闭环**：
   - **三项只读态**（`machine_qc` / `semantic_review` / `copy_confirmation`）：点击可展开结构化明细气泡（响度实测 `-15.9 LUFS` / `-3.1 dBTP`、BT.709 校验、SHA-256、文案确认证据），绝不允许前端修改其状态。
   - **人类验收态（`human_review`）**：
     - 三态分段按钮：`待审 (pending)` / `✓ 通过 (approved)` / `✕ 需返工 (changes_requested)`；
     - 4 项细目复选框（`visual_clean` 视觉无遮挡、`audio_clean` 听感无吃字、`camera_natural` 切镜自然、`copy_accurate` 文案无错字）；勾选全部 4 项时提示可一键置为「通过」，但**不自动擅自替人勾选**；
     - 批注栏内置 `[+ 插入当前时间码]` 按钮（如自动追加 `[01:44] `），方便精准记录返工点。
   - **零后端持久化与导出**：
     - 每次变更即时写入 `localStorage["talkcut.gate3." + manifest.manifest_sha256]`；
     - 点击右上角「导出 `review_decisions.json`」触发浏览器 `Blob` 下载，并弹出回写命令一键复制条：`pe polish review <project_dir> --import review_decisions.json`。

### 4.4 `review_decisions.json` 精确导出 Schema

```json
{
  "schema_version": "talkcut.review_decisions/v1",
  "manifest_sha256": "aabbccdd...",
  "exported_at": "2026-11-30T01:30:00+08:00",
  "reviewer": "michael",
  "summary": {
    "total": 12,
    "approved": 10,
    "changes_requested": 1,
    "pending": 1
  },
  "decisions": [
    {
      "clip_id": "01_demo_gap",
      "project_id": "20261129-ai-agent-interview",
      "cut_name": "default",
      "final_video_sha256": "99887766...",
      "human_review": "approved",
      "checklist": {
        "visual_clean": true,
        "audio_clean": true,
        "camera_natural": true,
        "copy_accurate": true
      },
      "notes": "整体紧凑，01:44 金句高亮清晰无遮挡。",
      "reviewed_at": "2026-11-30T01:28:14+08:00"
    },
    {
      "clip_id": "03_director_check",
      "project_id": "20261129-ai-agent-interview",
      "cut_name": "topic-03",
      "final_video_sha256": "55443322...",
      "human_review": "changes_requested",
      "checklist": {
        "visual_clean": true,
        "audio_clean": true,
        "camera_natural": false,
        "copy_accurate": true
      },
      "notes": "[00:42] 两人同时笑场切回全景稍晚 0.4s，建议调整 camera_plan.json 第 6 段。",
      "reviewed_at": "2026-11-30T01:29:02+08:00"
    }
  ]
}
```

---

## 5. 界面 4：空镜 Contact Sheet 静帧选片确认页（`video-broll` `broll_contact_sheet.html`）

### 5.1 设计目标与双运行模式适配

严格对齐 `05-skill-video-broll.md`（§6 Contact Sheet & §8.1 `broll_plan.json`）：
- **视觉定位**：像胶片暗房灯箱（Photographic Contact Sheet）+ 导演分镜故事板，共享 `studio-tokens.css` 双主题（默认 Dark Studio，让视频与缩略图色彩保真不受白底晃眼干扰，支持一键切换浅色纸感模式）。
- **合规零盗链铁律**：无论是联机 `--serve`（走 `/media/thumb/<token>`）还是离线单文件（内联压缩 JPEG Base64 3×1 精灵图），**页面内绝不出现任何指向 Pexels / Pixabay / Coverr / Unsplash 的外链 `<img>` URL**。
- **双模式自适应**：通过内嵌 JSON 中的 `capabilities.serve_mode`（`true` / `false`）自动切换能力——联机态启用原句音频试听、关键词实时重搜（`POST /api/research`）、本地素材路径挂载（`POST /api/upload-local`）与原子锁版（`POST /confirm`）；离线态全部平滑降级为单文件自包含选片 + 导出锁定版 `broll_plan.json`。

### 5.2 页面布局拓扑（故事板卡片流）

```text
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│ GLOBAL DASHBOARD (58px, sticky)                                                                 │
│  空镜选片 Contact Sheet · 9:16 竖屏 · 01:32                                                      │
│  [11 槽启用 · 覆盖率 34.2% █████░░ / 40%]  [本地 4 · 在线 3 · 实证 2 · 图解 2]  [预计下载 ~48MB]  │
│                                                  [全选Top-1] [仅保离线源] [☀] [✓ 确认锁定方案]   │
├─────────────────────────────────────────────────────────────────────────────────────────────────┤
│ STORYBOARD STREAM (max-width: 1260px 居中，每槽位一张横向分镜大卡)                                  │
│                                                                                                 │
│ ┌─ SLOT #01 · br_001 · 00:14.28 → 00:17.68 (3.40s) · 冷却间隔 14.3s ✓ ─────── [✕ 跳过本槽] ────┐ │
│ │ LEFT · 语境与构图控制 (34%)               │ RIGHT · Top-3 候选素材横排对比 (66%)              │ │
│ │                                          │                                                   │ │
│ │ “我们直接用本地模型在电脑上               │  ┌─────────────┐ ┌─────────────┐ ┌─────────────┐  │ │
│ │  【敲代码】跑通了整条链路。”              │  │ [✓ 已选]    │ │             │ │             │  │ │
│ │  🔒 触发词锁死 >= 14.28s  [▶ 听本句]      │  │ 15%|50%|85% │ │ 15%|50%|85% │ │ 15%|50%|85% │  │ │
│ │                                          │  │ (悬停3帧轮播)│ │ (悬停3帧轮播)│ │ (悬停3帧轮播)│  │ │
│ │ 入点偏移 (+0.00s): ├●─────────┤          │  │ 1080×1920 8s│ │ 1080×1920 6s│ │ 1920×1080 ⚠│  │ │
│ │ 展示时长 (3.40s):  ├────●─────┤ (2–6s)   │  │ [本地库] 89分│ │ [Pexels] 4.5│ │ [Pixabay]3.9│  │ │
│ │                                          │  │ ████ 相关/净 │ │ ███░ 相关/净 │ │ ███░ 裁切42%│  │ │
│ │ 铺放模式:                                 │  │ “暗调手部敲  │ │ “夜光键盘   │ │ “横屏需模糊  │  │ │
│ │ [ Cover全屏 ] [ Overlay ] [ Split分屏 ]   │  │  代码特写”   │ │  极客氛围”  │ │  垫底或切卡” │  │ │
│ │                                          │  └─────────────┘ └─────────────┘ └─────────────┘  │ │
│ │ ┌──────┐  SVG 实时安全区示意              │                                                   │ │
│ │ │ 禁区 │  ■ 平台禁区  ■ 人脸安全盒        │  动作条: [↻ 换一批 / 改关键词重搜]                 │ │
│ │ │ [脸] │  ■ 空镜落点 (IoU=0 ✓)           │          [📊 转为图解卡] [📁 指定本地文件]          │ │
│ │ │ 字幕 │                                 │                                                   │ │
│ │ └──────┘                                 │                                                   │ │
│ └──────────────────────────────────────────┴───────────────────────────────────────────────────┘ │
│                                                                                                 │
│ ┌─ SLOT #02 · br_002 · 已跳过（00:28.60 · 触发词「GitHub」）─────────────────── [↺ 恢复本槽] ──┐ │
│ └───────────────────────────────────────────────────────────────────────────────────────────────┘ │
│                                                                                                 │
├─────────────────────────────────────────────────────────────────────────────────────────────────┤
│ FLOATING LOCK DOCK (吸底毛玻璃浮岛)                                                              │
│  已锁定 10/11 槽 · 覆盖率 31.8% · 预计高清下载 34 MB (本地/实证/图解免下载)   [✓ 确认锁定并导出]  │
└─────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 5.3 核心组件与交互规格

1. **左区：口播语境、硬时间护栏与实时安全区示意**
   - **口播原句高亮**：`trigger_word` 以琥珀金实底黑字胶囊突出显示，并在其下方以等宽字体锁死标注 `🔒 触发词锁死 >= 00:14.28`；若来自外部 SRT 估算模式（`timing_precision == "srt_estimated"`），自动追加柔灰小标 `SRT 插值 +120ms 防抢拍`。
   - **时间双滑块（前端+后端双重硬校验）**：
     - **入点滑块**：`min` 硬锁为 `trigger_start_ms`（视觉与逻辑均绝不允许向左拖越触发词防抢拍！），`max` 为 `min(trigger_start_ms + 1500, segment_end_ms - 2000)`；
     - **时长滑块**：硬限制 `2.0s – 6.0s`（步进 `0.1s`）；调整时实时重算与相邻槽位的冷却间隔，若 `< 6.0s` 自动把间隔指示灯转为灼橙告警 `间隔 4.2s ⚠ 偏密`。
   - **铺放模式三选一胶囊（`Cover` / `Overlay` / `Split`）**：
     - 切换模式时立即重新计算当前候选素材的裁切损失 `crop_loss`（若横屏素材用于竖屏 `Cover` 且裁切 `> 35%`，弹出轻量建议条「裁切损失 42%，建议切 `Overlay` / `Split` 或启用模糊垫底」）；
     - 同步驱动下方 **96px 高 SVG 迷你画幅安全区预览图**：精确按画幅比例（`9:16` 或 `16:9`）画出 4 层矩形——顶部/底部/右侧平台 UI 禁区（斜纹灰）、人脸安全盒 `face_safe_box_norm`（翠玉绿虚框）、底部字幕区（细虚线）、以及当前空镜落点 `rect_norm`（琥珀金实线框，并实时校验 `IoU_face == 0 ✓`）。
2. **右区：Top-3 候选素材卡片与悬停三帧轮播**
   - **纯 CSS/JS 首中尾 3 帧轮播（Zero-Lag Scrub Preview）**：
     - 每个视频候选均对应 `05-skill-video-broll.md` 生成的 3×1 精灵图（`15% / 50% / 85%` 横拼 `_strip.jpg`）；
     - 预览窗设定 `background-size: 300% 100%`：默认静止停在 **50% 中间代表帧**（`background-position: 50% 0`）；
     - **鼠标悬停（或聚焦）时**：启动轻量 `650ms` 循环步进 `0% (15%帧) → 50% (50%帧) → 100% (85%帧)`，底部 3 格进度指示点同步点亮，左上角浮出极小等宽角标 `15%` / `50%` / `85%`，零网络请求呈现流畅伪动图选片体验；鼠标横向在预览图上滑动时也可直接按左/中/右三区手动刮擦看帧！
     - 本地视频在 `--serve` 模式下点击预览窗右下角播放图标，可原地切换静音 `<video src="/media/preview/<token>" autoplay muted loop>` 播放实片；Unsplash 静图角标显示 `KenBurns 1.0→1.12×` 动效标识。
   - **6 类来源徽章（清晰视觉分层）**：
     - `本地私房库`（`--ok-soft` / `--ok`，免下载零耗流量）；
     - `团队共享库`（`--info-soft` / `--ok`，标注挂载名如 `team-supermind`）；
     - `Pexels` / `Pixabay` / `Coverr` / `Unsplash`（按源差异化微色标，带预计下载体积如 `~12MB` 与许可证缩写）；
     - `Playwright 实证`（`--accent-soft` / `--accent`，附带域名胶囊如 `github.com` 与截图/滚动录屏类型 `url-shot` / `url-scroll` / `term-card`）；
     - `图解卡片`（`--retake-soft` / `--ink-1`，展示 `bulletList` / `card` / `counter` / `equation` / `hudPanel` 渲染静帧预览）。
   - **VLM 四维质量评分展示**：
     - 卡片中段展示综合分（如 `4.6 / 5.0` 或本地重排 `89.4`）+ 4 条 `3px` 高极细微缩进度条（`相关` / `干净` / `避脸` / `色调`）+ 1 行截断中文评语（悬停看全文）；
     - 若离线跳过 VLM 复审（`vlm_unverified`），显式挂灼橙警示胶囊 `未经 VLM 复审 · 请人工目检`。
   - **候选卡底栏四大快捷动作**：
     - **「选中」**：单击候选卡任意处即可单选激活（琥珀金 `2px` 边框 + 右上角实心勾选徽章）；
     - **「换一批 / 改词重搜」**：点击展开紧凑行内检索条（预填当前 `primary_action` 英文视觉词，支持输入中文自动转译或手写英文动作词，可选勾选来源 `本地/Pexels/Pixabay/Coverr/Unsplash`）；`--serve` 模式调用 `POST /api/research` 实时刷新该槽 Top-3（带骨架屏加载态，绝不刷新整页）；离线模式保存为 `research_note` 随 JSON 导出供回传重搜；
     - **「转为图解卡」**：当实拍空镜都不合适时，一键切换该槽为抽象 `graphic` 图解卡（可选模板 `card / bulletList / counter`）；
     - **「指定本地文件」**：`--serve` 模式打开行内输入框/文件选择器，调用 `POST /api/upload-local` 挂载本机已有截图或视频片段；
     - **「跳过本槽」**：收折为紧凑单行（`enabled = false`），不破坏槽位数据，随时一键恢复。
   - **合规门禁异常态（`blocked_by_gate`）**：
     - 当 Playwright 遇到登录墙 / CAPTCHA / HTTP 403/429 时，槽位右区渲染清晰的暖红提示卡：`该目标网页存在人机验证或登录墙（已按合规红线中止抓取）`，直接提供两个合法替代按钮：`[📁 挂载我手动截好的图]` 与 `[📊 改用数据/概念图解卡]`。
3. **全局快捷操作与锁定导出**：
   - 顶部提供「全部采用 Top-1」与「仅保离线源（自动跳过需外网下载的 Stock 槽位，0MB 下载）」两个一键效率按钮；
   - 点击吸底栏「✓ 确认锁定方案」：
     - 校验每个 `enabled == true` 槽位均已选定有效候选且满足 `start_ms >= trigger_start_ms` 与 `2000 <= duration_ms <= 6000`；
     - `--serve` 模式提交 `POST /confirm` 将 `status: "locked"` 原子落盘回 `broll_plan.json`，页面显示翠绿确认态「方案已锁定，终端正在下载高清原片并飞轮沉淀本地库…」；
     - 离线模式下载锁定版 `broll_plan.json` 并展示回写命令一键复制条：`pe broll lock <project_id> --from broll_plan.json`。

---

## 6. 跨页面共享架构、前端重构文件树与验收清单

### 6.1 零构建链单一真相源共享架构

为了同时满足「**4 个界面视觉 100% 统一**」与「**零 npm / 零构建工具 / 离线单文件即开**」，采用如下共享模式：

```text
src/cutpoint_lab/
├── studio/
│   └── static/
│       ├── studio-tokens.css          # [单一真相源] 双主题 CSS Variables + 排版 + 徽章 + 键帽
│       ├── studio-base.css            # Paper Edit Studio 布局与组件样式（@import 仅此一份或双 <link>）
│       ├── icons.js                   # 1.5px 线性内联 SVG 图标集（零 Emoji，零外链）
│       ├── theme.js                   # 暗/亮主题切换器（localStorage["talkcut.theme"]）
│       ├── index.html                 # 重构后的三栏自适应剪辑台骨架
│       ├── main.js                    # 启动入口与模块装配
│       ├── shared.js                  # 全局状态 + API 封装 + Toast 通知系统
│       ├── history.js                 # [新] 100 步命令快照撤销/重做栈（Cmd+Z / Cmd+Shift+Z）
│       ├── hotkeys.js                 # [新] 剪辑师快捷键分发引擎（Space/JKL/[]/X/P/,./?）+ ? 浮层
│       ├── nav.js                     # [新] 左栏：项目库、章节大纲、说话人过滤与改名、状态筛选
│       ├── flow.js                    # [重构 rows.js] 连续词级纸面精剪流、划选、Shift跨词、重读折叠、接缝标尺
│       ├── seam_inspector.js          # [重构 trim.js] 右栏常驻双段接缝波形微调器（±20ms + 预卷 ±1.5s）
│       ├── player.js                  # [升级] 成片/原片 + 1.0–1.5× 语速预览 + J/K/L 穿梭 + 接缝跳播
│       ├── semantic_bar.js            # [新] 语义反审吸顶警告浮条与抽屉处置
│       ├── asr_panel.js               # [新] 云端/本地双模 ASR 切换、模型状态与热词管理
│       ├── export_polish.js           # [升级 exporter.js] 声学/压实/语速导出 + QA 状态灯 + 一键送入 Polish
│       ├── ai.js / cuts.js / budget.js / topics.js / quotes.js / quality.js / fillersweep.js / feedback.js / version.js
├── paper_edit/
│   └── review_html.py                 # 读取 studio-tokens.css 内联注入；生成界面 2（TalkCut 确认页）
├── polish/
│   └── review_dashboard.py            # 读取 studio-tokens.css 内联注入；生成界面 3（Gate 3 离线看板）
└── plugins/broll_engine/
    └── contact_sheet.py               # 读取 studio-tokens.css 内联注入；生成界面 4（Contact Sheet）
```

> **内联工具函数约定**：在 `src/cutpoint_lab/studio/theme_assets.py`（纯 stdlib，~30 行）暴露 `load_studio_tokens_css() -> str` 与 `load_svg_sprite() -> str`，供 `review_html.py`、`review_dashboard.py` 与 `contact_sheet.py` 直接读取 `studio-tokens.css` 与共用 SVG Symbol 内联到单文件 HTML 中，彻底消除 4 处手抄 CSS 导致的主题漂移。

### 6.2 需同步给后端团队的 API & 数据契约总表

| 归属模块 | 接口 / 文件契约 | 改动类型 | UI 消费方 |
|---|---|---|---|
| `studio/server.py` | `GET/PUT /api/settings/asr` | 新增 | Studio 顶栏 ASR 徽章 & 双模切换面板 |
| `studio/server.py` | `POST /api/projects/{id}/retranscribe` | 扩展 body（`asr_mode/local_engine/local_model/diarize`） | Studio 双模重转写 |
| `studio/server.py` | `GET/PUT /api/projects/{id}/speakers` | 新增 | Studio 左栏说话人统计、过滤与改名 |
| `studio/server.py` | `POST /api/projects/{id}/retake-align` & `GET .../retake-report` | 新增 | Studio 多遍重读折叠对比视图 |
| `studio/server.py` | `POST/GET /api/projects/{id}/semantic-review` & `POST .../items/{id}` | 新增 | Studio 语义反审警告浮条与抽屉 |
| `studio/server.py` | `POST /api/projects/{id}/plan` | 扩展 body（`pacing.speed`, `gap_compact`）与响应 `plan.cuts[]` | Studio 语速联动、死气压实、`[`/`]` 跳接缝、常驻接缝微调器 |
| `studio/server.py` | `POST /api/projects/{id}/export` & `GET/POST /api/projects/{id}/qa` | 扩展导出参数 + 新增 QA 查询/重跑 | Studio 响度/回检状态灯与吃字接缝定位 |
| `studio/server.py` | `GET /api/brands` & `POST/GET /api/projects/{id}/polish/handoff\|status` | 新增 | Studio 一键送入 `video-polish` 包装 |
| `studio/server.py` | `GET /api/projects/{id}/editor` | 向后兼容新增 `speakers` / `retake_clusters` / `semantic_review` / `qa_summary` | Studio 首屏单次加载 |
| `cli.py` + `review_html.py` | `_ReviewConfirmationServer` 新增 `GET /media/source`（Range）与 `POST /open-studio`；`review-data` 注入 `semantic_items` / `retake_clusters` / `media_url` | 扩展 | 界面 2 TalkCut 确认页单句试听、反审捞回、切完整 Studio |
| `polish/review_dashboard.py` | 消费 `polish_manifest.json` + `camera_plan.json` + `broll_plan.json` + `handoff.json`，支持 `--import review_decisions.json`（`talkcut.review_decisions/v1`） | 新建 | 界面 3 Gate 3 零服务离线看板 |
| `plugins/broll_engine/contact_sheet.py` | 联机提供 `/media/thumb/*`、`/media/preview/*`、`POST /api/research`、`POST /api/upload-local`、`POST /confirm`；离线内联 3×1 Base64 精灵图 | 新建 | 界面 4 Contact Sheet 选片确认页 |

### 6.3 视觉质量与交互验收标准（Playwright 自动化 + 人工目检清单）

| 验收维度 | 验收硬指标 |
|---|---|
| **零外链离线验证** | 在浏览器断网（Playwright `context.setOffline(true)`）下打开全部 4 个界面，Console 0 报错、Network 0 个外部 HTTP 请求（无 Google Fonts / CDN / 外链缩略图） |
| **双主题可读性** | `data-theme="dark"` 与 `data-theme="light"` 均无文字隐身、无按钮白字白底、时间码全部具备 `tabular-nums` 且播放跳动宽度误差 `0px` |
| **Studio 核心交互** | 连续词级流渲染 1000+ 句首屏 `< 120ms`；鼠标拖拽跨 6 个词松手弹出微菜单并按 `X` 删词；`Cmd+Z` / `Cmd+Shift+Z` 精确还原；`]` 跳下一接缝并自动预卷 `-1.2s` 试听；接缝微调器点击 `+20ms` 更新偏移并刷新波形；`?` 浮层正常开关 |
| **Review 确认页闭环** | 顶部统计条实时随捞回/删词更新时长与压缩率；`--serve` 模式点击小喇叭触发 `206` 音频播完自动停；语义反审高亮句点击「一键捞回」即时移除告警角标；点「确认锁版」成功回写 `edl.json` |
| **Gate 3 看板硬红线** | 初始加载时 `human_review` 永远为 `pending`（绝不被脚本预勾）；刷新页面后从 `localStorage` 完整恢复勾选与批注；点击章节条/切镜预警/B-roll 轨/字幕行均精准跳转 `video.currentTime`；灯箱安全区参考线开关正常；导出的 `review_decisions.json` 通过 Schema 校验 |
| **Contact Sheet 防翻车闸门** | 悬停候选卡触发 15%→50%→85% 三帧轮播；入点滑块严格无法小于 `trigger_start_ms`；切 `Cover/Overlay/Split` 时 SVG 安全区图实时更新；无任何外链图；锁定导出合法 `broll_plan.json`（`status="locked"`） |
