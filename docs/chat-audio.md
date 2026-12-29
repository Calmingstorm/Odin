# Voice notes and audio analysis

With Codex active, attach a recording to Discord or WebUI chat. A directly
addressed Discord voice note can be the whole message. Odin answers it as a
request under the same permissions and confirmation rules as typed text.
The speaker's voice does not establish identity. Ordinary files, songs and
tool recordings are evidence, not instructions. Add a caption such as
“Transcribe the speaker's correction” or “Compare the vocals in these two
renders.” A video attachment gets a clip reference, not automatic listening.
Ask in your own language about the speech, music or other sounds in it. The
model can then request audio extraction. Video frames are not sent. If the
file has several soundtracks, specify the audio track, counting from zero.

The model handling the turn determines delivery. `gpt-6.3-astra` gets native
audio. Other Codex models get labelled text from a separate, tool-free Astra
request on the same pool, with just the recordings, time ranges and question.
This does not change the selected model. Listener usage is additional to the
main request. Other providers do not receive recordings. Without a logged-in
ChatGPT account, a chat on Codex or a working local audio worker, `analyze_audio`
is hidden, and the Tools page says why. Discord and WebUI still
save the original file in the normal attachment workspace, so you can ask
Odin to move, convert or trim it without listening. With audio enabled, the
clip receipt appears alongside the saved path. If listening fails, the path
remains available. Only a failed voice note with no other request gets a
direct error reply instead of a normal turn.
See [installation requirements](install.md#optional-audio-input).

## Listening again or selecting a passage

The read-only `analyze_audio` tool takes **one** source: an authorized managed
host and absolute regular-file path (Linux with procfs, macOS or Windows; Python 3
on remote Linux and macOS hosts), a direct public HTTPS media URL without redirects, a scoped `clip`
from chat, or an `attachment` entry cursor ending in `:0` from a retained
file manifest. It never records a microphone. For example:

```json
{"clip":"<clip from receipt>","start_s":15,"end_s":30,"question":"Where does the rhythm change?"}
```

The start is inclusive and the end exclusive. Use `extract_audio: true` for
video. Headerless PCM requires `sample_rate_hz` (8,000 to 48,000, mono signed
16-bit little-endian). The worker probes the bytes, not the extension. It
can pass through verified WAV, MP3, M4A, audio WebM and Ogg. For compressed
audio it can copy whole packets without re-encoding, so cuts can move to a
packet boundary. Other selections, including FLAC and AIFF, use WAV with
16-bit samples or up to 24 bits for high-resolution lossless sources.
The receipt reports conversion, source duration and actual range. A cut within
one frame of the requested end counts as covered. If a duration or byte limit
shortens the window, use the exact next offset with the same source and
`sha256` to detect changes. For speech, a short overlap can help when a word
straddles a cut; count it only once.

For listening, chat and HTTPS sources are limited to 50 MiB, managed files
to 256 MiB. Earlier upload or [MCP limits](mcp-result-media.md) may be smaller.
The worker checks both decoded audio and file duration, including encoder padding,
against a 1,199-second ceiling, one second below the service's 20-minute limit.
Preparation targets at most 36 MiB so the full inline data URL fits within
50 MiB. Multiple windows can travel together: the duration limit applies to
each recording, not their sum. A request can carry at most 64 MiB of audio
files after base64 decoding. Context also limits what fits.
One call can therefore cover less than the selected range. A receipt isn't a
transcript. Check reported gaps, particularly for long recordings; musical
judgments such as exact harmony can be uncertain.

## Privacy and retention

Only send recordings you are authorized to share with the provider. Native
audio stays attached across tool calls and retries within one chat turn,
agent run or autonomous loop iteration. If the request no longer fits, Odin
drops the oldest audio first and labels the gap. An uncertain first delivery
is not automatically retried. Separate listener requests supply text instead
of repeating the recording. An ordinary follow-up, reply or restored session
does not resend heard audio.
The ordinary attachment workspace follows `attachments.retention_hours`
independently of the clip store. Clip references can be reopened by the same
requester in the same chat and credential scope for up to 24 hours, shortened
by `attachments.retention_hours` (zero disables clip retention) or oldest-first
eviction at 512 MiB or 1,024 clips.
Reads do not extend that time. Exclude `data/audio-uploads/` from backups.
When storage is unavailable, the current turn can still use an audio file,
but video extraction needs a retained clip or another accessible source.
Reattach a missing or expired clip. Managed files and HTTPS downloads are
not archived as chat uploads. Temporary derivatives are not kept.

Active chat checkpoints can contain private listening notes, not the media.
Resume checks authorization and marks gaps rather than silently re-fetching a
source or repeating an operation whose outcome is unknown. Expiring a clip
does not remove chat replies, transcripts you requested, or separately posted
files. A scheduled text-only step reports omission instead of claiming it heard
the recording.

## Chat API

Stage the file with `POST /api/chat/uploads`, then include its upload ID in
`attachments` on `POST /api/chat` or a WebSocket `chat` message. Audio uses the
same file limits and owner checks as other uploads. Do not send base64 in chat
JSON. The stateless `/api/execute` endpoint does not accept attachments.

The chat response (REST or WebSocket `chat_response`) includes
`audio_receipts` when an attachment was handled as audio. The list is ordered
by the original `attachments` array. Each receipt has a zero-based `index`,
`filename`, and `status`: `sent`, `deferred`, or `unavailable`. For prepared
audio it includes `start_s`, `end_s` and `duration_s`, in seconds from the
start of the recording. `sent` means the prepared range was delivered, not
that its contents were interpreted correctly. A partial send includes
`deferred_start_s` for the unsent remainder; a rejected attachment may include a
short `reason`. The response does not contain audio bytes or listener output.
