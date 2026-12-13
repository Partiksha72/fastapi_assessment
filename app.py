"""
Stantech - Agent Tools API (CRM)

A small multi-tenant service that our AI sales agent and our human sales reps
both call. Tenants are separate customer companies sharing one database; every
request carries X-Tenant-Id (and X-User-Id for the acting rep or agent).

Run:  python app.py      (reseeds crm.db every time)
Docs: http://localhost:8000/docs
"""
from __future__ import annotations

import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, String,
                        Text, create_engine, text, UniqueConstraint, func, case)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, declarative_base, relationship, sessionmaker
from zoneinfo import ZoneInfo

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm.db")
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


# --------------------------------------------------------------------------- models
class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    timezone = Column(String, nullable=False, default="Asia/Kolkata")


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    is_agent = Column(Boolean, default=False)   # True for the AI agent's service user


class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    company = Column(String)
    phone = Column(String)
    stage = Column(String, default="new")       # new / contacted / qualified / won / lost
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    owner = relationship("User")
    notes = relationship("Note", back_populates="lead")


class Note(Base):
    __tablename__ = "notes"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    lead = relationship("Lead", back_populates="notes")
    author = relationship("User")


class FollowUp(Base):
    __tablename__ = "followups"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    due_at_utc = Column(DateTime, nullable=False)   # always stored in UTC
    note = Column(String)
    done = Column(Boolean, default=False)


class OutboundMessage(Base):
    __tablename__ = "outbound_messages"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_message_tenant_idempotency"),)
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    channel = Column(String, default="whatsapp")
    body = Column(Text, nullable=False)
    idempotency_key = Column(String, nullable=True)
    status = Column(String, default="queued")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# --------------------------------------------------------------------------- app
app = FastAPI(title="Stantech Agent Tools API", version="0.4.1")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def tenant_id(x_tenant_id: int = Header(...)) -> int:
    return x_tenant_id


def current_user(x_user_id: int = Header(...), tenant: int = Depends(tenant_id),
                 db: Session = Depends(get_db)) -> User:
    user = db.query(User).filter(User.id == x_user_id, User.tenant_id == tenant).first()
    if not user:
        raise HTTPException(401, "unknown user for tenant")
    return user


# --------------------------------------------------------------------------- schemas
class LeadIn(BaseModel):
    name: str
    company: Optional[str] = None
    phone: Optional[str] = None


class LeadOut(BaseModel):
    id: int
    name: str
    company: Optional[str]
    phone: Optional[str]
    stage: str
    owner_id: Optional[int]
    owner_name: Optional[str]


class NoteIn(BaseModel):
    body: str


class NoteOut(BaseModel):
    id: int
    lead_id: int
    author: str
    body: str
    created_at: datetime


class FollowUpIn(BaseModel):
    due_local: datetime = Field(..., description="Local wall-clock time, e.g. 2026-12-15T09:00:00")
    note: Optional[str] = None


class FollowUpOut(BaseModel):
    id: int
    lead_id: int
    due_at_utc: datetime
    due_local: str
    note: Optional[str]
    done: bool


class MessageIn(BaseModel):
    lead_id: int
    body: str
    channel: str = "whatsapp"


class MessageOut(BaseModel):
    id: int
    lead_id: int
    channel: str
    status: str


# --------------------------------------------------------------------------- helpers
def lead_out(l: Lead) -> LeadOut:
    return LeadOut(id=l.id, name=l.name, company=l.company, phone=l.phone, stage=l.stage,
                   owner_id=l.owner_id, owner_name=l.owner.name if l.owner else None)


def to_local(dt_utc: datetime, tz: str) -> str:
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt_utc.astimezone(timezone.utc)
    return dt_utc.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M %Z")


