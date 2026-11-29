# 微信生态「AI 视频剪辑」技能与开源项目调研（2026-09 ～ 2026-11）

> 调研窗口：2026-11-03
> 数据源：CimiData 微信公众号搜索（13 次检索）+ 豆包搜索 custom 版（4 次检索）+ 6 篇原文逐字核对（`wx_plain.py` 直连 `#js_content`）+ GitHub 仓库 README
> 口径说明：本文只统计**微信公众号 + 公开 GitHub**可验证的内容。未在公众号发文、仅在小红书/X 传播的项目不在覆盖范围。

---

## 0. 一句话结论

最近两个月的重心已经不在「一句话生成视频」，而在**「一句话剪真素材」**。

热度最高的三样东西，全都不是视频模型：

1. **coding agent + ffmpeg 的素材剪辑 skill** —— `video-use`（browser-use 团队）、`OpenChatCut`（AGPL 开源、69 个内置技能）这一系；
2. **中文口播精剪 skill 的集体开源** —— 10 月下旬一周内至少 5 位博主同时放出（李宽、老张、袁六伟、灵军、程峰）；
3. **代码渲染类** —— `guizang-product-video-skill`（归藏）、`Anatomy`（卡兹克实测）、`huashu-art-motion`、`HyperFrames`。

微信侧的爆发窗口非常集中：**10 月 14 日 — 11 月 3 日**。在此之前（7—9 月）是项目出圈期，10 月中下旬才是「博主工作流 + 教程」的集中投放期。

---

## 1. 时间线：这三个月发生了什么

| 时间 | 事件 | 意义 |
|---|---|---|
| 2026-07 上旬 | `video-use` 开源，3 天内 15k star | 「coding agent 剪视频」首次跑通，FFmpeg 被封装成 skill |
| 2026-07 中旬 | `OpenChatCut` / `ChatCut` 出圈 | 对话式剪辑 + **真实多轨时间线**，AI 改完人还能接着改 |
| 2026-08 | 22 个 Skill 组成的 B-roll 工作流；55 个 AI 视频 skill 开源 | 从「单点工具」转向「技能矩阵」 |
| 2026-09-19 | 归藏开源 `guizang-product-video-skill` | 代码渲染路线成熟：不依赖任何视频生成 API |
| 2026-10-09 | 《做视频必备的 12 个 Agent Skill》 | 第一批**分类地图**出现 |
| 2026-10-14 | 豆包自动剪视频出圈（阿枫科技等） | 大厂产品跟进，非技术用户入场 |
| 2026-10-15 | 卡兹克实测 `Anatomy` | 科普动画路线：物体本身即解释 |
| 2026-10-23 | 手工川深圳 Workshop 招募（1980 元/8 席） | 工作流开始被当作课程商品 |
| 2026-10-26~27 | 剪映接入 ChatGPT 官方插件（多号同日刷屏） | 「剪辑工种是否消失」成为公共话题 |
| 2026-10-28~31 | 口播剪辑 skill 集中开源（李宽/老张/袁六伟/灵军） | 中文口播场景被彻底工具化 |
| 2026-11-02~03 | `Concat` 开源（对标剪映/CapCut）、剪映 11.8 内测 | 替代品和原厂在同一天更新 |

---

## 2. 核心：这些问题到底怎么分类

业界目前有**三种互相正交的分法**，混着用就乱了。分开看才清楚。

### 分法 A：按「画面从哪来」—— 二分法（手工川，最通用）

这是他 10/23 Workshop 的课程骨架，也是唯一一个被写成「十支案例、两类片子」的完整分法：

| 类型 | 画面来源 | AI 干什么 | 代表作品 |
|---|---|---|---|
| **真人向** | 实拍、录屏、访谈、Vlog | 剪辑、字幕、包装 | 《如何快速上手 DeepSeek Harness》、两支人物访谈、冈仁波齐转山、梅西混剪 |
| **生成向** | AI 生成 或 AI 写代码画 | 从零造画面 | 2D 动画《字里中国》、3D 动画《如何打造一款特斯拉》、宣传片《如何用 AI 制作视频》 |

