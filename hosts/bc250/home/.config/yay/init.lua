-- Opt in to both AUR and BC250 repository review for this invocation.
if os.getenv("PACKAGE_REVIEW") ~= "true" then
  return
end

local reviewer = "/home/ilma4/.local/bin/yay-codex-review"
local function shell_quote(value)
  return "'" .. value:gsub("'", "'\\''") .. "'"
end

yay.create_autocmd("AURPreInstall", {
  desc = "Block AUR packages that fail Codex security review",
  callback = function(event)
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

-- sudo normally drops caller environment variables. This root-owned launcher
-- restores the opt-in before pacman records the transaction and runs its hook.
yay.opt.pacman_bin = "/usr/local/libexec/bc250-codex/pacman-review"
