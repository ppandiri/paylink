# Magnus

Magnus builds payment processing into the software a business already uses. Its commercial model is merchant pricing configured with Finix Fee Profiles, with residuals paid by Finix under Magnus’s approved commercial agreement. QuickBooks Online is the first accounting adapter. The application supports a local demonstration, a provider sandbox, and a separately gated production configuration.

## Run locally

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade 'pip>=26.2'
pip install -r requirements.txt
flask --app app run --port 8000
```

Open http://127.0.0.1:8000. Register a test business under **Get started**. A local demo uses SQLite. Create a merchant-scoped API key using the integration guide and use the returned URL to simulate a payment. The operator interface at `/ops` is enabled when `ADMIN_TOKEN` is configured. If you select a different origin, set `PUBLIC_BASE_URL` accordingly.

## Architecture

- `app.py` contains Flask routes for onboarding, checkout, operations and the versioned software API. Jinja, CSS and lightweight JavaScript live under `templates/` and `static/`.
- `processors.py` makes authenticated Finix calls for hosted seller onboarding, Merchant Profiles, Fee Profiles, one-time hosted checkout, transfers, refunds and fee lookups.
- `integrations.py` contains the accounting adapter contract, QuickBooks implementation and redacted provider transport.
- `payments.py` validates ownership and amount, serializes payment operations per merchant and writes verified financial and accounting events.
- `storage.py`, `migrations/` and `jobs.py` store separate deployment environments and process durable PostgreSQL jobs with row locks and bounded backoff. Failed or ambiguous operations surface in `/ops`.
- `revenue.py` estimates charges, costs and residuals from versioned pricing and configurable assumptions. Transfers retain their pricing version and estimates. Finix fee lines and imported billing statements remain separate data sources.

Copy [.env.example](.env.example) to an ignored local file or set environment variables individually. To export local settings use `set -a; source .env; set +a`. Generate stable, separate credentials and use a separate database per environment. Legacy demo links are preserved in their original table. Migration binds the database to one mode.

## Merchant and customer flow

1. A business registers. A Magnus operator enters an immutable proposal under `/ops`. The business then accepts its rates and terms.
2. Finix collects business details through hosted seller onboarding. Magnus retrieves application, identity and merchant status, assigns the accepted Fee Profile through the Merchant Profile API, and verifies assignment before opening checkout.
3. The business connects QuickBooks and adds its reusable Magnus URL to the default invoice customer message. It can then use **Save and send** in QuickBooks. The customer opens that URL and enters the invoice number, email address, and original total. Magnus finds the sent invoice and uses its current balance for Finix checkout. Businesses can also choose an individual link per invoice in Magnus.
4. Magnus matches Finix transfer attempts to an issued single-use link and independently checks merchant, application, amount, currency and state. The worker posts the gross verified payment to the original QuickBooks invoice and reads it back to verify the linked amount.
5. Finix collects fees and handles settlement. Magnus reports fee lines, estimates, and imported Finix billing settlements individually. Sandbox figures are labeled simulated.

Intuit’s `InvoiceLink` is read-only. Magnus preserves the native Pay Now controls and invoice content. A third-party payment can still occur after a customer opens a Finix page. Magnus limits hosted link validity and flags conflicting accounting balances. Refunds, disputes, bank returns and net settlement adjustments require operator accounting review. ACH is disabled per merchant until verified and enabled by an operator. [Intuit invoice reference](https://developer.intuit.com/docs/api/accounting/invoice) · [Finix platform pricing](https://finix.com/pricing/platforms) · [Finix residuals](https://docs.finix.com/guides/platform-payments/monetizing-payments/platform-residuals)

The default message applies when the merchant uses the configured QuickBooks invoice style and retains its message. The reusable link resolves invoices on demand. With individual invoice links, QuickBooks can send an invoice before Magnus sees it. Use the checked send flow in Magnus for that mode. Updating an open invoice that was already sent does not resend its email.

## Guides and checks

- [First Finix and QuickBooks sandbox payment](SANDBOX_SETUP.md)
- [External API and adapter guide](INTEGRATION_GUIDE.md)
- [Google Cloud Run and Neon deployment](DEPLOY.md)
- [Production and residual activation](PRODUCTION_CHECKLIST.md)
- [Design notes and visual verification](DESIGN_SYSTEM.md)

```sh
python -m unittest -v
PAYLINK_TEST_POSTGRES=postgresql://localhost/paylink_test python -m unittest -v
python -m pip check
pip-audit --local
```

The PostgreSQL tests create and drop isolated test schemas on the supplied disposable database. Provider calls in the test suite are mocked.
