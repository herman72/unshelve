# 55. Who says that it stopped

> Pull requests: [#155](https://github.com/herman72/unshelve/pull/155), [#158](https://github.com/herman72/unshelve/pull/158) for part 3, [#160](https://github.com/herman72/unshelve/pull/160) for part 4, [#161](https://github.com/herman72/unshelve/pull/161) for part 5, [#165](https://github.com/herman72/unshelve/pull/165) for part 6, and [#171](https://github.com/herman72/unshelve/pull/171) for part 7 · Issue: [#154](https://github.com/herman72/unshelve/issues/154) · Code: [`alive.py`](../../apps/api/src/unshelve/alive.py), [`queue/worker.py`](../../apps/api/src/unshelve/queue/worker.py), [`bot/runner.py`](../../apps/api/src/unshelve/bot/runner.py), the services `worker` and `bot` in [`deploy/compose.yaml`](../../deploy/compose.yaml), [`deploy/Dockerfile.api`](../../deploy/Dockerfile.api), [`watch/hide.py`](../../apps/api/src/unshelve/watch/hide.py), [`watch/limits.py`](../../apps/api/src/unshelve/watch/limits.py), [`watch/observations.py`](../../apps/api/src/unshelve/watch/observations.py), [`watch/format.py`](../../apps/api/src/unshelve/watch/format.py), [`watch/results.py`](../../apps/api/src/unshelve/watch/results.py), [`watch/messages.py`](../../apps/api/src/unshelve/watch/messages.py), [`watch/state.py`](../../apps/api/src/unshelve/watch/state.py), [`watch/decide.py`](../../apps/api/src/unshelve/watch/decide.py), [`watch/rules.py`](../../apps/api/src/unshelve/watch/rules.py) · Tests: [`test_alive.py`](../../apps/api/tests/test_alive.py), [`queue/test_worker_alive.py`](../../apps/api/tests/queue/test_worker_alive.py), [`bot/test_bot_alive.py`](../../apps/api/tests/bot/test_bot_alive.py), [`deploy/test_alive_compose.py`](../../apps/api/tests/deploy/test_alive_compose.py), [`watch/test_hide.py`](../../apps/api/tests/watch/test_hide.py), [`watch/test_pure.py`](../../apps/api/tests/watch/test_pure.py), [`watch/test_format.py`](../../apps/api/tests/watch/test_format.py), [`watch/test_messages.py`](../../apps/api/tests/watch/test_messages.py), [`watch/test_state.py`](../../apps/api/tests/watch/test_state.py), [`watch/test_decide.py`](../../apps/api/tests/watch/test_decide.py), [`watch/test_trace.py`](../../apps/api/tests/watch/test_trace.py), [`watch/test_notices.py`](../../apps/api/tests/watch/test_notices.py), [`watch/test_rules.py`](../../apps/api/tests/watch/test_rules.py), [`watch/test_timelines.py`](../../apps/api/tests/watch/test_timelines.py), [`watch/timeline.py`](../../apps/api/tests/watch/timeline.py)

## In one minute

On 2026-11-23, somebody revoked the key of the model. Each card job got `AuthenticationError` and tried again after 2, 8, 32 and 60 minutes. That is about 1 h 40 min of tries. After the fifth try, the step gave up and saved the item without a card. No message went to anyone. `docker compose ps` showed each service as `Up`.

Two things were missing:

1. A sign from each process that it still works.
2. Somebody who reads the signs and tells a person.

This note covers the first thing. The worker and the bot now write a sign of life into a small file. Docker checks the age of the file every 30 seconds. `docker compose ps` then shows each of the two services as `healthy` or `unhealthy`.

The second thing is a separate watcher that sends a message. It comes in a later pull request, and this note then gets more parts. Until then, this table shows what the first part sees:

| What goes wrong | What `docker compose ps` shows now |
|---|---|
| The loop of the worker hangs | `worker` is `unhealthy`, about 4 minutes after its last sign of life |
| The bot runs, and then it cannot reach Telegram, or Telegram refuses its token | `bot` is `unhealthy`, about 4 minutes after its last sign of life |
| The bot starts while it cannot reach Telegram, or while Telegram refuses its token | `bot` restarts again and again: `Restarting`, or `Up` with `health: starting`, never `unhealthy`. The first request (`getMe`) fails, and the process ends before it marks the file |
| A handler of the bot hangs | `bot` is `unhealthy` |
| The provider of the model refuses its key (the case of 2026-11-23) | nothing: the loop of the worker still turns. Only the watcher can see the failed tries and the items without a card |
| The computer sleeps or is off | nothing: no check runs. Only a check outside the computer can see it |

At each check, the watcher gives each part of the stack one result. A finding says that the part does not work. A clear says that it works. An unknown says that the watcher cannot see it.

The watcher sends a "needs a look" only after two checks with a finding. It closes an alert only after two checks with a clear. A clear needs positive evidence, such as a new mark. Part 5 explains these rules.

## 1. A sign of life is a file with a time

Run each `docker compose` command of this note in the root of the clone. This is the file of a bot without a token, from a test run of the image:

```text
$ docker compose exec bot cat /app/var/alive/bot
started=1795477576
pid=1
$ docker compose exec bot python -m unshelve.alive check bot --max-age 180
bot: a sign of life 12.6 s ago (limit 180 s)
```

The lines of the file say when the process started (in seconds since 1970) and which process it is. The sign of life is not in the lines. It is the time of the last change of the file, the *mtime*. A process that works changes this time again and again. A process that hangs does not.

**A comparison from daily life:** a night guard signs a sheet each hour. The supervisor does not have to find the guard. An empty line on the sheet is the signal.

**Why the word is not "heartbeat".** In this project, a heartbeat is the message that keeps the lease of a job ([note 4](04-job-queue.md), [note 5](05-worker-loop.md)). One word has one meaning. So the new file is a *liveness file*, and a new time on it is a *sign of life*.

### Who marks the file, and when

| Process | It marks the file | The longest normal gap |
|---|---|---|
| `worker` | at each round of its loop. While a job runs, after each heartbeat of the lease (every 20 s, in the function `keep_alive`) | about 30 s |
| `bot` with a token | after each answer of `getUpdates` | about 20 s |
| `bot` without a token | on a timer, every 30 s, and once at the start | 30 s |

The function `alive.mark` changes the time of the file at most once in 10 seconds. An idle worker turns its loop each second, but it does not write to the disk each second. Usually, `alive.mark` only changes the time of the file (`os.utime`). The process writes the whole file only at three times: when it marks the file for the first time, when a fact gets a new value, and at a clean stop.

### Why only an answer of getUpdates counts for the bot

The bot asks Telegram for updates with `getUpdates` ([note 10](10-bot-capture.md)). On a quiet chat, Telegram answers after 10 seconds with no update. The polling loop of aiogram catches each error and asks again, for ever. So a bot that cannot reach Telegram still runs. It only writes "Failed to fetch updates" in its log.

A *request middleware* is a function that each request of the bot to Telegram passes through. The middleware `MarkAlive` marks the file only after `getUpdates` returned without an error:

```mermaid
sequenceDiagram
    participant L as The polling loop of aiogram
    participant M as MarkAlive
    participant T as Telegram
    participant F as /app/var/alive/bot
    L->>M: getUpdates
    M->>T: getUpdates
    T-->>M: an answer (after 10 s at most)
    M->>F: mark
    M-->>L: the updates
    L->>M: getUpdates
    M->>T: getUpdates
    T-->>M: 401 Unauthorized
    M-->>L: TelegramUnauthorizedError (F keeps its old time)
```

A message that the bot sends is no sign that the bot receives. So `sendMessage` does not mark the file either. A test has each of these cases.

### Facts, and a clean stop

The bot also writes one *fact* into its file: `chats_ready=1/2` means that the bot can read the posts of 1 of its 2 capture chats. The watcher can then tell a person about a channel that the bot cannot read.

A clean stop adds one line. In the test run, `docker stop` sent SIGTERM to the bot, and the file then held:

```text
started=1795477576
pid=1
stopped=1795477776
```

A crash or a `kill -9` writes no such line. So the watcher can count the starts that have no clean stop before them.

The check of Docker also reads this line. The stop gave the file a new time, but the process that wrote it has ended. So the check fails on a file with `stopped`, whatever its time. When the next process marks the file for the first time, it writes the whole file again, without `stopped`.

This rule matters after an update. The volume `alive` keeps the files of the old processes. Without the rule, a new container is `healthy` at its first check, 2 seconds after its start, before its own process marks the file. In a test run with the image, a new container ran a process that never marks the file. The container stayed in `health: starting`, and the check said `worker: stopped at 1795479792, no sign of life of a new process yet`. Then a process in the container marked the file, and the next check, 2 seconds later, made the container `healthy`.

### A reader never sees half a file

The process writes the whole file into a temporary file first. Then `fsync` puts the bytes on the disk, and a rename gives the file its name. A rename is one step, so a reader sees the old file or the new file, never a part. The backup does the same with its folders ([note 50](50-backup-and-restore.md)).

### The check must load little

Docker starts a new Python for each check: every 30 seconds, in two containers. So `unshelve.alive` uses only the standard library. A test starts the check in a separate Python and lists the modules that it loads. SQLAlchemy, aiogram and pydantic are not on the list.

The first measurements in the image gave 180 to 510 ms for one check. They had two causes:

| Cause | The fix |
|---|---|
| The package `unshelve` read its version from the installed metadata at each import. This read takes longer than the whole check | The package now reads the version only when a module asks for it |
| The base image has no *bytecode* of the standard library, and `PYTHONDONTWRITEBYTECODE` stops Python from writing it. So each start compiled each module again | The image compiles the bytecode once, when it is built. The image grows by about 19 MB |

After the two fixes, one check takes 37 to 65 ms in the image.

## 2. A healthcheck shows a problem, but it does not repair it

A test container of the bot, with the healthcheck of `compose.yaml`, got `SIGSTOP` 8 seconds after its last sign of life. `SIGSTOP` freezes a process: it does not run, but it does not end. These are the checks that Docker recorded:

| Time | The age of the sign of life | The check | The state |
|---|---|---|---|
| 23:41:50 | 0 s | the last sign of life | `healthy` |
| 23:41:58 | 8 s | `SIGSTOP` | `healthy` |
| 23:44:25 | 155.8 s | passes | `healthy` |
| 23:44:55 | 186.7 s | fails (1) | `healthy` |
| 23:45:27 | 217.2 s | fails (2) | `healthy` |
| 23:45:57 | 247.5 s | fails (3) | `unhealthy` |
| 23:46:37 | 287 s | 40 s later: no restart, `RestartCount` is 0 | `unhealthy` |

The rule behind the table:

- A check fails when the sign of life is older than 180 seconds (`--max-age 180`).
- Docker runs a check every 30 seconds (`interval`).
- After 3 failed checks in a row (`retries`), the service is `unhealthy`.

So a service becomes `unhealthy` 240 to 270 seconds after its last sign of life: the first failed check comes 0 to 30 seconds after the limit, and two more follow.

**Docker does not restart an unhealthy container.** The policy `restart: unless-stopped` acts only when the process ends. A frozen or hung process does not end. Docker only records the state. `docker compose ps` shows it, and `docker compose up -d --wait` ends with an error while a service is unhealthy.

**Why the stack does not restart it either.** A tool that restarts unhealthy containers needs the socket of Docker, `/var/run/docker.sock`. Access to this socket gives root on the computer. A test checks that no service of `compose.yaml` or `compose.prod.yaml` mounts it. A hung process needs a person, and the watcher will tell the person.

**The first minute after a start.** The healthcheck has a *start period* of 60 seconds. A failed check in that minute does not count, and Docker checks every 2 seconds. CI starts the stack with `docker compose up -d --build --wait` and no bot token. A bot without a token marks its file at once, so it is healthy after a few seconds. In the test run, the checks at 2 s and 4 s found no file yet, and the check at 7 s passed. On an update, the file of the old process says `stopped` (part 1). So `--wait` also waits until each new process marks its file.

**A wrong command must fail with exit code 1.** Docker reads the exit code of the check: 0 is healthy, 1 is unhealthy, and Docker reserves the code 2. `argparse` exits with 2 for a wrong command. So the check exits with 1 for each failure, also for a wrong command. A test has this case.

**A comparison from daily life:** a smoke detector. It makes a noise, but it does not put out the fire. A person must act.

The later parts of this note come with the watcher, one part with each work package. Parts 3 to 7 explain its core: the code that decides which message a person gets (m6-7c1 to m6-7c5). Part 8 explains the watcher service (m6-7d), and part 9 the ping from outside the computer (m6-7e). Part 10 explains the check on the host (m6-7f), and part 11 the verdict of the backup (m6-7g).

## 3. No secret leaves the watcher

The watcher will put texts from the database into its messages, for example the last error of a job. Such a text can hold a secret. This made-up error has 98 characters, and it starts with `embed: voyage 401: a person must fix it: `. An earlier cut ended it in the first 9 characters of a key. The table shows the end of the text after each step of the function `hide_secrets`:

| The text | After 1. values | After 2. cut ends | After 3. patterns |
|---|---|---|---|
| `…key=MADEUPKEY0123456 claude=sk-ant-MADEUP01 key=MADEUPKEY` | `…key=<secret> claude=sk-ant-MADEUP01 key=MADEUPKEY` | `…key=<secret> claude=sk-ant-MADEUP01 key=<secret>` | `…key=<secret> claude=<anthropic key> key=<secret>` |

The watcher holds the key `MADEUPKEY0123456`. The key `sk-ant-MADEUP01` has the shape of a key of Anthropic, and the watcher does not hold it. Both keys are made up. The clean step and the cut change nothing here, because the text is one line of fewer than 200 characters. So the last column is the end of the result.

The steps of `hide_secrets`, in this order:

1. **Values.** The watcher knows the value of each secret that it holds. Each place of a value becomes `<secret>`.
2. **Cut ends.** An earlier cut can leave the first part of a secret at the end of a text. If a text ends with the first 8 or more characters of a value, these characters become `<secret>`. The same rule applies to the last characters of a value at the start of a text. White space at an end does not count, because a line break can come after a cut.
3. **Patterns.** A *pattern* (a regular expression) finds each text with a given shape. The patterns find keys that the watcher does not hold, for example a key that starts with `sk-ant-`.
4. **Clean.** A *control character* or a *format character* is a character that a person cannot see. Examples are the character with the code 0 and a zero-width space. In an error text, each run of white space, such as a tab or a line break, becomes one space. The clean step removes each other such character. In a message, each `\n` stays. The clean step removes each other such character, also `\r`. The removal of a character can join two parts of a secret, so steps 1 to 3 run again on the clean text.
5. **Cut.** If an error text has more than 200 characters, it keeps its first 199 characters and gets "…" at the end. Step 5 does not cut a message.

The end rule of step 2 changes the result only when step 5 keeps the end of the text. This is so for a message, and for an error text that has 200 characters or fewer before step 5, as in the example. The worker cuts an error at 2,000 characters, and an event keeps 300 characters.

For example, put 1,902 letters before the made-up error. Then the result has 200 characters, ends in "…", and holds no `key=`. With 1,902 spaces, the clean step makes one space of them. Then the result has 90 characters, and step 2 hides the first 9 characters of the key at the end.

The start rule of step 2 matters for each text, because the cut keeps the start. For example, a text of 2,000 characters starts with `EY0123456`, the last 9 characters of the key. The result starts with `<secret>`. Without step 2, it starts with `EY0123456`.

The values come from the function `secrets_of`. It reads each setting of the type `SecretStr`. So `secrets_of` also finds a new secret setting, with no change in `hide.py`. Pydantic shows such a value as `**********` when a program prints the settings. The function also adds `ANTHROPIC_API_KEY`, which is not a setting, and the password of the database. It also adds the token in `UNSHELVE_PUBLISH_GIT_URL`, if the address holds one.

An address can write "@" as "%40". So the password is a value in three forms: as it is in the address, decoded and encoded. A query decodes "+" as a space, so that decoded form is a value too. One address can also give up to three different passwords. This table shows the result of each program for the made-up password `Q7#hk2@Lm9vX4pZr8TnW` in the address `postgresql+psycopg://unshelve:Q7#hk2@Lm9vX4pZr8TnW@db:5432/unshelve`:

| Who | The password | The rest of the address |
|---|---|---|
| SQLAlchemy, which connects | `Q7#hk2`: it ends at the first "@" | SQLAlchemy puts it into the host: `Lm9vX4pZr8TnW@db` |
| The function `urlsplit` of Python | none | `urlsplit` ends the address at the "#". It reads `unshelve:Q7` as the host and the port |
| `deploy/compose.yaml`, which writes the address | `Q7#hk2@Lm9vX4pZr8TnW`: it puts the password in as it is | |

Each of these passwords is a value if it has 12 or more characters. Here `Q7#hk2` has only 6 characters, so it is not a value. SQLAlchemy puts the *rest*, the part of the password after its first raw "@", into the host. An error of the connection can quote the host. So the rest is a value too, here `Lm9vX4pZr8TnW`. SQLAlchemy can also read a part of the rest as the port or as the database. It can also read a part as an IPv6 host, or as a key or a value of the query.

So each part of the rest from one *place* to a later place is a value too, if it has 12 or more characters. A place is the start or the end of the rest, or one of the characters "@", ":", "/", "?", "#", "=", "&", "[" and "]". A part can hold up to 8 places. The whole rest is always a value. With this limit, the number of values grows in proportion to the length of the password, not to its square. For example, with the password `Abc@[ijkl:mnop:qrst]`, SQLAlchemy reads the host `ijkl:mnop:qrst`, from "[" to "]". Each part between two ":" has only 4 characters, but the host has 14. The query of the address can also hold the password, as in `?password=...`, so that password is a value too.

The type `Secrets` holds the values. Like a `SecretStr`, it shows no value when a program prints it. For two values, `print(secrets)` shows `Secrets(2 hidden)`.

**Why the cut comes last.** In this example, a key comes after 195 or 185 characters of a long error. The result must have at most 200 characters:

| The order | The end of the result, key after 195 characters | The end of the result, key after 185 characters |
|---|---|---|
| Hide, then cut (ours) | `xxxxxxx<sec…` | `xxxxx<secret> and t…` |
| Cut, then hide | `xxxxxxxMADE…` | `xxxxxMADEUPKEY01234…` |

If the cut comes first, the text ends with "…", and not with the part of the key. So step 2 does not find the part, whatever its length. In the first case, 4 characters of the key stay, and in the second case 14. If the cut comes last, the key is already `<secret>` when the cut starts.

**Why a lookbehind, and not `\b`.** The bot sends each request to an address that holds its token. This is the address with the made-up token of the tests:

| The pattern of a bot token | The result for `https://api.telegram.org/bot123456789:MADE-UP-token_for_the_tests-only/getMe` |
|---|---|
| `(?<![0-9])[0-9]{5,12}:[A-Za-z0-9_-]{30,}` (ours) | `https://api.telegram.org/bot<bot token>/getMe` |
| `\b[0-9]{5,12}:[A-Za-z0-9_-]{30,}` | no change: the token stays |

`\b` is a *word boundary*: a place between a word character and a character that is not a word character. A letter, a digit and "_" are word characters. The "t" of "bot" and the "1" are both word characters, so `\b` does not match between them. A *lookbehind* checks the character before a place, and it does not take the character into the match. `(?<![0-9])` only says that no digit comes before the token.

**Why the default password stays.** The default password of the database is `unshelve`. Many fix texts name the command `unshelve`, for example `docker compose exec worker unshelve llm check`. A value of fewer than 12 characters is not a secret, so `secrets_of` gives no value for this password. The fix text stays as it is. A password of 13 characters, such as `Abcdefgh12345`, becomes `<secret>`.

**What stays a risk.** These secrets, or parts of them, can stay in a text:

- A key that the watcher does not hold, and that has no pattern. The secret key of S3 has no pattern. So the watcher hides it only when the watcher gets its value.
- A part of the password after a raw "@" that has fewer than 12 characters. For example, with the password `Abcdefgh12345@xyz`, the host `xyz@db` stays in an error.
- A token in the user part of the address of the git target, when the address also holds a password. For example, the user part can be the token `ghp_MADEUPtoken0123456789`, and the password can be `x-oauth-basic`. Then only `x-oauth-basic` is a value. If a cut ends a text in `ghp_MADEUPtoken0`, these 16 characters stay. If the text holds the whole address, the pattern of the user part hides the token.
- The last part of a key that an invisible character splits, when the first part has the shape of a pattern. The first run of the steps puts a *label*, such as `<anthropic key>`, in place of the first part. Then the second run cannot find the whole value or the whole shape. In a test run, 19 characters of a held key of 43 characters stayed.
- A key that a different invisible character splits. The clean step keeps U+034F and the variation selectors U+FE00 to U+FE0F. A person cannot see them, but they are not control characters or format characters.
- A value that a library cuts in its middle. For example, pydantic shows a made-up key of 98 characters as `sk-ant-api03-MADEUP0made...MADEUP0made0up0TAIL0end`. The pattern of Anthropic hides the first part. The last 23 characters stay, because step 2 looks only at the two ends of the text.

**What the watcher hides by mistake.** A pattern or step 2 can also hide a text that is not a secret. The watcher hides too much rather than too little. These results come from test runs:

| The text | The result | The cause |
|---|---|---|
| `branch task-ant-colony-optimisation-notes was deleted` | `branch ta<anthropic key> was deleted` | The pattern of Anthropic has no lookbehind |
| `config eu_pa-region-config-for-the-staging-cluster is missing` | `config eu_<voyage key> is missing` | A word after "_" or "/" can have the shape of a key of Voyage |
| `item 1795504440:the-very-long-slug-of-an-article-title failed` | `item <bot token> failed` | The text has the shape of a bot token |
| `Authentication scheme bearer is required for this endpoint` | `Authentication scheme Bearer <secret> required for this endpoint` | The pattern hides the word after each "bearer" |
| `fetch: 404 for https://example.com?email=reader@example.org` | `fetch: 404 for https://<secret>@example.org` | The pattern of the user part reads an "@" in the query |
| `Forbidden: bot was blocked by the user, bot 7412589630` | `Forbidden: bot was blocked by the user, bot <secret>` | Step 2: the id of the bot is the first part of the held token |
| `cannot reach the database` | `cannot reach the <secret>` | Step 2: with the password `Pa55@database-unshelve`, the part `database-unshelve` is a value |
| `database "unshelve_production" does not exist` | `database "<secret>" does not exist` | The address `postgresql+psycopg://unshelve:Abcdefgh12345@db:5432/unshelve_production?application_name=watch@host` has an "@" in its query. The raw password ends at that "@", so the name of the database and the key `application_name` are values |

The quickstart asks for letters and digits only in the password, so the case of `Pa55@database-unshelve` does not occur with such a password. The last case occurs also with such a password, here `Abcdefgh12345`. But `deploy/compose.yaml` writes the address with no query, so the last case does not occur with it. The work package m6-7e adds the address of the ping as a secret (part 9). Then step 2 can hide `https://` at the end of a text, so m6-7e must look at this case.

**A comparison from daily life:** an office blacks out each name in a letter before the letter leaves the office. A name that the edge of the page cut in half gets a black bar too. The office cuts the letter to one page only after the black bars are on it.

## 4. The watcher remembers in one file

The watcher must remember some facts from one check to the next, also after a restart. Examples are the open alerts, their counters and the messages that wait. It keeps these facts in one JSON file, the *state file*. In this test run, the check at 09:13:00 saved the state `T1` of the tests ([`test_state.py`](../../apps/api/tests/watch/test_state.py)). The alert of the key was closing, and no message waited. Then the check at 09:14:00 started to save its new state. In the new state, the alert is closed, and the "fine again" message of `T1` waits. A power cut stopped the process before the rename:

| Step | The files in the folder | What `load` gives |
|---|---|---|
| 1. The check at 09:13:00 saves its state | `state.json`: 980 bytes, `-rw-------` | the alert is `closing`, and no message waits |
| 2. The check at 09:14:00 writes its state into a temporary file, then calls `fsync` | `state.json`: 980 bytes. `.state.json.x6dwfzq8.tmp`: 1281 bytes | the alert is `closing`, and no message waits |
| 3. The power cut stops the process before the rename | the same two files | the alert is `closing`, and no message waits |

The run simulated the power cut: it replaced `os.replace` with a function that ends the process at once. The temporary file holds the whole state of 09:14:00, but `load` reads only `state.json`. So after the power cut, `load` gives the state of 09:13:00, and this state is whole. The watcher loses the work of one check, not its memory.

The same run also wrote the new state into `state.json` itself, and stopped after 640 of the 1281 bytes:

| Step | The files in the folder | What `load` gives |
|---|---|---|
| The new state goes into `state.json` itself, and the power cut comes after 640 bytes | `state.json`: 640 bytes | an empty state, and the warning `watch.state_broken` with `error=ValidationError`. The file becomes `state.json.broken` |

Half a file is not JSON. So without the temporary file, one power cut can make the watcher forget each open alert.

**A comparison from daily life:** a person writes a new shopping list on a new sheet of paper. The person throws away the old sheet only when the new list is complete. If the phone rings during the write, the old list is still whole.

**The rule: write, fsync, then rename.** An *atomic write* is a write that a reader sees completely or not at all. The function `save` does an atomic write in these steps:

1. It makes a temporary file in the folder of the state file. The name of the temporary file starts with ".".
2. It writes the JSON text into the temporary file. Then it calls `fsync`. *fsync* tells the operating system to put the bytes on the disk, not only in its memory.
3. It sets the mode of the temporary file to 0600.
4. It calls `os.replace`. This function gives the temporary file the name `state.json`, and it replaces the old file in the same step. In one folder, a rename is one step, so a reader finds the old file or the new file, never a part.
5. If a step fails, `save` removes the temporary file, writes the warning `watch.state_not_saved`, and returns False. It never raises an `OSError`. The loop of the watcher (part 8) keeps the state in its memory and tries again at the next check.

`alive.py` does steps 1 to 4 in part 1, with the mode 0644, and it also sets the time of the file.

A text that UTF-8 cannot hold also gives False, and no file changes. An example is a *lone surrogate*, a code that is half of a pair in UTF-16. The JSON text `"\ud800"` gives one, so the error text of a service can hold one. In a test run, `save` gave False and the warning `watch.state_not_saved` with `error=PydanticSerializationError`. The next try fails too, while the text stays in the state.

```mermaid
flowchart LR
    W["1. write the temporary file"] --> F["2. fsync"] --> M["3. mode 0600"] --> R["4. os.replace"]
    F -. "a power cut" .-> Old["load gives the old state"]
    R -. "a power cut" .-> Both["load gives the old state or the new state"]
```

The temporary file must be in the same folder. Between two file systems, a rename is not one step, and `os.replace` fails. A test checks the folder and the name of the temporary file at the rename.

A power cut has two more effects:

- The temporary file stays in the folder. `load` does not read it, because it has another name.
- `save` does not call `fsync` on the folder. After a power cut just after the rename, `state.json` can hold the old state or the new state. Each of them is whole.

**`save` checks its text before the write.** It reads its own text back with `loads`. If it does not get the same state, `save` gives False, and no file changes. A model checks each value when the code makes it, but `model_copy(update=...)` checks no value. So a bug can put NaN into a time, and JSON writes `null` for NaN. In a test run, the file held a state with `next_id` 5. Then `save` got a state with `next_id` 6 and NaN for `last_check_at`:

| | `save` gives | Then `load` gives |
|---|---|---|
| Without the check | True. The file holds `"last_check_at":null` | `next_id` 6, and `None` for the time |
| With the check | False, and the warning `watch.state_not_saved` with `error=BrokenStateError` | the old state with `next_id` 5 |

**A file that `load` cannot use.** The function `load` never raises:

- If the file is missing, `load` gives an empty state and the info line `watch.state_new`. This is the first start of the watcher.
- If `load` cannot use the file, it gives an empty state and one warning `watch.state_broken`. It also renames the file to `state.json.broken`, so a person can look at it later. Examples are half a file, an empty file, a field that the state does not have, and the version 2. Other examples are bytes that are not UTF-8, and a file that the watcher has no right to read.

The models of the state are *strict*: a value of a wrong type makes the file broken. For example, `{"next_id": "2"}` and `{"next_id": 2.0}` are broken, because `next_id` is a whole number. A time must be a finite number. JSON has no value for infinity, but the parser reads the word `Infinity`. The model refuses it, so `{"last_check_at": Infinity}` is broken too.

A time must also be at least 0 and less than `LAST_TIME` (31 Dec 9999 00:00 UTC). With this bound, `local_time` can write each time in each zone. A time in milliseconds, such as `{"last_check_at": 1795504440000.0}`, is in the year 58867. Such a time also makes the file broken.

The warning names the class of the error, for example `ValidationError`, and not the text of the error. The text of an error of pydantic quotes the file, and the file holds error texts. A property test gives `load` 500 files of random bytes, and no file makes `load` raise.

**A copy is never replaced.** If `state.json.broken` is already there, `load` keeps it and does not rename the file. The next save then replaces the file. This rule keeps a good state after an error of the process, not of the file. In this test run, the state file was good (`next_id` 5), and `load` got the error "Too many open files" two times:

| Step | The files in the folder | The warning |
|---|---|---|
| 1. `load` gets the error | `state.json.broken` | `watch.state_broken`, `error=OSError`, `copy=var/watch/state.json.broken` |
| 2. The loop saves an empty state | `state.json`, `state.json.broken` | none |
| 3. `load` gets the error again | `state.json`, `state.json.broken` | `watch.state_broken`, `error=OSError`, `copy=None` |

After step 3, the copy still holds the good state with `next_id` 5. Without the rule, step 3 puts the empty state of step 2 into the copy, and the watcher loses the good state.

**Why the mode is 0600.** The *file mode* says who can read and write a file. The mode `-rw-------` (0600) lets only the owner of the file read and write it. The state file holds times and error texts. Part 3 hid the secrets in the error texts. The times show when the owner fixed a key, and when the computer slept. So the state file does not get the mode 0644, which lets each user of the computer read it.

A new file gets the mode that the program asks for, less the rights in the *umask*. The umask is a setting of each process that removes rights from a new file. This table shows the modes of new files in a test run:

| umask | `Path.write_text` | `tempfile.mkstemp` | `save` |
|---|---|---|---|
| 022 (the usual value) | `-rw-r--r--` | `-rw-------` | `-rw-------` |
| 000 | `-rw-rw-rw-` | `-rw-------` | `-rw-------` |
| 777 | `----------` | `----------` | `-rw-------` |

`save` sets the mode 0600 after the write. So the mode of the state file does not depend on the umask.

If the folder of the state file is missing, `save` makes it with the mode 0700 (`drwx------`). The umask can also remove rights of the owner, so `save` then sets the mode 0700 again. So the umask does not change the mode of this folder either. Then only the owner can see the names in the folder or put a file into it. The mode 0700 applies only to the last folder.

A new parent gets the mode that `mkdir -p` gives: 0777 less the umask, plus the rights of the owner to write and to search. The *right to search* a folder lets a process reach the names in the folder. Without the right to write or to search, no file or folder can go into the folder. This table shows the modes of new folders in a test run:

| umask | `var` (a new parent) | `var/watch` |
|---|---|---|
| 022 (the usual value) | `drwxr-xr-x` | `drwx------` |
| 000 | `drwxrwxrwx` | `drwx------` |
| 177 | `drwx------` | `drwx------` |
| 777 | `d-wx------` | `drwx------` |

In a test run without the two rights, the umask 177 gave `var` the mode `drw-------`, and each save gave False.

## 5. Two checks, one message, and fine again

In this example, the Mac sleeps from 23:00 to 07:00. The bot was fine before the sleep. The worker was silent, so its alert was open. At each check, a *rule* gives each part one *result*: a finding, a clear or an unknown. The rules come in part 7, so in this part the results are inputs. The last column comes from a real run of [`decide.py`](../../apps/api/src/unshelve/watch/decide.py) with these inputs:

| Clock | The mark of the bot | `bot.silent` (an input) | `worker.silent` (an input) | What the watcher does |
|---|---|---|---|---|
| Mon 22:59:00 | 22:58:50 | clear | finding | a normal check. The alert of `worker.silent` is open. Its "needs a look" went out at 22:58:00 |
| Tue 07:00:20 | 22:58:50 | unknown | unknown | the gap from the end of the last loop is 28,880 s (8 h 1 min 20 s). So this is a **wake check**. It ignores the results, it sends nothing, and it sets `awake_since` to 07:00:20 |
| 07:01:20 | 22:58:50 | unknown | unknown | a normal check. The mark is 8 h old by the clock, but the computer woke only 60 s ago. Nothing changes |
| 07:01:45 | a new mark | | | |
| 07:02:20 | 35 s old | clear | unknown | nothing changes, and nothing is sent |
| 07:03:20 | new | clear | unknown | nothing changes |
| 07:04:20 | new | clear | finding | the alert of `worker.silent` stays open. It never got a false "fine again" |

The bot had no alert, so its clear changes nothing. The worker had an open alert. The unknowns after the wake do not close it. The finding at 07:04:20 keeps it open.

A rule makes the result from the facts of the check, for example from the age of the mark of the bot. A result is one of three kinds:

- A *finding* says that the part does not work.
- A *clear* says that the part works. A rule gives a clear only on *positive evidence*. Positive evidence is a fact that shows that the part works again, such as a new mark. The end of a symptom is not such a fact.
- An *unknown* says that the rule cannot see the part, for example while the database is down.

From the results, `decide.py` decides which message a person gets.

**Debounce.** An alert opens after two findings in a row (`OPEN_AFTER = 2`). It closes after two clears in a row (`CLOSE_AFTER = 2`). An unknown between them changes nothing: it does not break the row. So one bad check cannot send a message.

An alert that opens and closes again and again is *flapping*. *Debounce* is the rule of two checks in a row. It stops most flapping. The cost is time: with a check every 60 s, a message comes about 60 s later.

An alert has four *phases*. This diagram shows each step between them:

```mermaid
stateDiagram-v2
    [*] --> pending: finding
    pending --> [*]: clear
    pending --> open: 2nd finding / "needs a look" waits
    open --> closing: clear
    closing --> open: finding
    closing --> closed: 2nd clear, "needs a look" delivered / "fine again" waits
    closing --> [*]: 2nd clear, not delivered / drop "needs a look"
    closed --> open: 2 findings before "fine again" is delivered
    closed --> [*]: "fine again" delivered
```

A finding on an open alert gives the alert the newest texts. If its "needs a look" still waits, the message gets the newest texts too. In a test, the alert of the worker opened at 09:05. The first send of its "needs a look" failed. At 09:06, the finding said "for 6 min". The message that waits got this text in place of "for 5 min".

**A wake check.** A *wake check* is the first check that runs after a start, a check after a sleep of the computer, or a check after the clock went back. The rows of findings and clears from before a sleep are old. So a wake check resets them:

- A pending alert is deleted.
- A closing alert is open again, with no clear.
- A closed alert counts its findings from 0 again.

A wake check ignores the results. It sends nothing, also no message that waits. So a finding at a wake check does not count. In a test run, findings at 07:00:20 (a wake check), 07:01:20 and 07:02:20 gave a "needs a look" at 07:02:20, at the third check.

**Grace.** After a wake, the rules of part 7 count the age of a mark from the wake, not from the mark. This is the *grace*. At each wake check, `prepare` sets `memory.awake_since` to the time of the check. The rules read this time.

Grace can make a finding later. It can never make a clear: a clear needs a new mark by the real clock. So in the example, the bot is unknown at 07:01:20, and clear only at 07:02:20.

**The gap from the end of a loop.** The function `is_wake` measures the gap from the end of the last loop body (`last_done_at`). It does not measure the gap from the start of the last check. A loop body can take long: one send waits up to 60 s for Telegram.

In a test run, each loop body took 130 s. The next check came 60 s after the end of the body. The gap from the end was 60 s, so no check was a wake check. The alert opened at the second finding. From the start of the last check, the gap was 190 s. With a gap of more than 180 s, each check would be a wake check, so no alert could open.

`is_wake` gives True in four cases:

1. `last_done_at` or `last_check_at` is None. No check ran since the start: the function `restarted` sets both to None after a load.
2. The gap from the end of the last loop body is more than 180 s (`WAKE_AFTER`).
3. More than 180 s passed from the last check to the end of the last loop body. Usually the computer slept during the body. Loop bodies with no check can also make this time longer than 180 s, for example a full loop body and then a body with no check. Such a wake check is false, and an alert comes about 3 min later.
4. The clock went back: `now` is before the last check, or before the end of the last loop body. Or the end of the last loop body is before the last check. A loop body ends after its own check, so this order shows a clock that went back before a loop body with no check.

Why does `restarted` set two times to None, not only `last_done_at`? The loop of part 8 gives each loop body a time limit of 60 s. If a body passes the limit before its check, no check runs. But the loop still calls `finish`, and `finish` sets `last_done_at` again. `last_check_at` stays None until a check runs, so the next check is still a wake check. A review found this case: with only `last_done_at`, a closing alert closed with one clear from before the restart and one clear after it.

**The clock.** The watcher uses `time.time()`, the clock of the file times, as part 1 does. The loop of asyncio uses a *monotonic clock*, a clock that never goes back. On Linux, the monotonic clock does not count the time of a suspend. So a sleep can stay unseen in the Linux computer that Docker Desktop runs on the Mac. `decide.py` reads no clock at all: each function gets the time as the argument `now`.

**The outbox.** Each message waits in the *outbox* until a send works. The outbox is a list in the state file of part 4. A comparison from daily life: a tray of letters on a desk. A letter stays in the tray until the post takes it.

1. `advance` puts each new message into the outbox. `Outcome.send` lists the outbox in the order of the ids.
2. The loop tries to send each message. `record` writes down each try.
3. If a send fails (FAILED), `record` adds 1 to `tries`. The message waits. The loop stops, so the messages after it wait for the next check.
4. If a send works (SENT or LOGGED), `record` removes the message from the outbox.

Telegram can be down for a long time, so a message can wait for a long time.

The loop of the watcher (part 8) saves the state before the sends and after them. The process can stop after a send and before the second save. Then the file still holds the message. After a start, the first check is a wake check, which sends nothing. The first normal check sends the message again. So the delivery is *at least once*: a person can get a message two times.

**Told and logged.** "Delivered" means sent to Telegram (SENT) or written to the log (LOGGED). "Told" means that a person got the message. In log mode, the watcher writes each message to its log, so nobody is told. After a delivered "needs a look", `delivered_at` is set. After SENT, `told` is True too.

A "fine again" goes out only after a delivered "needs a look". In log mode, it goes to the log too.

In a test run, the first send of a "needs a look" failed at 09:05. A clear came at 09:21. The second send failed at 09:21 too. A second clear came at 09:22. The watcher deleted the alert and its "needs a look". No "fine again" went out.

**A new audience.** The *audience* says who gets the messages: `telegram:<bot id>:<owner id>` or `log`. If the audience changes, `prepare` forgets the alerts, the notices, the outbox and the time of the last reminder. So a new bot never sends a "fine again" for an alert that it did not tell. A new owner of the same bot is a new audience too.

In a test run, the alert of `worker.silent` was open and told through the bot 111111111. Then the watcher started again with the bot 222222222. The first check after the start was a wake check. The worker was still silent, so the new bot got a new "needs a look" at the second normal check. Its id was 7, the next id of the state: an id is never used again.

## 6. Once a day, once an hour, once in 24 h

In this example, the daily budget of the model is used on Sun 25 Oct 2026. On this date, summer time ends in Helsinki: at 04:00 EEST (summer time, UTC+3), the clock goes back to 03:00 EET (winter time, UTC+2). So this date has 25 h.

The budget of $1.00 is used at 00:28:40. A higher budget of $2.00 is in force at 00:40, and it is used too at 23:28:30. A check runs every 60 s from 00:20. The table comes from a real run of `check` in [`decide.py`](../../apps/api/src/unshelve/watch/decide.py). The tests `test_t3_the_dst_day_*` in `test_timelines.py` run the same day.

In the table, `seen` counts the findings in a row. `last_day` is the local date of the last delivered notice.

| Clock | The budget | Jobs that wait | `seen` | `last_day` | What goes out |
|---|---|---|---|---|---|
| Sun 00:28 EEST | $0.5000 of $1.00 | 0 | 0 | none | nothing |
| 00:29 EEST | $1.0003 of $1.00 | 4 | 1 | none | nothing: this is the first finding |
| 00:30 EEST | $1.0003 of $1.00 | 4 | 2 | 2026-10-25 | "Unshelve needs a look: the daily budget of $1.00 is used ($1.0003 today)." |
| 00:40 EEST | $1.0003 of $2.00 | 4 | 0 | 2026-10-25 | nothing: a clear |
| 23:29 EET | $2.0011 of $2.00 | 1 | 1 | 2026-10-25 | nothing |
| 23:30 EET | $2.0011 of $2.00 | 1 | 2 | 2026-10-25 | nothing: this date already has a notice |
| 23:59 EET | $2.0011 of $2.00 | 1 | 31 | 2026-10-25 | nothing |
| Mon 00:00 EET | $2.0011 of $2.00 | 1 | 32 | 2026-10-26 | "Unshelve needs a look: the daily budget of $2.00 is used ($2.0011 today)." |

From 00:30 EEST to 23:30 EET is exactly 86,400 s, but both times have the same local date. A gate of 24 h opens again at 23:30, so this date gets two notices. The gate of the budget counts local dates, not hours. So the second notice goes out at Mon 00:00, on the next date. The ledger (the record of each call of the model and its cost) also starts a new day at 00:00 local time.

**A notice.** A *notice* is a message about a fact that a person wants to know, but not again and again. A notice uses the form "needs a look". It opens no alert, so it never gets a "fine again". The watcher has two notices:

- `budget.used`: the daily budget of the model is used, and a job waits for the next day.
- `dead.new`: more jobs failed for good since the last notice.

A notice also needs two findings in a row (`OPEN_AFTER`). Then a *gate* decides if a new message waits. The gate counts deliveries, not findings:

| Notice | The gate is open | The time in the state |
|---|---|---|
| `budget.used` | when the local date of `now` is not the date of the last delivery, in the zone of the budget (`UNSHELVE_TIMEZONE`) | `last_day`, such as `2026-10-25` |
| `dead.new` | 3600 s (`DEAD_EVERY`) after the last delivery | `last_at` |

While a notice waits for a send, each normal check with a finding gives it the newest text. This is also true for the first finding after a wake check, because that check sends the notice. So one notice never waits two times. A clear drops a budget notice that waits, because the budget is free again. A clear keeps a notice of dead jobs, because the jobs stay dead.

**No dead job is lost.** In a test run, five jobs of `publish_feed` failed for good from 10:00:05 to 10:30:50. Before them, the totals of the dead jobs were 1 `enrich_item` and 2 `publish_feed`. The *baseline* is the set of totals that the last delivered notice covered. The first check that reads the database sets it to the totals of that time. A restart keeps it.

| Clock | Dead jobs of `publish_feed` | The baseline | What goes out |
|---|---|---|---|
| 09:58 | 2 | 2: the first check sets it | nothing |
| 10:02 | 5 | 5 after the delivery | "Unshelve needs a look: 3 jobs failed for good (publish_feed: 3)." |
| 10:32 | 7 | 5 | nothing: the gate is closed until 11:02 |
| 11:02 | 7 | 7 after the delivery | "Unshelve needs a look: 2 jobs failed for good (publish_feed: 2)." |

The baseline moves only at the delivery of a notice. It moves to the totals that the message holds, not to the totals of a later check. So a job that the message does not count stays above the baseline. Each dead job is in one delivered notice, or it is still above the baseline.

**The reminder.** A *reminder* lists the open and closing alerts again, 24 h (`REMIND_EVERY`) after a delivery. In a test, the alert of the model opened at Tue 02:05. The watcher delivered its "needs a look" at 02:05. At Wed 02:05, the reminder went into the outbox. Telegram was down for 3 h, so the watcher delivered the reminder at Wed 05:05. No reminder waited at Thu 05:04:59. The next one waited at Thu 05:05:00.

The reminder counts from the later of two times:

- the delivery of the last reminder (`reminder_at`);
- the first delivery of a "needs a look" of the open or closing alerts.

So two delivered reminders are at least 24 h apart, also when one of them waited for hours. A reminder that waits gets the newest text at each normal check. When no alert is open or closing, the watcher drops it.

**The ping verdict.** The ping from outside (part 9) asks the watcher one question: can it tell a person about a problem? `ping_verdict` gives two reasons for "no":

- *Untold*: an alert is open or closing, nobody got its "needs a look", and it opened more than 1800 s (`TELL_WITHIN`) ago. In log mode, nobody gets a message.
- *Blind*: more than 1800 s passed after the later of the last normal check and `woke_at` (see below).

In a test in log mode, the alert of the worker opened at 09:05:00. The ping at 09:35:00 was ok. The ping at 09:35:01 was not ok, and it named `worker.silent` as untold.

A watcher that crashes in each second check makes only wake checks. A wake check opens no alert, so such a watcher cannot tell anybody about a problem. `woke_at` is the time of a wake check that starts a new count for the blind verdict. The first wake check after a normal check sets it. A normal check does not change it. The next wake checks right after a restart do not move it.

In a test, the watcher crashed in each second check, and a wake check came every 70.4 s. The ping after the 27th wake check was the first blind one: 1830.4 s after the first wake check.

After a sleep of 8 h, the watcher is not blind: the first check after the sleep is a wake check, and it moves `woke_at`. This is also true for a second sleep before a normal check, for example a wake check at 07:00 and a sleep until 09:00. Both sleeps come in the wait before a loop body with a check.

The state holds no sign of a sleep inside a loop body, or of a sleep before a loop body with no check. After such a sleep, the ping can be blind until the next normal check. In a run, a wake check at 07:00 had a loop body that slept until 09:00. The pings at 09:00 and after the wake check at 09:01 were blind. The ping after the normal check at 09:02 was ok.

A restart after a wake check also hides a sleep, because `restarted` sets `last_done_at` to None. In a run, a wake check came at 03:00, and then the watcher restarted. The ping after the first check at 09:00 was blind. The ping after the normal check at 09:01 was ok. The state cannot tell this case from a crash loop with slow restarts.

The clock can go back, for example 1 h. Then the first wake check after the step moves `woke_at` to its own time. It also forgets the last normal check, which is now in the future. In a run without these two rules, the clock went back 1 h. Then the watcher crashed in each second check. It was blind 5391 s after the first wake check after the step, not 1801 s.

**Two limits after a clock that went back.** The gates and the reminder count from the time of a delivery, on the clock before the step:

- If the clock goes back over local midnight, the earlier date can get a second budget notice. The gate opens when the date of `now` is not the date of the last delivery. A gate that opens only for a later date would stay closed after a clock that was ahead, for example by one year. One extra notice is better than a gate that stays closed with no sign.
- If the clock goes back, a notice of dead jobs and a reminder come late, by the size of the step. No dead job is lost: it stays above the baseline. The untold verdict of the ping also comes late. It counts from the opening of an alert, a time on the clock before the step.

**A second guard for secrets.** `check` runs `hide_secrets` on each error text of the observation (part 3). Then it runs `hide_secrets` again on each text of the outbox. A rule can build a text from a field that is not an error text. In a test, a secret was the name of the kind of a dead job. The second run changed the notice to `1 job failed for good (<secret>: 1)`.

The second run starts after the *prefix*, the first words of each message, such as "Unshelve needs a look: ". A secret can end with "Unshelve", such as `books4-Unshelve`. On the whole text, the start rule of step 2 (part 3) then changes the "Unshelve" of the prefix to `<secret>`. So the second run leaves the prefix as it is.

**Can the tests fail?** We planted 62 mistakes in `decide.py`, `rules.py` and `limits.py`, one at a time. Eleven come from the plan of the work. Three examples:

- The gate of the budget counts 24 h, not the local date: 7 tests fail, also 3 timelines of the budget.
- A "needs a look" in the log counts as told: 4 tests fail. Two of them are the test in log mode above and the trace test. The trace test runs 500 random sequences of checks (see "What a senior engineer checks here").
- `woke_at` moves at each wake check: 9 tests fail, also 4 tests of the crash loop.

The first run found 60 of the 62 mistakes. It missed a `check` that evaluates with the memory from before `remember`. A new test finds this mistake now. The other mistake is an *equivalent mutant*: a planted mistake that does not change what the code does. Here, `at <= woke` in place of `at < woke` gives `woke_at` the same value.

A second trace test calls `check` with dead jobs whose totals only grow. In the first run, it missed a baseline that follows the totals at each check. Now, after each step, it compares the baseline with the first baseline plus the counts of each delivered notice. It makes 500 traces in about 1.5 s.

Two reviews planted more mistakes. With 8 of them, each test still passed. One example is a reminder that leaves out an open alert whose "needs a look" waits. New tests find each of the 8 mistakes now.

A third review found a real error in a test run. The budget notice of Tue waited after two failed sends. Then the computer slept until Wed 07:00. At 07:01, the first normal check after the sleep sent the notice with the numbers of Tue: "$1.0021 today".

The wake check set `seen` to 0. But a notice that waited got the newest text only from the second finding in a row. Now each finding at a normal check gives it the newest text, also the first finding after a wake check. So the notice of 07:01 says "$1.0042 today", the numbers of Wed.

With 10 mistakes that the third review planted, each test still passed. One of the 10 is the fix of this error. Three new tests fail with the code before the fix. New tests find 6 of the other 9 mistakes now.

The other 3 give the same output for each state that the watcher makes in this part. Two of them change how `check` uses the alerts. The rules of this part give no result for an alert.

## 7. A rule needs proof that it is fine again

This example is the case of 2026-11-23 (see "In one minute"), with the times of T1 on Tue 24 Nov 2026. At 02:00, somebody revokes the key of the model. The newest call of the model that worked is at 01:50. An `enrich_item` job tries five times: at 02:03:10, 02:05:10, 02:13:10, 02:45:10 and 03:45:10. Each try gets the error `model: 401 authentication_error: a person must fix it`. The words "a person must fix it" are the *mark of an error* (`MARK`): the error cannot pass until a person acts. At 09:12:25, the owner puts a new key into `.env` and runs `unshelve llm check`. A check runs every 60 s.

The table compares two rules for the alert `model.refused`:

- Rule A: the alert is open while a job with the mark waits.
- Rule B: the alert is open while a failure with the mark that a check saw is newer than the newest call that worked. [`rules.py`](../../apps/api/src/unshelve/watch/rules.py) has this rule.

The column of rule B comes from a real run of `check`. The column of rule A comes from a real run of a changed copy of the code. In the copy, the rule gives a clear when no job with the mark waits. The tests `test_t1_*` in `test_timelines.py` run the same timeline with rule B.

| Clock | What the check sees | Rule A | Rule B |
|---|---|---|---|
| 02:04 | An `enrich_item` job with the mark waits. The newest failure is at 02:03:10 | pending | pending |
| 02:05 | The same | "needs a look" | "needs a look" |
| 03:46 | The fifth try at 03:45:10 failed. The step saved the item without a card, and the job is done. No job with the mark waits | closing | open: the failure of 03:45:10 is newer than the call of 01:50 |
| 03:47 | The same | **"fine again"**: "the Claude API answers again (a call at 01:50 worked)" | open |
| 09:13 | The call of 09:12:25 worked | no alert | closing |
| 09:14 | The same | no alert | "fine again": "the Claude API answers again (a call at 09:12 worked). The alert was open for 7 h 9 min." |

Rule A is wrong at 03:47. The job stopped to wait because it gave up, not because the key works. The "fine again" of rule A gives a call at 01:50 as its proof, a call from before the first failure. Its second line is "The jobs that waited try again within 60 min.", but no job waits. The key stays revoked until 09:12.

Rule B keeps the alert open. At 03:46, the alert gets a new line: "1 item was saved without a card. Open it in the web app, and press Process again." The "fine again" of 09:14 has the same line, so the person knows what to repair.

**One question for each rule.** For each alert, ask: "Which fact shows that the part works again?" The end of a *symptom* is not such a fact. A symptom is a sign of a problem, such as a job that waits. A symptom can stop while the problem stays.

| Alert | The fact that closes it | An example of the proof |
|---|---|---|
| `worker.silent`, `bot.silent` | A mark of a process that did not stop. By the real clock, the mark is at most 180 s old. It is from the last wake check or later | "a mark at 09:21" |
| `bot.chats` | At its start, the bot could read each capture chat | "1 of 1" |
| `database.down` | Each query of the check worked | none |
| `web.down` | The web app took a connection on port 3000 | none |
| `model.refused` | A call of the model that is newer than each failure with the mark that a check saw | "a call at 09:12 worked" |
| `voyage.refused` | A new vector that is newer than each failure with the mark that a check saw | "a vector at 02:23 was stored" |
| `queue.stuck` | An attempt of a job ended in the last 300 s, or no job is ready for more than 300 s. Each time is from the last wake check or later | "a job ended at 11:20" |
| `backup.failed` | A verdict of the backup service that says ok and is at most 300 s old | none |
| `backup.silent` | A verdict of the backup service that is at most 300 s old. It is from the last wake check or later | none |

A part that is not in use gets a clear of its own. An example is "the Claude API is not in use now (UNSHELVE_PROVIDERS is fake)". Nobody can repair an alert about a part that does not run.

**What each signal proves, and when it can lie.** A rule must know both. This table shows the signals of the rules of this part:

| Signal | What it proves | It can lie when |
|---|---|---|
| The time of a liveness file | The process gave a sign of life at that time | The loop of the worker turns, but it does no useful work. After a sleep, each file looks old. A clock that is ahead gives the age 0. After the clock went back, an old file can look new |
| `stopped=` in the liveness file | The process stopped cleanly | A crash writes no `stopped=` |
| `chats_ready=N/M` | At its start, the bot could read N of the M capture chats | The bot reads it only at its start. A network error at the start counts a chat as not ready |
| A waiting job with the mark in `last_error` | The last try failed with an error that a person must fix | Each try replaces the text. A try that gets an error with no mark, such as `APIConnectionError`, hides the failure (T20) |
| A job that is done | Nothing about the result | The last try of a step saves the item without a result, and the job ends normally (T1). A batch gives up after 300 looks with no event (T19) |
| A `*_failed` event with the mark | An item went on without a result | The text is cut to 300 characters. The mark comes first, so the cut cannot remove it |
| A row of the model in `llm_calls` | The model gave one answer | A row of another model, from `llm check --model X`. So the query of the check (m6-7d) must read only the rows of `UNSHELVE_LLM_MODEL` |
| A new row in `chunks` or `goal_vectors` | Voyage made a vector | A goal vector that is made again writes no new row. So the alert can close late, but never early |

**Why the rule remembers the failure.** In T20, the Wi-Fi drops at 02:05:10. Try 2 of the job gets the error `model: APIConnectionError`. Such an error can pass, so it has no mark. Each try replaces the error text of the job. So from 02:05:10 to 02:13:10, no failure with the mark is in view. The newest call that worked is still at 01:50.

The rule keeps the newest failure with the mark that a check saw, `failed_at`, in the state file. At 02:06 and at 02:07, the failure of 02:03:10 is newer than the call of 01:50. So the result is an unknown: "the marked failure left the view, and no success came after it". A changed copy of the code gives a clear when no failure is in view. In a real run of T20, the copy sent a false "fine again" at 02:07 and a new "needs a look" at 02:15. In a real run of T19, the copy sent a false "fine again" on Tue at 02:02. That is 7 h 10 min before the call with the new key.

`failed_at` never goes down. An older failure can come into view again. For example, the job with the newest failure gives up with no event, and an older job with the mark still waits. The rule then still compares the call with the newest failure. A restart and a new audience keep `failed_at`.

Rule B has one limit in T19. Its "fine again" on Tue at 09:14 ends with the line "The jobs that waited try again within 60 min." The line comes from the last finding, at 02:00, when the `collect_batch` job waited. At 02:00:10, that job gave up, so at 09:14 no job tries again. A clear holds no lines, so the "fine again" keeps the lines of the last finding. A comment in `test_timelines.py` names this limit.

**An unknown is not a clear.** While the database is down, the rules of the providers cannot see the jobs. They give an unknown, and an unknown changes no alert. In T18, the alert of the model opened at 15:02, and the database was down from 16:01 to 16:30. The alert stayed open. In a real run of a changed copy, the rules of the providers gave a clear with no view of the database. The alert of the model then got a false "fine again" at 16:02 and a new "needs a look" at 16:32.

A comparison from daily life: a smoke alarm with no battery is silent. The silence does not prove that there is no fire.

**The grace never makes a clear.** A finding uses the age with grace (part 5), and a clear uses the real age. In T11, the worker died at 22:00, before a sleep of 8 h. Its alert opened at 22:05. After the wake check at 07:00:20, the checks at 07:01:20, 07:02:20 and 07:03:20 gave unknowns, and the alert stayed open. At 07:04:20, the check gave a finding again: "the worker gave no sign of life for 9 h 4 min".

**A time from before the wake check gives no clear.** The clock can go back (part 5). In a real run of T6, the clock went back 10 min after the check at 09:10. So the next check, at 09:01 on the new clock, was a wake check. At 09:02, the mark of 09:00 was 2 min old by the real clock. But the worker still hung, and the mark was from before the step.

So a clear about an age also needs a time from the last wake check or later. The checks from 09:01 to 09:04 gave unknowns, and the alert stayed open. A changed copy of the code does not have this condition. In a real run, the copy sent a false "fine again" at 09:03 and a new "needs a look" at 09:06. `bot.chats` and `backup.failed` do not need the condition: a fact closes their alerts.

One limit stays. If the clock goes back by more than the age of the mark, the mark is after the wake check. In a real run of T6, the clock went back 12 min 40 s after the check at 09:11. The wake check was at 08:59:20, before the mark of 09:00. The watcher sent a false "fine again" at 09:01:20 and a new "needs a look" at 09:04:20. A test shows this limit.

**A wrong query gives an unknown.** A rule of a provider reads only an error with the mark. If the error in view has no mark, the query is wrong, and the rule gives an unknown with this reason. It never gives a finding. An example is `Retry("the batch runs")`, a normal wait. The rules write no log line, and each unknown holds its reason. `check` puts the reason into `Outcome.unknown` only when the key has an alert or a notice in the state file. So a wrong query of a provider with no alert leaves no line in `Outcome.unknown`.

**Can the tests fail?** We planted 72 mistakes in `rules.py` and `limits.py`, one at a time. Thirteen come from the plan of the work. Three examples:

- Rule A of the example: 29 tests fail, also 5 tests of T1 and the tests of T19 and T20.
- A clear when no failure is in view, so the rule does not use `failed_at`: 15 tests fail, also the tests of T19 and T20.
- `>=` in place of `>`, and `<` in place of `<=`, for the limit of 180 s in `_silent`: 13 tests fail, also the tests of T6, T9, T11, T13 and T17.

The first run found 69 of the 72 mistakes. One missed mistake removes the grace of `queue.stuck` for the oldest ready job, and keeps only the grace for the last end of an attempt. No test had a ready job with no end of an attempt, in the grace of a wake. Another missed mistake is an `evaluate` that reads only `failed_at`, not the failure in view. `check` always runs `remember` before `evaluate`, so only a test of `evaluate` alone can find this mistake. New tests find these two mistakes now.

The third missed mistake is an *equivalent mutant*: a planted mistake that does not change what the code does. Here, the real age can be less than 0. A rule uses a real age only in a comparison with a limit, or in a text after the age passed the limit. So an age less than 0 gives the same result as the age 0.

A planted mistake can also show a weak test. One mistake makes `queue.stuck` ignore each recent end of an attempt. The main test of T4 failed, but the test of the import case passed. That test checked only that no alert opened, and the rule gave unknowns in the grace of the first check. Now the test also checks for a clear at each check, and it fails for this mistake.

Three reviews planted 258 more mistakes: 160, 46 and 52. The third review planted the 10 mistakes that passed in the first review again. In all, 13 different mistakes passed each test. An example: the last sign of life of the bot is 8 h 20 min old, and a wake check came 181 s ago. With the mistake, the text of `bot.silent` said "for 3 min 1 s". That is the age with grace, and the correct text is "for 8 h 20 min", the real age.

New tests find 9 of the 13 mistakes now. Four of the 9 need a file or a text that Unshelve does not write today. For example, one mistake names the time of the file in the text of a clean stop, not the time of the stop. The liveness file gets the two times in one write, so today the two texts are the same.

The other 4 mistakes are equivalent mutants. One of them is the age less than 0 again. Another one removes the grace of `queue.stuck` for the last end of an attempt. The rule comes to this grace only when the end gives no clear: its real age is more than 300 s, or it is from before the last wake check. In both cases, an end in the grace needs a wake in the last 300 s. So the oldest ready job is in the grace too, and the result does not change.

The third one removes the text of the status 403 from the table of the model. The default text is the same text. The last one gives "M of M" as the proof of `bot.chats`, not "N of M". The rule gives this clear only when N is M.

A fourth review attacked the last fixes with 43 more mistakes, and 6 of them passed each test. New tests find 3 of the 6 now. The first is a wake guard that also takes a time 0.5 s before the wake check. The second is a sum of the counts of a kind that comes twice in the dead jobs. The third is a `remember` that reads the error after `scrub` cut it at 200 characters. Unshelve does not write an error with its mark after the cut today.

The other 3 mistakes of the fourth review are equivalent mutants. The reviews also found the case of the clock that went back, and the limit of T19.

A fifth review attacked the checks of strange kinds and counts with 27 more mistakes, and 5 of them passed. New tests find 2 of the 5 now. One planted check refuses a member of `JobKind`, a subclass of `str`. The other one takes an event type with a space at the end. pyright finds one more. The last 2 change no message and no alert: one of them changes only the reason of an unknown in the log.

The fifth review also found a real gap. `str(kind)` made a kind of `None` into the text `"None"`. `remember` then removed each kind of the baseline that the view did not hold. Now a kind that is not a text gives an unknown, and the baseline stays.

## A choice that we made

**How a process shows that it still works:**

| | A file with a time (ours) | An HTTP endpoint in each process | A row in the database |
|---|---|---|---|
| What the process needs | nothing new | a web server in the worker and in the bot | a connection to the database |
| What the check needs | the standard library | an HTTP client | a driver of the database |
| When the database is down | the sign of life is still correct | the sign of life is still correct | the sign of life is lost, so one failure hides another |
| How the watcher reads it | the shared volume `alive` | the network | the database |

A file needs no new server and no new connection. The API already has an endpoint, `/api/v1/readyz`, because a web server is its job.

**When an alert opens and closes:** Prometheus is a well-known system that monitors services. It *evaluates* each alerting rule again and again, at a fixed interval. Its option `for` is a duration. It has the same aim as our debounce:

| | Two checks in a row (ours) | The option `for` of Prometheus |
|---|---|---|
| When an alert opens | at the second finding in a row | when the condition is true at each evaluation for the duration of `for`, for example `for: 2m` |
| When it closes | at the second clear in a row | at the first evaluation without the condition, or later with the option `keep_firing_for` |
| When a rule cannot see the part | an unknown changes nothing | the rule gives no result, and an open alert closes |
| What closes an alert | positive evidence: a fact that shows that the part works again (part 7) | the end of the condition: a symptom that stops |

The watcher checks every 60 s, so two checks are also a time of about 60 s. A count of checks is easy to test: a test gives a list of results. It needs no clock. An unknown must not close an alert. A rule that cannot see a part has no positive evidence that the part works again.

## What a senior engineer checks here

- **Does the sign of life prove the right thing?** The bot marks only after an answer of `getUpdates`. The worker marks when its loop turns, also while the database is down. So the sign of life of the worker does not say that its jobs succeed. A test has the database down, and the worker still marks.
- **Is the check cheap?** One check takes 37 to 65 ms. A test lists the modules that it loads. Without the two fixes of part 1, it took 180 to 510 ms.
- **Can the clock stop the signs of life?** No. When the clock goes back, for example by one hour, the next call of `alive.mark` writes at once. Without this case, the process would not mark the file for one hour.
- **Does a failed write stop the worker?** No. `alive.mark` never raises an `OSError`. It writes one warning to the log, and the healthcheck then shows the problem.
- **Does the check need more rights?** No. No service mounts the socket of Docker.
- **Can the tests fail?** Yes. We planted 15 mistakes, one at a time. Three examples:
  - the middleware marks the file after each method, not only after `getUpdates`;
  - the limit of the check uses `>=`;
  - the worker does not mark the file after a heartbeat of the lease.

  Each mistake made a named test fail. The first run missed one mistake: the rule of one write in 10 seconds. The cause was `pytest.approx`: its relative limit is 1795 s at this size of time. The tests now compare the times of files with an absolute limit of 10 ms.
- **Does a test use the real clock?** Yes. Most tests of the check give a fake clock. So one more test starts the command of the healthcheck on a file that is 181 seconds old, with the real clock of the command. This test matters: `time.monotonic` counts from the start of the computer, not from 1970. With it as the clock, each age would be 0, and each file that exists would pass.
- **Is a folder of the socket also the socket?** Yes. A mount of `/var/run` or `/` gives the socket too. So the test of the socket also refuses a folder of the computer that holds it.
- **Can the tests of the state machine fail?** Yes. We planted 73 mistakes in `decide.py` and `limits.py`, one at a time. Eleven come from the plan of the work. The others change each branch and each constant. Three examples:
  - the gap counts from the start of the last check: 5 tests fail;
  - a wake check sends the messages that wait: 7 tests fail;
  - an unknown sets the counters of an alert to 0: 7 tests fail.

  The first run found 70 of the first 72 mistakes. It missed a clock that goes back 30 s after a loop body of 130 s. It also missed a wake check that keeps a whole number as a time, such as `1795504400` in place of `1795504400.0`. Two new tests now find these two mistakes. The last run, at the head, found 72 of the 73 mistakes. The 73rd removes `now < checked` from `is_wake`, and it changes no result now. If `now` is before the last check, then `now` is before the end of the last loop body, or that end is before the last check. Case 4 has both of these comparisons.

  A review planted 8 more mistakes, one at a time. The tests missed each of them. Four of them were gaps. In one gap, a new owner of the same bot kept the old alerts. In another gap, the clears counted to `OPEN_AFTER`, not to `CLOSE_AFTER`. Both limits are 2, so only a test that sets one limit to 3 can find this gap.

  New tests find the four gaps now. The other four mistakes give the same output for each state that the watcher makes. Such a mistake is an *equivalent mutant*: it does not change what the code does. An example: `advance` walks the keys of the results and of the alerts. A key with no result changes nothing. So a walk that skips the keys of the alerts gives the same output.

  A second review found two more gaps. In the first gap, no test found a planted mistake: a wake check after the clock went back kept the later start of the grace. With this mistake, the grace of a wake check at 08:21:00 ended at 09:13:40, 52 min 40 s after the check, not 180 s after it. In the second gap, no test checked `finish` alone right after a restart. New tests find both gaps now.
- **Is the state machine pure?** `test_pure.py` checks that `decide.py` imports no module that does I/O. It also checks that `decide.py` calls no clock. The trace test also makes each clock of the module `time` raise. A planted `now = time.monotonic()` in `is_wake` made 25 tests fail, also two tests of `test_pure.py`. A planted call of `time.monotonic()` that changes no result made 3 tests fail: the two tests of `test_pure.py` and the trace test.
- **One trace test for all invariants.** An *invariant* is a rule that each step of each trace must keep. One property test makes 500 traces of 1 to 40 steps. The traces have sleeps, slow loop bodies, loop bodies with no check, restarts, failed sends and new audiences. At each step, the test checks 16 invariants against a small *reference model*: a simple copy of the rules in the test. A copy cannot find a design error that it shares with the code. So a second model reads the events of the trace, not the times of the state. The events are a start, a restart, a sleep, a clock that went back and a slow loop body. Each of these events needs a wake check. With the second model alone, the trace test finds the planted `restarted` of the next item. The test takes about 12 s, and the whole file `test_trace.py` takes about 25 s. Alone, the test finds 38 of the 73 planted mistakes of part 5.
- **Does a slow loop body make a wake check?** No. The gap counts from the end of the loop body. The planted gap from the start of the last check made the test with a body of 130 s fail. It also made the trace test fail.
- **Can a loop body with no check hide the wake check after a start?** No. In a test, the watcher starts again, and its first loop body passes the time limit before its check. The next check is still a wake check, and the closing alert needs two new clears. The trace test makes such loop bodies too, also as the first step and right after a restart. A second test checks that the traces have them. A planted `restarted` that keeps `last_check_at` made 3 tests fail.

  A review found a case with the clock. In a test run, the clock went back 150 s, and then the next loop body passed its time limit. The next check was not a wake check, and a closing alert closed with one clear from before the step back and one clear after it. Now case 4 of `is_wake` also finds this case: the end of the last loop body is before the last check.

  One limit stays. A loop body with no check ends 60 s after its start, so a smaller step back still hides the wake check. A check at 09:04:00 has a loop body that ends at 09:04:00.4. Then the clock goes back 100 s, and the next loop body passes its time limit at 09:04:20.4. The next check at 09:05:20.4 is not a wake check. Without the body with no check, the same step back gives a wake check. So case 4 finds a step back of more than 120 s plus the time of the last loop body, and a smaller step back of more than 60 s stays hidden. A fix needs the start of each loop body. The watcher of part 8 can give it to `finish` if a test shows the need.
- **Does a clear of a provider need a newer success?** A property test makes 500 random series of 1 to 5 checks of one provider. Its times can be out of the bound, equal, or 1 s apart. A *reference model* in the test keeps a list of each failure with the mark that a check saw. The code keeps only one time, so the model does not copy the code. At each clear, the success must be newer than each failure in the list. A second property gives a success after each failure, and it expects a clear. The two properties take about 3.4 s.
- **Does each text fit into one message?** A property test makes 500 random observations of each part. Each problem and each fix must be one line with no final period. Each "needs a look" and each "fine again" must fit into 3500 UTF-16 code units. One more test builds the longest text of a provider: 7 kinds of 64 characters, and counts as large as a bigint of Postgres. Its "needs a look" has 1407 code units.
- **Are the shared values the same in each place?** Four values of `limits.py` come from other files, and a test pins each of them. `MARK` is `FIX_BY_HAND` of the errors of the providers. `RETRY_WITHIN` is the longest wait of a job of the model. `SILENT_AFTER` is the `--max-age` of the healthcheck of `worker` and `bot` in `deploy/compose.yaml`. `NO_PROGRESS_AFTER` is `LONG_WAIT_SECONDS` of the page `/stats`. The workflow of the API runs for a change in `apps/api` or `deploy`, but not for a change in `apps/web` alone. So a change of `LONG_WAIT_SECONDS` alone does not start this test.
- **What is not done:**
  - no message to a person yet: the watcher comes later;
  - no restart of an unhealthy container;
  - a crash writes no `stopped`, so for up to 180 seconds, the check of a new container can pass on the file of the old process;
  - one name is one process: two workers in one stack would share the file `worker`.

## Exercise (20 minutes)

The exercise has two tasks. Each task takes about 10 minutes.

### Task 1. Freeze the bot

Freeze the bot of the stack, and look at what Docker does. Telegram keeps the updates for 24 hours, so no post is lost. Run the commands in the root of the clone.

```bash
docker compose kill --signal SIGSTOP bot
docker compose ps bot
docker inspect --format '{{.RestartCount}}' "$(docker compose ps -q bot)"
docker compose kill --signal SIGCONT bot
```

1. Run the first command. Then run `docker compose ps bot` every 30 seconds.
2. When the STATUS column shows `unhealthy`, run the third command.
3. Run the last command. Then run `docker compose ps bot` again.

After how many minutes is the bot `unhealthy`? Does Docker restart it? What makes it `healthy` again?

<details>
<summary>The answer</summary>

The bot is `unhealthy` 240 to 270 seconds after its last sign of life. The bot marks the file about every 10 to 20 seconds, so this is about 3.5 to 4.5 minutes after the first command. In the test run of part 2, it took 239 seconds after `SIGSTOP`.

Docker does not restart it. `RestartCount` stays 0, and the STATUS column still says `Up`. The restart policy acts only when the process ends, and a frozen process does not end.

After `SIGCONT`, the bot runs again. It marks the file again at the next answer of `getUpdates`, and the next check passes. One passed check makes the service `healthy` again. In the test run, a bot without a token was `healthy` 20 seconds after `SIGCONT`.

</details>

### Task 2. Remove the reset of a closing alert

A wake check moves a closing alert back to open (part 5). Remove this step. Then look at which test finds the change.

1. Open `apps/api/src/unshelve/watch/decide.py`. `advance()` calls the function `_wake()` at each wake check.
2. In `_wake()`, find the line `elif before.phase == Phase.CLOSING:`. This line and the line under it move a closing alert back to open. Remove the two lines.
3. In `apps/api`, run `uv run pytest tests/watch/test_decide.py -k wake -vv`. The option `-vv` shows the full difference of each failed test.
4. Undo the change with `git restore src/unshelve/watch/decide.py`.

Which test fails? At what time does the early "fine again" go out?

<details>
<summary>The answer</summary>

Five tests fail. The last line of the run is `5 failed, 62 passed, 213 deselected in 0.63s`. The time can change from run to run. The five tests are:

- `test_a_wake_check_moves_a_closing_alert_back_to_open`: the timeline of the alert is wrong.
- `test_a_wake_check_resets_each_phase_and_ignores_each_result[closing]`: the closing alert stays closing.
- `test_a_wake_check_logs_each_change_of_phase`: the log line `b.closing: closing -> open` is missing.
- `test_a_wake_check_comes_after_a_restart_also_when_the_first_body_passes_its_bound`: after a restart, the timeline of the alert is wrong in the same way.
- `test_check_logs_each_change_of_phase_of_a_wake_check`: after a restart, `check` gives no change `worker.silent: closing -> open`.

In the first test, the alert is closing with clear 1 after the check at 22:58:00. Each check after the sleep gives a clear. With `-vv`, the test shows the two timelines:

| Clock | With the two lines | Without the two lines |
|---|---|---|
| 07:00:20, the wake check | open, clear 0 | closing, clear 1 |
| 07:01:20 | closing, clear 1 | closed: "fine again" goes out |
| 07:02:20 | closed: "fine again" goes out | no alert: the "fine again" was delivered |

Without the two lines, the wake check keeps clear 1. So the clear at 07:01:20 is the second clear. "Fine again" goes out at 07:01:20, one check after the wake. A clear from before the sleep and one clear after it close the alert. With the two lines, the watcher needs two clears after the wake. Then "fine again" goes out at 07:02:20.

</details>

## Words used in this note

| Word | Meaning |
|---|---|
| Liveness file | A small file of one process. The time of its last change is the sign of life of the process |
| Sign of life | A new time on the liveness file |
| Mark | To give the liveness file a new time. The process calls the function `alive.mark` |
| Heartbeat | The message that keeps the lease of a job ([note 5](05-worker-loop.md)). It is not a sign of life |
| mtime | The time of the last change of a file. The file system keeps it |
| Healthcheck | A command that Docker runs in a container again and again. Exit code 0 means healthy, 1 means unhealthy |
| Start period | The first time after a start. A failed check in it does not count |
| Request middleware | A function that each request of the bot to Telegram passes through |
| Fact | A `key=value` line of the liveness file, such as `chats_ready=1/2` |
| Bytecode | The compiled form of a Python module, a `.pyc` file. Python makes it before it runs a module |
| State file | The JSON file in which the watcher keeps its alerts, its messages that wait, and some times |
| Atomic write | A write that a reader sees completely or not at all: a temporary file, then a rename |
| fsync | A request to the operating system to put the bytes of a file on the disk |
| File mode | The rights to read and write a file. `-rw-------` (0600) is for the owner only |
| umask | A setting of a process that removes rights from each new file that the process makes |
| Right to search | The right of a folder that lets a process reach the names in the folder. In a mode, it is the `x` of a folder |
| Lone surrogate | A code that is half of a pair in UTF-16. UTF-8 cannot hold it |
| Strict model | A model that refuses a value of a wrong type, such as the text "2" for a whole number |
| Rule | A function that looks at the facts of one check, and gives one result for one part |
| Finding | A result that says that a part does not work |
| Clear | A result that says that a part works. A rule gives it only on positive evidence |
| Unknown | A result that says that the rule cannot see the part. It changes no alert |
| Positive evidence | A fact that shows that a part works again, such as a new mark. The end of a symptom is not positive evidence |
| Debounce | The rule of two checks in a row: two findings open an alert, and two clears close it |
| Flapping | An alert that opens and closes again and again |
| Phase | The step of an alert: pending, open, closing or closed |
| Wake check | The first check that runs after a start, a check after a sleep, or a check after the clock went back. It resets the rows and sends nothing |
| Grace | After a wake, a rule counts the age of a mark from the wake, not from the mark |
| Monotonic clock | A clock that never goes back. On Linux, it does not count the time of a suspend |
| Outbox | The list of messages that wait for a send, in the state file |
| At least once | A message can go out two times: after a stop between the send and the save, the first normal check sends it again |
| Told | A person got the "needs a look": it was sent, not only written to the log |
| Audience | Who gets the messages: one bot and one owner, or the log |
| Notice | A "needs a look" about a fact that a person wants to know, but not again and again. It opens no alert and never gets a "fine again" |
| Gate | The condition that lets a notice go out. For the budget, the local date of `now` is not the date of the last delivery. For dead jobs, 3600 s passed after the last delivery |
| Baseline | The totals of the dead jobs that the last delivered notice covered. A job above it is new |
| Reminder | A message that lists the open and closing alerts again, 24 h after the later of the last reminder and the first delivery |
| Untold | An open or closing alert that opened more than 1800 s ago, and that no person got |
| Blind | More than 1800 s passed after the last normal check and after `woke_at`. A blind watcher cannot open an alert |
| Prefix | The first words of each message: "Unshelve needs a look: ", "Unshelve is fine again: " or "Unshelve reminder: " |
| Invariant | A rule that each step of each trace must keep |
| Symptom | A sign of a problem, such as a job that waits. A symptom can stop while the problem stays |
| Mark of an error | The text "a person must fix it" in an error of a provider (`MARK`). An error with the mark cannot pass without a person |
| In view | In the rows that the check reads now. A failure can leave the view while the provider still refuses |
| Equivalent mutant | A planted mistake that does not change what the code does, for each state that the watcher makes. No test of this part can find it |

## To read more

- [HEALTHCHECK](https://docs.docker.com/reference/dockerfile/#healthcheck), Dockerfile reference. Read the options and the exit codes: 0 is healthy, 1 is unhealthy, 2 is reserved.
- [Monitoring Distributed Systems](https://sre.google/sre-book/monitoring-distributed-systems/), chapter 6 of the Google SRE book. Read the parts on symptoms and causes: an alert tells what is broken, and the cause comes after it.
- [Alerting rules](https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/), Prometheus documentation. Read about `for` and `keep_firing_for`: they are the debounce of Prometheus, as a duration.

Previous: [53. Fewer minutes of CI](53-fewer-minutes-of-ci.md) · Back to the [list of notes](README.md)
