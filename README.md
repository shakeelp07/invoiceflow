# InvoiceFlow

**Tell Claude who to bill. InvoiceFlow does the rest.**

Freelancers tell their own Claude what to bill. Claude works out the line items, tax and wording, then sends the invoice to InvoiceFlow over MCP. InvoiceFlow saves it, lets the freelancer edit it, gives the client a live invoice link and tracks views and payment.

There is **no AI inside this app**: no OpenAI or Anthropic keys. All the thinking runs on the customer's own Claude plan.

## Links

| What | URL |
|---|---|
| Live app | `https://<your-app>.onrender.com` |
| MCP connector | `https://<your-app>.onrender.com/mcp` |
| Demo login | `demo` / `invoiceflow123` |

## Connect it to Claude

1. In Claude (claude.ai or the desktop app), open **Settings → Connectors → Add custom connector**.
2. Name: `InvoiceFlow`. URL: `https://<your-app>.onrender.com/mcp`. Click **Add**.
3. In a new chat, turn InvoiceFlow on from the tools menu.
4. Try:
   > Invoice Acme Corp (billing@acme.com) for 12 hours of UI design at $80/hr and $200 for hosting setup, 18% tax, due in 15 days.
5. Open the app, log in, and the invoice is already on the dashboard. Edit it, then copy the public link for the client.

More prompts to try:
- "Set my business name to Pixel Studio, email hi@pixel.studio, and say clients can pay by bank transfer to account 123456."
- "How much am I owed? Who's overdue?"
- "Change INV-0001's hosting line to $250 and mark it as sent."
- "Acme paid INV-0001."

## MCP tools

| Tool | What it does |
|---|---|
| `create_invoice` | Creates a draft invoice from a client and line items |
| `list_invoices` | Lists invoices, with an optional status filter |
| `get_invoice` | Returns full details of one invoice |
| `update_invoice` | Changes any field, including replacing the line items |
| `mark_paid` | Marks an invoice as paid |
| `business_summary` | Returns outstanding, overdue and paid totals |
| `set_business_profile` | Sets the sender details printed on every invoice |

## Run locally

```bash
pip install -r requirements.txt
python app.py            # http://localhost:8000, MCP at http://localhost:8000/mcp
```

## Deploy (Render, free)

1. Push this folder to a GitHub repo.
2. On Render, choose **New → Blueprint** and pick the repo. `render.yaml` sets everything up.
3. The app reads its public URL from `RENDER_EXTERNAL_URL` automatically.

Note: on Render's free plan the SQLite file resets when the service restarts. For production, attach a disk (set `DATABASE_PATH`) or move to Postgres.

## Stack

FastAPI, the official MCP Python SDK (streamable HTTP), SQLite and Jinja2. Everything is in a single `app.py`.
