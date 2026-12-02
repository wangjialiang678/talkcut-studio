from __future__ import annotations

__doc__ = """全类别中文口癖/语气词/口吃/垫词/抢改废句检测引擎（纯 Layer 1 标准库）。

支持 5 大能力：
1. 纯语气停顿词（pause_filler）：呃/嗯/啊/唉/额/嗯嗯/呃呃/哦/哎（句首/句中孤立无义叹词）；
2. 重复口吃词（repeat_stutter）：单字/双字/多字紧邻重复、前缀重叠口吃（就就就说/那那个/春春江水/从从从他/返返回/预预期/美美国）、
   以及连词/副词后代词或否定词后缀重复（所以我我我/都没没）；严守合法叠词（谢谢/慢慢/往往）、纯数字（800）与跨词同字（各国国民）保护；
3. 高频冗余口头禅垫词（crutch_filler）：空洞垫词（就是说/的话）、无承接句首或堆叠连词（然后去年/然后教育只是/然后而且）、
   以及非实词指代的卡壳「这个」（的+这个+名词、的这个、已经开始+这个+名词）；严守实词指代保护（这个判断/这个新闻/那个时候/其中一个）；
4. 抢改/半截废句重起（false_start）：短距同代词重起（我当时[我]对孩子）、[就是]就像、以及未完成主谓被新主语打断（[我能够]大家都在赚钱）；
5. 安全剪音分级（safe_audio_cut）：token 时长 >= 140ms 且非强黏连词内半字 -> safe_audio_cut=True（声道级微切），
   极短黏连（< 140ms）或词内半字 -> safe_audio_cut=False（标为 text_only，仅交字幕层净化）。
"""

import unicodedata
from collections.abc import Sequence
from typing import Any

from ..cutability import DEFAULT_MIN_VALLEY_CONTRAST_DB, evaluate_token_cutability
from ..features import AudioFrame


# 第 1 类：纯语气停顿词
CORE_FILLER_TOKENS: frozenset[str] = frozenset({"呃", "嗯", "唉", "额", "嗯嗯", "呃呃"})
CONTEXTUAL_FILLER_TOKENS: frozenset[str] = frozenset({"啊", "哦", "哎"})
FILLER_TOKENS: frozenset[str] = CORE_FILLER_TOKENS | CONTEXTUAL_FILLER_TOKENS

MAX_REPEAT_NGRAM = 4
DEFAULT_MIN_AUDIO_CUT_MS = 140

# 单字重复高频口吃虚词/代词/否定/介词白名单（同步供 span_match 复用，严禁混入合法叠词字如 往/谢/慢）
STUTTER_SINGLE_CHARS: set[str] = {
    "我",
    "你",
    "他",
    "她",
    "它",
    "就",
    "这",
    "那",
    "对",
    "是",
    "要",
    "在",
    "很",
    "都",
    "和",
    "但",
    "从",
    "没",
}

# 高置信单字前缀口吃字（w1 + w2 且 w2.startswith(w1) 时几乎必为口吃，如 这+这就是 / 就+就说 / 我+我一直 / 那+那边）
_PREFIX_STUTTER_PRONOUN_ADVERBS: frozenset[str] = frozenset(
    {"我", "你", "他", "她", "它", "就", "这", "那", "没"}
)

# 合法单字叠词（AA）保护集合：即使按单字切分相邻出现，也绝不当口吃剪除
PROTECTED_REDUPLICATION_CHARS: frozenset[str] = frozenset(
    {
        "谢", "慢", "天", "刚", "好", "常", "看", "想", "说", "听", "走", "试", "聊", "问",
        "查", "改", "算", "换", "找", "等", "妈", "爸", "哥", "姐", "弟", "妹", "爷", "奶",
        "叔", "姨", "舅", "姑", "宝", "娃", "星", "点", "块", "条", "件", "个", "人", "家",
        "年", "月", "日", "时", "处", "事", "步", "层", "渐", "悄", "轻", "早", "远", "深",
        "紧", "满", "暗", "默", "偏", "恰", "仅", "往", "频", "纷", "堂", "哈", "呵", "嘻",
        "嘿", "微", "明", "白", "小", "大", "多", "少", "长", "短", "高", "低", "快", "玩",
        "吃", "喝", "笑", "哭", "写", "读", "买", "坐", "站", "转", "逛", "帮", "教", "学",
        "练", "用", "做", "动", "摸", "尝", "比", "数", "念", "讲", "谈", "评", "理", "扫",
        "洗", "擦", "停", "放", "留", "送", "接", "带", "跟", "陪", "欢", "欣", "茫", "匆",
        "急", "稳", "准", "狠", "静", "暖", "凉", "软", "硬", "甜", "苦", "辣", "酸", "香",
        "臭", "红", "绿", "蓝", "黄", "黑", "青", "灰", "圆", "方", "平", "直", "弯", "尖",
        "粗", "细", "厚", "薄", "宽", "窄", "重", "亮", "热", "冷", "湿", "干", "净", "脏",
        "乱", "齐", "正", "歪", "真", "假", "老", "新", "旧", "近", "久", "空", "纯", "活",
        "死", "生", "熟", "亲", "切", "实", "妥", "最", "更", "太", "全", "半", "各", "每",
        "某", "本", "该", "另", "再", "又", "也", "不", "别", "能", "会", "来", "给",
        "把", "被", "与", "为", "以", "由", "按", "照", "像", "似", "如", "国", "民", "家",
    }
)

# 合法单字功能词 + 同字多字词例外，避免前缀口吃误切（如 和+和平、对+对方、在+在线）
_PREFIX_STUTTER_SAFE_FOLLOWERS: dict[str, frozenset[str]] = {
    "我": frozenset(),
    "你": frozenset(),
    "他": frozenset(),
    "她": frozenset(),
    "它": frozenset(),
    "就": frozenset({"就业", "就业率", "就医", "就学", "就读", "就任", "就职", "就绪", "就近"}),
    "这": frozenset(),
    "那": frozenset(),
    "没": frozenset({"没收", "没落"}),
    "对": frozenset({"对方", "对象", "对话", "对比", "对应", "对待", "对策", "对错", "对手", "对立"}),
    "和": frozenset({"和平", "和谐", "和解", "合作", "合伙", "和气", "和尚", "和蔼"}),
    "在": frozenset({"在线", "在场", "在乎", "在职", "在座", "在世", "在位", "在校", "在意"}),
    "要": frozenset({"要求", "要素", "要点", "要紧", "要领", "要害", "要塞", "要么"}),
    "都": frozenset({"都市", "都会", "都城"}),
    "是": frozenset({"是否", "是非"}),
    "从": frozenset({"从来", "从而", "从事", "从此", "从前", "从容", "从业", "从政", "从军"}),
    "但": frozenset({"但是", "但愿", "但凡"}),
    "去": frozenset({"去年", "去世", "去向", "去处", "去留", "去路"}),
}

# 允许触发「连词/副词+代词 + 孤立代词」后缀口吃的前缀词（如 所以我|我、那我|我、但我|我）
_SUFFIX_STUTTER_PRONOUN_PREFIXES: frozenset[str] = frozenset(
    {
        "所以", "因为", "但是", "然后", "那", "就", "而", "可", "但", "其实", "当时",
        "后来", "现在", "原来", "本来", "刚才", "如果", "虽然", "不过", "还是", "反正",
        "并且", "而且", "于是", "只是", "就是", "可是", "既然", "即使", "就算", "反而",
    }
)

# 合法后缀否定/副词结构（如 都没|没、也没|没、还没|没、全没|没、并没|没、从没|没）
_SUFFIX_STUTTER_NON_PRONOUN_CHARS: frozenset[str] = frozenset({"没", "就", "都", "这", "那"})

# 句末/感叹/疑问/分号强边界标点：携带此类标点的连续重复多为独立呼语或有意强调（如「谢谢！｜谢谢！」）
_SENTENCE_END_EMPHASIS_PUNCT: frozenset[str] = frozenset("！!？?。；;")

# 礼貌/呼语/有意强调高频表达：连续重复多属有意强调或礼貌回应，绝不自动标为 safe_audio_cut=True
_EMPHATIC_OR_POLITE_REPEAT_PHRASES: frozenset[str] = frozenset(
    {
        "谢谢", "感谢", "多谢", "辛苦", "辛苦了", "太好了", "太棒了", "非常好", "非常",
        "真的", "一定", "务必", "加油", "欢迎", "抱歉", "不好意思", "对不起", "再见",
        "没错", "是的", "对的", "当然", "好的", "可以", "拜拜", "你好", "您好", "大家好",
        "各位", "恭喜", "祝贺", "绝对", "完全", "特别", "超级", "极其", "千万", "必须",
        "重要", "关键", "注意", "小心", "等等", "不用谢", "不客气", "没关系", "不要紧",
        "太感谢了", "非常感谢",
    }
)

# 允许双字前缀口吃的口语高频词（如 那个+那个时候、这个+这个时候、已经+已经开始）
_TWO_CHAR_PREFIX_STUTTER_WORDS: frozenset[str] = frozenset(
    {
        "那个", "这个", "这些", "那些", "就是", "然后", "其实", "已经", "可以", "能够",
        "应该", "我们", "他们", "大家", "自己", "因为", "所以", "但是", "如果", "当时",
        "现在", "以前", "后来", "比较", "非常", "特别", "肯定", "一定", "可能", "大概",
        "包括", "觉得", "感觉", "开始", "出来", "进去", "上去", "下去", "回来", "过来",
    }
)