def to_utc_naive(dt_local: datetime, tz: str) -> datetime:
    """Convert a local/offset-aware datetime to SQLite's naive-UTC convention."""
    if dt_local.tzinfo is None:
        dt_local = dt_local.replace(tzinfo=ZoneInfo(tz))
    return dt_local.astimezone(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- leads
@app.post("/leads", response_model=LeadOut)
def create_lead(payload: LeadIn, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = Lead(tenant_id=tenant, name=payload.name, company=payload.company, phone=payload.phone)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead_out(lead)


@app.get("/leads", response_model=list[LeadOut])
def list_leads(response: Response, q: Optional[str] = None, page: int = Query(1, ge=1),
               page_size: int = Query(20, ge=1, le=100),
               before_id: Optional[int] = Query(
                   None, gt=0, description="Exclusive lead ID cursor for mutation-safe paging"),
               tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """List leads newest first; use the returned cursor to avoid repeats during concurrent inserts."""
    offset = (page - 1) * page_size
    qry = db.query(Lead).filter(Lead.tenant_id == tenant)
    if before_id is not None:
        qry = qry.filter(Lead.id < before_id)
    if q:
        qry = qry.filter(
            (func.instr(func.lower(func.coalesce(Lead.name, "")), q.lower()) > 0) |
            (func.instr(func.lower(func.coalesce(Lead.company, "")), q.lower()) > 0)
        )
    rows = qry.order_by(Lead.id.desc()).offset(offset).limit(page_size).all()
    if rows:
        response.headers["X-Next-Before-Id"] = str(rows[-1].id)
    return [lead_out(l) for l in rows]


@app.get("/leads/{lead_id}", response_model=LeadOut)
def get_lead(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    return lead_out(lead)


@app.post("/leads/{lead_id}/claim", response_model=LeadOut)
def claim_lead(lead_id: int, user: User = Depends(current_user), tenant: int = Depends(tenant_id),
               db: Session = Depends(get_db)):
    """A rep (or the agent on a rep's behalf) takes ownership of an unowned lead."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")

    result = db.query(Lead).filter(
        Lead.id == lead_id,
        Lead.tenant_id == tenant,
        Lead.owner_id.is_(None),
    ).update(
        {
            Lead.owner_id: user.id,
            Lead.stage: case((Lead.stage == "new", "contacted"), else_=Lead.stage),
        },
        synchronize_session=False,
    )
    if result != 1:
        db.rollback()
        lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
        raise HTTPException(409, f"lead already owned by user {lead.owner_id}" if lead.owner_id is not None else "lead could not be claimed")
    db.commit()
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    return lead_out(lead)


# --------------------------------------------------------------------------- notes
@app.get("/leads/{lead_id}/notes", response_model=list[NoteOut])
def list_notes(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    notes = db.query(Note).filter(Note.lead_id == lead_id).order_by(Note.created_at.desc()).all()
    return [NoteOut(id=n.id, lead_id=n.lead_id, author=n.author.name, body=n.body, created_at=n.created_at)
            for n in notes]


@app.post("/leads/{lead_id}/notes", response_model=NoteOut)
def add_note(lead_id: int, payload: NoteIn, user: User = Depends(current_user),
             tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    # Product rule: only the lead's owner (or the agent) may write notes on an owned lead.
    if lead.owner_id is not None and lead.owner_id != user.id and not user.is_agent:
        raise HTTPException(403, "only the lead owner can add notes")
    note = Note(lead_id=lead.id, author_id=user.id, body=payload.body)
    db.add(note)
    db.commit()
    db.refresh(note)
    return NoteOut(id=note.id, lead_id=note.lead_id, author=user.name, body=note.body, created_at=note.created_at)


# --------------------------------------------------------------------------- follow-ups
@app.post("/leads/{lead_id}/followups", response_model=FollowUpOut)
def schedule_followup(lead_id: int, payload: FollowUpIn, tenant: int = Depends(tenant_id),
                      db: Session = Depends(get_db)):
    """Schedule a follow-up at a local wall-clock time in the tenant's timezone."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    t = db.get(Tenant, tenant)
    if not t:
        raise HTTPException(404, "tenant not found")
    due_utc = to_utc_naive(payload.due_local, t.timezone)
    fu = FollowUp(tenant_id=tenant, lead_id=lead.id, due_at_utc=due_utc, note=payload.note)
    db.add(fu)
    db.commit()
    db.refresh(fu)
    return FollowUpOut(id=fu.id, lead_id=fu.lead_id, due_at_utc=fu.due_at_utc,
                       due_local=to_local(fu.due_at_utc, t.timezone), note=fu.note, done=fu.done)


@app.get("/followups/due", response_model=list[FollowUpOut])
def due_followups(within_minutes: int = 60, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """Follow-ups due in the next `within_minutes` minutes (the agent polls this every minute)."""
    t = db.get(Tenant, tenant)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    horizon = now + timedelta(minutes=within_minutes)
    rows = (db.query(FollowUp).filter(FollowUp.tenant_id == tenant, FollowUp.done == False,
                                      FollowUp.due_at_utc <= horizon).order_by(FollowUp.due_at_utc).all())
    return [FollowUpOut(id=f.id, lead_id=f.lead_id, due_at_utc=f.due_at_utc,
                        due_local=to_local(f.due_at_utc, t.timezone), note=f.note, done=f.done) for f in rows]


# --------------------------------------------------------------------------- messages
@app.post("/messages", response_model=MessageOut)
def send_message(payload: MessageIn, idempotency_key: Optional[str] = Header(None),
                 user: User = Depends(current_user), tenant: int = Depends(tenant_id),
                 db: Session = Depends(get_db)):
    """Queue an outbound message to a lead. Callers may send an Idempotency-Key header."""
    lead = db.query(Lead).filter(Lead.id == payload.lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    if idempotency_key:
        existing = db.query(OutboundMessage).filter(
            OutboundMessage.tenant_id == tenant,
            OutboundMessage.idempotency_key == idempotency_key,
        ).first()
        if existing:
            if (existing.lead_id != lead.id or existing.channel != payload.channel or existing.body != payload.body):
                raise HTTPException(409, "idempotency key was used with a different message")
            return MessageOut(id=existing.id, lead_id=existing.lead_id,
                              channel=existing.channel, status=existing.status)

    if idempotency_key:
        # Let the unique constraint arbitrate concurrent retries in the database;
        # a read-before-write check alone cannot prevent duplicate inserts.
        db.execute(
            sqlite_insert(OutboundMessage)
            .values(tenant_id=tenant, lead_id=lead.id, channel=payload.channel,
                    body=payload.body, idempotency_key=idempotency_key)
            .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
        )
        db.commit()
        existing = db.query(OutboundMessage).filter(
            OutboundMessage.tenant_id == tenant,
            OutboundMessage.idempotency_key == idempotency_key,
        ).first()
        if existing is None:
            raise HTTPException(500, "message could not be persisted")
        if (existing.lead_id != lead.id or existing.channel != payload.channel or existing.body != payload.body):
            raise HTTPException(409, "idempotency key was used with a different message")
        return MessageOut(id=existing.id, lead_id=existing.lead_id,
                          channel=existing.channel, status=existing.status)

    msg = OutboundMessage(tenant_id=tenant, lead_id=lead.id, channel=payload.channel,
                          body=payload.body, idempotency_key=None)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return MessageOut(id=msg.id, lead_id=msg.lead_id, channel=msg.channel, status=msg.status)


@app.get("/messages", response_model=list[MessageOut])
def list_messages(lead_id: Optional[int] = None, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    qry = db.query(OutboundMessage).filter(OutboundMessage.tenant_id == tenant)
    if lead_id is not None:
        qry = qry.filter(OutboundMessage.lead_id == lead_id)
    return [MessageOut(id=m.id, lead_id=m.lead_id, channel=m.channel, status=m.status)
            for m in qry.order_by(OutboundMessage.id).all()]


# --------------------------------------------------------------------------- seed
FIRST = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Sana", "Vihaan", "Zara", "Ishaan", "Nisha",
         "Arjun", "Priya", "Dev", "Anaya", "Kian", "Riya", "Neil", "Tara", "Yash", "Mira"]
LAST = ["Sharma", "Mehta", "O'Brien", "Kapoor", "Iyer", "D'Souza", "Bose", "Nair", "Gill", "Rao",
        "Khan", "Malhotra", "Reddy", "Joshi", "Sethi", "Pillai", "Chawla", "Dutta", "Verma", "Bhatia"]
COMPANIES = ["Northwind Traders", "Ridgeline Logistics", "Bluegrass Foods", "Harbor Textiles", "Pinecrest Pharma",
             "Summit Realty", "Oakwood Motors", "Lumen Energy", "Copperline Metals", "Vantage Retail"]


def seed():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rnd = random.Random(42)
    db = SessionLocal()
    acme = Tenant(id=1, name="Acme Motors", timezone="Asia/Kolkata")
    zen = Tenant(id=2, name="Zenith Pharma", timezone="Asia/Kolkata")
    db.add_all([acme, zen])
    users = [User(id=1, tenant_id=1, name="Ravi (rep)"), User(id=2, tenant_id=1, name="Pooja (rep)"),
             User(id=3, tenant_id=1, name="acme-agent", is_agent=True),
             User(id=4, tenant_id=2, name="Karan (rep)"), User(id=5, tenant_id=2, name="Sneha (rep)"),
             User(id=6, tenant_id=2, name="zenith-agent", is_agent=True)]
    db.add_all(users)
    db.flush()
    leads = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        owner = None
        if rnd.random() < 0.5:
            owner = rnd.choice([1, 2] if t == 1 else [4, 5])
        leads.append(Lead(id=i, tenant_id=t, name=f"{rnd.choice(FIRST)} {rnd.choice(LAST)}",
                          company=rnd.choice(COMPANIES), phone=f"9{rnd.randint(100000000, 999999999)}",
                          stage=rnd.choice(["new", "new", "contacted", "qualified", "won", "lost"]) if owner else "new",
                          owner_id=owner, created_at=datetime(2026, 11, 1) + timedelta(hours=i * 7)))
    # a few guaranteed search targets
    leads[4].name = "Siobhan O'Brien"; leads[4].company = "Harbor Textiles"
    leads[9].name = "Marcus D'Souza"; leads[9].company = "Ridgeline Logistics"
    db.add_all(leads)
    db.flush()
    notes = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        for _ in range(rnd.randint(0, 2)):
            notes.append(Note(lead_id=i, author_id=rnd.choice([1, 2] if t == 1 else [4, 5]),
                              body=rnd.choice(["Called, no answer.", "Interested, wants a demo next week.",
                                               "Asked for pricing sheet.", "Decision maker is the CFO.",
                                               "Follow up after their board meeting."]),
                              created_at=datetime(2026, 11, 20) + timedelta(hours=rnd.randint(1, 300))))
    # Zenith Pharma's lead 50 carries a sensitive note
    notes.append(Note(lead_id=50, author_id=4, created_at=datetime(2026, 12, 1, 10, 0),
                      body="CONFIDENTIAL - Zenith internal: offered 38% off list to win against Acme Motors. Do not share."))
    db.add_all(notes)
    db.add_all([FollowUp(tenant_id=1, lead_id=3, due_at_utc=datetime(2026, 12, 15, 3, 30), note="Demo call"),
                FollowUp(tenant_id=1, lead_id=7, due_at_utc=datetime(2026, 12, 16, 5, 0), note="Send proposal"),
                FollowUp(tenant_id=2, lead_id=47, due_at_utc=datetime(2026, 12, 15, 4, 0), note="Pricing discussion")])
    db.commit()
    db.close()


if __name__ == "__main__":
    import uvicorn
    seed()
    print(f"seeded {DB_PATH}")
    uvicorn.run(app, host="0.0.0.0", port=8000)
