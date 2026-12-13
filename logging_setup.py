# -*- coding: utf-8 -*-
#
# Copyright (c) 2023-2026 Chris (ckvsoft) <chris@ckvsoft.at>
# SPDX-License-Identifier: MIT

"""Log channels for the thermostat: none, print, file or MQTT.

The MQTT channel only needs a publish callable and a topic builder, so
the logging code stays decoupled from the transport.
"""

import datetime
import os
import threading

MSG_TYPE_SET = "set"

LOG_FILE_NAME = "thermostat.log"
# Rotate the file channel by size (thermostat.log, .1, .2, .3) so the
# log can never grow without bound like it did before (1.6 GB by Dec 2026).
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
LOG_ALWAYS_TIMESTAMP = True

LOG_LEVEL_DEBUG = 1
LOG_LEVEL_INFO = 2
LOG_LEVEL_ERROR = 3
LOG_LEVEL_STATE = 4
LOG_LEVEL_NONE = 5

LOG_LEVELS = {
    "debug": LOG_LEVEL_DEBUG,
    "info": LOG_LEVEL_INFO,
    "state": LOG_LEVEL_STATE,
    "error": LOG_LEVEL_ERROR
}

LOG_LEVELS_STR = {v: k for k, v in LOG_LEVELS.items()}


class Logger(object):
    def __init__(self, channel, level_name, publish=None, log_topic=None,
                 log_file_name=LOG_FILE_NAME):
        self.channel = channel
        self._publish = publish
        self._log_topic = log_topic
        self.file = None
        self.level = LOG_LEVELS.get(level_name, LOG_LEVEL_NONE)
        self._log_file_name = log_file_name
        self._file_lock = threading.Lock()

        if channel == "file":
            self._open_log_file()

    def _open_log_file(self):
        # line-buffered so a crash never loses more than the current
        # line (the OS still batches the actual disk writes)
        self.file = open(self._log_file_name, "a", buffering=1, encoding="utf-8")

    def _rotate_log_file(self):
        # Caller must hold _file_lock. Shifts .1 -> .2 -> .3, current -> .1.
        try:
            self.file.flush()
            self.file.close()
        except Exception:
            pass
        self.file = None
        try:
            for i in range(LOG_BACKUP_COUNT - 1, 0, -1):
                src = f"{self._log_file_name}.{i}"
                if os.path.exists(src):
                    os.replace(src, f"{self._log_file_name}.{i + 1}")
            if os.path.exists(self._log_file_name):
                os.replace(self._log_file_name, self._log_file_name + ".1")
        except Exception:
            pass
        self._open_log_file()

    def _write_file(self, text):
        with self._file_lock:
            if self.file is None:
                return
            try:
                if os.fstat(self.file.fileno()).st_size >= LOG_MAX_BYTES:
                    self._rotate_log_file()
            except Exception:
                pass
            if self.file is not None:
                self.file.write(text)

    @staticmethod
    def _ts():
        return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S%z ")

    def set_level(self, name):
        if name in LOG_LEVELS:
            self.level = LOG_LEVELS[name]
            return True
        return False

    def log(self, level, child_device, msg_subtype, msg, msg_type=MSG_TYPE_SET,
            timestamp=True, single=False):
        if level < self.level:
            return

        label = LOG_LEVELS_STR.get(level, str(level))

        if self.channel == "print":
            ts = self._ts() if (LOG_ALWAYS_TIMESTAMP or timestamp) else ""
            print(ts + label + "/" + child_device + "/" + msg_type + "/" + msg_subtype + ": " + msg)

        elif self.channel == "file" and self.file is not None:
            self._write_file(self._ts() + label + "/" + child_device + "/" +
                             msg_type + "/" + msg_subtype + ": " + msg + "\n")

        elif self.channel == "mqtt" and self._publish is not None:
            ts = self._ts() if (LOG_ALWAYS_TIMESTAMP or timestamp) else ""
            topic = self._log_topic(label, child_device, msg_type, msg_subtype)
            self._publish(topic, ts + msg)

    def flush(self):
        with self._file_lock:
            if self.file is not None:
                try:
                    self.file.flush()
                    os.fsync(self.file.fileno())
                except Exception:
                    pass

    def close(self):
        with self._file_lock:
            if self.file is not None:
                try:
                    self.file.flush()
                    self.file.close()
                except Exception:
                    pass
                self.file = None