# 跨句/句首「然后」作为正常顺承时，后面紧接的典型动作/连缀词（保护，如 然后继续/然后再/然后就）
_RANHOU_VALID_ACTION_FOLLOWERS: frozenset[str] = frozenset(
    {
        "继续", "开始", "去", "来", "做", "看", "说", "写", "买", "学", "找", "用", "把",
        "被", "让", "给", "再", "又", "就", "才", "会", "能", "要", "可以", "慢慢", "逐步",
        "一步步", "直接", "马上", "立刻", "接着", "打开", "点击", "进入", "选择", "完成",
        "保存", "导出", "运行", "执行", "检查", "测试", "提交", "发布", "有", "没有", "变成",
    }
)

# 紧跟「然后」形成连词堆叠的词（如 然后而且、然后还有就是、然后其实）
_RANHOU_STACKED_FOLLOWERS: frozenset[str] = frozenset(
    {
        "而且", "还有", "还有就是", "并且", "但是", "不过", "可是", "所以", "因为",
        "其实", "另外", "同时", "就是", "就是说", "呢", "嘛", "吧",
    }
)

# 实词指代保护名词集合：绝不误删「这个判断」「这个新闻」「这个逻辑」「那个时候」「其中一个」等
PROTECTED_DEMONSTRATIVE_FOLLOWERS: frozenset[str] = frozenset(
    {
        "判断", "新闻", "逻辑", "问题", "观点", "想法", "意思", "时候", "时代", "阶段",
        "地方", "人", "事情", "事", "方法", "办法", "方案", "结果", "原因", "理由",
        "故事", "例子", "案例", "项目", "公司", "产品", "赛道", "行业", "领域", "世界",
        "社会", "国家", "城市", "学校", "大学", "老师", "学生", "孩子", "朋友", "机会",
        "趋势", "现象", "情况", "状态", "变化", "影响", "作用", "意义", "价值", "目的",
        "目标", "方向", "原则", "标准", "规律", "机制", "体系", "系统", "模型", "工具",
        "功能", "版本", "视频", "文章", "书", "课", "块", "点", "种", "类", "样", "些",
        "数字", "数据", "比例", "价格", "成本", "风险", "收益", "结论", "决定", "选择",
        "过程", "步骤", "环节", "场景", "体验", "效果", "质量", "速度", "效率", "能力",
        "水平", "程度", "范围", "规模", "架构", "设计", "代码", "文件", "接口", "协议",
    }
)

# 「的+话 / 的话」表示实词“话语”时的前导词（必须保护，如 他说的话/我的话/实话/废话/心里的话）
_LITERAL_SPEECH_PREDECESSORS: frozenset[str] = frozenset(
    {
        "我", "你", "他", "她", "它", "我们", "你们", "他们", "大家", "别人", "人家", "谁",
        "老师", "朋友", "家长", "孩子", "妈妈", "爸爸", "老板", "客户", "用户", "嘉宾",
        "说", "讲", "听", "写", "问", "答", "回", "传", "留", "记", "背", "念",
        "说的", "讲的", "听的", "写的", "问的", "答的", "我的", "你的", "他的", "她的",
        "它们的", "我们的", "你们的", "他们的", "大家的", "别人的", "老师的", "朋友的",
        "心里的", "内心的", "刚才的", "前面的", "上面的", "下面的", "真正的", "好听的",
        "难听的", "多余的", "客气的", "实在的", "真实的", "虚假的", "这样", "那样",
    }
)

# 中文数字/序数/日期编号保护字符集（防「二｜二｜三｜号」「十｜点｜十｜分」「幺｜幺｜零」误判为重复口吃）
_CHINESE_NUMERAL_CHARS: frozenset[str] = frozenset(
    "零〇一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟幺"
)
_NUMERAL_DATE_SUFFIX_CHARS: frozenset[str] = frozenset(
    "号点分秒年月日楼层室排座栋期届次位级班组"
)

# 常见称谓/人名后缀与实义“话语”评述谓语（防「小王｜的话｜很有道理」等实义结构被当成条件垫词硬切）
_PERSON_TITLE_SUFFIXES: tuple[str, ...] = (
    "总", "哥", "姐", "叔", "姨", "师", "长", "董", "导",
    "教授", "博士", "经理", "老板", "医生", "律师", "专家", "嘉宾", "主持",
    "同学", "先生", "女士", "小姐",
)
_LITERAL_SPEECH_EVAL_PREFIXES: tuple[str, ...] = (
    "很有道理", "有道理", "没道理", "是对的", "没错", "不对", "很对", "挺对", "太对", "真对",
    "很重要", "很深刻", "很中肯", "很实在", "很真实", "很扎心", "值得", "让人", "让我",
    "要听", "别信", "不能信", "听起来", "说得", "讲得", "点醒",
)
_CONDITIONAL_DEHUA_FOLLOWERS: tuple[str, ...] = (
    "就", "才", "那", "其实", "可能", "会", "应该", "一般", "基本上", "大概", "恐怕", "估计",
    "还", "更", "也", "都", "可以", "能", "要",
)

# 句首/短距抢改重起：半截「代词 + 情态词」被全新主语打断（如 [我能够]大家都在赚钱）
_RESTART_SUBJECT_PRONOUNS: frozenset[str] = frozenset({"我", "你", "他", "她", "我们", "你们", "他们"})
_RESTART_MODALS: frozenset[str] = frozenset({"能够", "可以", "想要", "打算", "准备", "应该", "需要"})
_RESTART_NEW_SUBJECT_PREFIXES: tuple[str, ...] = (
    "大家",
    "所有人",
    "每个人",
    "很多人",
    "大部分人",
    "别人",
    "人家",
    "他们",
    "她们",
    "我们",
    "你们",
    "其实大家",
)
_RESTART_TIME_ADVERBS: frozenset[str] = frozenset(
    {"当时", "那时候", "那个时候", "其实", "本来", "原来", "以前", "之前", "后来", "现在", "刚才"}
)

# 「就是 + 就X」抢改的后续词前缀
_JIUSHI_RESTART_FOLLOWERS: frozenset[str] = frozenset({"就像", "就会", "就能", "就要", "就说", "就是"})

# 「就是说」表示字面解释定义时的前导词保护
_JIUSHISHUO_PROTECTED_PREV: frozenset[str] = frozenset({"意思", "含义", "定义", "本质", "潜台词", "意思是"})

# 跨词同字保护表：常见单字构词边界，防单字切分的「各|国|国|民」误判口吃
_COMPOUND_LEFT_WORDS: frozenset[str] = frozenset(
    {
        "各国", "全国", "中国", "美国", "韩国", "日本", "英国", "法国", "德国", "大国", "小国",
        "外国", "多国", "两国", "三国", "跨国", "建国", "回国", "出国", "爱国", "强国", "民国",
        "个人", "人工", "工人", "公司", "司机", "机会", "会议", "系统", "统计", "计算", "算力",
        "能力", "力量", "问题", "题目", "目前", "前景", "发展", "展示", "时间", "间接", "教育",
        "育儿", "学生", "生活", "社会", "科学", "技术", "数据", "根据", "产业", "业务", "商业",
    }
)
_COMPOUND_RIGHT_WORDS: frozenset[str] = frozenset(
    {
        "国民", "国家", "国际", "国内", "国外", "国企", "国债", "国情", "国产", "国货", "国潮",
        "人民", "人类", "人员", "人才", "人生", "人士", "人物", "人工", "工作", "公司", "机会",
        "会议", "统计", "计算", "力量", "题目", "前景", "展示", "间接", "育儿", "生活", "学生",
    }
)

# 「这个」被视为可检测冗余垫词的“抽象/非强指代”上下文信号词
_CRUTCH_ZHEGE_PREV_TRIGGERS: frozenset[str] = frozenset(
    {"已经开始", "开始", "出现", "变成", "产生", "带来", "导致", "包括"}
)
_CRUTCH_ZHEGE_POST_PREDICATES: frozenset[str] = frozenset(
    {"已经开始", "开始", "已经", "正在", "不断", "持续", "迅速", "明显", "大幅", "全面"}
)


