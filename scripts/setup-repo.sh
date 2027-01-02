#!/usr/bin/env bash
set -euo pipefail

# --- Abort reporting ---
# The writes below land in sequence, so an abort part-way through leaves the repository in a
# mixed state — auto-merge and branch deletion on, branch protection absent — with nothing to
# say so. Everything that can be known up front is checked in the preflight, before the first
# write; what is left is a write GitHub refuses, or an API that stops answering mid-run.
#
# This fires on a FAILED COMMAND only. Ctrl-C or SIGTERM still leaves a partial configuration
# without this message; the EXIT trap's checklist is what prints then.
#
# ${LINENO} in an ERR trap reports the LAST line of a multi-line command — for the
# branch-protection PUT that is the heredoc terminator, not the `gh api` line — and it must be
# captured on the FIRST line of the trap body, because bash 3.2 offsets it by the reference's own
# position within that body and would otherwise report a blank line. It is a hint either way, so
# STEP names the operation; `step` sets it and prints the same progress line as before.
STEP="startup"
step() {
  STEP="$1"
  echo "  $1..."
}
trap 'ABORT_LINE=${LINENO}
      echo "" >&2
      echo "!! ABORTED during: ${STEP} (near line ${ABORT_LINE})" >&2
      echo "   ${REPO:-The repository} is PARTIALLY configured: writes before this point, if any," >&2
      echo "   were applied, later ones were not. Re-running is safe once the cause is fixed." >&2' ERR

# Shared repository settings for calvindotsg projects.
# Idempotent — safe to re-run. All commands use PUT/PATCH semantics, and the branch-protection
# PUT reads the existing protection back before replacing the object, so a re-run keeps every
# setting the baseline does not itself decide: status checks, review rules, push restrictions.
#
# Two limits on that claim, both deliberate:
#   - It preserves check NAMES, not the `checks` array's app_id bindings. GitHub re-derives those
#     from which app recently reported each context, so they survive in practice but are not
#     written explicitly. Sending `contexts` and `checks` together is undocumented, so this does
#     not do it.
#   - Three fields ARE the baseline and are written whatever was there: enforce_admins on, force
#     pushes and deletions off.
#
# Usage:
#   ./setup-repo.sh OWNER/REPO
#   ACTIONS_MAY_OPEN_PRS=yes|no ./setup-repo.sh OWNER/REPO
#
# ACTIONS_MAY_OPEN_PRS settles `can_approve_pull_request_reviews`, which decides whether the
# ambient GITHUB_TOKEN may create and approve pull requests. Omit it and the repository's current
# value is preserved rather than overwritten — see the long note beside that step for why the
# asymmetry is deliberate and what it cost to learn.
#
# Project-specific settings NOT included (set separately):
#   - Homepage URL (PyPI vs npm vs none)
#   - Topics (vary per project)
#   - Branch protection status check names (vary per CI matrix)

REPO="${1:?Usage: $0 OWNER/REPO}"

# --- Manual-steps checklist ---
# Printed from an EXIT trap so it appears on the failure path too. A partial run needs this
# checklist more than a clean one does: the abort message above says what was skipped, this says
# what was never automated in the first place. Registered after REPO is known so a usage error
# does not print it.
print_manual_steps() {
  # Suppressed for a repo that was never eligible for configuration in the first place.
  [ "${SKIP_CHECKLIST:-}" = "1" ] && return 0
  echo ""
  echo "==> Manual steps remaining:"
  echo "  1. Set homepage URL:  gh repo edit ${REPO} --homepage <url>"
  echo "  2. Set topics:        gh repo edit ${REPO} --add-topic <topic>"
  echo "  3. Set status checks: gh api --method PUT repos/${REPO}/branches/main/protection --input <payload>"
  echo "  4. Sidebar (About gear icon): uncheck Deployments and Packages if not used"
  echo "  5. Social preview:    ./scripts/social-preview.sh ${REPO}"
  echo "     (GitHub has no API for it. See social-preview/README.md — and check the note there"
  echo "      on GitHub not serving uploaded cards before running it.)"
}
trap print_manual_steps EXIT

