from finlab_online.portfolio.broker_history import _fill, _fills, estimate_tw_charges


def test_tw_charges_follow_symbol_and_sale_date():
    sales = [
        ("2018-01-02", "0050", 100),
        ("2018-01-02", "00679B", 0),
        ("2016-12-30", "00679B", 100),
        ("2018-01-02", "9105", 100),
        ("2018-01-02", "01001T", 0),
        ("2018-01-02", "2330", 300),
        ("2026-12-31", "00937D", 100),
        ("2027-01-01", "00937D", 0),
        ("2027-01-04", "00631L", 100),
        ("2027-01-04", "00632R", 100),
    ]
    fills = _fills(
        [
            _fill(f"{date} 13:30", symbol, action, 1000, 100)
            for date, symbol, _ in sales
            for action in ("buy", "sell")
        ]
    )

    result = estimate_tw_charges(fills, fee_ratio=0.001425)

    assert result["tax"].tolist() == [t for _, _, tax in sales for t in (0, tax)]
    assert result["fee"].eq(142).all()


def test_tw_charges_without_fills():
    result = estimate_tw_charges(_fills([]), fee_ratio=0.001425)
    assert result.empty
