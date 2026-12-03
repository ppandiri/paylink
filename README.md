# Paylink — local MVP

A single-merchant payment link prototype with a Flask backend, SQLite persistence and a responsive merchant dashboard. No Stripe dependency. All checkout payments are simulated; no card or bank details are collected.

## Run

```sh
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:8000 and sign in with `demo-password`. Create a link, open it, simulate a payment and return to the dashboard. Duplicate submissions cannot replace the transaction reference. Links persist in paylink.db. Set ADMIN_PASSWORD and SECRET_KEY environment variables to customize local settings. Do not expose this development server to the internet.

## Integration status

- `integrations.py`: Helcim checkout initialization using documented API, card only for now. Use a developer test account, never production credentials with untested code. The adapter is NOT called by the demo. Next: render HelcimPay.js, securely store secret tokens, verify transaction hashes and independently reconcile processor transactions; prevent concurrent live checkout sessions and handle ambiguous outcomes before allowing retries.
- QuickBooks sandbox adapter reads outstanding invoices with a supplied access token and builds a linked Payment payload. It does NOT write accounting records. Next: implement OAuth consent/state/refresh, tenant-scoped encrypted tokens, import UI, invoice balance validation and idempotent payment synchronization.
- No webhook ingestion, partner revenue attribution, ACH, merchant onboarding or production payouts implemented yet. ACH must distinguish pending, settled and returned payments. Do not assume partner revenue sharing until a contract is approved.
- Before deployment: multi-tenant access control, password hashing or managed authentication, rate limiting, HTTPS, durable event processing, audit logging, monitoring, secrets management, PCI assessment, fraud/dispute handling and processor approval.

Official references:
- https://devdocs.helcim.com/docs/initialize-helcimpayjs
- https://devdocs.helcim.com/docs/render-helcimpayjs
- https://devdocs.helcim.com/docs/validate-helcimpayjs
- https://developer.intuit.com/app/developer/qbo/docs/develop/authentication-and-authorization/oauth-2.0
- https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/payment

## Tests
`python -m unittest -v`

See DEPLOY.md for Render deployment.
