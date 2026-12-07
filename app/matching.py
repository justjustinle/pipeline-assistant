"""Links each ops customer (IFS Cloud, jobs app) to a Salesforce account.

Evidence, strongest first:
  1. stored ID   - the ops record carries the Salesforce Account ID      -> 100
  2. email domain - same company domain (personal mail domains ignored)  -> 96, or 88
                   if several accounts share the domain or the names disagree
  3. name        - cleaned-name similarity x 90 (an exact cleaned name = 90),
                   +4 if the email domains share a stem (contoso.com vs
                   contoso.co.uk). Never above 94, so a name is never auto-confirmed

Score 95+ is auto-confirmed. 75-94 waits on the review page for a person.
Below 75 the customer stays unmatched and shows in "unmatched %".

People win: a link a person confirmed is never changed by this job, and a pair a
person rejected is never proposed again.
"""
from collections import defaultdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import OPS_SOURCES, SALES_SOURCE, Account, AccountLink
from app.names import domain_stem, is_personal_domain, name_similarity

MACHINE_STATUSES = ("auto_confirmed", "pending")


def best_candidate(ops: Account, sales_by_id: dict, sales_by_domain: dict, sales: list[Account],
                   rejected: set[int]) -> tuple[Account, str, int] | None:
    if ops.salesforce_ref and ops.salesforce_ref in sales_by_id:
        acc = sales_by_id[ops.salesforce_ref]
        if acc.id not in rejected:
            return acc, "stored_id", 100
    if ops.domain and not is_personal_domain(ops.domain):
        cands = [a for a in sales_by_domain.get(ops.domain, []) if a.id not in rejected]
        if cands:
            best = max(cands, key=lambda a: name_similarity(ops.name, a.name))
            sim = name_similarity(ops.name, best.name)
            score = 96 if len(cands) == 1 and sim >= 0.5 else 88
            return best, "email_domain", score
    best, best_sim = None, 0.0
    for a in sales:
        if a.id in rejected:
            continue
        sim = name_similarity(ops.name, a.name)
        if sim > best_sim:
            best, best_sim = a, sim
    if best is None:
        return None
    score = round(best_sim * 90)
    if not is_personal_domain(ops.domain) and domain_stem(ops.domain) and \
            domain_stem(ops.domain) == domain_stem(best.domain):
        score += 4
    return best, "name", min(94, score)


def run_matching(session: Session, now: datetime) -> dict:
    sales = session.scalars(select(Account).where(Account.source == SALES_SOURCE,
                                                  Account.deleted_at.is_(None))).all()
    sales_by_id = {a.source_id: a for a in sales}
    sales_by_domain: dict[str, list[Account]] = defaultdict(list)
    for a in sales:
        if a.domain:
            sales_by_domain[a.domain].append(a)
    ops_accounts = session.scalars(select(Account).where(Account.source.in_(OPS_SOURCES),
                                                         Account.deleted_at.is_(None))).all()
    links_by_ops: dict[int, list[AccountLink]] = defaultdict(list)
    for link in session.scalars(select(AccountLink)):
        links_by_ops[link.ops_account_id].append(link)

    counts = {"auto_confirmed": 0, "pending": 0, "confirmed": 0, "unmatched": 0, "changed": 0}
    for ops in ops_accounts:
        links = links_by_ops.get(ops.id, [])
        if any(l.status == "confirmed" for l in links):
            counts["confirmed"] += 1
            continue
        rejected = {l.sales_account_id for l in links if l.status == "rejected"}
        active = next((l for l in links if l.status in MACHINE_STATUSES), None)
        cand = best_candidate(ops, sales_by_id, sales_by_domain, sales, rejected)

        if cand is None or cand[2] < settings.review_score:
            if active is not None:
                session.delete(active)
                counts["changed"] += 1
            counts["unmatched"] += 1
            continue

        acc, method, score = cand
        status = "auto_confirmed" if score >= settings.auto_confirm_score else "pending"
        counts[status] += 1
        if active is not None and active.sales_account_id == acc.id:
            if (active.method, active.score, active.status) != (method, score, status):
                active.method, active.score, active.status, active.updated_at = method, score, status, now
                counts["changed"] += 1
            continue
        if active is not None:
            session.delete(active)
            session.flush()
        session.add(AccountLink(ops_account_id=ops.id, sales_account_id=acc.id, method=method, score=score,
                                status=status, created_at=now, updated_at=now))
        counts["changed"] += 1
    session.commit()
    return counts


def decide(session: Session, link_id: int, decision: str, who: str, now: datetime) -> AccountLink:
    """A person confirms or rejects a proposed link."""
    if decision not in ("confirm", "reject"):
        raise ValueError("decision must be confirm or reject")
    link = session.get(AccountLink, link_id)
    if link is None:
        raise LookupError("link not found")
    link.status = "confirmed" if decision == "confirm" else "rejected"
    link.decided_by, link.decided_at, link.updated_at = who, now, now
    session.commit()
    return link
