import threading


DATABASE_WRITE_LOCK = threading.RLock()