def detect(
    tokens: Sequence[Any],
    *,
    detailed: bool = False,
    include_safety: bool = False,
    include_crutch: bool = True,
    include_restarts: bool = True,
    allow_full_coverage: bool = False,
    min_audio_cut_ms: int = DEFAULT_MIN_AUDIO_CUT_MS,
    prev_segment_text: str | None = None,
    frames: Sequence[AudioFrame] | None = None,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
) -> list[dict[str, Any]]:
    """按输入 token 原始索引返回全类别口癖/语气词/口吃/垫词/抢改建议。

    - `detailed=False, include_safety=False`（默认，100% 向后兼容既有 Studio / 单测调用）：
      返回精简 4 字段 `{"start_token", "end_token", "kind", "text"}`，自动合并相邻整 token 区间；
      强黏连词内半字（`is_subtoken=True`）及低置信仅审阅项（`low_confidence=True`）不会进入默认删词建议。
    - `detailed=False, include_safety=True`：
      在精简区间上保留 `safe_audio_cut`、`cut_mode`、`duration_ms`、`min_audio_cut_ms`（及 `audio_skip_reason`、`valley_contrast_db`），
      且不跨安全等级合并，供 Studio 前端「一键剪气口」严格执行 140ms / `text_only` 安全门槛。
    - `detailed=True`：
      返回完整 5 大类结构化元数据（含 `category`, `safe_audio_cut`, `cut_mode`, `action`, `duration_ms`,
      `start_ms`, `end_ms`, `reason`, `partial_trim` 等），供多机位声道级微切与字幕净化消费。
    """
    rich = detect_detailed(
        tokens,
        include_crutch=include_crutch,
        include_restarts=include_restarts,
        allow_full_coverage=allow_full_coverage,
        min_audio_cut_ms=min_audio_cut_ms,
        prev_segment_text=prev_segment_text,
        frames=frames,
        min_valley_contrast_db=min_valley_contrast_db,
    )
    if detailed:
        return rich

    texts = [_token_text(token) for token in tokens]
    threshold_ms = max(1, int(min_audio_cut_ms))

    if include_safety:
        whole_rich = [item for item in rich if not bool(item.get("is_subtoken", False))]
        if not allow_full_coverage and _covers_all_tokens(whole_rich, len(texts)):
            return []
        out: list[dict[str, Any]] = []
        for item in whole_rich:
            s_tok = int(item["start_token"])
            e_tok = int(item["end_token"])
            entry: dict[str, Any] = {
                "start_token": s_tok,
                "end_token": e_tok,
                "kind": str(item["kind"]),
                "text": _join_tokens(texts[s_tok : e_tok + 1]),
                "safe_audio_cut": bool(item["safe_audio_cut"]),
                "cut_mode": str(item["cut_mode"]),
                "action": str(item.get("action") or ("audio_cut" if item["safe_audio_cut"] else "text_only")),
                "duration_ms": item.get("duration_ms"),
                "min_audio_cut_ms": threshold_ms,
            }
            if item.get("audio_skip_reason") is not None:
                entry["audio_skip_reason"] = str(item["audio_skip_reason"])
            if item.get("valley_contrast_db") is not None:
                entry["valley_contrast_db"] = float(item["valley_contrast_db"])
            if item.get("cutability_reason") is not None:
                entry["cutability_reason"] = str(item["cutability_reason"])
            out.append(entry)
        return out

    # 兼容模式：只保留非子词、非低置信的整 token 区间，并沿用旧版相邻合并与 4 键输出格式
    whole_spans = [
        {
            "start_token": int(item["start_token"]),
            "end_token": int(item["end_token"]),
            "kind": str(item["kind"]),
        }
        for item in rich
        if not bool(item.get("is_subtoken", False)) and not bool(item.get("low_confidence", False))
    ]
    merged = _merge_spans(whole_spans)
    if not allow_full_coverage and _covers_all_tokens(merged, len(texts)):
        return []
    return [
        {
            "start_token": int(span["start_token"]),
            "end_token": int(span["end_token"]),
            "kind": str(span["kind"]),
            "text": _join_tokens(texts[int(span["start_token"]) : int(span["end_token"]) + 1]),
        }
        for span in merged
    ]


def detect_detailed(
    tokens: Sequence[Any],
    *,
    include_crutch: bool = True,
    include_restarts: bool = True,
    allow_full_coverage: bool = False,
    min_audio_cut_ms: int = DEFAULT_MIN_AUDIO_CUT_MS,
    prev_segment_text: str | None = None,
    frames: Sequence[AudioFrame] | None = None,
    min_valley_contrast_db: float = DEFAULT_MIN_VALLEY_CONTRAST_DB,
) -> list[dict[str, Any]]:
    """执行完整 5 大类口癖识别并附带 `category`、`safe_audio_cut` 与可选声学谷峰比可切性分级标签。"""
    texts = [_token_text(token) for token in tokens]
    normalized = [
        (index, cleaned)
        for index, text in enumerate(texts)
        if (cleaned := _strip_boundary_punctuation(text))
    ]
    if not normalized:
        return []

    raw_items: list[dict[str, Any]] = []

    # 1. 纯语气停顿词（pause_filler）
    raw_items.extend(_pause_filler_spans(texts, normalized))

    # 2. 重复口吃词（repeat_stutter）：完全重复 + 前缀重叠口吃 + 后缀重叠口吃
    raw_items.extend(_repeat_spans(texts, normalized))
    raw_items.extend(_prefix_repeat_spans(texts, normalized))
    raw_items.extend(_suffix_repeat_spans(texts, normalized))

    # 3. 高频冗余口头禅垫词（crutch_filler）
    if include_crutch:
        raw_items.extend(_crutch_filler_spans(texts, normalized, prev_segment_text=prev_segment_text))

    # 4. 抢改/半截废句重起（false_start）
    if include_restarts:
        raw_items.extend(_false_start_spans(texts, normalized))

    # 合并与去重：整 token 区间按类别与重叠整合；词内半字独立保留避免吞并相邻整词
    merged = _merge_detailed_spans(raw_items, texts)

    # 4b. 确定性后处理：防止删掉中间口癖/残词后左右幸存词拼接成叠词（如「他们[生][这个]他们」）
    merged = resolve_post_cut_duplicates(tokens, merged)

    # 全覆盖保护：保留其他候选时，句尾补扫也不能删光整句。
    whole_only = [item for item in merged if not item.get("is_subtoken", False)]
    if not allow_full_coverage and _covers_all_tokens(whole_only, len(texts)):
        merged = [item for item in merged if item.get("is_subtoken", False)]

    # 句尾独立「对吧」必须通过下方时长和声学门禁才进候选。
    tail_filler = None
    tail_idx, tail_text = normalized[-1]
    if frames and len(normalized) > 1 and tail_text == "对吧" and not any(
        item["start_token"] <= tail_idx <= item["end_token"] for item in merged
    ):
        tail_filler = dict(
            start_token=tail_idx, end_token=tail_idx, kind="filler",
            category="pause_filler", text=texts[tail_idx], reason="句尾独立语气词「对吧」",
        )
        if allow_full_coverage or not _covers_all_tokens([*whole_only, tail_filler], len(texts)):
            merged.append(tail_filler)

    # 5. 安全剪音分级（safe_audio_cut / cut_mode / action）与可选声学可切性联动
    enriched: list[dict[str, Any]] = []
    threshold_ms = max(1, int(min_audio_cut_ms))
    has_frames = bool(frames)
    token_times = [_token_times_ms(tok) for tok in tokens] if has_frames else []
    for item in merged:
        start_tok = int(item["start_token"])
        end_tok = int(item["end_token"])
        is_subtoken = bool(item.get("is_subtoken", False))
        is_low_confidence = bool(item.get("low_confidence", False))
        start_ms, end_ms = _span_time_bounds(tokens, start_tok, end_tok)
        duration_ms = (end_ms - start_ms) if (start_ms is not None and end_ms is not None and end_ms >= start_ms) else None

        valley_contrast_db: float | None = None
        cutability_reason: str | None = None

        if is_subtoken:
            safe_audio_cut = False
            cut_mode = "text_only"
            skip_reason: str | None = "subtoken_adhesion"
        elif is_low_confidence:
            safe_audio_cut = False
            cut_mode = "text_only"
            skip_reason = str(item.get("audio_skip_reason") or "low_confidence_review")
        elif duration_ms is None:
            safe_audio_cut = False
            cut_mode = "text_only"
            skip_reason = "missing_timestamps"
        elif duration_ms < threshold_ms:
            safe_audio_cut = False
            cut_mode = "text_only"
            skip_reason = f"duration_below_{threshold_ms}ms"
        else:
            safe_audio_cut = True
            cut_mode = "audio_and_text"
            skip_reason = None

        if (
            has_frames
            and frames is not None
            and not is_subtoken
            and start_ms is not None
            and end_ms is not None
            and end_ms > start_ms
        ):
            prev_end_ms: int | None = None
            for idx in range(start_tok - 1, -1, -1):
                _ps, pe = token_times[idx]
                if pe is not None:
                    prev_end_ms = pe
                    break
            next_start_ms: int | None = None
            for idx in range(end_tok + 1, len(token_times)):
                ns, _ne = token_times[idx]
                if ns is not None:
                    next_start_ms = ns
                    break
            verdict = evaluate_token_cutability(
                frames,
                start_ms,
                end_ms,
                prev_end_ms=prev_end_ms,
                next_start_ms=next_start_ms,
                min_duration_ms=min(threshold_ms, 120),
                min_valley_contrast_db=min_valley_contrast_db,
            )
            valley_contrast_db = round(float(verdict.valley_contrast_db), 1)
            cutability_reason = verdict.reason
            if safe_audio_cut and verdict.mode != "audio_cut":
                safe_audio_cut = False
                cut_mode = "text_only"
                skip_reason = verdict.reason

        if item is tail_filler and not safe_audio_cut:
            continue
        action = "audio_cut" if safe_audio_cut else "text_only"
        entry: dict[str, Any] = {
            "start_token": start_tok,
            "end_token": end_tok,
            "kind": str(item["kind"]),
            "category": str(item["category"]),
            "text": str(item["text"]),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_ms": duration_ms,
            "min_audio_cut_ms": threshold_ms,
            "safe_audio_cut": safe_audio_cut,
            "cut_mode": cut_mode,
            "action": action,
            "is_subtoken": is_subtoken,
            "low_confidence": is_low_confidence,
            "reason": str(item.get("reason") or ""),
        }
        if skip_reason is not None:
            entry["audio_skip_reason"] = skip_reason
        if valley_contrast_db is not None:
            entry["valley_contrast_db"] = valley_contrast_db
        if cutability_reason is not None:
            entry["cutability_reason"] = cutability_reason
        if item.get("partial_trim"):
            entry["partial_trim"] = item["partial_trim"]
        enriched.append(entry)

    return enriched