两类片子的**工具链、流程、人的介入点完全不同**，混着讲必然乱。

### 分法 B：按「解决什么剪辑问题」—— 五类问题域（本文主张）

这是从 40+ 篇公众号文章归纳出的实操分类，按用户最朴素的那句「我到底想干嘛」切分：

#### A 类｜素材精剪（有真素材，要变短变干净）

| 子类 | 解决的问题 | 代表项目 |
|---|---|---|
| **A1 口播去口误/气口** | 嗯啊、重复、说错重来、长停顿 | `chengfeng-videocut-skills`（19 分钟片识别 600+ 处问题）、`talking-head-video-editor`（李宽）、`review-to-edit`（老张）、`video-edit-skill`（本地 whisper 不上云） |
| **A2 长剪短 / 高光拆条** | 播客、直播回放、课程切条 | `opus-skills`（OpusClip，云端 API）、`video-recap-skills`（zenstory，中文解说，约 1 元/条）、`youtube-clipper`（归藏） |
| **A3 批量混剪 / 矩阵量产** | 一条文案出 N 条不同版本 | 剪映图文成片 + AI 分镜预制双链路（单条 90min → 15min）、`gzh2video` + `jianying-auto-edit` |
| **A4 对话式时间线编辑** | 不想学软件，直接说「把第 2 段停顿删掉」 | `OpenChatCut`（69 个内置技能、87 特效/42 转场、AGPL）、`video-use`（browser-use，近 3 万 star）、`jianying-editor-skill`（搭进剪映时间轴） |

#### B 类｜包装增强（片子已经有了，往上叠东西）

| 子类 | 解决的问题 | 代表项目 |
|---|---|---|
| **B1 字幕/配音/动效** | 加字幕、换音色、动态文字、数据展示 | `video-talkcraft`（口播动效库）、Seed-TTS / Lyria 类配音配乐链路 |
| **B2 视频包装 skill** | 片头片尾、转场、品牌动效 | 归藏 10/14 预告「视频包装 skill」（**尚未发布**） |
| **B3 套模板出剪映草稿** | 让 skill 学会「我的剪辑样式」 | 老三 10/19《让 skill 学会我的剪辑样式！自动套用模板生成剪映草稿》 |

#### C 类｜无素材生成（画面由 AI 造）

| 子类 | 解决的问题 | 代表项目 |
|---|---|---|
| **C1 代码渲染通用框架** | 写 HTML/React 渲染成视频，确定性可编辑 | `HyperFrames`（HeyGen 开源，HTML+CSS+GSAP 本地渲染）、`remotion-dev/skills`（商用需看 license）、`video-shotcraft`（导出剪映工程） |
| **C2 机制/原理动画** | 把抽象原理做成能转、能拆的装置 | `Anatomy`（wheresryan22/anatomy，"The object is the explanation"） |
| **C3 产品宣传片** | 读代码库，用真实组件做更新片 | `guizang-product-video-skill`（op7418，React 组件真接入 + Python 合成配乐） |
| **C4 短剧/漫剧/故事动画** | 剧本→分镜→图片→视频→成片流水线 | 上美影风短剧 skill、`ai-promo-video-maker`、多套「AI 短剧 skill 全流程」 |

#### D 类｜上下游工具层（不算「剪辑」，但缺了跑不动）

| 子类 | 解决的问题 | 代表项目 |
|---|---|---|
| **D1 拉片/复刻** | 逆向爆款结构，学别人的剪法 | 拉片 skill（零 API key 本地跑，命令行工作流）、`viral-video-decomposer` |
| **D2 通用批处理** | 转比例、去静音、统一响度、批量导出 | `ffmpeg-skill`（40+ 工具、本地、无需 key） |
| **D3 转写/字幕基础层** | 词级时间戳，一切精剪的地基 | 本地 Whisper 系 vs 云端 ElevenLabs/火山（**直接决定隐私和成本**） |

