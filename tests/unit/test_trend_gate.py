import numpy as np
import pandas as pd
import pytest

from quant_system.strategy.trend_gate import gate_states, raw_market_gate, raw_semis_gate

DAYS = pd.bdate_range("2015-01-05", periods=12)
NAN = float("nan")
UP = {"close": 110.0, "ma50": 105.0, "ma200": 100.0, "ma200_slope20": 0.01}
DOWN = {"close": 90.0, "ma50": 95.0, "ma200": 100.0, "ma200_slope20": -0.01}
CALM = {"vix_term": 0.9, "credit_ratio": 1.1, "credit_ratio_ma50": 1.0}
WEAK = {"vix_term": 1.1, "credit_ratio": 0.9, "credit_ratio_ma50": 1.0}


def frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows).assign(session_date_ny=DAYS[: len(rows)])


def breadth(values) -> pd.Series:
    return pd.Series(values, index=DAYS[: len(values)], dtype=float)


def market(price: dict, share: float, risk: list[dict] | None = None) -> str:
    """State of the last of the ``len(risk)`` sessions (one session for G1)."""
    n = len(risk) if risk else 1
    out = raw_market_gate(
        frame([price] * n),
        breadth([share] * n),
        variant="G2" if risk else "G1",
        risk=frame(risk) if risk else None,
    )
    return out["raw_state"].iloc[-1]


def semis(price: dict) -> str:
    return raw_semis_gate(frame([price]))["raw_state"].iloc[0]


@pytest.mark.parametrize(
    "price,share,state",
    [
        (UP, 0.6, "UP"),
        (UP, 0.5, "UP"),
        (UP, 0.49, "UNCLEAR"),
        ({**UP, "close": 100.0}, 0.6, "UNCLEAR"),
        ({**UP, "ma200_slope20": 0.0}, 0.6, "UNCLEAR"),
        ({**UP, "close": 90.0}, 0.6, "UNCLEAR"),
        (DOWN, 0.4, "DOWN"),
        (DOWN, 0.5, "UNCLEAR"),
        ({**DOWN, "close": 100.0}, 0.4, "UNCLEAR"),
        ({**DOWN, "ma200_slope20": 0.0}, 0.4, "UNCLEAR"),
        ({**DOWN, "close": 110.0}, 0.4, "UNCLEAR"),
    ],
)
def test_market_g1_branches_and_equality(price, share, state) -> None:
    assert market(price, share) == state


@pytest.mark.parametrize(
    "price,state",
    [
        (UP, "UP"),
        ({**UP, "ma50": 110.0}, "UNCLEAR"),
        ({**UP, "ma200": 110.0}, "UNCLEAR"),
        ({**UP, "ma200_slope20": 0.0}, "UNCLEAR"),
        (DOWN, "DOWN"),
        ({**DOWN, "ma50": 90.0}, "UNCLEAR"),
        ({**DOWN, "ma200": 90.0}, "UNCLEAR"),
        ({**DOWN, "ma200_slope20": 0.0}, "UNCLEAR"),
    ],
)
def test_semis_g1_branches_and_equality(price, state) -> None:
    assert semis(price) == state


def test_g2_up_needs_credit_and_priority_over_vix_stress() -> None:
    assert market(UP, 0.6, [CALM]) == "UP"
    assert market(UP, 0.6, [{**CALM, "credit_ratio": 1.0}]) == "UNCLEAR"
    # Price says UP but credit fails while the VIX condition holds: UNCLEAR, not DOWN.
    assert market(UP, 0.6, [WEAK] * 5) == "UNCLEAR"
    # A price DOWN needs no credit or VIX condition.
    assert market(DOWN, 0.4, [CALM]) == "DOWN"


@pytest.mark.parametrize(
    "terms,state",
    [
        ([1.1, 0.9, 1.1, 0.9, 1.1], "DOWN"),
        ([1.1, 0.9, 0.9, 0.9, 1.1], "UNCLEAR"),
        ([1.1, 1.1, 1.0, 1.0, 1.1], "DOWN"),
        ([1.0, 1.0, 1.0, 1.1, 1.1], "UNCLEAR"),  # 1 is not above 1
        ([1.1, 1.1, 1.1, 0.9, 0.9, 0.9], "UNCLEAR"),  # only the last 5 sessions count
        ([NAN, 1.1, NAN, 1.1, 1.1], "DOWN"),
        ([1.1, NAN, NAN, 0.9, 1.1], "UNCLEAR"),
    ],
)
def test_g2_vix_three_of_five(terms, state) -> None:
    risk = [{**WEAK, "vix_term": term} for term in terms]
    assert market({**UP, "close": 90.0}, 0.6, risk) == state


def test_g2_down_needs_weak_credit() -> None:
    unclear = {**UP, "close": 90.0}
    assert market(unclear, 0.6, [WEAK] * 5) == "DOWN"
    assert market(unclear, 0.6, [{**WEAK, "credit_ratio": 1.0}] * 5) == "UNCLEAR"
    risk = frame([WEAK] * 5)
    out = raw_semis_gate(frame([{**UP, "close": 102.0}] * 5), variant="G2", risk=risk)
    assert out["raw_state"].iloc[-1] == "DOWN" and out["vix_stress"].iloc[-1]