echo "==> Configuring ${REPO}"

# --- Preflight ---
# Read and validate BEFORE any write. Discovering by a failed PUT what could have been known here
# means stopping half-configured.
refuse() {
  echo "" >&2
  printf '%s\n' "$@" >&2
  SKIP_CHECKLIST=1
  exit 1
}

# READ THE HTTP STATUS, NOT THE EXIT STATUS. `gh api` exits non-zero for BOTH "not there" (404)
# and "the call failed", and prints its error body to STDOUT, so neither the exit status nor the
# output can tell absence from a 403 rate limit. Only 404 is safe to read as absence. Prints
# nothing when there was no response. The `|| true` is inside the substitution because `pipefail`
# would otherwise fail the caller's assignment on the 404 it needs to handle; callers match exact
# codes, so nothing unexpected passes as an answer.
http_code() {
  gh api "$1" -i --silent 2>/dev/null | head -1 | awk '{print $2}' || true
}

case "${ACTIONS_MAY_OPEN_PRS:-}" in
  yes) WANT_APPROVE=true ;;
  no)  WANT_APPROVE=false ;;
  "")  WANT_APPROVE="" ;;
  *)   refuse "!! ACTIONS_MAY_OPEN_PRS is '${ACTIONS_MAY_OPEN_PRS}'; it takes 'yes' or 'no'. Nothing" \
              "   has been written." ;;
esac

step "Reading repository metadata"
# One call, held for every later section. Each value is validated against its own domain, so a
# shape nobody expected reads as unknown rather than as an answer.
META=$(gh api "repos/${REPO}" --jq '[.visibility, .archived, .fork, .default_branch,
  (.template_repository.full_name // "none")] | map(tostring) | join(" ")' 2>/dev/null) || META=""
read -r VISIBILITY IS_ARCHIVED IS_FORK DEFAULT_BRANCH TEMPLATE_SOURCE <<EOF
${META}
EOF
case "${VISIBILITY}" in public|private|internal) ;; *) VISIBILITY="" ;; esac
case "${IS_ARCHIVED}" in true|false) ;; *) IS_ARCHIVED="" ;; esac
case "${IS_FORK}" in true|false) ;; *) IS_FORK="?" ;; esac
case "${TEMPLATE_SOURCE}" in ''|*[!A-Za-z0-9._/-]*) TEMPLATE_SOURCE="?" ;; esac
if [ -z "${VISIBILITY}" ] || [ -z "${IS_ARCHIVED}" ]; then
  refuse "!! Could not read whether ${REPO} is public or archived, so it is not knowable which" \
         "   parts of the baseline apply. Nothing has been written. Re-run when the API answers."
fi
echo "  visibility: ${VISIBILITY}, archived: ${IS_ARCHIVED}"

# An archived repository is read-only: the very first `gh repo edit` below would fail against it.
# Stop cleanly and say so, rather than aborting mid-run with a 403 that reads like a fault.
if [ "${IS_ARCHIVED}" = "true" ]; then
  echo ""
  echo "==> ${REPO} is ARCHIVED, so GitHub holds it read-only and none of the baseline can be"
  echo "    applied. This is expected, not a failure — unarchive it first if it should be live."
  SKIP_CHECKLIST=1
  exit 0
fi

# Branch protection is the last write and targets `main`. A repo created from a template with no
# first commit has none, so look for it now.
MAIN_CODE=$(http_code "repos/${REPO}/branches/main")
case "${MAIN_CODE}" in
  200) ;;
  404) refuse "!! ${REPO} has no branch named main, which is the branch this script protects" \
              "   (its default branch is set to '${DEFAULT_BRANCH}'). Nothing has been written. Push a" \
              "   first commit to main, or rename the default branch, then re-run." ;;
  *)   refuse "!! Could not read whether ${REPO} has a main branch (HTTP ${MAIN_CODE:-no response})." \
              "   Nothing has been written. Re-run when the API answers." ;;