# 删后防叠词（resolve_post_cut_duplicates）专属礼貌/确认复述保护白名单：
# 避免「谢谢｜呃｜谢谢」「对｜呃｜对」「好好｜呃｜好好」「是｜呃｜是」「行｜呃｜行」等合法复述被向左吸收误删
_POST_CUT_DUPLICATE_POLITE_WHITELIST: frozenset[str] = frozenset(
    {
        "谢", "谢谢", "谢谢大家",
        "对", "对对", "对呀", "对啊",
        "好", "好好", "好呀", "好啊",
        "是", "是是", "是呀", "是啊",
        "行", "行行", "行呀", "行啊",
        "慢", "慢慢",
        "不", "不不",
        "明白", "收到", "了解",
    }
)


def _is_protected_post_cut_duplicate(phrase: Sequence[str]) -> bool:
    """判断删词后左右幸存的相同词组是否属于数字/序数/编号或礼貌复述白名单，绝不向左吸收。"""
    if not phrase:
        return False
    unit = "".join(phrase)
    if not unit:
        return False
    # 1. 纯数字、中文数字（一二三四五六七八九十零两百千万亿等）、序数与日期/编号保护
    if _is_numeric_or_date_code_token(unit) or all(_is_numeric_or_date_code_token(tok) for tok in phrase):
        return True
    stripped_num = unit.replace(".", "").replace("%", "").replace("‰", "")
    if stripped_num and stripped_num != unit and _is_numeric_or_date_code_token(stripped_num):
        return True
    # 2. 礼貌、呼语、确认与强调复述白名单（如 谢谢/对对/好好/是是/行行）
    if _is_emphatic_or_polite_repeat_unit(unit, phrase):
        return True
    if unit in _POST_CUT_DUPLICATE_POLITE_WHITELIST:
        return True
    if all(tok in _POST_CUT_DUPLICATE_POLITE_WHITELIST for tok in phrase):
        return True
    return False


