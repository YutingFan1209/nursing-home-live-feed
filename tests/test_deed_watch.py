def test_add_kinds_labels_sales_refinancing_and_sale_loans():
    from scraper.deed_watch import add_kinds
    rows = [
        {"ccn": "1", "recorded": "2026-10-09", "doc_type": "mortgage agreement"},
        {"ccn": "2", "recorded": "2026-08-01", "doc_type": "deed"},
        {"ccn": "2", "recorded": "2026-08-01", "doc_type": "mortgage"},
        {"ccn": "3", "recorded": "2026-08-31", "doc_type": "sale (other)"},
        {"ccn": "4", "recorded": "2026-09-09", "doc_type": "memo of lease"},
        {"ccn": "5", "recorded": "2026-09-09", "doc_type": "assignment of leases"},
    ]
    add_kinds(rows)
    assert [r["kind"] for r in rows] == ["refinancing", "sale", "sale financing", "sale", "lease", "refinancing"]
