# Google Cloud Run and Neon

## Deploy the web service

Use a billing-enabled Google Cloud project. Keep a separate Neon database and Cloud Run service for each mode. Use a TLS connection string and preserve the existing sandbox database when moving hosts. SQLite is for local demos.

Enable Cloud Run, Cloud Build, Artifact Registry, Secret Manager, and Cloud Scheduler. Use a dedicated runtime service account and grant it Secret Manager access only to the secrets used by this deployment. Store database credentials, application keys, and provider credentials in Secret Manager. Put ordinary settings from [.env.example](.env.example) in a deployment environment file outside the repository. For the sandbox, set `PAYLINK_MODE=sandbox` and `LIVE_PAYMENTS_ENABLED=false`.

Set `PUBLIC_BASE_URL` to the service's HTTPS origin. Before the first deployment, it can be calculated as `https://SERVICE-PROJECT_NUMBER.REGION.run.app`. Set `QBO_REDIRECT_URI` to that origin followed by `/auth/quickbooks/callback`. Verify the actual origin after deploying.

```sh
gcloud run deploy "$SERVICE" --source . --region "$REGION" --project "$PROJECT" \
  --service-account "$RUNTIME_ACCOUNT" --env-vars-file "$DEPLOY_ENV_FILE" \
  --set-secrets "$SECRET_BINDINGS" --allow-unauthenticated \
  --port 8080 --min-instances 0 --max-instances 2
gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --format 'value(status.url)'
```

Here `SECRET_BINDINGS` is a comma-separated mapping such as `DATABASE_URL=magnus-sandbox-db:1,SECRET_KEY=magnus-sandbox-key:1`. Include `INTEGRATION_ENCRYPTION_KEY`, the operator token, and any provider credentials used by the environment. Preserve the encryption key when reusing a database with existing connections. Pin secret versions so the web and worker use the same configuration. The container applies additive migrations and starts Gunicorn on Cloud Run's assigned port. Check `/healthz` and open the home page.

## Run background jobs

Deploy the worker from the same image as the web service, with the same environment and secret bindings. Get the image from the ready web revision. The worker processes QuickBooks sync, payment verification, and outbound events.

```sh
gcloud run jobs deploy "$WORKER" --image "$IMAGE" --region "$REGION" --project "$PROJECT" \
  --service-account "$RUNTIME_ACCOUNT" --env-vars-file "$DEPLOY_ENV_FILE" \
  --set-secrets "$SECRET_BINDINGS" --tasks 1 --max-retries 0 --task-timeout 5m \
  --command flask --args=--app,app,worker,--once
gcloud run jobs execute "$WORKER" --project "$PROJECT" --region "$REGION" --wait
```

Configure a Cloud Scheduler trigger to run the job periodically. For a sandbox that is used intermittently, the on-demand command works without a schedule. Give the scheduler service account permission to invoke only this job. Monitor pending and review jobs separately from web health.

## Switch sandbox integrations to Cloud Run

Register the new QuickBooks redirect URI and the new `/hooks/quickbooks` endpoint in the Intuit sandbox app. Register a signed Finix sandbox webhook at `/hooks/finix` and configure its signing key. Keep the existing host available until the new origin serves the app, the worker runs, and both providers reach the new endpoints. Pause the old worker after the switch and confirm that newly generated checkout URLs point at the new origin.

[Cloud Run source deployments](https://docs.cloud.google.com/run/docs/deploying-source-code) · [Cloud Run service URLs](https://docs.cloud.google.com/run/docs/triggering/https-request) · [Scheduled Cloud Run jobs](https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule)
