from lila.core.database import Database

# SQLite by default. DB_TYPE, DB_NAME, DB_HOST... and CACHE_DRIVER are read from .env.
connection = Database.from_env()
db = connection
