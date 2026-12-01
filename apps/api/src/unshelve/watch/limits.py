"""The limits of the watcher. They are constants in v1, not settings (issue #154)."""

from typing import Final

# Texts.
# An error text in a message is cut to this length.
ERROR_CHARS: Final = 200
# secrets_of drops a shorter value, so it is not hidden by its value. The default password
# "unshelve" (8 characters) is one: many fix texts name the command "unshelve".
SECRET_MIN: Final = 12
# The shortest part of a cut secret that is hidden.
SECRET_PART_MIN: Final = 8

# Messages.
# A reminder that is longer is cut. Telegram takes 4096 characters. The length is in UTF-16
# code units, so an emoji counts 2.
MESSAGE_CHARS: Final = 3500

# The state.
# Each time in the state is at least 0 and less than this time: 31 Dec 9999 00:00 UTC, in
# seconds since 1970. So local_time can write each time of the state in each zone, also in
# UTC+14 and UTC-12. In UTC+14, a time from 31 Dec 9999 10:00 UTC is in the year 10000, and
# datetime stops at the year 9999.
LAST_TIME: Final = 253402214400.0

# The state machine.
# The loop waits this long after the end of one loop body, and then it checks again (the loop
# comes with the watcher service).
CHECK_EVERY: Final = 60.0
# A longer gap from the end of the last loop body makes a wake check, and so does a longer time
# from the last check to the end of the last loop body.
WAKE_AFTER: Final = 180.0
# The findings in a row that open an alert.
OPEN_AFTER: Final = 2
# The clears in a row that close an alert.
CLOSE_AFTER: Final = 2

# Notices, the reminder and the ping.
# At most one notice about dead jobs in this time, from the delivery of the last one.
DEAD_EVERY: Final = 3600.0
# The reminder of the open alerts comes this long after the delivery of the last reminder, or
# of the first "needs a look" of the open alerts.
REMIND_EVERY: Final = 86400.0
# An open alert that no person got for longer than this fails the ping, and so does a watcher
# with no normal check for longer than this.
TELL_WITHIN: Final = 1800.0

# The rules.
# A process with no mark for longer than this gives no sign of life. It is the --max-age of the
# Docker check of the worker and of the bot (deploy/compose.yaml).
SILENT_AFTER: Final = 180.0
# A ready job that waits longer than this, with no end of an attempt in this time, shows no
# progress. It is LONG_WAIT_SECONDS of the page /stats (apps/web/src/lib/stats.ts).
NO_PROGRESS_AFTER: Final = 300.0
# A verdict of the backup service is fresh for this long.
BACKUP_VERDICT_AGE: Final = 300.0
# A job that waits after a marked error tries again within this time. It is MODEL_LONGEST_WAIT
# (pipeline/items.py): a marked error has no retry_after.
RETRY_WITHIN: Final = 3600.0
# The mark of an error that a person must fix. It is FIX_BY_HAND (contracts/errors.py).
MARK: Final = "a person must fix it"
