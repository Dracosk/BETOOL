"""Minimal Betano reference registry for regulation-time goal selections."""

from ml.targets import (
    DEFAULT_GOAL_LINES, DOUBLE_CHANCE, GOAL_COUNTS, goal_line_column, normalize_goal_lines,
)


REGISTRY_VERSION = "goals-v1"


def _selection(
    key, market, selection, *, label=None, value=True, operator=None,
    side=None, line=None, period="regulation", rule=None, outcomes=(),
    conditional_equivalence=None,
):
    return {
        "registry_version": REGISTRY_VERSION,
        "selection_id": key,
        "phenomenon": "goals",
        "provider": "betano",
        "market": market,
        "selection": selection,
        "scope": "team" if side is not None else "match",
        "side": side,
        "operator": operator,
        "line": line,
        "period": period,
        "label_source": "ml.targets.goal_targets" if label else None,
        "label": label,
        "label_value": value if label else None,
        "outcomes_1x2": outcomes,
        "conditional_equivalence": conditional_equivalence,
        "settlement_rule": rule,
        "verification": "pending",
        "settlement_enabled": False,
    }


def goal_market_registry(*, lines=DEFAULT_GOAL_LINES):
    """Return candidate sporting mappings and separate pending commercial products."""
    normalized = normalize_goal_lines(lines)
    rows = [
        _selection(
            f"result_{outcome}", "resultado del partido", outcome,
            label="result_1x2", value=outcome, outcomes=(outcome,),
            rule="Confirm regulation time, interruptions and voids.",
        ) for outcome in ("1", "x", "2")
    ]
    rows.extend(
        _selection(
            f"btts_{value}", "ambos equipos anotan", selection, label=f"btts_{value}",
            rule="Confirm both teams score in regulation time and void conditions.",
        )
        for value, selection in (("yes", "si"), ("no", "no"))
    )
    rows.extend(
        _selection(
            f"double_chance_{selection}", "doble oportunidad", selection,
            label=f"double_chance_{selection}", outcomes=outcomes,
            rule="Confirm the union of two regulation 1X2 outcomes under compatible rules.",
        )
        for selection, outcomes in DOUBLE_CHANCE.items()
    )
    for scope in GOAL_COUNTS:
        market = "goles totales mas/menos"
        side = None if scope == "match" else scope
        if side is not None:
            market = f"<equipo> - {market}"
        for line in normalized:
            for operator, archived in (("over", "mas de"), ("under", "menos")):
                column = goal_line_column(scope, operator, line)
                rows.append(_selection(
                    column, market, f"{archived} {line}", label=column,
                    side=side, operator=operator, line=line,
                    rule="Confirm regulation count, team attribution and void conditions.",
                ))
    rows.extend([
        _selection(
            "super_odds", "resultado del partido supercuotas", None, period=None,
            rule="Confirm early payout and the event sequence.",
        ),
        _selection(
            "whole_goal_line", "goles totales mas/menos", None,
            rule="Confirm push rules on the whole-goal line.",
        ),
        _selection(
            "draw_no_bet", "apuesta sin empate", "<equipo>",
            rule="Confirm push on a draw and void conditions.",
        ),
        _selection(
            "asian_handicap", None, None, period=None,
            rule="Confirm period, sign of the line, pushes and partial settlement.",
            conditional_equivalence="Home +0.5 matches 1X with the same period and settlement.",
        ),
        _selection(
            "next_goal", "proximo gol", None, period=None,
            rule="Requires an ordered goal sequence and verified settlement.",
        ),
        _selection(
            "first_half_result", "resultado primer tiempo", None, period="first_half",
            rule="Requires the first-half score and verified settlement.",
        ),
        _selection(
            "btts_or_total", "ambos equipos anotan o mas de 2.5", None,
            rule="Confirm the combined outcome and void conditions.",
        ),
    ])
    return rows
