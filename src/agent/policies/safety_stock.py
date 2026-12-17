"""Safety stock guidance and conservative checks for Chinese procurement examples."""
import re
import unicodedata
from decimal import Decimal


SAFETY_STOCK_GUIDANCE = (
    "解释安全库存时，先统一时间和数量单位。平均用量×正常交期是正常需求；"
    "安全库存是应对需求波动或额外延迟的缓冲；再订货点=正常交期需求+安全库存。"
    "举例要说明假设并分开计算。只有偶发峰值时，不能据此断定唯一的安全库存。"
)

_NUMBER = r"\d{1,10}(?:\.\d{1,4})?"
_QUANTITY = rf"(?P<count>{_NUMBER})(?P<scale>万?)(?P<unit>片|颗|个|件|只|套)"
_RATE = re.compile(
    rf"(?:每(?P<every>[天日周月])|(?P<avg>[日周月])均|平均(?P<period>[日周月]))"
    rf"(?:用量|用|消耗量?|需求量?|耗用量?)?[为是:]?{_QUANTITY}"
)
_LEAD = re.compile(rf"(?:交期|交货期|采购周期)[为是:]?(?P<length>{_NUMBER})个?(?P<period>[天日周月])")
_NORMAL = r"(?:正常(?:采购)?交货?期(?:内)?的?|(?:采购)?交货?期(?:内|期间)?的?(?:正常|平均|常规))(?:需求量?|消耗量?|用量)"
# Do not treat the last operand of a reorder-point equation as its subject.
_SUBJECT = r"(?<![=+\-−减])(?<!减去)(?<!扣除)安全库存"
_FORMULA = re.compile(
    rf"{_SUBJECT}(?:=|就是|是|等于|为)(?:{_NORMAL}|"
    r"(?:平均[日周月]?|[日周月]均)(?:需求量?|消耗量?|用量)[×*xX](?:正常)?(?:采购)?交货?期)"
    rf"(?:={_NUMBER}万?(?:片|颗|个|件|只|套)?)?(?=$|,)"
)
# A buffer can equal the normal requirement by coincidence. Require an explicit purpose, too.
_COVERAGE = re.compile(
    rf"(?:{_SUBJECT}[为是=:]?|(?:额外)?备(?:货)?){_QUANTITY}(?:左右)?(?:作为安全库存)?"
    rf",?(?:用来|用于|以)?覆盖{_NORMAL}(?=$|,|并)"
)


def is_safety_stock_question(question: str) -> bool:
    return "安全库存" in question and bool(re.search(
        r"解释|什么|概念|含义|定义|区别|举例|怎么算|如何算|计算|公式|怎么定|如何确定|再订货点", question
    ))


def _quantity(match: re.Match) -> Decimal:
    return Decimal(match["count"]) * (10000 if match["scale"] else 1)


def _normal_demand(text: str, claim: re.Match) -> str | None:
    rates, leads = list(_RATE.finditer(text)), list(_LEAD.finditer(text))
    if len(rates) != 1 or len(leads) != 1:
        return None
    rate, lead = rates[0], leads[0]
    period = rate["every"] or rate["avg"] or rate["period"]
    if period.replace("天", "日") != lead["period"].replace("天", "日") or rate["unit"] != claim["unit"]:
        return None
    amount, duration = _quantity(rate), Decimal(lead["length"])
    normal = amount * duration
    if normal <= 0 or normal != _quantity(claim):
        return None
    unit = rate["unit"]
    return f"正常交期需求为 {amount:f} {unit}/{period} × {duration:f} {period} = {normal:f} {unit}"


def check_safety_stock(question: str, answer: str) -> dict | None:
    """Fail explicit conflation only. Unclear claims need human review."""
    if not is_safety_stock_question(question):
        return None
    text = re.sub(r"\s+|\*\*|\x60", "", unicodedata.normalize("NFKC", answer))

    def result(passed, evidence):
        return {"rule": "safety_stock", "name": "区分安全库存和正常交期需求",
                "passed": passed, "evidence": evidence}

    uncertain_claim = False
    for sentence in re.split(r"[。!;?]", text):
        if re.search(r"错误|误区|误解|不应|不能|并非|并不|不是|不要|不等于|不对|反例", sentence):
            continue
        if _FORMULA.search(sentence):
            return result(False, "回答把正常交期需求直接定义为安全库存，缺少应对波动的额外缓冲。")
        for claim in _COVERAGE.finditer(sentence):
            if "安全库存" not in claim[0]:
                continue
            normal = _normal_demand(text, claim)
            if normal:
                return result(False, f"{normal}。回答把这部分正常消耗算作安全库存。")
            uncertain_claim = True
    if (not uncertain_claim and "安全库存" in text and re.search(r"波动|延迟|延误|不确定", text)
            and re.search(r"额外|缓冲", text) and not re.search(r"不(?:是|属于)[^。!;?]{0,16}(?:额外|缓冲)", text)):
        return result(True, "回答说明了应对波动或延误的额外缓冲。")
    return result(None, "现有信息不足以核对正常需求和额外缓冲，请人工复核。")