esac
if [ "${DEFAULT_BRANCH}" != "main" ]; then
  echo "  ⚠  The default branch is '${DEFAULT_BRANCH}', and only main is protected below."
fi

# Why this is asked for or preserved, never assumed: see "Actions permissions" below.
if [ -z "${WANT_APPROVE}" ]; then
  WANT_APPROVE=$(gh api "repos/${REPO}/actions/permissions/workflow" \
    --jq '.can_approve_pull_request_reviews' 2>/dev/null) || WANT_APPROVE=""
  case "${WANT_APPROVE}" in
    true|false) ;;
    *) refuse "!! Could not read whether Actions may create and approve pull requests on ${REPO}, and" \
              "   no ACTIONS_MAY_OPEN_PRS was given to settle it." \
              "   REFUSING to write: that PUT sends both fields, so a guess would turn the setting" \
              "   off, and that breaks any workflow that opens its own pull request — on its next" \
              "   unattended run, with nobody watching. Nothing has been written. Re-run once the API" \
              "   answers, or pass ACTIONS_MAY_OPEN_PRS=yes|no to say which it should be." ;;
  esac
fi

# --- Merge strategy ---
# Squash-only keeps main history clean. PR title + description become the commit
# message, which pairs well with conventional commits and release-please.
step "Setting merge strategy (squash-only)"
gh repo edit "${REPO}" \
  --enable-squash-merge \
  --enable-merge-commit=false \
  --enable-rebase-merge=false \
  --squash-merge-commit-message pr-title-description

# --- Repository features ---
# delete-branch-on-merge: prevents stale branch accumulation after PR merge.
# auto-merge: lets release-please PRs merge once CI passes without manual action.
# allow-update-branch: shows "Update branch" button on PRs when behind main.
# wiki/projects: unused — disable to reduce surface area.
step "Setting repository features"
gh repo edit "${REPO}" \
  --delete-branch-on-merge \
  --enable-auto-merge \
  --allow-update-branch \
  --enable-wiki=false \
  --enable-projects=false

# --- Security ---
# Dependabot alerts + security updates for dependency vulnerabilities.
# Private vulnerability reporting so users can report issues without public disclosure.
step "Enabling security features"
gh api --method PUT "repos/${REPO}/vulnerability-alerts" --silent
gh api --method PUT "repos/${REPO}/automated-security-fixes" --silent

# Private vulnerability reporting is offered on PUBLIC repositories only — the endpoint 404s on a
# private repo and 422s on an archived one. Before this check the script aborted here on every
# private repo, which meant branch protection below was never reached on most of the fleet.
if [ "${VISIBILITY}" = "public" ]; then
  gh api --method PUT "repos/${REPO}/private-vulnerability-reporting" --silent
else
  echo "  ·  ${VISIBILITY} repo — private vulnerability reporting is public-only, skipped."
  echo "     SECURITY.md's email fallback is the reporting channel here."
fi

