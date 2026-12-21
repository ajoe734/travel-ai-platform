#!/bin/sh
# Kvrocks entrypoint for the RAGFlow v1.1.0 isolated deployment.
#
# Aligned with infiniflow/ragflow@43ee1ef65c11b15f6979c7a487fed7cc47a3da98
# docker/kvrocks-entrypoint.sh:
# - apache/kvrocks:2.16.0 default kvrocks.conf listens on port 6666 with no
#   requirepass, does not expand ${ENV} placeholders, and rejects --requirepass
#   as a CLI flag (intercepted by gflags).
# - Render $KVROCKS_DIR/kvrocks.conf from REDIS_PASSWORD and KVROCKS_PORT at
#   container startup before exec'ing kvrocks.
set -eu

: "${REDIS_PASSWORD:?REDIS_PASSWORD must be set (inject via secret store / env)}"

# Reject whitespace, quotes, newlines, or non-printable control characters that
# could break kvrocks.conf parsing or inject additional config directives.
# Use wc -c instead of capturing raw output so command substitution cannot strip newlines.
bad_char_count="$(printf '%s' "$REDIS_PASSWORD" | LC_ALL=C tr -d '!-~' | wc -c)"
case "$REDIS_PASSWORD" in
  *\"* | *\'*)
    echo "REDIS_PASSWORD contains quotes not allowed in kvrocks.conf" >&2
    exit 1
    ;;
esac
if [ "$bad_char_count" -ne 0 ]; then
  echo "REDIS_PASSWORD contains whitespace or non-ASCII/control characters not allowed in kvrocks.conf" >&2
  exit 1
fi

KVROCKS_DIR="${KVROCKS_DIR:-/var/lib/kvrocks}"
KVROCKS_PORT="${KVROCKS_PORT:-6379}"

case "$KVROCKS_PORT" in
  "" | *[!0-9]*)
    echo "KVROCKS_PORT must be a numeric TCP port (1..65535)" >&2
    exit 1
    ;;
esac

if [ "$KVROCKS_PORT" -lt 1 ] || [ "$KVROCKS_PORT" -gt 65535 ]; then
  echo "KVROCKS_PORT out of range (1..65535): $KVROCKS_PORT" >&2
  exit 1
fi

mkdir -p "$KVROCKS_DIR"
umask 077

{
  echo "bind 0.0.0.0"
  echo "port $KVROCKS_PORT"
  echo "dir $KVROCKS_DIR"
  printf 'requirepass %s\n' "$REDIS_PASSWORD"
} > "$KVROCKS_DIR/kvrocks.conf"

exec kvrocks -c "$KVROCKS_DIR/kvrocks.conf" --dir "$KVROCKS_DIR"
