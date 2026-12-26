import logging
import signal
import threading
from .config import Settings
from .db import Database
from .dispatch import Dispatcher
from .geo import Locations


def main():
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    settings.validate()
    db = Database(settings.database_url)
    db.initialize()
    locations = Locations(settings, db)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    Dispatcher(settings, db, locations).run_forever(stop)


if __name__ == "__main__":
    main()
