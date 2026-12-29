"""Safety rules the predeploy check enforces on every deploy's real export
(scripts/predeploy_check.py, limit 0 each): no held card, no dismissed or
merged-away card, no person's name on a person-to-person sale card."""
import scripts.predeploy_check as P

PERSON_URL = "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospice-all-owners#individuals-1-2026-08-19"


def card(i, **kw):
    return {"id": i, "source_type": "chow", "headline": [["Sale of ", "muted"], [f"Home {i}", ""]], **kw}


def person_card(i, **kw):
    return card(i, source_url=PERSON_URL, buyer_description="an individual owner", **kw)


def test_clean_export_passes():
    deals = [card("a"), card("b"), person_card("c", seller_description="2 individual owners")]
    assert P.safety_counts(deals, held={"zz"}, hidden={"yy"}) == \
        {"held_exported": 0, "hidden_exported": 0, "person_sale_names": 0}


def test_held_card_in_export_is_caught():
    assert P.safety_counts([card("a"), card("held1")], held={"held1"}, hidden=set())["held_exported"] == 1


def test_dismissed_or_merged_card_in_export_is_caught():
    deals = [card("a"), card("dismissed1"), card("merged1")]
    assert P.safety_counts(deals, held=set(), hidden={"dismissed1", "merged1"})["hidden_exported"] == 2


def test_person_name_on_person_sale_is_caught():
    for field in ("buyer", "seller", "acquiring_entity", "possible_buyer", "current_licensee"):
        d = person_card("p", **{field: "Jane Q Example"})
        assert P.names_on_person_sale(d) == ["Jane Q Example"], field
    d = person_card("p", cms_event={"owner": "John Example"})
    assert P.names_on_person_sale(d) == ["John Example"]
    d = person_card("p", operator_names=["Mary Example"])
    assert P.safety_counts([d], set(), set())["person_sale_names"] == 1


def test_company_names_and_other_cards_are_not_flagged():
    # A company buyer on a person-sale card is not a person's name
    assert P.names_on_person_sale(person_card("p", seller="Acme Hospice Holdings LLC")) == []
    # Cards that aren't person-to-person sales may name people (NY UCC, the reviewer's call)
    assert P.names_on_person_sale(card("u", buyer="Jane Q Example")) == []


def test_check_reports_violations():
    new = {"deals": [card("a"), card("held1"), person_card("p", buyer="Jane Q Example")]}
    live = {"deals": [card("a"), card("held1"), person_card("p")]}
    counts, lines = P.check(new, live, held={"held1"}, hidden=set())
    assert counts["held_exported"] == 1 and counts["person_sale_names"] == 1
    text = "\n".join(lines)
    assert "held card exported: held1" in text
    assert "Jane" not in text      # the report never prints the name itself


def test_person_sharing_a_field_with_a_company_is_caught():
    for v in ("Jane Q Example; Acme Hospice LLC", "Acme Hospice LLC; Jane Q Example",
              "Acme Hospice LLC and Jane Q Example", "Jane Q Example and 2 individual owner(s)"):
        assert P.names_on_person_sale(person_card("p", seller=v)) == [v], v


def test_company_lists_and_generic_wording_pass():
    for v in ("DR RICHARDS PLLC; J&B ASSISTED LIVING INC", "Hope and Joy Hospice LLC", "an individual owner",
              "Acme Hospice LLC and 2 individual owner(s)", "3 individual owners", "none listed"):
        assert P.names_on_person_sale(person_card("p", seller=v)) == [], v


def test_unreadable_hold_list_stops_the_check(monkeypatch, tmp_path):
    import pytest
    import evals.holds as H
    monkeypatch.setattr(H, "HOLDS", tmp_path / "holds.json")
    with pytest.raises(SystemExit):
        P.read_holds()
    for bad in ('{"a": {', "[]"):
        H.HOLDS.write_text(bad)
        with pytest.raises(SystemExit):
            P.read_holds()
    H.HOLDS.write_text('{"a": {}}')
    assert P.read_holds() == {"a"}