#### E 类｜编排与自动化（跨环节）

不是剪某一刀，而是「不让流程断掉」。代表：卡兹克 11/2 公开的四层 Agent 系统（`rules.json` 自动化中台 → MacMini 上的 Agent 执行 → CI 中台 → 飞书决策），核心是**取消「人主动找 AI」这个动作，改成事件触发**。

### 分法 C：按「交付物」—— 决定你后续能不能改

这个维度在中文讨论里最被忽略，但最影响实际体验：

| 交付形态 | 代表 | 后果 |
|---|---|---|
| **直接出 MP4** | 多数「一键成片」工具、视频模型 | 不满意只能重跑，无法局部修改 |
| **出可编辑时间线/工程** | `OpenChatCut`、`video-use`、`review-to-edit`、`HyperFrames`、`guizang` | AI 改一百刀也能一次撤销；人可接着手改 |
| **出剪映草稿** | `jianying-editor-skill`、`video-recap-skills`、`video-shotcraft`、`review-to-edit` | 借用剪映的 UI 和模板，但受版本限制（自动导出只认剪映 5.9 及以下） |

归藏的判断值得引用：「生成一段视频不满意，只能重新生成碰运气；代码渲染的视频可以精确改第三段标题、音乐结尾延长两秒。」

### 分法 D：权威第三方分类（可作交叉验证）

`awesome-claude-video-skills`（GitHub: zhuyansen，收录 409 个仓库）用的 10 分类：

| 分类 | 数量 | 代表 |
|---|---:|---|
| Frameworks & toolkits | 71 | `hyperframes`、`remotion-dev/skills`、`OpenMontage` |
| Promo & demos | 77 | `onetake`、`motion-video-kit`、`guizang-product-video-skill` |
| Explainers | 71 | `vox-director`、`manim_skill`、`explainroo`、`MathLens` |
| Editing | 52 | `OpenChatCut`、`baocut`、`FireRed-OpenStoryline` |
| Shorts & social | 51 | `papercut-explainer` |
| Motion graphics | 26 | `gbro-collage-broll` |
| Stories & animation | 25 | `motion-video-skill` |
| Music videos | 17 | `music-mv` |
| Scripts & learning | 10 | `viral-video-decomposer` |
| Avatars | 9 | `kanvis-video` |

**注意它的实测结论**：不带任何 skill 的 Claude Code 也能在 4.4 分钟内完成一条简单推广片并通过全部检查。skill 的真正价值只在「独特观感 / 特定工作流 / 需要剪真实素材」三种情况。

---

## 3. 博主盘点：谁在做什么，做到哪一步

### 手工川（Lovstudio 创始人）

**不是「做 skill 的」，是「做片子的 + 把工作流产品化的」。**

- 2026 年 8—10 月做了 21 支 AI 片，覆盖口播、人物访谈、旅行 Vlog、2D/3D 动画。
- 10/21 发布 4 分 16 秒《如何用 AI 制作视频》，全链路 AI：调研核查（Claude Code 多子代理并行）→ 写稿（Opus 5.5）→ 配音（火山 Seed-TTS 2.0）→ 配乐（Google Lyria 3 Pro）→ 写实镜头（Veo 3.1）→ 剪辑动画合成（Remotion，代码由 Claude Code 写）。
- 片尾数据：**130 个 AI 代理、5,712 次工具调用、镜头与配乐按标价约 22 美元**（不含配音和 Claude 用量）。
- 两条硬规矩值得抄：**原始素材只读，不在上面直接改**；**配乐放最后**，等画面/对白/字幕锁定再铺一条连贯音乐。
- 10/24-25 深圳 Workshop（1980 元/人，每场 8 席），课程结构就是「上午看懂两类片子 → 下午生成镜头/写代码做动画/剪辑成片 → 傍晚路演点评」。
- **他提到流程已沉淀成 Agent Skill，但文中未给公开链接。**

### 归藏（歸藏的 AI 工具箱）

