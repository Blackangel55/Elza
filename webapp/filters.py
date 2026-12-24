import re

from pyrogram import filters

webapp_request = filters.regex(r"^/(webapp|start(@\w+)?\s+webapp)(@\w+)?\s*$", re.IGNORECASE)