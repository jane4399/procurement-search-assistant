"""Offline intent routing for follow-up questions about the current search."""
from collections import Counter
from math import log, sqrt
import re
import unicodedata
from typing import Literal

from .ai_provider import Intent


LocalIntent = Intent | Literal["plan", "history"]

# Short, hand-authored examples only. Never train on user questions or mail.
_EXAMPLES: dict[LocalIntent, tuple[str, ...]] = {
    "recommend": (
        "Which supplier do you recommend", "Best vendor to call first", "Who should we contact",
        "Who has this in stock", "Who can supply", "Who sells this", "Where can I buy this",
        "优先联系谁", "推荐供应商", "推荐哪家商家", "谁有现货", "哪些公司能供货", "找谁买",
        "哪家能供货", "谁最有可能有货",
    ),
    "compare": (
        "Compare vendors", "Compare my options", "Pros and cons of each supplier",
        "Show the differences between the top suppliers", "Side by side comparison",
        "对比供应商", "比较这两家", "各家优缺点", "有哪些区别", "横向比较", "比较各个供应商",
    ),
    "price": (
        "Cheapest supplier", "Price", "Lowest price", "Best unit price", "Total cost", "How much will it cost",
        "How many cases to order", "Calculate packs and extra units", "Pack size",
        "Best supplier price", "哪家最便宜", "便宜的供应商", "比较价格", "价格最低",
        "单价最低", "总价多少", "多少钱", "需要几箱", "包装换算",
    ),
    "delivery": (
        "Fastest delivery", "Who can deliver on time", "Lead time", "Will it arrive by the deadline",
        "Who can deliver", "Delivery date", "Shipping time", "When can they ship",
        "Can they meet the ETA", "When will it arrive", "Earliest arrival date",
        "哪家能按时到货", "谁送货最快", "什么时候送到", "交期多久", "几天到货", "能赶上船期吗",
        "到货", "能送到吗", "ETA",
    ),
    "alternatives": (
        "Backup vendor", "Alternative suppliers", "Who else can supply this", "Other alternatives",
        "All vendors out of stock", "Usual suppliers unavailable", "Find a substitute",
        "备选商家", "还有哪些供应商", "找其他供应商", "全都没货", "缺货怎么办", "替代方案",
    ),
    "rfq": (
        "Draft a quote request", "Prepare an RFQ", "Write a quotation request", "RFQ",
        "Ask for a quote", "Quotation email template",
        "起草询价函", "写一封询价邮件", "请求报价", "生成询价单", "询价模板",
    ),
    "plan": (
        "What should I do next", "Build a sourcing plan", "Check risks", "Next steps",
        "Review sourcing risks and draft RFQ", "Are there risks", "下一步怎么办", "有何风险", "采购方案",
    ),
    "history": (
        "Similar cases", "Previous orders", "Order history", "Who did we buy from before",
        "Past purchases", "Have we bought this before", "以前买过吗", "类似案例", "以前找过谁", "历史采购记录",
    ),
    "clarify": (
        "Supplier", "Contact info", "Show me more", "What about this one",
        "Which one", "Help me", "供应商呢", "联系方式", "这个呢",
    ),
}

_STOP = set("a an the is are will do does i we it who what can you my our me for please they this of to by "
            "that these those about s".split())
_PLURALS = {"vendors", "suppliers", "options", "cases", "packs", "units", "costs", "prices", "times", "alternatives"}
_ALIASES = {"vendor": "supplier", "对比": "比较", "送到": "到货"}


def _tokens(text: str) -> list[str]:
    """English words and overlapping Chinese bigrams, with no segmentation model."""
    terms = []
    for word in re.findall(r"[a-z]+|[\u3400-\u9fff]+", text.casefold().replace("一下", "")):
        if word.isascii():
            if word not in _STOP:
                word = word[:-1] if word in _PLURALS else word
                terms.append(word)
        else:
            terms.extend(word[i:i + 2] for i in range(len(word) - 1))
    return [_ALIASES.get(term, term) for term in terms]


_DOCS = [(label, _tokens(example)) for label, phrases in _EXAMPLES.items() for example in phrases]
_DF = Counter(term for _, terms in _DOCS for term in set(terms))
_IDF = {term: 1 + log((len(_DOCS) + 1) / (count + 1)) for term, count in _DF.items()}


def _vector(terms: list[str]) -> dict[str, float]:
    # Count unknown words in the norm: a single familiar word in an unrelated
    # sentence should not score the same as a perfect match.
    # One unknown Chinese word can create multiple unmatched bigrams.
    weights = {
        term: count * _IDF.get(term, 3.0 if term.isascii() else 1.8)
        for term, count in Counter(terms).items()
    }
    norm = sqrt(sum(w * w for w in weights.values()))
    return {term: w / norm for term, w in weights.items()}


_INDEX = [(label, _vector(terms)) for label, terms in _DOCS]
_ACTION = re.compile(
    r"\b(send|delete|edit|update|cancel|place|submit|pay|purchase now)\b|发送|发给|删除|修改|下单|付款"
)
_PRICE = re.compile(r"\b(prices?|cheapest|costs?)\b|价格|单价|总价|便宜|多少钱")
_DELIVERY = re.compile(r"\b(deliver\w*|lead times?|arriv\w*|fastest|eta)\b|到货|交期|送到|船期|送货")


def classify(question: str) -> LocalIntent:
    """Maximum cosine per intent; abstain on weak or competing interpretations."""
    if not isinstance(question, str) or len(question) > 2048:
        return "clarify"
    text = unicodedata.normalize("NFKC", question).casefold()
    if _ACTION.search(text) or (_PRICE.search(text) and _DELIVERY.search(text)):
        return "clarify"
    query = _vector(_tokens(text))
    known = query.keys() & _IDF.keys()
    if known == {"next"}:
        return "clarify"
    if not known or known <= {"recommend", "compare", "推荐", "比较"} or known <= {"供应", "应商"}:
        return "clarify"
    # "Cheapest?" refers to the search; "cheapest [unknown topic]" may not.
    if len(query) > 1 and known <= {"price", "cost", "cheapest", "fastest", "delivery"}:
        return "clarify"
    scores: dict[LocalIntent, float] = dict.fromkeys(_EXAMPLES, 0.0)
    for label, vector in _INDEX:
        score = sum(w * query.get(term, 0.0) for term, w in vector.items())
        scores[label] = max(scores[label], score)
    best, second = sorted(scores, key=scores.__getitem__, reverse=True)[:2]
    if scores[best] < 0.48 or scores[best] - scores[second] < 0.10:
        return "clarify"
    return best
