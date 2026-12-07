"""토론 카드(M11)의 입력 모양과 검사. show_debate(`tools/report.py`)가 쓴다.

카드는 debate 에이전트의 찬반 답과 검증 결과를 그대로 옮긴 것이다. 카드 위의 숫자는 여기에 없다.
backtest_id가 있으면 결과 화면이 get_backtest_chart로 서버가 저장한 숫자를 꺼낸다.
"""

from typing import NotRequired, TypedDict

from pydantic import ConfigDict, with_config

MODES = ("subagents", "main_only")
MAX_IDEA = 300
MAX_CLAIM = 400
MAX_EVIDENCE = 200
# 검증 문장은 여러 숫자를 대조해 길어진다(200자에서 claude.ai 토론이 한 번 막혔다, 2026-12-04).
MAX_MISMATCH = 1000
# 칸 → 넣을 수 있는 근거 수. 1라운드는 셋, 2라운드 반박은 둘까지(debate 에이전트 6·7번).
MAX_POINTS = {"pro": 3, "con": 3, "pro_rebuttal": 2, "con_rebuttal": 2}
MAX_MISMATCHES = 10


@with_config(ConfigDict(extra="forbid"))
class DebatePoint(TypedDict):
    """근거 하나. evidence는 자료의 어느 숫자에 기대는지다."""

    claim: str
    evidence: str


@with_config(ConfigDict(extra="forbid"))
class DebateCard(TypedDict):
    """토론 카드. pro·con은 1라운드, *_rebuttal은 2라운드, mismatches는 검증 담당이 짚은 숫자.

    backtest_id는 backtest_strategy 결과의 data.backtest_id(백테스트가 없으면 null). mode는
    "subagents"(서브에이전트가 토론) 또는 "main_only"(메인이 찬성·반대를 차례로 씀).
    """

    backtest_id: int | None
    idea: str
    pro: list[DebatePoint]
    con: list[DebatePoint]
    pro_rebuttal: NotRequired[list[DebatePoint]]
    con_rebuttal: NotRequired[list[DebatePoint]]
    mismatches: NotRequired[list[str]]
    mode: str


def card_problem(card: DebateCard) -> str | None:
    """길이·개수·모드가 맞으면 None, 아니면 고칠 말."""
    if card["mode"] not in MODES:
        return 'card.mode는 "subagents" 또는 "main_only"입니다.'
    if not 0 < len(card["idea"]) <= MAX_IDEA:
        return f"card.idea는 사용자 말 그대로 1~{MAX_IDEA}자입니다."
    for field, most in MAX_POINTS.items():
        points: list[DebatePoint] = card.get(field, [])
        if len(points) > most:
            return f"card.{field}는 {most}개까지입니다."
        for point in points:
            if not 0 < len(point["claim"]) <= MAX_CLAIM or len(point["evidence"]) > MAX_EVIDENCE:
                claim, evidence = f"1~{MAX_CLAIM}자", f"{MAX_EVIDENCE}자까지"
                return f"card.{field}의 claim은 {claim}, evidence는 {evidence}입니다."
    mismatches = card.get("mismatches", [])
    if len(mismatches) > MAX_MISMATCHES or any(len(m) > MAX_MISMATCH for m in mismatches):
        return f"card.mismatches는 {MAX_MISMATCHES}개, 하나에 {MAX_MISMATCH}자까지입니다."
    return None
