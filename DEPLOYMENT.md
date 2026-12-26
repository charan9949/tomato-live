# Deployment and submission checklist

## 1. Upload to GitHub

Create a **new public repository** in your own account named `tomato-live-backend` at https://github.com/new. It must be created after 21 December (brief unlock). Do not initialize it with README if using the commands below.

Open a terminal inside the extracted `tomato-live` directory (README.md should be visible). Ensure .env is ignored with `git check-ignore .env`.

```sh
git init
git add .
git status
git commit -m "Build Tomato Live backend with dispatch and tracking"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/tomato-live-backend.git
git push -u origin main
```

Your Git config may need a name/email first. Never put a GitHub access token in a file or command embedded into the project; authenticate using your GitHub sign-in/Credential Manager.

Or use GitHub's web uploader: create the public repo, open **Add file → Upload files**, and upload the extracted project files and subdirectories; ensure hidden config files and .env.example are included but .env is not. Do not upload the ZIP itself as the only file.

## 2. Deploy to Railway

Account login and any hosting costs need your approval. Railway can run the supplied Dockerfile, use managed PostgreSQL and Redis, and expose HTTPS. Verify the plan can keep three services running continuously until 31 January. Keep server sleeping disabled if your plan provides such a setting.

1. Sign in at https://railway.com. Create a project and connect the new GitHub repository. Select the repo's `main` branch and project root containing Dockerfile. The Dockerfile uses Railway's PORT variable; railway.toml sets /health for deployment readiness.
2. Add PostgreSQL and Redis services to the **same** Railway project. Leave database services private; you do not have to expose their ports.
3. Open the backend service Variables tab. Create the following variables (use Railway's reference autocomplete for the exact names of your database services).

| Key | Value |
|---|---|
| DATABASE_URL | `${{Postgres.DATABASE_URL}}` (adjust service name) |
| REDIS_URL | `${{Redis.REDIS_URL}}` (adjust service name) |
| PRODUCTION | true |
| EVAL_ENABLED | true |
| JWT_SECRET | a strong random secret (at least 32 chars) |
| ADMIN_KEY | a separate strong random secret |
| WEBHOOK_SECRET | exact mock secret in the contest brief |
| RUN_WORKER | true |
| DISPATCH_RADIUS_KM | 10 |
| OFFER_SECONDS | 30 |
| OFFLINE_SECONDS | 60 |
| ETA_SPEED_KMH | 22 |
| RATE_LIMIT_ENABLED | true |
| BATCH_ROUTE_KM | 0 initially; optional heuristic after verifying default behavior |

If Redis exposes a different variable, use its provided private URL. Generate the two unrelated random secrets with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Do not add .env to GitHub. Deploy/redeploy after changing variables; DB schema is automatically initialized on startup.

4. Check service logs for startup errors. Open service **Settings → Networking → Public Networking → Generate Domain**. Copy the HTTPS URL.
5. Open the URL in an incognito browser and check `/health` reports database "postgresql", location_store "redis", eval_enabled true, embedded_worker true. Open `/docs` and verify it works. Run the simulator against the URL using your shell WEBHOOK_SECRET matching the server. Verify 200 orders first, wait 61 seconds for those fixture riders to go offline, then run 300 in 120 seconds (if your plan can handle the load).
6. Verify SSE with curl -N for a non-terminal order while rider GPS pings change; open the URL in an incognito browser as a final check. Check that auth, payment, offer expiry and the docs are working before submitting.
7. Do not redeploy with a changed JWT secret between evaluation tests. Keep your billing, database and Redis active through Jan 31. Monitor logs and dependency health.

Railway documentation: [Services](https://docs.railway.com/services), [PostgreSQL](https://docs.railway.com/databases/postgresql), [Redis](https://docs.railway.com/databases/redis), [Public Networking](https://docs.railway.com/networking/public-networking), [Private networks and reference variables](https://docs.railway.com/templates/best-practices).

Alternative: any always-on Docker-capable VM/PaaS with persistent PostgreSQL and Redis may run the exact same code. You must arrange HTTPS and URL reachability yourself. Do not deploy the mandatory background worker as an ephemeral serverless request function.

## 3. Submit only after validation

- Public GitHub repository URL: copy your *actual* repository URL.
- Live solution URL: paste your *actual* generated HTTPS host (root URL, not localhost).
- Confirm README.md and ARCHITECTURE.md are visible in GitHub.
- Check `git status` and history for secrets before submission.
- Ensure `EVAL_ENABLED=true` and the exact payment webhook mock secret from the brief are configured on hosting.
- Check `/docs` and `/health` from an incognito browser.
- Review and understand every line you publish; update README AI usage log honestly.
- Check deadline: Sunday 27 Dec, 11:59 PM IST. Links lock when submitted; keep service available through 31 Jan.

### Suggested three-line description (use only after verifying deployment)

Built a real-time food delivery backend that queues READY orders, offers them to nearby available riders and enforces capacity-safe assignment.
Implemented FastAPI, PostgreSQL, Redis GEO, signed idempotent payments, JWT roles, SSE tracking/ETA and grounded support tools with integration tests and load simulation.
Next I would replace the city-wide lock with partitioned dispatch, improve traffic-aware ETAs, and add offline-rider recovery.

Only check "I built this myself and understand every line" if that is truthful after reviewing, modifying where necessary, and testing the code. AI assistance is allowed according to the brief.
