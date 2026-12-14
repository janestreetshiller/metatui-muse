-- The Quake console (Super+`) opens Muse chat instead of the default agent.
-- default.hypr.qconsole seeds a fresh console with `omarchy-agent --pick`;
-- only that one call is swapped, so the console's sizing and keys stay stock.
-- Load before require("default.hypr.omarchy").
local exec_cmd = hl.exec_cmd
hl.exec_cmd = function(cmd, opts)
  if cmd == "omarchy-agent --pick" and opts and opts.workspace == "special:qconsole silent" then
    cmd = os.getenv("HOME") .. "/.local/bin/muse-chat open"
  end
  return exec_cmd(cmd, opts)
end
