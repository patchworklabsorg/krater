# Weave integration

Weave ([patchworklabsorg/weave](https://github.com/patchworklabsorg/weave)) is Patchwork Labs' identity provider: a
Rails app with Doorkeeper and `doorkeeper-openid_connect`, running at `https://weave.patchworklabs.org`. **Weave signs
people in and owns their Krater roles.** All Weave access goes through one adapter, `WeaveClient` (`krater/weave/`).

The maintainer decided this on 2026-10-07. It replaces the short-lived design where roles lived in Krater's database.
See [SPEC.md, Roles & authentication](SPEC.md#roles--authentication).

## What Krater needs from Weave

Krater depends on this Weave work. All of it is merged on Weave `main`:

- the stack patchworklabsorg/weave#156 to #161 (the `groups`, `roles` and `slack` claims);
- app-defined roles: [patchworklabsorg/weave#165](https://github.com/patchworklabsorg/weave/pull/165);
- the directory API: [patchworklabsorg/weave#166](https://github.com/patchworklabsorg/weave/pull/166).

Patch roles (the `patches` scope and claim) need
[patchworklabsorg/weave#288](https://github.com/patchworklabsorg/weave/pull/288), which is not merged yet. See
"Patch roles" below for the deploy order.

Verification before funding reads the directory fields `verification_status`, `minor` and `guardian_verified` (see
"Verification before funding" below). Weave `main` sends all three. A Weave without `verification_status` holds every
project's budget and compute. The demographics gate reads the field
`demographics_answered` and links to Weave's page `/profile/demographics`. Krater also works with a Weave that
doesn't send that field yet (see "Demographics gate" below).

A Weave superadmin must create the roles `reviewer` and `admin` on the Krater app page. There is no `member` role:
everyone Weave lets use the Krater app is a Ganymede member. An admin must add `directory` to the Krater app's scopes.

| Capability | Used for |
| --- | --- |
| OIDC Authorization Code + PKCE (PKCE is **required**) | Sign-in |
| Discovery, JWKS, RS256 id_tokens | Verifying the id_token |
| Claim `sub` | The user row. `sub` is the user's `p_id` (Patchwork ID), e.g. `PWL5A1B2C3D4` |
| Claims `name`, `email` | The signed-in name in the session cookie; never stored (see "Member data" below) |
| Claim `patches` (scope `patches`) | The patch role keys the user holds, per patch. Krater reads its own patch, `ganymede` |
| Claim `roles` (scope `roles`) | Krater's app-defined role keys the user holds (legacy, see "Patch roles") |
| Claim `groups` (scope `groups`) | Group slugs linked to the Krater app; the fallback when `roles` is absent |
| Claims `slack_id`, `slack_member` (scope `slack`) | Mapping Slack clicks to users, and the Slack membership gate |
| The client_credentials grant, scope `directory` | Krater's own token for the directory API |
| The client_credentials grant, scopes `quilt` and `stash` | Krater's own tokens for Quilt's patch API and Stash's archive API |
| The client_credentials grant, scope `reports`, and `POST /api/v1/monthly_reports` | Having Weave email the monthly reports Krater writes (see "Monthly reports") |
| `GET /api/v1/directory/users/{sub}` | The fresh role check before every action, the verification check before a project's compute starts, the demographics gate before every grant application, and names and emails when a page needs them |
| The page `/profile/demographics?return_to=<url>` | Where a member answers the demographics form. Weave sends them back to `return_to` after they save |
| The page `/verification` | Where a member does ID verification. The project and new-job pages link to it |
| `GET /api/v1/directory/users?role=<key>` and `?patch=<slug>&patch_role=<key>` | "Everyone with role X", e.g. reviewers to invite to Slack channels: the union of both lists |
| A second, public app for the `krater` CLI; `GET /oauth/token/info` and `GET /oauth/userinfo` with a member's CLI token | Checking the CLI's tokens (docs/compute/cli.md) |

Krater asks for the sign-in scopes `openid profile email groups roles slack patches`.

## Member data

Weave is the one place that stores member data (patchworklabsorg/internal-docs, "Member data" in `patches.md`).
Krater keeps only each member's Patchwork ID (`users.weave_sub`), plus Weave's `slack_id` and roles for routing Slack
clicks and for navigation. It stores no names, emails or other personal details:

- **One exception** is the gallery's projects from before Krater (`past_projects.credit_names`): the public names
  of people who built one and have no Patchwork account, so Weave holds nothing about them. Each agreed to it.
- **The other** is the addresses of people at groups that lend compute (`partner_contacts`). They have no Patchwork
  account; an admin adds and removes them, and the audit log leaves the address out.
- **Names and emails** are read from the directory when Krater needs them (`krater.services.people`), through the
  directory client's short in-memory cache. A page that can't reach Weave shows the Patchwork ID instead of failing.
- **Who did what** is recorded by Patchwork ID: audit events carry `actor_sub`, the worker's admin-override notice
  gets the admin's `sub` and reads their name when it posts, and a job's history says "a team member" or "an admin".
- **Finding a member** (inviting a teammate) takes a Patchwork ID, looked up directly. An email is refused with a
  request for the Patchwork ID: the directory has no search by email, and there is no member role to list.
- **Slack** uses Weave's `slack_id` only. Krater never looks Slack accounts up by email.
- **The signed-in name** shown in the header comes from the id_token and lives in the signed session cookie only.

When a member asks for their data to be deleted, Krater holds nothing to delete beyond their Patchwork ID and the
content they wrote (proposals, reviews), which belongs to their projects.

## Setting up Weave for Krater

1. Register Krater as a **confidential** OAuth app at `/admin/oauth_applications`.
2. Set the redirect URI to `https://<krater-host>/auth/callback`. Add `http://localhost:<port>/auth/callback` for
   development.
3. Give the app the scopes `openid profile email groups roles slack patches directory`. An admin must add `directory`
   to the Krater app's scopes, or the directory API answers 403. Without `patches` in the app's scopes, Weave refuses
   Krater's sign-in request with `invalid_scope`, and the directory leaves out `patches`. Add `quilt` to send events to Quilt
   ([quilt-integration.md](quilt-integration.md)) and `stash` to archive submitted links in Stash
   ([stash-integration.md](stash-integration.md)); each is a client_credentials scope of the same app. A Weave
   superadmin adds `reports` to send the monthly reports.
4. A superadmin links the Krater app to the patch `ganymede` (the Patch field on the app). On that patch, a Weave superadmin creates the patch roles
   `krater:reviewer` and `krater:admin`. Until the follow-up in "Patch roles" ships, the app roles `reviewer` and
   `admin` on the Krater app page still count too.
5. Give those roles to the reviewer and admin groups (or people) in Weave. Members need no role: the app's access
   policy decides who can use Krater (on staging, everyone who can sign in to Weave).
6. Optional: link the groups `krater-reviewers` and `krater-admins` to the Krater app. Krater only
   reads them when Weave sends no `roles` field at all.
7. Put the app's client id and secret in `KRATER_WEAVE_CLIENT_ID` and `KRATER_WEAVE_CLIENT_SECRET`. Krater uses the
   same pair for sign-in and for its directory token. No separate service key is needed.

## Roles

Weave sends a user's Krater roles two ways, in the id_token and in each directory record:

- the `patches` claim: the patch role keys the user holds in each patch, for example
  `{"ganymede": ["krater:admin", "krater:reviewer", "lead", "quilt:viewer"]}`;
- the `roles` claim (legacy): the app role keys the user holds on the Krater app, with the group slugs as a fallback.

**Krater holds the union of both.** `krater.weave.roles.RoleMapping` is the one place that translates them to
Krater's internal names:

| Patch role key in `ganymede` (setting) | App role key (setting) | Group slug fallback (setting) | Krater role |
| --- | --- | --- | --- |
| `krater:reviewer` (`KRATER_WEAVE_PATCH_ROLE_REVIEWER`) | `reviewer` (`KRATER_WEAVE_ROLE_REVIEWER`) | `krater-reviewers` (`KRATER_WEAVE_GROUP_REVIEWER`) | `ganymede:reviewer` |
| `krater:admin` (`KRATER_WEAVE_PATCH_ROLE_ADMIN`) | `admin` (`KRATER_WEAVE_ROLE_ADMIN`) | `krater-admins` (`KRATER_WEAVE_GROUP_ADMIN`) | `ganymede:admin` |

The patch slug is `KRATER_WEAVE_PATCH` (default `ganymede`).

Rules:

- Everyone Weave signs in or returns holds `ganymede:member`, whatever `roles` or `patches` says.
- Krater reads only its own patch in `patches`, and only the keys in the table. Other patches give nothing. Other keys
  in `ganymede` give nothing: `lead` (the governance patch lead), `quilt:viewer`, or a bare `reviewer`. Every app of a
  patch gets the same claim, so Krater's keys carry the `krater:` prefix.
- `patches` absent (no `patches` scope) or `{}` means no patch role. A malformed value counts as no patch role: not an
  object, a value for `ganymede` that is not a list, or a list with a non-string entry. This fails closed for the
  patch roles only. The app roles still count.
- `roles: []` means "no reviewer or admin role". Krater does not fall back to groups for an empty list.
- Krater uses the group slugs only when the `roles` field is absent. Weave leaves it out when the token has no `roles`
  scope. Weave's `groups` also include groups linked through a role assignment.
- A `roles` value that isn't a list counts as no roles, so a malformed answer fails closed. Unknown keys (such as an
  old `member` role) are ignored.
- The internal names (`ganymede:*`) stay inside Krater. The `Actor`, approval policies and review snapshots use them.
  Nothing outside `krater.weave` sees Weave's keys, slugs or patch slug.

### Patch roles

Weave moves app-specific roles from each app to the app's patch
([patchworklabsorg/weave#288](https://github.com/patchworklabsorg/weave/pull/288)). Krater's `reviewer` and `admin`
app roles become the patch roles `krater:reviewer` and `krater:admin` in `ganymede`. The maintainer approved the move.

During the move, Krater holds the union of the patch roles and the app roles (with the group fallback when `roles` is
absent). Nothing changes for anyone until the Weave import runs, and nobody loses access during the switch.

```mermaid
flowchart LR
  P["patches claim: ganymede"] --> M[RoleMapping]
  R["roles claim, or groups when roles is absent"] --> M
  M --> U["union + ganymede:member"]
```

Deploy order:

1. Weave #288 merges and deploys.
2. In Weave, a superadmin links the Krater app to the patch `ganymede` (the Patch field on the app). The import
   refuses to run without that link.
3. In Weave, add `patches` to the scopes of the Krater app.
4. Run the Weave import, first as a dry run, then with `APPLY=1`:

   ```sh
   bin/rails patches:import_app_roles APP=<krater app> PATCH=ganymede PREFIX=krater ACTOR=<superadmin email>
   bin/rails patches:import_app_roles APP=<krater app> PATCH=ganymede PREFIX=krater ACTOR=<superadmin email> APPLY=1
   ```

   Krater needs no `GROUP_MAP`. It reads the group fallback only when `roles` is absent, and it always asks for
   `roles`.
5. Deploy Krater.

If Krater deploys before its Weave app lists `patches`, Weave refuses every Krater sign-in request with
`invalid_scope`. Actions keep working, because the directory only leaves `patches` out.

**While the union holds, removing someone's reviewer or admin access takes both:** remove the app role (or the group)
and the patch role.

"Everyone with role X" (`list_users_with_role`: reviewer invites to Slack channels, admin keys on boxes through
`box_access`) is the union too, deduplicated by `sub`. Krater asks Weave's directory by app role
(`?role=<key>`) and by patch role (`?patch=ganymede&patch_role=krater:<role>`). Until Weave is set up, the patch
filter answers 403 (the app's scopes don't list `patches`) or 404 (the app isn't linked to the patch, or the patch
has no such role). Krater then logs one warning and uses the app-role list alone. Any other failure fails closed, as
the app-role list does.

Follow-up, in a later PR, once the import ran: remove the app roles and the fallback groups from `RoleMapping`, the
settings, the `?role=` list and this page, so the patch roles are the only source.

## The directory API

Krater calls the directory with an access token of its own OAuth app:

- `POST {issuer}/oauth/token` with `grant_type=client_credentials` and `scope=directory`. The client id and secret go
  in HTTP Basic auth, not in the form body.
- Krater caches the token until 30 seconds before `expires_in`. On a 401 it fetches a new token and retries once.
- A 403 means a user token, a token without the `directory` scope, or an app that may not use the directory. It is a
  configuration error. Krater logs it, does not refetch, and fails closed.
- The API base is `KRATER_WEAVE_API_BASE_URL`. Leave it blank to use `KRATER_WEAVE_ISSUER`.

Endpoints:

- `GET /api/v1/directory/users/{sub}` answers
  `{sub, name, email, email_verified, slack_id, slack_member, slack_required, code_of_conduct_required, groups, roles,
  patches, active, minor, guardian_verified, verification_status, demographics_answered, us_resident, us_residency_checked_on}`. A 404 means the user is unknown or may not use Krater:
  Krater treats them as not a member. Only `active: true` counts as active. `minor`, `guardian_verified`,
  `demographics_answered`, `us_resident`, `slack_required` and `code_of_conduct_required` are booleans that older
  Weave versions leave out (the last two came in weave#274). Krater reads a value that
  isn't a boolean as missing. `us_resident` is also null when the member has no standing residency result.
  `verification_status` is a string (`needs_submission`, `pending`, `verified` or `ineligible`); Krater reads anything
  else as missing. Krater doesn't read `us_residency_checked_on`. Weave sends `patches` only when the Krater app's
  scopes list `patches`; Krater reads it as in "Roles".
- `GET /api/v1/directory/users?role=<key>` (or `?group=<slug>`, which Krater doesn't use) answers
  `{"users": [...]}`, sorted by `sub`. Send exactly one parameter. A role or group that isn't linked to Krater answers
  404: Krater treats it as an empty list and logs a warning.
- `GET /api/v1/directory/users?patch=<slug>&patch_role=<key>` answers the same `{"users": [...]}` for a patch role:
  direct holders and active members of a group that holds it. Send `patch` and `patch_role` together, and no `role`
  or `group`. A 403 means the app's scopes don't list `patches`. A 404 means the app isn't linked to that patch, or
  the patch has no such role. Krater treats both as an empty list, with one warning (see "Patch roles").

`get_user` answers are cached for 60 seconds for page views only: every state-changing action (`fresh_actor` on
anything but a GET/HEAD, and Slack clicks) asks with `fresh=True`, which skips the cache. Any other failure (no answer, a 5xx, malformed JSON) raises
`WeaveUnavailableError`, and the caller fails closed.

## Krater-side contract

### `WeaveClient` interface

```python
class WeaveClient(Protocol):
    def authorization_url(self, *, state: str, nonce: str, code_verifier: str, redirect_uri: str) -> str: ...
    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str, nonce: str) -> WeaveIdentity: ...
    def get_user(self, sub: str) -> WeaveUser | None: ...  # None on 404
    def list_users_with_role(self, role: str) -> list[WeaveUser]: ...  # role is a Krater name
    def send_report(self, report: ReportEmail) -> ReportReceipt: ...  # a monthly report, for Weave to email
```

`WeaveIdentity` (from the id_token) and `WeaveUser` (from the directory) carry `sub`, `name`, `email`,
`email_verified`, `slack_id`, `slack_member` (`None` when Weave didn't say) and `roles` (Krater names). `WeaveUser` also
carries `active`, `minor`, `guardian_verified`, `verification_status`, `demographics_answered` and `us_resident`
(each `None` when Weave didn't say). `exchange_code` verifies the id_token against Weave's JWKS (signature, `iss`, `aud`, `exp`, `nonce`).

### Sign-in (`krater.services.users.sign_in`)

1. Upsert the `User` by `weave_sub`: `roles_cached`, and `slack_user_id` when Weave sent a `slack_id`. If another
   user row still holds that Slack id, it loses it. The name goes into the session cookie, not the database.
2. Stamp `last_login_at`. Weave only signs in people the app's access policy lets in, so Krater refuses nobody here.

### Authorization (`krater.services.users.authorize`)

Every state-changing action asks Weave again by `sub`:

- web actions through `krater.web.deps.fresh_actor` (403 when refused, 503 when Weave is down);
- Slack Approve/Reject clicks through `krater.services.slack_reviews`. The Slack user id only finds the Krater user row
  (`users.slack_user_id`). Krater then re-checks that user by `sub`. There is no lookup by Slack id in Weave. An
  unknown Slack id gets "not linked".

A 404 or `active: false` refuses the action. The record also refreshes the user's cached
roles and Slack id; its name and email ride on the `Actor` for that request only. `roles_cached` is for display and
navigation only.

### Slack membership gate

The gate prefers Weave's `slack_member` from the fresh directory record. When Weave doesn't say, Krater asks Slack
(see [SPEC.md](SPEC.md#roles--authentication)). Weave decides who needs Slack at all:

| Directory record | Krater's answer |
| --- | --- |
| `slack_required: false` (a sponsored project's group waives the Patchwork Slack) | Passes, without asking Slack |
| Not a full member, `code_of_conduct_required: false` (exempt, still a guest) | Refused: ask a Slack admin to promote you |
| Not a full member, otherwise | Refused: join Slack and accept the code of conduct |
| Either field missing (a Weave before weave#274) | Read as required |

### Verification before funding

Weave owns ID verification and the guardian check for members under 18. Krater stores no copy. A project is
approved whatever its team's verification; the budget it grants and its compute wait until Weave clears every team
member (docs/SPEC.md "Verification before funding").

`krater.services.clearance.members_not_cleared` asks the directory by `sub`, with `fresh=True`, for each team member
(the lead and accepted members): when budget is granted and once per held grant per run of the `grant_release` task
(`krater.services.grants`), when a member queues a job or resumes a box (`require_team_cleared`), and once per project
per scheduler pass before renting for a queued job. `require_member_cleared` asks about one person joining a team whose project already
has budget.

| Directory record | Krater's answer |
| --- | --- |
| `verification_status: "verified"`, `minor: false` | Clear |
| `verification_status: "verified"`, `minor: true`, `guardian_verified: true` | Clear |
| `verification_status` anything else: `needs_submission`, `pending`, `ineligible` | Held, and the member is named with the status |
| A record without `verification_status` | Held, with a warning in the log |
| `minor: true`, `guardian_verified` false or missing | Held, and the member is named |
| A record without `minor` | Not known to be a minor, with a warning in the log; ID verification still applies |
| No record (404) | Held, and the member is named as "not available in Weave (no access to Krater)" |
| Weave can't be reached | Held ("try again") |

A 404 holds because Weave's directory hides anyone the Krater app may not serve, a minor whose guardian consent is
missing or was revoked included. A missing `verification_status` holds, unlike a missing `minor`, because Weave
already sends it: a Weave without it is out of date, and compute would otherwise start for unverified teams.

Don't turn on the Krater app's `requires_verification` switch in Weave for this. It stops unverified members from
signing in at all, so they couldn't submit.

```mermaid
sequenceDiagram
    participant M as Member, or the scheduler
    participant K as Krater (clearance)
    participant W as Weave directory
    M->>K: Queue a job, resume a box, or rent for a queued job
    K->>W: GET /api/v1/directory/users/{sub} (fresh), for each team member
    W-->>K: {verification_status, minor, guardian_verified, ...}
    alt someone isn't cleared, or a 404
        K-->>M: Held: these members must be cleared in Weave
    else Weave can't be reached
        K-->>M: Held: try again
    else every member clear
        K-->>M: Queued, or rented
    end
```

The project page and the new-job page use the same lookup (from the short cache) to show whose verification the
compute is waiting on, and why. If Weave can't answer, the page says so and still loads.

### US residency (OSPool)

Only verified US residents may use OSPool capacity. `krater.services.residency` reads the directory's `us_resident`
for every team member (the lead and the accepted members):

| Directory record | Krater's answer |
| --- | --- |
| `us_resident: true` | Counts as a verified US resident |
| `us_resident: false`, null or missing | Not a verified US resident |
| No record (404) | Not a verified US resident |
| Weave can't be reached | `require_us_residents` fails ("try again"). Pages show no status |

This fails closed, like `verification_status` and unlike the demographics gate's and `minor`'s missing-field rule: it is a partner's condition, and no
other Krater path depends on it. The review queue filter (`/reviews?us_residents=true`, the pending queue plus the
approved projects) and the project page read it from the short cache, each member once. A future OSPool job type
checks it fresh.

### Demographics gate

Funders need demographic answers from the members they fund. Weave owns the form and keeps the answers sealed. The
directory never sends the answers. It sends only `demographics_answered: true` once the member saved an answer.
Krater stores no copy.

When a member submits a proposal or an amendment, `krater.services.demographics.require_answered` asks the directory
by the submitter's `sub`, with `fresh=True`. It runs after every other submit check:

| Directory record | Krater's answer |
| --- | --- |
| `demographics_answered: true` | The submission goes through |
| `demographics_answered: false` | Refused. The page links to Weave's form |
| No record (404) | Refused, the same as the verification check |
| A record without `demographics_answered` | The submission goes through, with a warning in the log |
| Weave can't be reached | Refused ("try again") |

A record without the field does not block. This is the same choice as a record without `minor`: Weave ships the
field first, so Krater doesn't block every submission during the rollout. When every Weave sends it, the warning in
the log should stop.

When the gate refuses, Krater undoes the submit, so the saved draft stays as it was. The project page shows the
message and a link to `{KRATER_WEAVE_ISSUER}/profile/demographics?return_to=<project page>`. The project page URL is
built from `KRATER_BASE_URL`. Weave sends the member back to `return_to` after they save, because Krater's origin is
a registered redirect URI origin of its OAuth app. The member then submits again. In stub mode there is no issuer,
so the page names the form but has no link.

Only the submission is gated. Saving a draft is not. A completion asks for no budget, so it is not gated.

### Monthly reports

`WeaveClient.send_report` posts to `/api/v1/monthly_reports` with a token of the scope `reports`. Krater sends plain
text in blocks (`krater.services.report_blocks`), never HTML, and Weave lays them out. The body has `kind`,
`reference`, `subject`, `blocks`, and `sub` (the reader, or for `guardian` the member the report is about); a `partner`
report has `to` and a `pdf` instead of `sub`.

- `202` with `queued`, `sent` and `skipped`: Weave took it. `skipped` is `opted_out` or `no_recipients`.
  For a `guardian` report the answer is always `0`, `0` and nothing skipped, so Krater can't tell whether a parent
  asked for reports, or how many did. Krater marks it `sent`.
- The same `reference` sends nothing twice, so Krater repeats a request whose answer it never got.
- `422`: Weave won't send it as written. Krater marks it failed and an admin looks.
- `503` with `reports_off`: Weave has no reply address yet (its `REPORTS_REPLY_TO`). Like any other failure, the
  report waits and is tried again.
- Links may lead only to the origins of the Krater app's redirect URIs in Weave.

### Disabling someone

Do it in Weave: remove their Krater roles (both the app role and the patch role, see "Patch roles") or their access
to the Krater app, and revoke their tokens. The next action
they take in Krater is refused straight away: actions never use the directory cache. Pages they already have open
can keep showing what they could see for up to 60 seconds. Their boxes keep their SSH keys until the box stops; an
admin can cancel them from the project's Compute page.

## Stub mode

`KRATER_WEAVE_MODE=stub` (refused in production) replaces Weave with `krater/weave/stub_users.json`. Each fixture
user has the fields a real Weave sends: `sub`, `name`, `email`, `email_verified`, `slack_id`, optional
`slack_member`, `groups` (slugs), `roles` (keys), optional `patches` (patch slug to keys) and optional `minor`, `guardian_verified`,
`verification_status`, `demographics_answered` and `us_resident`. Every fixture user has
`verification_status: "verified"`, and `put_user` defaults to it too. No fixture user has `demographics_answered`, so the gate lets them all submit and logs a
warning. One user
(`PWLREVIEWERTWO`) has no `roles` field, to exercise the group fallback. `PWLMINORONE` is a minor without a verified
guardian, `PWLMINORVERIFIED` is a minor with one, and `PWLMEMBERTWO` has no `minor` field. The stub client answers the
directory lookups from the same fixture with the same `RoleMapping`. `PWLPATCHREVIEWER` is a reviewer through the
patch role `krater:reviewer` only, and `PWLMEMBERONE` has `patches: {}`. Like Weave, the stub's
`list_users_with_role` lists by app role and by patch role, so it lists `PWLPATCHREVIEWER` too.

Tests change what Weave says mid-test with `StubWeaveClient.set_roles` (with `patches=` for patch roles), `set_active`, `set_minor`,
`set_guardian_verified`, `set_verification_status`, `set_demographics_answered`, `remove_user` and `put_user`. The
`weave_stub` fixture in `tests/conftest.py` is the stub the test app uses.
