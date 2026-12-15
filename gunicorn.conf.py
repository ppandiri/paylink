import os

bind = "0.0.0.0:" + os.getenv("PORT", "8000")
workers = 2
threads = 4
timeout = 75
# Omit URLs, query strings and headers containing checkout tokens or OAuth codes.
accesslog = "-"
access_log_format = "%(m)s %(s)s %(D)s"
errorlog = "-"