def resolve_post_cut_duplicates(
    tokens: Sequence[Any],
    spans: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """确定性后处理：消除「删掉中间口癖/残词后左右幸存词拼接成重复叠词」的假启动碰撞。

    例如「去解决他们[生][这个]他们的一些问题」：
    删除 `[生][这个]` 后左侧幸存词「他们」与右侧幸存词「他们」归一化相同，
    自动将待删区间向左扩展吸收早先的假启动副本 `[他们, 生, 这个]`（保留后一个顺畅重说的「他们」），
    支持单词及连续 2–3 词假启动（`A B + [cut] + A B`），循环迭代至无相邻碰撞。
    """
    if not tokens or not spans:
        return [dict(item) for item in spans]

    texts = [_token_text(tok) for tok in tokens]
    n_tokens = len(texts)
    cleaned_words = [_strip_boundary_punctuation(t) for t in texts]
    norm_keys = [w.lower() for w in cleaned_words]

    passthrough: list[dict[str, Any]] = []
    whole_raw: list[dict[str, Any]] = []
    for raw in spans:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        if bool(item.get("is_subtoken", False)) or bool(item.get("low_confidence", False)):
            passthrough.append(item)
            continue
        try:
            s = int(item["start_token"])
            e = int(item["end_token"])
        except (KeyError, TypeError, ValueError):
            passthrough.append(item)
            continue
        if s > e:
            s, e = e, s
        if s < 0 or e >= n_tokens:
            passthrough.append(item)
            continue
        item["start_token"] = s
        item["end_token"] = e
        whole_raw.append(item)

    if not whole_raw:
        return [dict(item) for item in spans]

    # 1. 先按起点排序并合并重叠区间（保留非重叠相邻项的原有粒度，仅在发生碰撞时合并受影响连续段）
    whole_raw.sort(
        key=lambda sp: (
            int(sp["start_token"]),
            int(sp["end_token"]),
            _KIND_PRIORITY.get(str(sp.get("kind") or ""), 9),
        )
    )
    active: list[dict[str, Any]] = []
    for item in whole_raw:
        s = int(item["start_token"])
        e = int(item["end_token"])
        if active and s <= int(active[-1]["end_token"]):
            prev = active[-1]
            new_e = max(int(prev["end_token"]), e)
            prev["end_token"] = new_e
            _refresh_expanded_span(prev, tokens, texts, int(prev["start_token"]), new_e, extra_reason=item.get("reason"))
        else:
            active.append(item)

    def _only_soft_punct_between(a_end: int, b_start: int) -> bool:
        for idx in range(a_end + 1, b_start):
            if norm_keys[idx]:
                return False
            if _has_sentence_end_punctuation(texts[idx]):
                return False
        return True

    # 2. 循环检测每个连续删词块删后是否引发左右幸存词叠词碰撞
    max_ngram = 3
    changed = True
    while changed:
        changed = False
        removed_set: set[int] = set()
        for sp in active:
            for idx in range(int(sp["start_token"]), int(sp["end_token"]) + 1):
                removed_set.add(idx)

        # 将相邻或仅隔软标点的连续待删 span 归为同一删词块
        runs: list[tuple[int, int]] = []
        r_start = 0
        while r_start < len(active):
            r_end = r_start
            while r_end + 1 < len(active) and _only_soft_punct_between(
                int(active[r_end]["end_token"]),
                int(active[r_end + 1]["start_token"]),
            ):
                r_end += 1
            runs.append((r_start, r_end))
            r_start = r_end + 1

        for g_first, g_last in runs:
            block_lo = int(active[g_first]["start_token"])
            block_hi = int(active[g_last]["end_token"])

            # 收集块左侧最近的幸存实词（遇另一待删词或强句末标点即止）
            left_surv: list[tuple[int, str]] = []
            idx = block_lo - 1
            while idx >= 0 and len(left_surv) < max_ngram:
                if idx in removed_set:
                    break
                if _has_sentence_end_punctuation(texts[idx]):
                    break
                key = norm_keys[idx]
                if key:
                    left_surv.append((idx, key))
                idx -= 1
            left_surv.reverse()

            if not left_surv:
                continue

            # 收集块右侧最近的幸存实词（遇另一待删词即止；词间跨强句末标点即止）
            right_surv: list[tuple[int, str]] = []
            idx = block_hi + 1
            while idx < n_tokens and len(right_surv) < max_ngram:
                if idx in removed_set:
                    break
                key = norm_keys[idx]
                if key:
                    right_surv.append((idx, key))
                    if _has_sentence_end_punctuation(texts[idx]):
                        break
                elif _has_sentence_end_punctuation(texts[idx]):
                    break
                idx += 1

            if not right_surv:
                continue

            matched_width = 0
            max_w = min(len(left_surv), len(right_surv), max_ngram)
            for width in range(max_w, 0, -1):
                l_slice = left_surv[-width:]
                r_slice = right_surv[:width]
                l_keys = [k for _, k in l_slice]
                if l_keys == [k for _, k in r_slice]:
                    # 保护：左侧命中词内部不得含强句末标点
                    if any(_has_sentence_end_punctuation(texts[ti]) for ti, _ in l_slice):
                        continue
                    # 保护：数字/序数/编号与礼貌复述词（如「二｜呃｜二｜三｜号」「谢谢｜呃｜谢谢」）绝不向左吸收
                    if _is_protected_post_cut_duplicate(l_keys):
                        continue
                    matched_width = width
                    break

            if matched_width > 0:
                new_start = left_surv[-matched_width][0]
                new_end = block_hi
                merged_anchor = dict(active[g_first])
                extra_reasons: list[str] = []
                for k in range(g_first + 1, g_last + 1):
                    r = str(active[k].get("reason") or "").strip()
                    if r:
                        extra_reasons.append(r)
                extra_reasons.append("向左吸收删后叠词假启动")
                _refresh_expanded_span(
                    merged_anchor,
                    tokens,
                    texts,
                    new_start,
                    new_end,
                    extra_reason="; ".join(extra_reasons),
                )
                active = active[:g_first] + [merged_anchor] + active[g_last + 1 :]
                changed = True
                break

    # 3. 合并最终任何重叠项，并丢弃已被扩展整词区间覆盖的子词/透传项
    final_whole: list[dict[str, Any]] = []
    for item in active:
        s = int(item["start_token"])
        e = int(item["end_token"])
        if final_whole and s <= int(final_whole[-1]["end_token"]):
            prev = final_whole[-1]
            new_e = max(int(prev["end_token"]), e)
            _refresh_expanded_span(prev, tokens, texts, int(prev["start_token"]), new_e, extra_reason=item.get("reason"))
        else:
            final_whole.append(item)

    occupied: set[int] = set()
    for sp in final_whole:
        for idx in range(int(sp["start_token"]), int(sp["end_token"]) + 1):
            occupied.add(idx)

    kept_passthrough: list[dict[str, Any]] = []
    for sp in passthrough:
        try:
            ps = int(sp["start_token"])
            pe = int(sp["end_token"])
        except (KeyError, TypeError, ValueError):
            kept_passthrough.append(sp)
            continue
        if any(idx in occupied for idx in range(min(ps, pe), max(ps, pe) + 1)):
            continue
        kept_passthrough.append(sp)

    combined = final_whole + kept_passthrough
    combined.sort(
        key=lambda x: (
            int(x["start_token"]) if isinstance(x.get("start_token"), int) else -1,
            int(x["end_token"]) if isinstance(x.get("end_token"), int) else -1,
            1 if x.get("is_subtoken") else 0,
        )
    )
    return combined


def _refresh_expanded_span(
    span: dict[str, Any],
    tokens: Sequence[Any],
    texts: Sequence[str],
    new_start: int,
    new_end: int,
    *,
    extra_reason: Any = None,
) -> None:
    """在待删区间合并或向左扩展后同步更新索引、文本、时间戳与原因字段。"""
    span["start_token"] = int(new_start)
    span["end_token"] = int(new_end)
    if "text" in span:
        span["text"] = _join_tokens(texts[new_start : new_end + 1])
    if "start_ms" in span or "end_ms" in span or "duration_ms" in span:
        s_ms, e_ms = _span_time_bounds(tokens, new_start, new_end)
        if "start_ms" in span:
            span["start_ms"] = s_ms
        if "end_ms" in span:
            span["end_ms"] = e_ms
        if "duration_ms" in span:
            span["duration_ms"] = (e_ms - s_ms) if (s_ms is not None and e_ms is not None and e_ms >= s_ms) else None
    if extra_reason and "reason" in span:
        cur = str(span.get("reason") or "")
        for part in str(extra_reason).split("; "):
            part = part.strip()
            if part and part not in cur:
                cur = f"{cur}; {part}" if cur else part
        span["reason"] = cur


def _token_text(token: Any) -> str:
    if isinstance(token, dict):
        value = token.get("text", "")
        if value is None:
            value = token.get("word", "")
    elif isinstance(token, str):
        value = token
    else:
        value = getattr(token, "text", "")
    return "" if value is None else str(value)


def _token_times_ms(token: Any) -> tuple[int | None, int | None]:
    if isinstance(token, dict):
        s = token.get("start_ms")
        e = token.get("end_ms")
        if s is None and token.get("start") is not None:
            s = int(round(float(token["start"]) * 1000.0))
        if e is None and token.get("end") is not None:
            e = int(round(float(token["end"]) * 1000.0))
    elif isinstance(token, str):
        return None, None
    else:
        s = getattr(token, "start_ms", None)
        e = getattr(token, "end_ms", None)
    if s is None or e is None:
        return None, None
    return int(round(float(s))), int(round(float(e)))


def _span_time_bounds(tokens: Sequence[Any], start_tok: int, end_tok: int) -> tuple[int | None, int | None]:
    starts: list[int] = []
    ends: list[int] = []
    for idx in range(max(0, start_tok), min(len(tokens), end_tok + 1)):
        ts, te = _token_times_ms(tokens[idx])
        if ts is not None and te is not None and te >= ts:
            starts.append(ts)
            ends.append(te)
    if not starts or not ends:
        return None, None
    return min(starts), max(ends)


def _strip_boundary_punctuation(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and _is_boundary_character(text[start]):
        start += 1
    while end > start and _is_boundary_character(text[end - 1]):
        end -= 1
    return text[start:end]


def _is_boundary_character(character: str) -> bool:
    return character.isspace() or unicodedata.category(character).startswith("P")


def _has_trailing_punctuation(text: str) -> bool:
    stripped = text.rstrip()
    return bool(stripped) and unicodedata.category(stripped[-1]).startswith("P")


def _has_sentence_end_punctuation(text: str) -> bool:
    """判断 token 尾部是否携带句末/感叹/疑问/分号强边界标点（！!？?。；;）。"""
    stripped = text.rstrip()
    if not stripped:
        return False
    idx = len(stripped) - 1
    while idx >= 0 and _is_boundary_character(stripped[idx]):
        if stripped[idx] in _SENTENCE_END_EMPHASIS_PUNCT:
            return True
        idx -= 1
    return False


def _has_sentence_end_break_between_copies(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
    index: int,
    width: int,
    copies: int,
) -> bool:
    """判断重复序列的非末尾拷贝内或拷贝间是否存在句末/感叹/疑问/分号标点（如「谢谢！｜谢谢！」）。"""
    for c in range(copies - 1):
        copy_start = index + c * width
        copy_end = copy_start + width - 1
        next_start = copy_end + 1
        for norm_i in range(copy_start, copy_end + 1):
            if _has_sentence_end_punctuation(texts[normalized[norm_i][0]]):
                return True
        end_raw = normalized[copy_end][0]
        next_raw = normalized[next_start][0]
        for raw_i in range(end_raw + 1, next_raw):
            if any(ch in _SENTENCE_END_EMPHASIS_PUNCT for ch in texts[raw_i]):
                return True
    return False


def _is_emphatic_or_polite_repeat_unit(unit: str, phrase: Sequence[str]) -> bool:
    """识别独立呼语或礼貌/强调高频表达的有意强调重复，防止误标为可切口吃。"""
    if unit in _EMPHATIC_OR_POLITE_REPEAT_PHRASES:
        return True
    if len(phrase) >= 2 and all(tok in _EMPHATIC_OR_POLITE_REPEAT_PHRASES for tok in phrase):
        return True
    return False


def _has_leading_punctuation(text: str) -> bool:
    stripped = text.lstrip()
    return bool(stripped) and unicodedata.category(stripped[0]).startswith("P")


def _has_clause_break_before(texts: Sequence[str], normalized: list[tuple[int, str]], norm_idx: int) -> bool:
    if norm_idx <= 0:
        return True
    prev_raw_idx = normalized[norm_idx - 1][0]
    curr_raw_idx = normalized[norm_idx][0]
    if _has_trailing_punctuation(texts[prev_raw_idx]) or _has_leading_punctuation(texts[curr_raw_idx]):
        return True
    for raw_i in range(prev_raw_idx + 1, curr_raw_idx):
        if any(unicodedata.category(ch).startswith("P") for ch in texts[raw_i]):
            return True
    return False


def _is_cjk_char(ch: str) -> bool:
    return len(ch) == 1 and "\u4e00" <= ch <= "\u9fff"


def _is_numeral_char(ch: str) -> bool:
    return ch.isdigit() or ch in _CHINESE_NUMERAL_CHARS


def _is_numeric_or_date_code_token(text: str) -> bool:
    """识别阿拉伯数字、中文数字、序数词及日期/编号词（如 二/二三/三号/十点/五月/第二/2026年），防止报号或日期被误切。"""
    if not text:
        return False
    if text.isdigit():
        return True
    if all(_is_numeral_char(ch) for ch in text):
        return True
    if text.startswith("第") and len(text) >= 2 and all(_is_numeral_char(ch) for ch in text[1:]):
        return True
    if len(text) >= 2 and text[-1] in _NUMERAL_DATE_SUFFIX_CHARS:
        stem = text[:-1]
        if stem.startswith("第") and len(stem) >= 2:
            stem = stem[1:]
        if stem and all(_is_numeral_char(ch) for ch in stem):
            return True
    return False


def _looks_like_person_or_speech_owner(word: str) -> bool:
    """识别「X 的话」中的说话人/人名/称谓/言说修饰语（如 小王/老李/张总/王教授/他说），保护实义名词结构。"""
    if not word:
        return False
    if word in _LITERAL_SPEECH_PREDECESSORS:
        return True
    if word.endswith(("说", "讲", "听", "写", "问", "答")):
        return True
    if len(word) == 2 and word[0] in {"小", "老", "大", "阿"} and _is_cjk_char(word[1]):
        return True
    if len(word) >= 2 and word.endswith(_PERSON_TITLE_SUFFIXES):
        return True
    return False


def _looks_like_literal_speech_predicate(word: str) -> bool:
    """识别紧跟「的话」且用于评价话语内容的实义谓语（如 很有道理/有道理/没错/不对/值得听）。"""
    if not word:
        return False
    return word.startswith(_LITERAL_SPEECH_EVAL_PREFIXES)


# ============ 第 1 类：纯语气停顿词 ============


def _pause_filler_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    n = len(normalized)
    for norm_idx, (raw_idx, text) in enumerate(normalized):
        if text in CORE_FILLER_TOKENS:
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": raw_idx,
                    "kind": "filler",
                    "category": "pause_filler",
                    "text": texts[raw_idx],
                    "reason": f"纯语气停顿词 {text!r}",
                }
            )
            continue
        if text in CONTEXTUAL_FILLER_TOKENS:
            # 句首、分句开头（前词带标点）、独立标点包裹，或句中非句尾插话叹词（保护句末语气助词如「好啊。」「对哦。」）
            at_clause_start = _has_clause_break_before(texts, normalized, norm_idx)
            is_last = norm_idx == n - 1
            raw_txt = texts[raw_idx]
            has_after_punct = _has_trailing_punctuation(raw_txt)
            # 句中孤立无义叹词（如「说的|啊|AI」「说，|哎，|我」「额|哦，」；同时保护句中话题助词如「23年啊，」与句末助词「真好啊。」）
            prev_word = normalized[norm_idx - 1][1] if norm_idx > 0 else ""
            mid_sentence_interjection = (
                not is_last
                and (
                    at_clause_start
                    or text == "哎"
                    or prev_word in CORE_FILLER_TOKENS
                    or (text == "哦" and has_after_punct)
                    or (text == "啊" and prev_word in {"说的", "讲的", "说", "就是", "但是", "然后", "因为", "所以"})
                )
            )
            isolated_single = n == 1
            if at_clause_start or mid_sentence_interjection or (isolated_single and has_after_punct):
                spans.append(
                    {
                        "start_token": raw_idx,
                        "end_token": raw_idx,
                        "kind": "filler",
                        "category": "pause_filler",
                        "text": raw_txt,
                        "reason": f"孤立语气叹词 {text!r}",
                    }
                )
    return spans


# ============ 第 2 类：重复口吃词（完全重复 + 前缀重叠 + 后缀重叠） ============


def _is_compound_boundary_collision(
    normalized: list[tuple[int, str]],
    first_idx: int,
    unit: str,
) -> bool:
    """识别单字切分造成的跨词同字碰撞（如 各|国|国|民 -> 各国+国民），防止误删。"""
    if len(unit) != 1 or first_idx <= 0 or first_idx + 2 >= len(normalized):
        return False
    prev_w = normalized[first_idx - 1][1]
    next_w = normalized[first_idx + 2][1]
    if len(prev_w) == 1 and len(next_w) == 1:
        left_pair = prev_w + unit
        right_pair = unit + next_w
        if left_pair in _COMPOUND_LEFT_WORDS or right_pair in _COMPOUND_RIGHT_WORDS:
            return True
    return False


