# Cadence GitHub integration

A Workspace can connect multiple GitHub App installations. A GitHub installation is assigned to one Workspace. An administrator can enable specific repositories and optionally scope each to a Team or Project. Existing Issue, Project, Team, Workspace, and linked commit rows are retained.

## Set up the GitHub App

1. Set the **Setup URL** to the frontend origin plus `/api/github/install/callback`. Cadence also accepts the previous `/settings/integrations/github/callback` backend setup path.
2. Set the OAuth **Callback URL** to the frontend origin plus `/api/github/account/callback`. Leave **Request user authorization during installation** disabled. Cadence starts the separate OAuth flow itself, verifies the installing GitHub owner, and binds the callback to the signed-in Cadence administrator.
3. Set the **Webhook URL** to a reachable HTTPS endpoint forwarding to FastAPI at `POST /github/webhook`. Configure the same webhook secret on both sides. For a local test, forward a private webhook relay to FastAPI port 8000. Keep the browser hostname consistent across setup and OAuth.
4. Set repository permissions **Metadata (read)**, **Contents (read)**, **Pull requests (read)**, **Checks (read)**, and **Commit statuses (read)**. Grant **Members (read)** at the organization level to verify organization owners. For PR backlinks add **Issues (write)** or the applicable **Pull requests (write)** permission. In-app review requires **Pull requests (write)**. In-app merge additionally requires **Contents (write)**. GitHub branch protection still applies. Enable `create`, `push`, `pull_request`, `pull_request_review`, `pull_request_review_comment`, `check_run`, and `status`. GitHub App installation and repository-access events are also handled.
5. Generate the installation private key and keep it outside of the Git repositories. Put the credentials in the backend environment or a secret manager.

```dotenv
GITHUB_APP_ID=your-app-id
GITHUB_APP_SLUG=your-app-slug
GITHUB_PRIVATE_KEY_PATH=C:\secure\github-app.pem
GITHUB_WEBHOOK_SECRET=a-long-random-secret
GITHUB_CLIENT_ID=your-github-app-client-id
GITHUB_CLIENT_SECRET=your-github-app-client-secret
GITHUB_TOKEN_ENCRYPTION_KEY=a-fernet-key-generated-below
GITHUB_FRONTEND_URL=http://localhost:5173
GITHUB_SETUP_URL=http://localhost:5173/api/github/install/callback
GITHUB_USER_CALLBACK=http://localhost:5173/api/github/account/callback
# Optional public frontend URL for links in GitHub PR comments
# GITHUB_ISSUE_BASE_URL=https://cadence.example.com
```

Generate an encryption key locally with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Store and back up that key securely. Personal tokens are encrypted at rest and refreshed when GitHub issues a refresh token. The backend mints short-lived installation tokens as needed. The browser never receives a GitHub credential.

Restart FastAPI. It runs the additive migration at startup. You can also apply it ahead of deployment with `python migrate_github_workflow.py`. Open **Settings → Integrations → GitHub**, authorize the App, enable a repository, and save its scope. Complete **Personal GitHub account** separately to enable review and merge under your own identity. Disconnecting an installation disables Cadence synchronization. To revoke the underlying App installation on GitHub, remove it from GitHub's installation settings.

## Workflow and data

- Use the branch name copied from Cadence to create a branch in your existing local clone, then push and open a PR. The branch format defaults to `{issue_id}-{title}`. Cadence does not create repositories or remote branches.
- Matching identifiers in the PR title or branch create completion links. In the PR description, `Fixes KEY-3` creates a completion link and `Part of KEY-3` creates a contribution link. An explicit contribution overrides an implicit title or branch link. An explicit completion takes precedence if both phrases name the same Issue.
- Workspace admins opt in to PR backlinks. The App maintains one identified comment per PR. In a public repository this publishes linked Issue identifiers and URLs into that repository. Cadence still requires access to the Workspace and Team when opening the link.
- Teams can set target branch patterns and status mappings, or disable individual stages. An empty target list uses each repository's default branch. All matching completion PRs must be merged before an Issue reaches Done. A closed unmerged completion PR still blocks Done while it remains linked. Use a contribution link for supporting work.
- Signature-verified deliveries enter a durable queue before processing. The worker retries accepted deliveries and shows failures and manual retry in settings. If GitHub could not reach Cadence at all, redeliver from GitHub **Recent deliveries** after service returns. See [GitHub delivery recovery](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries).
- Existing one-repository installations are imported when ownership is unambiguous. Refresh repository access to resolve the old repository name to its GitHub ID. Historical GitHub events are not backfilled.
- Run the isolated integration test from Cadence-Services with `python -B tests/test_github_workflow.py`. It uses SQLite and a fake GitHub API rather than the configured GitHub App or PostgreSQL database.

GitHub references: [Installation access token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app), [GitHub App user access token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app).
