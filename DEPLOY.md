# Render and Neon

The Blueprint describes the demo web service and disables automatic deployment. It installs Python dependencies, runs additive migrations, starts Gunicorn and checks `/healthz`. Populate its required variables in Render and use the assigned HTTPS origin as `PUBLIC_BASE_URL`. Match the existing Render service and account before applying the blueprint. If the service was configured manually, copy the build/start commands and health path from [render.yaml](render.yaml).

Use Neon with one database per mode and a TLS connection string. Preserve the existing demo database and test the migration on a disposable branch. SQLite is for local demo use. Deploy web and worker from the same revision and environment. An application rollback can retain the additive tables and preserved legacy records.

Render free web instances can sleep and have restricted SMTP ports. For a short sandbox evaluation, run `flask --app app worker` from a workstation using the same sandbox database and configuration. A one-shot `flask --app app worker --once` is also available. Production requires an approved always-on web service and independent background worker. Use an environment where outbound SMTP is available for email jobs. Monitor age of pending, review and dispatching jobs separately from web health.

[Render free services](https://render.com/docs/free) · [Render background workers](https://render.com/docs/background-workers) · [Neon branching](https://neon.com/docs/introduction/branching)
