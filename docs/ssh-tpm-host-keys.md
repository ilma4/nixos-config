# TPM-backed SSH host keys

On `msi-modern` and `nas`, the stage-2 SSH daemon offers only its
TPM-backed ECDSA P-384 host key. It uses public-key authentication and
ignores home-directory `authorized_keys` files. Interactive login uses
`constants.main-pub-keys`; the command-restricted backup and remote
builder keys still work. Disk unlock uses a separate file-backed P-384
identity; see [initrd host-key setup](ssh-p384-rotation.md#initrd-host-keys).

On first start, `ssh-tpm-host-key.service` generates
`/var/lib/ssh-tpm-host-key/host.tpm` using the host TPM. Keep this file
across reinstalls on the same TPM if you want to keep the host identity;
the file cannot be used with a different or cleared TPM. The agent's
socket is root-only, and OpenSSH receives only the public key. Once
signing is verified, the service deletes the legacy Ed25519 and RSA host
key pairs from `/etc/ssh`. If TPM signing fails, SSH does not start.

## Verify before and after deploying

1. Keep your existing SSH session open and have console access available.
   Over a trusted session or the console, check the service and read the
   TPM public key and its fingerprint:

   ```sh
   sudo systemctl status ssh-tpm-host-key.service
   sudo cat /run/ssh-tpm-host-key/host.pub
   sudo ssh-keygen -lf /run/ssh-tpm-host-key/host.pub
   ```

2. Pin the verified public key for each hostname you use. Replace any
   stale Ed25519 entries for those hosts (including aliases or IPs).
   The configured backup and remote-builder clients use pins from
   `constants.nix`. Deploy the client pin updates as part of the cutover.

3. Before closing the existing session, confirm a fresh login with a
   main key and strict host-key checking:

   ```sh
   ssh -o HostKeyAlgorithms=ecdsa-sha2-nistp384 -o StrictHostKeyChecking=yes HOST
   ```

If P-384 is unavailable, use the console to inspect
`sudo journalctl -u ssh-tpm-host-key.service -b`. After fixing the issue,
restart `ssh-tpm-host-key.service` and then `sshd.service`. Do not delete
`host.tpm` unless you intend to change the host identity. Rolling back
the configuration does not restore the deleted file-backed keys.
