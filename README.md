# PR Review Bot

A GitHub App that reviews pull requests with Gemini and posts its findings as inline review comments, the way a teammate would. It runs on Google Cloud Run and calls Gemini on Vertex AI through its service account, so there are no model API keys to manage.

> **Status:** working first version. Reviews new PRs, reviews only the new commits on each push, and re-reviews on a `/review` comment. Deploys to Cloud Run with one script.

**Stack:** Gemini 3.5 Flash on Vertex AI ([google-genai](https://github.com/googleapis/python-genai)) · GitHub Apps + REST API · Starlette · Cloud Run · Secret Manager · uv

## What it does

- **Reviews every new pull request.** When a PR is opened, reopened or marked ready for review, the bot reads the diff and posts one review: a short summary plus inline comments on the exact lines that need changes.
- **Reviews only what changed since last time.** On a new push it compares the previous head with the new one and reviews just those commits, so it doesn't repeat itself. After a force-push it falls back to the whole PR.
- **Re-review on demand.** Comment `/review` on a PR to get a fresh full review. Only owners, members and collaborators can trigger it, so strangers can't run up your bill on a public repo.
- **Comments that are worth reading.** It looks for bugs, security issues, missing error handling, race conditions, leaks and performance traps, and gives a concrete fix for each. Style nitpicks are off by default. Each comment is labelled (🐛 Bug, 🔒 Security, ⚡ Performance, 🧯 Error handling, 🧹 Maintainability).
- **Never invents line numbers.** Every comment the model returns is checked against the diff. Comments on lines outside the diff, on unknown files, or duplicates are dropped before posting, so GitHub never rejects the review.
- **Skips the noise.** Lock files, minified and generated files, vendored code, binaries, drafts and bot PRs (Dependabot, Renovate) are skipped. Large PRs are reviewed within a size budget, smallest files first, and the review says what was left out.

Example review on a PR:

> ### Gemini review
>
> This PR switches config loading to an explicit file handle. The new handle is never closed, which leaks a file descriptor on every call.
>
> <sub>1 comment · 2 files reviewed (full diff) · gemini-3.5-flash · 1 skipped. Automated review: verify before acting.</sub>

with an inline comment on `app/io.py` line 2:

> **🐛 Bug**
>
> File handle is never closed; use `with open(path) as f:`.

## How it works

```
 GitHub ──webhook──▶ Cloud Run: /webhook ─── 202 within milliseconds
 (PR opened, push,     │  1. verify X-Hub-Signature-256 (HMAC)
  /review comment)     │  2. decide: review? which commits? de-duplicate redeliveries
                       ▼
               background review task
                       │  3. GitHub App JWT ─▶ installation token
                       │  4. fetch PR + diff (or compare old head...new head)
                       │  5. filter files, number the lines, fit the size budget
                       │  6. Gemini on Vertex AI ─▶ JSON {summary, comments[]}
                       │  7. keep only comments on lines in the diff
                       ▼
 GitHub ◀── one review: summary + inline comments (event: COMMENT)
```

GitHub gives a webhook 10 seconds, and a review takes longer, so the handler answers `202` right away and the review runs in the background. The service is deployed with CPU always allocated (`--no-cpu-throttling`) so Cloud Run keeps working after the response.

**Line numbers the model can trust.** Each patch is rendered with new-file line numbers in front of every line, and the bot records which lines GitHub will accept a comment on. The model cites those numbers; anything else is dropped. If GitHub still rejects a position (the PR moved on mid-review), the same findings are posted in the review body rather than lost.

**Prompt injection.** PR titles, descriptions and code are written by whoever opened the PR. The prompt fences them as untrusted data and tells the model never to follow instructions inside them. The bot also only ever posts `COMMENT` reviews: it can't approve or block a merge, whatever the model is talked into.

## Setup

### 1. Create the GitHub App

Go to **GitHub → Settings → Developer settings → GitHub Apps → New GitHub App** (or an organisation's settings, for an org-wide app).

| Field | Value |
|---|---|
| Homepage URL | this repo's URL |
| Webhook | untick **Active** for now; you'll fill it in after deploying |
| Repository permissions | **Pull requests:** Read and write · **Contents:** Read-only · **Metadata:** Read-only |
| Subscribe to events | **Pull request**, **Issue comment** |
| Where can it be installed | Only on this account |

Create it, note the **App ID**, then under **Private keys** click **Generate a private key** to download the `.pem` file.

### 2. Deploy to Cloud Run

You need the [gcloud CLI](https://cloud.google.com/sdk/docs/install), signed in (`gcloud auth login`), and a project with billing enabled.

```powershell
.\scripts\deploy.ps1 -ProjectId YOUR_PROJECT_ID -AppId 123456 -PrivateKeyPath C:\path\to\your-app.private-key.pem
```

The script is safe to run repeatedly. It:

1. Enables the Cloud Run, Cloud Build, Artifact Registry, Secret Manager and Vertex AI APIs.
2. Creates a `pr-review-bot-runner` service account with `roles/aiplatform.user`, so it can call Gemini without API keys, and access to its two secrets.
3. Stores the App's private key in Secret Manager, and generates a random webhook secret there (kept across redeploys).
4. Builds the `Dockerfile` with Cloud Build and deploys it: 1 vCPU, 512 MiB, up to 3 instances, scaling to zero.

It prints the webhook URL and the command to read the webhook secret.

Later deploys don't need `-PrivateKeyPath`; pass it again only to rotate the key. `-Model` picks another Gemini model.

### 3. Connect the webhook and install

1. In the App's settings, tick **Active** under Webhook, paste the **Webhook URL** (`https://...run.app/webhook`) and the **Webhook secret**, and save. GitHub sends a ping; **Advanced → Recent Deliveries** should show it answered `200`.
2. **Install App** → choose the repositories to review.
3. Open a pull request. The review appears within a minute.

## Trying it without the App

`scripts/review_pr.py` reviews any PR you can read, from your terminal, and prints the review without posting it:

```bash
uv sync
export GITHUB_TOKEN=$(gh auth token)
export GOOGLE_GENAI_USE_ENTERPRISE=1 GOOGLE_CLOUD_PROJECT=your-project GOOGLE_CLOUD_LOCATION=global
gcloud auth application-default login            # once

uv run python scripts/review_pr.py pallets/click#3921          # print only
uv run python scripts/review_pr.py you/your-repo#12 --post     # post it to your own PR
```

Instead of Vertex AI you can set `GOOGLE_API_KEY` to a Gemini API key.

## Configuration

Set these as environment variables (on Cloud Run: `gcloud run services update pr-review-bot --update-env-vars ...`).

| Variable | Default | Purpose |
|---|---|---|
| `REVIEW_MODEL` | `gemini-3.5-flash` | Gemini model |
| `MAX_COMMENTS` | `10` | Most inline comments per review |
| `REVIEW_NITS` | `false` | Also comment on readability nits |
| `REVIEW_DRAFTS` | `false` | Review draft PRs too |
| `SKIP_BOT_PRS` | `true` | Skip PRs opened by bots |
| `MAX_DIFF_CHARS` | `150000` | Diff size budget per review |
| `IGNORE_PATHS` | none | Extra globs to skip, comma-separated, e.g. `docs/*,*.ipynb` |
| `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET` | set by deploy | App credentials |

**Logs.** Each review writes one structured line to Cloud Logging (repo, PR, commit, files, comments posted, comments dropped). Failures are logged with the stack trace:

```
resource.type="cloud_run_revision" resource.labels.service_name="pr-review-bot" severity>=WARNING
```

## Cost

Cloud Run scales to zero between reviews. With CPU always allocated, an instance is billed while it's up (it stays a few minutes after the last request), which for a handful of PRs a day is cents. Gemini 3.5 Flash costs a fraction of a cent for a typical PR; the size budget caps the worst case.

## Limits

- **De-duplication is per instance.** Redelivered webhooks and already-reviewed commits are remembered in memory, so a restart or a second instance could review a commit twice. Rare in practice; Firestore would make it exact.
- **No repository context.** The model sees the diff and a few lines around each change, not the rest of the codebase, so it can miss problems that depend on code elsewhere. Its summary says when it can't tell.
- **Up to 300 files per PR**, the GitHub API's limit for listing PR files.

## Tests

```bash
uv run pytest -q
```

The tests drive the webhook end to end against a fake GitHub API and a fake model: signature checks, every trigger and skip rule, incremental reviews and force-push fallback, comment validation, the 422 fallback, and GitHub App JWT signing with token caching.

## Project layout

```
reviewer/
  app.py      webhook: signature check, trigger rules, de-duplication, background reviews
  review.py   one review end to end: diff, prompt, validation, posting
  llm.py      Gemini call, prompt and JSON schema
  diff.py     patch parsing, line numbering, file filtering, size budget
  github.py   GitHub App auth (JWT, installation tokens) and REST calls
  config.py   settings from environment variables
scripts/
  deploy.ps1  Cloud Run deployment
  review_pr.py  review any PR from the terminal
tests/
main.py       entrypoint (uvicorn on $PORT)
Dockerfile    Cloud Run image
```

## License

MIT
