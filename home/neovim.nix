{
  config,
  lib,
  pkgs,
  ...
}: let
  basePlugins = with pkgs.vimPlugins; [
    conform-nvim
    vim-suda
  ];
  baseExtraConfigLua = ''
    vim.g.suda_smart_edit = 1
    vim.opt.number = true
    vim.g.clipboard = vim.fn.has("mac") == 1 and "pbcopy" or "osc52"
    vim.opt.clipboard = "unnamedplus"

    local conform = require("conform")
    local formatters_by_ft = {
      bash = {"shfmt"},
      json = {"prettier"},
      markdown = {"prettier"},
      nix = {"alejandra"},
      python = {"ruff_format"},
      rust = {"rustfmt"},
      sh = {"shfmt"},
      toml = {"taplo"},
      yaml = {"prettier"},
    }

    local autosaving = {}

    conform.setup({
      formatters_by_ft = formatters_by_ft,
      format_on_save = function(bufnr)
        if not autosaving[bufnr] then
          return {}
        end
      end,
    })

    vim.api.nvim_create_autocmd("FileType", {
      pattern = vim.tbl_keys(formatters_by_ft),
      callback = function(event)
        vim.keymap.set("n", "<leader>f", function()
          conform.format({bufnr = event.buf})
        end, {buffer = event.buf, desc = "Format buffer"})
      end,
    })

    local function is_suda_buffer(bufnr)
      local name = vim.api.nvim_buf_get_name(bufnr)
      return vim.bo[bufnr].buftype == "acwrite" or name:match("^suda://") ~= nil
    end

    local function autosave()
      local bufnr = vim.api.nvim_get_current_buf()
      if autosaving[bufnr]
          or not vim.api.nvim_buf_is_valid(bufnr)
          or vim.bo[bufnr].buftype ~= ""
          or vim.bo[bufnr].readonly
          or not vim.bo[bufnr].modified
          or is_suda_buffer(bufnr)
      then
        return
      end

      vim.api.nvim_buf_call(bufnr, function()
        autosaving[bufnr] = true
        local ok, err = pcall(vim.cmd, "silent! update")
        autosaving[bufnr] = nil
        if not ok then
          error(err)
        end
      end)
    end

    vim.api.nvim_create_autocmd({"FocusLost", "InsertLeave", "TextChanged"}, {
      callback = autosave,
      nested = true, -- Keep write autocmds active during autosave.
    })
    vim.fn.timer_start(10000, autosave, {["repeat"] = -1})
  '';
in {
  options.i4.neovim.basic.enable = lib.mkEnableOption "the basic Neovim configuration" // {
    default = true;
  };

  config = lib.mkIf (config ? home && config.i4.neovim.basic.enable) {
    programs.neovim = {
      enable = true;
      withPython3 = false;
      withRuby = false;
      extraPackages = with pkgs; [
        alejandra
        prettier
        ruff
        rustfmt
        shfmt
        taplo
      ];
      initLua = baseExtraConfigLua;
      plugins = basePlugins;
    };
  };
}
