# Agora

A mini-Jenkins to evaluate student projects during their defenses.
A **job** is a set of tests (files and a command). You add GitHub repositories to it (by uploading a list),
run one or all of them, and the output is shown live, as in a terminal. The history is kept.

```
FastAPI (1 process) ── SQLite (data/agora.db)
   │  asyncio workers (AGORA_WORKERS)
   ├─ git clone --depth 1      (on the host, token never written to disk)
   └─ docker run agora-runner  (--network none, limited RAM/CPU/PIDs, non-root user)
        /work  = the student's repository (current directory)
        /tests = the job's files (read-only)
   └─ output (pseudo-TTY) → data/logs/<build>.log → UI (incremental polling)
```

## Writing a set of tests

- The job's files (e.g. `tests.sh`, `main.c`) are mounted in `/tests`, the repository in `/work`.
- The default command is `bash /tests/tests.sh`. Exit code `0` = ✅, anything else ❌.
- No network. Write in `/work` or `/tmp`. Stdin = `/dev/null` (send inputs through a pipe).
- Printing `AGORA_SCORE: 7/10` fills the *Score* column (the last occurrence wins).
- Ready-to-use template: [`examples/c-functions/`](examples/c-functions) compiles `main.c` with files from the student and checks their functions.

## Repository list

One repository per line; the other words on the line become the displayed name. Invalid lines are reported.

```
jean.dupont, https://github.com/my-org/project1-jean.dupont
git@github.com:my-org/project1-marie.curie.git
github.com/my-org/project1-alan.turing
```

### From GitHub (*add repositories* button)

In the *Repositories* tab of a job, enter the organization and a pattern (glob `project1-*`, or `re:` + regex).
*add repositories* creates the list; the same button (*update repositories*) updates it: new repositories are added,
those that no longer exist are removed. A pattern that finds nothing never changes the list.
Each group is named after the emails of the commit authors (filtered by `AGORA_EMAIL_DOMAIN`), or after the
repository number if there is no commit. The ✎ pencil renames by hand; an edited name is never overwritten.
Requires `AGORA_GITHUB_TOKEN` (read-only) to query the API.

### Cloning: one SSH key per grader

Repositories are cloned **over SSH with the key of the account that starts the build** (URLs converted to `git@github.com:`).
Each user generates their key in *my account* (the private key stays in `data/keys/`, mode 0600), then adds the
public key on GitHub. Without a key, running a job returns an error immediately. Deleting an account deletes its key.

### Run limit

Each non-admin has 15 runs **in total** (adjustable by the admin in *users*, counter
reset with ↺). One run = one click on ▶ (single repository, all, or filtered), whatever the number of repositories.

## Analyzing the results

- **Sorting and filters**: the repository list can be filtered by text and by status (failing, passing, running, never run) and sorted
  (name, score, status, date, duration). *Run shown* only runs the displayed repositories: filter on "failing" to rerun the failures.
- **Colors**: green at 100%, yellow from 70%, orange from 30%, red below that and for real errors
  (clone, docker, timeout without a score). A failed build keeps the color of its partial score: 85/100 is yellow, not red.
  The thresholds are `LEVEL_GOOD` and `LEVEL_MID` at the top of `static/app.js`.
- **Failed tests**: a `✘ label` line in the output is a failed test, a `━━ name` line opens a section: print
  them from your tests. Failures are listed on the build page, and the *Failures* tab of a job ranks the tests
  by the number of students who fail them, with the list of names.
- **Notes**: the note icon on a row saves a free comment on a repository (remarks from the defense), exported in the CSV.
- **Similarity**: at each clone, the sources are reduced to a fingerprint (variable names, numbers, strings and comments
  are ignored, then hashing over 7-token windows and *winnowing*). The *Similarity* tab lists the pairs that share a
  large part of their code. Code common to at least a quarter of the class (provided skeleton) is ignored.
  A high score means "read both", not "cheating".
- **Coding style**: Agora can run a style checker on each repository, before the tests and whatever the Makefile, in a separate
  container (timeout `AGORA_STYLE_TIMEOUT`, 90 s by default). Bring your own checker: install it in the image (`runner/Dockerfile`),
  then set `AGORA_STYLE_COMMAND` for the whole server or *Style command* in the settings of a job. Without a command, there is no check.
  Each repository then shows three numbers `X Y Z` (major, minor, info); zero stays gray. If the checker is missing from the
  image, the column shows `? ? ?` with the reason in a tooltip. The details (file, line, rule) are on the build page, and the
  *Style* tab ranks the rules by number of repositories. The same violation repeated several times is counted once.
  Three output formats are understood:

  ```
  file.c:38:14: warning: [Tool] [Major] message (C-F3)
  file.c:12: MAJOR:C-F3 # message
  file.c:4:1: warning: message [C-F3]
  ```

  If your tests or Makefiles already run the checker, list its name in `AGORA_STYLE_TOOLS`: a clean repository then shows `0 0 0` instead of a blank.

### Memory: what to put in `tests.sh`

