"""Makes the fake source systems behave like busy real ones.

seed()  builds a believable starting world:
  - Salesforce holds sales accounts for both businesses, with renewal/upsell deals.
  - IFS Cloud holds IFS's customers and work orders. Most customers carry the
    Salesforce Account ID in a custom field; some don't.
  - The jobs app holds the acquired company's customers and jobs. It has never
    heard of Salesforce, and its customer names and email domains drift from
    what sales typed ("Contoso Ltd" vs "CONTOSO LIMITED", contoso.co.uk vs .com).
  - Some jobs are already more than 48h past SLA; a few will cross that line
    over the next hours, so the dashboard moves during a demo.

tick()  is one minute of business: deals move stage and amount, new jobs arrive,
jobs get finished, a few records get deleted at source, and now and then a
broken record is written (no account, no SLA date) that our sync must quarantine.
Broken records are sometimes fixed later, as a data steward would.
"""
import random
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.sources.models import (
    IfsCustomer,
    IfsWorkOrder,
    JobsAppCustomer,
    JobsAppJob,
    SfAccount,
    SfOpportunity,
    SimSettings,
)

BASES = [
    "Northwind", "Contoso", "Fabrikam", "Litware", "Tailspin", "Woodgrove", "Adatum", "Proseware",
    "Wingtip", "Lucerne", "Trey", "Alpine Ski", "Coho", "Datum", "Fourth Coffee", "Humongous",
    "Lamna", "Liberty", "Nod", "Southridge", "VanArsdel", "Wide World", "Relecloud", "Bellows",
    "Munson", "Fincher", "Consolidated", "Blue Yonder", "Graphic", "Tasmanian", "Woodbridge",
    "Kestrel", "Harbour", "Granite", "Meridian", "Pinnacle", "Redwood", "Summit", "Thornbury",
    "Ashford", "Brightwater", "Calder", "Dunmore", "Elmstead", "Fairhaven", "Glenrock", "Holloway",
    "Ironbridge", "Juniper", "Kingsley", "Larkspur", "Millbrook", "Northgate", "Oakridge", "Penrose",
    "Quayside", "Riverside", "Stanmore", "Tidewell", "Upland", "Valemont", "Westerly",
]
INDUSTRIES = ["Utilities", "Energy", "Rail", "Aerospace", "Logistics", "Water", "Telecom",
              "Engineering", "Facilities", "Mining", "Defence", "Construction"]
LEGAL = ["Ltd", "plc", "Inc", "Group", "Limited", "Holdings"]
OPEN_STAGES = ["Prospecting", "Qualification", "Proposal", "Negotiation"]
PERSONAL_DOMAINS = ["gmail.com", "outlook.com", "hotmail.co.uk"]
JOB_TITLES = ["Boiler inspection", "Pump replacement", "Fault call-out", "Annual service",
              "Sensor recalibration", "Network outage", "HVAC repair", "Safety audit",
              "Firmware rollout", "Generator test", "Valve leak", "Meter install"]

N_IFS_ACCOUNTS = 36
N_ACQ_ACCOUNTS = 22
N_CROSS_SELL = 3      # acquired-company jobs customers whose sales owner is the IFS side
N_ORPHANS = 3         # jobs-app customers sales has never heard of


