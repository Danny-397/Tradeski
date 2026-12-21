# Loaded automatically by gunicorn from the working directory, whatever start
# command Render's dashboard uses. Logs one line per request so Render's Logs
# tab shows what keeps the free instance awake (Render's own request logs are
# not available on the free plan): real client IP, method, path, status, time, user agent.
accesslog = "-"
access_log_format = '%({cf-connecting-ip}i)s %(m)s %(U)s %(s)s %(L)ss "%(a)s"'
