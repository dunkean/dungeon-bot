from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .config import Settings


class Database:
    def __init__(self, config: Settings):
        self.engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
        if config.database_url.startswith("sqlite"):

            @event.listens_for(self.engine.sync_engine, "connect")
            def sqlite_fk(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA busy_timeout=10000")

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False, info={
            "erasure_journal_dir": config.erasure_journal_dir,
            "voice_encryption_key": config.voice_encryption_key,
        })


async def get_db(request):
    async with request.app.state.db.sessions() as db:
        yield db