@pytest.mark.parametrize(
    "missing",
    ["close", "ma200", "ma200_slope20", "breadth", "vix_term", "credit_ratio",
     "credit_ratio_ma50", "ma50"],
)  # fmt: skip
def test_any_missing_input_makes_terms_and_state_missing(missing) -> None:
    price, risk = dict(UP), dict(CALM)
    for row in (price, risk):
        if missing in row:
            row[missing] = NAN
    share = NAN if missing == "breadth" else 0.6
    if missing == "ma50":
        out = raw_semis_gate(frame([price]), variant="G2", risk=frame([risk]))
    else:
        out = raw_market_gate(
            frame([price]), breadth([share]), variant="G2", risk=frame([risk])
        )
    assert not out["inputs_available"].iloc[0]
    row = out.drop(columns=["session_date_ny", "inputs_available"]).iloc[0]
    assert row.isna().all(), row


def test_g1_ignores_risk_and_g2_without_risk_row_is_unavailable() -> None:
    assert market(UP, 0.6) == "UP"
    risk = frame([CALM]).assign(session_date_ny=DAYS[5:6])
    out = raw_market_gate(frame([UP]), breadth([0.6]), variant="G2", risk=risk)
    assert not out["inputs_available"].iloc[0] and pd.isna(out["raw_state"].iloc[0])
    with pytest.raises(ValueError, match="risk"):
        raw_market_gate(frame([UP]), breadth([0.6]), variant="G2")


def random_inputs():
    rng = np.random.default_rng(1)
    n = len(DAYS)
    price = frame(
        [
            {
                "close": rng.uniform(80, 120),
                "ma50": 100.0,
                "ma200": 100.0,
                "ma200_slope20": rng.uniform(-1, 1),
            }
            for _ in range(n)
        ]
    )
    risk = frame(
        [
            {"vix_term": rng.uniform(0.8, 1.3), "credit_ratio": rng.uniform(0.8, 1.2),
             "credit_ratio_ma50": 1.0}
            for _ in range(n)
        ]
    )  # fmt: skip
    return price, breadth(rng.uniform(0, 1, n)), risk


@pytest.mark.parametrize("gate", ["market", "semis"])
def test_future_rows_do_not_change_past_results(gate) -> None:
    price, share, risk = random_inputs()

    def run(price, share, risk):
        if gate == "market":
            return raw_market_gate(price, share, variant="G2", risk=risk)
        return raw_semis_gate(price, variant="G2", risk=risk)

    full, cut = run(price, share, risk), 7
    pd.testing.assert_frame_equal(run(price[:cut], share[:cut], risk[:cut]), full[:cut])

    order = [*range(cut), *reversed(range(cut, len(DAYS)))]

    def shuffle(data):
        out = data.iloc[order].copy()
        if isinstance(out, pd.Series):
            out.index = DAYS
        else:
            out["session_date_ny"] = DAYS
        return out.reset_index(drop=True) if isinstance(out, pd.DataFrame) else out

    pd.testing.assert_frame_equal(
        run(shuffle(price), shuffle(share), shuffle(risk))[:cut], full[:cut]
    )


def states(raws: str) -> list:
    """One letter per session: U(P), D(OWN), C (unclear), - (inputs unavailable)."""
    names = {"U": "UP", "D": "DOWN", "C": "UNCLEAR", "-": None}
    out = gate_states(
        pd.DataFrame(
            {
                "session_date_ny": pd.bdate_range("2015-01-05", periods=len(raws)),
                "raw_state": pd.array([names[c] for c in raws], dtype="string"),
                "inputs_available": [c != "-" for c in raws],
            }
        )
    )
    assert out["inputs_available"].tolist() == [c != "-" for c in raws]
    short = {"UP": "U", "DOWN": "D", "UNCLEAR": "C"}
    return "".join("." if pd.isna(v) else short[v] for v in out["state"])


@pytest.mark.parametrize(
    "raws,expected",
    [
        ("--UUUUUU", "..CCCCCU"),  # start: missing, then UNCLEAR; the first day does not count
        ("CUUUU", "CCCCC"),  # held for fewer than 5
        ("CUUUUU", "CCCCCU"),
        ("CUUUUUUUU", "CCCCCUUUU"),  # raw = S keeps S
        ("CUUUUUDDDDCDDDD", "CCCCCUUUUUUUUUU"),  # raw = S resets the count
        ("CUUUUUDDDDD", "CCCCCUUUUUD"),  # UP -> DOWN directly
        ("CDDDDUUUU", "CCCCCCCCC"),  # a change of target restarts the count
        ("CDDDDUUUUU", "CCCCCCCCCU"),
        ("CUUUU-UUUU", "CCCCCCCCCC"),  # a gap breaks the run
        ("CUUUU-UUUUU", "CCCCCCCCCCU"),
        ("CUUUUU--C", "CCCCCUUUU"),  # a gap keeps the state
    ],
)
def test_state_machine(raws, expected) -> None:
    assert states(raws) == expected


def test_state_machine_ignores_future_rows() -> None:
    raws = "-CUUUUUDDD-DDDDDCCCCCUU"
    full = states(raws)
    for cut in range(1, len(raws)):
        assert states(raws[:cut]) == full[:cut]
        assert states(raws[:cut] + raws[cut:][::-1])[:cut] == full[:cut]
