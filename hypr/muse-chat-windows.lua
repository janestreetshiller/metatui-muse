-- Muse chat's Touch ID prompt: a small centered card over everything.
o.window("^org[.]ouros[.]touchid$", {
    float = true,
    center = true,
    size = "460 340",
    pin = true,
})

-- Muse chat's guided setup steps run in a centered floating terminal.
o.window("^org[.]ouros[.]muse-setup$", {
    float = true,
    center = true,
    size = "980 620",
    pin = true,
})
