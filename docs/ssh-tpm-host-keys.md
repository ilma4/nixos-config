# TPM-backed SSH host keys

On `msi-modern` and `nas`, the stage-2 SSH daemon offers an ECDSA P-384
host key in addition to its existing Ed25519 key. Initrd SSH is unchanged.

On first start, `ssh-tpm-host-key.service` generates
`/var/lib/ssh-tpm-host-key/host.tpm` using the host TPM. Keep this file
across reinstalls on the same TPM if you want to keep the host identity;
the file cannot be used with a different or cleared TPM. The agent's
socket is root-only, and OpenSSH receives only the public key. If the
TPM key cannot sign at startup, SSH still starts with Ed25519.

## Verify after deploying

1. Keep your existing SSH session open. Over a trusted session or the
   console, check the service and record the TPM key's fingerprint:

   ```sh
   sudo systemctl status ssh-tpm-host-key.service
   sudo ssh-keygen -lf /run/ssh-tpm-host-key/host.pub
   ```

2. From a client, force P-384 and verify that the fingerprint matches
   before trusting the new key:

   ```sh
   ssh -o HostKeyAlgorithms=ecdsa-sha2-nistp384 HOST
   ```

3. Keep the existing Ed25519 entry in `known_hosts` during migration. To
   connect explicitly with the existing key, use
   `ssh -o HostKeyAlgorithms=ssh-ed25519 HOST`.

If P-384 is unavailable, inspect
`sudo journalctl -u ssh-tpm-host-key.service -b`. After fixing the issue,
start the agent successfully and then restart `sshd.service` so it loads
the public key if it was absent at startup. Do not delete `host.tpm`
unless you intend to change the host identity.
