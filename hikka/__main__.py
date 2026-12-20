"""``python -m hikka`` starts Rotkern, the new name of this userbot"""

# Rotkern is a fork of Hikka Userbot
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

import runpy

runpy.run_module("rotkern", run_name="__main__", alter_sys=True)
