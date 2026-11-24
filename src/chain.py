"""产业链映射：把全球/产业级新闻主体映射到 A 股受益环节与候选方向。

只做可验证的传导关系；候选个股仍来自异动原因库/板块梯队，不联网、不生成代码。
新增主题时在此追加规则即可，generate.py 无需改动。
"""

# 每条规则：
#   name     规则名（日志用）
#   triggers 新闻中出现任一即触发（用具体主体，避免「算力」这类泛词天天触发）
#   links    受益环节关键词，按传导强度排序；前两项视为「核心环节」
#   logic    传导逻辑（写入提示词，供模型解释「为什么受益」）
#   max_core / max_other  从异动原因库挑选的候选数量上限
CHAIN_RULES = [
    {
        "name": "AI算力",
        "triggers": ("英伟达", "NVIDIA", "黄仁勋", "GB300", "B100", "B200", "Blackwell"),
        "links": ("光模块", "CPO", "光通信", "光芯片", "光器件", "铜缆", "PCB", "液冷"),
        "logic": (
            "AI 算力资本开支扩张 → 数据中心互联带宽升级 → 800G/1.6T 光模块与 CPO 出货量提升。"
            "除直接供货英伟达的环节外，光模块是弹性最大的受益方向，光芯片/光器件/铜缆/PCB/液冷为跟随环节"
        ),
        "max_core": 14,
        "max_other": 8,
    },
]


def match(news_text: str) -> list:
    """返回新闻命中的产业链规则（无命中返回空列表）。"""
    text = news_text or ""
    return [r for r in CHAIN_RULES if any(t in text for t in r["triggers"])]


# 环节代表股：仅用于在同一环节内排序（让候选表优先展示市场认知度高的标的），
# 不凭空生成个股——最终候选仍必须存在于异动原因库中。
LEADERS = (
    "中际旭创", "新易盛", "天孚通信", "光迅科技", "华工科技", "太辰光",
    "仕佳光子", "剑桥科技", "德科立", "联特科技", "光库科技", "博创科技",
)


def leader_rank(name: str) -> int:
    """代表股排序权重（越小越靠前；非代表股返回 99）。"""
    try:
        return LEADERS.index(name)
    except ValueError:
        return 99


def terms(rules: list) -> list:
    """按规则顺序合并受益环节关键词（去重）。"""
    out = []
    for r in rules:
        for t in r.get("links", ()):
            if t not in out:
                out.append(t)
    return out


def logic(rules: list) -> str:
    """合并传导逻辑说明。"""
    return "；".join(r.get("logic", "") for r in rules if r.get("logic"))