- 9/19 开源 `guizang-product-video-skill`（github.com/op7418/guizang-product-video-skill）。
- 技术关键：纯前端代码渲染（React 组件 + 时间轴），配乐是 **Python 波形合成**（正弦波叠加 + 和弦/节拍编排），11 种预制音效绑定动作节点，带 **sidechain ducking**（音效响起时配乐 40ms 内降 3-6 dB）。
- 组件是**真接入**：import 你代码库里的 React/Vue/Svelte 组件，加载 CSS 主题，用 Playwright 渲染，展开/选中/加载态由原组件 props 驱动，不是假动画。
- 三个案例：CodePilot（自家）、CraftAgent（开源 Agent 框架，自动识别出 Craft 紫色品牌色）、T3 Code（一次成型未调整）。
- **10/14 微博预告还有两个没发：「口播视频字幕生成和剪辑 skill」「视频包装 skill」。** 这是后续最值得盯的两个。

### 卡兹克（数字生命卡兹克）

- 10/15 实测开源 skill `Anatomy`（github.com/wheresryan22/anatomy），核心理念 "The object is the explanation"。
- **他的增量不是用这个 skill，而是改造它**：纯动画看不懂零件作用 → 让 Agent 在动画基础上直接生成带讲解、带配音的科普视频，一轮直出。
- 成本数据（可直接引用）：**5 分钟视频 ≈ 200 美元/月 Claude Max 会员周额度的 1%**；Opus 5.5 开 Ultra 强度，**耗时约 1.5 小时**。Sonnet 5.5 高推理强度做自学用途够用。
- 他明确指出的两个局限：① 只能画「有机制」的东西，讲制度/文化/情绪无效；② 精细结构不等于讲得懂，没基础的人看动画还是懵。
- 11/2 另文公开了他的**四层全自动 Agent 系统**：`rules.json` 自动化中台（事件触发派单）→ 本地 MacMini 跑 Agent → CI 中台 → 飞书决策。核心信条：「只要还得靠人按开始键，你就还是个监工」。

### 大聪明

**在微信公众号范围内没有检索到。** 关键字「大聪明」命中的全是网络流行语释义、西虹市首富角色、以及 2026-05 一篇《「大聪明」和他的 AGI Bar》——与该博主是否做过视频剪辑工作流无关。

可能的三种情况：① 名字记混了（比如「大聪明」实为某博主的号名变体）；② 他只在 X / B 站 / 小红书发，不发公众号；③ 号名里带「大聪明」但主体是别的词。**这一项需要你确认一下具体账号，我再补查。**

---

## 4. 开源项目清单（可操作级）