def _is_cuttable_single_char_repeat(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
    index: int,
    unit: str,
    copies: int,
) -> bool:
    """判断单字连续重复是否属于口吃（保护数字/中文数字/日期编号、合法叠词与跨词边界同字）。"""
    if not unit or _is_numeric_or_date_code_token(unit):
        return False
    if unit in STUTTER_SINGLE_CHARS:
        return True
    if not _is_cjk_char(unit) or unit in PROTECTED_REDUPLICATION_CHARS:
        return False
    if _is_compound_boundary_collision(normalized, index, unit):
        return False
    # 3 连发以上非叠词汉字几乎必为口吃（如 春春春）
    if copies >= 3:
        return True
    # 2 连发非叠词汉字（如 对，|春|春|江水 或 已经|炸|炸|开|锅）：
    # 要求位于分句首或前词为完整多字词，防止未收录的单字切分复合词撞字（如 X|A|A|Y）被误切
    if _has_clause_break_before(texts, normalized, index):
        return True
    prev_word = normalized[index - 1][1]
    if len(prev_word) >= 2:
        return True
    return False


def _repeat_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    words = [text for _, text in normalized]
    spans: list[dict[str, Any]] = []
    for width in range(1, min(MAX_REPEAT_NGRAM, len(words) // 2) + 1):
        index = 0
        while index + 2 * width <= len(words):
            phrase = words[index : index + width]
            if phrase != words[index + width : index + 2 * width]:
                index += 1
                continue

            copies = 2
            while words[index + copies * width : index + (copies + 1) * width] == phrase:
                copies += 1

            unit = "".join(phrase)
            if not unit or _is_numeric_or_date_code_token(unit):
                index += 1
                continue
            if _is_emphatic_or_polite_repeat_unit(unit, phrase) or _has_sentence_end_break_between_copies(
                texts, normalized, index, width, copies
            ):
                index += copies * width
                continue
            if len(unit) == 1 and not _is_cuttable_single_char_repeat(texts, normalized, index, unit, copies):
                index += 1
                continue

            # 若紧随重复序列之后的 token 以相同 unit 开头（如 就|就|就说 或 从|从|从他），
            # 则所有纯重复 token 均应删去，留最后那个带后缀的完整词！
            after_idx = index + copies * width
            if (
                width == 1
                and after_idx < len(words)
                and _is_prefix_stutter_pair(texts, normalized, index + copies - 1, after_idx, run_len=copies)
            ):
                kept_start = after_idx
            else:
                kept_start = index + (copies - 1) * width

            start_raw = normalized[index][0]
            end_raw = normalized[kept_start][0] - 1
            if end_raw >= start_raw:
                spans.append(
                    {
                        "start_token": start_raw,
                        "end_token": end_raw,
                        "kind": "repeat",
                        "category": "repeat_stutter",
                        "text": _join_tokens(texts[start_raw : end_raw + 1]),
                        "reason": f"紧邻重复口吃 {unit!r}",
                    }
                )
            index += copies * width
    return spans


def _is_cuttable_repeat_unit(phrase: list[str]) -> bool:
    """保留旧版内部辅助函数签名以防外部测试直接引用。"""
    unit = "".join(phrase)
    if not unit or _is_numeric_or_date_code_token(unit):
        return False
    if len(unit) == 1:
        return unit in STUTTER_SINGLE_CHARS
    return True


def _is_prefix_stutter_pair(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
    i: int,
    j: int,
    *,
    run_len: int = 1,
) -> bool:
    """判断 normalized[i] 是否为 normalized[j] 的前缀口吃（如 就+就说、那个+那个时候、返+返回、美+美国）。"""
    if i < 0 or j >= len(normalized) or j != i + 1:
        return False
    w1 = normalized[i][1]
    w2 = normalized[j][1]
    if not w1 or not w2 or len(w2) <= len(w1) or not w2.startswith(w1):
        return False
    if _is_numeric_or_date_code_token(w1):
        return False
    if w1 in _EMPHATIC_OR_POLITE_REPEAT_PHRASES:
        return False
    if _has_sentence_end_punctuation(texts[normalized[i][0]]):
        return False
    # 逗号/句号隔开且不是已知高频代词/指示词连发时保守不判（但允许如「那，那个」「就，就说」? 一般逗号断开保留更稳）
    if _has_trailing_punctuation(texts[normalized[i][0]]) and run_len < 2:
        return False

    if len(w1) == 1:
        if w2 in _PREFIX_STUTTER_SAFE_FOLLOWERS.get(w1, frozenset()):
            return False
        if run_len >= 2 and (w1 in STUTTER_SINGLE_CHARS or (_is_cjk_char(w1) and w1 not in PROTECTED_REDUPLICATION_CHARS)):
            return True
        if w1 in _PREFIX_STUTTER_PRONOUN_ADVERBS:
            return True
        if not _is_cjk_char(w1) or w1 in PROTECTED_REDUPLICATION_CHARS:
            return False
        # 普通非叠词单字前缀口吃（如 已经|返|返回、我就|预|预期、其实|美|美国）：
        # 要求在分句首或前词长度 >= 2，防「很|美|美国」误把形容词「很美」拆掉
        if _has_clause_break_before(texts, normalized, i):
            return True
        prev_word = normalized[i - 1][1]
        return len(prev_word) >= 2

    if len(w1) == 2:
        # 双字前缀口吃（如 那个+那个时候、这个+这个时候、已经+已经开始）
        if w1 in _TWO_CHAR_PREFIX_STUTTER_WORDS:
            # 保护派生后缀（避免极罕见名词连读）
            suffix = w2[len(w1) :]
            if suffix in {"人", "语", "文", "化", "学"}:
                return False
            return True
    return False


def _prefix_repeat_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    n = len(normalized)
    for i in range(n - 1):
        if not _is_prefix_stutter_pair(texts, normalized, i, i + 1, run_len=1):
            continue
        raw_start = normalized[i][0]
        raw_end = normalized[i + 1][0] - 1
        spans.append(
            {
                "start_token": raw_start,
                "end_token": raw_end,
                "kind": "repeat",
                "category": "repeat_stutter",
                "text": _join_tokens(texts[raw_start : raw_end + 1]),
                "reason": f"前缀重叠口吃 {normalized[i][1]!r} -> {normalized[i + 1][1]!r}",
            }
        )
    return spans


def _suffix_repeat_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    """捕获前词尾字被下一孤立单字重复的口吃（如 所以我|我|我、都没|没）。"""
    spans: list[dict[str, Any]] = []
    n = len(normalized)
    i = 0
    while i < n - 1:
        w1 = normalized[i][1]
        w2 = normalized[i + 1][1]
        if (
            len(w1) >= 2
            and len(w2) == 1
            and w1.endswith(w2)
            and not _has_trailing_punctuation(texts[normalized[i][0]])
        ):
            # 统计紧跟的连续相同单字个数（如 所以我|我|我 -> run=2）
            run_end = i + 1
            while (
                run_end + 1 < n
                and normalized[run_end + 1][1] == w2
                and not _has_trailing_punctuation(texts[normalized[run_end][0]])
            ):
                run_end += 1
            run_count = run_end - i

            allow = False
            if w2 in {"我", "你", "他", "她", "它"}:
                prefix = w1[:-1]
                if prefix in _SUFFIX_STUTTER_PRONOUN_PREFIXES or run_count >= 2:
                    allow = True
            elif w2 in _SUFFIX_STUTTER_NON_PRONOUN_CHARS:
                # 例如 都没|没、也没|没、还没|没（排除 只是|是 之类特殊情况）
                if w2 == "没" or w1[:-1] in _SUFFIX_STUTTER_PRONOUN_PREFIXES:
                    allow = True

            if allow:
                raw_start = normalized[i + 1][0]
                raw_end = normalized[run_end][0]
                spans.append(
                    {
                        "start_token": raw_start,
                        "end_token": raw_end,
                        "kind": "repeat",
                        "category": "repeat_stutter",
                        "text": _join_tokens(texts[raw_start : raw_end + 1]),
                        "reason": f"后缀重叠口吃 {w1!r} + {w2!r}x{run_count}",
                    }
                )
                i = run_end + 1
                continue
        i += 1
    return spans


# ============ 第 3 类：高频冗余口头禅垫词（crutch_filler） ============


def _is_protected_demonstrative_follower(next_word: str) -> bool:
    if not next_word:
        return False
    if next_word in PROTECTED_DEMONSTRATIVE_FOLLOWERS:
        return True
    # 保护带「的」的实词如 「新闻的」「判断的」或复合结尾
    if next_word.endswith(("的", "了", "吗", "呢")) and len(next_word) >= 2:
        stem = next_word[:-1]
        if stem in PROTECTED_DEMONSTRATIVE_FOLLOWERS:
            return True
    return False


def _crutch_filler_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
    *,
    prev_segment_text: str | None = None,
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    n = len(normalized)
    prev_seg_clean = _strip_boundary_punctuation(prev_segment_text or "")

    for norm_idx, (raw_idx, text) in enumerate(normalized):
        prev_word = normalized[norm_idx - 1][1] if norm_idx > 0 else ""
        next_word = normalized[norm_idx + 1][1] if norm_idx + 1 < n else ""
        next2_word = normalized[norm_idx + 2][1] if norm_idx + 2 < n else ""
        at_clause_start = _has_clause_break_before(texts, normalized, norm_idx)
        raw_txt = texts[raw_idx]

        # 3a. 空洞垫词「就是说」
        if text == "就是说":
            if prev_word not in _JIUSHISHUO_PROTECTED_PREV and n > 1:
                spans.append(
                    {
                        "start_token": raw_idx,
                        "end_token": raw_idx,
                        "kind": "crutch_filler",
                        "category": "crutch_filler",
                        "text": raw_txt,
                        "reason": "高频口头禅垫词 '就是说'",
                    }
                )
            continue

        # 3b. 空洞垫词「的话」（独立 token 或粘连成 X的 + 话）
        if text == "的话":
            if (
                norm_idx > 0
                and not _looks_like_person_or_speech_owner(prev_word)
                and not _looks_like_literal_speech_predicate(next_word)
            ):
                has_cond_boundary = _has_trailing_punctuation(raw_txt) or (
                    bool(next_word) and next_word.startswith(_CONDITIONAL_DEHUA_FOLLOWERS)
                )
                if has_cond_boundary:
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": raw_txt,
                            "reason": "句中条件垫词 '的话'",
                        }
                    )
                else:
                    # 缺少显式条件边界/标点时属低置信候选：仅进 text_only / 人工审阅，严禁默认物理音频硬切
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": raw_txt,
                            "low_confidence": True,
                            "audio_skip_reason": "low_confidence_conditional_dehua",
                            "reason": "低置信条件垫词 '的话'（缺条件边界，仅人工审阅）",
                        }
                    )
            continue

        if (
            text == "话"
            and norm_idx > 0
            and prev_word.endswith("的")
            and len(prev_word) >= 2
            and not _has_trailing_punctuation(texts[normalized[norm_idx - 1][0]])
        ):
            # 如 今年的|话|就更加严峻、之后的|话，|就大量的
            prev_stem = prev_word[:-1]
            if (
                prev_word not in _LITERAL_SPEECH_PREDECESSORS
                and prev_stem not in _LITERAL_SPEECH_PREDECESSORS
                and not prev_stem.endswith(("说", "讲", "听", "写", "问", "答", "实", "废", "好", "坏", "大", "小", "真", "假"))
            ):
                # 仅在后接条件主句标记或逗号/句末条件停顿时触发
                has_cond_signal = (
                    _has_trailing_punctuation(raw_txt)
                    or next_word.startswith(("就", "才", "那", "其实", "可能", "会", "也", "都", "还", "更", "应该", "一般"))
                )
                if has_cond_signal:
                    prev_raw_idx = normalized[norm_idx - 1][0]
                    prev_raw_txt = texts[prev_raw_idx]
                    # 跨 token 粘连「X的 + 话」：保留 X，标为词内粘连 text_only（防音频切吃实词）
                    spans.append(
                        {
                            "start_token": prev_raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": "的话",
                            "is_subtoken": True,
                            "partial_trim": {
                                "edits": [
                                    {
                                        "token_index": prev_raw_idx,
                                        "replacement_text": prev_raw_txt[: prev_raw_txt.rfind("的")]
                                        + prev_raw_txt[prev_raw_txt.rfind("的") + 1 :],
                                    },
                                    {
                                        "token_index": raw_idx,
                                        "replacement_text": _keep_only_trailing_punct(raw_txt),
                                    },
                                ]
                            },
                            "reason": f"跨词粘连条件垫词 '{prev_word}+{text}'（仅字幕净化，防切吃实词）",
                        }
                    )
            continue

        # 3c. 冗余连接词「然后」
        if text == "然后" and n > 1:
            # 保护单独提问「然后呢？」
            if next_word == "呢" and raw_idx + 1 < len(texts) and "？" in texts[normalized[norm_idx + 1][0]]:
                continue
            # 保护紧邻重复「然后|然后」（由 repeat 规则处理，不把最后保留的那一个顺承词误切）
            if next_word == "然后":
                continue
            # 规则 1：连词堆叠（如 然后|而且、然后|还有就是、然后|呢）
            if next_word in _RANHOU_STACKED_FOLLOWERS:
                if next_word in {"呢", "嘛", "吧"}:
                    end_raw = normalized[norm_idx + 1][0]
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": end_raw,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": _join_tokens(texts[raw_idx : end_raw + 1]),
                            "reason": f"句中空洞垫词 '然后{next_word}'",
                        }
                    )
                else:
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": raw_txt,
                            "reason": f"堆叠冗余连词 '然后+{next_word}'",
                        }
                    )
                continue
            # 规则 2：句首独立起手且后接独立主语/时间状语（如 然后去年、然后教育只是），非纯动词顺承（保护 然后继续/然后去买）
            if norm_idx == 0 and next_word and next_word not in _RANHOU_VALID_ACTION_FOLLOWERS:
                is_action_verb_prefix = next_word.startswith(("再", "就", "才", "又", "把", "被", "让", "给")) or (
                    next_word.startswith(("去", "来")) and next_word not in {"去年", "来年", "来历", "来源"}
                )
                if len(next_word) >= 2 and not is_action_verb_prefix:
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": raw_txt,
                            "reason": f"句首无承接垫词 '然后+{next_word}'",
                        }
                    )
                continue

        # 3d. 粘连形态「的这个」（如 编程|的这个|东西）
        if text == "的这个" and next_word:
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": raw_idx,
                    "kind": "crutch_filler",
                    "category": "crutch_filler",
                    "text": "这个",
                    "is_subtoken": True,
                    "partial_trim": {
                        "edits": [
                            {
                                "token_index": raw_idx,
                                "replacement_text": raw_txt.replace("的这个", "的", 1),
                            }
                        ]
                    },
                    "reason": f"词内粘连指示垫词 '的[这个]+{next_word}'（仅字幕净化）",
                }
            )
            continue

        # 3e. 独立形态冗余「这个」
        if text == "这个" and n > 1:
            # 若紧邻重复「这个|这个」交由 repeat 规则处理，保留第 2 个实词定语
            if next_word == "这个" or prev_word == "这个":
                continue

            # 情况 1：「...的 + 这个 + 名词」（如 大量的|这个|码|农、很多的|这个|那边的、现在的|这个|国内的）
            # 保护：排除「我的/你的/他的 + 这个 + 强指代实词(判断/新闻/观点/问题等)」
            if (
                norm_idx > 0
                and prev_word.endswith("的")
                and next_word
                and not _has_trailing_punctuation(texts[normalized[norm_idx - 1][0]])
                and prev_word not in {"是的", "真的", "好的", "对的", "一样的", "什么的"}
                and not (
                    prev_word in {"我的", "你的", "他的", "她的", "我们的", "你们的", "他们的"}
                    and _is_protected_demonstrative_follower(next_word)
                )
                and next_word not in {"判断", "新闻", "逻辑", "观点", "问题", "方案", "决定", "结论"}
            ):
                spans.append(
                    {
                        "start_token": raw_idx,
                        "end_token": raw_idx,
                        "kind": "crutch_filler",
                        "category": "crutch_filler",
                        "text": raw_txt,
                        "reason": f"结构 '的+这个' 卡壳垫词 ({prev_word}[这个]{next_word})",
                    }
                )
                continue

            # 情况 2：「已经开始/出现 + 这个 + 谓语/非强指代词」（如 出现|这个|已经开始）
            if prev_word in _CRUTCH_ZHEGE_PREV_TRIGGERS and next_word:
                if next_word in _CRUTCH_ZHEGE_POST_PREDICATES or not _is_protected_demonstrative_follower(next_word):
                    spans.append(
                        {
                            "start_token": raw_idx,
                            "end_token": raw_idx,
                            "kind": "crutch_filler",
                            "category": "crutch_filler",
                            "text": raw_txt,
                            "reason": f"动词后卡壳填充 '这个' ({prev_word}[这个]{next_word})",
                        }
                    )
                    continue

            # 情况 3：跨句或句首「(上句...已经开始) + 这个 + <非强指代名词> + 已经开始/下滑」（如 这个就业率已经开始下滑了）
            if (
                at_clause_start
                and next_word
                and not _is_protected_demonstrative_follower(next_word)
                and (
                    prev_seg_clean.endswith(("已经开始", "开始", "出现"))
                    or next2_word in _CRUTCH_ZHEGE_POST_PREDICATES
                )
            ):
                spans.append(
                    {
                        "start_token": raw_idx,
                        "end_token": raw_idx,
                        "kind": "crutch_filler",
                        "category": "crutch_filler",
                        "text": raw_txt,
                        "reason": f"句首卡壳填充 '这个' ([这个]{next_word})",
                    }
                )
                continue

            # 情况 4：同短语双「这个」夹击（如 这个|编程|的这个|东西）
            if (
                at_clause_start
                and next_word
                and not _is_protected_demonstrative_follower(next_word)
                and next2_word in {"的这个", "这个"}
            ):
                spans.append(
                    {
                        "start_token": raw_idx,
                        "end_token": raw_idx,
                        "kind": "crutch_filler",
                        "category": "crutch_filler",
                        "text": raw_txt,
                        "reason": f"短语内双 '这个' 冗余填充 ([这个]{next_word}{next2_word})",
                    }
                )
                continue

    return spans


