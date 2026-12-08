-- Review every AUR package on every install/update. Any review failure aborts.
local reviewer = "/home/ilma4/.local/bin/yay-codex-review"
local function shell_quote(value)
  return "'" .. value:gsub("'", "'\\''") .. "'"
end

yay.create_autocmd("AURPreInstall", {
  desc = "Block AUR packages that fail Codex security review",
  callback = function(event)
    if os.getenv("NO_PACKAGE_REVIEW") == "true" then
      yay.log.info("Package review disabled by NO_PACKAGE_REVIEW=true")
      return
    end
    local status = os.execute(shell_quote(reviewer) .. " --force " .. shell_quote(event.data.dir))
    -- yay uses Lua 5.1: os.execute returns a numeric exit status.
    if status ~= 0 then
      yay.abort("Codex security review failed for " .. event.match)
    end
  end,
})

-- Recheck reviewed files before every makepkg invocation. This catches edits
-- or clean/redownload changes made after AURPreInstall.
yay.opt.makepkg_bin = "/home/ilma4/.local/bin/yay-codex-makepkg"

-- Record actual repository selection for the bc250-cachyos pacman hook.
yay.opt.pacman_bin = "/usr/local/bin/pacman"

-- sudo normally drops caller environment variables. Select a dedicated,
-- root-owned launcher so this explicit bypass also reaches pacman's hook.
if os.getenv("NO_PACKAGE_REVIEW") == "true" then
  yay.opt.makepkg_bin = "/usr/bin/makepkg"
  yay.opt.pacman_bin = "/usr/local/libexec/bc250-codex/pacman-no-review"
end
