#!/bin/sh
set -eu

export GIT_TERMINAL_PROMPT=0
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL="${GIT_CONFIG_GLOBAL:-/etc/archive-of-our-inbox/gitconfig}"

if [ -z "${GIT_SSH_COMMAND:-}" ] && [ -f /secrets/deploy_key ]; then
  export GIT_SSH_COMMAND="ssh -i /secrets/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=/secrets/known_hosts -o StrictHostKeyChecking=yes"
fi

SUBSCRIPTIONS_ENABLED="${SUBSCRIPTIONS_ENABLED:-true}"
GIT_REPO="${GIT_REPO:-/data/subscriptions}"
GIT_MAILDIR="${GIT_MAILDIR:-$GIT_REPO/Maildir}"
GIT_REMOTE="${GIT_REMOTE-}"

subs_lower="$(printf '%s' "$SUBSCRIPTIONS_ENABLED" | tr '[:upper:]' '[:lower:]')"
case "$subs_lower" in
  0|false|no|off) subs_on=false ;;
  *) subs_on=true ;;
esac

case "${1:-serve}" in
  serve|-*)
    if [ "$subs_on" = "true" ] && [ -n "$GIT_REMOTE" ] && [ ! -d "$GIT_REPO/.git" ]; then
      git clone "$GIT_REMOTE" "$GIT_REPO"
    fi
    if [ "$subs_on" = "true" ]; then
      mkdir -p "$GIT_MAILDIR/cur" "$GIT_MAILDIR/new" "$GIT_MAILDIR/tmp"
    fi
    ;;
esac

exec archive-of-our-inbox "$@"
