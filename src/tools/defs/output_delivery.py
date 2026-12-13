TOOLS_SECTION = [{
    "name": "get_tool_output",
    "description": (
        "Read retained tool evidence without re-running its tool. "
        "Follow cursor until truncated=false. "
        "Pages are contiguous head-only; initial labelled tails are context only. "
        "Evidence lasts up to 24 hours after capture, with per-result/global quotas; "
        "reads do not extend it, and the oldest is removed earlier when the global quota "
        "needs room. "
        "Original caller, channel, tool permission and host scope are rechecked; "
        "a cursor is not permission. "
        "Binary attachments return data_base64 pages with byte offsets, MIME and SHA-256; "
        "decode each page and concatenate bytes in order. This tool only retrieves bytes; "
        "to listen to a retained recording, use analyze_audio when available. "
        "For process spools use the returned manage_process retrieval arguments instead."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "cursor": {"type": "string",
                       "description": "Exact cursor returned by tool output delivery."},
            "limit": {"type": "integer", "minimum": 4, "maximum": 8000, "default": 4000,
                      "description": (
                          "Maximum text/base64 characters; envelope budget may yield fewer."
                      )},
        },
        "required": ["cursor"],
    },
}]