def slug(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def sf_id(prefix: str, n: int) -> str:
    return f"{prefix}SIM{n:09d}AAA"  # 18 chars, like a real Salesforce ID


def _money(rng: random.Random, lo: int = 5_000, hi: int = 250_000) -> Decimal:
    return Decimal(int(rng.uniform(lo, hi) / 500) * 500)


def _name_variant(rng: random.Random, name: str) -> str:
    """How the same company gets typed differently in another system."""
    base = name.rsplit(" ", 1)[0]
    variants = [
        name.upper(),
        name.replace("Ltd", "Limited").replace("Inc", "Incorporated"),
        base,
        f"{base} UK",
        base.replace(" ", "") + " " + name.rsplit(" ", 1)[1],
        name.replace("&", "and"),
        base + " (Service)",
    ]
    return rng.choice(variants)


def get_settings(s: Session) -> SimSettings:
    cfg = s.get(SimSettings, 1)
    if cfg is None:
        cfg = SimSettings(id=1, rate_429=0.0, fail_next=0, bad_record_rate=0.15, outage=None, ticks=0)
        s.add(cfg)
        s.flush()
    return cfg


def is_seeded(sim: Session) -> bool:
    cfg = sim.get(SimSettings, 1)
    return bool(cfg and cfg.seeded_at)


def seed(sim: Session, jobs: Session, now: datetime, rng: random.Random | None = None) -> dict:
    rng = rng or random.Random()
    bases = rng.sample(BASES, N_IFS_ACCOUNTS + N_ACQ_ACCOUNTS)
    accounts: list[SfAccount] = []
    for i, base in enumerate(bases):
        unit = "IFS" if i < N_IFS_ACCOUNTS else "Acquired"
        name = f"{base} {rng.choice(INDUSTRIES)} {rng.choice(LEGAL)}"
        tld = rng.choice([".com", ".co.uk"])
        accounts.append(SfAccount(
            id=sf_id("001", i + 1), name=name, website=f"www.{slug(base)}{tld}",
            business_unit=unit, system_modstamp=now - timedelta(days=rng.uniform(1, 90)),
        ))
    sim.add_all(accounts)

    n_opp = 0
    for acc in accounts:
        for _ in range(rng.choice([1, 2, 2, 3])):
            n_opp += 1
            sim.add(_new_opportunity(rng, n_opp, acc.id, now, backdate=True))

    # IFS Cloud customers: one per IFS sales account, plus two sales never sold to.
    ifs_customers = []
    for i, acc in enumerate([a for a in accounts if a.business_unit == "IFS"]):
        domain = acc.website.removeprefix("www.")
        roll = rng.random()
        cust = IfsCustomer(
            customer_id=f"C{1000 + i}",
            name=acc.name if rng.random() < 0.7 else _name_variant(rng, acc.name),
            email=f"service@{domain}",
            salesforce_account_id=acc.id if roll < 0.8 else None,
            changed_date=now - timedelta(days=rng.uniform(1, 60)),
        )
        if roll >= 0.9:  # no stored ID and a contractor's email: only the name can match
            cust.email = f"facilities@{slug(acc.name.split()[0])}-contractors.com"
        ifs_customers.append(cust)
    for j, base in enumerate(rng.sample([b for b in BASES if b not in bases], 2)):
        ifs_customers.append(IfsCustomer(
            customer_id=f"C{1900 + j}", name=f"{base} Council", email=f"ops@{slug(base)}council.gov.uk",
            salesforce_account_id=None, changed_date=now - timedelta(days=rng.uniform(1, 60)),
        ))
    sim.add_all(ifs_customers)

    # Jobs app customers: the acquired company's own records.
    acq = [a for a in accounts if a.business_unit == "Acquired"]
    cross = rng.sample([a for a in accounts if a.business_unit == "IFS"], N_CROSS_SELL)
    jobs_customers = []
    for acc in acq + cross:
        base_domain = acc.website.removeprefix("www.")
        roll = rng.random()
        if roll < 0.55:
            email = f"ops@{base_domain}"
        elif roll < 0.8:  # regional domain: .com in Salesforce, .co.uk in the jobs app
            email = "ops@" + (base_domain.replace(".com", ".co.uk") if base_domain.endswith(".com")
                              else base_domain.replace(".co.uk", ".com"))
        else:
            email = f"{slug(acc.name.split()[0])}.ops@{rng.choice(PERSONAL_DOMAINS)}"
        jobs_customers.append(JobsAppCustomer(
            company_name=_name_variant(rng, acc.name), contact_email=email,
            created_at=now - timedelta(days=rng.uniform(100, 900)),
            updated_at=now - timedelta(days=rng.uniform(1, 60)),
        ))
    for base in rng.sample([b for b in BASES if b not in bases], N_ORPHANS):
        jobs_customers.append(JobsAppCustomer(
            company_name=f"{base} Property Services", contact_email=f"info@{slug(base)}property.com",
            created_at=now - timedelta(days=rng.uniform(100, 900)),
            updated_at=now - timedelta(days=rng.uniform(1, 60)),
        ))
    jobs.add_all(jobs_customers)
    jobs.flush()

    # History of jobs over the last three weeks.
    wo_no = 50000
    for cust in ifs_customers:
        for _ in range(rng.randint(1, 5)):
            wo_no += 1
            created, sla, completed = _job_times(rng, now)
            sim.add(IfsWorkOrder(
                wo_no=wo_no, customer_id=cust.customer_id, description=rng.choice(JOB_TITLES),
                objstate="Finished" if completed else rng.choice(["Released", "Started"]),
                sla_deadline=sla, completed_date=completed, changed_date=completed or created,
            ))
    for cust in jobs_customers:
        for _ in range(rng.randint(1, 5)):
            created, sla, completed = _job_times(rng, now)
            jobs.add(JobsAppJob(
                customer_id=cust.id, title=rng.choice(JOB_TITLES),
                status="done" if completed else rng.choice(["open", "in_progress"]),
                sla_due_at=sla, completed_at=completed, created_at=created, updated_at=completed or created,
            ))

    # A few open jobs about to cross the 48h-late line, so numbers move in a demo.
    for k in range(4):
        sla = now - timedelta(hours=48) + timedelta(minutes=rng.uniform(5, 240))
        if k % 2 == 0:
            wo_no += 1
            sim.add(IfsWorkOrder(wo_no=wo_no, customer_id=rng.choice(ifs_customers).customer_id,
                                 description=rng.choice(JOB_TITLES), objstate="Started", sla_deadline=sla,
                                 completed_date=None, changed_date=sla - timedelta(hours=24)))
        else:
            jobs.add(JobsAppJob(customer_id=rng.choice(jobs_customers).id, title=rng.choice(JOB_TITLES),
                                status="in_progress", sla_due_at=sla, completed_at=None,
                                created_at=sla - timedelta(hours=24), updated_at=sla - timedelta(hours=24)))

    cfg = get_settings(sim)
    cfg.seeded_at = now
    sim.commit()
    jobs.commit()
    return {"sf_accounts": len(accounts), "opportunities": n_opp, "ifs_customers": len(ifs_customers),
            "jobs_app_customers": len(jobs_customers)}


def _job_times(rng: random.Random, now: datetime) -> tuple[datetime, datetime, datetime | None]:
    created = now - timedelta(hours=rng.uniform(2, 21 * 24))
    sla = created + timedelta(hours=rng.choice([24, 48, 72]))
    if sla + timedelta(hours=48) < now:
        done = rng.random() < 0.85
    else:
        done = rng.random() < 0.4
    completed = None
    if done:
        completed = min(now, created + timedelta(hours=rng.uniform(2, (sla - created).total_seconds() / 3600 + 30)))
    return created, sla, completed


def _new_opportunity(rng: random.Random, n: int, account_id: str, now: datetime, backdate=False) -> SfOpportunity:
    kind = rng.choices(["New Business", "Renewal", "Upsell"], weights=[3, 5, 3])[0]
    closed = backdate and rng.random() < 0.25
    stage = rng.choice(["Closed Won", "Closed Lost"]) if closed else rng.choice(OPEN_STAGES)
    return SfOpportunity(
        id=sf_id("006", n), account_id=account_id, name=f"{kind} {now.year + rng.choice([0, 1])}",
        type=kind, stage_name=stage, amount=_money(rng),
        close_date=date.today() + (timedelta(days=-rng.randint(1, 120)) if closed else timedelta(days=rng.randint(5, 180))),
        is_closed=closed,
        system_modstamp=now - timedelta(days=rng.uniform(0.1, 30)) if backdate else now,
    )


def _next_sf_number(sim: Session, model) -> int:
    last = sim.scalar(select(func.max(model.id)))
    return int(last[6:15]) + 1 if last else 1


def tick(sim: Session, jobs: Session, now: datetime, rng: random.Random | None = None) -> dict:
    """One minute of business activity in all three source systems."""
    rng = rng or random.Random()
    cfg = get_settings(sim)
    changes = {"deal_updates": 0, "new_deals": 0, "closed_deals": 0, "deleted_deals": 0,
               "new_jobs": 0, "completed_jobs": 0, "deleted_jobs": 0, "bad_records": 0, "fixed_records": 0}

    open_opps = sim.scalars(select(SfOpportunity).where(SfOpportunity.is_closed.is_(False),
                                                         SfOpportunity.account_id.is_not(None))).all()
    for opp in rng.sample(open_opps, min(len(open_opps), rng.randint(1, 3))):
        if rng.random() < 0.5 and opp.stage_name in OPEN_STAGES[:-1]:
            opp.stage_name = OPEN_STAGES[OPEN_STAGES.index(opp.stage_name) + 1]
        else:
            opp.amount = max(Decimal(1000), (opp.amount or Decimal(0)) + _money(rng, -20_000, 30_000))
        opp.system_modstamp = now
        changes["deal_updates"] += 1
    if open_opps and rng.random() < 0.2:
        opp = rng.choice(open_opps)
        opp.is_closed, opp.stage_name, opp.system_modstamp = True, rng.choice(["Closed Won", "Closed Lost"]), now
        opp.close_date = now.date()
        changes["closed_deals"] += 1
    if rng.random() < 0.25:
        acc = rng.choice(sim.scalars(select(SfAccount)).all())
        sim.add(_new_opportunity(rng, _next_sf_number(sim, SfOpportunity), acc.id, now))
        changes["new_deals"] += 1
    if open_opps and rng.random() < 0.06:  # deleted in Salesforce: no delta query will ever say so
        sim.delete(rng.choice(open_opps))
        changes["deleted_deals"] += 1

    # Jobs arrive and get finished, in both ops systems.
    ifs_customers = sim.scalars(select(IfsCustomer)).all()
    jobs_customers = jobs.scalars(select(JobsAppCustomer)).all()
    for _ in range(rng.randint(0, 2)):
        sla = now + timedelta(hours=rng.choice([24, 48, 72]))
        if rng.random() < 0.55:
            sim.add(IfsWorkOrder(wo_no=(sim.scalar(select(func.max(IfsWorkOrder.wo_no))) or 50000) + 1,
                                 customer_id=rng.choice(ifs_customers).customer_id,
                                 description=rng.choice(JOB_TITLES), objstate="Released",
                                 sla_deadline=sla, completed_date=None, changed_date=now))
            sim.flush()
        else:
            jobs.add(JobsAppJob(customer_id=rng.choice(jobs_customers).id, title=rng.choice(JOB_TITLES),
                                status="open", sla_due_at=sla, completed_at=None, created_at=now, updated_at=now))
        changes["new_jobs"] += 1

    open_wos = sim.scalars(select(IfsWorkOrder).where(IfsWorkOrder.completed_date.is_(None),
                                                       IfsWorkOrder.sla_deadline.is_not(None))).all()
    open_jobs = jobs.scalars(select(JobsAppJob).where(JobsAppJob.completed_at.is_(None),
                                                       JobsAppJob.customer_id.is_not(None))).all()
    if open_wos and rng.random() < 0.5:
        wo = rng.choice(open_wos)
        wo.objstate, wo.completed_date, wo.changed_date = "Finished", now, now
        changes["completed_jobs"] += 1
    if open_jobs and rng.random() < 0.5:
        job = rng.choice(open_jobs)
        job.status, job.completed_at, job.updated_at = "done", now, now
        changes["completed_jobs"] += 1
    if open_jobs and rng.random() < 0.04:  # cancelled and hard-deleted in the jobs app
        jobs.delete(rng.choice(open_jobs))
        changes["deleted_jobs"] += 1

    # Broken records, and fixes to earlier broken records.
    if rng.random() < cfg.bad_record_rate:
        kind = rng.choice(["opp_no_account", "wo_no_sla", "job_no_customer"])
        if kind == "opp_no_account":
            opp = _new_opportunity(rng, _next_sf_number(sim, SfOpportunity), None, now)
            opp.type = "Renewal"
            sim.add(opp)
        elif kind == "wo_no_sla":
            sim.add(IfsWorkOrder(wo_no=(sim.scalar(select(func.max(IfsWorkOrder.wo_no))) or 50000) + 1,
                                 customer_id=rng.choice(ifs_customers).customer_id,
                                 description=rng.choice(JOB_TITLES), objstate="Released",
                                 sla_deadline=None, completed_date=None, changed_date=now))
        else:
            jobs.add(JobsAppJob(customer_id=None, title=rng.choice(JOB_TITLES), status="open",
                                sla_due_at=now + timedelta(hours=48), completed_at=None,
                                created_at=now, updated_at=now))
        changes["bad_records"] += 1
    if rng.random() < 0.3:
        changes["fixed_records"] += _fix_one(sim, jobs, rng, now)

    cfg.ticks += 1
    sim.commit()
    jobs.commit()
    return changes


def _fix_one(sim: Session, jobs: Session, rng: random.Random, now: datetime) -> int:
    broken = (
        [("opp", o) for o in sim.scalars(select(SfOpportunity).where(SfOpportunity.account_id.is_(None)))]
        + [("wo", w) for w in sim.scalars(select(IfsWorkOrder).where(IfsWorkOrder.sla_deadline.is_(None)))]
        + [("job", j) for j in jobs.scalars(select(JobsAppJob).where(JobsAppJob.customer_id.is_(None)))]
    )
    if not broken:
        return 0
    kind, rec = rng.choice(broken)
    if kind == "opp":
        rec.account_id = rng.choice(sim.scalars(select(SfAccount.id)).all())
        rec.system_modstamp = now
    elif kind == "wo":
        rec.sla_deadline = now + timedelta(hours=48)
        rec.changed_date = now
    else:
        rec.customer_id = rng.choice(jobs.scalars(select(JobsAppCustomer.id)).all())
        rec.updated_at = now
    return 1
