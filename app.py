"""InvoiceFlow — invoicing that runs on the customer's own Claude.

Claude does the thinking (working out line items, wording, totals) and calls the
MCP tools below. This app has NO AI inside: it only stores invoices, lets a
person edit them, and serves a live public link the client can open.
"""

import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

# --------------------------------------------------------------------------- config

BASE_DIR = Path(__file__).parent
DB_PATH = os.environ.get("DATABASE_PATH", str(BASE_DIR / "invoiceflow.db"))
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or f"http://localhost:{os.environ.get('PORT', 8000)}").rstrip("/")
DEMO_USER = os.environ.get("DEMO_USER", "demo")
DEMO_PASS = os.environ.get("DEMO_PASS", "invoiceflow123")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")

STATUSES = ["draft", "sent", "paid", "void"]
CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹", "SGD": "S$",
                    "AUD": "A$", "CAD": "C$", "AED": "AED ", "JPY": "¥"}

# --------------------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT UNIQUE NOT NULL,
    public_id TEXT UNIQUE NOT NULL,
    client_name TEXT NOT NULL,
    client_email TEXT DEFAULT '',
    client_address TEXT DEFAULT '',
    items TEXT NOT NULL,
    currency TEXT DEFAULT 'USD',
    tax_rate REAL DEFAULT 0,
    issue_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    notes TEXT DEFAULT '',
    status TEXT DEFAULT 'draft',
    source TEXT DEFAULT 'claude',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    paid_at TEXT,
    viewed_at TEXT,
    view_count INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    business_name TEXT,
    email TEXT,
    address TEXT,
    payment_details TEXT
);
INSERT OR IGNORE INTO profile VALUES
    (1, 'Your Business', 'you@example.com', '', 'Bank transfer: add your account details in Settings');
"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)


def now_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def money(value: float, currency: str = "USD") -> str:
    symbol = CURRENCY_SYMBOLS.get((currency or "USD").upper(), f"{currency} ")
    return f"{symbol}{value:,.2f}"


def clean_items(items: list) -> list[dict]:
    out = []
    for it in items or []:
        if isinstance(it, BaseModel):
            it = it.model_dump()
        desc = str(it.get("description", "")).strip()
        if not desc:
            continue
        qty = float(it.get("quantity") or 1)
        price = float(it.get("unit_price") or 0)
        out.append({"description": desc, "quantity": round(qty, 2), "unit_price": round(price, 2)})
    return out


def to_invoice(row: sqlite3.Row) -> dict:
    inv = dict(row)
    inv["items"] = json.loads(inv["items"])
    for it in inv["items"]:
        it["amount"] = round(it["quantity"] * it["unit_price"], 2)
    inv["subtotal"] = round(sum(it["amount"] for it in inv["items"]), 2)
    inv["tax"] = round(inv["subtotal"] * (inv["tax_rate"] or 0) / 100, 2)
    inv["total"] = round(inv["subtotal"] + inv["tax"], 2)
    overdue = inv["status"] in ("draft", "sent") and inv["due_date"] < date.today().isoformat()
    inv["display_status"] = "overdue" if overdue else inv["status"]
    inv["public_url"] = f"{BASE_URL}/i/{inv['public_id']}"
    inv["edit_url"] = f"{BASE_URL}/invoices/{inv['number']}"
    return inv


def get_invoice_by(field: str, value: str) -> Optional[dict]:
    with db() as conn:
        row = conn.execute(f"SELECT * FROM invoices WHERE {field} = ?", (value,)).fetchone()
    return to_invoice(row) if row else None


def all_invoices(status: Optional[str] = None) -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM invoices ORDER BY id DESC").fetchall()
    invs = [to_invoice(r) for r in rows]
    if status:
        invs = [i for i in invs if i["display_status"] == status]
    return invs


def next_number(conn: sqlite3.Connection) -> str:
    (max_id,) = conn.execute("SELECT COALESCE(MAX(id), 0) FROM invoices").fetchone()
    return f"INV-{max_id + 1:04d}"