| 项目 | 作者/组织 | 解决什么 | 交付物 | 位置 | 备注 |
|---|---|---|---|---|---|
| `video-use` | browser-use | 丢素材文件夹，对话出片 | MP4 + 可改工程 | 转写走 ElevenLabs（上云） | 7 月 15k → 10 月近 3 万 star，fork 3.4k+ |
| `OpenChatCut` | Oxsline | 对话式多轨时间线编辑 | 可编辑工程 | 本地优先 | AGPL-3.0，v0.2.17，2.8k star，69 内置技能 |
| `guizang-product-video-skill` | 归藏 (op7418) | 读代码库做产品宣传片 | 视频工程（可改） | 本地 | 不依赖视频生成 API，成本极低 |
| `Anatomy` | wheresryan22 | 原理/机制交互动画 | HTML + 视频 | 本地 | 作者刻意做慢：细节需要时间 |
| `chengfeng-videocut-skills` | Agentchengfeng | 中文口播去口误 | MP4 + 网页审核页 | 本地 | 19 分钟片识别 600+ 处；需火山 API key |
| `talking-head-video-editor` | 李宽 (wideplum) | 按句剪口播，波形校准切点 | MP4 | 本地 | 需 FFmpeg/FFprobe/Whisper CLI |
| `review-to-edit` | 老张 (zhanglinleo1-maker) | 先理解经历再剪，六阶段协作 | 可编辑工程 | 本地 | 配「映记」素材回顾 App；含图文创作规则 |
| `jianying-editor-skill` | luoluoluo22 | 大白话→剪映时间轴 | 剪映草稿 | 本地 | 需 Playwright Chromium；只认剪映 ≤5.9 自动导出 |
| `huashu-art-motion` | alchaincyf | 30+ 艺术风格 + 9 种解说语法 | MP4 | 本地 | 中文，梵高/包豪斯/3b1b 风格；依赖较重 |
| `HyperFrames` | HeyGen | HTML+CSS+GSAP 写视频 | MP4 | 本地 | 开源，本地渲染不扣积分 |
| `remotion-dev/skills` | Remotion 官方 | React 写视频底座 | MP4 | 本地 | 商用看 license |
| `video-shotcraft` | Vincentwei1021 | 产品宣传片 | 剪映工程 | 本地 | 中文作者 |
| `ffmpeg-skill` | kajisho5 | 转比例/去静音/统一响度/交付检查 | 文件批处理 | 本地 | 40+ 工具，无需 key，最该常备 |
| `video-recap-skills` | zenstory | 影视/短剧中文解说 | 剪映草稿 | 本地+云 | 作者自述约 1 元/条 |
| `opus-skills` | opus-pro | 长视频切高光+排期发布 | MP4 | 云端 API | 有成本与隐私问题 |
| `awesome-claude-video-skills` | zhuyansen | 409 个项目的分类地图 + 安全评级 | 索引 | — | SAFE/CAUTION 两级，无细则公开 |

**安装通用句式**（虹安总结，实用）：
> 「按 README 安装这个 skill，检查 ffmpeg 和 node 是否就绪，然后用我这个文件夹里的素材做一条 60 秒竖屏，先出预览不要直接导出。」

---

## 5. 三条技术路线的分野（最重要的判断）

| 维度 | 路线一：Agent 操作真实时间线 | 路线二：代码渲染 | 路线三：视频模型生成 |
|---|---|---|---|
| 代表 | `video-use`、`OpenChatCut`、剪映系 skill | `HyperFrames`、`guizang`、`Anatomy`、`huashu` | Seedance、Veo 3.1、可灵、即梦 |
| 输入 | 真实素材 | 代码 + 设计系统 + 数据 | 提示词 |
| 确定性 | 高（切点可精确到词） | 极高（改哪行改哪行） | 低（重跑即换一条） |
| 可编辑性 | 高（时间线保留） | 极高（就是源码） | 无 |
| 成本结构 | 转写 token + LLM 调用 | 几乎只有 LLM token | 按秒计费，返工即白烧 |
| 擅长 | 口播、访谈、Vlog、长剪短 | 宣传片、图表、原理动画、数据可视化 | 实拍感镜头、氛围、人物 |
| 死穴 | 需要素材本身有信息量 | 画不出「真实世界」的质感 | 无法精确修改、无法控节奏 |

**趋势判断**（归藏原话的延伸）：两条路线正在融合。现实中的成熟工作流已经变成三者混用 —— 实拍 + 生成镜头补位 + 代码做动画包装，最后在时间线上合成。手工川那支 4 分 16 秒的片子就是完整样本。

---

## 6. 对本项目（Paper Edit Studio / talkcut）的启示

本项目当前做的事（词级时间戳 → AI 选段 → 修订对照 → 导出），位置在 **A1 与 A2 的交叉点**，且有一个别人没做的差异点：**「修订对照」是 Markdown 划线文件，先审再导出**。

需要区分两个发布形态，它们在这次调研里的坐标不同：

| 形态 | 对标谁 | 位置 |
|---|---|---|
| **Paper Edit Studio**（网页版全功能） | `OpenChatCut`（对话式 + 可编辑时间线） | A4，但比它多了人工审阅环节 |
| **talkcut**（CLI-only，agent 无 UI 驱动） | `video-use`、`talking-head-video-editor` | A1，纯口播精剪 |