# ============ 第 4 类：抢改/半截废句重起（false_start） ============


def _false_start_spans(
    texts: Sequence[str],
    normalized: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    n = len(normalized)

    for norm_idx, (raw_idx, text) in enumerate(normalized):
        next_word = normalized[norm_idx + 1][1] if norm_idx + 1 < n else ""
        next2_word = normalized[norm_idx + 2][1] if norm_idx + 2 < n else ""
        raw_txt = texts[raw_idx]

        # 4a. 短距同代词重起：
        #   - 独立形态：我当时|我|对|孩子 或 我|当时|我|对|孩子 -> 去掉第 2 个多余「我」
        #   - 粘连形态：我当时|我对|孩子 -> 标出「我对」中多余词内「我」(text_only)
        if norm_idx + 1 < n and len(text) >= 2 and text[0] in {"我", "你", "他", "她"}:
            pron = text[0]
            tail = text[1:]
            if tail in _RESTART_TIME_ADVERBS and not _has_trailing_punctuation(raw_txt):
                next_raw_idx = normalized[norm_idx + 1][0]
                next_raw_txt = texts[next_raw_idx]
                if next_word == pron and next2_word:
                    # 独立多余代词（如 我当时|[我]|对）
                    spans.append(
                        {
                            "start_token": next_raw_idx,
                            "end_token": next_raw_idx,
                            "kind": "restart",
                            "category": "false_start",
                            "text": next_raw_txt,
                            "reason": f"短距代词重起 ({text}[{pron}]{next2_word})",
                        }
                    )
                elif (
                    len(next_word) == 2
                    and next_word.startswith(pron)
                    and next_word[1] in {"对", "在", "跟", "把", "给", "就", "也", "都", "还", "想", "要", "是", "有"}
                ):
                    # 词内粘连重起（如 我当时|[我]对|孩子）
                    spans.append(
                        {
                            "start_token": next_raw_idx,
                            "end_token": next_raw_idx,
                            "kind": "restart",
                            "category": "false_start",
                            "text": pron,
                            "is_subtoken": True,
                            "partial_trim": {
                                "edits": [
                                    {
                                        "token_index": next_raw_idx,
                                        "replacement_text": next_raw_txt.replace(pron, "", 1),
                                    }
                                ]
                            },
                            "reason": f"词内粘连代词重起 ({text}[{pron}]{next_word[1:]})",
                        }
                    )

        # 拆词形态：我|当时|我|对
        if (
            norm_idx + 2 < n
            and text in {"我", "你", "他", "她"}
            and next_word in _RESTART_TIME_ADVERBS
            and next2_word == text
            and not _has_trailing_punctuation(raw_txt)
            and not _has_trailing_punctuation(texts[normalized[norm_idx + 1][0]])
        ):
            dup_raw_idx = normalized[norm_idx + 2][0]
            spans.append(
                {
                    "start_token": dup_raw_idx,
                    "end_token": dup_raw_idx,
                    "kind": "restart",
                    "category": "false_start",
                    "text": texts[dup_raw_idx],
                    "reason": f"短距代词重起 ({text}{next_word}[{text}])",
                }
            )

        # 4b. 「[就是]就像」/「赚钱|的就是|就像」抢改重起
        if text == "就是" and next_word in _JIUSHI_RESTART_FOLLOWERS and next_word != "就是":
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": raw_idx,
                    "kind": "restart",
                    "category": "false_start",
                    "text": raw_txt,
                    "reason": f"抢改重起 '[就是]+{next_word}'",
                }
            )
        elif text.endswith("就是") and len(text) > 2 and next_word in _JIUSHI_RESTART_FOLLOWERS and next_word != "就是":
            # 粘连形态如 的就是|就像 -> 仅字幕层净删「就是」保留「的」
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": raw_idx,
                    "kind": "restart",
                    "category": "false_start",
                    "text": "就是",
                    "is_subtoken": True,
                    "partial_trim": {
                        "edits": [
                            {
                                "token_index": raw_idx,
                                "replacement_text": raw_txt.replace("就是", "", 1),
                            }
                        ]
                    },
                    "reason": f"词内粘连抢改重起 ({text}+{next_word})",
                }
            )

        # 4c. 半截废句被新主语打断重起（如 [我能够]大家都在赚钱）
        if (
            norm_idx + 2 < n
            and text in _RESTART_SUBJECT_PRONOUNS
            and next_word in _RESTART_MODALS
            and not _has_trailing_punctuation(raw_txt)
            and any(next2_word.startswith(prefix) for prefix in _RESTART_NEW_SUBJECT_PREFIXES)
        ):
            end_raw_idx = normalized[norm_idx + 1][0]
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": end_raw_idx,
                    "kind": "restart",
                    "category": "false_start",
                    "text": _join_tokens(texts[raw_idx : end_raw_idx + 1]),
                    "reason": f"半截废句抢改重起 '[{text}{next_word}]+{next2_word}'",
                }
            )
        elif (
            norm_idx + 1 < n
            and len(text) >= 3
            and any(text.startswith(p) and text[len(p) :] in _RESTART_MODALS for p in _RESTART_SUBJECT_PRONOUNS)
            and any(next_word.startswith(prefix) for prefix in _RESTART_NEW_SUBJECT_PREFIXES)
        ):
            # 合并成单 token 的形态如 「我能够|大家都在」
            spans.append(
                {
                    "start_token": raw_idx,
                    "end_token": raw_idx,
                    "kind": "restart",
                    "category": "false_start",
                    "text": raw_txt,
                    "reason": f"半截废句抢改重起 '[{text}]+{next_word}'",
                }
            )

    return spans