Style needs nothing in the test (see above): the checker only has to be installed in the image (`runner/Dockerfile`).
For memory:

```bash
# leaks and invalid accesses: valgrind returns code 42 if it finds something
valgrind -q --leak-check=full --error-exitcode=42 ./my_program args >/dev/null 2>/tmp/vg
if [ $? -eq 42 ]; then
    echo "✘ valgrind"
    head -5 /tmp/vg
fi
```

## Scheduling

*Settings* tab of a job (owner only), *scheduled runs* card: runs all the repositories **once** at a given date
(submission at a deadline) or **repeatedly** with a 5-field cron expression (`minute hour day-of-month month day-of-week`,
lists, ranges, steps `*/15`, `@daily`…). When both day of month and day of week are set, either **one** is enough (standard cron).
The time zone is `AGORA_TZ` (e.g. `Europe/Paris`), otherwise the server's time. A run missed by more than 15 minutes (server off)
is skipped and reported rather than started late. Scheduled runs use your SSH key and do not count toward your run limit.

## Visibility and sharing

A job (and the folders you create) is only visible to its creator and the admins. In *Settings → sharing*, the creator
chooses who else can see it. The people it is shared with view the results and start builds
(with their own SSH key and their own quota); only the creator and the admins edit, share or delete it.
When an account is deleted, its jobs go to the admin who deletes it.

## Publishing to ENKI

The results of a build can be shown on ENKI to the student concerned (and to them only).

- **Manual run**: *show to students* checkbox next to *Run all* / *Run shown* (remembered per job); it also applies
  to the ▶ of a single repository.
- **Scheduling**: *show to students* checkbox in the *scheduled runs* form; the builds started by that run
  are published.
- **Content**: status, score, failed tests by section, coding style counters, commit. The full output is only
  sent if the job has *Students may read the full output on ENKI* checked (leave it unchecked if it reveals the tests).
- **Matching**: ENKI finds the student through the repository name (`AI-ENKI-<assignment>-firstname.lastname`).
- **Delivery**: POST signed with HMAC-SHA256 (`X-Enki-Timestamp`, `X-Enki-Signature`) to
  `AGORA_ENKI_URL/api/integrations/agora/results`, in a thread (the runner never waits), 4 attempts.
  Configure `AGORA_ENKI_URL` and `AGORA_ENKI_SECRET` (same secret as `ENKI_AGORA_SECRET` on the ENKI side).

## Archives and cleanup

*⤓ archive* exports the whole history of a job as a ZIP (`builds.csv` + `logs/<repository>/<build>.log`).
Finished builds older than `AGORA_RETENTION_DAYS` (90) days are deleted automatically, logs included.

## Folders

Jobs can be organized in nested folders (`C/week-1`): create a folder from the list,
or fill in the *Folder* field in the settings of a job. ✎ renames or moves a folder, ✕ deletes it (if it is empty).

## Theme

☀/☾ button at the top right (light / dark, remembered in the browser).

## Accounts

No sign-up: only an admin creates accounts (*users* menu).

| Role | Rights |
|------|--------|
| admin | everything, including accounts |
| corrector | jobs, test files, repositories, runs |
| viewer | read-only (results, logs, test files) |

On first startup, if there is no account, the admin is created with `AGORA_ADMIN_USER` (default `admin`) and `AGORA_PASSWORD`.
These variables are not used afterwards; accounts live in the database.

Lost password: `cd /opt/agora && sudo -u agora .venv/bin/python -m app.users <name>` (creates an admin if the name does not exist).

A corrector can add any repository that the token or the server's SSH key can access, and read its content through the logs.

## Shortcuts

- Build page: `←` / `→` previous/next student, `r` rerun.
- Repository list: `/` to filter.

## Deployment (Ubuntu)

```sh
sudo git clone https://github.com/GiscardMiracle/agora.git /opt/agora && cd /opt/agora
sudo bash deploy/install.sh          # docker, uv, sandbox image, systemd service, .env (generated password)
sudo nano /opt/agora/.env            # AGORA_GITHUB_TOKEN, AGORA_HTTPS=1 if HTTPS
sudo systemctl restart agora
```

Then a reverse proxy: `sudo apt install caddy` and [`deploy/Caddyfile`](deploy/Caddyfile)
in `/etc/caddy/Caddyfile` (automatic HTTPS if you have a domain). Open 80/443 in the
AWS security group.

Update: `cd /opt/agora && sudo -u agora git pull && sudo -u agora ~agora/.local/bin/uv sync && sudo systemctl restart agora`.

Logs: `journalctl -u agora -f`. Backup: the `data/` directory.

## Local development

```sh
uv sync
docker build -t agora-runner:latest runner/
AGORA_PASSWORD=dev uv run uvicorn app.main:app --reload --port 8080
```

## Resources

Designed for a VPS with 2 GB of RAM and 10 GB of disk: 2 parallel builds × 512 MB max, sandbox image ~1.15 GB (gcc + clang),
clones deleted after each build, 20 builds kept per repository, logs capped at 2 MB.

## License

[MIT](LICENSE)