talkcut 的 CLI-only 定位在这次调研里其实是个**空位**：现有中文口播 skill 大都带 GUI 审核页（李宽有波形界面、老张有六阶段对话），agent 无法在无人值守下跑完；而 `video-use` 走纯对话但依赖 ElevenLabs 上云。**「本地 Whisper + 纯 CLI + 可审阅的 selection.json」这个组合目前没有人占。**

对比同类：

| 别人怎么做 | 本项目可借鉴/可强化 |
|---|---|
| 李宽：句子 + 波形图校准切点 | 当前是「句子级保留/删除」，缺**切点微调的视觉依据**。可考虑在修订对照里附时间码区间 |
| 老张：六阶段（检查资料→确认需求→带图脚本→制作→审阅→工程交付） | 你已有「选段→修订→导出」，缺**「先谈故事方向」这一步**。CLI 的 `--brief` 是雏形，但没有分阶段确认 |
| 手工川：原素材只读、配乐最后 | 原素材只读这条**必须硬保证**（当前导出是新文件，已满足，值得写进文档当卖点） |
| 卡兹克：只能画有机制的东西 | 反向印证 —— 你走的是「真素材」路线，不吃这个限制，这是优势不是劣势 |
| 归藏：交付可编辑工程而非 MP4 | 你导出 MP4 + 重排 SRT；可考虑额外产出**可回灌的编辑决策文件**（EDL/剪映草稿），把「可修改」补齐 |

一条现实提醒：`OpenChatCut`（AGPL）和 `video-use` 已经把「对话式剪真素材」占住了，`jianying-editor-skill` 把「出剪映草稿」占住了。**纯对话式时间线编辑这个位置已经很挤**。Paper Edit Studio 的护城河应该压在「**可审阅的剪辑决策**」上——这是目前所有项目都没认真做的：它们都在优化「AI 剪得准不准」，没人优化「人怎么验收 AI 剪得对不对」。

---

## 7. 存疑与待核实

1. **「大聪明」身份未确认** —— 见第 3 节，需要账号名才能补查。
2. **star 数各文口径差异大**：`video-use` 从 14.7k（7/7）到「近 3 万」（10/24），`OpenChatCut` 从 1.9k（9/15）到 2.8k（7/30 官网口径，疑为不同时间快照）。以 GitHub 实时数为准，本文标注的是引用时点。
3. **归藏的两个 skill（口播字幕剪辑、视频包装）尚未发布**，10/14 只是投票预告。
4. **手工川的 Agent Skill 未公开**，只有课程。
5. 虹安那篇明确声明「大部分还没一个个本地跑过，是按仓库说明和公开案例理出来的」，所以其评价属二手判断，本文引用时已标注为「作者看法」而非实测。
6. `awesome-claude-video-skills` 的安全评级由「决策模型读 README」生成，非人工，边界项目可能误判；且未公开 SAFE/CAUTION 判定细则。

---

## 附：数据源索引

**微信公众号（按引用权重）**
- 手工川《深圳！Workshop！｜带你搭建自己的AI视频剪辑工作流》2026-10-23
- 歸藏的AI工具箱《开源个 Skill，帮你用代码低成本生成产品宣传片》2026-09-19
- 数字生命卡兹克《分享一个最近很惊艳的开源Skill》2026-10-15
- 虹安AI进化论《做视频必备的 12 个 Agent Skill》2026-10-09
- 李宽wideplum《开源我的口播剪辑Skills》2026-10-29
- 老张ok啦《我开源了我的AI剪辑skill：Review-to-edit》2026-10-30
- 灵军的思考空间《FDE案例06｜口播视频的批量自动化剪辑skill开源啦》2026-10-31
- 袁六伟《口播Skill开源：100%全自动化帮你做口播视频》2026-10-31

**站外**
- 豆包搜索：GitCode《公众号为什么突然都在聊 video-use》2026-10-24
- 豆包搜索：什么值得买《还在按秒烧钱做AI视频？有人已经让Agent写代码出片了》2026-11-01
- GitHub：`zhuyansen/awesome-claude-video-skills` README
- 官网：openchatcut.com