# --- Actions permissions ---
# The GITHUB_TOKEN handed to a workflow that declares no `permissions:` block of its own.
# `write` is GitHub's legacy default and grants contents, issues, pull-requests and packages
# write to every such job — far more than anything here needs, and it is granted to third-party
# actions running in that job too. `read` is the correct floor; a workflow that genuinely needs
# more should say so in its own `permissions:` block, where it is reviewable.
#
# `can_approve_pull_request_reviews` IS TWO PERMISSIONS UNDER ONE NAME, AND ONLY ONE OF THEM IS IN
# THE NAME. It governs whether Actions may APPROVE a pull request — the thing this baseline wants
# off, since it would let a workflow satisfy a review requirement without a human — and ALSO
# whether Actions may CREATE one at all. GitHub's own error message is the one place both appear:
# "GitHub Actions is not permitted to create or approve pull requests (createPullRequest)".
#
# THE COMMENT THAT USED TO SIT HERE SAID ONLY "stops Actions approving pull requests", AND THAT
# HALF-TRUTH COST TWO NIGHTS OF DATA. Set against the branch protection below, a blanket `false`
# contradicts it on any repository with a write-bot: protection says every change arrives as a
# pull request, and this says the one automated author may not open one. Nothing the bot's
# workflow can be rewritten to do satisfies both.
#
# MEASURED, NOT REASONED. When this baseline reached calvindotsg/portfolio-v2 its nightly Strava
# job died on `GH006: Protected branch update failed … Changes must be made through a pull
# request` for two nights running, unnoticed. Rewritten to open a pull request, it then died on
# `createPullRequest`. calvindotsg/mac-upkeep and calvindotsg/homebrew-tap did NOT break on the
# same baseline, and the reason is the whole lesson: this setting scopes the AMBIENT
# `GITHUB_TOKEN` only. Those two open their pull requests as a GitHub App and as a PAT
# respectively, which are different identities and are not covered by it. portfolio-v2 was the
# one repo whose bot used the ambient token.
#
# SO THE VALUE IS ASKED FOR RATHER THAN ASSUMED, and when it is not given this preserves what is
# already there instead of flipping it. That asymmetry is deliberate. Turning it off silently
# breaks a bot on its next unattended run, which is the failure that has actually happened here;
# leaving it on where nobody meant it is visible in this script's own output, every run. Read
# the warning below rather than scrolling past it.
step "Restricting default workflow permissions"

gh api --method PUT "repos/${REPO}/actions/permissions/workflow" \
  --silent \
  -F default_workflow_permissions=read \
  -F "can_approve_pull_request_reviews=${WANT_APPROVE}"

if [ "${WANT_APPROVE}" = "true" ]; then
  echo "  ⚠  Actions MAY create and approve pull requests on ${REPO}."
  echo "     This is not the baseline posture. It is what a repository needs when one of its own"
  echo "     workflows opens a pull request using the ambient GITHUB_TOKEN — and the better answer"
  echo "     is usually a GitHub App or a PAT for that one call, which this setting does not"
  echo "     govern, leaving it off here. If nothing here needs it:"
  echo "       ACTIONS_MAY_OPEN_PRS=no $0 ${REPO}"
fi

# --- Secret scanning ---
# PUBLIC only, and not by preference: on a private repository both fields require GitHub Advanced
# Security, and without it they are absent from the API response entirely rather than merely
# disabled. Sending them there would fail the run for a feature the account cannot use.
#
# Scope worth knowing: push protection blocks PROVIDER patterns — tokens whose shape GitHub and
# its partners publish. It does not cover private keys, connection strings or bespoke secrets;
# `secret_scanning_non_provider_patterns` is what covers those, it is a paid feature, and it is
# disabled across this fleet. Treat this as a partial control, not a guarantee.
if [ "${VISIBILITY}" = "public" ]; then
  step "Enabling secret scanning and push protection"
  gh api --method PATCH "repos/${REPO}" \
    --silent \
    --input - <<'EOF'
{
  "security_and_analysis": {
    "secret_scanning": { "status": "enabled" },
    "secret_scanning_push_protection": { "status": "enabled" }
  }
}
EOF
else
  echo "  ·  ${VISIBILITY} repo — secret scanning needs GitHub Advanced Security, skipped."
fi

