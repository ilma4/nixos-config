''
  # Attach interactive SSH sessions to the default tmux session.
  if [ -t 0 ] && [ -t 1 ] && [ -z "''${TMUX:-}" ] &&
    { [ -n "''${SSH_CONNECTION:-}" ] || [ -n "''${SSH_CLIENT:-}" ] || [ -n "''${SSH_TTY:-}" ]; }; then
    tmux attach-session -t default || tmux new-session -s default
  fi
''
