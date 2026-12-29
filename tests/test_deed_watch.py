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


def test_kinds_use_nearby_deeds_and_the_existing_list():
    from scraper.deed_watch import add_kinds
    listed = [{"ccn": "1", "recorded": "2026-08-01", "doc_type": "deed", "kind": "sale"},
              {"ccn": "2", "recorded": "2026-08-03", "doc_type": "mortgage", "kind": "refinancing"},
              {"ccn": "4", "recorded": "8/3/26", "doc_type": "mortgage", "kind": "refinancing"}]
    new = [{"ccn": "1", "recorded": "2026-08-03", "doc_type": "mortgage"},
           {"ccn": "1", "recorded": "2026-11-03", "doc_type": "mortgage"},
           {"ccn": "2", "recorded": "2026-08-01", "doc_type": "deed"},
           {"ccn": "3", "recorded": "2026-08-01", "doc_type": "assignment of lease"},
           {"ccn": "3", "recorded": "2026-08-01", "doc_type": "mortgage assignment"}]
    add_kinds(new, listed)
    assert [r["kind"] for r in new] == ["sale financing", "refinancing", "sale", "lease assignment", "refinancing"]
    assert [r["kind"] for r in listed] == ["sale", "sale financing", "refinancing"]


def test_neighbouring_house_records_are_dropped():
    from scraper.deed_watch import plausible_near
    def near(**r):
        return plausible_near({"amount": "405000", "doc_type": "deed", **r})
    assert not near(doc_type="mortgage", **{"from": "SMITH, JOHN", "to": "ROCKET MORTGAGE, LLC"})
    assert not near(**{"from": "SMITH, JOHN", "to": "SMITH FAMILY TRUST"})
    assert not near(**{"from": "SMITH, JOHN", "to": "JANE SMITH CO-TRUSTEE"})
    assert near(doc_type="mortgage", **{"from": "WOODYCREST PROPCO LLC", "to": "VALLEY NATIONAL BANK"})
    assert near(**{"from": "SMITH, JOHN", "to": "PARK VIEW REALTY LLC"})
    assert near(amount="1500000", **{"from": "SMITH, JOHN", "to": "DOE, JANE"})


def test_near_sale_with_no_names_is_kept_and_marked():
    from scraper.deed_watch import NO_NAMES, plausible_near
    r = {"amount": "900000", "doc_type": "sale (other)", "from": "", "to": ""}
    assert plausible_near(r) and r["note"] == NO_NAMES


def _run(monkeypatch, tmp_path, rows):
    import scraper.deed_watch as D
    from unittest.mock import MagicMock
    monkeypatch.setattr(D, "DIR", tmp_path / "deeds")
    monkeypatch.setattr(D, "WATCH_CSV", tmp_path / "deed_watch.csv")
    monkeypatch.setattr(D, "philadelphia", lambda homes, since: [dict(r) for r in rows])
    return D, lambda: D.run(MagicMock(), force=True, places=["PHL"])


ROW = {"place": "Philadelphia", "ccn": "1", "home": "Home", "doc_type": "deed", "recorded": "2026-08-01",
       "amount": "10", "from": "A LLC", "to": "B LLC", "address": "1 MAIN ST", "doc_id": "PHL-2"}


def test_run_keeps_a_persons_own_columns(monkeypatch, tmp_path):
    import csv
    D, run = _run(monkeypatch, tmp_path, [ROW])
    D.WATCH_CSV.write_text("found,place,ccn,home,kind,doc_type,recorded,amount,from,to,address,doc_id,checked\n"
                           "2026-07-01,Philadelphia,1,Home,sale,deed,2026-06-01,10,X,Y,1 MAIN ST,PHL-1,called them\n")
    assert run()["new"] == 1
    rows = list(csv.DictReader(open(D.WATCH_CSV)))
    assert [(r["doc_id"], r["checked"]) for r in rows] == [("PHL-1", "called them"), ("PHL-2", "")]
    assert run()["new"] == 0


def test_failed_write_loses_nothing(monkeypatch, tmp_path):
    import pytest
    D, run = _run(monkeypatch, tmp_path, [ROW])
    D.WATCH_CSV.write_text("doc_id,kind,ccn,recorded,doc_type\nPHL-1,sale,1,2026-06-01,deed\n")
    before = D.WATCH_CSV.read_text()
    with monkeypatch.context() as m:
        m.setattr(D.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            run()
    assert D.WATCH_CSV.read_text() == before
    assert run()["new"] == 1          # not marked as seen by the failed run
