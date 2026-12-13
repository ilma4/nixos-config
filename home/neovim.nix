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
    conform.setup({
      formatters_by_ft = {
        sh = {"shfmt"},
        bash = {"shfmt"},
      },
      format_on_save = true,
    })

    vim.api.nvim_create_autocmd("FileType", {
      pattern = {"sh", "bash"},
      callback = function(event)
        vim.keymap.set("n", "<leader>f", function()
          conform.format({bufnr = event.buf})
        end, {buffer = event.buf, desc = "Format shell script"})
      end,
    })

    local function is_suda_buffer(bufnr)
      local name = vim.api.nvim_buf_get_name(bufnr)
      return vim.bo[bufnr].buftype == "acwrite" or name:match("^suda://") ~= nil
    end

    local function autosave()
      local bufnr = vim.api.nvim_get_current_buf()
      if not vim.api.nvim_buf_is_valid(bufnr)
          or vim.bo[bufnr].buftype ~= ""
          or vim.bo[bufnr].readonly
          or not vim.bo[bufnr].modified
          or is_suda_buffer(bufnr)
      then
        return
      end

      vim.api.nvim_buf_call(bufnr, function()
        vim.cmd("silent! update")
      end)
    end

    vim.api.nvim_create_autocmd({"FocusLost", "InsertLeave", "TextChanged"}, {
      callback = autosave,
      nested = true, -- Let autosave trigger format-on-save.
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
      extraPackages = [pkgs.shfmt];
      initLua = baseExtraConfigLua;
      plugins = basePlugins;
    };
  };
}