def _keep_only_trailing_punct(text: str) -> str:
    idx = len(text)
    while idx > 0 and _is_boundary_character(text[idx - 1]):
        idx -= 1
    return text[idx:]


# ============ 区间合并与辅助 ============


_KIND_PRIORITY = {"filler": 0, "repeat": 1, "crutch_filler": 2, "restart": 3}


def _merge_spans(spans: list[dict[str, int | str]]) -> list[dict[str, int | str]]:
    ordered = sorted(
        spans,
        key=lambda span: (
            int(span["start_token"]),
            int(span["end_token"]),
            _KIND_PRIORITY.get(str(span["kind"]), 9),
        ),
    )
    merged: list[dict[str, int | str]] = []
    for span in ordered:
        start = int(span["start_token"])
        end = int(span["end_token"])
        if merged and start <= int(merged[-1]["end_token"]) + 1:
            merged[-1]["end_token"] = max(int(merged[-1]["end_token"]), end)
            continue
        merged.append({"start_token": start, "end_token": end, "kind": str(span["kind"])})
    return merged


def _merge_detailed_spans(
    spans: list[dict[str, Any]],
    texts: Sequence[str],
) -> list[dict[str, Any]]:
    """合并详细检测区间：
    - 整 token 区间：若重叠则合并，若相邻且同 category 则合并（如 嗯+嗯+嗯、就+就），不同 category 保留独立条目便于审计；
    - 词内半字区间（is_subtoken=True）：不与相邻整 token 混并；若已被整 token 完全覆盖则丢弃重复项。
    """
    whole = [dict(s) for s in spans if not s.get("is_subtoken", False)]
    sub = [dict(s) for s in spans if s.get("is_subtoken", False)]

    whole.sort(
        key=lambda s: (
            int(s["start_token"]),
            int(s["end_token"]),
            _KIND_PRIORITY.get(str(s["kind"]), 9),
        )
    )
    merged_whole: list[dict[str, Any]] = []
    for item in whole:
        s = int(item["start_token"])
        e = int(item["end_token"])
        if merged_whole:
            prev = merged_whole[-1]
            ps = int(prev["start_token"])
            pe = int(prev["end_token"])
            overlaps = s <= pe
            adjacent_same_cat = (
                (s == pe + 1)
                and (prev["category"] == item["category"])
                and (bool(prev.get("low_confidence", False)) == bool(item.get("low_confidence", False)))
            )
            if overlaps or adjacent_same_cat:
                new_e = max(pe, e)
                prev["end_token"] = new_e
                prev["text"] = _join_tokens(texts[ps : new_e + 1])
                if item.get("reason") and item["reason"] not in str(prev.get("reason") or ""):
                    prev["reason"] = f"{prev['reason']}; {item['reason']}"
                continue
        item["text"] = _join_tokens(texts[s : e + 1])
        merged_whole.append(item)

    # 过滤掉与整 token 已重叠的 subtoken 建议（避免重复编辑）
    occupied_whole: set[int] = set()
    for item in merged_whole:
        for idx in range(int(item["start_token"]), int(item["end_token"]) + 1):
            occupied_whole.add(idx)

    kept_sub: list[dict[str, Any]] = []
    seen_sub_ranges: set[tuple[int, int, str]] = set()
    for item in sorted(sub, key=lambda x: (int(x["start_token"]), int(x["end_token"]))):
        s = int(item["start_token"])
        e = int(item["end_token"])
        if any(idx in occupied_whole for idx in range(s, e + 1)):
            continue
        key = (s, e, str(item.get("text") or ""))
        if key in seen_sub_ranges:
            continue
        seen_sub_ranges.add(key)
        kept_sub.append(item)

    combined = merged_whole + kept_sub
    combined.sort(key=lambda x: (int(x["start_token"]), int(x["end_token"]), 1 if x.get("is_subtoken") else 0))
    return combined


def _covers_all_tokens(
    spans: Sequence[dict[str, Any]],
    token_count: int,
) -> bool:
    return bool(spans) and all(
        any(int(span["start_token"]) <= index <= int(span["end_token"]) for span in spans)
        for index in range(token_count)
    )


def _join_tokens(texts: Sequence[str]) -> str:
    output = ""
    for text in texts:
        if output and _is_ascii_alnum(output[-1]) and text and _is_ascii_alnum(text[0]):
            output += " "
        output += text
    return output


def _is_ascii_alnum(character: str) -> bool:
    # 仅字母之间补空格：数字序列（"1"/"7"/"0"/"0"）须连写还原成 "1700"。
    return "A" <= character <= "Z" or "a" <= character <= "z"
