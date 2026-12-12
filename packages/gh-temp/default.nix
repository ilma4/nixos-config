{gh}:
gh.overrideAttrs (old: {
  pname = "gh-temp";
  patches = (old.patches or []) ++ [./secure-storage.patch];
  # No dependency changes. Reuse the locked CLI's vendored modules.
  inherit (gh) goModules;
  makeFlags = ["bin/gh"];
  postPatch =
    old.postPatch
    + ''
      cp ${./secure_storage_test.go} internal/config/secure_storage_test.go
      cp ${./failed_login_test.go} pkg/cmd/auth/shared/failed_login_test.go
    '';
  # Upstream config tests intentionally exercise plaintext fallback.
  checkPhase = ''
    runHook preCheck
    go test ./internal/config ./pkg/cmd/auth/shared -run '^TestGhTemp' -v
    go test ./internal/authflow
    runHook postCheck
  '';
  installPhase = ''
    runHook preInstall
    install -Dm755 bin/gh "$out/bin/gh-temp"
    wrapProgram "$out/bin/gh-temp" \
      --set-default GH_TELEMETRY false \
      --set GH_PATH "$out/bin/gh-temp" \
      --run 'export GH_CONFIG_DIR="''${GH_TEMP_CONFIG_DIR:-''${XDG_CONFIG_HOME:-$HOME/.config}/gh-temp}"'
    runHook postInstall
  '';
  meta = old.meta // {mainProgram = "gh-temp";};
})
