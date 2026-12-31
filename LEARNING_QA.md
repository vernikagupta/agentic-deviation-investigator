# Learning Q&A

Learning notes from building this project. Organised by topic; in each section the basic questions come first, details after. New notes go into their section, not at the bottom.

## Contents
- [1. Domain](#1-domain)
- [2. Data](#2-data)
- [3. Git](#3-git)
- [4. GitHub CI and branch protection](#4-github-ci-and-branch-protection)
- [5. AWS](#5-aws)
- [6. Terraform](#6-terraform)
- [7. Data pipeline](#7-data-pipeline)

---

## 1. Domain

### What exactly is a cart, and why two carts?
**The cart is the test machine. The filter is the thing being tested.**

**What a cart is:** a stainless-steel trolley with an automated integrity tester:
- gas connection (compressed air or nitrogen),
- pressure regulator and valves (pressurize the filter to 2500 mbar),
- pressure sensor (and flow measurement),
- **Correction (from web search):** automated testers usually do not measure flow on the outlet side. They
  pressurize the inlet side, close it off, measure how fast the inlet pressure drops (pressure decay), and
  calculate the diffusion flow from that. Reason: nothing touches the sterile outlet side. A leak in the
  cart makes the inlet pressure drop faster, so it is counted as filter flow. Temperature changes also
  affect the result. Our synthetic data simplifies this (reports a flow value; pressure falls faster on a
  leak).
- For photos, search "filter integrity test trolley" or "PUPSIT trolley" (supplier pages; keep supplier
  names out of the repo).

### Do we use both carts for every batch?
Yes, every batch uses both carts on its line.
- **Cart 1 (formulation):** filters the solution during transfer from the preparation vessel; removes most
  bacteria early.
- **Cart 2 (final fill):** final sterilizing filter right before the filler; guarantees sterility.
- Two filters in series is common practice: if one has a problem, the other still protects the product.

**In the data**
- Each cart has its own assembly, Pre-IT, PUPSIT and post-use test → 2 summary rows per normal batch.
- Carts never move between lines (line A: A1, A2; line B: B1, B2; line C: C1, C2).
- Both assemblies of a batch share the same autoclave cycle and often the same filter lot.

**Why it helps investigations**
- The two carts of one batch share lot, autoclave cycle, crew and room. Only the cart differs.
- One cart rises, the other stays normal on the same batches → probably the cart (seal, sensor).
- Both rise together → look at what they share: lot, autoclave cycle, crew.

### Is the flow value at StepIndex 1300 the right value?
Yes. The flow at **StepIndex 1300** is the valid result of a test attempt.

**Why 1300**
- 1300 = "test complete". The cart has finished measuring; the value stored here is the final result.
- Before 1300 the value is still changing:
  - 200-400: pressurizing, flow high and falling.
  - 500-600: stabilization and checks.
  - 1200: measuring, flow still settling (incomplete wetting shows it starting high and falling here).
- After 1300: 1400 releases pressure, 1500 cleans up. Flow values there mean nothing.
- 9999 = aborted. No valid result; the cart reports 0.
- SOP-FIT-001: "The final diffusion flow is valid at StepIndex 1300."

**Check it yourself:** for the last attempt of a test, the flow at 1300 should match the summary value
(`PreIT_Flow` / `PUPSIT_Flow`) approximately (a few hundredths difference from signal noise). If it matches,
the right rows were found.

### The assembly summary window is 5-6 h, but a batch takes ~1.5 days. What does the window represent?
- **One filter assembly's preparation:** from build start to PUPSIT end (build, wet, Pre-IT, autoclave,
  re-wet, PUPSIT).
- **Not included:** filling (18-28 h), post-use test (separate file `post_use_tests.csv`, arrives later),
  changeover.

```
Batch (about 1.5 days including changeover)
|-- Cart 1 assembly: build ... PUPSIT      (5-6.5 h)   <- one summary row
|-- Cart 2 assembly: build ... PUPSIT      (5-6.5 h)   <- one summary row, overlaps cart 1
|-------------------- Filling (18-28 h) --------------------|
                                                     Post-use test (both carts)
                                                     Changeover (5-10 h)
```

- Normal batch = 2 summary rows (one per cart), overlapping, near the start of the batch.
- Failed assembly = 3+ rows (the replacement gets its own row with a later window).
- Batch start/end come from MES. Matching = relating the short assembly window to the long MES window.

---

## 2. Data

### How do I know what to check next when exploring a new table?
Don't memorise steps like "split the tag". Ask the same 7 questions of every table, in order. The next
step comes out of the answers.

1. **What is one row?** Look at `head()`. What makes a row unique (the key)?
   Signals: timestamp + tag.
2. **Does each column hold one fact, or several packed together?** If a column hides two facts, you
   cannot filter or group by either one until you split it.
3. **What are the distinct values in each text column?** `value_counts()`, `nunique()`. Shows messy
   variants (e.g. cart name written 4 ways).
4. **What are the ranges of each number column, per group?** `describe()` grouped by category. Shows
   units, outliers, impossible values.
5. **Time:** first and last date, gaps, where the format changes, late rows, duplicates on the key.
6. **What does the project need from this table?** Work backwards. E.g. later we want "the flow result for
   each test on each cart". Which columns does that need?
7. **Compare with `data/README.md`.** Did I find everything it lists? Anything it does not list?

**Example: how "split the tag" comes out of these questions**
- Q3: `value_counts()` on `tag` shows 36 values like `FITC_A1.DiffFlow`, `FITC_A1.Pressure`.
- Q2: each tag holds two facts: which cart (`FITC_A1`) and which signal (`DiffFlow`).
- Q6: we need results per cart and per signal. Packed into one column, you cannot filter "all flow
  readings for cart A1".
- So split it. Same reasoning as `FIT_Cycle_Window` in table 1 (start and end in one string).

**How to use it:** put the 7 questions in the top markdown cell of each table notebook and work through
them in order.

### What time zone are the historian timestamps in?
| File | Time column | Time zone | How to tell |
|---|---|---|---|
| `assembly_summary.csv` before 1 Oct 2025 | `FIT_Cycle_Window` ("start - end") | Not stated | No marker (deliberate ambiguity) |
| `assembly_summary.csv` from 1 Oct 2025 | `Cycle_Start_UTC`, `Cycle_End_UTC` | UTC | Column name, value ends in `Z` |
| `post_use_tests.csv` | `Test_End_UTC` | UTC | Column name, `Z` |
| `test_signals.csv` | `timestamp` | UTC | Ends in `Z` |
| `cart_alarms.csv` | `alarm_time` | UTC | Ends in `Z` |

- **`Z`** at the end of an ISO 8601 time means UTC (zero offset).
- **No marker: never guess.**
  1. Ask the system owner (automation team for the historian) and record the answer in the data docs.
  2. Prove it with data: find the same test in a UTC source (`test_signals.csv` for that cart). If the signal
     times fall inside the summary window as written, it is UTC. A fixed shift (e.g. 5:30 h) means local time.
- Other systems differ: CMMS is local time (IST, UTC+5:30); ERP and QC give local dates only.

### What does `Z` mean in a timestamp?
- `Z` at the end = UTC ("Zulu"). `2025-03-04T21:41:10Z` = 21:41:10 UTC.
- Same moment with offsets: `...T21:41:10+00:00` (UTC) or `2025-03-05T03:11:10+05:30` (IST).
- No `Z` and no offset (e.g. `2025-03-04 21:41:10`) = time zone unknown.
- **Pipeline rule:** in silver, convert every timestamp to UTC and store it time-zone-aware. A timestamp
  without a time zone never gets past silver.

### Do I need to remember every detail of each table?
No: exact counts, dates and percentages are in `DATA_FINDINGS.md`. What matters: the main problems, what
you do about each one, and your own decisions. **9 points, 3 per table:**

| Table | Must know |
|---|---|
| **Assembly summary** | one row per filter assembly (Pre-IT + PUPSIT results), **no batch ID** (match to batches by time) · two formats (Oct 2025) and cart names written 4 ways, which hide duplicates (~1%, resent next day) · junk rows (0 attempts, 12 min) → **quarantine with a reason**, not delete |
| **Test signals** | stored on change; **flow at step 1300 = the test result** (last flow at or before 1300), test pressure 2500 mbar · two tag formats → one cart ID via `equipment_master.csv` · Questionable readings kept and flagged (D-011) |
| **MES batches** | each batch **sent twice** (IN_PROGRESS, then final) → keep the latest · **cancelled batches = filter failures, still matched** (D-012) · no overlaps; changeover ~7 h → an assembly in a gap belongs to the **next** batch |

**Corrections from my say-back (things I said wrong):**
- "For a pharma client" → it is an **independent project on a fictional fill line with synthetic data**.
- "Cards" → **carts**.
- "Zero flow = test not completed" → zero happens when there is **no pressure** (idle, release, cleanup); a real
  reading. Never zero during the test (steps 500-1300). Aborts show step **9999**.
- "Delete junk rows" → **quarantine with a reason**.
- Problem statement must include: **a human approves (QA signs, not the system)** and **similar past cases**.
- MES re-check: the product is **prefilled syringes**, not vials; `total_good` and `rejects` count **syringes**,
  `tubs_processed` counts tubs (trays holding many syringes). One row = **one version** of a batch record; the
  `IN_PROGRESS` row has no end and no counts → **keep the latest** by `record_updated_at`.
- Say the decision, not only the reason: **D-012** = cancelled batches **included in matching**, **excluded from
  product impact** (0 syringes filled).
- Words: an **anomaly** is the early **signal** (e.g. drifting flow); a cancelled batch is the **failure /
  deviation** the anomaly should warn about.
- Changeover gap → **next** batch, because filter preparation happens **before** filling: the assembly is
  being prepared for the upcoming batch.

### What about the cancelled batches: how long, and why 0 units?
| | Completed | Cancelled (13) |
|---|---|---|
| Duration | 19 h to 1 d 18 h, median ~1 d 6 h | 7 min to ~15 h, median ~14 h |
| Tubs / good / rejects | ~2,400 tubs, ~381,000 good | all 0 |

- Filling starts only **after** the filter passed its tests. In these batches the filter failed, then the
  **replacement assembly also failed** (comment: "filter integrity failure on replacement assembly").
- So the batch stopped **during filter preparation**, before any syringe was filled → short, 0 units.
- Clustered: 6 in January 2026, 7 between 30 March and 3 April 2026, several lines → points to a common cause.
- A cancelled batch still has a start and end time → a window → its failed assemblies can be matched (D-012).

### Why must failed (cancelled) batches be matched to their assemblies?
- They are the **end result** of the problems the project is about (filter failed, replacement failed,
  batch lost): the deviations the agent investigates.
- The match links the failed assembly to **its batch**, which gives the investigation its context: line,
  crew, time; later filter lot, autoclave cycle, recent maintenance on the cart. Without the match, a failure
  is a flow value with nothing around it.
- For early warning they are also the **check**: did the system warn **before** these failures, and how many
  days before?
- **Must-have:** if matching drops cancelled batches, the project loses exactly the cases it exists for.

---

## 3. Git

### What is the difference between `git fetch`, `git pull` and `git fetch --prune`?
- **`git fetch`**: asks GitHub what changed (new commits, new or deleted branches) and downloads that info.
  It does **not** change your files or your current branch; it only updates your laptop's view of GitHub.
- **`git pull`**: `git fetch` + merge the changes into your current branch. Your files change.
- **`git fetch --prune`**: fetch, and also remove references to branches that no longer exist on GitHub.
  Plain `git fetch` keeps those old references, so `git branch -a` keeps showing deleted branches.

Example output of `git fetch --prune`:
```
 - [deleted]         (none)     -> origin/ci/pytest-workflow
```
`[deleted]` = reference removed from the laptop; `(none)` = branch no longer on GitHub.

### Why do I have to delete a branch twice (on GitHub and with `git branch -d`)?
There are three things with almost the same name. Each delete removes only one:

| Name | What it is | Removed by |
|---|---|---|
| `ci/pytest-workflow` on GitHub | the remote branch | "Delete branch" button on the merged PR |
| `ci/pytest-workflow` on the laptop | your local branch (made with `git checkout -b`) | `git branch -d ci/pytest-workflow` |
| `origin/ci/pytest-workflow` | the laptop's note that the branch exists on GitHub (remote-tracking reference) | `git fetch --prune` |

- `git branch -d` refuses to delete a branch that is not merged, so you cannot lose work by accident.
- `git branch -D` (capital D) forces the delete. Avoid unless sure.

**Cleanup after every merged PR:**
1. Click "Delete branch" on the merged PR (GitHub copy).
2. `git checkout main` and `git pull` (get the merge onto the laptop).
3. `git branch -d <branch>` (local copy).
4. `git fetch --prune` (old reference).

**Pre-merge checklist (before clicking Merge):**
1. "Files changed" tab: only the files you meant to change.
2. CI check is green; open the log and check the number of tests passed.
3. No secrets or large data files in the diff.

### How do I delete a branch locally and on GitHub? Does the order matter?
- **Order does not matter.** Local and remote are separate copies; delete either first.
- **You cannot delete the branch you are on** (marked `*` in `git branch`). Switch first.
- **Local:**
  ```
  git checkout main
  git pull                                # brings the merge into local main
  git branch -d infra/s3-landing-bucket
  ```
- **Remote:** the "Delete branch" button on the merged PR, or `git push origin --delete <branch>`.
- **Leftover reference:** `git fetch --prune`.

| | What it does | When |
|---|---|---|
| `git branch -d` | deletes **only if merged**; otherwise refuses ("not fully merged") | always use this |
| `git branch -D` | deletes **even if not merged**; unmerged work is lost | only when you really want to throw the work away |

If `-d` refuses for a branch that **is** merged on GitHub, you usually forgot `git pull` on `main` (local
`main` does not know about the merge yet). Pull; do not switch to `-D`.

### Is `.gitignore` pushed to GitHub?
Yes. `.gitignore` itself is always committed: it is the shared rule list, so every clone and CI ignore
the same files. What is never pushed are the **files listed in it** (`.env`, `.venv/`, `data/raw/`,
`*.tfstate`, ...). New Terraform ignore rules go in the same PR as the Terraform code.

---

## 4. GitHub CI and branch protection

### What is CI, and why does it run on a fresh machine?
- **CI (continuous integration):** GitHub runs the tests automatically on every pull request and every push
  to `main`, and marks the PR green (passed) or red (failed).
- **The machine (runner):** a virtual machine in GitHub's cloud, created new for each run from a standard
  image (`runs-on: ubuntu-latest`), and deleted afterwards. It has basic tools but none of the project's
  packages. Free for public repos.
- **Why fresh:** the laptop has things the repo does not record (packages installed by hand, a Python
  version, files not in git like `data/raw/`). A fresh machine installs only what the repo declares, so a
  pass means the code works **from the repo alone**. Every run starts the same, so old runs cannot affect new
  ones.
- **Example:** a test needs `pyarrow`. It is installed on the laptop but not listed in `requirements.txt`.
  Laptop: green. CI: red, `ModuleNotFoundError`. CI caught the missing dependency.
- **Key phrase: "test only what the repo declares."** The main reason is the laptop's hidden extras; "no
  leftovers from earlier runs" is true but the smaller reason.
- **Interview answer (one sentence):** "CI runs on a fresh machine so the code is tested using only what the
  repo declares, not hidden things on my laptop, and every run starts the same, so results are reliable."

### What is in our workflow file (`.github/workflows/ci.yaml`)?
| Part | Ours |
|---|---|
| `name` | `Python CI` |
| `on` | pull requests to `main` and pushes to `main` |
| `jobs` | one job, `test` (the name shown on the PR and used by branch protection) |
| `runs-on` | `ubuntu-latest` |
| `steps` | checkout code → set up Python 3.14 (same as laptop) → `pip install -r requirements.txt` → `pytest -v` |

- `uses:` = a ready-made action (e.g. `actions/checkout@v4`); `run:` = a shell command.
- `cache: 'pip'`: saves pip's **downloaded** package files between runs, keyed on the content of
  `requirements.txt`. Install still runs, but skips downloads. A change in `requirements.txt` builds a new cache.
- `run: |`: several commands, one per line, in the same shell. The step stops at the first failing command.
- YAML: indentation with spaces, never tabs.
- **Choices made in review:** no Ruff lint yet (existing code is not formatted, linting comes later); no
  `if [ -f requirements.txt ]` (a missing file must fail loudly, not be skipped); install only from
  `requirements.txt` (no unpinned extra packages); Python version = laptop version.
- First run: 15 tests passed in about 40 s; whole job about 1 min.

### When does CI run: on push, or when I open a PR?
Depends on the triggers in `ci.yaml` (`push` to `main`, `pull_request` to `main`):

| What you do | CI runs? | Why |
|---|---|---|
| `git push` of a feature branch | no | `push` only triggers for `main` |
| open a PR to `main` | **yes** | `pull_request` trigger |
| push more commits while the PR is open | **yes, again** | the PR is updated |
| merge the PR | **yes, once more** | the merge is a new commit on `main` (a push to `main`) |
| doc push straight to `main` | yes | push to `main` |

- The run after the merge checks the **combined** result on `main`.
- **Could run on every branch push** (remove the `branches` filter under `push`, or use patterns like
  `"infra/**"`). Trade-off: feedback before the PR, but every push to an open PR then runs CI **twice**
  (push + pull_request). Kept as is; for early feedback open a **draft PR** instead.

### What is branch protection, and what did we set? (decision D-013)
- **Branch protection:** rules GitHub enforces on one branch (`main`). CI alone only **reports** a red
  check; branch protection makes it **binding** (cannot merge when red). Together: "CI blocks merges on failure".
- Set as a **ruleset** `protect-main` (Settings → Rules → Rulesets), enforcement **Active** (Disabled =
  saved but does nothing), target: default branch. The ruleset name is only a label.
- **Rules on:** restrict deletions; block force pushes; require a pull request (0 approvals, because you
  cannot approve your own PR); require status check `test`.
- **Off:** "Require branches to be up to date" (extra friction when working alone); "Restrict updates".
- **Restrict updates** = nobody can change `main` at all (push or merge) unless on the bypass list. Every
  merge would need a bypass, and a bypass also skips CI, so CI would protect nothing. It is for frozen branches.
- **Bypass list:** Repository admin, "always", so docs can be pushed straight to `main`. GitHub shows
  "Bypassed rule violations" on such a push. GitHub cannot tell a doc push from a code push: **never use
  bypass for code merges.**

---

## 5. AWS

### What is IAM Identity Center, and what was its purpose for us?
**What it is:** the AWS service for managing who can sign in to AWS and what they can do, in one place.
- Users and groups are created once, or connected to the company's login system (for example Microsoft
  Entra ID or Okta).
- People sign in at one portal page, then pick the AWS account and access level.
- Access levels are **permission sets** (for example "ReadOnly", "Developer"). Behind the scenes each
  becomes an IAM role in each account.
- Every sign-in (console or CLI, `aws configure sso`) gives **temporary credentials** that expire after a
  few hours.

**Why companies use it**
- Many AWS accounts (dev, test, prod, per team): one login for all.
- Someone leaves: disable them once, access to every account is gone.
- No long-lived access keys on laptops (the most common cause of leaks).

**Why it needs AWS Organizations:** it gives access across multiple accounts, and a group of accounts is
managed through an organization.

**Its purpose for us:** only CLI credentials that expire on their own, instead of access keys on the laptop.
- We skipped it: creating an organization ends the free plan and expires the free tier credits immediately.
- For one person with one account, `aws login` gives the same benefit without an organization.

**Interview line:** "In a company I'd use IAM Identity Center with SSO and permission sets across accounts.
For my single-account project I used `aws login` for short-lived CLI credentials, for the same reason:
no long-lived keys."

### So I create an organization in Identity Center, add groups and roles, and people get access to all environments?
Close, but three corrections:
1. **The organization is created in AWS Organizations, not in Identity Center.** Organizations groups several
   AWS accounts (for example dev, test, prod) under one management account. Identity Center sits on top and
   manages who can sign in to them.
2. **In Identity Center you create permission sets, not roles.** You create users and groups, and permission
   sets (access levels like ReadOnly, Developer, Admin). When a permission set is assigned to an account, AWS
   creates the matching IAM role there automatically.
3. **People get only what is assigned, not all environments.** Each assignment = who (user or group) +
   which account + which permission set.

   | Group | Dev account | Prod account |
   |---|---|---|
   | Data engineers | Developer | ReadOnly |
   | QA | ReadOnly | ReadOnly |
   | Platform admins | Admin | Admin |

   No assignment for prod = no access to prod. This is **least privilege**.

**Corrected sentence:** "In AWS Organizations I group my accounts (dev, test, prod). In IAM Identity Center I
create users, groups and permission sets, then assign each group a permission set in specific accounts.
People get only the access that is assigned."

### What is the `aws login` session? Does it expire if I close the terminal? How do I check it?
**What it is:** `aws login` gives the CLI temporary credentials (a key that works for a limited time),
saved in a cache folder under the user's `.aws` folder. Not stored in the terminal.

**Closing the terminal:** does not end it. New terminals, VS Code and reboots keep working until expiry.

**How long:** the CLI refreshes the credentials automatically for up to 12 hours after login. Then run
`aws login` again.

**Check if active:** `aws sts get-caller-identity` (free, changes nothing).
- Active: prints user ID, account, ARN.
- Expired: error saying credentials/token expired or asking to log in.

**End early:** `aws logout` deletes the cached credentials. Do it at the end of the day.

**Security:** while active, anyone using my Windows account can run AWS commands as me, so lock the laptop.
Still much safer than access keys, which never expire on their own.

**For later:** some tools (possibly Terraform, boto3) may not read `aws login` credentials directly yet.
Check when setting up Terraform; there is a standard workaround.

### What is the difference between an IAM user and an IAM role? Do I need a role if I already have a user?
| | IAM **user** (e.g. `vernika-admin`) | IAM **role** |
|---|---|---|
| Who it is for | a **person** | a **job**: a program, a service, or a person doing one specific task |
| How you get access | sign in (`aws login`) | someone or something **assumes** it; AWS gives temporary credentials |
| Permissions here | admin: can do everything in the account | only what is listed (e.g. read/write **one bucket**) |

**Who will access our bucket:**
1. Me now (Console, Terraform): the admin user is fine.
2. The ingestion pipeline (milestone 3): a program. Running it with admin rights means a bug could delete or
   change **anything** in the account, not just this bucket.
3. Later the app on ECS and GitHub Actions (CD): these **must** use roles. Never give a service personal admin
   access or long-term access keys.

**Is a role needed right now?** Strictly not yet (only I use AWS). Options:
- **A. Build a `pipeline` role now:** can only read/write this bucket; assume it when running the pipeline, so
  it runs with least privilege from day one. Small (~30-40 lines of Terraform); common interview topic.
- **B. Defer:** pipeline runs as admin for now; roles in phase 6 when ECS and CD need them.

**Least privilege:** give each identity only the permissions its job needs, nothing more. A bug or a leaked
credential can then only do limited damage.

**Why should the pipeline use a role and not my admin user? Key phrase: "least privilege limits the blast radius."**
- **Least privilege:** the role gets only what the job needs (read/write one bucket).
- **Temporary credentials:** they expire by themselves; no long-term keys to leak.
- **Blast radius:** if the pipeline has a bug or its credentials leak, the damage is limited to what the role
  allows (one bucket). With admin rights, the same bug could delete **anything** in the account.
- **Root account is separate:** root is never used for daily work at all. Daily identity = the `vernika-admin`
  user; the pipeline's identity = its role.
- **Interview answer:** "The pipeline uses its own IAM role with least privilege and temporary credentials, so a
  bug or leaked credential can only touch the one bucket it needs, not the whole account."
- Decision: role chosen, built later, at the latest before pipeline code writes to S3 (milestone 3).

### How is an IAM role built? What are the trust policy and the permission policy?
A role = an identity with **two** policies:

| Policy | Question it answers | Our pipeline role |
|---|---|---|
| **Trust policy** | **who** is allowed to **assume** (use) the role | my IAM user `vernika-admin` (later: ECS, GitHub Actions) |
| **Permission policy** | **what** the role can do once assumed | only our bucket: list, read, write |

**Three Terraform resources (`infra/iam.tf`):**
1. `aws_iam_role`: the role, with the trust policy inside (`assume_role_policy`).
2. `aws_iam_policy`: the permission policy.
3. `aws_iam_role_policy_attachment`: attaches the policy to the role.

**Least-privilege permissions:**
- `s3:ListBucket` on the **bucket** (`aws_s3_bucket.investigator_bucket.arn`).
- `s3:GetObject`, `s3:PutObject` on the **objects** inside it (ARN + `/*`).
- Listing is an action on the bucket; reading/writing are actions on objects. Mixing them up is a common
  cause of "access denied".
- **No `s3:DeleteObject`** for now: the pipeline only reads and writes; versioning protects overwrites. Add
  delete deliberately only if a step needs it.

**Tips:**
- Write policies with the `aws_iam_policy_document` data source (Terraform blocks, not raw JSON): easier to
  read, fewer syntax errors.
- Never type the account number in code (public repo; config not hardcoded): `data "aws_caller_identity"`
  gives the current account ID. The user ARN has the form `arn:aws:iam::<account-id>:user/vernika-admin`.
- Name the role clearly (e.g. `adi-pipeline-role`) so its purpose is obvious in the Console.
- **Use:** an AWS CLI **profile** that assumes the role; the pipeline runs with that profile, so it has only
  the role's permissions, not admin rights.

**Our file `infra/iam.tf` (role `adi-pipeline-role`), block by block:**

| # | Block | What it does | Creates in AWS? |
|---|---|---|---|
| 1 | `data "aws_caller_identity" "current" {}` | looks up who runs Terraform: `.account_id`, `.arn` of my user (never typed: public repo) | no (lookup) |
| 2 | `data "aws_iam_policy_document" "pipeline_trust"` | trust policy: `principals` (type `"AWS"`, my user's ARN) = **who**; `actions = ["sts:AssumeRole"]` = **what is allowed** | no (builds text) |
| 3 | `resource "aws_iam_role" "pipeline"` | the role; `name = "adi-pipeline-role"` (Console name), `assume_role_policy` = block 2 `.json` | **yes** |
| 4 | `data "aws_iam_policy_document" "pipeline_permissions"` | permission rules: `ListBucket` on the bucket ARN; `GetObject`/`PutObject` on ARN + `/*` | no (builds text) |
| 5a | `resource "aws_iam_policy" "pipeline_s3"` | makes the rules from block 4 a real policy in AWS (`adi-pipeline-s3-access`) | **yes** |
| 5b | `resource "aws_iam_role_policy_attachment" "pipeline_s3"` | attaches the policy (5a) to the role (3) | **yes** |

Chain: block 1 (who am I) → block 2 (trust rule) → block 3 (**role**) ← attachment (5b) ← policy (5a) ← block 4 (rules).

- **`data` means two things:** `aws_caller_identity` **looks up** something in AWS; `aws_iam_policy_document`
  only **builds** policy text locally. Neither creates anything; `resource` creates.
- **Local name vs AWS name:** `pipeline` (in `resource "aws_iam_role" "pipeline"`) is only for Terraform, to
  refer to the role from other blocks; `adi-pipeline-role` (`name = ...`) is what AWS and the Console show.
- **Why `/*` only on read/write:** reading and writing act on **files**, so the rule must cover every file
  (`/*`); listing acts on the **bucket**, so no `/*`. Mixed up → "Access Denied".
- **Why the attachment:** a policy on its own does nothing until it is attached to an identity (role or user).
- **Status:** written and validated on branch `infra/iam-pipeline-role` (not yet planned, merged or applied).
  Expected plan: 3 to add (role, policy, attachment), 0 changes to the bucket.

### What is an ARN?
**ARN = Amazon Resource Name:** the full, unique address of anything in AWS. A plain name (e.g.
`vernika-admin`) can exist in many accounts; an ARN points to exactly one thing.

Format: `arn : aws : <service> : <region> : <account-id> : <resource>`

| Thing | ARN |
|---|---|
| our bucket | `arn:aws:s3:::agentic-deviation-investigator-dev-2026` |
| every file in it | `arn:aws:s3:::agentic-deviation-investigator-dev-2026/*` |
| my user | `arn:aws:iam::<account-id>:user/vernika-admin` |
| the pipeline role | `arn:aws:iam::<account-id>:role/adi-pipeline-role` |

- Empty parts: S3 bucket names are unique worldwide (no region, no account); IAM is global (no region).
- Used in **policies** to say exactly which thing a rule applies to: trust policy `identifiers` = my user's
  ARN ("my user `vernika-admin` may assume this role"); permission `resources` = the bucket's ARN.
- In Terraform you rarely type ARNs: `aws_s3_bucket.investigator_bucket.arn`, `data.aws_caller_identity.current.arn`.

### Which AWS region, and why one region for everything?
- **`us-east-1` (N. Virginia)**: widest Bedrock (Claude) model choice, new models appear there first; the
  CLI was already set to it; the data is synthetic, so no rule that it must stay in India.
- Alternative `ap-south-1` (Mumbai): closer, but fewer Bedrock models.
- **Use one region for everything** (S3, IAM, Bedrock, later the rest). Resources in different regions do
  not see each other by default, which causes confusing "not found" errors.

---

## 6. Terraform

### What is Terraform, and why do we need it?
**What it is:** a tool where you **describe** cloud resources in text files (`.tf`), e.g. "an S3 bucket with
these settings", and Terraform creates, changes or deletes them to match. This is called
**infrastructure as code**.

**Why (instead of clicking in the AWS Console):**
1. The project will need many resources (S3, IAM roles, later ECS, RDS, ElastiCache, Secrets Manager,
   CloudWatch). Clicking them correctly by hand is slow and error-prone.
2. **Rebuild exactly:** the files are the full record; delete everything, run Terraform, same setup again.
3. **Delete everything to save money:** `terraform destroy` removes all it created, with no forgotten leftovers.
4. **Changes go through git and PRs:** diff, review, history. `terraform plan` shows the change before it happens.
5. **No hidden settings:** every setting is written down.
6. **Interviews:** the industry standard for this.

The budget alert was made by hand: a one-time safety net needed **before** creating anything that costs money.

### How do I read Terraform syntax?
Every block has the same shape (example from `s3.tf`):
```hcl
resource "aws_s3_bucket" "investigator_bucket" {
  bucket = "agentic-deviation-investigator-dev-2026"
}
```

| Part | Example | Meaning |
|---|---|---|
| keyword | `resource` | kind of block: `resource` = **create** something; `data` = **look up / build** something (creates nothing) |
| type | `"aws_s3_bucket"` | **which** AWS thing; fixed names from the AWS provider |
| local name | `"investigator_bucket"` | **my** name for it, only used inside Terraform |
| `{ }` | between the braces | the settings |
| `key = value` | `bucket = "..."` | one setting |

- **Text vs list:** `"Allow"` = text; `["s3:GetObject", "s3:PutObject"]` = list (square brackets, commas),
  even with one item: `["sts:AssumeRole"]`.
- **Block inside a block** (no `=`): `versioning_configuration { status = "Enabled" }`, `statement { ... }`.
- **Using another block's value (dots):** type . local name . attribute, e.g.
  `aws_s3_bucket.investigator_bucket.arn`. For `data` blocks add `data.` in front:
  `data.aws_caller_identity.current.arn`.
- **Insert a value into text:** `"${aws_s3_bucket.investigator_bucket.arn}/*"`.
- Terraform reads **all** `.tf` files in the folder together, so `iam.tf` can use blocks from `s3.tf`.
- `terraform fmt` lines up spacing; `terraform validate` checks the syntax (no AWS login needed).

### How did I install it on Windows?
- `winget install --id Hashicorp.Terraform -e --accept-source-agreements` (lowercase "c": `-e` exact match
  is case-sensitive; `winget search terraform` shows the exact ID).
- Close and reopen the terminal (PATH updates only in new terminals), then `terraform -version`.

### What are the basic Terraform blocks, commands and state?
- **provider** block: which cloud and region (e.g. AWS, `us-east-1`).
- **resource** block: one thing to create (e.g. an S3 bucket).

| Command | What it does | Changes AWS? |
|---|---|---|
| `terraform init` | downloads the provider plugin into `.terraform/`; once per folder and when providers change | no |
| `terraform plan` | compares files with what exists, **shows** what it would create/change/delete | no |
| `terraform apply` | shows the plan, asks "yes?", then **makes** the changes | yes |
| `terraform destroy` | deletes everything this folder created | yes |

Loop: edit `.tf` → `plan` → read it → `apply` → repeat.

**State (`terraform.tfstate`):** Terraform's record of what it created (IDs, settings). `plan` compares
files ↔ state ↔ real AWS. **Never commit it** (can contain sensitive values; goes in `.gitignore` with
`.terraform/`). **Never delete it** while resources exist, or Terraform forgets them.

### Why always run `terraform plan` and read it before `apply`?
`plan` is a preview of what this run will do, before `apply` changes the live resources. Read it, don't just run it:
- Symbols: `+` create, `~` update in place, `-` destroy, `-/+` **destroy and recreate** (replace).
- Danger: `-/+` on something holding data. Some changes (e.g. renaming a bucket) delete the old resource
  and create a new one; its files are lost.
- It also shows surprises: changes made by hand in the Console (**drift**), a wrong region.
- **Rule:** anything unexpected in the plan → stop and find out why before applying.

### What does our S3 bucket file (`infra/s3.tf`) set up, and why?
| Block | What | Why |
|---|---|---|
| `terraform { required_providers }` | AWS provider, version `~> 6.0` (any 6.x, not 7) | pin the major version so a new major release cannot break the code |
| `provider "aws"` | region `us-east-1` | where everything is created |
| `aws_s3_bucket` | the bucket, with tags; `force_destroy = true` (dev only) | landing zone for the daily drops (milestone 3). `force_destroy` lets `terraform destroy` delete a bucket that still has files. **Never in production.** |
| `aws_s3_bucket_public_access_block` | all 4 settings `true` | nobody on the internet can read the bucket |
| `aws_s3_bucket_versioning` | `Enabled` | an overwritten or deleted file keeps its old version (recovery) |
| `aws_s3_bucket_server_side_encryption_configuration` | `AES256` | files are encrypted at rest (explicit, so it is visible in code) |
| `aws_s3_bucket_lifecycle_configuration` | delete **old (noncurrent) versions** after 30 days; clean up leftover delete markers | versioning keeps every old copy forever, which costs money. **Current files are never deleted.** |

Convention (later): `terraform` + `provider` blocks in their own file (e.g. `providers.tf`), resources in
`s3.tf`; bucket name and region moved into variables ("config in files, not hardcoded").

### What does `aws_s3_bucket.investigator_bucket.id` mean? Is `id` a number?
- A **reference** with 3 parts: resource **type** (`aws_s3_bucket`) . **local name** (`investigator_bucket`,
  only used inside Terraform) . **attribute** (`id`).
- `id` = whatever AWS uses to identify that resource. For an S3 bucket it **is the bucket name** (bucket
  names are globally unique), not a number. For an EC2 server it is a code like `i-0a1b2c3d...`; for an IAM
  role, the role name.
- Other attributes: `.bucket` (also the name), `.arn` (full AWS address, `arn:aws:s3:::<name>`, used in IAM
  policies). See all after apply: `terraform state show aws_s3_bucket.investigator_bucket`.
- **Why a reference, not the typed name:** (1) the name is written once; rename it and every block follows;
  (2) the reference tells Terraform the order (bucket first).

### What does `depends_on` do?
- Terraform works out the order **from references** by itself: the lifecycle block refers to
  `aws_s3_bucket.investigator_bucket.id`, so the bucket is created first.
- The lifecycle block does **not** refer to the versioning resource, so Terraform sees no link and could
  create both at the same time. The lifecycle rule acts on old versions, which only exist once versioning
  is on, so AWS could reject it or apply it oddly.
- `depends_on = [aws_s3_bucket_versioning.investigator_bucket]` adds the missing link: versioning first.
- **Rule:** use `depends_on` only for a real dependency that no reference shows.

### What happens if I change the bucket name?
- In code: every block follows through `.id`, nothing else to edit.
- In AWS: **a bucket cannot be renamed.** `plan` shows `-/+` (destroy old, create new) for the bucket and its
  settings. Files in the old bucket are deleted (or the destroy fails if it is not empty and `force_destroy`
  is off). Choose the name once and keep it.

### What goes in git and what is ignored for Terraform? Why should git see the `.tf` files?
**Rule:** code you write → in git; files tools generate → ignored. (Same as Python: commit `.py` and
`requirements.txt`, ignore `.venv/`, `__pycache__/`.)

| In git | Ignored (`.gitignore`) |
|---|---|
| `*.tf` (the infrastructure) | `.terraform/` (downloaded providers, recreated by `init`) |
| `.terraform.lock.hcl` (pins the exact provider version, like pinned requirements) | `*.tfstate`, `*.tfstate.*` (state and backups; can contain sensitive values) |
| | `crash.log`, `*.tfvars` (variable files, can hold secrets), `override.tf` (local overrides) |

**Why git must see `s3.tf`:** it **is** the infrastructure.
1. Record: laptop lost or folder deleted → rebuild the same bucket from the repo.
2. Review: changes go through a PR, the diff is visible before it is applied.
3. History: when and why a setting changed (audits, interviews).
4. Portfolio: shows you can build cloud infrastructure.

**Mistake made once:** adding `infra/` to `.gitignore` hid all the Terraform code from git. Ignore the
generated files, never the folder with the code.

**Why is the state file never committed? Key phrase: "state can hold secrets and changes on every apply, so it
lives in a protected backend, not in git."**
1. **Secrets:** the state holds the full details of every resource, including values like database passwords.
   The repo is public; anything committed can be read by anyone and stays in git history even if deleted later.
2. **Changes on every apply:** two people applying from different laptops would each commit their own version,
   overwrite each other, and the record would no longer match AWS.
- **Proper place in a team:** a **remote backend**: state stored in an S3 bucket with **locking** (only one
  `apply` at a time). Ours is local on the laptop for now (fine solo); remote state is on the later list.
- **Interview answer:** "The state can contain sensitive values and changes on every apply, so it's never
  committed; in a team it goes in a remote backend like S3 with locking."

### What is `.terraform.lock.hcl`? Is it for recreating the same resources?
No. The lock file is about the **tool** (the provider plugin), not the resources.

| File | What it records | Used for | Git? |
|---|---|---|---|
| `s3.tf` | **what** you want (bucket, settings) | recreating the same resources (with state) | commit |
| `terraform.tfstate` | **what Terraform has created** in AWS | knowing what exists, so it can update or destroy it | ignore |
| `.terraform.lock.hcl` | **which version of the AWS provider plugin** to download | every `init`, on any machine, uses the same plugin version | commit |
| `.terraform/` | the downloaded plugin itself (a large program) | running Terraform on this laptop; recreated by `init` | ignore |

- **Provider plugin:** the program that turns `.tf` files into AWS API calls. Versions can differ (new
  settings, changed defaults, bug fixes).
- Our lock file: `constraints = "~> 6.0"` (what the code allows), `version = "6.74.0"` (what was picked),
  `hashes` (fingerprints; a tampered or corrupted download is refused).
- Without it, `init` next month may pick a newer 6.x, and plans could differ between machines. With it,
  everyone uses 6.74.0 until a deliberate `terraform init -upgrade`.
- Created by `terraform init`, so run `init` (and `plan`) **before** committing.

### In which order: edit, init, plan, commit, apply?
1. Edit `.tf` → 2. `terraform init` → 3. `terraform plan` (read it, fix anything unexpected) → 4. commit
(`.tf` + lock file), push, PR → 5. CI green, merge → 6. `terraform apply` **from `main`**.

**Why apply after the merge:** `main` must always match what is really in AWS. Applying from a branch that is
never merged leaves AWS resources the code on `main` does not describe. Real teams: plan in the PR, apply
after the merge.

### Where and when do I run `terraform apply`?
- **After the PR is merged, on `main`:** `git checkout main`, `git pull`, `cd infra`, `terraform apply`.
- No new `init` needed: `.terraform/` stays in `infra/` (ignored by git, untouched by branch switches).
- Read the plan it shows again, then type `yes` (anything else cancels).
- `plan` never changes AWS; only `apply` creates. After apply, `terraform.tfstate` appears and must **not**
  show in `git status`.
- Later (phase 6, CD): GitHub Actions runs `apply` after a merge, nobody applies from a laptop. Same rule:
  apply only what is on `main`.

**Why from `main` and not a branch? Key phrase: "`main` must always match what's really in AWS."**
- `main` holds the approved code (passed CI, merged through a PR).
- Apply from a branch that is later changed, deleted or never merged → AWS has resources the code on `main`
  does not describe. That mismatch between code and real resources is called **drift**.
- Then whoever reads `main` (a new team member, or me in a month) gets the wrong picture, and their next
  `plan` may even try to delete what was created.
- **Interview answer:** "We apply from `main` so the approved code always matches what's really in AWS;
  applying from a branch causes drift between `main` and AWS."

---

## 7. Data pipeline

### What are landing, bronze, silver and gold? What is milestone 3?
Data moves through layers; each layer has one job:

| Layer | What happens | Cleaning? | Milestone |
|---|---|---|---|
| **Landing** | daily drops arrive in S3 **exactly as the source systems sent them** (CSV, JSON, messy) | none | 3 |
| **Bronze** | same data, converted to **Parquet**, plus **source columns** on every row (`source_file`, `drop_date`, `ingested_at`) | **none**, only the format changes | 3 |
| **Silver** | cleaning: the `DATA_FINDINGS.md` rules (dedupe, cart names, quarantine) | yes | 4 |
| **Gold** | business rules across tables: 4 tables (assemblies, batches, station-days, events) | rules and joins | 5 |

**Milestone 3 builds:** (1) IAM pipeline role (I write the Terraform); (2) landing upload: each daily drop to
`s3://<bucket>/landing/<date>/...` (copies how the plant's systems deliver files); (3) bronze job: landing →
Parquet in `bronze/` with source columns; (4) tests, run by CI on every PR.

**Why bronze if it does not clean anything:**
- **A safe, unchanged copy:** a wrong silver rule is fixed and rerun from bronze; never re-request data from the source.
- **Parquet:** much faster and smaller than CSV, and keeps column types.
- **Source columns:** every row traceable to its file → GMP audit trail, and evidence for the agent later.

**Two production rules:**
- **Incremental:** each run processes only **new** drops, not all 2 years again.
- **Idempotent:** running the same drop twice gives the **same result**, no duplicate rows.

### What does silver do, and why does it not join tables?
Bronze is still messy (4 cart spellings, IST times, °F, duplicates, wrong lots). Silver cleans **each source
table on its own**: one clean table per source table, all days combined (14 tables).

Silver's promise:
- Correct types, one name per thing, UTC times, one unit per measurement.
- One row per real thing: no duplicates, latest version kept.
- Bad rows go to quarantine with a reason; nothing is dropped silently.
- Every row traces back to its bronze file; running again on the same bronze gives the same result.

Why no joins in silver (joins are gold's job):
- A late source does not block the others (MES late → historian silver still builds).
- "Which batch does this assembly belong to" is a business rule; I can change it without re-cleaning.
- One clean table is reused by many gold tables.
- If gold is wrong, check silver first: easier to find the bug.

### How does silver stay idempotent (history table, upsert, key, winner)?
- **History table** (`silver/_processed_files`): which bronze files are done, with their fingerprint (ETag).
  New file → process. Same name but different content → process again. Same → skip.
  - Not S3 timestamps: they can miss a file written during a run and cannot say if the content changed.
  - Write the history row only **after** silver succeeds. Written first + crash = data lost silently.
- **Upsert, not append:** key already there → update the row; not there → insert. So the same content under a
  new file name still gives no duplicates. History decides which files to read; upsert stops duplicates.
- **Key:** the column(s) that identify one real thing (`batch_id`, or cart + start time). Build it from
  **cleaned** values, so `FITC_B1` and `B1` are the same cart.
- **Winner** when 2 rows share a key: source update time first, then version, then drop date.
  Not drop date first: a late file would overwrite newer data (late IN_PROGRESS over COMPLETED).

### How does silver protect the people reading it?
- Write to a **new folder**, check, then switch `_current.json` in one small write (**atomic** = all or
  nothing). A crash leaves users on the old, complete table.
- **Gate checks:** unique keys, row counts add up, table did not shrink, quarantine rate OK. Fail → no switch.
- **Bad row vs bad file:** bad row (empty assembly row, test batch) → quarantine the row, use the rest.
  Bad file (unknown columns, every row fails) → hold the file, retry after the fix.
- **Lock:** one run per table. Two runs both read the old table; the last writer erases the other's rows
  (**lost update**, a race condition). Landing and bronze do not need it: each file has its own fixed path.

### Why do MES, CMMS and QMS have a `_history` table? (D-017)
- Their records change: IN_PROGRESS → COMPLETED, WAPPR → COMP, Open → Closed.
- Upsert keeps only the latest, so an investigation "as of 3 Nov" would see the future.
- So they keep a current table **and** `_history` with every version and when it arrived
  (`available_from`). "As of T": take versions with `available_from <= T`, then the latest per key.

### What did each silver table teach us? (issue → what we do)
- **Assembly summary:** 2 header formats, 4 cart spellings, junk rows → map columns and carts, quarantine junk.
- **MES:** each batch arrives twice → keep the latest; history table.
- **Post-use tests:** 2 failures on completed batches → keep; pass/fail is decided in gold.
- **QC:** every lot passed → "QC passed" cannot rule out a bad lot.
- **ERP:** 43% lots blank, wrong lots reversed (262), no cart column → keep all rows; gold nets them.
- **Autoclave:** AC-02 overheated in 20 cycles but said COMPLETE → never trust `cycle_result`.
- **Cart alarms:** warning burst on B2 two weeks before its failure → the early sign detection must catch.
- **CMMS:** IST, 2 date formats, old location names, HTML notes → UTC, map, strip HTML.
- **QMS:** the first assessment was wrong every time → history keeps the first guess for "as of".
- **Line and room:** one station problem each (Tyvek A, filler B needle 7, vacuum pump A); Line C in °F → °C.

### What does gold do, and how did we decide its tables?
Gold puts every **cross-table rule in one place** (batch matching, autoclave matching, ERP netting, limits),
so detection and the agent use the answers directly.

How to decide the tables:
1. List who uses gold and what they ask.
2. For each question, decide what one row is (the **grain**): assembly, batch, station-day, event.
3. One gold table per grain, not per source.
4. Smaller data becomes summary columns (`leak_stability_alarms_14d`, `batch_filter_lots`), not joined rows.

Why not one big table: joining 2 lots onto each assembly doubles rows and every count (**fan-out**); hourly
room data and assemblies do not fit one row; one row cannot hold both versions of a deviation.
`gold_assemblies` **is** the big table, at one grain.

### What are the 4 gold tables and their main rules? (D-018)
- `gold_assemblies`: one row per assembly (main table). `gold_batches`: one row per batch (impact, lots).
  `gold_station_daily`: one row per station, day and measure. `gold_events`: one timeline for the agent.
- **Assembly → batch:** same line, by time (MES does not know the cart). Start inside → that batch; only end
  inside → that batch; in the changeover gap → next batch. Checked against ERP: right for 1,373 / 1,373 batches.
- **Assembly → autoclave:** cycle inside the assembly window, right autoclave. Unclear → "ambiguous" (10),
  never a guess.
- **Post-use → the last assembly** of that cart in the batch (the filter used for filling).
- **Lots:** 261 − 262 per lot; above 0 = used; blank = unknown.
- **Limits** from the config file; missing value → "unknown", never "in spec".
- **Product at risk:** completed batch with a failed post-use test or a deviation.

### How does gold stay safe, and how does "as of" work?
- **Full rebuild** every run: the data is small, and the same silver always gives the same gold.
- **Gates:** no duplicate keys; 1 gold row per silver assembly and per batch. Fail → nothing switched.
- One lock and one run record per run.
- **As of:** gold holds the latest values. Use `gold_events.available_from` and the silver `_history` tables.
- One line for interviews: "Silver gives one clean, trusted table per source. Gold applies business rules
  across sources at one grain per question, so counts never double and every rule lives in one place."