# --- Branch protection ---
# Require PRs (0 approvals — solo maintainer). On its own this does NOT enforce CI: with no
# contexts in the payload there is nothing to gate on, which is why any that already exist are
# read back and written straight through rather than overwritten.
# Enforce admins so the maintainer can't bypass accidentally.
# No force pushes or deletions on main.
#
# NOTE: Status check names are NOT set here because they vary per project
# (e.g. "test (3.11)" for Python vs "test" for TypeScript).
# Set them separately:
#   gh api --method PUT repos/OWNER/REPO/branches/main/protection \
#     --input <payload-with-contexts>
# Once set, re-running this script keeps them — see the read-back below.
#
# This endpoint reports and replaces CLASSIC protection only. A branch protected by a ruleset is
# invisible to it and is left untouched; see README.md for how to check both systems.
#
# PUT here is FULL REPLACEMENT: a field the payload omits goes back to its default, and null means
# "disable" rather than "leave alone". So the payload is built from what is there now. Three
# fields are the baseline's own and are written regardless: enforce_admins, allow_force_pushes,
# allow_deletions. Every other one the endpoint accepts is carried over.
#
# The GET and PUT shapes differ: flags come back as {"enabled": bool}, and people, teams and apps
# as whole objects where the PUT takes logins and slugs. An empty list is kept as an empty list,
# because "nobody may push" is not the same setting as null, "no restriction".
#
# Read here rather than in the preflight, so the copy written back is as fresh as it can be.
step "Setting branch protection (preserving what is already set)"
PROTECTION_PATH="repos/${REPO}/branches/main/protection"
# shellcheck disable=SC2016  # $r is jq's, and must reach gh unexpanded.
PAYLOAD_JQ='
  def on(f): (f.enabled // false);
  def actors: {users: [.users[]?.login], teams: [.teams[]?.slug], apps: [.apps[]?.slug]};
  (.required_pull_request_reviews // {}) as $r
  | {
      required_status_checks: (.required_status_checks | if . then {strict, contexts} else null end),
      enforce_admins: true,
      required_pull_request_reviews: ({
        required_approving_review_count: ($r.required_approving_review_count // 0),
        dismiss_stale_reviews: ($r.dismiss_stale_reviews // false),
        require_code_owner_reviews: ($r.require_code_owner_reviews // false),
        require_last_push_approval: ($r.require_last_push_approval // false)
      }
      + (if $r.dismissal_restrictions
         then {dismissal_restrictions: ($r.dismissal_restrictions | actors)} else {} end)
      + (if $r.bypass_pull_request_allowances
         then {bypass_pull_request_allowances: ($r.bypass_pull_request_allowances | actors)} else {} end)),
      restrictions: (.restrictions | if . then actors else null end),
      required_linear_history: on(.required_linear_history),
      block_creations: on(.block_creations),
      required_conversation_resolution: on(.required_conversation_resolution),
      lock_branch: on(.lock_branch),
      allow_fork_syncing: on(.allow_fork_syncing),
      allow_force_pushes: false,
      allow_deletions: false
    }'
PROTECTION_CODE=$(http_code "${PROTECTION_PATH}")
case "${PROTECTION_CODE}" in
  200)
    PAYLOAD=$(gh api "${PROTECTION_PATH}" --jq "${PAYLOAD_JQ}" 2>/dev/null) || PAYLOAD=""
    ;;
  404)
    # No classic protection yet, so nothing to preserve.
    PAYLOAD='{
  "required_status_checks": null,
  "enforce_admins": true,
  "required_pull_request_reviews": { "required_approving_review_count": 0 },
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false
}'
    ;;
  *)
    PAYLOAD=""
    ;;
esac
if [ -z "${PAYLOAD}" ]; then
  echo "" >&2
  echo "!! Could not read the existing branch protection (HTTP ${PROTECTION_CODE:-no response})." >&2
  echo "   REFUSING to write it: this PUT replaces the whole object, so writing it now could" >&2
  echo "   delete settings that are configured but unreadable right now." >&2
  echo "   Everything before this step was applied. Re-run once the API is answering." >&2
  exit 1
fi
printf '%s\n' "${PAYLOAD}" | gh api --method PUT "${PROTECTION_PATH}" --silent --input -

# --- Dependabot liveness (REPORT ONLY — this section writes nothing) ---
#
# The three PUTs above cover ALERTS and SECURITY updates, which have API endpoints. They say
# nothing about VERSION updates, which have none: version updates are enabled solely by a
# `dependabot.yml` being present, and GitHub exposes no endpoint that reports whether they are
# actually running. So this is the one part of the script that has to be inferred rather than
# set, and it is why it reports instead of acting.
#
# IT EXISTS BECAUSE THE SILENT FAILURE IS REAL, not hypothetical. `calvindotsg/portfolio-v2`
# carried a valid `dependabot.yml` for 17 days that did nothing, because the repository was a
# fork: GitHub withholds version updates from a fork whose config arrived that way, and asks
# for a separate click under Settings. Nothing surfaces that. The file looks configured, the
# pins go stale anyway, and the only tell is a bump that never arrives.
echo ""
echo "==> Dependabot version updates (report only, nothing written):"

CONFIG_CODE=$(http_code "repos/${REPO}/contents/.github/dependabot.yml")
if [ "${CONFIG_CODE}" = "200" ]; then
  echo "  config:    .github/dependabot.yml present"

  # This dynamic workflow appears once Dependabot has actually run an update job. Treat it as
  # corroboration rather than proof: it is a small sample, and GitHub documents no contract for it.
  # The `||` sits OUTSIDE each substitution below: inside, the sentinel would be appended to gh's
  # error body on stdout and match no arm.
  HAS_RUNS=$(gh api "repos/${REPO}/actions/workflows?per_page=100" \
    --jq '[.workflows[] | select(.name == "Dependabot Updates")] | length' 2>/dev/null) || HAS_RUNS="?"
  case "${HAS_RUNS}" in ''|*[!0-9]*) HAS_RUNS="?" ;; esac

  # `gh pr list` exits 0 and prints 0 for an unreachable repository, so a zero here cannot be
  # told apart from a genuine absence of bot PRs. It is corroboration, never proof on its own.
  PR_COUNT=$(gh pr list --repo "${REPO}" --state all --author "app/dependabot" \
    --limit 100 --json number --jq 'length' 2>/dev/null) || PR_COUNT="?"
  case "${PR_COUNT}" in ''|*[!0-9]*) PR_COUNT="?" ;; 100) PR_COUNT="100 or more" ;; esac

  echo "  fork:      ${IS_FORK}"
  echo "  archived:  ${IS_ARCHIVED}"
  echo "  update runs seen: ${HAS_RUNS}    bot PRs seen: ${PR_COUNT}"

  if [ "${IS_FORK}" = "true" ]; then
    echo "  ⚠  THIS IS A FORK, so version updates are OFF until someone clicks Enable:"
    echo "     Settings > Advanced Security > Dependabot version updates"
  elif [ "${IS_FORK}" = "?" ] || [ "${HAS_RUNS}" = "?" ] || [ "${PR_COUNT}" = "?" ]; then
    # Must outrank the arm below it: with the metadata lookups failed, "0 runs and 0 PRs" is not
    # evidence of anything, and diagnosing two confident causes from it is the failure this
    # section exists to avoid.
    echo "  ?  Could not determine liveness — an API lookup failed. Nothing below it is known."
    echo "     Re-run before trusting this section."
  elif [ "${PR_COUNT}" = "0" ] && [ "${HAS_RUNS}" = "0" ]; then
    echo "  ⚠  No bot pull request has ever been opened and no update run is visible."
    echo "     Either the config is newer than its first interval, or it is not running."
    echo "     Confirm against a dependency whose newer release predates the last expected run."
  else
    echo "  ✓  Has produced update activity."
  fi
elif [ "${CONFIG_CODE}" = "404" ]; then
  echo "  config:    no .github/dependabot.yml — version updates are not configured"
else
  echo "  config:    ?  could not read .github/dependabot.yml (HTTP ${CONFIG_CODE:-no response})."
  echo "     Whether version updates are configured is not known. Re-run before trusting this section."
fi

# --- Template detection (optional nudge) ---
if [ "${TEMPLATE_SOURCE}" = "?" ]; then
  echo ""
  echo "==> ?  Could not read whether ${REPO} came from a template. If it did, run its init.sh."
elif [ "${TEMPLATE_SOURCE}" != "none" ]; then
  echo ""
  echo "==> Detected template source: ${TEMPLATE_SOURCE}"
  echo "  If you haven't already, clone this repo and run:"
  echo "    bash scripts/init.sh"
  echo "  to substitute placeholder values."
fi

# Reached only when every write above succeeded; the checklist follows from the EXIT trap.
echo ""
echo "==> Done. ${REPO} configured."
