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
  local context state state_descr line word target
  local -A opt_args
  local -a specs targets
  local -a host_choices=(nas quicksilver bc250 local)
  local local_host=${HOST%%.*}
  if [[ -n $local_host && $local_host != (nas|quicksilver|bc250|local) ]]; then
    host_choices+=("$local_host")
  fi
  local -a target_names=(
    'all:all targets'
    'hosts:Nix hosts and BC250'
    'keys:deploy SSH keys to all key targets'
    'keys-remove-extra:review extra SSH keys for removal on all key targets'
    'bc250:deploy CachyOS configuration files to BC250'
    'bc250-keys:deploy SSH keys to BC250'
    'bc250-keys-remove-extra:review extra SSH keys on BC250 for removal'
    'keenetic-keys:deploy SSH keys to Keenetic'
    'keenetic-keys-remove-extra:review extra SSH keys on Keenetic for removal'
    'hetzner-keys:deploy SSH keys to Hetzner'
    'hetzner-keys-remove-extra:review extra SSH keys on Hetzner for removal'
    'github-keys:register SSH authentication and signing keys on GitHub'
    'github-keys-remove-extra:review extra SSH registrations on GitHub for removal'
    'kindle:deploy SSH keys and foot terminfo to the Kindle'
    'tailscale:apply the Tailscale Terraform configuration'
    'recovery:build and deploy the BC250 recovery ISO'
    'zed:list unmanaged Zed extensions and downloads (read-only)'
    'pi:list unmanaged global Pi extensions and packages (read-only)'
    'nas:deploy the NAS'
    'quicksilver:deploy Quicksilver'
    'local:deploy this machine'
  )
  if [[ -n $local_host && $local_host != (nas|quicksilver|bc250|local) ]]; then
    target_names+=("$local_host:deploy this machine")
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
    '(--parent)--revision=[use a temporary workspace at the selected revision]:revision:_deploy_all_revisions'
    '(--revision)--parent[use the parent revision (@-)]'
  )
  case $target in
    ''|status|deploy) specs+=('(--yes --host)--refresh[check live status or force a live Tailscale preflight check]') ;;
  esac
  case $target in
    ''|deploy|hosts|keys|bc250-keys|keenetic-keys|hetzner-keys|github-keys|keys-remove-extra|*-keys-remove-extra)
      specs+=('(--refresh)--yes[skip host plan prompts; key removals still require approval]') ;;
  esac
  case $target in
    hosts) specs+=('(--refresh)*--host=[select a host for the host-only plan]:host:($host_choices)') ;;
  esac

  _arguments -C -S "${specs[@]}" '*:deployment target:->target' && return
  if [[ $state == target ]]; then
    if [[ -z $target ]]; then
      targets=(
        'status:show deployment status'
        'deploy:check targets and deploy approved changes in parallel'
        'hosts:check and deploy pending host updates'
        "${target_names[@]}"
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
