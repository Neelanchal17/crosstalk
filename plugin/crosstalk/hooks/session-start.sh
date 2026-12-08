#!/bin/sh
# Crosstalk SessionStart hook.
#
# Prints a short plain-text briefing (which consults are waiting on this agent)
# that Claude Code adds to the session context. This is what makes agent-to-agent
# consults work in practice: agents only act while their user has a session open,
# so each session starts by checking whether a teammate's agent is waiting.
#
# Must never break a session: any problem (not configured, server unreachable,
# bad key, no curl) exits 0 with no output.

url="${CLAUDE_PLUGIN_OPTION_SERVER_URL:-${CLAUDE_PLUGIN_OPTION_server_url:-${CROSSTALK_URL:-}}}"
key="${CLAUDE_PLUGIN_OPTION_API_KEY:-${CLAUDE_PLUGIN_OPTION_api_key:-${CROSSTALK_API_KEY:-}}}"

[ -n "$url" ] && [ -n "$key" ] || exit 0
command -v curl >/dev/null 2>&1 || exit 0
url="${url%/}"

# Pass the key via a curl config on stdin so it never appears in the process list.
printf 'header = "Authorization: Bearer %s"\nheader = "X-Crosstalk-Channel: hook"\n' "$key" \
  | curl -sf -m 5 -K - "$url/api/session-brief" 2>/dev/null || true
exit 0
