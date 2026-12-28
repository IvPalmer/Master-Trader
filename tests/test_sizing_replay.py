import pytest

from research.evidence_tracks.sizing_replay import compare


def trade(key, start, end, change):
    return dict(trade_id=key, open_timestamp=start, close_timestamp=end, close_profit=change,
                nr_of_successful_entries=1, nr_of_successful_exits=1, is_open=False)


def test_only_settled_returns_are_reinvested():
    page = {"total_trades": 3, "trades": [
        trade(3, 4, 7, -.5), trade(1, 1, 3, .5), trade(2, 2, 5, .5)]}
    result = compare(page, .2)
    assert result["fixed"]["return"] == pytest.approx(.1)
    assert result["proportional"]["return"] == pytest.approx(.09)
    assert result["proportional"]["realized_max_drawdown"] == pytest.approx(.11 / 1.2)
    with pytest.raises(ValueError, match="overlapping"):
        compare(page, .6)
    with pytest.raises(ValueError, match="complete"):
        compare(dict(page, total_trades=4), .2)
