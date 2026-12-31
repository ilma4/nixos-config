# Register before Powerlevel10k. Its segment reads the cached flag, so redraws
# don't stat the generation link or replace the shell while ZLE is active.
typeset -gi _i4_shell_stale=0 _i4_generation_refresh_failed=0

function _i4_generation_precmd {
  _i4_shell_stale=0
  nix-shell-stale || return 0
  _i4_shell_stale=1

  [[ -t 0 && -t 1 ]] || return 0
  (( ! _i4_generation_refresh_failed && ${+functions[i4-latest-shell]} )) || return 0
  zmodload zsh/parameter || return 0
  (( $#jobstates == 0 )) || return 0

  i4-latest-shell
  # A successful exec doesn't return. Keep warning if the helper failed, but
  # don't keep trying it on every prompt.
  _i4_generation_refresh_failed=1
  return 0
}

autoload -Uz add-zsh-hook
add-zsh-hook precmd _i4_generation_precmd
