"""Tool definitions — http_probe … email_list_recent (slice 9/9 of the original TOOLS order).

RFC-004 P1: verbatim positional slice. ORDER IS BEHAVIOR (the tool
catalog feeds prompt assembly) — do not reorder, and do not move
tools between sections; the characterization contract pins the
concatenated order exactly.
"""

TOOLS_SECTION: list[dict] = [
    # --- HTTP probe ---
    {
        "name": "http_probe",
        "description": (
            "Probe an HTTP/HTTPS endpoint with timing, retries, and full response capture. "
            "Useful for API debugging, health checks, and latency measurement. "
            "Runs curl on a managed host (or locally if host omitted). "
            "Returns response headers, body, status code, and timing breakdown "
            "(DNS, connect, TLS, TTFB, total)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL to probe (http or https)",
                },
                "host": {
                    "type": "string",
                    "description": "Host alias to run curl from (omit to run locally)",
                },
                "method": {
                    "type": "string",
                    "description": "HTTP method (default GET)",
                    "enum": [
                        "GET",
                        "POST",
                        "PUT",
                        "DELETE",
                        "PATCH",
                        "HEAD",
                        "OPTIONS",
                    ],
                },
                "headers": {
                    "type": "array",
                    "description": "Request headers as name/value entries. "
                    "Case-insensitive duplicate names are rejected.",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}, "value": {"type": "string"}},
                        "required": ["name", "value"],
                    },
                },
                "body": {
                    "type": "string",
                    "description": "Request body string (for POST/PUT/PATCH). Max 50KB.",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Request timeout in seconds (default 30, max 120)",
                },
                "follow_redirects": {
                    "type": "boolean",
                    "description": "Follow HTTP redirects (default true)",
                },
                "verify_ssl": {
                    "type": "boolean",
                    "description": "Verify SSL certificates (default true)",
                },
                "retries": {
                    "type": "integer",
                    "description": "Number of retries on failure (default 0, max 5)",
                },
                "retry_delay": {
                    "type": "integer",
                    "description": "Delay between retries in seconds (default 1, max 30)",
                },
            },
            "required": ["url"],
        },
    },
    # --- Native image generation over the active Codex provider ---
    {
        "name": "generate_image",
        "description": (
            "Generates an image from a text prompt with the native OpenAI image "
            "backend and posts it to Discord. Output dimensions and aspect ratio "
            "are selected by the provider."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Text description of the image to generate",
                },
            },
            "required": ["prompt"],
        },
    },
    # --- OpenAI Sound over the Codex login ---
    {
        "name": "generate_audio",
        "description": (
            "Generates original music, ambience, sound effects and speech with OpenAI Sound "
            "and posts the audio file to the chat. This is the Sound plugin's own generator "
            "(audiogen:generate-audio), available here as a tool: use it for new music without "
            "singing, effects and speech. It can't sing and takes no lyrics. Its speech can't "
            "be matched to a speaking mouth in a video. For speech give script and voice; "
            "voices come from audio_library. To make an earlier clip longer give continue_clip. "
            "Parts for a mix or a video: make each one separately with post false, then combine "
            "the files. To check a clip by ear, give analyze_audio (if available) its saved host "
            "and path, not its ID. At most 180 seconds, including the clip being continued. No "
            "MIDI or editable notes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "What to hear: sources or instruments, mood, tempo, how it "
                    "starts and ends. For speech: the delivery, not who speaks.",
                },
                "seconds": {
                    "type": "number",
                    "description": "Length in seconds, 0.1 to 180 in steps of 0.1. With "
                    "continue_clip only the added part: 5 makes the clip 5 seconds longer.",
                },
                "script": {
                    "type": "string",
                    "description": "Exact words to speak, directions in [brackets]. About 2.5 "
                    "words per second.",
                },
                "voice": {
                    "type": "string",
                    "description": "Voice ID from audio_library. Needed with script, except to "
                    "continue a clip.",
                },
                "continue_clip": {
                    "type": "string",
                    "description": "Clip ID to continue. The result is the whole longer clip. A "
                    "clip that speaks needs a script for the new part.",
                },
                "post": {
                    "type": "boolean",
                    "description": "False for a part you will mix or put in a video: it is "
                    "saved, not posted. Default true.",
                },
                "sections": {
                    "type": "array",
                    "description": "Timed parts of the clip.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string", "description": "What to hear."},
                            "start": {"type": "number", "description": "Start second."},
                            "end": {"type": "number", "description": "End second."},
                            "label": {"type": "string", "description": "Name, e.g. Intro."},
                        },
                        "required": ["description", "start", "end"],
                    },
                },
                "genres": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Up to five genres.",
                },
                "instruments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Up to five instruments.",
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Up to five style cues.",
                },
                "language": {"type": "string", "description": "Language of the speech."},
                "seed": {
                    "type": "integer",
                    "description": "Reuse a seed for a similar take.",
                },
                "guidance": {
                    "type": "number",
                    "description": "Up to 5: how closely to follow the description.",
                },
            },
            "required": ["description", "seconds"],
        },
    },
    {
        "name": "audio_library",
        "description": (
            "Voices and earlier clips of OpenAI Sound. voices: search the ready-made and saved "
            "voices. try_voice: save a voice's sample as a file. save_voice: make and keep a "
            "new voice from a description (it cannot be deleted here). clips: earlier clips. "
            "get_clip: fetch an earlier or unfinished clip again."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["voices", "try_voice", "save_voice", "clips", "get_clip"],
                    "description": "What to do.",
                },
                "voice": {"type": "string", "description": "Voice ID, for try_voice."},
                "clip": {"type": "string", "description": "Clip ID, for get_clip."},
                "description": {
                    "type": "string",
                    "description": "The new voice, for save_voice.",
                },
                "script": {
                    "type": "string",
                    "description": "Sample sentence of 25 to 30 words, for save_voice.",
                },
                "search": {
                    "type": "string",
                    "description": "Words that describe the voice or clip, e.g. calm older man.",
                },
                "after": {
                    "type": "string",
                    "description": "Continue a long list from here.",
                },
                "post": {
                    "type": "boolean",
                    "description": "True to also post the file of try_voice or get_clip. "
                    "Default false.",
                },
            },
            "required": ["action"],
        },
    },
    # --- Post-action validation ---
    {
        "name": "validate_action",
        "is_core": True,
        "description": (
            "Runs a bundle of validation checks after an operational change (deploy, "
            "restart, config "
            "push, migration) to confirm the system is actually healthy — not just "
            "that the preceding "
            "commands returned exit 0. Checks run concurrently on managed hosts. "
            "Never blocks; verdict "
            "is informational. Verdict: 'pass' (all OK), 'degraded' (only warn-severity failures), "
            "'fail' (≥1 critical failure), 'error' (every check errored — likely config issue). "
            "ALWAYS call this automatically after deploys, service restarts, "
            "container replacements, "
            "compose up/down, config writes to running services, firewall changes, DNS updates, "
            "schema migrations — do not wait to be asked.\n"
            "\n"
            "Check types:\n"
            "  http            target=URL, expected=status code or list "
            "(default [200,201,204,301,302,307,308])\n"
            "  port            target='host:port' or just 'port' (implies 127.0.0.1)\n"
            "  service         target=systemd unit name on Linux; on macOS use a launchd label "
            "(defaults to system/label), system/label, or gui/UID/label. "
            "expected='active' or list of states; 'active' maps to 'running' on macOS\n"
            "  process         target=pgrep pattern\n"
            "  log_absent      target='unit=NAME:PATTERN' or plain regex — passes if "
            "pattern NOT found\n"
            "  log_present     same target format — passes if pattern IS found\n"
            "  command         target=shell command, compare='exit_zero'|'exit_nonzero'"
            "|'contains'|'not_contains'|'equals'|'regex_match'\n"
            "\n"
            "Each check: {type, target, severity?, host?, expected?, compare?, "
            "window_seconds?, timeout_seconds?, name?}.\n"
            "Severity 'critical' (default), 'warn', or 'info'. Only critical failures "
            "flip verdict to 'fail'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "bundle_name": {
                    "type": "string",
                    "description": "Short label for this bundle (e.g. 'after_nginx_restart')",
                },
                "default_host": {
                    "type": "string",
                    "description": (
                        "Host alias used for any check without an explicit 'host'. "
                        "Uses the requester's explicit default-host policy when omitted."
                    ),
                },
                "grace_seconds": {
                    "type": "integer",
                    "description": (
                        "Optional wait before running checks (0-60), to let services settle."
                    ),
                },
                "max_parallel": {
                    "type": "integer",
                    "description": (
                        "Max concurrent checks within this bundle (default 12, cap 25). "
                        "Use a lower value when validating against a "
                        "resource-constrained host."
                    ),
                },
                "format": {
                    "type": "string",
                    "description": (
                        "Output format: 'summary' (human-readable, default) or 'json' "
                        "(full structured report)."
                    ),
                },
                "checks": {
                    "type": "array",
                    "description": "List of validation checks (max 25).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "description": (
                                    "http|port|service|process|log_absent|log_present|command"
                                ),
                            },
                            "target": {"type": "string"},
                            "expected": {
                                "description": (
                                    "Type-specific expectation: integer, string, integer list, "
                                    "or string list"
                                ),
                                "anyOf": [
                                    {"type": "integer"},
                                    {"type": "string"},
                                    {"type": "array", "items": {"type": "integer"}},
                                    {"type": "array", "items": {"type": "string"}},
                                ],
                            },
                            "severity": {
                                "type": "string",
                                "description": "critical (default) | warn | info",
                            },
                            "host": {"type": "string"},
                            "compare": {"type": "string"},
                            "window_seconds": {"type": "integer"},
                            "timeout_seconds": {"type": "integer"},
                            "name": {"type": "string"},
                        },
                        "required": ["type", "target"],
                    },
                },
            },
            "required": ["checks"],
        },
    },
    # --- Email tools (conditional on config.email.enabled) ---
    {
        "name": "email_send",
        "description": (
            "Send an email via SMTP. Returns the sent message ID and recipient "
            "list. Supports plain-text body, CC/BCC, reply-to, and file "
            "attachments from allowed directories."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Recipient email addresses",
                },
                "subject": {"type": "string", "description": "Email subject line"},
                "body": {"type": "string", "description": "Plain-text email body"},
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "CC recipients (optional)",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "BCC recipients (optional)",
                },
                "reply_to": {"type": "string", "description": "Reply-To address (optional)"},
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "File paths to attach (must be within allowed_attachment_dirs)",
                },
            },
            "required": ["to", "subject", "body"],
        },
    },
    {
        "name": "email_search",
        "description": (
            "Search email via IMAP. On Gmail, uses native Gmail search syntax "
            "(e.g. 'from:alice newer_than:7d has:attachment subject:invoice'). "
            "On other providers, uses standard IMAP SEARCH criteria "
            "(e.g. 'FROM \"alice\" SINCE 01-Jun-2026'). Returns message summaries."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "folder": {"type": "string", "description": "Mailbox folder (default: INBOX)"},
                "limit": {
                    "type": "integer",
                    "description": "Max results to return (default: 20)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "email_read",
        "description": (
            "Read a specific email by UID. Returns full headers, the body as text "
            "(HTML mail is converted; truncated to configured limit), and attachment metadata. "
            "Use email_search or email_list_recent to find UIDs first."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "Message UID from search/list results"},
                "folder": {"type": "string", "description": "Mailbox folder (default: INBOX)"},
                "links": {
                    "anyOf": [{"type": "boolean"}, {"type": "string", "pattern": r"^\s*$"}],
                    "description": (
                        "true adds a list of an HTML mail's links after the text: link text and "
                        "address, at most 100 (default false)"
                    ),
                },
            },
            "required": ["uid"],
        },
    },
    {
        "name": "email_list_recent",
        "description": (
            "List the most recent emails in a folder. Returns summaries with "
            "sender, subject, date, size, and flags. Use email_read for full content."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "Mailbox folder (default: INBOX)"},
                "limit": {
                    "type": "integer",
                    "description": "Number of recent messages (default: 10)",
                },
            },
        },
    },
]
