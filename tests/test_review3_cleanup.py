"""Third review pass (Dec 21 2026), Cleanup: a row is never applied over a newer change, an applied plan is not
applied again, and Delete takes only the same person. Run: python tests/test_review3_cleanup.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_cleanup as T  # noqa: E402  (fakes for both accounts, temp DATA_DIR)
import cleanup  # noqa: E402
import store  # noqa: E402

s = store.load_settings()
s.update(address_lookup=False, osm_lookup=False)
store.save_settings(s)


def _apply(plan, ids, form=None):
    cleanup.state["log"] = []
    choice = cleanup.choices_from_form(plan["plan_id"], (form or {}).get, lambda n: [str(i) for i in ids]
                                       if n in ("item", "fix") else [])
    cleanup._apply(plan["plan_id"], choice, None)
    return "\n".join(cleanup.state["log"])


def test_a_row_whose_contact_changed_since_the_plan_is_skipped():
    """cs-K3-19 / cs-K3-22 / cs-K2-10."""
    T.mode("on")
    T.ms("AAM-stale", "Stale", "Example", "Stale@Example.com", "(559) 555-0310")   # capital letters: a tidy row
    plan = cleanup.build_plan()
    row = next(i for i in plan["items"] if i["kind"] == "tidy" and i["members"][0]["id"] == "AAM-stale")
    assert all("upd" in m for m in row["members"])
    T.ms_put("AAM-stale", dict(T.MS["AAM-stale"], jobTitle="Changed meanwhile"))   # edited after the plan
    card = next(c for c in cleanup.fix_cards(plan["items"]) if any(i["id"] == row["id"] for i in c))
    log = _apply(plan, [card[0]["id"]])
    assert "after the plan was made" in log, log
    assert T.MS["AAM-stale"]["emailAddresses"][0]["address"] == "Stale@Example.com"
    # the same plan can't be applied a second time
    log = _apply(plan, [card[0]["id"]])
    assert "applied already" in log, log


def test_delete_takes_only_the_same_person():
    """cs-K2-1 (High, fixed in 0.18.3): Ann Smith's Delete leaves Ann Jones on the same landline."""
    T.mode("on")
    T.ms("AAM-smith", "Ann", "Smith", "Ann.Smith@Example.com", "(559) 555-0300")
    T.gg("people/c-smith", "Ann", "Smith", "ann.smith@example.com", ["(559) 555-0300"])
    T.ms("AAM-jones", "Ann", "Jones", "ann.jones@example.com", "(559) 555-0300")
    T.gg("people/c-jones", "Ann", "Jones", "ann.jones@example.com", ["(559) 555-0300"])
    for m, g, n in (("AAM-smith", "people/c-smith", "Ann Smith"), ("AAM-jones", "people/c-jones", "Ann Jones")):
        store.x("INSERT INTO links(ms_id, g_id, name) VALUES(?,?,?)", (m, g, n))
    plan = cleanup.build_plan()
    row = next(i for i in plan["items"] if i["kind"] == "tidy" and i["members"][0]["id"] == "AAM-smith")
    card = next(c for c in cleanup.fix_cards(plan["items"]) if any(i["id"] == row["id"] for i in c))
    k = card[0]["id"]
    _apply(plan, [k], {f"fix_{k}_do": "delete_contact"})
    assert "AAM-jones" in T.MS and "people/c-jones" in T.G
    assert "AAM-smith" not in T.MS


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