def create_invoice_record(client_name, items, client_email="", client_address="", currency="USD",
                          tax_rate=0.0, due_days=14, notes="", source="claude") -> dict:
    today = date.today()
    with db() as conn:
        number = next_number(conn)
        conn.execute(
            """INSERT INTO invoices (number, public_id, client_name, client_email, client_address,
               items, currency, tax_rate, issue_date, due_date, notes, status, source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (number, secrets.token_urlsafe(8), client_name.strip(), client_email.strip(),
             client_address.strip(), json.dumps(clean_items(items)), (currency or "USD").upper(),
             float(tax_rate or 0), today.isoformat(), (today + timedelta(days=int(due_days))).isoformat(),
             notes.strip(), "draft", source, now_iso(), now_iso()),
        )
    return get_invoice_by("number", number)


def update_invoice_record(number: str, fields: dict) -> Optional[dict]:
    allowed = {"client_name", "client_email", "client_address", "items", "currency", "tax_rate",
               "issue_date", "due_date", "notes", "status"}
    fields = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "items" in fields:
        fields["items"] = json.dumps(clean_items(fields["items"]))
    if "currency" in fields:
        fields["currency"] = fields["currency"].upper()
    if fields.get("status") not in (None, *STATUSES):
        raise ValueError(f"status must be one of {STATUSES}")
    if fields.get("status") == "paid":
        fields["paid_at"] = now_iso()
    fields["updated_at"] = now_iso()
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db() as conn:
        cur = conn.execute(f"UPDATE invoices SET {sets} WHERE number = ?", (*fields.values(), number))
    return get_invoice_by("number", number) if cur.rowcount else None


def get_profile() -> dict:
    with db() as conn:
        return dict(conn.execute("SELECT * FROM profile WHERE id = 1").fetchone())


def summary() -> dict:
    invs = all_invoices()
    by = lambda s: [i for i in invs if i["display_status"] == s]
    return {
        "invoice_count": len(invs),
        "outstanding": round(sum(i["total"] for i in invs if i["display_status"] in ("draft", "sent", "overdue")), 2),
        "overdue": round(sum(i["total"] for i in by("overdue")), 2),
        "paid": round(sum(i["total"] for i in by("paid")), 2),
        "overdue_invoices": [i["number"] for i in by("overdue")],
    }


def brief(inv: dict) -> dict:
    """Compact view of an invoice for Claude."""
    return {
        "number": inv["number"], "client": inv["client_name"], "status": inv["display_status"],
        "currency": inv["currency"], "total": inv["total"], "issue_date": inv["issue_date"],
        "due_date": inv["due_date"], "views_by_client": inv["view_count"],
        "public_link": inv["public_url"], "edit_link": inv["edit_url"],
    }


# --------------------------------------------------------------------------- MCP server (the plug for Claude)

mcp = MCPServer(
    "InvoiceFlow",
    instructions=(
        "InvoiceFlow stores and hosts invoices for a freelancer or small agency. "
        "When the user asks to bill or invoice someone, work out clear line items yourself, "
        "then call create_invoice. Always give the user the edit_link and the public_link."
    ),
)


class LineItem(BaseModel):
    description: str = Field(description="What was delivered, e.g. 'Landing page UI design'")
    quantity: float = Field(1, gt=0, description="Hours, units, etc.")
    unit_price: float = Field(ge=0, description="Price per unit, in the invoice currency")


@mcp.tool()
def create_invoice(client_name: str, items: list[LineItem], client_email: str = "",
                   client_address: str = "", currency: str = "USD", tax_rate: float = 0,
                   due_days: int = 14, notes: str = "") -> dict:
    """Create a new draft invoice in InvoiceFlow.

    tax_rate is a percentage (18 means 18%). due_days is days from today until payment is due.
    notes is a short friendly message or payment terms shown on the invoice.
    Returns the invoice number, totals, a link for the user to review/edit it, and the public link for their client.
    """
    if not items:
        raise ValueError("Add at least one line item.")
    inv = create_invoice_record(client_name, items, client_email, client_address, currency,
                                tax_rate, due_days, notes)
    return {**brief(inv), "subtotal": inv["subtotal"], "tax": inv["tax"],
            "next_step": "Ask the user to review it at edit_link, then share public_link with the client."}


@mcp.tool()
def list_invoices(status: Optional[str] = None) -> list[dict]:
    """List invoices, newest first. Optional status filter: draft, sent, paid, overdue or void."""
    return [brief(i) for i in all_invoices(status)]


@mcp.tool()
def get_invoice(number: str) -> dict:
    """Get full details of one invoice by its number, e.g. INV-0003."""
    inv = get_invoice_by("number", number.upper())
    if not inv:
        raise ValueError(f"No invoice {number}")
    return {k: inv[k] for k in ("number", "client_name", "client_email", "client_address", "items",
                                "currency", "tax_rate", "subtotal", "tax", "total", "issue_date",
                                "due_date", "notes", "display_status", "view_count",
                                "public_url", "edit_url")}


@mcp.tool()
def update_invoice(number: str, client_name: Optional[str] = None, client_email: Optional[str] = None,
                   client_address: Optional[str] = None, items: Optional[list[LineItem]] = None,
                   currency: Optional[str] = None, tax_rate: Optional[float] = None,
                   due_date: Optional[str] = None, notes: Optional[str] = None,
                   status: Optional[str] = None) -> dict:
    """Change an existing invoice. Only the fields you pass are changed.
    If you pass items, they REPLACE all existing line items. due_date is YYYY-MM-DD.
    status is one of draft, sent, paid, void."""
    inv = update_invoice_record(number.upper(), dict(
        client_name=client_name, client_email=client_email, client_address=client_address,
        items=items, currency=currency, tax_rate=tax_rate, due_date=due_date, notes=notes, status=status))
    if not inv:
        raise ValueError(f"No invoice {number}")
    return brief(inv)


@mcp.tool()
def mark_paid(number: str) -> dict:
    """Mark an invoice as paid."""
    inv = update_invoice_record(number.upper(), {"status": "paid"})
    if not inv:
        raise ValueError(f"No invoice {number}")
    return brief(inv)


@mcp.tool()
def business_summary() -> dict:
    """Totals across all invoices: outstanding, overdue and paid amounts, plus which invoices are overdue.
    Use this when the user asks how much they are owed or who to chase."""
    return summary()


@mcp.tool()
def set_business_profile(business_name: Optional[str] = None, email: Optional[str] = None,
                         address: Optional[str] = None, payment_details: Optional[str] = None) -> dict:
    """Set the sender details printed on every invoice (business name, email, address, how to pay)."""
    fields = {k: v for k, v in dict(business_name=business_name, email=email, address=address,
                                    payment_details=payment_details).items() if v is not None}
    if fields:
        with db() as conn:
            conn.execute(f"UPDATE profile SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = 1",
                         tuple(fields.values()))
    return get_profile()


mcp_app = mcp.streamable_http_app(  # serves POST /mcp
    stateless_http=True,
    json_response=True,
    # Allow any Host header once deployed (the SDK locks to localhost by default).
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# --------------------------------------------------------------------------- web app

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="InvoiceFlow", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, max_age=60 * 60 * 24 * 7)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["money"] = money


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("user", request.session.get("user"))
    ctx.setdefault("base_url", BASE_URL)
    return templates.TemplateResponse(request, name, ctx)


def logged_in(request: Request) -> bool:
    return request.session.get("user") == DEMO_USER


def to_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return render(request, "index.html", mcp_url=f"{BASE_URL}/mcp", demo_user=DEMO_USER, demo_pass=DEMO_PASS)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html", error=None, demo_user=DEMO_USER, demo_pass=DEMO_PASS)


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    if form.get("username") == DEMO_USER and form.get("password") == DEMO_PASS:
        request.session["user"] = DEMO_USER
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "login.html", error="Wrong username or password",
                  demo_user=DEMO_USER, demo_pass=DEMO_PASS)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, status: Optional[str] = None):
    if not logged_in(request):
        return to_login()
    return render(request, "dashboard.html", invoices=all_invoices(status), stats=summary(),
                  status=status, mcp_url=f"{BASE_URL}/mcp")


@app.get("/api/last-change")
def last_change(request: Request):
    """Lets the open dashboard refresh itself the moment Claude creates or edits an invoice."""
    if not logged_in(request):
        return JSONResponse({"error": "login required"}, status_code=401)
    with db() as conn:
        (stamp, count) = conn.execute("SELECT MAX(updated_at), COUNT(*) FROM invoices").fetchone()
    return {"stamp": f"{stamp}-{count}"}


@app.post("/invoices/new")
def new_invoice(request: Request):
    if not logged_in(request):
        return to_login()
    inv = create_invoice_record("New client", [{"description": "Service", "quantity": 1, "unit_price": 0}],
                                source="manual")
    return RedirectResponse(f"/invoices/{inv['number']}", status_code=303)


@app.get("/invoices/{number}", response_class=HTMLResponse)
def edit_page(request: Request, number: str, saved: int = 0):
    if not logged_in(request):
        return to_login()
    inv = get_invoice_by("number", number)
    if not inv:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "edit.html", inv=inv, statuses=STATUSES, saved=saved,
                  currencies=list(CURRENCY_SYMBOLS))


@app.post("/invoices/{number}")
async def save_invoice(request: Request, number: str):
    if not logged_in(request):
        return to_login()
    form = await request.form()
    items = [
        {"description": d, "quantity": q or 1, "unit_price": p or 0}
        for d, q, p in zip(form.getlist("item_description"), form.getlist("item_quantity"),
                           form.getlist("item_unit_price"))
    ]
    update_invoice_record(number, {
        "client_name": form.get("client_name") or "Client",
        "client_email": form.get("client_email", ""),
        "client_address": form.get("client_address", ""),
        "items": items,
        "currency": form.get("currency", "USD"),
        "tax_rate": float(form.get("tax_rate") or 0),
        "issue_date": form.get("issue_date"),
        "due_date": form.get("due_date"),
        "notes": form.get("notes", ""),
        "status": form.get("status", "draft"),
    })
    return RedirectResponse(f"/invoices/{number}?saved=1", status_code=303)


@app.post("/invoices/{number}/delete")
def delete_invoice(request: Request, number: str):
    if not logged_in(request):
        return to_login()
    with db() as conn:
        conn.execute("DELETE FROM invoices WHERE number = ?", (number,))
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: int = 0):
    if not logged_in(request):
        return to_login()
    return render(request, "settings.html", profile=get_profile(), saved=saved, mcp_url=f"{BASE_URL}/mcp")


@app.post("/settings")
async def save_settings(request: Request):
    if not logged_in(request):
        return to_login()
    form = await request.form()
    set_business_profile(form.get("business_name", ""), form.get("email", ""),
                         form.get("address", ""), form.get("payment_details", ""))
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.get("/i/{public_id}", response_class=HTMLResponse)
def public_invoice(request: Request, public_id: str):
    """The page the freelancer's client opens. No login; tracks views."""
    inv = get_invoice_by("public_id", public_id)
    if not inv or inv["status"] == "void":
        return HTMLResponse("<h1>Invoice not found</h1>", status_code=404)
    if not logged_in(request):  # don't count the owner's own previews
        with db() as conn:
            conn.execute("UPDATE invoices SET view_count = view_count + 1, viewed_at = ? WHERE id = ?",
                         (now_iso(), inv["id"]))
    return render(request, "invoice.html", inv=inv, profile=get_profile())


@app.get("/health")
def health():
    return {"ok": True}


# Must be last: the MCP app owns POST /mcp; every route above is matched first.
app.mount("/", mcp_app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
