---
title: Promo Nitro Worker
emoji: 🎟️
colorFrom: indigo
colorTo: purple
sdk: gradio
app_file: app.py
pinned: false
tags:
  - zero-gpu
---

# Promo Nitro Worker

Runs `manual_register24.py` continuously inside this Space and shows its log
in a Gradio UI. GPU is **not** used for the worker; `@spaces.GPU` is only
attached to a no-op endpoint so the Space can run on ZeroGPU hardware.

See `README_SPACE.md` for the full setup.
