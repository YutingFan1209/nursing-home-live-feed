from pipeline.portfolios import portfolios


def _card(i, ccn, day, group="EDEN SENIOR CARE"):
    return {"id": i, "buyer": f"{i} LLC", "buyer_group": group, "ccns": [ccn], "states": ["PA"], "source_type": "chow",
            "deal_type": "ownership_change", "acquisition_date": day, "status": "confirmed", "facility_count": 1}


def test_group_price_sits_on_the_group_not_on_a_home():
    deals = [_card("a", "395364", "2025-02-01"), _card("b", "395344", "2025-02-01"), _card("c", "395374", "2025-02-01")]
    portfolios(deals)
    lead = [d for d in deals if d.get("portfolio")]
    assert len(lead) == 1 and lead[0]["portfolio"]["price"]["price_m"] == 63.0
    assert lead[0]["portfolio"]["price"]["homes"] == 6
    assert not any(d.get("deal_value_m") for d in deals)


def test_group_price_not_reused_for_a_later_sale_or_other_homes():
    later = [_card("a", "395364", "2026-12-31", "PRESTIGE"), _card("b", "395344", "2026-12-31", "PRESTIGE")]
    mixed = [_card("a", "395364", "2025-02-01"), _card("b", "999999", "2025-02-01")]
    for deals in (later, mixed):
        portfolios(deals)
        assert not any((d.get("portfolio") or {}).get("price") for d in deals)
