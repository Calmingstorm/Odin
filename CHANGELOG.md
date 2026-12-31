# Changelog

All notable changes to Odin are recorded here, written for operators rather than
from commit subjects. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Each GitHub release body is the matching section of this file.

## [4.46.3] - 2026-12-31

Six fixes. The one you will notice most: Odin no longer redoes correct answers about recent things. No settings change or
migration is needed. If you wrote your own systemd service, add one line to it (see the third entry).

### Fixed
- **Correct answers about recent things were rejected as made up.** Before Odin delivers an answer, a second request
  checks whether the work is finished. It didn't know today's date, so whatever was newer than the model's training could
  count as invented: this month's release, last night's backup, even the current date. Odin then did the work again. The
  check now gets the date in your time zone and is told that tools can return newer facts. In our test with GPT-6.3 Astra
  it accepts 24 of 24 correct answers (before: 15) and still catches all 21 unfinished ones (#959).
- **Long chats lost their summary with models that think before they write.** When a chat gets long, or you return to it
  after a break, Odin has its older part summarized. With OpenAI-compatible providers and Ollama the model's thinking used
  up the room meant for the summary, and only short excerpts were kept: 5 of the 26 facts in our test chat instead of 21
  or more. Odin now adds up to 24,576 tokens for thinking, limited by the output cap and estimated space left in a
  known context window. It never cuts the original text budget. Digests and messages after background tasks get it
  too. The one answer that waits for such a summary takes as long as the model
  thinks: 7 to 58 seconds with three of our four test models, up to three minutes with gpt-oss-120b set to high
  thinking. ChatGPT logins were not affected (#958).
- **One command that used up the memory could take Odin down.** When Linux ended a process for lack of memory, systemd
  stopped the whole service with it: every chat, agent and command. The services of the package and of the Incus script
  now keep running, and the command is reported as ended by signal 9. Odin also marks commands, background jobs, local MCP
  servers, skill installs and audio tools to make Linux more likely to pick those first. If you wrote your own service
  file, add `OOMPolicy=continue` under `[Service]`. Odin logs a warning if it detects `OOMPolicy=stop` at startup.
  See "Custom systemd services" in `docs/install.md` (#957).
- **A waiting call could reach a different MCP server.** If you replaced an MCP server by another one with the same name
  while a background task was waiting or the model was still answering, the call went to the new server. Now nothing is
  sent, and the chat or the task says that the server has changed. Reconnecting, switching a server off and on, or a new
  time limit doesn't count as a change (Calmingstorm/Odin-Desktop#189).
- **Saving one entry of a list could change others that come from a variable.** This affected `tools.disabled_tools`, the
  arguments of an MCP server and `email.allowed_attachment_dirs`. Odin wrote the variable's current value into
  `config.yml`, so changing the variable later had no effect. An entry submitted as `${NAME}` could also be read
  differently after the next start when its value had quotes or spaces around it. Entries you don't touch now stay as you
  wrote them, including the variable (Calmingstorm/Odin-Desktop#194).
- **Too much text for a background job on another machine:** if the system refuses such a long command line, Odin now says
  that nothing was sent instead of "outcome unknown", and the job stays usable. A bit more text fits than before
  (Calmingstorm/Odin-Desktop#195).

## [4.46.2] - 2026-12-29

### Fixed
- **Editing OpenRouter options or model profiles could block every later save.** Since 4.43.0, saving a section
  again could duplicate the line after a blank value in `config.yml`. Odin leaves `sort` and `data_collection`
  blank by default in OpenRouter options. On any OpenAI-compatible server, adding a profile for your own model
  under `openai_compatible.model_profiles` and then editing it could trigger the same bug because Odin writes a
  blank `selection_hint:` by default. Odin now keeps each blank value on its own line and checks the new file
  before replacing the original (#955).

If you already see `config file unreadable or malformed`, Odin still starts and uses the last copy of each repeated
key, but it refuses saves. Back up `config.yml`, then edit it by hand. Within the same section, delete the earlier
copies of repeated keys and keep the last one. For example, under `openai_compatible` → `openrouter`, if you see
`data_collection:` twice and `reasoning_effort: high` followed by `reasoning_effort: low`, delete the first
`data_collection:` and `reasoning_effort: high`. Leave single blank entries alone. Save the file and retry in the WebUI.

## [4.46.1] - 2026-12-29

Two fixes for moments in which everything stood still: WebUI pages, API calls, chats and running commands. No settings
change or migration is needed.

### Fixed
- **Everything waited for the audit log:** each entry was written with four forced disk writes, and nothing else could
  happen until the disk had answered. With many agents at work, WebUI pages loaded slowly, API calls took seconds, and
  running commands could lose their supervisor, above all while another program used the same disk. The disk work now runs
  beside everything else, and entries that arrive at the same moment share one write. With a disk that takes 50 ms per
  write, the longest pause fell from 332 ms to 17 ms. The log keeps its format, its order and its signatures. A log file
  can exceed its size limit by one such shared write (#951).
- **Everything waited for the five-minute cleanup:** every five minutes Odin removes old data, and nothing else moves
  meanwhile. On a busy install that took half a second each time, and many seconds while another program used the disk.
  Two of its checks read whole databases, although they almost never found anything. The check for old finished turns now
  looks only at those that are old enough. The channel index is checked completely once after a start, and again when
  another program has changed it or a write has failed. What is deleted, and when, stays the same. The first start after
  the update adds small indexes to the turn database once (#954).
- **Stopping Odin while entries are being written:** they are now written first, within the usual three seconds. A stop at
  such a moment could leave the log marked as damaged, with the last entries missing (#951).

## [4.46.0] - 2026-12-29

Seven fixes. The largest: when OpenAI refuses requests for a moment because too many run at once, Odin stays on the same
ChatGPT account and waits. Thank you to @Lazarus-coder, whose pull request (#945) is part of the fix for schedules. No
settings change or migration is needed.

### Changed
- **"Too many requests" from OpenAI:** OpenAI refuses requests for two reasons. The account's allowance is used up, or too
  many requests run at the same moment. Odin treated both as used up: one short refusal moved all traffic to the next
  ChatGPT account, and it stayed there. Now only a used-up allowance does that, as before. After a short refusal (#950):
  - The active account stays active, also one you activated by hand.
  - Agents and autonomous loops wait as long as OpenAI asks, plus a few seconds, and try again on the same account. After
    five minutes of waiting, that one request goes through another account.
  - Chats and background requests send that one request through another ready account at once. If there is none, they wait
    up to five minutes. With a single account they used to fail within seconds.
  - Image requests follow the same rule and no longer move the chats to another account.
  - `list_agents` and `wait_for_agents` show that an agent is waiting and for how long. The log names the account, the wait
    and the number of open requests.
  - The five minutes are `llm_recovery.generation_deadline_seconds`.
- **`generate_image` and `analyze_audio`** are offered only while Codex is switched on and a ChatGPT account is logged in.
  They used to be offered without a login too, and then failed. After a login they are back with the next message, without
  a restart. The Tools page says why one of them is unavailable (#938).

### Fixed
- **Schedules that ran twice:** a one-time schedule that was edited while its run was still going ran again afterwards. And
  when Odin was restarted while it repeated a failed cron or trigger run, that repeat began again after the restart. Now
  the schedule goes on at its next regular time. Reminders and digests are still sent after a restart (#937).
- **Background jobs on a machine that was restarted:** `manage_process` went on listing them as running. They could not be
  ended and kept their place among the 20 jobs until Odin itself was restarted. They now count as failed, with the reason
  "remote machine was restarted". Their output is still shown if that machine kept it; many systems empty `/tmp` when they
  start. This works for Linux and macOS (#947).
- **Patches on Windows 10:** `apply_patch` can put new and moved files into a folder that the same patch creates. Windows 10
  refused that with a sharing violation; Windows 11 was not affected. If a later part of a patch fails, new folders inside
  new folders are removed again as well (#949).
- **Slow name servers:** while Odin looked up the host name of a web address, everything else stood still, other chats and
  the Discord connection included. The lookup now runs beside everything else. This concerned `fetch_url`, the browser
  tools, `http_probe`, PDFs and knowledge imports by address, the web requests of skills and the check of an Ollama address
  in the WebUI (#939).
- **Samples of saved voices:** OpenAI has samples only for its ready-made voices. Asked for the sample of a voice you saved,
  `audio_library` answered with an unclear error. It now says how to hear that voice: order a short line with it. A search
  for `saved` lists your saved voices (#943).
- **Connection count:** Health and Internals counted the idle connections to OpenAI and showed 0 while all of them were busy.
  They now count the busy ones (#950).

## [4.45.1] - 2026-12-27

One correction to a tool description. No settings change or migration is needed.

### Fixed
- **`apply_patch` on Windows PCs:** Odin picks a tool by its description, and this one still named only Linux and macOS.
  It now names Windows too: the files have to be on one of that PC's own fixed NTFS drives. Patches on Windows hosts
  already worked in 4.45.0, and how a patch is applied has not changed on any system.

## [4.45.0] - 2026-12-26

Odin can work on a Windows PC over SSH. Linux and macOS hosts and Odin's own machine are reached exactly as before. No
settings change or migration is needed.

### Added
- **Windows PCs as remote hosts:** System → Hosts has a third operating system, **Windows**. The PC needs Windows' own
  OpenSSH Server and Python 3.9 or newer; Odin installs nothing there. The page shows the command that installs Odin's key,
  and the connection test says whether Python was found.
  - **Tools:** commands, scripts, background jobs, reading files and PDFs, patches, web and validation checks, posting files,
    and looking at images and recordings. Commands and scripts run in Windows PowerShell 5.1; scripts can also be Python,
    Node, Ruby or Perl.
  - **Stopping:** a command that is cancelled, runs out of time or loses its connection is ended together with what it
    started.
  - **Safety:** the command governor reads PowerShell for these hosts, with the same block settings and admin override.
  - **Without Python** only short commands and file reads work, and nothing can be stopped cleanly. The rest is refused with
    the command that installs Python.
  - Computer use, PowerShell 7 and WSL are not supported there. Details: `docs/managed-host-platforms.md`.

### Changed
- **`os: windows` in config.yml:** a host with this value typed in by hand was treated like Linux until now. It now gets
  PowerShell.

## [4.44.1] - 2026-12-25

The whole WebUI was checked for text that runs off its card, is cut off or is hard to read, at widths from a small phone
to a wide screen. No settings change or migration is needed.

### Changed
- **Opened details are complete:** Sessions, Audit, Traces and the test result of a skill cut long text after 500 to
  5,000 characters. They now show everything the page received, in a box that scrolls.
- **Config review:** the old and the new value of a text or number setting are shown in full, so two long values that
  begin alike can be told apart. Lists are still summed up, and passwords and keys stay hidden.
- **Names and numbers:** Health and Resources use plain names ("SSH Hosts", "Session Storage", "Full-text only"), sizes
  from 1,024 MB on are shown in GB, and totals that begin again when Odin starts say so. One item reads "1 run", not
  "1 runs", and the button "Del" on Schedules and Memory is now called "Delete".
- **Tools page:** `audio_library` and the computer, list and mail tools moved from "Other Tools" to their own groups.
- **`generate_audio`:** its description no longer recommends when to choose it.

### Fixed
- **Long text stays inside its card.** Names, links, commands and errors without spaces ran over the edge, across buttons
  or out of view on most pages, in confirmation dialogs and on the sign-in page. A user name no longer covers the
  control beside it.
- **Config in a short window:** the settings list had no height left at 1366 x 768 and little at 1440 x 900. It now keeps
  a usable height and the page scrolls. A long restart error no longer pushes the restart buttons out of reach.
- **Usage and Resources:** large totals lost their last digits, and numbers in neighbouring columns ran together. The
  table of models on Usage has the full width in windows under 1,536 px.
- **Dashboard:** activity without a tool name, such as a web request, was an empty line and now has a name. Long names
  wrap, and goals and errors show more than one line.
- **Tools, Skills, Knowledge and Discord:** a long name or an "unavailable" note pushed switches, buttons and counts out
  of the card or squeezed the text beside it to one word per line.
- **Chat on a phone:** the message box stayed one line high, so a longer message was cut. It now grows with the text, and
  Attach or Stop shares a row with the message box and Send.
- **Tables in a narrow window:** the buttons of Schedules, the last columns of Traces and the switches of the Tools table
  ran out of view to the right. Buttons now wrap, names and time zones break after "_" and "/", and far less has to be
  scrolled. An error in the run history of a schedule is no longer cut short on the page.
- **Logs:** the activity timeline has readable times, and its bars start on one line. Live Tail limits the space used by
  arguments. In narrow lists the summary gets up to two lines below the controls.
- **Section tabs:** in a narrow window the open tab could be out of sight. It now moves into view, and the edges fade
  while there are more tabs.
- **LLM Config:** the warning about the auxiliary model stood below the account, as if the account had a problem. It is
  now beside the model.
- **Smaller things:** calendar buttons are visible, disabled switches no longer show a checkbox on top, button labels are
  centered, focus rings are no longer cut off, a field hint that doesn't fit ends with "…", attachment names show their
  ending, white text in chat has more contrast, and very small labels are larger.

## [4.44.0] - 2026-12-25

Odin can make sound: music, ambience, effects and speech, with the ChatGPT login he already uses. No migration is needed.

### Added
- **Sound (`generate_audio`, `audio_library`):** OpenAI Sound as two tools. Odin describes what to hear and posts the
  finished file, up to 180 seconds a clip: music without singing, ambience, sound effects and speech. It uses the ChatGPT
  login of the chat, so there is no key to add; OpenAI's limits for Sound on that plan apply. Both tools are there while a
  ChatGPT login is connected, whichever provider the chat model comes from, and each can be switched off on the Tools page
  like any other.
  - **Longer clips:** an earlier clip can be continued, spoken ones in the same voice. The result is one file with the old
    and the new part.
  - **Voices:** about 200 ready-made ones, found by describing them ("calm older man"), or a new one made from a
    description. A new voice stays in the ChatGPT account and cannot be deleted from Odin.
  - **Parts for a mix or a video** can be saved without posting them. Every clip is kept for 30 days in the folder `sound`
    of the local workspace.
  - **Loudness:** clips are raised to a normal volume, since OpenAI's speech and quiet sounds arrive very quiet.
  - **Large files:** a WAV over the chat's limit (about 54 seconds on Discord) is posted as an MP3. That needs FFmpeg 6.1
    or newer and bubblewrap, as voice notes do; without them Odin names the saved file.
  - An order OpenAI accepted is never sent a second time automatically: a scheduled run that ordered something is not
    started again by a retry, an edit or a restart. If posting fails, the clip can be fetched again.
  - OpenAI has no public interface for this. Odin uses the one of ChatGPT's own Sound plugin, which OpenAI can change.

### Upgrade notes
- If a ChatGPT login is connected, Odin has the two new tools right after the update.
- `generate_audio` and `audio_library` are now names of built-in tools, also without a ChatGPT login or while they are
  switched off. If you have a skill of your own with one of these names, rename it: it no longer loads.
- `numpy` is now named as a dependency. It was already installed with every Odin, through `fastembed`.

## [4.43.0] - 2026-12-24

Twelve issues: reminders that arrive in web chats, files and live progress there, mail passwords on the Config page, and
saves that keep your comments in `config.yml`. No settings change or migration is needed.

### Added
- **Mail passwords in the WebUI:** System > Config > Email can save the passwords for reading (IMAP) and sending (SMTP), and
  test the login with the password you typed or the stored one. A test only logs in; no mail is read or sent. A blank field
  keeps the stored password, and a saved one is never shown. Saving replaces a variable such as `${MAIL_PASSWORD}` in
  `config.yml` with the password itself, and if the file was open to every account on the machine, only its owner can read
  it afterwards. The mail tools use the password after a restart. The new admin routes are
  `PUT /api/config/email/password` and `POST /api/config/email/test` (#932).

### Changed
- **Variables in `config.yml`:** a text setting now gets exactly the text of its variable. A password such as `@home2024`,
  `123456` or `a: b` no longer stops Odin from starting, and `one #two` or `a\b` no longer arrives as something else.
  Text such as `0123` or `yes` stays as it is written. The line break at the end of a value is left out, as is a pair of
  quotes around an unquoted one. Numbers, switches and lists from variables work as before (#928).
- **Lists:** everybody can have a private list next to a shared one with the same name. A name means your own list first and
  then the shared one, and the owner `shared_only` means the shared one. One person's private list used to block its name
  for everyone else (#903).

### Fixed
- **Reminders and other schedules made in a web chat** (WebUI Chat or `POST /api/chat`) arrive in that chat, live and in its
  history, also after a restart. Checks, workflows with their files, digests and the message after three failures arrive too.
  They used to be confirmed and then lost, and could not be made at all while Discord was offline. A schedule runs with the
  tools and hosts its user had when it was made or last changed, minus what the user has lost since, and stops when that
  user has no API token left that may schedule. A step without a host stays on the default host of that time. Any admin can
  pause, resume, run and delete it; only the person whose chat it is can change what it does, when it runs or where it
  posts. `report_format` needs Discord and is refused in a web chat, and `/api/execute` refuses to schedule posts, since
  nothing can arrive there later. Recurring schedules made in web chats before the update start to arrive; one-time ones
  whose time has passed are paused with a note and run again once they get a new time (#933).
- **Files in web chats:** what a loop or a background task sends after the chat has answered now arrives with its files,
  such as the full report of a long task, a generated image or `post_file`. Up to 25 MB a file, kept with the chat, for its
  owner only. They used to be refused or only named, and still are on a server without a login. The progress of a
  background task moves on instead of staying at its first step (#921).
- **`list_schedules`** shows the waiting retry of a failed run before the next regular run (#922).
- **Comments in `config.yml`:** a save that changes, shortens or removes a list, a host, a server or a time limit keeps the
  comments around it and the way the file is written. The comments after such a list used to disappear. Files with YAML
  references (`&name`, `*name`) are saved as before (#927).
- **Long Discord replies:** a code block inside a numbered step or a quote stays a code block where the reply is split, and
  one-line blocks are no longer repeated or broken (#888).
- **Checks behind a login banner:** `validate_action` judges only what the check itself prints. On hosts with a login
  banner or a login text, healthy checks could fail, and `log_present` could pass without a match (#919).
- **Background processes** start on hosts whose login banner has no line break at its end, and file reads, `apply_patch`
  and the warning about a stale branch are no longer disturbed by login texts (#920).
- **Computer use on X11:** Odin can list and switch windows and open apps when no window has the keyboard, for example
  before the first window opens or after the last one closes. Minimized windows are still not listed (#926).
- **Computer use on X11:** when the keyboard library is missing, Odin is told which package to install instead of only
  `backend_refused`. He can still look and click (#929).

## [4.42.0] - 2026-12-24

Twelve issues: HTML mail as text, mail in every language, port 465, channels by name, and recurring schedules in your
own time zone. No settings change or migration is needed.

### Changed
- **Time zones on the Schedules page:** a new recurring schedule now runs on your browser's time zone unless you
  choose another one. The page used to create them on UTC without saying so. Clear the new field to keep UTC. Validate
  lists the next runs on that clock, and the list shows the zone of every recurring schedule. Existing schedules stay
  on the zone they have, and `POST /api/schedules` still uses UTC when no `cron_timezone` is given (#870).
- **HTML mail:** When a message has no readable plain-text version, `email_read` converts the HTML to text before
  applying the length limit. Pictures with descriptions show those descriptions, text inputs show their values and
  checkboxes show whether they are checked. Some tags stay to keep numbers apart, preserve numbered choices and show
  where table cells are empty or span several columns. Quotes and crossed-out text are marked, as in `<s>$20</s> $10`.
  Text that a style may hide stays in the message, marked like `<hidden?>-</hidden?>$42`. The first line reports the
  conversion and counts web, email and phone links. With `links: true`, Odin lists up to 100 addresses instead and
  prefers a label that isn't hidden or crossed out when an address repeats. If there is no text to show, Odin returns
  the HTML (#910).
- **Channels by name:** `read_channel` accepts a channel's mention or its name on the same server, besides its number.
  It looks through the channels Odin can read: first the text channels, then voice channels, stages and threads
  together. When no channel has the name, or several do, it still reads the current channel, but now says so. The
  current channel is never passed over for another one with its name (#892).
- **Polls** can stay open for up to 32 days, which is Discord's limit. More than 7 days used to be cut to 7 without a
  word. More than 32 days, or a part of an hour, is now refused. The answer says when the poll closes (#899).
- **MCP servers that Odin starts himself (stdio)** get 60 seconds to start instead of 20, so one that Docker, `uvx` or
  `npx` downloads first can connect at the first attempt. A server that never answers is reported after 60 seconds.
  Servers over HTTP keep 20 seconds (#913).
- **API tokens and MCP tools:** each call of an MCP tool is checked against the tools the token allows at that moment,
  as for other tools. Agents could use MCP tools that were not on the list, and running work kept them after the token
  was changed or deleted. Agents and loops started in the WebUI therefore lose their MCP tools when that login ends,
  as they already lost the others. Work started in Discord has no token and is not affected (#930).
- **Loops that end in failure** say so. After its last run a loop posts that all its runs, or the last one, failed,
  with the reason, and has the status `error` if none succeeded. It used to post "completed". An answer that was cut
  off stays out of that message, and out of the one after five failures in a row, which used to post it (#925).
- **Silent loops** no longer post that they run less often after three equal results. They still post when they end
  (#869).

### Fixed
- **Mail in every language:** `email_search` finds words with letters such as "ü" or "é", and folders with such
  letters or an "&" in their name can be opened. In mail that Odin sends, a recipient's name with such letters no
  longer hides the address from the receiver's mail program (#908).
- **Attachments:** `email_search` and `email_list_recent` mark the mails that have attachments. The mark was missing on
  nearly all of them (#909).
- **Mail servers on port 465** work. Sending waited there until the time limit and then failed (#911).
- **Paused turns on custom endpoints** resume when their context had been shortened and the endpoint uses a reasoning
  setting. They were refused, and their work was lost. Turns already paused by an older version resume too (#924).
- **Cron preview:** an expression that never runs, such as 30 February, is answered as not valid instead of with
  HTTP 500. `POST /api/schedules/validate-cron` accepts `cron_timezone` (#870).
- **Cron expressions that end,** with years in the seventh field, also run on their last date and then stop. In UTC and
  in time zones behind it, that run never started. In zones ahead of it, one more was planned at a wrong hour. Both
  wrote an error to the log about every second. If that wrong run is already planned when you update, it still
  happens, once (#870).

## [4.41.1] - 2026-12-23

Three fixes, and background tasks now keep to the tools an API token allows. No settings change or migration is needed.

### Changed
- **Background tasks and API tokens:** a token can be limited to certain tools. Just before each step of a background
  task runs, it is now checked against the tools the original request was allowed and against those the token allows at
  that moment. Taking a tool away counts from the next step on. Adding one does not widen a task that is already
  running. Steps with `search_knowledge`, `list_knowledge`, `ingest_document` or `bulk_ingest_knowledge` used to run
  without this check, and so did MCP tools with models of any provider other than Codex. A step that uses
  `invoke_skill` now needs `invoke_skill` itself on the token's list, as in chat, and not only the skill (#923).
- **Deleted tokens and ended WebUI logins:** when one of these happens while a background task runs, the task's
  remaining MCP and knowledge steps are refused, as its other steps already were. Changing what a token may do also
  ends its WebUI logins, as before. Tasks started in Discord have no token and are not affected (#923).
- **Unknown tools in background tasks:** with a Codex model, a task that names a tool that does not exist is refused
  before it starts, even if that step has no input. The steps before it used to run first (#923).
- **`validate_action`:** http and port checks keep their time limit, but the command that runs such a check now gets
  two more seconds to report its result (#923).

### Fixed
- **Skills and MCP tools in background tasks** work with Codex models again. A step that named one directly failed with
  "selects unknown tool" since 4.9.0, and a step with `invoke_skill` since 4.11.0. The messages and files that skills
  post from background tasks, new in 4.41.0, therefore never came with a Codex model. Now they do. In a WebUI or API
  chat, a file goes with the reply while that is still in progress. After that, the chat gets a note that names the
  file (#923).
- **Port checks:** a port on a host that never answers is a failed check ("port closed") again. Since 4.39.0 it was
  reported as an error without a result. An http check of such a host now names the timeout. It used to complain about
  an unexpected status (#923).
- **Outgoing webhooks:** `PUT /api/outbound-webhooks/{id}` can change a webhook's events again after another setting
  has been saved. It answered 503 when the dashes of the event list lined up with `events:` in the configuration file,
  as an ordinary settings save writes them (#923).

## [4.41.0] - 2026-12-22

Fixes for 25 issues, built by Claude and Odin together and cross-reviewed. Thank you to @jay23606, whose pull
request #907 fixed #906 and is part of this release. No settings change or migration is needed. If you keep your own
skills, read the upgrade notes.

### Upgrade notes
- **Your own skills:** `http_get` and `http_post` return more kinds of files as `bytes` now (see Changed). Check
  skills that download a file, or get one as the answer to an upload, and then treat it as text.
- **Skills kept in another folder:** saving a skill now replaces its file instead of writing into it. If a skill is a
  link to a file elsewhere, Odin needs permission to create files in that folder. In a container, mount the skills
  folder, not a single skill file.

### Changed
- **Times in words:** "friday evening" and "friday after 5pm" are refused with an example. They silently became 9:00
  in the morning. "friday night at 9:00" is 21:00: after "night at", 6 to 11 without am or pm is evening, and 12 to 5
  needs am, pm or another day part ("5:30 in the evening"). "friday" and "friday morning" are still 9:00, also when
  the reminder's own text holds a number ("friday about 15-minute backups"). So is looser wording such as "friday
  after lunch": give a clock time where it matters (#886).
- **History times:** `search_history` and the Recent Actions list show UTC instead of the host's local time.
  `search_audit` already used UTC. All three now say so, and so does the description of the audit `date` filter
  (#893).
- **Schedule retries:** every new run has all of its retries, also one started by hand or by a webhook. A run that
  used them up left later failing runs with none until a success or a reset. Failures in a row still count towards
  alerts (#885).
- **Skills and files:** a skill's `http_get` and `http_post` return files such as audio, PDFs, archives and Office
  documents as `bytes`, ready for `post_file`, instead of as damaged text. `http_get` already did so for images and
  videos; `http_post` now does for the ones that are not text. JSON is still parsed, and text is still text (#915).
- **Saving a skill:** changes made in the WebUI and through its API, settings included, wait for each other. While
  chat is changing the same skill they are refused (HTTP 409), and the other way round; a refused change does nothing.
  New code replaces the skill's file only after it has loaded, so an export, the WebUI or a restart never gets code
  that was refused (#863).
- **PDF pages:** `analyze_pdf` says when a page does not exist, a range starts after the last page, or a range is not
  valid. It used to return the whole document, or to claim that there was no text. A range that starts inside the
  document and runs past its end still stops at the last page (#902).
- **Changed host keys:** a connection test recognizes ssh's warning about a changed host key behind the frame ssh
  prints around it, which used to hide it. An active host is then marked "mismatch" and not used until a test passes
  (#916).
- `run_script` names its temporary files `/tmp/<name>.<random>.<ext>` (#900).

### Added
- **Page links:** with `links: true`, `fetch_url` and `browser_read_page` list up to 100 different web addresses after
  the text, each with its link text. Relative links become full addresses. With a selector, `browser_read_page` lists
  only the links inside it. A long list is cut, and says how many are missing (#770).
- **Schedules say when they run:** `schedule_task` and `update_schedule` answer with the next run where there is one,
  for cron also on the schedule's own clock. A waiting retry is named first. A one-time run or a retry that is already
  under way is called that, and so is a paused schedule (#887).

### Fixed
- **Long turns:** when Odin had to shorten a very long step that held `search_history` or `search_knowledge` results,
  the turn could end with an error instead of an answer (#917).
- **Files from skills:** in Discord loops, schedules and agents, a file a skill posts is sent at once instead of
  waiting for the next chat reply. Background tasks deliver a skill's messages and files, which they used to drop.
  Secrets are scrubbed from captions. In a WebUI chat, a loop's or task's file goes with the reply while the turn that
  started it is running; after that the chat gets the caption, if there is one, and a note that names the file and
  says it was not delivered (#894). An exported skill reaches a WebUI or API reply (#895).
- **More than 10 files with one Discord reply**, such as eleven exported skills, arrive in several messages. Discord
  refuses more than 10 per message, and the reply used to be lost with them (#894).
- **Forwarded Discord messages** are answered: their text, embeds and images are quoted like a replied-to message, and
  other files are listed with their links. Where Odin has to be mentioned, a mention inside the forward does not
  count. `read_channel` shows forwarded content too (#897).
- **Attachments:** text files in UTF-16 or UTF-32 with a byte-order mark, and in Windows-1252, are readable, and the
  note names the encoding (#889). A TypeScript file is no longer taken for a video (#890). An image, PDF or archive
  over its size limit is saved for the file tools, and the note says which limit it passed (#891).
- **PDFs:** `analyze_pdf` reads page lists such as `1,3,5` and open ranges such as `4-` (#902). Everything that reads
  PDFs uses PyMuPDF's current name and still works with older versions that only have `fitz` (#898).
- **Web pages:** `fetch_url` says what a file is instead of returning its bytes as text, and suggests a tool that
  reads it if the person asking may use one (#905). When the server names no encoding, the one a page declares near
  the start of its HTML is used, but text that is valid UTF-8 normally stays UTF-8 (#904). The browser tools keep all
  cookies of a page's answer, so forms that need two cookies work (#901).
- **MCP:** servers that answer the first request with a 4xx of their own, such as mcp-go and the Rust SDK, connect. An
  answer about login or rate limits still ends the attempt (#912). A result that a server sends both as text and as
  data, as Python servers do, is shown once; both stay when they do not say the same (#914).
- **Hosts:** a host with a login banner passes the connection test, a failed test says why, and `apply_patch` and raw
  reads work behind a banner. With connection reuse off, a raw read still needs the banner to end with a line break
  (#916).
- **Commands:** a local `run_command` or `run_script` that asks a question gets end-of-file, not the terminal Odin was
  started from (#906, from #907). `run_script` keeps the script's file extension, so Node runs `import` and top-level
  `await`; where Node does not detect modules itself, give the script a name ending in `.mjs`, such as `script.mjs`
  (#900).
- **Agents:** a message to an agent that has ended says that it was not delivered. That answer and the one for an
  unknown agent ID say what to do instead (#771; continuing an ended agent is not part of this release).
- **WebUI:** saving a skill no longer holds up everything else while its packages install (#863).

## [4.40.0] - 2026-12-21

One-click updates for git checkouts and Debian package installs, with update guidance for Docker and other
installs. Git-checkout updates are hardened (#862, and the update half of #863). Built by Claude; Odin reviewed two
rounds and wrote the third.

### Upgrade notes
- **`.deb` installs:** upgrade to 4.40.0 once by hand (`sudo apt install ./odin_4.40.0_amd64.deb`); after that the
  Update button installs new releases. Turn it off with `sudo systemctl disable --now odin-update.path`; later
  upgrades keep that choice. If your install restricts the `odin` account's sudo, turn it off: the package's install
  script runs Odin's own Python environment as root, as every manual upgrade does (`SECURITY.md`).
- **Git checkouts:** updates before 4.40.0 could leave `config.yml` readable by every local user (#862), and the
  update to 4.40.0 itself still runs the old updater. Afterwards check it with `stat -Lc %a config.yml`, run
  `chmod 600 config.yml` if it is not 600, and rotate the tokens in it if other local accounts could have read it.
  4.40.0 keeps the mode it finds; it does not tighten one an earlier update loosened.
- The package job installs nothing when it cannot download and verify the running version's package first (its
  rollback copy); try again later, or update by hand.

### Added
- **One-click updates on `.deb` installs.** Odin writes a request naming one release version; the package's
  `odin-update.path` starts `odin-update.service`, a root job outside `odin.service` (`/usr/libexec/odin-update`,
  standard library only). It downloads the requested release's package and the running version's package from this
  repository's GitHub releases, checks each against GitHub's published SHA-256 and the package's own name, version and
  architecture, installs the update with apt (waiting for its lock), and, when Odin was running, checks for 30
  seconds that his service stays up. If the install fails or the service does not stay up, it tries to reinstall the
  previous version under the dpkg frontend lock (waiting up to ten minutes for it) and start Odin again if he was
  running before. It refuses that rollback when the installed package no longer matches the attempted update, and a
  rollback can itself fail; it reinstalls Odin's package only, not dependencies apt changed. Its log is in
  `journalctl -u odin-update`.
- **Update progress:** `GET /api/update/status`, bringing the REST API to 236 routes. The Update page follows its
  own update through the restart (also while a proxy answers 502, 503 or 504), reloads into the new version, or shows
  why it failed, with the install's last log lines when there are any and the manual commands. It stops waiting
  after 20 minutes without news of that update, asks you to sign in again if your session ended, and keeps showing a
  failed, interrupted or rolled-back update for 24 hours. Docker installs get the host commands instead of a button;
  other installs get the release link and install guidance.
- **Startup recovery for git checkouts:** if Odin is stopped in the middle of an update, the next start moves
  `config.yml` and `.env` back into place (recorded in `data/update-recovery.json`, under a lock the updater holds).

### Changed
- The update check reads GitHub's public release API directly; it no longer needs a logged-in GitHub CLI. GitHub
  allows 60 such requests an hour per IP address, so answers are kept for five minutes; **Check for updates** and
  applying the latest release ask again. Versions are compared numerically.
- `POST /api/update/apply`: an accepted request returns 202 with a `request_id` without waiting for the installation
  (it held the request for the whole git update, and refused every package install). Progress comes from
  `/api/update/status`. When Odin can neither confirm that the package job took a request nor withdraw it, it still
  answers 202 with the id and the page follows its status.
- Git updates install only a release newer than the checkout's own version (an unreadable version is refused), one
  at a time, also while a restart is pending. Staged changes, unexpected tracked modifications and a missing local
  `master` are refused, and the update stops if the starting refs change during the fetch. On failure it tries to
  return `HEAD`, the branch you were on and `master` to where they were, and refuses rather than overwrite work done
  in between; `master` moves back only if nothing else moved it.

### Fixed
- **#862:** a git update rewrote `config.yml` with the template's mode (0644), exposing its secrets, and failed
  whenever a release changed the template under a skip-worktree `config.yml`. The operator's files are now moved
  aside while git works and moved back afterwards, keeping their contents, permissions and symlinks, also in a
  rollback. Their skip-worktree flag is restored too; if the git index is locked, that is retried at the next start
  (until it succeeds, another update is refused).
- **#863 (update half):** git and pip ran on the event loop, freezing Discord and the WebUI for up to two minutes
  during an update; they now run in worker threads. Bytecode cleanup no longer enters `.venv`, `.git` or `data`.

## [4.39.0] - 2026-12-21

Fixes for 17 problems found by a codebase audit: results Odin or an operator would act on wrongly, small gaps in his
own tools, and WebUI pages that read the wrong fields. Built by Claude with Odin reviewing; Odin wrote the final
round of the Unicode delivery fix.

### Fixed
- **Reminder times with a day part.** `parse_time` read "Friday evening at 9:00" as 9 AM. A morning, afternoon or
  evening word right before a weekday's "at" now keeps its meaning (21:00), "friday afternoon at 3" parses, and a
  day part that contradicts its clock ("Friday morning at 9pm") is refused.
- **A lone UTF-16 surrogate no longer crashes a tool call.** A JavaScript string cut mid-emoji in any tool's output
  (MCP results were fixed in 4.32.0) crashed output delivery. It is now escaped as text. Valid output is checked
  with a scan that copies nothing; malformed output gets a byte-accurate storage preflight, in bounded chunks, before
  any full-size replacement; escaping that pushes a result past the inline budget needs retrieval authorization
  before it is retained; and failure details are escaped too.
- **validate_action no longer reports a check that never ran as failed.** A full bulkhead or an unreachable
  transport gave port, service and HTTP checks the status `fail`; they now get `error`, as command checks already
  did. A port verdict comes from the probe's own OPEN/CLOSED marker line, and "port closed" no longer carries the
  wrapper's exit code.
- **manage_list refusals settle as failures** (missing list name, no items, access denied, unknown action, remove
  or mark on a list that doesn't exist, a corrupt store on mutation), so audits, background tasks and scheduled
  workflows see them. Show and clear on a list that doesn't exist still succeed.
- **A mistyped poll cursor** on a process that exists now says the cursor is invalid instead of "No process with PID
  N."
- **Finished jobs stop counting uptime** in the poll header, the process list and `/api/processes`. A settled
  remote job's run time is measured by its own supervisor on one clock. The process list keeps one row per job (line
  breaks collapsed, a cut marked with "…").
- **The wait-loop check covers remote jobs.** Remote jobs (negative handles) were never recognized, so a tight
  polling loop on a frozen remote job was never nudged or stopped. Such loops now get the same handling as for local
  jobs (the check stops the polling loop, never the job), including the bounded permission for slow polls.
- **IMAP readers report a folder the server refuses** by name, with the server's reason (redacted like other IMAP
  errors), instead of a later "illegal in state AUTH" error. Folder names are quoted correctly and line breaks are
  refused.
- **API tokens:** `allowed_hosts: null` sent with a new default host is accepted as unrestricted (it was treated as
  "omitted" and refused), and a token's default host is checked against its hosts whenever either host field
  changes, under the store lock, so neither one request nor two queued ones can leave the default outside them.
  Unrelated edits leave older records as they are. A refused update revokes no session.
- **WebUI:**
  - Audit Log shows each entry's stored result summary or detail, its host and user name, and the method and path
    of web actions.
  - Trace Viewer shows tool results as text, named after their tool call.
  - API Tokens clears the default host when it leaves the token's hosts, so "No host access" saves.
  - Discord Channels: inherited require-mention and respond-to-bots toggles follow a global save.
  - Memory: the scope hint shows `user_<id>`, the form Odin reads.
  - Processes: long commands wrap inside their card.
  - The skill test reports failures the way a real call settles them: a denied run is an error, and a healthy
    output that starts with "Skill '" is not.

### Added
- `list_schedules` shows the zone each cron schedule runs in and, when the schedule has a zone and a readable
  timestamp with an offset, its next run on that clock beside the stored UTC time.
- `fetch_url` says when no readable text was extracted from an HTML page (it may need JavaScript; try
  `browser_read_page`) instead of returning an empty success.

### Changed
- validate_action: a check whose probe never ran, and port output without a marker, now has the status `error`,
  not `fail`. The bundle's verdict still follows its existing rules.
- parse_time refuses a lowercase single-word IANA city name before "time" ("tokyo time"), as it already refused
  the capitalized form. Other lowercase places ("boston time", "los angeles time") still use the default zone.
- A short ranked result (from search_history and similar tools) that was flagged for recovery although every match
  appears in its text is now returned inline to a caller without `get_tool_output`, instead of refused; nothing is
  retained and no cursor is issued.
- manage_list refusals and denied skill tests now count as failures.
- Remote jobs started by this release record their measured duration. For jobs started by an older supervisor,
  the run time falls back to the timestamps available, which can be wrong after a restart restored the job (0 s for
  an unfinished restored record).

## [4.38.0] - 2026-12-19

Computer use, tested task by task on a real four-monitor X11 desktop (Krita, LibreOffice Calc, Firefox, Inkscape,
xed, nemo, Calculator and their dialogs) and rebuilt wherever it failed. Built by Odin and Claude together on a fast
deploy-and-test loop, then tested and reviewed. On a battery of twelve everyday tasks, 4.37.0 finished seven; this
release finishes all twelve, most of them faster (a Krita painting in 7:55 instead of 9:23 with no stopped batches
instead of three, an Inkscape drawing in 1:00 instead of 2:18, a file-manager search in 0:45 instead of 1:20).

### Fixed
- **Apps with non-Latin-1 window titles are no longer out of reach.** LibreOffice, Firefox, GIMP, GTK "Save As…"
  dialogs and some Krita dialogs store their legacy X11 title as COMPOUND_TEXT (an em dash, an en dash or "…" is
  enough), and computer use refused all input to them with `application_scope_unavailable`. A title is provenance,
  not authority: an undecodable legacy title no longer removes an application from scope. Process, window and
  ownership checks are unchanged.
- **Closing a window is verified.** Closing an app's last window reported `window_gone` as unavailable because
  focus moved to another application; a verified close now satisfies `window_gone` and is not "recovered".
- **Saving or confirming in a dialog** that then closes back to its own parent window satisfies the requested
  effect instead of `unexpected_dialog_transition`.
- **Slow repaints and closes are waited for.** After an action, a check that sees no change yet resamples (read
  only, no input) for up to 450 ms, and a newly opened dialog settles for up to 800 ms, before reporting.
- **Drags are judged by whether the screen changed**, not like paint strokes: drawing a shape with a tool,
  rubber-band selection and moving items no longer stop a batch with `requested_mark_requires_visual_inspection`.
  Brush strokes keep their stroke checks.
- **Dragging items inside an app works**: the drag icon a GTK or Qt app shows under the pointer no longer
  interrupts the drag with `pointer_scope_changed`. A drag into a different application is still refused.
- **A window's own title-bar buttons** (close, minimize, maximize) can be clicked; other window-manager chrome and
  other applications stay out of reach.
- **`window_gone` means gone.** Only the target window itself being unmapped or destroyed counts; a window that
  merely moved to another workspace does not.
- **A visible submenu is usable.** A submenu already open on hover reports `menu_visible` with the returned view
  instead of a failed `menu_appeared`.
- **Batches stop less often for their own redraws.** When an earlier step of the same plan only redraws around an
  unchanged control (a selection highlight, a fill indicator), the next click continues. A moved, replaced,
  disabled or password target still stops the plan.

### Added
- **Readable screenshots.** Frames are reduced with an area (BOX) filter instead of nearest-pixel sampling, so menu
  text and thin lines arrive intact, and rendering a 2560x1440 frame takes about 20 ms instead of about 300 ms.
- **Zoom in.** `computer_observe` `detail` recaptures a rectangle of the current view, or the focused window, at
  native resolution, and returns the arguments to go back to the overview.
- **`image_detail`** on `computer_observe`: `auto` (default, the request is unchanged) or `high` for one
  observation. At the current frame size both measured the same input tokens.
- **Window map and app switching.** Start and observe list the visible eligible windows;
  `computer_act operation=activate_window` switches to one through the window manager, with a fresh focus proof and
  the new view, also when the desktop or a panel has focus. The interior-click `focus` stays as a fallback.
- **`open_app`** launches an installed desktop application (a visible, trusted system registration) as the desktop
  session's user, with no shell and nothing from the model but the desktop ID, then waits for its window. Never
  launched twice for one action. `computer.open_app_allowlist`: `["*"]` (default), exact desktop IDs, or `[]` to
  turn launching off. A launched app runs in its own unit under the desktop user's session manager, so restarting
  Odin never closes it.
- **Faster actions.** One session-scoped, revocable read worker replaces a new process per screenshot, and a
  confirmed input release is reported even when an optional effect check runs out of time.
- **Better stop reports.** A stopped batch names the blocked step, its anchor and how much changed; every result
  carries one actionable next step; receipts include capture sub-timings.

### Changed
- **WebUI Computer tab, redesigned**: whether computer use is on and can act, the running session (app, who, how
  long) with Pause and Stop, one on/off switch, desktop setup, and recovery/export tools under Advanced. Every
  control and confirmation it had is still there; Stop now always sends its request for the selected session, even
  while a Pause is pending.
- Upgrade notes: on attached X11, `open_app` is available as soon as computer use is enabled; set
  `computer.open_app_allowlist: []` to turn launching off. Delivered frames now use the BOX raster, so frames from
  this version are not pixel-identical to earlier ones (coordinates map exactly as before).

## [4.37.0] - 2026-12-17

Every open bug report fixed in one release (33 issues), built by Claude and Odin together and cross-reviewed,
including three community pull requests. Thank you to @mikeyerke (#831) and @baoxiaohanly-cmd (#824, #827): their
commits are part of this release, with follow-up fixes on top.

### Changed
- **More failed calls now count as failures.** A refused or failed `web_search` (the search engine's bot check,
  another HTTP error, a network failure), a failed browser click, fill, submit or script, a refused skill create,
  edit, delete, enable or disable, an unsuccessful skill status or export, and a failed background knowledge import
  (bad items included) settle as failed calls: audit, the recent-actions line and `on_failure: abort` see them
  (#764, #808, #809). The model reads the same text, with the usual error prefix; a bot-check refusal says an
  immediate retry will not help. A form submit whose Enter press fails, or a click or submit whose page cannot be
  read afterwards, is recorded as an unknown outcome, since it may have acted. A refused search is not retried,
  while a search whose connection drops may now be retried once automatically; browser and skill actions never are.
  Upgrade notes: a `delegate_task` or scheduled workflow step that fails this way now stops the run unless the step
  says `on_failure: continue` (delegated tasks cannot run browser actions at all). A schedule's retries do not
  replay a run stopped by such a failure; the schedule runs again at its next regular time. A run stopped by any
  other step's failure is replayed whole, as before. A workflow step with an unknown outcome always stops the run,
  even with `on_failure: continue`, is never replayed, and is reported in the channel when it can be.
- `validate_action`: a command check whose command never produced a result (a full bulkhead, a lost SSH
  connection, SSH's own exit 255) or timed out reports `error`, never `pass`; a timed-out command check reports
  `error` instead of `fail` (#803).
- `parse_time` honors `UTC±H`, `UTC±HH:MM`, `GMT±…` and bare `±HH:MM` offsets, reads "tomorrow" in that zone, and
  rejects zone names it does not support ("Pacific Time", "India Standard Time", "Australian Eastern Time", a lone
  "Pacific"), a misspelled IANA name and two zones it recognizes in one expression, instead of quietly using the
  bot's timezone.
  In front of a UTC offset or an alias with "time" ("ET time", "UTC time") the time is read strictly: anything the
  time grammar does not use there (a place, a zone, a second offset) is refused, not dropped.
  Phrases that name no zone keep their meaning ("in 2 hours time", "at the same time", "9am local time") (#804,
  from #831).
- `manage_list`: an exact item name (case-insensitive, Unicode-folded) wins; a partial name must identify one item,
  or one item still left to change; otherwise the reply lists the candidates and that name changes nothing (other
  names in the same request still apply) (#805, from #827).
- `search_audit` lists web actions and schedule events separately from tool calls, with their recorded outcome
  (#819).
- Learned page and `PUT`/`DELETE /api/learned/{key}`: an entry is selected by key and owner (`?user_id=` or
  `?shared=1`); a key-only request matching several entries returns HTTP 409 and changes nothing (#817).
- Discord delivery no longer resends a reply after an HTTP error: discord.py has already retried it, and the
  message may exist. Connection failures and the deleted-reply fallback are unchanged (#838).

### Added
- **WebUI chat reply files survive a refresh**, another tab or a new sign-in: files a reply carried (post_file,
  generated files and images, screenshots) are kept with the stored reply and fetched by the chat's owner only
  (`GET /api/sessions/{channel_id}/files/{file_id}`). Limits: 25 MiB a file, 16 files or 100 MiB a reply, 256 MiB
  an owner, 1 GiB and 4,096 files in all (the files stored first go first); cleared with the chat. File bytes never
  enter the model's history (#740).

### Fixed
- Files in web chats: `post_file`, `generate_file`, `generate_image` and `browser_screenshot` refuse instead of
  reporting "Posted" when the chat can no longer receive files; an image generated for such a chat is reported as
  generated but not delivered, without a prompt to regenerate (#736).
- Page text from `fetch_url`: a page that leaves out `</head>` no longer comes back empty, table cells are
  separated (`1 234`, not `1234`), and `browser_read_table` escapes pipes and line breaks inside cells (#806, from
  #824).
- Workflows and scheduled checks read a previous step's complete output, not its shortened preview: conditions
  match lines in long output (an unavailable output is an error, not a false branch), and a multi-page report
  larger than the preview posts (#782, #815).
- Scheduler: Reset failures no longer runs a spent one-time schedule again (#814), and a one-time slot that passed
  while paused stays inert after resume whatever the schedule ran before (#818).
- OpenAI-compatible endpoints: a content refusal ends the turn at once with the usual refusal sentence when the
  reply is only a refusal, or when an error object or error event names it (flat or Responses-style); output the
  content filter cut off is shown as an incomplete reply and its calls are not run (#825).
- Context rescue: a rung that would resend the same request is skipped, and a turn can still resume after it
  (#826).
- Codex tool-call streams whose items contradict each other (a provider id at two positions or on two kinds of
  item, a message at a call's position, a final list that renames or moves a streamed item, a batch with an
  unfinished call and no final list) run nothing and are retried (#829).
- Agent settings: changing the agent model no longer applies another model's thinking mode, a dormant Auto-list
  effort, or a routing default instead of the configured effort (#813); a custom endpoint's own selection hint is
  shown instead of unconfirmed Codex text, and OpenRouter models no longer list a thinking setting (#798).
- Guest chat on a compatible primary model honors the configured reasoning choice (#785).
- LLM settings: switching a compatible endpoint's preset or URL is validated with the whole configuration before
  it is saved, so it cannot leave a config that fails at the next start (#811).
- Config saves: a save is checked the way the next start will load it (placeholder substitution, YAML parsing and
  the whole configuration's validation) and refused if it would fail or load differently; a
  `${VAR}` placeholder stays on disk while its substituted value takes effect at once. Removing an entry from a
  default map, an override written under a model alias, MCP server and webhook edits and the staged Discord setup
  are covered (#828).
- Discord: an auto-resumed turn that pauses again posts and stores the second notice (#848); a live Discord
  reattach first cancels and finishes in-flight auto-resume deliveries and buffered bot traffic, and a cancelled
  turn releases its presence slot (#839).
- WebUI: Personality → Save as preset stores the real default text, not the preview placeholder (#810); OpenRouter
  Quick-add curated keeps existing provider pins (#812); a refused skill save keeps the editor open with the reason
  (#809).
- Computer use: Wayland sequences accept `region_changed` (#789); a drag's region check keeps its verdict and a
  satisfied check continues the sequence (#820).
- `list_loops` marks a shortened goal with "…", cut at a word boundary where it can (#842).
- Debian: running `odin-server` by hand uses the same setup record as the systemd unit (#788).
- Docs: two config examples that failed validation, and statements about model/effort validation, upload expiry,
  computer sequences and the GitHub CLI prerequisite of the update check, now match the code (#822).

## [4.36.1] - 2026-12-16

### Fixed
- **Discord:** a server's six switches and Show channels pushed the page sideways on a phone and cut off Global
  defaults. On a phone, or in a window narrower than about 1,100 pixels, they now sit in a grid below the server name,
  and the channel table scrolls inside its own panel.
- **Sessions and Capabilities:** long names, user IDs and status labels could push actions off screen or clip them
  inside a card. Search, sorting, filters and actions now wrap, so you can read each entry and reach its controls.
- **Resources and Usage:** the last Resources tab could fall off a phone screen, and large token totals could lose
  their last digit. Tabs and totals now fit.
- **Logs and Operations:** on a phone, timeline labels were cut off and the Processes auto-refresh switch was too
  small for its slider. The timeline now scrolls inside its panel, and log controls, loop details and trace rows are
  easier to tap. Long commands, goals and errors now wrap in Live, Agents, Loops, Processes and Schedules. Long
  paths and tool names also fit in Audit and Traces.
- **Settings:** long model names no longer get squeezed between the allowlist buttons, and small controls in Config,
  Host Access, API Tokens, MCP Servers and LLM Config are easier to tap on a phone. Long links and text now wrap in
  Setup and the Personality preview. Long IDs, commands and errors no longer push Dashboard, Health, Hosts,
  Internals, Turn State, Computer or Update sideways.

Upgrade note: no configuration change is needed. On a wide screen the WebUI looks exactly as before.

## [4.36.0] - 2026-12-15

### Added
- **Auto-steer (opt-in): your follow-up joins your running turn.** With the new `discord.auto_steer` setting on, a
  message you send in a channel while Odin is still working on your request there goes into that turn at its next
  checkpoint, like `/steer`, instead of waiting to run as its own turn afterwards. It reaches him as a channel message
  that names you, not as an order, so he can answer it, use it or carry on, and one reply covers both. The intake
  rules still come first: with "Require @mention" on, a message that doesn't mention Odin is ignored as always.
  By default only the person whose turn is running is steered in; other messages wait for their own turn with their own
  permissions, as before. Bot and webhook messages, a bare `resume`/`continue`, and follow-ups past the per-turn
  limits (64 messages, 32,000 characters, 8 images or clips) keep their own turn. A follow-up that arrives after the
  turn's last checkpoint still runs once as its own turn; one the turn took in never runs twice. Follow-ups are saved
  to the conversation history in order and, with turn durability on, recorded under their own Discord message so a
  redelivered copy is refused. Turn it on in the WebUI's Discord page: Global defaults ("Steer follow-ups into a
  running turn"), a server's header row, or a channel's "Auto-steer" column; DMs use the global setting.
- **Auto-steer for everyone (opt-in sub-setting).** With `discord.auto_steer_everyone` also on ("…from everyone in
  the channel", or a server's or channel's "Everyone" switch), text messages from other people in the channel who
  may `/steer` the task (Odin admins, including those assigned that tier by default) go into the running turn
  too, marked as not from the requester. The task still runs as the person who started it. A message from someone
  else that carries an attachment or image, or arrives while the task is on its last allowed step, keeps its own
  turn, and so does a non-admin's.

Upgrade note: no configuration change is needed. The setting is off by default, and off means Odin behaves exactly as
before.

## [4.35.3] - 2026-12-15

### Changed
- **Live updates post notes more often.** With live updates on, Odin now adds a note when he starts each stage of the
  work (for example gathering information, making changes, checking results) and before a step that may take more
  than about 30 seconds, as well as for a verified finding or a change of plan. Several notes per task are normal; he
  still does not add one to every tool call, and he still respects a request for silence. Before, he noted only long
  steps, findings and changes of plan and skipped routine steps, so a long turn could show a single note. Nothing
  changes while live updates are off.

### Fixed
- **WebUI updates no longer depend on the language of git's messages.** Since 4.11.0, source installs rolled back
  with HTTP 500 before fetching the release if git translated the word "pathspec" in its error message (for
  example, in German, #844). The updater tried to reset `.env` even though git doesn't track it, then looked for
  that English word to decide whether to continue. It now checks git's exit code and file status instead. It still
  skips the reset for a `config.yml` marked skip-worktree (`git update-index --skip-worktree`).

Upgrade note: **Affected source installs need English messages for one last WebUI update** because the installed
updater runs the upgrade to 4.35.3. With systemd, put `Environment=LC_MESSAGES=C.UTF-8` under `[Service]` in a
temporary `odin.service` drop-in. If the service sets `LC_ALL`, add `UnsetEnvironment=LC_ALL` there too, since
it overrides `LC_MESSAGES`. Run `sudo systemctl daemon-reload` and `sudo systemctl restart odin`, then update
from the WebUI. Remove the drop-in and repeat the reload and restart to restore the original locale.

## [4.35.2] - 2026-12-14

### Changed
- **Live updates post notes without the `Update:` label.** Odin still starts each note with `Update: `, which marks a
  deliberate note so other text beside a tool call is never posted. The channel now shows the note as a plain
  sentence ("Checking the uptime now.") instead of "Update: Checking the uptime now.". Notes stay silent. Odin's own
  replies are posted exactly as written, including one that starts with `Update:`, and his conversation history keeps
  each note as he wrote it.

Upgrade note: no configuration change is needed.

## [4.35.1] - 2026-12-14

### Fixed
- **Agent and loop receipts mark a cut goal.** The receipts from `spawn_agent` and `start_loop` show the first 100
  characters of the goal. A longer goal used to stop mid-word, sometimes inside an unclosed code span, with nothing to
  show it was cut, so it could read as a broken instruction. It is now cut at a word boundary when one is near and ends
  with "…". The agent or loop still receives the whole goal, as before.

Upgrade note: no configuration change is needed.

## [4.35.0] - 2026-12-14

Odin can post short progress notes in Discord while he works. This is opt-in and off by default.

### Added
- **Live updates (opt-in).** When live updates are on for a channel, a Discord chat turn posts short one-line notes
  starting `Update: ` beside its tool calls, for a long step, a verified finding or a change of plan, so people can
  follow long work.
  - Notes are plain, silent channel messages that ping no one and show no link previews. The final reply still
    replies and notifies as before.
  - A note goes out once, when the first tool of its batch actually starts.
  - A note written before your newest `/steer`, or still queued when the turn ends, is dropped, so no note is posted
    after the final reply. `/steer` is still the way to redirect a running turn.
- **Where to turn it on.**
  - On the Discord page, "Post live updates while working" in Global defaults is the setting for DMs and the default
    for servers and channels without their own. Each server (its header row) and channel (the channel table) can
    override it either way.
  - In configuration it is `discord.live_updates` (default false).
  - Only Discord chat turns post notes. WebUI and API chats, loops, agents and schedules never do.
- While live updates are on for a turn, Odin's requests carry a short instruction about the notes. His saved prompt
  never changes, and turning live updates off pauses notes at once.
- Odin's log records content-free counts per turn: notes generated, dropped (with the reason), sent and confirmed.

### Changed
- **Discord page, Global defaults:** the switches sit beside their labels, and the allowed users, allowed channels
  and ignored bot ID rows are aligned in one compact grid.
- `GET /api/discord/guilds` reports each channel's `effective.live_updates`. The guild and channel config routes
  accept a boolean `live_updates`; any other value is a 400.

Upgrade note: no configuration change is needed. With live updates off (the default), Odin behaves exactly as
before.

## [4.34.0] - 2026-12-13

MCP servers with more tools: up to 256 per server and 512 across all MCP servers.

### Changed
- **Higher MCP publication ceilings.** In Capabilities > MCP, "Published tools per server" now accepts 1-256
  (was 1-128) and "Published tools across MCP" 1-512 (was 1-256). The defaults (40 and 40) and saved limits are
  unchanged. A server whose listing was refused before (more than 128 tools, 256 KiB of schemas or 32 pages) may
  now connect and publish within those limits, for example through its tool allowlist.
- **Discovery bounds scale with them.** A server may now list up to 256 tools (was 128), with up to 512 KiB of input
  schemas (was 256 KiB) over up to 64 pages (was 32). A listing past these bounds still fails as a whole, before any
  tool allowlist applies; a server over a publication limit is still blocked and publishes nothing, never a
  truncated subset.
- **Longer Codex stream lines.** Codex repeats the request's instructions and whole tool catalog in its first and
  last stream events, so those lines grow with the published catalog. The stream reader now accepts lines up to
  8 MiB (was 2 MiB). A longer line still ends the stream as a transport failure that is retried, and no tool call
  from that response runs. An event split across several data lines is bounded the same way, and to 16,384 lines.
- The MCP page and the setting descriptions now say that every published tool's schema is sent with every model
  request, so a large catalog can overflow the model's context window as well as exceed a provider's tool limit.

Upgrade note: no configuration change is needed.

## [4.33.0] - 2026-12-13

Odin can hear: voice notes and audio attachments in Discord and the WebUI, and a new `analyze_audio` tool for
recordings on hosts, at public links and in earlier uploads.

### Added
- **Voice notes and audio attachments.** When Codex is the active provider, Odin hears Discord voice messages and
  audio files attached in Discord or the WebUI. A voice note sent to Odin is a message he answers or acts on, under
  the same permissions and confirmations as typed text; a speaker's voice is never treated as identity. Other
  recordings are evidence for the request, never instructions. Video attachments are kept so Odin can extract their
  sound when asked; video frames are not sent. Attachments are still saved to disk exactly as before, so Odin can
  also convert, trim or move the files with his other tools.
- **`analyze_audio`** (read-only): listen to one recording with an optional question and time range, from an
  authorized managed host path (Linux or macOS hosts), a direct public HTTPS media URL, an upload clip from the chat,
  or a retained file entry. It reads WAV, MP3, M4A, audio WebM and Ogg/Opus directly, converts FLAC and AIFF,
  wraps raw PCM given its sample rate, and extracts a video's audio track on request. One call hears one window of
  up to 20 minutes (the service's limit) or 36 MiB; for a longer recording the receipt names the exact next offset
  and the source's SHA-256, and the next call continues from there and detects a changed file.
- **Model routing.** `gpt-6.3-astra` hears audio directly. Any other Codex model, as the main model or an agent,
  gets text from a separate, tool-free `gpt-6.3-astra` listening request on the same account pool; the selected
  model does not change. Compatible endpoints and Ollama never receive recordings, and the tool is hidden for them.
- Heard audio stays available to the model for the rest of its turn (tool steps and retries) while it fits the
  request's size and context limits (the oldest recording is dropped first), and is replaced by a receipt
  afterwards; a later turn re-listens with `analyze_audio` when it needs to.
- MCP tool results that carry audio are heard the same way; the original file stays retrievable as before.
- WebUI chat shows each audio attachment's status: sent, deferred (with the remaining range) or unavailable.

### Changed
- New package recommendations: `ffmpeg` 6.1 or newer and `util-linux` (`prlimit`), next to the existing
  `bubblewrap` 0.8 or newer. Recordings are probed and converted only inside a sandboxed worker with no network and
  fixed resource limits. Odin checks that the sandbox works at startup, caches the result for five minutes and
  checks again when audio is next needed; when it cannot run (a missing package, FFmpeg older than 6.1, or a
  container that blocks user namespaces) audio input stays off, the tool is hidden and one warning names the
  missing piece.
- Upload clips are kept for re-listening for up to 24 hours (shortened by `attachments.retention_hours`; `0` turns
  retention off), in `data/audio-uploads/`, private to the Odin user, with oldest-first eviction at 512 MiB or
  1,024 clips. Upgrade note: exclude `data/audio-uploads/` from backups.
- A recording's host, path, URL and question are redacted in stored tool-call records; logs keep only bounded
  metadata, never audio or data URLs.
- Fetching a URL now also refuses multicast and reserved addresses.
- 68 built-in tools (was 67).

## [4.32.0] - 2026-12-12

Model failures now read the same whatever model Odin runs on, a refused Codex request is never resent, and six
fixes from the 2026-12-11 review.

### Changed
- **What a user is told in Discord and WebUI chat when a model request fails is model-agnostic.** Odin answers in the first person and
  never names the provider, the model or an error class. A refusal reads "I couldn't complete that request.
  Try rephrasing it or breaking it into smaller steps."; an outage, a timeout or a capacity shortage "I couldn't
  finish that — I'm temporarily unavailable. Please try again in a few minutes." (a usage limit says "later");
  credentials that stopped working "my setup needs attention from the operator"; a request too large even after
  compression "That's more than I can take in at once…"; a setting the backend rejects "a problem with my
  configuration"; any other failure "Something went wrong on my side while working on that. Please try again."
  The same sentences are used for loops, guest chat and the WebUI chat. For troubleshooting, the full reason stays
  in the journal, with a traceback where the failure is caught; a turn's trace (Traces page) keeps a short
  summary.
- The capacity-pause notice no longer names the model: "I'm temporarily unavailable — I retried for ~N
  minute(s) without success. I've preserved everything…", and resumes "when I'm available again".
- A response the model cut short ends with "[This response was cut off before it finished.]".
- Agents report a short label to their parent ("refused by the model", "model temporarily unavailable",
  "model timed out after N s", …) instead of the provider's error text.
- Upgrade note: API callers should detect a failed turn by its status (HTTP 502 from `/api/chat`, `is_error`),
  not by the reply text, which no longer starts with "LLM API error:".

### Fixed
- A Codex content refusal is no longer retried (#800). The Codex stream reports it as
  `invalid_request` (not the `invalid_request_error` spelling the fast-fail path checked), so one refused
  request was resent for up to five minutes, dozens of times, and each refusal counted toward the client
  breaker, delaying other channels. It now ends the turn on the first refusal and never counts as an outage.
  The same holds for a reply that carries only a refusal, for a stream that breaks (or an agent's iteration
  time limit cuts it) after a refusal arrived, and for an empty reply the content filter stopped; the auxiliary model never hands a refused request to the main
  model; and a loop whose goal is refused ends after the first refusal instead of resubmitting it.
  (OpenAI-compatible endpoints are tracked separately in #825.) A Codex stream is not acted on, and is retried
  (or ends as a refusal when the model had refused), when one of its tool calls has a missing, invalid or reused
  call id or position; when an argument fragment is not text, names a different provider item than its call's
  opening item, or arrives after the call's arguments finished; when complete copies of one call's arguments
  disagree; when a non-empty final output list does not list every streamed call at its position with the same
  id, name and argument text; or when a data line is not UTF-8. Cross-item cases are tracked in #829.
- A value such as `off`, `no`, `on`, `yes` or `1:30` saved from the WebUI (for example an MCP environment
  variable, a server name or a webhook name) no longer stops Odin from starting (#799). The writer now quotes any
  new string or key the startup reader would load as a boolean, number or date, or could not read inside an
  inline `{...}` or `[...]` collection. Values holding a `${VAR}` placeholder are written as before. A save is
  refused, and the file left unchanged, if the result would not parse at the next start (placeholders
  substituted as startup does), if any setting the save did not touch would read differently (for example a
  `-08` key turning into the number -8), if a new string, number or switch, or a removal, would not read back
  as saved, or if it would replace a section held by a placeholder. Long values are no longer folded across
  lines. (How a substituted placeholder value is typed, and whole-config validation of a save, are tracked in
  #828.)
- Reading a running job's output pages no longer freezes Odin on long unbroken output (#801): holding back the
  unfinished last token took time growing with the square of its length (28 KB of compact JSON blocked the
  event loop for about 2 s). Same fix in the remote job coordinator.
- Command and tool results keep the indentation of their first line (#802), so `git status --porcelain`, code
  printed with `sed -n` and TSV with an empty first field read correctly, including in background-task
  summaries. Blank lines before the output and whitespace after it are still removed.
- An MCP text item or server error message carrying a lone UTF-16 surrogate (a JavaScript server cutting a string
  mid-emoji) is delivered with the broken unit escaped, instead of failing the call (#807).
- A loop whose final report runs past one Discord message still stops when it asks to (#816): the display cut
  no longer removes `LOOP_STOP` or posts a fragment of it.
- An auto-resumed turn's tool-using answer is stored whole in session history, as other answers have been since
  v4.29.0, and is scrubbed of secrets before delivery and storage like any other reply (#821).
- A structured HTTP 400 context overflow from the Codex backend now reaches the context rescue ladder.

## [4.31.0] - 2026-12-11

A new Codex model, `gpt-6.3-astra`, now first in the built-in Codex model lists, and ten fixes from the
open-issue review. A one-time schedule that times out keeps its retry, WebUI Sessions' bulk Clear says when it
reaches sessions the filter hides, the CLIs print a failed turn's reply, and audit search, MCP links, the
capacity-outage notice, the macOS digest, knowledge corrections and two guides now work as documented. Nothing
new to configure.

### Added
- **`gpt-6.3-astra` is a supported Codex model.** It leads the built-in Codex model lists, ahead of
  `gpt-6.2-astra` and `gpt-6.2-sol`: the WebUI Model, Agent Model and Auxiliary selects, the model catalogue,
  and the default agent catalogue. Every other model keeps its place below it.
  - It accepts the reasoning efforts `low` through `max` and rejects `none`, like the GPT-6.2 models.
  - Its measured usable-input floor is 921,197 tokens (probed 2026-12-11).
  - The agent catalogue describes it as "newest flagship (GPT-6.3): preferred for the hardest,
    highest-stakes work, ahead of gpt-6.2-astra; rejects effort 'none'". An operator hint replaces that text,
    as for every model.

### Changed
- **Installs whose agent model is `auto` with an empty allowlist can now pick `gpt-6.3-astra`** for spawned
  agents, because that default candidate list now includes it, first.
  - Upgrade note: an explicit `agents.auto_model_allowlist` is your policy and is not changed, nor is its
    order; add `gpt-6.3-astra` to it yourself to let agents use it.
  - Fresh-install defaults are unchanged: main `gpt-6.1-sol`, auxiliary `gpt-6-luna`; agent selection remains
    `auto`.
- **The GPT-6.2 descriptions in the agent catalogue changed.** `gpt-6.2-astra` is no longer called the newest
  flagship ("flagship (GPT-6.2): preferred for the hardest, highest-stakes work, ahead of gpt-6-astra; rejects
  effort 'none'"), and `gpt-6.2-sol` now says to "reserve an available Astra for the hardest problems" instead
  of naming `gpt-6.2-astra`, which an allowlist may not offer. An operator hint for either still replaces its
  text.

### Fixed
- **A one-time schedule that fails with an exception carrying no message is kept for its retry or for
  manual recovery** (#777). An HTTP timeout on a webhook raises such an exception; the schedule was removed
  as if it had succeeded, its configured retry included. The error now records the exception's name
  (`TimeoutError`) everywhere it shows: the schedule list, the WebUI, run history, a manual run's result and
  the failure alert.
- **WebUI Sessions: Select all reflects the rows on screen, and bulk Clear says when it includes sessions the
  current filter hides** (#791). The header was checked whenever the selection had as many entries as the list
  on screen, even with none of those rows selected. The Clear dialog now fixes the sessions it names when it
  opens, says how many of them the current filter hides, and clears exactly those. Selections still carry
  across filters.
- **`odin --json` prints a failed turn's response object** (#787). The execution API answers a turn that ran
  and failed with HTTP 502 and its normal response; both the Python and the Debian client treated it as a
  transport error and printed nothing on stdout. They now print it, plain or as JSON, and still exit 1. Any
  other error response, including a reply-shaped one whose text cannot be printed, still goes to stderr with
  exit 1; the Debian client now also reports an error body that is not valid UTF-8 or is JSON other than an
  object (shortened to 200 characters) instead of stopping with a traceback.
- **Audit search finds accented and non-Latin keywords** (#779). Records were compared as ASCII-escaped JSON,
  where `café` reads `caf\u00e9`. A keyword with such letters is now also matched against the plain text, in
  `search_audit` and in the WebUI's audit searches; every search that matched before still matches.
- **MCP results that return a `resource_link` keep its address and name** (#783). They arrived as
  `[resource_link content]`; they now read `[resource_link: uri="..." name="..."]`, with the title, type, size
  and description when the server sends them. Nothing is fetched.
- **The notice for a turn preserved during a capacity outage follows the resume settings** (#786). With
  `turn_state.auto_resume: false` neither the notice nor the history note promises an automatic pickup. With a
  non-default `turn_state.resume_ttl_hours`, the notice says automatic resume will be tried for up to the
  shorter of the running window and the saved one, and states the saved retention separately, as the expiry
  sweep enforces it from the turn's last progress (an edit applies to the sweep before the restart that applies
  it to automatic resume). With the default settings both texts are unchanged.
- **The scheduled infrastructure digest uses macOS commands on macOS hosts** (#778). Hosts declared
  `os: macos` were sent Linux-only `df --exclude-type` and `free`, so they reported no disk or memory data.
  They now get `df -h -I -l -T nodevfs,autofs` and top's `PhysMem` line with `sysctl vm.swapusage`; the memory
  check fails if `top`, the `PhysMem` line or `sysctl` fails. Linux hosts and hosts with no declared OS are
  unchanged.
- **Re-saving a knowledge document with only a letter-case correction replaces it** (#780). The duplicate check
  ignores letter case, so a change such as `EnableTLS` to `enableTLS` was reported unchanged and the old text
  kept. A source's own stored text now decides; a change only in surrounding whitespace is still unchanged,
  and duplicates across different sources are still detected regardless of case.
- **Documentation:** the skills guide lists the seven tools `execute_tool()` accepts and points to the
  knowledge, history and schedule helpers (#784); the computer-use guides give the current session limits
  (30 minutes without activity, four hours in all, 2,000 actions) and sequence limits (#790).

## [4.30.0] - 2026-11-17

Two new Codex models, `gpt-6.2-astra` and `gpt-6.2-sol`, now first in every model list, and watching a background
job no longer stops a turn while the job's output grows.

### Added
- **`gpt-6.2-astra` and `gpt-6.2-sol` are supported Codex models.** They lead every model list, `gpt-6.2-astra`
  first and `gpt-6.2-sol` second: the WebUI Model, Agent Model and Auxiliary selects, the model catalogue, and the
  agent catalogue. Every other model keeps its place below them.
  - Both accept the reasoning efforts `low` through `max` and reject `none`, like `gpt-6.1-sol`.
  - Both have a measured usable-input floor of 921,597 tokens (probed 2026-11-17), the same class as `gpt-6.1-sol`.
  - The agent catalogue describes them as "newest flagship (GPT-6.2): preferred for the hardest, highest-stakes
    work, ahead of gpt-6-astra; rejects effort 'none'" and "newest Sol (GPT-6.2): preferred for complex coding,
    debugging, and multi-step agentic work that needs applied, verified changes, ahead of gpt-6.1-sol; reserve
    gpt-6.2-astra for the hardest problems; rejects effort 'none'". An operator hint for either replaces that
    text, as for every model.

### Changed
- **Installs whose agent model is `auto` with an empty allowlist can now pick either GPT-6.2 model** for spawned
  agents, because that default candidate list now includes them, first.
  - Upgrade note: an explicit `agents.auto_model_allowlist` is your policy and is not changed; add
    `gpt-6.2-astra` or `gpt-6.2-sol` to it yourself to let agents use them.
  - Fresh-install defaults are unchanged: main `gpt-6.1-sol`, auxiliary `gpt-6-luna`; agent selection remains
    `auto`.

### Fixed
- **Watching a running background job no longer stops a turn while the job's output grows.** Since 4.12.0, quick
  `manage_process` polls of a running job (polls that wait less than 30 seconds) looked identical to the
  frozen-wait check even while the job printed new output, because the check no longer read the output byte count.
  After three such polls Odin was told the job had produced no new output, and if he kept polling, the turn stopped
  with "repeated waiting on manage_process with no observable progress". The check reads the byte count again, so
  only a job whose status and output really stay the same is judged frozen. Polls that wait 30 to 120 seconds were
  not affected.

## [4.29.0] - 2026-11-09

Eight fixes from the November code review (#759, #760, #762, #763, #765, #766, #767, #768). Odin now keeps his whole
answer after a big job, and more of the conversation reaches him. A fresh package install also completes again: an
upstream release on 2026-11-09 had broken it for every version.

### Changed

- **Odin keeps his whole answer after a big job (#768).** After a turn with ten or more tool calls, an answer longer
  than 2,000 characters was stored in the conversation as a one-line header and its last paragraph. You saw the full
  answer; Odin's next turn did not, so "fix number 3" had nothing to refer to and he had to re-read the channel to
  find his own findings. The answer is now stored as written, as it already was after smaller jobs. Answers with no
  tool calls keep their 4,000-character limit.
- **The 20 newest messages always pass the history filter, up from 12 (#767).** Older messages are still sent only
  when they share words with the new message, and the history token budget (`sessions.context_token_budget`) still
  applies afterwards. Replayed on one install's 1,711 Discord turns, the two history changes together took the
  share of turns that left earlier messages out from 62% to 43%, for about 450 more input tokens a turn on average
  (largest: 8,860). No turn came near the default 64,000-token budget.
- **`read_channel` shows each Discord message's date and says its times are UTC (#766).** Lines were `[HH:MM:SS]`,
  with no date and nothing saying the time was UTC, so a read spanning days could not tell which day a message was
  sent. Lines are now `[YYYY-MM-DD HH:MM:SS]` and the header reads "Oldest first, times in UTC".

### Fixed

- **A reply to a message that was deleted meanwhile is delivered (#759).** If you deleted your message while Odin
  was working on it, his answer was retried three times as a reply and then dropped, although it was already stored
  in the conversation. The fallback to a plain channel message existed since 4.0.0 but did not recognise the refusal
  Discord really sends. It does now.
- **`post_file` checks a local file's size before reading it (#760).** For a file on the machine Odin runs on, the
  whole file was read into memory, and everything else waited while it loaded, before the 25 MB limit was checked.
  A 2 GiB file cost 2 GiB of memory to be told it was too large. Odin now reads at most 25 MB and one byte, in the
  background. Files that fit are posted as before. A path that is not a regular file (a named pipe, a device) is
  refused at once; reading one could stall Odin before.
- **The browser tools name the real cause of a failed page load (#765).** A host name that did not resolve, a
  timeout, a refused connection or a broken response was reported as `net::ERR_BLOCKED_BY_CLIENT`, as if policy had
  blocked the page. They are now `ERR_NAME_NOT_RESOLVED`, `ERR_TIMED_OUT`, `ERR_CONNECTION_FAILED` or `ERR_FAILED`.
  Addresses that policy blocks are still blocked, and still reported as blocked.
- **`fetch_url` says when it timed out, and answers a 403 as a refusal by the site (#762).** A timeout returned an
  empty `Error: `. A 403 from a public page carried a hint to verify credentials and SSH keys; it now says the site
  refused the request and suggests `browser_read_page`.
- **`web_search` results read as on the page (#763).** Titles and snippets kept their HTML entities (`AT&amp;T`,
  `Don&#x27;t`), and a result's direct link kept `&amp;` between its parameters, which made the address wrong.
- **A fresh package install completes again.** Playwright 1.65.0, published on 2026-11-09, drives the browser
  through a Node binary that needs `libatomic.so.1`. A minimal Debian or Ubuntu does not have that library and the
  package did not ask for it, so the browser setup in the install script failed and left the package unconfigured.
  That affected every fresh install on such a system from that day on, of this version or an earlier one. The
  package now depends on `libatomic1`. Installs made before that day were not affected, and an upgrade installs the
  library.

Upgrade note: no configuration change. Stored conversations grow by the answer text that is no longer cut.

## [4.28.0] - 2026-11-06

The first-run setup page now generates your admin token (#758).

### Added

- **Generate admin token on the setup page.** A fresh install's WebUI asked for a "Web API token" you had to invent,
  with no hint of what it was for. Setup now offers **Generate admin token**: a fresh 64-character token with a
  **Copy** button, and a note that you will sign in with it from now on. Save setup, then paste it into the sign-in
  screen. The token is generated in your browser and saved as `web.api_token`, as a typed token always was; nothing
  else about authentication changes.
  - You can still type your own token, or finish without one (no sign-in, reachable from this machine only).
  - The token stays on screen until you continue, so a failed save, or a save before copying, does not lose it. If
    you lose it later, an administrator on the host can recover it from `web.api_token` in Odin's config file
    (`/etc/odin/config.yml` for package installs). It is not listed on the API Tokens page.

### Fixed

- **After setup with a token, the setup page still offered a Codex device sign-in that the server would refuse.** It
  now points to **System → LLM Config**, where Codex can be connected after you sign in.
- **The first sign-in after setup could say "Your session ended"** when the browser kept a session from an earlier
  Odin install. It no longer does.

Upgrade note: no configuration change. Installs that finished setup never see the setup page.

## [4.27.6] - 2026-11-06

Fresh package installs start and open their setup page again (#757). From v3.78.0 to v4.27.5, a new install
crash-looped before setup could open.

### Fixed

- **A fresh install crash-looped with "Environment variable MCP_API_KEY is not set".** The shipped `config.yml` has
  commented-out MCP examples that use `${MCP_API_KEY}` and `${MCP_HTTP_TOKEN}`, and Odin filled in placeholders across
  the whole file, comments included, before reading it. A placeholder inside a YAML comment is now ignored. An unset
  `${VAR}` in live configuration still stops startup with the same error.
- **A fresh install then stopped on a failed Discord login.** The package's `.env` came from `.env.example`, whose
  `DISCORD_TOKEN=your_discord_bot_token_here` is not a token. Odin logged in with it, failed, and stopped the service
  before the setup page could save a real one. `.env.example` now leaves `DISCORD_TOKEN` empty, the template reads an
  empty token as not set yet (`"${DISCORD_TOKEN:-}"`), and startup treats the old placeholder as no token.
  - Working installs are unaffected: an upgrade keeps your existing `config.yml` and `.env`.
  - A 4.27.5 or earlier install stuck in either loop opens its setup page after upgrading, with no other change.
  - Every release now installs its package in a clean container, starts Odin as systemd would, and requires the
    setup page to answer before the release is published.

Upgrade note: no configuration change.

## [4.27.5] - 2026-11-01

The WebUI Computer page's form fields now match the rest of the WebUI (#756).

### Fixed

- **The Host sessions dropdown on the WebUI Computer page was a bright white box** with near-white text that matched
  nothing else in the WebUI. It now uses the WebUI's shared field style. So does the box for typing the unverified
  cleanup acknowledgement on a quarantined session, which was white too.
  - The note under the dropdown now says what 4.27.4 made true: any admin can view, pause, stop, export and recover
    every session, whoever started it. It used to say an admin could not see another person's session.

Upgrade note: no configuration change.

## [4.27.4] - 2026-11-01

Another input device plugging in or out no longer ends Odin's drawing. On 2026-11-01 a USB webcam, which also registers
a keyboard for its snapshot button, dropped off USB and came back in the middle of a stroke. Odin stopped the stroke,
could not prove the mouse button was released, quarantined the session and could not reconcile it (#754). The WebUI
Computer page now works for "Keep me signed in" logins and gives every admin the whole page (#755).

### Changed

- **Any WebUI admin sees and controls every computer session on the host**, whoever started it. Sessions started from
  Discord used to show only their state, owner and Stop, with the app, last action, Pause, Observe, Export and
  Download blocked, because a WebUI login is never the Discord user who asked. The page's controls send no input.
  - Observe and Export act on the session picked in Host sessions, as Pause and Stop do, and refuse one that is no
    longer running instead of using the current session.

### Fixed

- **The WebUI Computer page said "Access unavailable or revoked" after a "Keep me signed in" login** with
  `web.api_token`, the token the install guide sets, or a `web.api_tokens` entry. Logins without that box, and tokens
  made on the API Tokens page, were not affected. Computer use from WebUI chat had the same failure.

- **Unrelated input devices no longer interrupt computer use.** On X11, Odin's input identity is now only his own
  endpoints: the seat's main pointer and keyboard and their XTEST devices. Before, it included every keyboard and
  mouse attached to the seat. A webcam, headset or other USB input device reconnecting mid-action stopped the action
  as `input_release_unknown` and quarantined the session.
  - Other devices are counted again when they are added or removed, and a new one is watched for human input from its
    first event.
  - A change to Odin's own endpoints still stops input and poisons the connection, even if the device returns
    identically.

Upgrade note: no configuration change.

## [4.27.3] - 2026-11-01

Odin can paint over strokes he has already made without his stroke batches stopping. On 2026-11-01 a white Dry
Brushing batch over black strokes stopped after its first stroke, and a batch retracing white over white stopped at
its second, both as `sequence_step_not_verified`. Earlier, a batch stopped after 2 of 8 strokes as
`sequence_visual_target_changed`. Krita's PNG export options dialog was also out of his reach, so the finished painting
could not be saved, and typing a long file path into a field stopped after the pointer move (#752, #753).

### Changed

- **A stroke batch continues whatever the paint looks like.** A stroke that ran fully and released cleanly on the
  same window continues the batch, whether or not its paint is measurable. That covers a broad brush, the same color
  over itself, a light glaze and a sparse grainy brush. The path measurement is still reported, and the batch still
  ends with a visual review.
- **Strokes may start on any paint.** The start-point pixel comparison no longer applies to strokes. A stroke that
  starts on paint wider than the old 48-pixel own-ink corridor no longer stops the batch. These checks stay:
  - window, focus and dialog checks before each stroke;
  - the press-time target check;
  - the start-point check for clicks, drags and typing.

### Fixed

- **Krita's PNG export options can be clicked.** That dialog names Qt's hidden group-leader window as its parent,
  not a visible window. Odin's window scope required every parent to be a visible, managed window, so the dialog had
  no input target (`application_scope_unavailable`) and he could not press OK.
  - A dialog whose parent is its own application's hidden group leader, in the same process, now counts as that
    application's dialog.
  - Any other unmapped parent is still refused.
- **Long text goes into a field in one action.** Typing a file path into Krita's file dialog with
  `replace_field_pixels` stopped after the pointer move as `input_dispatch_expired`. Each key runs the full input
  checks (about 25 ms), so the whole entry had to fit one 1.75-second input lease. Plain typing had the same cap and
  could stop partway through.
  - Text now needs only its start to fit a lease. The rest continues in fresh leases, each ending between whole
    characters with every key released, and each checking the target again.
  - The action's time allowance grows with the text.

Upgrade note: no configuration change.

## [4.27.2] - 2026-11-01

Windows opening and closing in other applications no longer interrupt Odin's computer use. On 2026-11-01 two of his
Krita filter-box entries were refused before any input while Krita stayed focused and unchanged. Creating and
destroying an invisible window in another program between observation and action reproduced the same refusal every
time in the controlled run (#751).

### Fixed

- **Another application's window no longer voids Odin's next action.** On X11, the proof that his target is still
  the same window now covers only the target's own windows: the window, its focus path, its ancestors up to the
  window manager's frame, and its dialog chain. Before, any window created, destroyed or reparented anywhere on the
  desktop between an observation and the action refused the action as `x11_recovery_view_required`, and Odin had to
  look again and replan. Another application's tooltip, menu or notification was enough.
  - A replaced target (destroyed, then its window ID reused) is still refused, as is any structure change inside the
    target's own frame.
  - A change that names no known window, the first change after the watcher restarts, or one naming more than 512
    windows still counts against every target.
  - Focus recovery, recovery jobs and dialog tokens follow the same rule.

Upgrade note: no configuration change.

## [4.27.1] - 2026-11-01

Odin paints with Krita's own brushes again, without losing track of what he just did. On 2026-11-01 he set a color,
then opened the color dialog and clicked OK 23 times in a row to re-check it. A dropdown click later ended his
session, and he finished the picture from SVG files.

### Changed

- **Recent frames stay in view.** Odin keeps up to 10 recent computer frames, not only the newest. Past 10, the
  oldest half is removed in one step. Each frame keeps its own observation ID, and input still binds only to the
  latest delivered observation.
- **Working notes stay trusted after his own actions.** The notes passed to `computer_observe` (`task_context`:
  goal, tool, color, brush) are no longer marked stale after Odin's own input. They go stale when something else
  changes under them: another monitor, window or application, a human focus change, a pause, an interrupted input,
  or an action whose result could not be seen. The recovery text appears only then.
- **Typing waits for a held modifier.** If a person is holding Shift, Ctrl or another modifier, typing now waits,
  re-checks the target and retries once instead of refusing. The retry checks the keyboard again. Field entries are
  still never retried.
- **Dropdowns count as appeared menus.** A newly opened dropdown list or popup menu of the target window, on the
  observed monitor, satisfies `menu_appeared`, even though such popups never take keyboard focus.
- **Stroke guidance fits the input lease.** The drawing guidance now says to keep a stroke to about 20 points and to
  split longer paths into overlapping strokes. The 1.75 s input lease is unchanged.

### Fixed

- **Dropdown clicks no longer end the session.** Krita's dropdown lists (`_NET_WM_WINDOW_TYPE_COMBO` popups) were
  refused before the press, and the refusal was treated as terminal. COMBO is now an allowed menu target, never a
  focus target.
- **A press refused after motion alone is recoverable.** A target check that refuses the press after only the
  pointer moved now returns a recoverable interruption with a fresh view, not a terminal stop. A batch in that state
  no longer reports `release_unknown`.
- **Long sessions keep capturing.** A session that reached its 64 MiB of frame evidence now retires its oldest frames
  instead of failing new captures with `evidence_quota`. Exports are never evicted.

Upgrade note: no configuration change. Computer-use requests carry up to 10 frames.

## [4.27.0] - 2026-11-01

Computer use on a shared X11 desktop keeps working when the person at the desk moves things, and does more per call:
- A dialog left open while focus moves away no longer strands the session.
- A 14-stroke drawing that needed several calls now runs in one.
- Paced strokes up to 26 points complete when the dispatch lease fits them, instead of failing after their first
  point.

These were proven in live runs with simulated keyboard and mouse bumps (#749).

**Upgrade note:** no configuration or store schema change. An X11 computer-use session now **pauses** at the end of a
turn instead of closing, and the next turn can resume it. It closes after 30 minutes idle, 4 hours, or 2,000
dispatched actions.

### Added
- **Turn-end pause and resume (X11 shared desktop).** The session, its target and its budgets carry over to the next
  turn. Resume returns a fresh initial view, so the first action needs no extra observe.
- **Exact-target focus recovery without clicks.** If another window takes focus, Odin waits for one second with no
  keyboard or mouse input, re-activates the exact window it was working in, proves focus, and continues.
  - This works before dispatch, after a released action, and between the strokes of a batch. Only the undispatched
    part of a batch continues.
  - It also covers a dialog of the same application. The exact dialog is re-activated when every window it belongs
    to is the same process. Menus, prompts from other processes and dialogs with no parent stay excluded.
- **Yield to a person at the desk.** When a person's keypress stops a click, stroke or key action before any button
  or key is sent, even after the pointer has moved, Odin waits a second, re-checks the exact target and its anchor
  pixels, and retries once by itself. A changed target keeps the refusal. Field actions are never retried.
- **Operator controls in the WebUI.** A host admin can select any owner's computer session, see its status, stop it,
  and clear a stranded or quarantined session, including while Odin is running. Clearing never sends input.

### Changed
- **Batches are bigger:** 16 actions, 512 points, 1,024 text characters, 8 seconds of strokes and 60 seconds wall
  time. The old limits were 8, 256, 512, 4 seconds and 30 seconds.
- **Batches stop less:**
  - a stroke that starts on ink the same batch just drew continues;
  - short dots, dashes and rays continue, flagged for the final visual review;
  - a key with no visible effect continues, for example Ctrl+End when the cursor is already at the end.

  Every next step still checks its own target against the model's view, so a changed target still stops the batch.
- **A changed target returns the current view.** When the window, its geometry or a new dialog changed between
  observe and act, the action is refused with no input and the receipt carries the current view, so the next
  plan needs no extra observe. A new dialog no longer pauses the session.
- **Long strokes fit the lease.** Stroke admission measures the stroke's real timeline, including per-step
  validation and guards, instead of a worst-case sum. A stroke that cannot finish is still refused before any button
  press.
- Computer-use tool descriptions are about 76% shorter. Action and expectation call contracts are tighter for
  strict providers.
- Receipts report `human_yield_retried` with the yielded first attempt, `human_yield_skipped` with the gate that kept
  a refusal, `no_visible_effect` and `short_stroke_unverified`.

### Fixed
- A Krita dialog became a dead end once another window took focus: neither recovery nor a later action could return
  to it.
- Paced strokes of 16-26 points that fit the lease were refused with `input_dispatch_expired` after their first
  move, because admission summed every wait and native call.
- The WebUI said "Access unavailable or revoked" to an admin trying to clear another owner's session.
- A key overlap by a person no longer forces quarantine when Odin can prove its own synthetic input released.
- Recovery proof races, and terminal cleanup on the shared XTEST devices.

## [4.26.0] - 2026-10-29

Four improvements from Odin's own review of his repository:
- A Discord reply now carries the message it replies to.
- The WebUI Chat page can stop and correct a running turn, shows what the turn is doing, and takes files and images.
- `wait_for_agents` can return on the first finished agent, with fuller previews.

**Upgrade note:** if you back up the data directory, exclude `data/web-uploads/`.

### Added
- **`wait_for_agents` can return when the first agent finishes (#746).** The new optional `return_when: "any"`
  returns the whole roster as soon as any listed agent has finished, so a parent can act on the first result
  while the others keep running. An agent that finished earlier counts, including one whose result is only on
  disk now, so the description tells the model to leave out the IDs it has already handled. Nothing is
  cancelled, and a parent message still interrupts the wait first. Omitted, `return_when` is `"all"`, as
  before.
- **A Discord reply now carries the message it replies to (#745).** Before, a reply to an old message reached
  Odin with no sign of what it pointed at. Now, when a person replies to an earlier message, Odin also gets that
  message, quoted and labelled as history:
  - its author (marked when it is Odin's own), when it was sent, its text and its embed text (title,
    description and fields);
  - the files it carried (name, size and a link that may expire);
  - its still images, under the same `attachments.image_max_bytes` limit as the reply's own images, counted on
    the bytes as they arrive.
  - The quoted message is history, not a new request. It is quoted line by line between explicit start and end
    markers, and a credential in it is masked; it never gets the new reply deleted.
  - Only a person's direct reply in the same channel is resolved. Bot and webhook messages, forwards and a bare
    `continue`/`resume` command (which still resumes preserved work) are handled as before.
  - A replied-to message that was deleted, or can't be loaded within 10 seconds, is named as such and the reply
    goes ahead; an image still loading at that point is named as not shown.
  - A reply with no text of its own (just the mention) now gets an answer about the message it points at; before,
    it was ignored.
  - The completion check judges a reply against its whole request, quoted message included. Trajectories record
    the quoted history (`reply_context`, `reply_turn`) under the same `observability` settings and secret
    scrubbing as the request text. Every other turn's inputs are unchanged.
  - `discord.reply_context` (default `true`, also on the WebUI Discord page) turns it off, which handles replies
    exactly as before.
- **The WebUI Chat page can stop and correct a running turn, and shows what it is doing (#744).** Before, the
  message box was disabled during a turn and the page showed rotating phrases, and nothing in the WebUI or the API
  could stop a web turn (on an install without Discord, only a restart could).
  - **Stop** stops the running turn the way Discord `/stop` does: after the tool call in progress settles. The
    page shows it stopping, then the turn's own answer.
  - While a turn runs, Enter sends what you type as a correction (a steer), shown as its own bubble with its
    receipt: waiting for the next step, used, not used, not sent (refused), or delivery unknown (no answer came
    back; it is never resent).
  - The status line names the turn's own tool call in progress (for example "Running run_command · 14 s"), or
    "Thinking". It never shows a tool's input or result, and agents' calls aren't shown.
  - New route `POST /api/chat/stop` (self-service, like `/api/chat/steer`): `session_id`, `channel_id` (admins),
    `message_id` and `wait_seconds` (default 10). A non-admin may stop only a web turn it started, with the same
    token policy. Both routes take an optional `message_id` that acts only on the turn that question started;
    without it they behave as before.
  - A web turn's owner gets `chat_control` (stop and correction receipts) and `chat_status` (tool start and end)
    messages on their WebUI sockets.
- **The WebUI Chat page can attach files and images to a message (#747).** Before, the WebUI and the REST chat took
  text only.
  - Attach by the paperclip, by pasting a screenshot, or by dropping files on the message box. Each file uploads at
    once, shows its progress, and can be removed. A message may be files only.
  - The files go through the same processing as a Discord message's: images become vision input for that turn,
    text files and PDFs are read in, archives are listed, and other files are saved with their path. The
    `attachments.*` limits apply as they do on Discord.
  - New route `POST /api/chat/uploads` (multipart, one file per request; self-service). `/api/chat` and the
    WebSocket chat take an optional `attachments` list of the returned ids; `/api/execute` takes none.
  - Limits on this new upload path: 50 MiB per file, 10 files per message, at most 100 files and 500 MiB staged
    per identity and 1,000 files and 1 GiB in all, and 15 minutes per upload. A full store refuses new uploads.
  - Staged files live in `data/web-uploads/` (0600, server-chosen names). A question's files are deleted once
    processed, and unused ones after 24 hours. **Upgrade note:** if you back up the data directory, exclude
    `data/web-uploads/`.
  - A file is never attached to a correction sent during a running turn; it waits for your next message.
  - A message whose files can't be claimed (a storage error) is refused, and its files can be sent again. An
    upload request that fails after its file arrived keeps nothing, and a body that isn't valid multipart is
    refused with 400.
  - The WebUI's image policy (CSP `img-src`) also allows `blob:`. The message box previews an attached image from
    the file itself, which the old policy blocked, so it showed a broken image.

### Changed
- **`wait_for_agents` shows fuller results (#746).** Each agent's preview now uses as much of the existing
  `tools.tool_output_max_chars` budget as the roster leaves, up to 8,000 bytes per agent, instead of stopping
  at 800. A result that fits arrives whole, without a follow-up `get_agent_results` call. The roster still
  shares one budget equally (short results leave room for longer ones), and `get_agent_results` still pages
  through anything longer. Wait results are therefore larger than before; the tool output budget itself is
  unchanged.
- A `wait_for_agents` call that returns early because of `return_when: "any"` no longer logs a timeout warning.

## [4.25.0] - 2026-10-26

A new Codex model, `gpt-6.1-terra`: capable, slightly less capable than `gpt-6.1-sol`, and cheaper.

### Added
- **`gpt-6.1-terra` is a supported Codex model.** It sits between `gpt-6.1-sol` and `gpt-6-sol` everywhere models
  are listed: the WebUI Model, Agent Model and Auxiliary selects, the model catalogue, and the agent catalogue.
  - It accepts all six reasoning efforts, `none` through `max`. (`gpt-6.1-sol` rejects `none`.)
  - Its measured usable-input floor is 921,847 tokens (probed 2026-10-26), the same class as `gpt-6.1-sol`.
  - The agent catalogue describes it as "capable model, slightly less capable than gpt-6.1-sol but cheaper; use
    for cost-sensitive coding and agentic work, escalating to gpt-6.1-sol for harder problems". An operator hint
    for it replaces that text, as for every model.

### Changed
- **Installs whose agent model is `auto` with an empty allowlist can now pick `gpt-6.1-terra`** for spawned
  agents, because that default candidate list now includes it.
  - Upgrade note: an explicit `agents.auto_model_allowlist` is your policy and is not changed; add
    `gpt-6.1-terra` to it yourself to let agents use it.
  - Fresh-install defaults are unchanged: main `gpt-6.1-sol`, auxiliary `gpt-6-luna`; agent selection remains
    `auto`.

## [4.24.1] - 2026-10-23

The WebUI Chat page keeps the newest message in view.

### Fixed
- **The WebUI Chat page keeps the newest message in view (#738).** A reply whose image loaded after the reply was
  shown (a posted file such as a phone photo, a screenshot, an inline image link) left the end of the chat out of
  view. Every new message also pulled the page to the bottom, even while you were reading earlier messages.
  - While you are at the bottom, Chat now follows new messages and content that grows: an image finishing loading,
    or the window or a phone keyboard resizing the list.
  - Once you scroll up, it stays where you are until you scroll back to the bottom or send a message.
  - Its automatic jumps are instant rather than animated, as on the Logs page.

## [4.24.0] - 2026-10-23

`post_file` can post a file a tool returned, such as a photo from a phone MCP server.

### Added
- **`post_file` can post a file a tool returned.** A new `attachment` field takes a retained file's cursor (the
  one its attachment-manifest entry gives, ending in `:0`) in place of `host` and `path`. That covers an MCP
  result's file, such as a photo from a phone MCP server, and a retained Discord upload.
  - Binary pages show a `post` hint when it fits; their byte ranges are unchanged. Manifests and the
    `[output retention]` line are unchanged.
  - The file needs the same permissions as reading it with `get_tool_output`, plus `post_file`.
  - The bytes are posted unchanged under a derived name, after their SHA-256 is checked.
  - Before, such a file could only be read back as base64 pages, and posting it took a script against the output
    store.

### Changed
- **`post_file`'s `host` and `path` are no longer listed as required**, because an attachment post has neither.
  Host and path posting is unchanged: without `attachment`, `post_file` behaves exactly as before and never opens
  the output store. A call that gives both sources, or neither, gets an error and posts nothing.
- A web or API chat whose reply has already been sent can't receive a retained file. Posting one there is refused
  before anything is sent. Background tasks still can't post files.

## [4.23.0] - 2026-10-23

Fixes for the five issues left open after 4.22.0 (#730-#734), and one more found in their review.

### Added

- **Chat messages have stored ids.** `POST /api/chat` and the WebSocket `chat`
  message accept an optional `message_id`, the caller's id for its question
  (1-64 letters, digits, `_` or `-`). An invalid one is refused (HTTP 400, or
  `chat_error` on the socket), and one already used in that chat is refused
  before anything runs (HTTP 409, or `chat_error`). Without one, the question
  gets an id. Replies, including the 502 answer of a turn that ended in an
  error, carry `question_id` and `reply_id`: the stored ids of the question
  and of the reply or its stored error marker, each only while it is stored.
  `GET /api/sessions/{id}` returns each message's `message_id` (`null` for
  messages stored before this release; a Discord session's ids are its
  Discord message ids). The WebUI Chat page uses them (#730, #731).

### Changed

- **A managed host that stops answering ends its calls in about a minute.**
  Odin's SSH connections sent no keep-alive, so a host that went to sleep or
  dropped off the network mid-command held the call until its tool timeout
  (900 s for `run_command`, 300 s for `read_file` and `apply_patch`), and a
  pooled connection to it held the next call too. SSH now sends a keep-alive
  every 15 seconds and ends the connection after three go unanswered, about
  45-60 seconds of silence. Any data from the host resets the count, so long
  quiet commands keep their connection. A call ended this way reports that its
  outcome is unknown, as a timed-out call did, and is never sent again; a call
  through a pooled connection also says the connection was lost. The next call
  opens a new connection, which fails within its 10-second connect timeout
  while the host is still away (#733).

### Fixed

- **A Codex pool reload that cannot write keeps the accounts as they were.**
  A refreshed sign-in whose save fails (a full disk) is kept in memory until a
  save succeeds, since the refresh token it replaced is spent. A pool reload
  (an account edit, another account's removal) that itself failed to write
  while the disk was still full dropped that account's in-memory state, and
  the next reload rebuilt it from the spent token, so the account failed until
  it was signed in again. A reload now writes its files before it changes
  anything in memory, the credentials file last; a reload that fails leaves the
  accounts, the chosen account and the unsaved sign-in as they were, and puts
  back the account files it had already changed. Removing an account writes the credentials
  file before the reload, so when that reload fails, the removal is now undone
  and reported (HTTP 500, "the account was not removed") rather than leaving
  the file and the kept accounts out of step (#732).
- **Removing a Codex account no longer loses a later account's newest
  sign-in.** When an account's refreshed sign-in reached its own file but not
  the shared credentials file (that second write failed), removing or
  reordering an account listed before it moved it to another slot. The reload
  then read the older sign-in from the shared file and overwrote the file
  holding the newer one, so the next refresh used a spent token and the
  account failed until it was signed in again. The reload now carries the
  account's newer sign-in to its new slot and into the shared file. A record
  edited or re-authorized in the file still wins.
- **The Chat page shows a message sent while the history loads once.** A turn
  sent and answered while the page's history request was still running could
  appear twice: once from the stored history and once as sent. The page now
  matches the two by the turn's stored ids, never by text (the same text can
  be sent twice), wherever the history and the reply arrive in time (#730).
- **A reply's files and tools stay on the Chat page across visits.** The
  stored history keeps a reply's text only, so its files and tool list were
  shown only until the page was left, and a reply received while away kept
  them for one history load. The page now holds them, by the reply's stored
  id, for the rest of the sign-in, so every later visit and load shows them on
  that reply (and on no other reply with the same text). A stored error
  marker shows the error that was shown. A full browser reload, or another
  browser, still shows the text only, as before. The page keeps the newest 50
  such replies and up to 64 MiB of their file data, oldest first, always
  keeping the newest. What the page keeps between visits (a turn still
  running, a reply received while away, these details) now belongs to the
  sign-in: signing out, an expired session or another sign-in starts it over
  (#731).
- **A failed `run_script` test gets a stale-branch note about the right
  repository.** The branch check read only the script's first 120 characters,
  so a leading `cd` into a long folder path was lost and git ran in the
  workspace; a workspace clone behind its upstream then put a false note on the
  result. The check now reads the whole script (#734).

## [4.22.0] - 2026-10-22

Fixes from the 2026-10-22 code review (GitHub issues #674-#728; 25 of the 55
filed issues were confirmed and are fixed here, the rest were closed).

### Changed

- **Reminders and webhooks start on time beside running work.** The scheduler
  ran every due schedule one after another, so a long `check` or a `workflow`
  waiting on its agent held every other schedule: a reminder due with or after
  it fired only when it ended. Due schedules now run in lanes by kind
  (reminders, webhooks, and work: checks, workflows and digests). Each lane
  runs one scheduled run at a time, earliest due first, and no lane waits for
  another. The scheduler still never starts two pieces of work side by side,
  so its workflows do not compete with each other for agent slots; manual
  (Run now) and trigger runs stay outside the lanes, as before. A schedule that
  waits for its lane is not reserved meanwhile; it starts as soon as the
  running one ends, and the log says once that it is waiting. A recurring schedule whose run outlasts its
  interval still runs again as soon as that run ends, and a schedule changed
  while it waits runs once, as changed (#708).
- **Housekeeping also runs on a timer.** The periodic pass (agent health
  checks, turn-state sweeps, workspace and cache cleanup, channel-log
  indexing) ran only after a successful Discord reply. An install used only
  through the WebUI or the API never ran it, and a quiet Discord install
  skipped it. A timer now checks the same throttle, so the pass runs at most
  once per cleanup interval, as before (#715).
- **Loops and background tasks started in a WebUI or API chat post into that
  chat.** Their posts went to the starting turn's capture list, which nothing
  reads once the turn has answered; a loop's first iteration, which runs at
  once, was lost the same way while that turn was still running. They are
  now posted to the chat from the start (files sent while the starting turn
  still runs go with its reply, as before) and stored with the chat,
  shown in the WebUI Chat page (live when it is open, marked "later post"),
  returned by `GET /api/sessions/{id}` as `posts`, and read by `read_channel`
  in that chat, like posts in a Discord channel. They are saved within a few
  seconds of arriving, without waiting for the next turn. They never enter
  the conversation history, the prompt or compaction. Restarting such a loop
  now works instead of answering 404. A stateless `/api/execute` request
  keeps no chat, so later posts from whatever it started are dropped, as
  before, and such a loop still cannot be restarted (#706).

### Fixed

- **Web and API chat work when the main model is not Codex.** With an
  OpenAI-compatible or Ollama main model and the Codex provider disabled,
  every `/api/chat`, `/api/execute` and WebUI chat answered "No LLM backend
  available." Web chat now checks the serving client, as Discord does (#705).
- **`create_skill` no longer deletes a skill file that failed to load.**
  Creating a skill with the name of a file that failed to load overwrote that
  file, and deleted it when the new code did not load either. A rejected
  candidate now puts the original file back, and a file that holds another
  loaded skill is never overwritten (#674).
- **Patching a hard-linked file no longer changes the other link's
  permissions.** `apply_patch` made the original file private while it waited
  in its recovery slot and never gave it its mode back after a successful
  patch, so another hard link to it was left at 0600 (#677).
- **One stalled WebUI page no longer holds up tool calls.** Audit and
  tool-stream events were sent to WebUI subscribers while the tool call
  waited, and a page that stopped reading (a sleeping laptop, a background
  phone tab) held every audited tool call until the connection timed out.
  Events now go out in the background; a page too slow to keep up misses live
  updates instead (#709).
- **A failed tool batch waits for its other calls.** When one call in a batch
  of parallel tool calls failed on purpose (a ledger write failure fails the
  turn closed), the turn ended while the other calls still ran: `/stop` no
  longer reached them and the restart check saw no active turn. The failure
  now waits until every call of the batch has settled (#723).
- **`/stop` and steering keep working after a chat's session is cleared.**
  Clearing or resetting a conversation while Odin was working in it (from the
  WebUI, the API or `purge_messages`) made the next housekeeping pass drop the
  running turn's registration (#707).
- **The "branch may be stale" note checks the test's own repository.** After a
  failed test command, Odin ran its git check in his own working directory
  (the install checkout) instead of where the test ran, fetched there, and
  reported that checkout's state. It now runs in the test's directory (a
  leading `cd DIR &&`, else where the command ran), compares against the
  branch's configured upstream, and stays within its 15-second budget. A
  `cd` target that the shell expands (`$VAR`, `~`, globs, and `$...` or
  backticks even inside double quotes) is not re-run: the check then uses
  the directory the command ran in (#699).
- **A first install that fails partway retries as a fresh install.** The
  package copied `config.yml` before installing dependencies; if that failed,
  the retry took the install for an upgrade, so setup never started and the
  service was not enabled (#698).
- **Scheduled webhooks follow the outbound-webhook destination rules.**
  Private and homelab addresses stay allowed; cloud-metadata and link-local
  addresses are refused for the configured URL, every redirect hop and every
  resolved address, as for outbound webhooks (#724).
- **Rotated Codex credentials survive a failed write.** If saving refreshed
  credentials failed (a full disk), the new single-use refresh token was lost
  and the next refresh sent the consumed one, so the account needed a new
  login. The new credentials now stay in memory, also across a reload of the
  account pool, and are saved on the next request (#714).
- **`search_history` searches archived conversations newest first.** It took
  them in file-name order, so archives of API identities and higher channel
  ids came first whatever their age (#713).
- **A document sharing one chunk with a source that repeats it is stored.**
  The near-duplicate check counted stored copies of a chunk, so a source that
  repeated a chunk made an unrelated document look like a 90% duplicate
  (#710).
- **Session exports include every summary segment.** Exports carried only the
  legacy summary field, which compaction empties (#711).
- **Native tools accept null or blank optional numbers.** With
  OpenAI-compatible and Ollama models, a null or blank `limit`, `count` or
  `duration_hours` raised `TypeError`; it now means the default, and a value
  that is not a number gets a clear error (#716).
- **Email with an unknown charset label can be read.** An unknown label (such
  as `unknown-8bit`) failed the message and its whole listing; such text is
  now read as UTF-8 (#688).
- **Image-only PDFs get the no-text guidance.** A scanned PDF returned empty
  page headings instead of the existing "no extractable text" message (#701).
- **The Sessions page labels API conversations correctly.** A conversation
  started through `/api/chat` without `session_id` was listed and filtered as
  Discord (#719).
- **A loop's detail view no longer reads the whole trajectory history.** Each
  poll scanned every daily trajectory file for a loop with few rows; it now
  stops at files older than the loop (#720).
- **Channel-log indexing no longer re-reads each log from the start.** Every
  housekeeping pass parsed every line of every channel log to find its place,
  blocking Odin for most of a second on a long history (#726).
- **A message's saved attachments stay until its turn ends.** With a short
  `attachments.retention_hours` (0 is allowed), a cleanup pass during a turn
  could delete the files that turn was reading: another channel's reply
  triggered the pass, and now so can the housekeeping timer. Cleanup now
  skips the workspace of every message still being handled (#715).
- **WebUI Memory page:** Refresh shows current values, and an open scope keeps
  its entries after Add or a bulk delete (#692).
- **WebUI Chat page:** leaving Chat during a long turn and coming back shows
  the turn as running and then its answer, once and with its files (#695).
- **README:** the Quick start shows the guided setup, and Odin Desktop's
  platforms include macOS (#728).

## [4.21.1] - 2026-10-21

### Fixed

- **A malformed reply is no longer a silent loop's quiet answer.** Since
  4.21.0, a silent loop takes a reply that finished normally with no text as
  the iteration's answer. With an OpenAI-compatible provider or Ollama, a reply
  whose `tool_calls` field was malformed but empty (`{}`, `false`, `0` or `""`,
  streamed or not) was taken as one too. It is now an empty reply and is
  retried, as before 4.21.0. A missing or null `tool_calls` field, or an empty
  list, still means a reply without tool calls. Replies with text are
  unchanged, and Codex replies are not affected.
- **An Ollama reply with null content no longer fails with a Python error.**
  A finished Ollama reply whose `content` was null failed with
  `AttributeError` before Odin could check it. It now counts as a reply
  without text: a silent loop takes it as a quiet answer, and every other
  caller gets the usual empty-reply handling. Content that is not text also
  counts as no text, but it is never taken as a quiet answer. An Ollama reply
  whose `tool_calls` field is null or `false` no longer fails this way either.
- **The 4.21.0 notes overstated `/stop`.** `/stop` does not cut short a
  command that its own turn is already running: the stop still waits until
  that command finishes or reaches its time limit, and then cancels the agents
  the turn started, with their remote commands. The 4.21.0 notes now say so.

## [4.21.0] - 2026-10-21

### Changed

- **A remote foreground command now stops when its call does.** On a remote
  host, `run_command`, `run_script`, `run_command_multi` and `validate_action`
  checks stopped only the local `ssh` client when the call was cancelled
  (`kill_agent`, an agent killed from the WebUI, or the agents of a turn
  stopped with `/stop`), timed out, or Odin stopped. The SSH
  channel has no terminal, so the remote command got no hangup and ran on: in
  a live test, a killed agent's `sleep` kept running on the host. These
  commands now run under a small Python coordinator on the host that owns the
  command's process group. When the channel closes before the command has
  finished, the group gets TERM, then KILL after 3 seconds. Output, quoting and
  exit codes are unchanged, except that a command killed by a signal now exits
  with 128 plus the signal number, as in a shell, where `ssh` reported 255.
  Local commands were already stopped this way.
  - A command has finished once it has exited and its output has closed.
    Background work it started with its output sent elsewhere
    (`nohup job >/dev/null 2>&1 &`) keeps running, as before.
  - The host needs `python3` (3.6 or later, as remote background jobs already
    do). Without it the command runs as before, without this cleanup, after a
    one-line `odin: python3 is not available on this host ...` notice in its
    output. On macOS, `/usr/bin/python3` counts only when the developer tools
    are installed.
  - The command still runs under the account's login shell. That shell's
    non-interactive startup files (such as `~/.zshenv`) now run once more.
  - `run_script` also removes its temporary script file when the script is
    stopped with TERM, HUP or INT.
  - `/stop` does not cut short a command that its own turn is already
    running. As before, the stop waits until that command finishes or reaches
    its time limit, and then cancels the agents the turn started, with their
    remote commands.
- **A remote command that may have started is never sent twice.** The same
  commands were sent again after a timeout or a connection error (exit status
  255), which could start a second copy while the first was still running.
  Now only the setup of a shared SSH connection is retried, because nothing
  has been sent at that point. Once the command has been handed to `ssh`, a
  timeout or an exit status of 255 is returned as is and marked as an
  uncertain outcome, because the command may have run. Without connection
  sharing, a command gets a single attempt. Other SSH operations, such as
  file reads and patches, keep their retries.

### Fixed

- **A silent loop's quiet iteration is no longer retried or counted as a
  model failure.** A silent loop answers an iteration with nothing to report
  by replying with nothing. Every provider treated that empty reply as a
  failed request: the Codex client sent it two more times and recorded a
  failure on the model's circuit breaker. For silent loops only, a reply that
  finished normally with no text is now the iteration's answer on its first
  request, and it counts as a success. A refusal, a filtered or truncated
  finish, an unfinished stream, a malformed reply or a pending tool call is
  still not accepted. Text written earlier in the iteration, before a tool
  call, stays in the trajectory and is not reported as the answer. Chat,
  agents and notify loops keep the old handling of an empty reply.
- **`read_channel` works in web and API chats.** It failed there with an
  error, because a web chat has no Discord history. In a web or API chat,
  `read_channel` without a `channel_id`, or with the chat's own ID, now reads
  that chat's stored conversation: the last `limit` messages (10 by default,
  up to 100), oldest first, with UTC times. The result says that this is not
  live channel history and, when older messages were compacted into a
  summary, that the summary is not reproduced. A loop or agent started from
  that chat reads the same
  conversation. A numeric Discord channel ID is read as before, and Discord
  chats are unchanged.

### Known limitations

- The coordinator cannot stop processes that leave the command's process
  group or session (`setsid`, daemons), and nothing stops the command if the
  coordinator itself is killed with SIGKILL or the host fails. During a
  network partition, the cleanup waits until the host's `sshd` notices that
  the channel has closed.

No configuration change or migration.

## [4.20.0] - 2026-10-20

### Changed

- **Killing an agent now stops the background jobs it started.** `kill_agent`
  used to cancel the agent and leave its `manage_process` jobs running: in a
  live test, a killed agent's `sleep 300` kept running until its parent found
  and killed it. Killing agents with `kill_agent`, from the WebUI or through
  `/stop`'s turn cascade now fences them at once:
  - their new starts are refused, and a start still settling is stopped as
    soon as it registers;
  - their running jobs, and finished ones whose cleanup was never verified,
    are stopped through the normal kill path;
  - `kill_agent` reports what was stopped, what was still starting and what
    could not be confirmed. A remote job whose process group alone was verified
    empty keeps its `containment=process_group_only` caveat. The cleanup keeps
    running past that report; the WebUI and `/stop` log its outcome instead.

  Unchanged on purpose: an agent that completes, fails or times out does not
  stop its established jobs, so services an agent was asked to start keep
  running. A start whose call is cancelled before it settles (for example by a
  tool deadline) is cleaned up when it settles, since nothing will receive its
  reply.
- **An agent's remote start that may still be running stays owned until a
  teardown is proven.** Such a start lost its settlement and its teardown could
  not be verified. It keeps its host lease and a concurrency slot, and killing
  the agent or force-revoking the host retries the teardown. An in-place
  restart (WebUI self-update, setup wizard) is refused while such a start is
  unverified or an agent's start is still settling.
- **`search_audit` returns one result per tool call.** Every chat tool call
  writes a call record plus start and end events, and each was listed as its
  own row, so every call came with two phantom `by ? (denied, 0ms)` rows.
  - Records are grouped by call before filtering and the limit, and the limit
    counts calls.
  - Any record of a call can satisfy a filter, so every call the old search
    found is still found.
  - Lines show approval and outcome separately, and say when a keyword
    matched only the result text.
  - The `status` filter now matches, with the outcome names (`succeeded`,
    `failed`, `denied`, ...) and the aliases `error` and `success`.

  Raw `audit.search`, `GET /api/audit` and the WebUI audit view are unchanged.
- **A remote background start makes one direct SSH attempt**, with connection
  sharing off. Other process operations keep their retries. See the
  unreachable-host fix below.
- **The Discord typing indicator runs in the background.** A turn waited for
  the typing request twice per step, before the model call and before the tool
  batch: about 150 ms per tool batch, and up to a second when Discord was slow
  (170 such timeouts in October). One background keeper per turn now refreshes
  the indicator every 8 seconds and logs a failure once. Web and API turns,
  guest chat and loops are unchanged.

### Fixed

- **Raw `read_file` works on hosts whose login shell is zsh**, the macOS
  default. The raw transport set `$status`, which is read-only in zsh, so every
  raw read there failed with `read-only variable: status`.
- **A daily job at a fixed time runs once on the night clocks fall back.**
  After a 01:30 EDT run on 2026-11-01, the next run was computed as 01:30 EST,
  an hour later, so the job ran twice. As in cron, a job whose minute and hour
  fields start with a digit now skips the repeated copy of a time it already
  ran at, even when a later list element is a wildcard (`0,*/5 1 * * *`). A job
  whose minute or hour field starts with `*` (`*/15 * * * *`) still runs in both
  copies of the hour, and the spring-forward change is unchanged.
- **A remote start on an unreachable host fails fast and says nothing was
  started.** Starting a job on a sleeping laptop took about 81 seconds and
  ended `outcome unknown`: the start's last connect error proved nothing, and
  its teardown then waited on the dead host. When the single attempt reports
  only connect or name-resolution failures, the start now fails with `could
  not connect ... nothing was started, so retrying is safe`, and no teardown
  runs. Every other failure is still `outcome_unknown` with a teardown. This
  also removes the risk of a retried start running a job twice.
- **Hybrid knowledge search prefers an exact keyword match in a tie.** A word
  found in only one document came back second, behind an unrelated document:
  the semantic and keyword results tied on the fused score, and the semantic
  one was merged first. Exact ties now go to the keyword result, and knowledge
  results say how they matched (`similarity: 0.66`, `keyword match`, or both)
  instead of showing the fused score. Fused scores and payloads are otherwise
  unchanged. When a limit cuts through a tie, the keyword result is the one
  kept, so the returned set can differ from before.
- **`search_history` respects `limit`.** Session summary and segment matches
  were added without checking it (101 results for `limit: 3`). A blank query is
  now rejected like a missing one.
- **`manage_process` polls offer a continuation only when output was actually
  cut.** A preview that had already shown every retained byte still said
  `truncated=true` and offered a cursor back to the start (647 polls of
  finished jobs in October).
- **`apply_patch` keeps line endings right at the end of a file.** Lines added
  to an empty file got no final newline, and lines appended after an
  unterminated last line were glued onto it (`two` + `three` became
  `twothree`). Existing LF, CRLF and no-final-newline endings are kept byte for
  byte.
- **`read_file` rejects a directory.** Reading a directory, or a symlink to
  one, reported a successful empty range. It now fails with `<path> is a
  directory, not a file.` In numbered mode, gawk's warning about invalid
  multibyte data no longer lands inside the first line of the result.

### Known limitations

- `search_audit` identifies a call by its call ID, which has no generation.
  After a crash and resume, a provider can reuse a call ID, and the two
  executions can then show as one result.
- While `search_audit` scans, a call that is still open (no start record read
  yet) keeps its records in memory; only completed matches are bounded by the
  limit.
- A fixed-time cron job with a year-limited expression in a local time zone
  still falls back to UTC when croniter cannot find a next run.

No configuration change or migration.

## [4.19.2] - 2026-10-19

### Fixed

- **A local command that finished while Odin was busy no longer comes back as
  "Local command supervisor ownership lost".** Every local command runs under a
  small helper process that confirms the command and everything it started have
  exited. The helper reports that, waits up to two seconds for Odin's
  acknowledgement, then exits. When Odin's event loop was busy for longer than
  that (a slow maintenance pass, a large output being stored, heavy load), the
  acknowledgement came too late, and the finished command was reported as a
  failure with an uncertain outcome, although its output and exit code had
  arrived. This was 85% of the "ownership lost" tool failures that could be
  traced in a month of real use. `run_command`, `read_file`, `run_script` and
  the other foreground local commands now return the real output and exit code
  in that case.
  - Unchanged on purpose: the cleanup is still recorded as unverified (the
    warning, the in-place restart veto and the retained ownership all stay), so
    this is not a claim that cleanup was confirmed. Every other failure (a
    command or helper timeout, a protocol or helper error, cancellation) is
    reported exactly as before, and background processes (`manage_process`)
    behave as before.
  - The warning now names the failing stage, for example
    `Local supervisor settlement failed at ack (ConnectionResetError)`; the
    other stages are `worker wait` and `protocol`.

### Changed

- **The channel-history maintenance pass is about two seconds shorter.** About
  every five minutes of Discord activity, Odin checks his searchable channel
  history for inconsistencies, on the event loop, just before a reply is sent.
  One of those checks scanned the whole search table once per channel, which
  took about two seconds on an install with 76 channels and 117,000 indexed
  messages and grows with history. It now runs once per pass and finds exactly
  the same problems in rows written by the indexer itself, the only writer of
  that table in normal operation. If anything else adds a row during a pass,
  in a channel that has a log file, the next pass can detect it; whether it is
  then repaired follows the same rules as before. The other checks, the repair
  path and how often the pass runs are unchanged; if the combined check cannot
  run, the pass falls back to the per-channel checks.
- **Each maintenance pass logs one timing line**, for example
  `Housekeeping pass 12: 1.31s total; channel indexing 1.10s (indexed_count=0); turn-state sweeps 0.13s`.
  It contains no channel IDs or message content.

### Known limitations

- After a late acknowledgement, the command's cleanup is still recorded as
  unverified: its ownership record is kept until Odin stops, an in-place
  restart (WebUI self-update, setup wizard) is vetoed until then, and a
  background process (`manage_process`) affected this way still shows
  `unknown`.
- A background process whose exit was watched early and whose cleanup is
  unverified gets no finished time, so its retained output does not expire on
  schedule. This predates 4.19.2.
- Settlement failures at the worker-wait stage, and ACK-drain timeouts, are not
  covered by this fix. Earlier logs did not record the stage, so the past
  timeout warnings cannot all be called false failures.
- Other synchronous work can still hold the event loop: the turn-state
  retention sweeps (several seconds with a cold disk cache), storing very large
  tool outputs, and skills that run long in-process. This release fixes the
  reported result and shortens the maintenance pass; it does not guarantee the
  acknowledgement arrives within the helper's two-second wait.
- There is no event-loop stall monitor yet.
- `manage_process` still cannot stop a job whose processes run as another user
  (for example started with `sudo -u`); such a job stays `unknown`.

No configuration change or migration.

## [4.19.1] - 2026-10-18

### Changed

- **A full tool-output store now makes room instead of refusing new output.**
  Odin keeps a full copy of each large tool result for up to 24 hours, so he
  can page through it with `get_tool_output` after seeing its start and end.
  The store holds 64 MiB in total. Before, once it was full, every new large
  result lost its middle for good ("no continuation exists") while older
  results waited out their 24 hours; one busy day of agent work hit this 390
  times. Now, when a new result needs room, the oldest results expire early,
  oldest first, and only as far as the new one needs.
  - The cost: a result can become unreadable before its advertised
    `expires_at` when newer output needs the room, and reading it then says
    it expired, as before. `expires_at` is now the latest time a result stays
    readable, and `get_tool_output`'s description says "up to 24 hours".
  - A file bundle (MCP media and attachments) always leaves together with its
    manifest. While a result's files and text are being delivered together,
    the files are held, so neither that result's own text nor other work can
    evict them before the reply is out.
  - Unchanged: the 4 MiB per-result and 64 MiB total limits, the 24-hour
    maximum, reads never extending retention, and the refusal of a result
    that can never fit. No configuration change or migration; the existing
    store is used as is.

### Fixed

- **`apply_patch` says where an ambiguous context matched.** When a hunk's
  unchanged lines match in more than one place, the patch is still refused
  and nothing is written, but the error now lists up to five matching line
  numbers (as the file stands before the patch), each with the nearest
  less-indented line above it, quoted exactly, for orientation. The advice
  now fits which search was ambiguous: an `@@` anchor line that itself
  repeats, the context after a single anchor (that search runs to the end of
  the file), or an anchor chain, including one place reached through more
  than one chain. It also says that an `@@` anchor must equal one whole line,
  without tabs or other control characters. In 18 days of real use, 426
  patches hit this error and about 45% needed more than one more try.

## [4.19.0] - 2026-10-18

### Added

- **Spawned agents can report back while they work.** A new agent-only tool,
  `report_to_parent`, lets an agent queue an interim report for whoever spawned
  it: its parent agent, or the conversation (Discord, WebUI or API turn) that
  started it. The agent gets a receipt at once and keeps working; the receipt
  confirms queuing, not reading. A queued report never wakes the recipient's
  waits or interrupts its work. It is delivered at the recipient's next
  eligible step, in one message marked as agent-produced evidence, not
  instructions. The recipient can answer with `send_to_agent`, and final
  results stay the complete record.
  - Only spawned agents get the tool, at every depth. The main conversation,
    loops, schedules and skills never do, and no skill or MCP tool can take its
    name. `tools.disabled_tools` can turn it off.
  - Empty or whitespace-only reports and reports over 12,000 characters are
    refused. Reports are also refused when there is no recipient (a schedule
    or loop started the agent), when the recipient is stopping or closed, or
    when accepting the report would put the reports waiting there over 60,000
    characters after secret scrubbing. Refusals say why, and agents keep
    needed findings in their final result. Reports are refused, never
    truncated.
  - Waiting reports are held in memory. They are discarded, unread, when the
    recipient finishes, stops, is suspended or replaced, or Odin restarts, and
    they are never replayed. The sender's audit log and trajectory keep the
    report text either way. A report that is read joins the recipient's
    transcript and its normal checkpoint and compression handling. Each
    mailbox keeps its last 1,024 lifecycle records, which agents' trajectories
    include.
  - The WebUI Agents page shows each agent's pending child reports, and the
    audit log records each report's outcome, recipient and sequence.

### Changed

- **`spawn_agent` and `send_to_agent` name the report tool.** `spawn_agent` now
  ends: "When you want interim reports, tell spawned agents to use their
  agent-only report_to_parent tool, not send_to_agent. Reports may arrive at
  later steps without waking waits or interrupting work; reply with
  send_to_agent only if needed. Still collect final results." `send_to_agent`
  adds: "For interim reports to your spawner, use report_to_parent, not this
  tool." Upgrade note: the tool descriptions changed, so each existing
  conversation's next request misses the prompt cache once.
- **Upgrade: finish in-flight agents first.** Running agents and their waiting
  reports live in memory, and a restart does not resume them from saved
  trajectories (a package upgrade restarts Odin if it is running). Before
  upgrading, let agents finish and collect their results.

### Fixed

- **Calls an agent holds back now say why.** When a parent message, a stop or
  the lifetime limit comes before an agent's queued calls start, those calls
  are held back. All of them read "Error (not_executed): Not executed: agent
  stopped or parent correction queued before dispatch.", so agents that should
  carry on read that they might be stopped, and some reported blockers instead
  of retrying. Each held-back call now names its cause. The one an agent
  actually reads says a message from its parent arrived first, that the call
  neither failed nor was stopped, and to reissue it only if it still fits that
  message. In a live test, agents reissued 5 of 6 held-back calls at once and
  adjusted the sixth to the new instruction (before: 2 of 21), and none reported
  a blocker.
- **Agents, loops and schedules act as their real requester.** Inside agents,
  autonomous loops and scheduled runs, tools that read the requester turned
  every non-numeric identity, meaning API tokens and WebUI logins, into user
  `0`. Discord users were not affected. For API and WebUI identities:
  - `post_file`, and `analyze_image` with a host, checked host access for `0`
    (the install's default policy) instead of the requester's own;
  - agents, `delegate_task` jobs, loops and schedules started from there were
    registered to `0`, so their permission checks, host access, audit records
    and result ownership used `0`.

  They now use the real requester. Who it affects: installs where API tokens or
  WebUI logins use agents, loops or schedules. Depending on the install's
  default policy, that work could reach hosts or tools its requester could not,
  or be refused ones it could. Upgrade note: work registered to `0` before the
  upgrade, such as a schedule created inside an agent, keeps that owner;
  recreate it to run as its requester.

## [4.18.2] - 2026-10-16

### Fixed

- **The LLM page shows "Limit reached" whenever routing benches an account for
  its quota.** When the server names the window that reached its limit
  (`x-codex-rate-limit-reached-type`), routing treats that window as limited
  until its reset, also when its percentage reads lower. The page showed the
  window as healthy, and since 4.18.1 without "Quota check failed" either. Now:
  - that window shows "Limit reached";
  - a reached-limit signal with no window shows "Limit reached" instead of "—";
  - a 429 that its quota doesn't explain (for example, a type naming a window the
    reply didn't report) shows "Quota check failed" again.

  `/api/codex/status` gains `limited_windows`, and its `limit_reached` follows
  the same reading as routing (#666).
- **A stale sign-in no longer leaves "Quota check failed" after a restart.** The
  idle quota check now refreshes a rejected access token once, the way requests
  do, and checks again. It no longer records "HTTP 401" until its next run.

## [4.18.1] - 2026-10-16

### Fixed

- **A turn resumed after a reset keeps its own cache ID.** 4.18.0 gave every
  chat turn its channel session's current ID, including a preserved turn
  resumed after the conversation was reset, so the old turn's requests joined
  the new conversation's cache. A turn now keeps the ID it started with for
  its whole life, including the reply a skill hands off after an explicit
  `resume`. A turn resumed after a restart, when that ID is gone, gets its own
  new one, never the channel's current ID; a resume resolves its ID once, so
  other turns running meanwhile cannot change it.
- **An account at its usage limit no longer shows "Quota check failed".** The
  idle quota check counted the 429 that an exhausted account answers with as a
  failed check, so the LLM page showed "Quota check failed" under "Limit
  reached · Resets …". A 429 whose own quota headers show an exhausted window,
  or name the reached limit, now counts as a successful check; a 429 they
  don't explain still shows as a failure.

## [4.18.0] - 2026-10-16

### Changed

- **Codex requests now reuse the prompt cache.** Each conversation sends its
  own random ID (a UUID Odin generates) as the `session_id` header and as
  `prompt_cache_key`, so the ChatGPT backend keeps that conversation's cached
  prompt on one machine. Before this, Odin sent no such ID, and most
  follow-up requests inside a turn re-read the whole prompt: on one busy
  install, 27% of a week's Codex input came from the cache, and in a
  controlled test no follow-up request reused any of the previous prompt.
  With the ID, every follow-up request reused all of it (90% of follow-up
  input cached; 91% was the maximum possible). Cached input is read faster,
  and OpenAI's Codex credit rate card bills it at a twentieth of the uncached
  rate (GPT-6.1 Sol); OpenAI doesn't publish how included plan limits count it.
  - Chat turns use one ID per channel session, from history compaction before
    the turn to the reply after a skill hands off, and guest chats too.
    Resetting a session starts a new ID; a single-use API request's ID ends
    with it; IDs are kept in memory, so a restart starts new ones too.
  - Each spawned agent, autonomous loop and delegated background task has its
    own ID for its whole run, as does each background reflection. Requests made
    inside a turn, agent or loop, such as the completion judge, use its ID.
  - Image generation and the idle quota check send no ID.
- **Odin names himself on Codex requests.** Every request to the ChatGPT
  backend, including image generation and the quota check, now sends
  `originator: odin` and `User-Agent: odin (<os>; <arch>)` instead of no
  originator and the HTTP library's default user agent. The browser sign-in
  link now says `originator=odin` instead of `pi`. Device-code sign-in is
  unchanged.

## [4.17.0] - 2026-10-16

### Added

- **Spawned agents see images.** An agent that calls `analyze_image` now gets
  the picture as a real image, the way Odin's own turn does, through the path
  MCP images already take in agents. Until now an agent got an
  `unsupported_agent_image` error; before that, the picture reached it as
  base64 text, which a model cannot see and which filled its context.
  - The image reaches the model as a labelled image message. It never enters
    tool result text, trajectories, audit records or stored agent results.
  - An agent on a provider without vision sends the image as chat does. If the
    provider rejects it, the request fails with the provider's own error;
    there is no text fallback.
  - Computer-use tools stay unavailable to agents, as before: they need a
    grant agents don't hold. An agent can still capture the screen with a
    command and look at the file.

### Changed

- **Agents drop images only where a request would otherwise fail.** Images
  the model has already seen are replaced, oldest first, by a one-line note.
  - Triggers:
    - the context budget predicts the request won't fit and dropping seen
      images alone makes it fit;
    - the provider reports a context overflow that no text compaction step
      can shrink;
    - a Codex request would exceed OpenAI's documented 512 MB limit.
  - Order: for a provider context overflow, text compaction that can shrink
    the request comes before any image is dropped. For the request size
    limit, seen images go first, then text compaction, then unseen images.
  - Images the model hasn't seen yet are withheld, with an explicit note and
    without re-running the tool, only when nothing else lets the request fit.
  - While a request is being fitted (predictive or after an overflow), text
    compaction that summarizes image-bearing steps counts as dropping those
    images, and a request that only fit after dropping images records no new
    character ceiling or context-window evidence.
- **Codex request size.** An agent measures each Codex request where it
  assembles it, with the prompt and tools it really sends, against OpenAI's
  documented 512 MB request limit. A request over it is never sent: it is
  fitted as above, or the iteration fails with "Request exceeds the
  provider's size limit even without images". No limit is known for other
  providers, so none is applied to them.
- **The agent repetition check counts pixels.** Looking at a file again after
  its image changed is progress, not a repeated call.

### Fixed

- **A malformed image result becomes a short error, not text.** On the
  agent, autonomous-loop and scheduled-task path, an image result that cannot
  be delivered becomes a `malformed_image_result` error before any text
  delivery or audit, and never echoes the bad data. The main chat path keeps
  its existing handling.
- **Scheduled tool steps that return images** post their text plus
  `[N image(s) omitted from text output.]` instead of base64. Typed results
  keep their status and metadata.

### Upgrade notes

- No configuration changes.

## [4.16.0] - 2026-10-15

### Added

- **Steer a running chat turn over the API: `POST /api/chat/steer`.** It
  queues a correction for the caller's own running `/api/chat` turn: the
  identity's conversation, or the one named by `session_id`. The turn takes it
  at its next checkpoint, exactly as with Discord `/steer`, and the same rules
  apply: credentials are refused without echo, 4,000 characters, 128 messages
  per turn, nothing while the turn is stopping. Any token may steer its own
  turns, but only with the same tier, tool allowlist and host scope as the
  token the turn runs with: a narrower token that shares the user ID is
  refused (403). An admin token may steer any running turn, and may name a
  `channel_id` to reach one, a Discord channel's included. `wait_seconds` (up
  to 60) waits for the outcome: consumed, or the turn ended first.
  - Responses: 202 queued, 200 with the outcome, 409 when nothing is running
    to steer, 400 for bad input, 403 for `channel_id` without an admin token.
  - `/api/execute` turns, which the `odin` command-line client uses, are
    stateless and can't be steered.
  - See `docs/chat-steering.md`.

### Fixed

- **Background-process commands no longer pick up stray text.** Odin sends
  `manage_process` to the model with a separate shape per action, so a start
  ends right after its command. Before, the command was followed by six
  required empty fields. A model done with the command could not stop there,
  so a stray word, a period, or even a second command ended up inside it.
  Odin usually caught it and ran the command again.
  - Measured on the live endpoint with Odin's request shape: stray text on 14
    of 60 gpt-6-astra (medium) and 4 of 20 gpt-6.1-sol (xhigh) process starts
    before, and on 0 of 60 and 0 of 20 after.
  - What the model fills in changed, not what the tool accepts. Arguments,
    audit entries and history are unchanged.
  - Each request carries about 3,000 more characters of tool definitions.
- **Concurrent reads on shared SQLite connections.** The search index, the
  session archive store, the knowledge store and the turn-state store each
  share one connection across worker threads, and only their writes were
  serialized. Overlapping reads could fail with `InterfaceError: bad parameter
  or other API misuse`, or quietly return wrong answers:
  - the knowledge list came back empty while a document was being saved, and a
    saved document could fail its durability check;
  - an indexed session archive read back as missing;
  - a saved checkpoint read back as missing, so resuming an interrupted turn
    could fail;
  - search-index lookups failed during archive backfills.

  The search index, session archive and knowledge stores now hold their lock
  for every use of the connection, reads included. A write can hold it for a
  while, so the health and resource-usage pages, the `list_knowledge` tool,
  background tasks and imports now read the knowledge store from a worker
  thread instead of the event loop. The turn-state store turns off its
  statement cache (python/cpython#118172), which is what broke its concurrent
  reads.

## [4.15.1] - 2026-10-14

### Fixed

- **`validate_action` now uses the macOS checks for hosts declared `os: macos`.**
  v4.15.0 added macOS port, service and log probes, but the tool never passed
  the target's declared OS to them. Every host got the Linux probes and the
  Linux evaluation, so on a Mac a running launchd job failed its service check
  and log checks errored (`journalctl` not found). Each check now binds one host
  lease before its command is built. The declared OS of the target that runs
  the probe chooses both the probe and its evaluation, even while the host is
  re-enrolled. Linux hosts are unchanged. (#660)

## [4.15.0] - 2026-10-14

### Upgrade notes

- **Hosts declared `os: macos` get macOS validation probes.** `validate_action`
  chooses its probes by the target host's declared OS, not Odin's own:
  - port checks bound the same Bash `/dev/tcp` probe with Perl's `alarm`, so a
    stock Mac needs no GNU coreutils;
  - service checks use `launchctl print`: a bare label means `system/<label>`,
    and `gui/<uid>/<label>` names a user's job. The default expectation
    `active` reads as launchd's `running`. A job launchd doesn't know is an
    error, not a stopped service;
  - log checks read the unified log (`log show`) and match message text only,
    never its header, timestamps or process prefixes.

  Linux hosts' port, service and process probes are byte-for-byte unchanged.
- **Linux log checks read the journal once.** Their output and exit status now
  come from a single `journalctl` query, captured in private temporary files. A
  read that fails is reported as an error instead of an empty match, so a
  `log_absent` check can no longer pass on a journal it couldn't read.
- **File transports use `chmod -- 600 FILES`** (raw `read_file` and both
  `apply_patch` transports). It means the same on GNU and works on BSD and macOS
  `chmod`, which stopped at the previous order.

### Added

- **`apply_patch` on macOS hosts.** The remote runner supports Python 3.9 and
  newer, including Apple's `/usr/bin/python3`, and uses `renameatx_np(RENAME_EXCL)`
  for its atomic no-replace rename on macOS. Linux keeps `renameat2`
  (`RENAME_NOREPLACE`) exactly as before. A filesystem without a native no-replace
  rename still refuses; there is no unsafe fallback.
- `docs/managed-host-platforms.md` describes what each platform's probes and
  transports require.

### Fixed

- **Case-only moves on case-insensitive volumes** (APFS, for example) apply
  instead of refusing as a collision. A different file, or a hard link to the
  source under another name, still refuses before any change. Rollback restores
  the source's actual spelling. (#657)
- **Trust files whose paths contain spaces, quotes or backslashes** reach OpenSSH
  as one file, for one-shot commands, pooled connections, binary reads and host
  enrollment. Ordinary paths keep their exact option text. (#655)
- **A failed host test no longer reports a platform it never observed**, and an
  abandoned enrollment candidate's temporary trust file is removed when the
  candidate is discarded or expires. Trust that a host or another pending
  candidate still uses is never removed. (#658)
- **Log checks no longer lose the journal query's status** (#656), as described
  under Upgrade notes.

## [4.14.0] - 2026-10-11

### Upgrade notes

- **Numeric settings are checked when saved.** Integer settings reject booleans,
  fractional values and numeric strings; numeric settings have explicit bounds.
  Existing configuration files still load through startup compatibility, with a
  warning for legacy values outside the new constraints and no automatic rewrite.
  Correct those values before saving the whole configuration.
- **Ordinary file deletes no longer inherit false HIGH labels from path names or
  later commands.** On strict hosts this also removes the corresponding false
  HIGH-risk denial. Genuine recursive/forced deletes and structural risk floors
  remain protected.
- **Native tool failures are now recorded as failures**, rather than successful
  calls containing an error message. Consumers of audit and task outcomes will
  see the corrected status. The message text is unchanged; one that doesn't
  already start with an error prefix now reaches the model marked
  `Error (tool reported failure):`.

### Added

- **`manage_list` can delete a list.** `delete` removes the list itself and refuses
  unknown lists. `clear` still empties a list without deleting it, and personal-list
  ownership checks still apply. Deleting the last migrated list does not resurrect
  the old grocery data.

### Changed

- **History search identifies where each hit came from**, with a channel name and
  ID or a DM label, and excludes the exact request that invoked the search before
  applying result limits. New session records retain channel and message identity;
  old uncached channels without saved metadata show an honest unknown-name label.
- **Knowledge full-text reconciliation is linear rather than quadratic.** It uses
  the existing index inventory, inserts missing chunks in one transaction, falls
  back to individual writes after a failed batch, and verifies the writes against
  a fresh inventory.

### Fixed

- **Session pruning preserves the archive restore would choose**, even when file
  modification times tie or disagree with archive timestamps.
- **Native image, file, knowledge, scheduling, agent and channel handlers preserve
  failure outcomes.** Valid empty results remain successful.
- **Knowledge search keeps working when embeddings fail.** Full-text hits remain
  available, with one warning per store; invalid queries and cancellation are not
  swallowed.
- **The governor recognizes recursive and force options only within the relevant
  `rm` command**, stops option scanning at `--`, and still recognizes GNU options
  after operands.
- **Aborted background tasks record their unexecuted remaining steps as skipped**,
  keeping progress counts, task details and terminal summaries consistent.
- **`fetch_url` retries once with a plain user agent on HTTP 403 or 406**, through
  the same guarded transport. Other responses do not trigger this retry.
- **Credential reloads replace stale account caches and quota state without a
  restart.** Removing, re-adding or replacing an account clears its old quota-check
  failure and snapshot. A successful reply clears only the serving account's
  failure, even if pool slots moved; a 429 or another account's success does not.
- **Native Hyprland loss tests build their own temporary guardian**, rather than
  requiring a leftover binary in `/tmp`. Clean CI retains real native coverage.

## [4.13.0] - 2026-10-01

### Upgrade notes

- **The command governor rates more dangerous command forms critical.** It now recognizes more forms of remote-script
  execution, uploads of sensitive local files to outside hosts, and requests to cloud instance-metadata endpoints.
  Installs with `governor.admin_can_override: true` still let admins run them, with the existing warning and audit
  label. On other installs, and for non-admin users, they are blocked. No command is rated or blocked lower than in
  4.12.0, and ordinary private and LAN uploads are unaffected.
- **`/api/processes` entries gain two fields:** `effective_shell` and `termination_reason`. Both are always present
  and are null when the value was not recorded. A normal exit has no termination reason. The change is additive.

### Added

- **Skills page: an Enable/Disable control on every skill card.**
  - The card shows whether a skill is enabled or disabled.
  - A disabled skill keeps View Code and Edit, and Test stays disabled until it is enabled again.
  - The change takes effect immediately in the tool catalog and the prompt.
- **Skills that fail to load can be deleted from the WebUI.** Their card shows the load error once, with a Delete
  button and no code or test controls. The model-facing `delete_skill` tool is unchanged.
- **The Processes page and API show each job's shell and, when recorded, how it ended.** `manage_process` poll output
  includes the shell when it is known.

### Changed

- **Codex tool-call history replays the model's own arguments.**
  - Within a turn, Odin sends back the exact argument text the model emitted for its earlier tool calls, instead of
    the normalized form. Before, the model could see its own calls contradict the tool schema (for example
    `http_probe` headers sent as a list and replayed as a map) and retry them.
  - The text is held in memory only (up to 256 KiB per call) and is never stored.
  - Execution, audit, storage and other providers are unchanged. A turn resumed after a restart replays the
    normalized form, as before.
- **Command classification is structural as well as textual.** The audit label and the enforcement decision come from
  the same assessment. Repeated classifications of the same command are cached, and large commands classify faster
  than in 4.12.0.
- **Tool calls returned together are ordered as the model emitted them.**

### Fixed

- **`apply_patch` no longer fails with "Argument list too long" on larger patches.**
  - Before, roughly 40–48 KiB of patch text exceeded Linux's per-argument limit, locally and on remote hosts.
  - A command over that limit is now sent compressed and unpacked by the host's `python3`.
  - A command that is still too large is refused before it runs, with nothing written.
  - Smaller patches send exactly the same command as before.
- **Skills page:** a failed skill's error no longer appears twice, and the View Code button only shows when there is
  code.

## [4.12.0] - 2026-10-01

### Upgrade notes

- **Local commands now run under bash by default.** The new `tools.command_shell` setting (`auto`, `bash` or `sh`,
  default `auto`) runs raw model- and skill-written local commands under bash when it is installed. Set
  `tools.command_shell: sh` to return to `/bin/sh` at once; new commands pick up the change without a restart. Review
  persisted automation (schedules, workflow steps, skill `run_on_host` literals) for dash-specific syntax before
  upgrading. Details are under Changed.
- **The usage store migrates from schema 3 to 4 on first start, one way.** Rolling back to 4.11.0 or earlier switches
  usage statistics off (the store itself is left untouched) until you upgrade again. Back up `data/usage/` before
  upgrading if you may roll back.
- **Open-file headroom.** The packaged `odin.service` already sets `LimitNOFILE=65536`; installs that run Odin from
  their own unit should use equivalent headroom, for example in a drop-in. New in this release, the `open_files`
  health component reports descriptor use against the soft limit and warns above 70%.
- **The system prompt lists only usable skills.** Disabled skills and skill files that fail to load are no longer
  listed in the prompt. `list_skills`, `/api/skills` and the WebUI still show every skill with its status.

### Added

- **"Stay logged in" survives restarts.** Ticked WebUI sessions can survive restarts for up to 30 days, subject to the
  configured inactivity timeout. The private session records (`data/web_sessions.json` and a key file, both 0600)
  store hashed session ids, identity and source metadata, timestamps, and either an HMAC credential digest or a
  dynamic-token issuer fingerprint; no bearer credentials are stored. Unticked sessions stay in memory only, and token
  rotation, revocation or logout still end sessions.
- **Browser waits are configurable per call.** `browser_click`, `browser_fill` and `browser_read_page` accept an
  optional `wait_timeout_seconds` (default 10 seconds), clamped to the new `browser.max_wait_timeout_seconds` (default
  and hard maximum 60).
- **Reasoning tokens are recorded** for Codex and OpenAI-compatible providers when the provider reports them, in usage
  accounting and generation records, and shown beside output tokens on the Usage page. Generations recorded before the
  upgrade show as unknown.
- **Listings show what the model needs.** `list_skills` shows each skill's status (loaded, disabled or failed to load)
  (#631), and `list_agents` shows each agent's model and effort.
- **An `open_files` health component** (see Upgrade notes).

### Changed

- Raw local model/skill commands and new background jobs now default to deterministic, non-login
  bash when available (`tools.command_shell: auto`), otherwise sh. The effective local shell appears in
  the tool descriptions and is kept in background process records; successful command and skill output is unchanged,
  with no shell footer. Explicit `bash` refuses before dispatch if unavailable.
  Set `tools.command_shell: sh` for immediate compatibility rollback. New jobs
  alone use a changed setting; retained records and running-job cleanup keep
  their original shell. Remote execution and explicit script interpreters are
  unchanged. Code-built internal commands, file/patch transports, script wrappers,
  HTTP wrappers and non-command validation probes stay `/bin/sh` without shell
  annotations. Workflows, schedules, delegated tasks, loops and agents inherit
  the setting only through raw command tools. Review persisted automation for
  dash-specific syntax before upgrade.
- Under bash, `echo` no longer interprets backslash escapes by default and
  `echo -e` is honoured; use `printf` for escapes. Unquoted `{a,b}` and numeric ranges such as
  `{1..5}` expand, and `$'…'` decodes ANSI-C escapes. Glob match order follows the locale
  (for example `LANG=en_US.UTF-8`), not raw byte order. A failed builtin's `$?`
  can differ: failed `cd` returns 2 under dash and 1 under bash. Error wording
  uses `bash: line 1:` rather than `/bin/sh: 1:`. `tools.command_shell: sh`
  remains the compatibility rollback.
- The descriptions of `run_command`, `run_command_multi`, `manage_process` and `validate_action` name the effective
  local shell in one sentence. `manage_process` also says that remote background jobs run under `/bin/sh`, and the
  others that remote commands use the remote account's login shell.
- Local command failures report what happened. Timeouts read `Command timed out (exit N)`, with the signal and
  termination reason when known, and local `validate_action` command checks report `timed out after Ns`. Remote
  command wording is unchanged.
- `parse_time` accepts the named clocks `noon` and `midnight`, and a clock with a day-part phrase such as
  `8 tonight`, `this evening at 8` or `11 in the morning`, including supported day words and explicit zones
  (`8 tonight ET`). A day-part phrase alone does not choose a time. `midnight` means the end of the selected day, so
  `tomorrow at midnight` is 00:00 on the day after tomorrow. Contradictions such as `8am tonight` or
  `20:00 in the morning` are rejected; 4.11.0 accepted some of them with the wrong time.
- The `create_skill` description states the full module contract (a `SKILL_DEFINITION` dict and
  `async def execute(inp, context)`) with a minimal example, instead of pointing at template files that are not
  shipped (#630).

### Fixed

- WebUI tabs return to the sign-in screen when their session ends, for example after a restart, instead of staying on
  "Unauthorized/Offline" (#633).
- Retained process output no longer holds an open file descriptor per job for 24 hours (#634).
- Changing, regenerating or deleting one API token no longer signs out every other API-token WebUI session, a
  regression since 4.11.0. A token's own change still ends its sessions and closes its WebSockets.
- "Test skill" in the WebUI runs as the signed-in user, with that user's host access and tier. It previously ran with
  no identity, so every host call was refused.
- Live Tail reads only the end of the audit log, off the event loop, instead of reading the whole file on every
  Logs-page connect.
- Removing a host-access entry is audited with the actor, the user id and the previous entry. Removing an absent entry
  returns 404 and writes nothing.
- `web_search` timeouts say the search timed out and after how long, and no error renders an empty message.
- Loop history no longer repeats the iteration prefix (`Iteration 2: Iteration 2: …`).
- The local command supervisor no longer loses ownership of a job when a process vanishes during descendant
  discovery, and it detects exits immediately instead of on its next poll.
- The command governor recognizes more bash syntax, including ANSI-C quoting (`$'…'`), brace expansion and process
  substitution. It remains a conservative classifier, not a full shell interpreter.
- The WebUI skills page labels skill files that fail to load ("failed to load", with the error) and hides the controls
  that cannot work for them.
- Native keyboard-focus tests are deterministic (#632).

## [4.11.0] - 2026-09-30

### Fixed

- Successful SSH or executor recovery retries now
  report success while retaining uncertainty about earlier dispatches. Emergency
  input release clears an `unknown_release` fence when the guardian ledger says
  released, with fresh consent still required; native target-continuity loss
  remains quarantined. Verified-empty remote process groups report clean exit
  or kill with an explicit process-group-only containment caveat, not a blanket
  unknown outcome. Unchanged durable legacy PDF imports reuse their basename
  source; changed or unverifiable legacy content requires an explicit source
  choice because historical imports did not retain originating URLs. Removed
  `grafana_alerts` config is silently tolerated, secured HTTP exceptions are
  re-raised rather than returned, and overview docs link authoritative inventory
  sources instead of stale totals and list all four computer-use handoffs.
- Missing local process handles no longer count as proof that descendants have
  exited. Unsettled records retain their host authority and block clean shutdown;
  restored read-only evidence does not attempt to terminate an old execution.
  A group-empty scan also stays unproven until the leader has been reaped, so a
  reap timeout or cancellation cannot publish a premature cleanup verdict.
- Scheduler reservations are revalidated against current identity and pause
  state before execution; malformed trigger filters no longer block valid
  schedules. Empty trigger subscriptions are rejected. Retry timestamps reflect
  the retry, clock-only reminders handle both daylight-saving fall-back
  instants, invalid 12-hour values are rejected, and 24-hour clocks may precede
  the day text. `parse_time` accepts `AM`/`PM` in any case after a space (such as
  `2:30 PM`, which 4.9.1 and 4.10.0 rejected as a timezone abbreviation) and
  dotted `a.m.`/`p.m.` markers, and rejects a bare 24-hour clock followed by
  words it cannot interpret instead of ignoring them. Workflow conditions run after empty successful output, scheduled
  native errors remain failures, deferred host defaults follow each tool's
  contract, nested skill inputs are checked against the selected skill schema,
  and `update_schedule` exposes workflow condition/failure-policy fields.
- Provider-declared incomplete Codex and Ollama responses are marked incomplete
  and failed without discarding partial text or retrying it away; complete long
  replies remain unchanged. Empty native Ollama output is an error. DeepSeek
  overflow classification applies to production-created clients, schema
  sanitization preserves keyword-named parameters, and bounded auxiliary
  qualification accepts expected truncated/empty probe responses. Compatible
  and Ollama accounting uses response-scoped model/token facts; canonical model
  selection reaches covered requests, borrowed auxiliary wrappers survive
  reloads, and one settled half-open circuit-breaker probe is admitted at a
  time. OpenRouter fallback limits account for every permitted route.
- Codex credential publication uses exclusive private temporary files and
  completes partial writes before replacing the destination. Manual login
  merges accounts rather than replacing the pool; failed merged writes preserve
  existing accounts. Refresh, administration and quota checks are fenced against
  account deletion, reordering, re-authentication and reloads. Authentication
  failure rotates away from a manually selected account, and displayed account
  indexes continue to identify the intended valid record when malformed entries
  are present.
- Tool execution preserves outcome uncertainty after ambiguous dispatch, inner
  timeouts and later retries; output text cannot forge execution metadata.
  Typed tool failures survive native, deferred and validation routes, retry exit
  status remains authoritative, `max_retries=0` still makes the initial SSH
  attempt, and streaming handles long lines and reaps children when consumers
  fail. Validation regexes run with a deadline off the event loop; numeric zero
  compares correctly, refused probes are not reported as executed, invalid HTTP
  probes acquire no host lease, and truncation/risk metadata tracks delivery and
  shared action-aware classification.
- Skills persist activation before publication; editing disabled skills keeps
  them disabled, and edit/delete operations target the loaded artifact.
  Requirements honor installed versions and extras, accept valid compound PEP
  508 constraints and reject unsafe forms. Skill host commands and selected
  skill invocation pass inherited admission and current-scope checks; validation
  uses requester tier and effective host. `systemctl` global options no longer
  hide lifecycle verbs from risk classification. Unsupported generic
  `SkillContext` calls are refused, its helper documentation distinguishes
  synchronous from asynchronous methods, and authorized retained results keep
  the complete output.
- Scoped memory reads and deletes honor explicit personal/global scope while
  omitted scope retains its previous behavior. Empty compaction uses a
  deterministic nonempty fallback; history eligibility is applied before
  result limits, and cross-channel fallback selects globally newest eligible
  records. API execution sessions remain ephemeral, owned scoped searches are
  available to their owner, and foreign scopes are rejected. PDF imports use URL
  identity by default; knowledge summaries compare authoritative snapshots,
  duplicate identifiers remain lossless, rolling summaries are recognized by
  APIs and metrics, cold embedding initialization leaves the event loop
  responsive, and hybrid fusion keeps the best-ranked payload.
- Learned entries with matching keys remain isolated by owner; edits and use
  extend expiry. Audit search/statistics and failure aggregates include retained
  rotations with stable coverage metadata, complete captured files and correctly
  framed diffs. Prompt totals include learned context. Prefix metrics identify
  unmeasured values instead of claiming upstream cache hits. Startup diagnostics
  validate knowledge database integrity and recognize static and dynamic API
  credentials without disclosure; tokenless HTTP readiness no longer depends
  on an unconfigured Discord gateway. Usage ingestion releases its lock after
  database-open failures, and resource counts use the configured session path.
- Computer recovery preserves incident lineage through emergency release,
  validates and archives qualified absence evidence, and reconciles only owned
  private evidence orphans. Clean resume publishes current recovery authority;
  status exposes bounded native recovery guidance without private handles.
  Expired inventory proofs and settled terminal caches are retired safely.
  Proven pre-input refusals restore eligible observations without weakening
  held-input or unknown-release fences, and isolated X11 preflight requires
  privilege only when configured to use it.
- Background process admission includes pending starts and unresolved owned
  executions. Process lifetimes bind exact generations; persistence failures
  trigger cleanup without abandoning lifecycle ownership, local leader exit is
  not completion until descendants settle, and remote cleanup failures remain
  explicitly unknown. Verified-empty remote process groups settle with a
  process-group-only caveat, not a claim that escaped descendants ended.
  Completed remote evidence retains its bounded retrieval deadline even when
  execution cleanup remains unknown. Explicit local termination claims success
  only after owned cleanup is proved. Remote stdin reports accepted bytes after
  partial writes, and cancelled SSH master
  closure retains its ownership handle for retry. Host-key mismatch quarantine
  survives unrelated inventory publication, host management publication is
  serialized, and CA enrollment verifies signing authorities and endpoint
  principals. `apply_patch` preserves untouched text boundaries, rejects
  nonregular files without blocking on FIFO open, and closes snapshots on
  semantic rejection.
- HTTP browser sessions are bound to credential origin and generation, expire
  when the originating credential is revoked or rotated, and lose anonymous
  development authority when authentication is enabled. Invalid static token
  tiers are refused rather than treated as administrator. Supported WebSocket
  authentication carriers use consistent credential precedence, login handles
  malformed JSON shapes, security headers cover raised HTTP responses, expired
  sessions are retired, and reconnecting WebSockets remain subject to chat rate
  limits. Process termination reports acknowledged outcomes. Failed self-update
  paths restore operator files. Observed WebSocket credential revocation is
  terminal for that transport, even if an old credential is later restored;
  schema-aliased mapping fields survive partial configuration saves and reload.
- Autonomous loop failures count toward the configured consecutive-failure
  limit; terminal findings and natural completion timing are preserved. Outbound
  per-target admission is serialized and first events work on young hosts.
  Scheduled digest fallback stays within message limits, resume selects the
  requester's own preserved work, and buffered intake retains attachments.
  Authorized retrieval preserves complete truncated text/PDF evidence while
  retaining existing ownership, channel, quota and expiry fences. Generated
  images reject incomplete PNGs and report upload failures as failures.
- Incus deployment syntax and required UI assets, wheel model-hint data, CLI
  failure exit codes, browser dependencies in official install paths, and the
  Debian SSH-key default and safe default-only upgrades are corrected. Browser
  runtimes are provisioned and qualified without enabling new capabilities;
  custom SSH keys remain untouched. Compose now supports atomic config
  persistence and safely migrates an existing single-file config without
  overwriting a newer directory config, preserving setup state and listener
  consent during relocation. Portable `odin-server` and `odin-client` commands
  are provided for every package type with documented migration guidance;
  `odin` now runs the API client consistently on every install type and the
  server uses `odin-server`. Old server-style `odin` invocations with a config
  file, `-c`, `--config` or `--env-file` refuse to send a prompt, explain the
  new server command, and exit nonzero. Existing Python/source server scripts
  and units must switch to `odin-server`; Debian client usage is unchanged.
- Configuration migrations no longer require an adjacent write for no-op
  completion, and ceiling migration preserves a newer acknowledged edit.
  Retired Codex model migration now covers canonical agent selectors,
  allowlists and hints. Existing legacy model/effort pairs continue to load with
  a warning when invalid; saves validate the effective canonical selector.
  Partial config saves update submitted leaves only; deleting a mapping entry
  requires the explicit `{ "$delete": true }` marker, while JSON `null` remains
  a value. Provider enable routes parse booleans correctly. Nonpositive tool
  timeouts and negative archive caps are rejected on save and tolerated at
  startup with warnings and safe defaults; explicit zero archive retention
  still means retain nothing. Legacy Kimi timeout adaptation is bounded, and
  legacy configs with an absent provider keep their selected main model.
- The WebUI coalesces model-save intent, fences stale provider/MCP/operational
  page requests, keeps Discord identity fields consistent, and supports native
  keyboard activation of user selection. Skill source highlighting preserves
  original text. Paused Live Tail retains at most 2,000 raw records and reports
  drops; relative-time filters advance only while active. Live Tail uses bounded
  RE2 syntax, with unsupported lookaround/backreferences reported rather than
  silently accepted. Trace filtering precedes result limits, schedule forms can
  submit workflow steps, and missed terminal events become explicitly unknown
  history rather than fabricated running or successful results. Stream
  correlation uses unique backend registry IDs and full invocation attribution.
- Agent repetition detection hashes the full canonical scrubbed evidence before
  delivery, so changing envelope IDs, cursors or previews cannot bypass the
  guard. Cancellation before an agent coroutine starts is durably settled as a
  killed trajectory. The default Codex agent catalog honors authored model
  selection hints.
- Tool catalogs now hide browser and knowledge tools when their backends are
  disabled; email visibility follows executor-effective startup configuration,
  and dynamic computer tools participate in built-in disablement. MCP discovery
  isolates invalid header schemas to the affected tool, rejects terminal
  newlines in header values, and preserves structured results without repeating
  equivalent JSON summaries. SMTP acceptance is retained across QUIT cleanup
  failures, failed IMAP searches are not reported as empty results, and image
  validation decodes complete PNG data under size limits before delivery.
- Removed native monitoring references were audited through current source,
  tests and documentation tooling; generated API references remain to be
  regenerated after campaign integration. Generic internal resource/token/pool
  metrics and `/api/pools` remain; no native Prometheus formatter or endpoint is
  implied by this removal.

### Changed

- Upgrade notes:
  - `odin` is now the API client on every install type, and the server command is
    `odin-server`. Python, source and Compose scripts or units that started the
    server with `odin <config>`, `-c`, `--config` or `--env-file` must switch to
    `odin-server`; those old invocations now refuse, explain the new command and
    exit nonzero without sending a prompt. Debian installs and units that run
    `python -m src` are unaffected.
  - A static `web.api_tokens` entry whose `tier` is not `admin`, `user` or `guest`
    is now refused instead of being treated as an administrator. Correct the tier.
  - Browser sessions end when the API token that created them is revoked or
    regenerated.
  - Partial `PUT /api/config` saves change only submitted leaves. Deleting a
    mapping entry needs the explicit `{ "$delete": true }` marker.
  - SMTP and IMAP now verify certificates by default (see below).
- Documentation now describes setup-wizard restart behavior, supported
  WebSocket authentication, managed Hyprland first use, current provider/model
  capabilities, Codex refresh behavior, tool/loop iteration limits and retired
  model migration accurately. Stale inventory counts and removed monitoring
  claims were removed.
- SMTP and IMAP verify server certificates and hostnames by default; operators
  using self-signed mail servers must explicitly opt out. Accepted email is not
  misreported if QUIT cleanup fails, and IMAP search failures are not treated as
  proof of message absence.
- The WebUI prevents stale responses from replacing newer selections and
  operational state; live-tail retention/filtering is bounded, trace filtering
  precedes result limits, schedule forms submit workflow steps, and execution
  call correlation uses complete invocation identity. Host CA enrollment UI
  identifies the expected fingerprint as the signing CA fingerprint.

### Removed
- Removed native Grafana alert receiving, remediation, management routes and
  scheduler trigger publication, the unauthenticated Prometheus `/metrics`
  endpoint and its exporters, and `SkillContext.query_prometheus`. Existing
  configuration keys are tolerated and ignored; component checks remain on
  `/health`. Legacy removed-source schedules remain readable but inert.
  External operator-configured MCP integrations are unchanged. There was no
  native Loki integration to remove.

## [4.10.0] - 2026-09-29

### Added

- `gpt-6.1-sol` is available in native Codex selectors and agent catalogues
  between `gpt-6-astra` and `gpt-6-sol`. Its measured usable input budget is
  921,849 tokens; efforts `low` through `max` are supported, while `none` is
  rejected.

### Changed

- Fresh installs default the main Codex model to `gpt-6.1-sol` (including the
  configuration template and WebUI new-form fallback). Existing installs keep
  their persisted or compatibility-default model; auxiliary and agent defaults
  and retired-model migration remain unchanged.
- Agents that choose their own model now rank `gpt-6.1-sol` ahead of `gpt-6-sol`,
  which the agent catalogue describes as the balanced tier rather than the default.
- Upgrade note: to move an existing install onto the new model, pick `gpt-6.1-sol`
  as the main model on the WebUI LLM page, and add it to the agent auto-model
  allowlist if you use one. Choose any effort except `none`.

## [4.9.1] - 2026-09-28

### Fixed

- `parse_time` honours a timezone written at the end of the expression
  instead of silently ignoring it. IANA zones (for example
  `America/New_York` or `Europe/London`), `EST`/`ET` and "New York time"
  are supported. Ambiguous or unknown zones (for example `PST`) are
  rejected with a clear error instead of being interpreted in the bot
  timezone. Expressions without a zone still use the configured `timezone`.
- `validate_action` `log_absent` and `log_present` checks no longer match
  their own invocation. Odin logs every tool call, including the check's
  pattern, so a check against Odin's own log (or the whole journal) could
  pass or fail on that line alone. `log_present` could report an event that
  never happened, and `log_absent` could fail on a pattern that never
  occurred. The check now ignores its own tool-call line.

### Changed

- `generate_image` returns the posted image's Discord attachment URL, so the
  model can inspect or reuse the image it just made in the same turn (for
  example with `analyze_image`). Only HTTPS URLs on Discord's attachment CDN
  are returned.

## [4.9.0] - 2026-09-28

### Fixed

- Runaway Codex generations are fixed. Since 4.2.0 every Codex tool was sent
  with `strict: false`, and GPT-6 Sol and Luna (occasionally older models)
  could fail to finish a tool call's arguments: the model kept writing inside
  the call, often as whitespace or its own internal text in an extra argument
  key. The generation then streamed until OpenAI cut it at about 15 minutes
  or an agent's 900-second limit retried it, or it finished with a garbage
  argument key that was dispatched. Codex tool calls are constrained to their
  schemas again. In replays of real failing agent contexts the 4.8.0
  behaviour degenerated in 10 of 20 attempts and this release in 0 of 20.
- Codex models can no longer invent tool arguments (for example a `timeout`
  on `run_command`) that were accepted and silently ignored.

### Changed

- Codex tool calls use strict (schema-constrained) function calling again.
  Optional arguments stay optional: the model sends `null` for "not
  provided" and Odin removes it before the tool runs, while explicit `false`,
  `0` and empty strings are kept.
- Codex tool-call arguments are validated against the tool's schema before
  anything runs. An invalid call returns an ordinary tool error to the model
  and nothing is executed.
- `http_probe` headers are a list of `{name, value}` entries, and header
  names that differ only in case are rejected. Callers that pass a
  name-to-value object (stored schedules, workflows, skills) keep working.
- `validate_action` check `expected` values must be an integer, a string, or
  a list of integers or strings (for example `[200, 204]`).
- Webhook triggers for `schedule_task` and `update_schedule` accept exactly
  `source`, `event`, `repo` and `alert_name`, in any combination, matched
  together.
- For Codex models, the `tool_input` of schedules, workflow steps and
  delegated tasks, and the `input` of `invoke_skill`, are sent as JSON text.
  Odin decodes it once and validates it against the target tool before
  storing or running it; placeholders such as `{var.name}` are checked after
  substitution. Stored schedules and workflows keep their format, and other
  providers still send objects.
- Skills and MCP tools: an explicitly closed input schema
  (`"additionalProperties": false`) is called with structured strict
  arguments. An open schema (the JSON Schema default) is called with one
  JSON-text argument, which Odin decodes and validates against the original
  schema, so what the skill receives is unchanged. A schema Odin cannot adapt
  stays non-strict and is logged. Skill authors who want structured arguments
  can add `"additionalProperties": false` to their input schema.
- `computer_act` is sent to Codex as a closed wrapper around one operation.
  The full action contract is still checked before any input; constraints
  the strict schema cannot express are enforced by that check.
- Each tool's strictness is logged once per schema version, and a built-in
  tool that the server does not confirm as strict logs a warning.

### Upgrade notes

- No configuration changes. Existing schedules, workflows, skills and MCP
  servers keep working. OpenAI-compatible and Ollama providers are unchanged
  apart from the tool-schema updates above.

## [4.8.0] - 2026-09-26

### Changed

- The WebUI LLM page lists only enabled providers' models. With the compatible
  provider and Ollama disabled, the Main, Agent and Auxiliary selectors show
  plain Codex options without group headers or the catalogue search, and the
  Agent auto-selection allowlist stays available. A saved model from a
  disabled provider stays visible as one labelled `Configured: … (provider
  disabled)` option with a warning; disabling a provider that a role uses
  warns before saving and never changes configuration; allowlist entries of a
  disabled provider stay in the ranked list as `Excluded: provider disabled`
  with configured and effective counts. With providers enabled the page
  behaves as before.
- Compatible and OpenRouter models budget chat, loop and agent history against
  the output each request actually reserves (the profile's maximum output,
  capped at 32,768 tokens), the same figure agent eligibility already used.
  Long tool-using turns keep more history before summarizing (DeepSeek V4 at
  the default 75%: 491,520 to 761,856 working tokens), so those turns send
  more input tokens per request; models whose declared output nearly equals
  their context window no longer run with no history budget and no overflow
  rescue. An agent whose compatible provider rejects a payload already below
  the provider-reported window now compacts instead of re-sending it. Codex is
  unchanged. To retain the previous smaller compatible working set, lower
  `openai_compatible.context_utilization` (about 48 for DeepSeek V4's previous
  491,520 tokens).
- One-time check, workflow and webhook schedules interrupted by a restart are
  now paused as inert rather than run again from the beginning. Their reason
  is shown to operators; set a new `run_at` to re-arm after checking effects.
  Reminders and digests still replay, and recurring schedules are unchanged.
  No action is required on upgrade.
- Documented webhook success, partial-delivery and retry behaviour for
  scheduled webhook actions and inbound webhooks.
- History search finds archived conversation summaries again; the first start
  after upgrading indexes existing archives in the background. Expect the
  session and full-text databases to grow during this one-time migration.

### Fixed

- OpenRouter models listed from the cached catalogue on the LLM page show the
  server's availability and agent-eligibility verdict instead of always
  appearing available.
- Computer-use requests refused before any input (unknown source IDs, export
  on an attached desktop, Hyprland target discovery failures, and stale or
  unknown session references) now report `not_dispatched` with a safe next
  step instead of unknown-outcome RELEASE-ALL guidance. Such refusals no longer
  cancel a running session, including another session in the same channel.
  Successful computer calls are audited with a success reason code rather
  than `computer_rejected`.
- `email_send` reports recipients the mail server refused (To, CC or BCC)
  instead of claiming the message went to everyone; a partial send is reported,
  never retried.
- `email_read` no longer shows a text attachment as the message body, and its
  attachment list follows the MIME disposition (any capitalisation) instead of
  a text match.
- `http_probe` sends request bodies starting with `@` literally instead of
  uploading a file, and rejects header names starting with `@`. Such bodies
  require curl 7.43 or newer on the probing host.
- `validate_action` process checks no longer find their own command instead of
  the target process; a matching ancestor still counts. Missing `pgrep` and
  unusable patterns now report errors rather than false health.
- `validate_action` log checks report an error when the journal cannot be read
  or is only partly readable instead of claiming it is clean. Invalid patterns
  report errors and journalctl notices no longer count as log lines. Operators
  whose service user lacks journal access must grant it (for example via the
  `systemd-journal` group) before relying on these checks.
- `validate_action` HTTP checks accept explicitly expected 4xx/5xx statuses;
  connection failures and timeouts never count as a received status.
- The release workflow rejects tags that are not `vMAJOR.MINOR.PATCH` before
  touching package metadata, and passes a validated version to shell steps as
  data rather than embedding tag text in a command.
- Documentation and `scripts/monitor.sh` now point to standard output and the
  systemd journal rather than a log file Odin never writes. Fresh packages since
  v4.0.0 start immediately in loopback-only bootstrap mode; the computer-use
  handoff and install pages now say so.
- Logging in to the WebUI without **Stay logged in** now replaces an older
  saved login, so reloading after a restart retains the new session instead of
  returning to the login screen. A persistent login also clears the tab's old
  session-only credential.
- Compatible endpoints configured for GLM preserved thinking now count replayed
  reasoning when sizing context, so history is summarized before it overflows
  and overflow recovery no longer claims a fit while that reasoning is still
  sent; replayed reasoning is never shortened or edited.
- Verify integrity checks every retained rotated audit file, not only the active
  one, and lists each file's result (verified, predates signing, break at line N,
  unreadable, missing); files are streamed in a worker thread instead of read into
  memory.
- A tool that hit its time limit no longer lets the turn continue when its
  ledger record could not be saved; the turn stops with an error, as every
  other ledger write failure already does.
- Resuming interrupted work no longer leaves a tool call unanswered, or answers
  it with an earlier call's result, when a model provider reuses tool-call IDs
  across replies. Agents also accept IDs reused across separate replies while
  still refusing duplicates within one reply.
- Scheduled digests report disk and memory again. They run under the schedule's
  identity (the creator, or the `scheduler` system identity) and list hosts they
  cannot reach as collection failures.
- Grafana-triggered schedules with an alert name now match any alert in a
  notification, not just the first; each schedule still runs once per
  notification.
- Browser tool descriptions state that every call starts a fresh browser session:
  `browser_click` no longer suggests reading the clicked page with a later
  `browser_read_page`, `browser_fill` points to `submit=true`, and
  `browser_evaluate` notes that navigation it starts is not awaited. Browser
  behaviour is unchanged.
- Compressed tool history labels failed calls with a short reason (for example
  `run_command→ERR (blocked)`, `→ERR (timed out)` or `→ERR (disallowed host)`)
  instead of incorrectly marking these failures OK; Recent Actions marks
  failed calls ERROR. Successful calls with explicit outcome metadata remain OK.
- Long replies split around code blocks keep their formatting: text after a
  block no longer shows as code, no message ends with an empty code block, and
  a split with a long language tag no longer creates an over-limit message.
  Truncated workflow and loop posts close open code blocks before the marker.
- `parse_time` uses every part of an expression, including compound durations
  (`in 1 hour 30 minutes`), a day after a time (`5pm tomorrow`), a time after a
  weekday (`friday 3pm`), and `in 2 days at 9am`. Unused date or time words now
  return an error instead of silently scheduling the wrong time. Hours and
  minutes measure elapsed time across daylight-saving changes; days retain the
  local clock time.
- A cancelled knowledge, memory, list or learned write can no longer overwrite (or corrupt) a newer save that already succeeded.
- A failed knowledge ingest no longer leaves search hits for a document that was not stored or blocks that name; leftovers from earlier failures are removed at startup.
- Knowledge ingest reports failure when its version record cannot be saved, and re-ingesting the same content repairs a missing version snapshot.
- The Sessions page User ID filter now applies to every result source; summaries
  and index results that cannot be attributed are left out.

## [4.7.0] - 2026-09-24

### Added

- The System → Host Access page is redesigned. Each user row shows the Discord
  name, a Tier column, a compact host summary and the default host. An
  **Edit hosts** button on every row and on the Default Policy card opens a
  modal (full screen on phones) with search, a host checklist, an **All hosts**
  switch that also covers hosts added later, and a default-host picker that only
  offers allowed hosts. A search box filters the user list.
- Numeric Discord user IDs across the WebUI show the user's name and avatar,
  including users who no longer share a server with Odin (looked up by ID and
  cached through `GET /api/discord/users/{user_id}`).
- The Codex accounts table shows each account's quota windows as a bar that
  drains with usage, labelled with the remaining percentage and reset time. An
  idle-account check refreshes accounts that have not served a request recently.
- Malformed permission overrides can be repaired inline on Host Access with an
  explicitly chosen tier, and unusable API token entries can be removed from the
  API Tokens page. A removal is refused with 409 if the entry changed after it
  was displayed, and both actions are audited.

### Changed

- Codex failover is limit-aware: accounts known to be exhausted are skipped until
  their reported reset, and a 429 pauses an account until its reset. When every
  account is limited, the request still goes to the account whose limit resets
  first, and fresh quota data showing room clears a pause.
- Outbound webhooks may target private and homelab addresses, while cloud-metadata
  destinations remain blocked in every spelling. Redirects and DNS are validated
  at delivery, and webhook signatures are never forwarded to another origin.
- MCP calls keep the first response for a request ID on all transports; later
  responses are ignored with a payload-free warning. The handshake remains strict.
- The completion judge no longer imposes a 128-token output cap. Native Codex
  requests are unchanged; compatible and Ollama reasoning judges can use their
  normal output budget. Empty or ambiguous judge answers are logged as warnings.
- Knowledge ingestion splits unusually long words into bounded chunks. Existing
  documents are unchanged until re-ingested.

### Fixed

- Audit records for permission, token and host-access changes name the acting
  user instead of recording the WebUI session credential.
- Outbound webhook edits made in the API or WebUI persist across restarts. Each
  save changes only the affected entry in `config.yml`, keeps comments and
  `${VAR}` references, never writes resolved secrets, and refuses with 409 when
  the entry changed on disk. Configured per-target TLS verification and secret
  scrubbing settings now apply at startup.
- Basic-auth passwords in webhook URLs are masked in the webhook listing and in
  log lines, and the generic configuration route no longer accepts webhook
  targets.
- `/stop` removes its private deferred acknowledgement after Odin's public stop
  message is delivered, avoiding a duplicate private notification.
- Quota windows that report no duration are hidden and ignored by failover.
- Malformed permission overrides and API token records survive unrelated writes,
  with operator-visible diagnostics; existing effective tiers and token access
  are not changed.
- Trusted-proxy forwarding validates IP addresses, supports CIDR trust ranges,
  and walks the forwarded chain from the nearest proxy to prevent rate-limit
  bucket spoofing and inaccurate audit IPs.
- Concurrent knowledge ingests no longer bypass duplicate checks or add spurious
  versions; colliding chunk ID prefixes cannot overwrite chunks belonging to
  another source; whitespace-only paragraphs no longer produce empty chunks; and
  duplicate warnings are logged once.
- Usage coverage recovers from transient scan failures without a busy loop,
  detects oversized unfinished trajectory rows, and no longer drops rows at
  read-buffer boundaries.
- Computer-use audit and System Logs retain specific refusal reasons and input
  outcomes, including `target_changed_observe_again` and results that carry a
  screenshot, instead of collapsing them to a generic rejection.

### Removed

- Removed the System → Permissions page; per-user tiers are managed on Host
  Access. The permission API routes remain.
- Removed the unused standalone plan engine. The `python -m src.odin` plan
  runner is gone; remove any scripts or automation that invoke it when upgrading.
- Removed the Slack integration, its configuration fields, API routes and WebUI
  controls. Existing `slack:` configuration sections are ignored for upgrade
  compatibility; generic Slack-token redaction remains active.

## [4.6.0] - 2026-09-23

### Added

- Package upgrades now surface a versioned, mode-0600 configuration proposal and
  a private diff command without printing potentially secret YAML into install
  logs. Existing operator configuration is never rewritten.
- Release publishing now verifies the pinned nfpm package and requires a
  disposable-container `.deb` installation smoke before artifact upload.

### Changed

- Fresh installations select `gpt-6-sol` for main chat and `gpt-6-luna` for
  auxiliary work. Agents use an explicit per-spawn choice or configured agent
  model policy, with `gpt-6-sol` as the final fallback when no policy supplies
  a model.
  Existing unpinned installations retain their previous model defaults. Retired
  `gpt-5.5` and `gpt-5.3-codex-spark` selections migrate to `gpt-6-sol`.
- Agent spawn descriptions now rank GPT-6 Astra, Sol and Luna ahead of the
  previous generation and state the operator-approved tier guidance.
- Paused recurring schedules resume at the next defined interval, not by
  replaying a missed interval immediately.
- Knowledge re-ingestion distinguishes unchanged content and already-stored
  duplicates from storage failures.
- After tool use, a tool-less agent answer is checked for task completion. An
  incomplete answer gets up to three continuation nudges across the run; the
  next reply is accepted without another judge call. An answer still incomplete
  at the iteration cap fails rather than falsely completing. Classifier outages
  fail open. The completion judge runs on the auxiliary model for chat and agents.
- One-time schedules whose run time passes while paused are quarantined instead
  of firing when unpaused; setting a new run time re-arms them.
- X11 computer sessions can explicitly focus an application with
  `computer_act operation=focus`.
- Computer-use tools offer `inventory_targets` and its target fields only for
  an existing Hyprland session; other backends no longer advertise it.
- The computer-use tool description and operator guide state the
  alternate-input policy: a separately authorized input path may be evaluated
  when computer use is unavailable, but never used to route around an active
  safety guard or an unknown release.

### Fixed

- Force-revoking a host terminates its managed local processes; a process
  denied after startup is terminated or reported as an unverified outcome.
  Managed stdin follows host-specific strict command policy.
- Concurrent session-vector and FTS writes are serialized and rolled back on
  failure; trajectory reads no longer load entire daily partitions for
  bounded results.
- Package installation tightens the durable configuration file to mode 0600;
  the fresh template now matches the 12-hour WebUI session schema default.
- Auto-resumed turns balance Discord presence, and aborted tool streams are
  settled rather than leaving permanent active records.
- Tool timeout edits persist before updating live settings, apply to new calls
  only, and failures count toward tool-call attempts. Auxiliary fallback usage
  is recorded after the fallback actually executes.
- Bad persisted schedule timestamps quarantine only their own record. Skipped
  overlapping manual runs no longer claim to have run. Grafana remediation
  and cooldown state is periodically pruned after its semantic expiry.
- The Logs page Tool Activity preset now filters to tool records; overlapping
  search responses cannot replace newer results. Session checkbox keyboard
  selection no longer toggles the containing row.
- The Logs page Warnings+ preset shows WARNING, ERROR and CRITICAL records
  instead of WARNING only.
- Computer-use results and audit records carry the verified input outcome
  (`not_dispatched`, `released_verified` or `release_unknown`) separately from
  the failure reason. An action refused before any input is sent, such as one
  citing a superseded observation, now reports that nothing was dispatched and
  is safe to retry; RELEASE-ALL and operator intervention are reserved for an
  unverified release or an unknown outcome.

### Removed

- Removed the seven legacy Discord prefix-command cogs and disabled `!` prefix
  parsing. Scheduled-report reaction pagination remains registered.

## [4.5.0] - 2026-09-22

### Added

- Native Codex `gpt-6-sol` and `gpt-6-luna` selection for main, auxiliary, and
  agent models, including spawn catalogue guidance. Both accept all six reasoning
  efforts and use measured 921,799-token input-budget floors. Existing defaults
  are unchanged; selectors order GPT-6 Astra/Sol/Luna before the 5.6 family.

### Changed

- Discord page: the gateway card shows a state badge, and the token field follows
  the same pattern as the LLM credentials: a Configured pill, press Enter to
  replace, and a note saying whether the token uses the preferred environment
  storage or legacy storage. Global defaults render as compact aligned rows.
- `GET /api/discord/connection` adds `credential_usable` and
  `credential_preferred_storage`; the existing fields are unchanged for older
  clients. A refused connect now reads "no usable Discord credential".

### Fixed

- The Discord page's Runtime status always read "unknown" because it read the
  wrong response field. It now shows Connected, Connecting, Disconnected or
  Unavailable.
- An install whose working Discord token sat in legacy storage could not press
  Connect and was told no usable credential existed. Connect is now enabled by a
  usable token, and the page reports the storage format separately.

## [4.4.0] - 2026-09-21

### Added

- **Agents report what a generation is actually doing, not just that it is running.** A
  running agent now carries normalized progress telemetry: logical phase, physical request
  attempt and retry count, elapsed generation time, time since the last wire event, time since
  the last *substantive* delta, accumulated response size, tool-call counts, and how much
  partial work a retry discarded. `wait_for_agents` and `list_agents` both surface it, for
  example `generating for 85s; attempt 1; wire 0s ago; substantive 0s ago`. The separation of
  wire activity from substantive output is the point: a stream kept alive by keepalives while
  producing nothing is no longer indistinguishable from one making progress. The telemetry is
  machine-owned and agent-only - it never appends to an agent conversation, consumes an
  iteration, alters a response, exposes partial reasoning, or ends a turn, and the main chat
  path is unchanged.
- **Reasoning-token counts are captured** from compatible endpoints that report them, as a
  subset of output tokens rather than additional billed output.

### Changed

- **Compatible endpoints are now streamed.** `chat()` and `chat_with_tools()` share one SSE
  transport and accumulator. Delivery is still atomic - the response is streamed internally and
  returned only once terminal - so nothing about how a turn arrives has changed. Requests carry
  `stream_options.include_usage`, so usage, cache-token details and cost survive. A premature
  end of stream, a malformed terminal error, or a lost connection after partial data never
  returns that partial response as a completed turn.
- **UPGRADE NOTE: `openai_compatible.timeout` is migrated to two explicit fields.** A single
  ambiguous total is replaced by `request_timeout_seconds` (default 3600) and
  `stream_stall_timeout_seconds` (default 180), matching the shape the Codex transport has
  always used. An existing bare `timeout` becomes the stream-stall value while the total widens
  to 3600, and the migration is logged at startup stating exactly what it did. The rewrite is
  leaf-scoped and atomic: comments, placeholders, permissions, symlinks and unrelated keys are
  preserved, explicit new fields always win, and a concurrent newer edit is never overwritten.
  It runs once and is idempotent across restarts. No operator action is required.
- **An endpoint that cannot stream now fails qualification with a clear error** instead of
  silently falling back to a blind non-streaming request. The reload probe exercises the
  streaming path itself, so it cannot bless an endpoint whose production transport would not
  work.
- **Ordinary source edits no longer force an operational validation step.** `apply_patch` was
  treated as an operational mutation on every call, which injected a mandatory `validate_action`
  turn after each patch on the chat path. Measured over fifteen days that cost 1,848 calls, 98%
  of them occupying a dedicated model iteration, around 8.5% of all chat generations and roughly
  26 minutes of added latency per day - while about a quarter of the resulting checks fell in
  categories that had never once failed. Editing a file is not by itself an operational change.
  Operational command detection, `email_send`, and validation enforcement for genuine
  deployments and service changes are all unaffected, and `validate_action` remains available
  whenever it is actually warranted.
- **An OpenRouter provider pin now honours the fallback setting.** The "allow fallback away from
  the pin" control was overridden whenever a pin existed, so it had no effect in precisely the
  case it described. A pin can now prefer its provider while still falling back when that
  provider is unavailable.

### Fixed

- **Long compatible generations were being destroyed and silently retried.** The compatible
  transport applied its timeout as a whole-request total with no stall detection, so any
  generation needing longer than the configured window - routinely the case for a
  reasoning-heavy model over a large context - was cancelled, had all of its work discarded, and
  was retried from scratch up to four times. Nothing surfaced this to the caller, the agent, or
  the operator beyond one journal warning with an empty message. A single agent run lost 27 of
  44 minutes this way across four iterations while appearing merely slow. With streaming plus a
  stall bound, a generation producing 41,110 output tokens now completes without a single
  timeout.

## [4.3.0] - 2026-09-21

### Changed

- **An agent model must now be chosen explicitly when the agent model setting is
  `auto`.** `auto` means "choose per spawn", so `spawn_agent` marks `model` as required
  and no longer offers to fall back to a configured default. This is the behaviour
  change in this release: a caller that previously omitted the field now receives
  `model is required when agents.model is auto; choose an eligible model explicitly`.
  Nothing changes for the other two settings - a concrete agent model still runs exactly
  that model, and an unset (inherit) agent model still follows the main model. Operators
  who want inheritance should set a concrete model or leave the setting unset rather
  than `auto`. Existing scheduled workflows whose stored steps omit a model keep working:
  they resolve to an eligible candidate rather than failing.

### Fixed

- **The agent model allowlist could be bypassed completely by omitting the model.** The
  allowlist constrained only an explicit per-spawn selection. A spawn naming a
  non-allowlisted model was correctly refused, but a spawn naming no model at all skipped
  the check entirely and ran whatever the configuration resolved to. On an install whose
  allowlist held only fast, inexpensive models, agents could still run the main model on
  every spawn that left the field out - and the tool description actively invited that,
  ending with "Omit to use the configured agent model". The allowlist is now enforced on
  the resolved model, not just the requested one.
- **An inherited agent model read a configuration key that nothing had written since
  4.2.0.** Selecting the main model by model reference moved that choice to a new setting,
  but agent inheritance kept reading the older provider-scoped key. On any install whose
  operator changed the main model after upgrading, the two disagreed and agents silently
  inherited the stale value instead of the model actually in use. Both the schema and the
  runtime now resolve through one shared function.
- **A spawn could grant itself scheduled-workflow authority.** The marker distinguishing a
  scheduled dispatch was read from tool input, which the model supplies, so a spawn could
  include it and claim the higher scheduled iteration cap. Scheduled authority now comes
  from trusted execution context that a caller cannot forge.
- **Models from a disabled provider were still offered as agent candidates.** A disabled
  compatible or Ollama provider no longer contributes to the automatic candidate list.
- **A configuration that leaves no model able to run now says so.** When no candidate is
  available, `spawn_agent` is withheld from the catalogue and the reason is logged, rather
  than the tool being advertised with an unsatisfiable choice.
- **Configuration drift between spawn and execution is caught.** The eligibility check
  repeats when a generation is captured, so removing a model from the allowlist stops the
  next generation of an already-running agent from using it.

## [4.2.2] - 2026-09-21

### Fixed

- **The LLM configuration page no longer exhausts the API rate limit.** The live
  refresh added in 4.2.0 issued about ten requests every five seconds — roughly the
  entire 120-per-minute per-IP budget — so opening the agent model allowlist could
  return `rate limit exceeded`. It also re-fetched the OpenRouter catalogue (310 KB)
  and provider status (200 KB) on every tick. Polling now covers only live status and
  configuration, six requests every fifteen seconds; the model catalogues are
  near-static and load on mount and on an explicit refresh. The rate limit itself is
  unchanged — the page was wasteful, the limit was not wrong.


## [4.2.1] - 2026-09-21

### Fixed

- **Page-switching on scheduled report embeds works again.** The 4.1.0 cleanup that
  retired the generic Discord trigger cogs removed the only `on_raw_reaction_add`
  listener along with them, so control reactions on a paginated report were received
  by nothing. Reports still rendered, pagination state still persisted and the
  control reactions were still added — the pages simply never changed, and no error
  was logged. Pagination is now served by a dedicated listener rather than the
  retired generic trigger system, with a regression test that fails if nothing routes
  a reaction to the pagination service.


## [4.2.0] - 2026-09-20

Any OpenAI-compatible endpoint can now serve Odin, and agents can run on models
from different providers than the main thread. The Kimi-specific provider became
a generic compatible client, OpenRouter became a first-class preset with real
catalogue and routing support, and a neutral reasoning scale lets one control
drive effort across endpoints that each speak a different dialect.

### Added

- **Any OpenAI-compatible endpoint as a provider.** Supply a base URL, key and
  model; presets exist for DeepSeek, GLM/Z.AI, Qwen, DashScope, OpenAI, Moonshot
  and OpenRouter, and a custom endpoint works without one.
- **OpenRouter as a first-class preset**: browse the catalogue in the WebUI,
  derive a conservative per-model context profile from the endpoints that can
  actually serve it, pin a model to a specific provider, and rank routing
  preference while keeping vendor fallback.
- **Agent auto-model allowlist.** Choose exactly which models agents may select,
  in preference order, each with its own reasoning default. An empty allowlist
  keeps the previous behaviour.
- **Model selection hints.** Operator-written guidance for each allowlisted
  model, shown to Odin when it picks one, alongside measured facts (context,
  output ceiling, reasoning control).
- **A neutral reasoning scale** — `none`, `low`, `medium`, `high`, `xhigh`,
  `max` — translated to each endpoint's native vocabulary, so one control works
  across providers. Codex receives these natively; other endpoints receive their
  nearest supported equivalent.
- `openai_compatible.reasoning_effort` so a compatible **primary** model has a
  reasoning control, matching what agents already had.
- `ollama.num_ctx`, operator-visible, so prompts are no longer silently truncated
  to Ollama's default window.

### Changed

- **Per-model output caps.** Compatible requests derive their output budget from
  the model's profile instead of one global `max_tokens`, bounded at 32,768. The
  compatible **Max Tokens** field is gone from the WebUI because it no longer
  governs the request.
- **Iteration budgets by provider.** Codex agents keep 120 ordinary iterations;
  compatible agents receive the configured hard ceiling, because models that emit
  one short step per turn should not lose most of their budget to that style.
- `allow_fallbacks` now follows OpenRouter's own default of enabled, so a
  transient rate limit no longer kills an agent. An explicit per-model pin still
  forces fallbacks off.
- The LLM Config page refreshes while open, without overwriting a field you are
  editing, an open dialog, or an unsaved draft.
- Credential fields opt out of browser autofill and keep their styling if a
  browser ignores that.

### Fixed

- A truncated response is no longer reported as a completed agent. `finish_reason`
  of `length`, and a reply with neither text nor tool calls, now fail honestly and
  get one retry rather than presenting as an empty success.
- A Codex generation that consumes the iteration wall gets one fresh bounded
  retry instead of ending the agent.
- An unconfigured `temperature` is no longer sent, which had made every OpenAI
  reasoning model unroutable through OpenRouter's parameter filtering.
- `DeepSeekClient` accepts the per-model output cap argument; previously every
  request through the DeepSeek preset raised `TypeError`.
- Neutral reasoning no longer raises when an endpoint declares a vocabulary
  outside the Codex ladder.
- Profile derivation honours per-model pins, and reports limits from one real
  endpoint rather than combining the smallest context of one with the smallest
  output of another.
- Agent eligibility reserves the effective request cap instead of a model's
  theoretical maximum, which had excluded capable models.
- Saving OpenAI-compatible configuration works: `openrouter` and `model_profiles`
  serialize correctly, a failed client reload rolls back instead of reporting
  success, thinking mode persists, and a null `preset` no longer becomes the
  string `'None'` and block startup.
- The preset-to-dialect mapping lives in one place; one of its four copies had
  drifted and silently dropped reasoning control for DashScope.
- Health and startup diagnostics report the model actually serving rather than a
  configured fallback field.
- The OpenRouter catalogue route tolerates incomplete records instead of
  returning HTTP 500.

### Removed

- The Kimi-specific provider section, superseded by the generic compatible client.
  Existing `kimi:` configuration continues to load and is served by it.

### Upgrade notes

No action required. An existing `config.yml` loads unchanged; `ollama.num_ctx`
and `openai_compatible.reasoning_effort` take defaults. An install configured
only for Codex behaves exactly as before — the spawn surface, tool list and
effort tiers are byte-identical to 4.1.0.


### Added

- OpenAI-compatible endpoints can serve main, auxiliary, and agent generations
  independently of Codex chat. Agent Auto policy is a runtime-enforced ordered
  allowlist, and incompatible or under-budget models are not advertised.
- OpenRouter is a deliberate compatible-endpoint special case with catalogue
  profile auto-fill, authenticated per-route performance facts, per-model
  provider pinning, unified reasoning effort, real provider-reported cost, and
  measured cache-hit attribution by served upstream provider.

### Changed

- The LLM page uses one searchable grouped model catalogue and an OpenRouter
  list builder. Provider selection compares input/cache price, throughput,
  p50/p99 latency, quantization, tool support, and Odin's measured cache ratio
  instead of pretending the cheapest route is necessarily suitable for agents.

## [4.1.0] - 2026-09-18

A cleanup campaign: honest tool metadata, a timeout wall that finally honours
per-tool budgets, seven retired tools, and two authorization defects fixed.
Existing installations start unchanged — every removed configuration section is
tolerated silently and never rewritten — but capabilities are genuinely removed,
so read the upgrade notes.

### Upgrade notes

- **ComfyUI image generation is removed.** Only native OpenAI image generation
  remains, and it requires the Codex provider. `generate_image` no longer accepts
  `size`, `negative` or `model`: the native route selects its own dimensions and
  cannot honour those requests. Installations that generated exact-size images,
  used negative prompts, or selected a checkpoint lose those abilities. Existing
  `comfyui:` and `image.backend` configuration loads silently and is ignored.
- **Seven built-in tools are removed**: `git_ops`, `docker_ops`, `kubectl`,
  `terraform_ops`, `issue_tracker`, `spawn_loop_agents` and `collect_loop_agents`.
  The tool catalog is now 67 tools (20 core). Shell retains the underlying
  capability for the infrastructure wrappers; `issue_tracker` was unreachable in
  any case because no client was ever constructed.
- **Discord message and reaction schedule triggers are removed.** They were never
  delivered — nothing dispatched those events — while `schedule_task` advertised
  them and the scheduler accepted them, so a schedule could be created, report
  success and never fire. Stored schedules using them now load **paused and
  inert** with a stated reason rather than failing; give them valid timing to
  resume. Legacy `reaction_triggers:` and `message_triggers:` configuration loads
  silently.
- **Removing `git_ops` removes its push protections** — freshness preflight,
  exact source and destination binding, and a lease bound to the observed remote
  SHA. A command governor rule now blocks unconditional force pushes from the
  shell, but it is bounded shell recognition and does not reproduce those
  guarantees.

### Added

- A command governor rule blocking unconditional Git force pushes: `--force`,
  `-f`, bundled short flags and force-prefixed refspecs are refused, while
  `--force-with-lease` and `--force-if-includes` are not mistaken for them.
- Affordance metadata for `get_tool_output` and the three `computer_*` tools,
  which previously carried no footer at all, plus catalog decoration so
  dynamically appended computer definitions receive one.
- Corrupt authorization stores are preserved to timestamped sidecar backups
  instead of being overwritten.

### Changed

- **Tool affordance metadata is corrected across 36 entries.** The footers an
  assistant reads now match what the tools do. Notably `http_probe` and
  `validate_action` no longer claim `risk=none` while accepting arbitrary
  commands, the skill tools no longer claim `risk=medium` while loading caller
  Python, and tools that launch supervised work are classified by the work set in
  motion rather than by how quickly the call returns.
- Cost and latency may now be **omitted** for tools whose workload depends on the
  implementation they dispatch. An omitted dimension means unclassified — never
  free, instant or safe. The fallback for unknown tools assumes high risk.
- The Web listener exposure card reads durable authorization state, separates
  authorization from configured intent and the running socket, distinguishes
  pending from active exposure, and offers a reversible restrict-to-loopback path.

### Fixed

- **Per-tool timeouts are honoured on chat, autonomous loop, and agent paths.**
  Chat and loops previously used a single wall derived from
  `command_timeout_seconds`; agents received only the operator override map and
  therefore could not reach built-in budgets at all. The built-in 900-second
  budgets for `run_command` and `run_script` now reach every execution path, with
  the shared resolver's bounded recovery, dispatch, and settlement allowance.
- **Corrupt authorization stores no longer fail open or destroy the original.** A
  damaged `permissions.json` previously lost its overrides and fell back to the
  default tier, so a demoted user could read as an administrator; the next
  mutation then overwrote the corrupt file and the original was gone. Reads now
  degrade to the safest interpretation and mutations refuse with an explicit
  error.
- **A falsy requester identity no longer skips host access enforcement.** Host
  resolution and acquisition gated the check on a truthy requester, so work
  dispatched without one bypassed the fence entirely. Missing identity now fails
  closed; system work must present an explicit, host-scoped identity.

### Removed

- The ComfyUI image backend and its configuration.
- `git_ops`, `docker_ops`, `kubectl`, `terraform_ops`, `issue_tracker`,
  `spawn_loop_agents` and `collect_loop_agents`.
- The Discord message and reaction trigger cogs, their configuration sections,
  and the `discord_message` / `discord_reaction` schedule trigger sources.

## [4.0.0] - 2026-09-16

The onboarding, connection-lifecycle, Hyprland-foundations and model-retirement
campaign (PR #356). Existing installations keep working unchanged; read the
upgrade notes first because several defaults and behaviours change.

### Upgrade notes

- **Pre-existing installations start unchanged.** Source checkouts with `0775`
  directories, symlinked data directories, a working-directory `.env`, and legacy
  API token stores (symlinked, `0644`, or holding an invalid entry beside valid
  ones) all keep working. Group-writable ancestors log one diagnostic per
  directory and startup continues. No permission change or policy file is needed.
- **Automatic learning is now opt-in.** Configurations that omit
  `learning.enabled` load it off. An explicit `learning.enabled: true` stays on
  until an administrator switches it off in **Capabilities → Learned**. The
  switch applies live and governs both lesson generation and learned-context
  injection. Stored entries are retained. Deliberate memory (`memory_manage`,
  `memory.json`) is not affected.
- **Installations with no usable Web/API credential bind loopback only**, even
  if `web.host` is broader. Authenticated installations keep their configured
  listener. Widening a restricted installation requires the authenticated
  listener-consent procedure and an operator restart.
- **Retired models.** `gpt-5.5` and `gpt-5.3-codex-spark` are no longer
  selectable. Persisted selections migrate in memory to `gpt-5.6-terra` with a
  warning (an old image `outer_model` pin migrates to `gpt-6-astra`); the YAML is
  not rewritten. Explicit runtime requests for a retired model are rejected.
- **Gateway failure now stops the service.** If the attached Discord gateway
  task unexpectedly ends, Odin clears readiness and exits with status 1 so the
  process supervisor restarts it, instead of idling HTTP-only.
- **Slash commands are one global set** (`/stop`, `/steer`, `/status`, `/usage`,
  `/reload`) available in guilds and in bot DMs. Legacy per-guild copies are
  cleared at startup; global publication proceeds even if a guild cleanup fails.
- **Scheduler:** pure outbound HTTP webhook actions run without Discord;
  Discord-delivered actions still require a connected gateway.
- **Fresh package installs** start a loopback bootstrap service and complete
  setup in the WebUI (`http://127.0.0.1:<port>/ui/`, or through an SSH tunnel).
- `discord.py` is pinned to 2.7.1.

### Added

- WebUI-first onboarding: transient bootstrap service, installation-bound
  initialization state kept private under `data/initialization/`, and the
  `GET /api/setup/status`, `POST /api/setup/complete` and
  `POST /api/setup/listener` routes with a Setup page.
- Supervised Discord attachment with a connection supervisor and the
  administrator-only `GET`/`POST /api/discord/connection` routes (status,
  connect, detach). See `docs/discord-connection-lifecycle.md`.
- Live **Automatic learning** toggle in Capabilities → Learned.
- Hyprland (Wayland) computer-use foundations: validated compositor
  rediscovery, instance-scoped endpoints, managed plugin activation checks with
  root-required diagnostics, target inventory, quiet focus recovery, immutable
  startup grants, retained release receipts after a lost acknowledgement, and a
  scoped cross-compositor retirement witness. Full task-continuous compositor
  restart recovery is not claimed.
- Computer-use error guidance and local recovery modules with truthful
  `executed` versus `verified` outcomes and cleanup receipts.
- Bounded quiet-process waits: an iteration that only polls `manage_process`
  for 30–120 seconds is exempt from the repetition guard until the job's
  original deadline. See `docs/bounded-process-waits.md`.
- `GET /api/schedules/status`, and channel-less HTTP schedule actions in the API
  and the Schedules page.
- Development verification guide (`docs/testing.md`); parallel test execution
  in CI with `make test` / `make test-cov`.

### Changed

- Discord message sends retry only proven connect-phase connector failures;
  ambiguous transport errors are not replayed, so replies are never duplicated.
- API routes are administrator-only by default except explicit self-service
  routes. Listener widening requires a freshly entered raw admin credential.
  Credential rotation, deletion, demotion or session expiry revokes WebSocket
  authority. Corruption of the dynamic token store denies dynamic credentials
  only; otherwise-valid static credentials keep working and there is never an
  anonymous fallback.
- Computer use on X11: optional session-start fields that are null or blank
  mean absent; lifecycle and action tool descriptions state that a local ledger
  release is not a compositor acknowledgement; a capture failure clears stale
  observations and delivery authority.
- Initialization storage supports existing data layouts with canonical pinning
  of symlinked parents; lock or migration-write failures no longer prevent HTTP
  startup; a verified legacy installation keeps its authenticated API while only
  new durable setup or listener decisions wait for repaired storage.
- Setup changes to timezone, hosts and browser settings report the restart they
  require instead of applying silently.

### Fixed

- Six startup and lifecycle defects introduced during the campaign: a launch
  configuration alias losing workspace protection, a stale ready callback
  reversing a newer disconnect, onboarding credential binding not durable for
  every accepted YAML, setup configuration and runtime consumers disagreeing,
  gateway retirement waiting through reconnect backoff, and overlapping
  scheduled runs leaking reservation metadata.
- Initialization state cache invalidation on completion, bind writes,
  replacement, chmod and deletion; a vanished pending record can no longer
  become a completed legacy install.
- First Discord attach on an unqualified `discord.py` layout now uses the
  public library startup path.
- Post-commit recovery settlement runs outside the rollback handler; weakly held
  per-loop locks keep strong references for active owners; an unreachable setup
  status response and two nonexistent web-config callbacks were removed.
- Hyprland integration repairs: native inventory response fields, selection
  identity and geometry schemas, focus-loss recovery, and the guardian parser.
- Computer use on X11: a stroke batch cut short by the guardian's dispatch
  deadline with a confirmed input release is again recoverable, so Odin
  observes fresh and continues instead of stopping for operator intervention.
  Partial actions stay interrupted and are never replayed; unknown-release,
  ownership, focus and wrong-target failures remain terminal.

### Removed

- `gpt-5.5` and `gpt-5.3-codex-spark` from selectable models and catalogues.
- Learned-context injection by default (now behind the opt-in switch).

### Security

- Loopback-only bootstrap until authenticated listener consent; one-shot admin
  credential for widening, revalidated under the configuration transaction.
- Token store parsing fails closed on corruption without enabling anonymous
  access; computer operator routes revalidate the admin identity after every
  awaited boundary.
