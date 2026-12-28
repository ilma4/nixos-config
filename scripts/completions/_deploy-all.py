#compdef deploy-all.py

_deploy_all_revisions() {
  local script=$words[1] bookmarks
  local -a expl revisions=( '@' '@-' )

  if (( $+commands[jj] )); then
    [[ $script == */* ]] || script=${commands[$script]:-$script}
    # Use the same checkout as the script, without snapshotting or fetching.
    bookmarks=$(command jj --ignore-working-copy -R "${script:A:h:h}" bookmark list --all-remotes \
      -T 'name ++ if(remote, "@" ++ remote) ++ "\n"' 2>/dev/null) &&
      revisions+=("${(@f)bookmarks}")
  fi

  _wanted revisions expl 'Jujutsu revision' compadd -a revisions
}

_deploy-all.py() {
  local context state state_descr line word target script=$words[1] catalog
  local -A opt_args
  local -a specs targets target_names
  local -a host_choices=(nas quicksilver bc250 local)
  local local_host=${HOST%%.*}
  if [[ -n $local_host && $local_host != (nas|quicksilver|bc250|local) ]]; then
    host_choices+=("$local_host")
  fi
  # Options may precede the first positional. Skip separate option values.
  local -i skip=0 endopts=0
  for word in "${(@)words[2,CURRENT-1]}"; do
    if (( skip )); then
      skip=0
    elif (( endopts )); then
      target=$word
      break
    else
      case $word in
        --revision|--host) skip=1 ;;
        --) endopts=1 ;;
        -*) ;;
        *) target=$word; break ;;
      esac
    fi
  done

  specs=(
    '(-h --help)'{-h,--help}'[show help and exit]'
    '--non-interactive[force plain logs without prompts even on a terminal]'
    '(--parent)--revision=[use a temporary workspace at the selected revision]:revision:_deploy_all_revisions'
    '(--revision)--parent[use the parent revision (@-)]'
  )
  case $target in
    ''|status|deploy) specs+=('(--host)--refresh[check live status or force a live Tailscale preflight check]') ;;
  esac
  case $target in
    status|zed|pi) ;;
    *) specs+=('--yes[approve deployment; required in non-interactive mode]') ;;
  esac
  case $target in
    hosts) specs+=('(--refresh)*--host=[select a host for the host-only plan]:host:($host_choices)') ;;
  esac

  _arguments -C -S "${specs[@]}" '*:deployment target:->target' && return
  if [[ $state == target ]]; then
    catalog=$(command "$script" --list-targets 2>/dev/null) || return
    target_names=("${(@f)catalog}")
    if [[ -z $target ]]; then
      targets=(
        'status:show deployment status'
        'deploy:check targets and deploy approved changes in parallel'
        'hosts:check and deploy pending host updates'
        "${(@)target_names:#hosts:*}"
      )
    elif [[ $target != hosts ]]; then
      # After deploy/status (or a bare target), further positionals are
      # deployment targets, leaf or group.
      targets=("${target_names[@]}")
    fi
    _describe 'deployment target' targets
  fi
}

_deploy-all.py "$@"
