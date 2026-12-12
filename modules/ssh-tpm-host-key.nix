{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.openssh;
  name = "ssh-tpm-host-key";
  socket = "/run/${name}/agent.sock";
  publicKey = "/run/${name}/host.pub";
  tpm = "${pkgs.ssh-tpm-agent}/bin";
  sshdUnit =
    if cfg.startWhenNeeded
    then "sshd@"
    else "sshd";
in {
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.security.tpm2.enable;
        message = "ssh-tpm-host-key requires security.tpm2.enable.";
      }
    ];

    services.openssh = {
      hostKeys = lib.mkForce [];
      generateHostKeys = false;
      # Use only the declarative per-user keys: the main keys and the
      # explicitly command-restricted service keys.
      authorizedKeysInHomedir = false;
      settings.AuthenticationMethods = "publickey";
      # Only the public half of the TPM key is passed to OpenSSH.
      extraConfig = ''
        HostKeyAgent ${socket}
        HostKey ${publicKey}
      '';
    };

    systemd.services.${sshdUnit} = {
      # Without a working TPM key there is no SSH host identity.
      requires = ["${name}.service"];
      after = ["${name}.service"];
    };

    systemd.services.${name} = {
      description = "TPM-backed OpenSSH ECDSA P-384 host key agent";
      serviceConfig = {
        Type = "exec";
        StateDirectory = name;
        StateDirectoryMode = "0700";
        RuntimeDirectory = name;
        RuntimeDirectoryMode = "0700";
        TimeoutStartSec = "15s";
        Restart = "on-failure";
        RestartSec = "5s";
        ExecStart = "${tpm}/ssh-tpm-agent --key-dir /var/lib/${name} -l ${socket}";
      };
      environment.HOME = "/run/${name}";
      path = [pkgs.coreutils pkgs.gnugrep cfg.package];

      preStart = ''
        set -euo pipefail
        rm -f "${publicKey}" "${socket}"
        key="$STATE_DIRECTORY/host.tpm"
        if [[ ! -e "$key" ]]; then
          tmp=$(mktemp -d "$STATE_DIRECTORY/.keygen.XXXXXX")
          trap 'rm -rf "$tmp"' EXIT
          # ssh-tpm-keygen 0.9 prompts even with -N ""; supply an empty response.
          SSH_ASKPASS_REQUIRE=force SSH_ASKPASS=${pkgs.coreutils}/bin/true \
            ${tpm}/ssh-tpm-keygen -t ecdsa -b 384 -N "" -f "$tmp/host"
          mv "$tmp/host.tpm" "$key"
        fi

        ${tpm}/ssh-tpm-keygen --print-pubkey "$key" > "${publicKey}.pending"
        grep -q '^ecdsa-sha2-nistp384 ' "${publicKey}.pending"
      '';

      postStart = ''
        set -euo pipefail
        # Wait for the socket and verify actual signing before advertising the key.
        until [[ -S "${socket}" ]]; do sleep 0.1; done
        SSH_AUTH_SOCK="${socket}" ssh-add -T "${publicKey}.pending"
        mv "${publicKey}.pending" "${publicKey}"

        # Retire the stage-2 file-backed keys only after TPM signing works.
        rm -f -- /etc/ssh/ssh_host_{ed25519,rsa}_key{,.pub}
      '';
    };
  };
}
