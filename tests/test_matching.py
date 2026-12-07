"""Account matching: stored ID, then email domain, then name; people win."""
from sqlalchemy import select

from app.matching import decide, run_matching
from app.models import AccountLink


def _link(world, ops):
    return world.s.scalar(select(AccountLink).where(AccountLink.ops_account_id == ops.id,
                                                    AccountLink.status != "rejected"))


def test_stored_id_is_auto_confirmed(world):
    sales = world.sales("Contoso Ltd")
    ops = world.ops("Totally Different Name", source="ifs_cloud", salesforce_ref=sales.source_id)
    run_matching(world.s, world.now)
    link = _link(world, ops)
    assert (link.sales_account_id, link.method, link.score, link.status) == (sales.id, "stored_id", 100,
                                                                              "auto_confirmed")


def test_unique_email_domain_is_auto_confirmed(world):
    sales = world.sales("Fabrikam Rail plc", domain="fabrikam.com")
    world.sales("Other Co", domain="other.com")
    ops = world.ops("FABRIKAM RAIL", domain="fabrikam.com")
    run_matching(world.s, world.now)
    link = _link(world, ops)
    assert (link.sales_account_id, link.method, link.status) == (sales.id, "email_domain", "auto_confirmed")


def test_name_only_match_waits_for_a_person(world):
    sales = world.sales("Litware Energy Limited", domain="litware.com")
    ops = world.ops("LITWARE ENERGY LTD", domain="litware.co.uk")
    run_matching(world.s, world.now)
    link = _link(world, ops)
    assert link.method == "name" and link.status == "pending" and 75 <= link.score <= 94
    assert link.sales_account_id == sales.id


def test_personal_email_domains_are_ignored(world):
    world.sales("Alpha Ltd", domain="gmail.com")  # bad data in CRM
    ops = world.ops("Zeta Widgets", domain="gmail.com")
    run_matching(world.s, world.now)
    assert _link(world, ops) is None  # no domain match, and the names don't match


def test_weak_name_stays_unmatched(world):
    world.sales("Northwind Traders")
    ops = world.ops("Southridge Video")
    out = run_matching(world.s, world.now)
    assert _link(world, ops) is None and out["unmatched"] == 1


def test_rejection_is_respected_and_next_best_is_tried(world):
    first = world.sales("Coho Engineering Ltd", domain="coho.com")
    second = world.sales("Coho Engineering Group", domain="cohogroup.com")
    ops = world.ops("Coho Engineering", domain="cohoeng.co.uk")
    run_matching(world.s, world.now)
    proposed = _link(world, ops)
    decide(world.s, proposed.id, "reject", "sam", world.now)
    run_matching(world.s, world.now)
    nxt = _link(world, ops)
    assert nxt.sales_account_id != proposed.sales_account_id
    assert {proposed.sales_account_id, nxt.sales_account_id} == {first.id, second.id}


def test_person_confirmed_link_is_never_changed(world):
    sales = world.sales("Adatum Water plc", domain="adatum.com")
    ops = world.ops("Adatum Water", domain="adatum.co.uk")
    run_matching(world.s, world.now)
    link = _link(world, ops)
    decide(world.s, link.id, "confirm", "sam", world.now)
    better = world.sales("Adatum Water", domain="adatum.co.uk")  # a closer match appears later
    run_matching(world.s, world.now)
    kept = _link(world, ops)
    assert kept.id == link.id and kept.status == "confirmed" and kept.sales_account_id == sales.id != better.id


def test_simulated_world_gives_all_three_outcomes(seeded):
    with seeded.dashboard_session() as s:
        statuses = {l.status for l in s.scalars(select(AccountLink))}
        methods = {l.method for l in s.scalars(select(AccountLink))}
    assert {"auto_confirmed", "pending"} <= statuses
    assert methods == {"stored_id", "email_domain", "name"}
